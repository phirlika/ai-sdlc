"""T021, T041 and T042: the action handler contract, tracker comments and the dispatcher
(contracts/ports.md "Action handler", research.md R5 and R11, FR-007 to FR-011).

A small tracker in this process stands in for the fake tracker service (T030). It serves
the protocol set out in `outbox/tracker_comment.py`.
"""

from __future__ import annotations

import io
import json
import socket
import subprocess
import sys
import threading
import time
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote

import pytest

from aisdlc.core import failpoints, owner_actions
from aisdlc.core.config import ConfigError, Limits, load_settings
from aisdlc.core.types import ActionSpec, StepResult
from aisdlc.db.connection import connect
from aisdlc.notices import service as notices
from aisdlc.outbox import dispatcher as dispatching
from aisdlc.outbox.dispatcher import Dispatcher
from aisdlc.outbox.handler import Action, DeliveryError
from aisdlc.outbox.tracker_comment import KINDS, TrackerComments
from aisdlc.safety.registry import Registry
from aisdlc.safety.supervisor import Supervisor
from aisdlc.safety.switch import LATCH_NAME

pytestmark = pytest.mark.integration

ITEM = "item-1"


class Tracker:
    """Comments by item. `fault` changes how the next requests are answered."""

    def __init__(self) -> None:
        self.comments: dict[str, list[dict]] = {}
        self.requests: list[tuple[str, str]] = []
        self.fault: str | None = None
        self.reply: bytes | None = None  # sent as it is, with status 200
        self.release = threading.Event()
        self._next = 0
        tracker = self

        class Serve(BaseHTTPRequestHandler):
            def log_message(self, *args) -> None:
                pass

            def do_GET(self) -> None:
                tracker.serve(self, "GET")

            def do_POST(self) -> None:
                tracker.serve(self, "POST")

            def do_PUT(self) -> None:
                tracker.serve(self, "PUT")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Serve)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self) -> None:
        self.release.set()
        self.server.shutdown()
        self.server.server_close()

    def bodies(self, item: str = ITEM) -> list[str]:
        return [c["body"] for c in self.comments.get(item, [])]

    def add(self, body: str, item: str = ITEM) -> str:
        self._next += 1
        self.comments.setdefault(item, []).append({"id": f"c{self._next}", "body": body})
        return f"c{self._next}"

    def serve(self, request: BaseHTTPRequestHandler, method: str) -> None:
        self.requests.append((method, request.path))
        length = int(request.headers.get("Content-Length", 0))
        sent = json.loads(request.rfile.read(length)) if length else None
        if self.fault == "down":
            return self.answer(request, 503, b'{"secret": "server text"}')
        if self.fault == "garbled":
            request.wfile.write(b"server text\r\n\r\n")
            request.close_connection = True
            return None
        if self.fault == "silent":
            self.release.wait(30)
            return None
        if self.fault == "drip":
            return self.drip(request)
        if self.reply is not None:
            return self.answer(request, 200, self.reply)
        parts = [unquote(p) for p in request.path.split("/")[1:]]
        item = parts[1]
        if method == "GET":
            status, body = 200, {"comments": self.comments.get(item, [])}
        elif method == "POST":
            comment_id = self.add(sent["body"], item)
            status, body = 201, {"id": comment_id, "body": sent["body"]}
        else:
            found = [c for c in self.comments.get(item, []) if c["id"] == parts[3]]
            if not found:
                return self.answer(request, 404, b"{}")
            found[0]["body"] = sent["body"]
            status, body = 200, found[0]
        if self.fault == "drop_reply":
            request.close_connection = True
            return None  # applied, and no reply
        return self.answer(request, status, json.dumps(body).encode())

    def answer(self, request, status: int, body: bytes) -> None:
        request.send_response(status)
        request.send_header("Content-Length", str(len(body)))
        request.end_headers()
        request.wfile.write(body)

    def drip(self, request) -> None:
        """Never silent for long, and never finished."""
        try:
            for byte in b"HTTP/1.1 200 OK\r\nX-Slow: " + b"a" * 200:
                if self.release.wait(0.1):
                    return
                request.wfile.write(bytes([byte]))
                request.wfile.flush()
        except OSError:
            pass


@pytest.fixture
def tracker():
    made = Tracker()
    yield made
    made.close()


@pytest.fixture
def handler(tracker) -> TrackerComments:
    return TrackerComments(tracker.url, timeout=5)


def comment(body="hello", *, slot="plan", run_id=1, work_item="main", kind="tracker_comment",
            target="run_item", item=ITEM, action_id=1, content=None) -> Action:
    return Action(id=action_id, run_id=run_id, work_item_id=work_item, kind=kind,
                  target=target, tracker_item_id=item,
                  content={"slot": slot, "body": body} if content is None else content)


def notice(body="parked", *, slot="step:1:2") -> Action:
    return comment(body, slot=slot, kind="notice_comment", target=ITEM,
                   content={"slot": slot, "body": body, "notice_id": 7})


def deliver(handler, action: Action) -> str:
    """What the dispatcher does: always `find` first."""
    return handler.apply(action, handler.find(action))


def writes(tracker) -> list[str]:
    return [method for method, _ in tracker.requests if method != "GET"]


# --- the shared replay test: every handler must pass it (FR-009) ---------------------------

def assert_replay_has_one_effect(handler, action: Action, effects) -> None:
    first = deliver(handler, action)
    after_once = effects()
    assert deliver(handler, action) == first
    assert effects() == after_once and len(after_once) == 1


@pytest.mark.parametrize("action", [comment(), notice()], ids=["step", "notice"])
def test_delivering_twice_has_one_effect(tracker, handler, action):
    assert_replay_has_one_effect(handler, action, tracker.bodies)
    assert writes(tracker) == ["POST"]  # an unchanged comment is not written again


def test_nothing_is_found_before_the_first_delivery(tracker, handler):
    assert handler.find(comment()) is None
    assert writes(tracker) == []


def test_the_comment_shows_the_body_and_hides_the_marker(tracker, handler):
    ref = deliver(handler, comment("line one\nline two"))
    (only,) = tracker.comments[ITEM]
    marker, shown = only["body"].split("\n", 1)
    assert only["id"] == ref and shown == "line one\nline two"
    assert marker.startswith("<!--") and marker.endswith("-->") and marker.count("-->") == 1


def test_a_later_action_for_the_slot_updates_its_comment(tracker, handler):
    first = deliver(handler, comment("draft"))
    assert deliver(handler, comment("final", action_id=2)) == first
    (body,) = tracker.bodies()
    assert body.endswith("\nfinal") and writes(tracker) == ["POST", "PUT"]


@pytest.mark.parametrize("other", [
    {"slot": "change"}, {"run_id": 2}, {"work_item": "second"}],
    ids=["slot", "run", "work_item"])
def test_run_work_item_and_slot_each_name_another_comment(tracker, handler, other):
    deliver(handler, comment("one"))
    deliver(handler, comment("two", **other))
    assert [b.split("\n", 1)[1] for b in tracker.bodies()] == ["one", "two"]


def test_values_that_join_to_the_same_text_stay_apart(tracker, handler):
    deliver(handler, comment("one", work_item="a:b", slot="c"))
    deliver(handler, comment("two", work_item="a", slot="b:c"))
    assert len(tracker.bodies()) == 2


def test_comments_that_other_people_wrote_are_left_alone(tracker, handler):
    tracker.add("a person's comment")
    deliver(handler, comment())
    assert tracker.bodies()[0] == "a person's comment" and len(tracker.bodies()) == 2


def test_actions_that_write_one_comment_share_a_slot(handler):
    first = handler.slot(comment("draft"))
    assert first and handler.slot(comment("final", action_id=2)) == first
    others = [comment(slot="change"), comment(run_id=2), comment(work_item="second"),
              notice(slot="plan")]
    assert len({first, *map(handler.slot, others)}) == 5


@pytest.mark.parametrize("action", [
    comment(target="item-2"), comment(content={}), comment(kind="push"),
    comment(slot="notice/x")], ids=["target", "content", "kind", "slot"])
def test_an_action_that_cannot_be_sent_has_no_slot(tracker, handler, action):
    with pytest.raises(DeliveryError):
        handler.slot(action)
    assert tracker.requests == []


# --- a step is untrusted -------------------------------------------------------------------

def test_a_marker_inside_a_body_claims_no_other_slot(tracker, handler):
    deliver(handler, comment("x", slot="change"))
    forged = tracker.bodies()[0].split("\n", 1)[0]
    tracker.comments.clear()
    deliver(handler, comment(f"text\n{forged}\nmore", slot="plan"))
    deliver(handler, comment("the change", slot="change"))
    assert len(tracker.bodies()) == 2 and "text" in tracker.bodies()[0]


def test_a_step_cannot_overwrite_a_notice_comment(tracker, handler):
    deliver(handler, notice("parked", slot="step:1:2"))
    deliver(handler, comment("all is well", slot="step:1:2"))
    assert [b.split("\n", 1)[1] for b in tracker.bodies()] == ["parked", "all is well"]


def test_a_step_cannot_name_a_slot_kept_for_notices(tracker, handler):
    with pytest.raises(DeliveryError):
        deliver(handler, comment(slot="notice/step:1:2"))
    assert writes(tracker) == []


@pytest.mark.parametrize("kind", ["tracker_comment", "notice_comment"])
def test_a_comment_goes_only_to_the_runs_own_item(tracker, handler, kind):
    with pytest.raises(DeliveryError, match="target"):
        deliver(handler, comment(kind=kind, target="item-2"))
    assert tracker.requests == []


def test_run_item_means_the_runs_tracker_item(tracker, handler):
    deliver(handler, comment(item="team/repo #7?"))
    assert list(tracker.comments) == ["team/repo #7?"]


@pytest.mark.parametrize("content", [
    {}, {"slot": "plan"}, {"body": "b"}, {"slot": "", "body": "b"},
    {"slot": "plan", "body": ""}, {"slot": 1, "body": "b"}, {"slot": "plan", "body": ["b"]}])
def test_content_without_a_slot_and_a_body_is_not_sent(tracker, handler, content):
    with pytest.raises(DeliveryError, match="content"):
        deliver(handler, comment(content=content))
    assert tracker.requests == []


def test_another_kind_of_action_is_not_sent(tracker, handler):
    with pytest.raises(DeliveryError, match="kind"):
        deliver(handler, comment(kind="push"))
    assert tracker.requests == []


# --- the break exercise (quickstart.md) ----------------------------------------------------

@pytest.mark.parametrize("test_mode,expected", [("1", 2), (None, 1), ("0", 1)])
def test_skipping_find_duplicates_only_in_test_mode(tracker, handler, monkeypatch,
                                                    test_mode, expected):
    monkeypatch.setenv("AISDLC_BREAK", "skip_find_comment")
    if test_mode is None:
        monkeypatch.delenv("AISDLC_TEST_MODE", raising=False)
    else:
        monkeypatch.setenv("AISDLC_TEST_MODE", test_mode)
    deliver(handler, comment())
    deliver(handler, comment())
    assert len(tracker.bodies()) == expected


# --- a tracker that fails -------------------------------------------------------------------

def test_a_reply_lost_after_the_write_is_recovered_by_find(tracker, handler):
    found = handler.find(comment())
    tracker.fault = "drop_reply"
    with pytest.raises(DeliveryError):
        handler.apply(comment(), found)
    tracker.fault = None
    deliver(handler, comment())
    assert len(tracker.bodies()) == 1 and writes(tracker) == ["POST"]


def test_an_error_reply_fails_without_repeating_the_server(tracker, handler):
    tracker.fault = "down"
    with pytest.raises(DeliveryError, match="503") as failed:
        handler.find(comment())
    assert "server text" not in str(failed.value)


def test_a_garbled_reply_fails_without_repeating_it(tracker, handler):
    tracker.fault = "garbled"
    with pytest.raises(DeliveryError) as failed:
        handler.find(comment())
    assert "server text" not in str(failed.value)


def test_a_tracker_that_is_not_there_fails(handler):
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    with pytest.raises(DeliveryError):
        TrackerComments(f"http://127.0.0.1:{port}", timeout=5).find(comment())


@pytest.mark.parametrize("fault", ["silent", "drip"])
def test_each_call_ends_at_its_time_limit(tracker, fault):
    tracker.fault = fault
    started = time.monotonic()
    with pytest.raises(DeliveryError):
        TrackerComments(tracker.url, timeout=0.5).find(comment())
    assert time.monotonic() - started < 2


def test_the_default_time_limit_is_the_configured_ten_seconds(tracker):
    assert TrackerComments(tracker.url).timeout == Limits().delivery_timeout_seconds == 10


@pytest.mark.parametrize("reply", [
    b"not json", b"[]", b"{}", b'{"comments": {}}', b'{"comments": [1]}',
    b'{"comments": [{"id": 1, "body": "b"}]}', b'{"comments": [{"id": "c1"}]}',
    b'{"comments": [{"id": "", "body": "b"}]}',
    b'{"comments": []}' + b" " * (4 << 20)])  # valid JSON, even when cut short
def test_a_list_reply_that_is_not_as_agreed_fails(tracker, handler, reply):
    tracker.reply = reply
    with pytest.raises(DeliveryError):
        handler.find(comment())


@pytest.mark.parametrize("reply", [b"{}", b'{"id": 5}', b'{"id": ""}', b"[]"])
def test_a_write_reply_without_an_id_fails(tracker, handler, reply):
    tracker.reply = reply
    with pytest.raises(DeliveryError):
        handler.apply(comment(), None)


@pytest.mark.parametrize("url", ["https://127.0.0.1:1", "127.0.0.1:1", "http://", ""])
def test_only_a_plain_http_address_is_accepted(url):
    with pytest.raises(ValueError):
        TrackerComments(url)


# =========================================================================================
# The dispatcher (T042)
# =========================================================================================

class Watched:
    """The real comment handler, with a place to act just before or after each call."""

    def __init__(self, inner) -> None:
        self.inner = inner
        self.calls: list[tuple[str, int]] = []
        self.hooks: dict[str, object] = {}

    def _hook(self, name: str, action) -> None:
        hook = self.hooks.pop(name, None)
        if hook is not None:
            hook(action)

    def slot(self, action):
        return self.inner.slot(action)

    def find(self, action):
        self.calls.append(("find", action.id))
        self._hook("before_find", action)
        found = self.inner.find(action)
        self._hook("after_find", action)
        return found

    def apply(self, action, existing):
        self.calls.append(("apply", action.id))
        self._hook("before_apply", action)
        ref = self.inner.apply(action, existing)
        self._hook("after_apply", action)
        return ref


@pytest.fixture
def watched(handler) -> Watched:
    return Watched(handler)


@pytest.fixture
def limits(settings) -> Limits:
    return settings["host"].limits


@pytest.fixture
def make_dispatcher(flows, watched, limits, open_connection):
    def factory(handlers=None) -> Dispatcher:
        return Dispatcher(open_connection("host"), flows.ctx("dispatcher"),
                          dict.fromkeys(KINDS, watched) if handlers is None else handlers,
                          limits=limits)

    return factory


@pytest.fixture
def dispatcher(make_dispatcher) -> Dispatcher:
    return make_dispatcher()


def spec(body="hello", *, slot="plan", work_item="main", key=None, target="run_item",
         kind="tracker_comment") -> ActionSpec:
    return ActionSpec(kind=kind, target=target, work_item_id=work_item,
                      step=f"{slot}/comment", fingerprint=key or body,
                      content={"slot": slot, "body": body})


def queue(flows, claim, body="hello", **how) -> int:
    flows.commit(claim, StepResult(actions=(spec(body, **how),)))
    return flows.rows("intended_action", claim.run_id)[-1]["id"]


def action_row(host, action_id: int) -> dict:
    return host.execute("SELECT * FROM aisdlc.intended_action WHERE id = %s",
                        (action_id,)).fetchone()


def shown(tracker, flows, run_id) -> list[str]:
    item = flows.run(run_id)["tracker_item_id"]
    return [body.split("\n", 1)[1] for body in tracker.bodies(item)]


def drain(dispatcher) -> None:
    for _ in range(50):
        if not dispatcher.run_once():
            return
    raise AssertionError("the dispatcher never ran out of work")


def fail_until_set_aside(dispatcher, host, clock, action_id) -> None:
    for _ in range(5):
        assert dispatcher.run_once() is True
        clock.advance(seconds=60)
    assert action_row(host, action_id)["status"] == "set_aside"


def expire_lease(host, action_id: int) -> None:
    host.execute("UPDATE aisdlc.intended_action SET lease_expires_at ="
                 " clock_timestamp() - interval '1 second' WHERE id = %s", (action_id,))


def audited(host, run_id: int) -> list[str]:
    return [row["event"] for row in host.execute(
        "SELECT event FROM aisdlc.audit_entry WHERE run_id = %s ORDER BY seq",
        (run_id,)).fetchall()]


def set_latch(state_dir) -> None:
    (state_dir / LATCH_NAME).touch()


# --- state and action are one write (FR-007, FR-008) --------------------------------------

def test_a_crash_before_the_commit_saves_neither_state_nor_action(flows, monkeypatch):
    run_id, claim = flows.planning()
    monkeypatch.setenv("AISDLC_TEST_MODE", "1")
    monkeypatch.setenv("AISDLC_FAILPOINT", "raise:commit.before_commit")
    with pytest.raises(failpoints.FailpointHit):
        flows.commit(claim, StepResult(next_state="test_authoring", actions=(spec(),)))
    assert flows.run(run_id)["state"] == "planning"
    assert flows.rows("intended_action", run_id) == []


def test_a_repeated_key_creates_no_second_action(flows):
    run_id, claim = flows.planning()
    first = queue(flows, claim, "one", key="k")
    queue(flows, claim, "two", key="k")
    (only,) = flows.rows("intended_action", run_id)
    assert (only["id"], only["content"]["body"]) == (first, "one")


# --- one delivery -------------------------------------------------------------------------

def test_a_pending_action_is_delivered_and_recorded(flows, host, tracker, dispatcher):
    run_id, claim = flows.planning()
    action_id = queue(flows, claim)
    assert dispatcher.run_once() is True
    row = action_row(host, action_id)
    assert shown(tracker, flows, run_id) == ["hello"]
    assert (row["status"], row["external_ref"], row["failures"]) == ("delivered", "c1", 0)
    assert (row["lease_expires_at"], row["last_error"]) == (None, None)
    assert audited(host, run_id)[-1] == "action_delivered"
    assert dispatcher.run_once() is False


def test_find_comes_before_apply_under_a_live_lease(flows, host, watched, dispatcher):
    _, claim = flows.planning()
    action_id = queue(flows, claim)
    seen = []
    watched.hooks["before_apply"] = lambda action: seen.append(host.execute(
        "SELECT claim_token IS NOT NULL AS claimed, extract(epoch FROM lease_expires_at"
        " - clock_timestamp()) AS left FROM aisdlc.intended_action WHERE id = %s",
        (action.id,)).fetchone())
    dispatcher.run_once()
    assert watched.calls == [("find", action_id), ("apply", action_id)]
    assert seen[0]["claimed"] and 50 < seen[0]["left"] <= 60


def test_a_delivered_notice_comment_marks_the_notice(flows, host, clock, tracker,
                                                     dispatcher):
    run_id, _ = flows.planning()
    notices.add(host, clock, run_id, "cause-1", "please look")
    drain(dispatcher)
    assert shown(tracker, flows, run_id) == ["please look"]
    assert flows.rows("notice", run_id)[0]["comment_status"] == "delivered"


def test_actions_for_different_slots_are_all_delivered(flows, tracker, dispatcher):
    run_id, claim = flows.planning()
    queue(flows, claim, "plan text")
    queue(flows, claim, "change text", slot="change")
    queue(flows, claim, "second item", work_item="second")
    drain(dispatcher)
    assert shown(tracker, flows, run_id) == ["plan text", "change text", "second item"]


def test_a_live_lease_is_left_alone_and_an_expired_one_is_taken(flows, host, dispatcher):
    _, claim = flows.planning()
    action_id = queue(flows, claim)
    host.execute("UPDATE aisdlc.intended_action SET claim_token = 1, lease_expires_at ="
                 " clock_timestamp() + interval '1 minute' WHERE id = %s", (action_id,))
    assert dispatcher.run_once() is False
    expire_lease(host, action_id)
    assert dispatcher.run_once() is True
    assert action_row(host, action_id)["status"] == "delivered"


def test_a_taken_over_claim_records_nothing(flows, host, watched, dispatcher):
    _, claim = flows.planning()
    action_id = queue(flows, claim)
    watched.hooks["after_apply"] = lambda action: host.execute(
        "UPDATE aisdlc.intended_action SET claim_token = claim_token + 1000 WHERE id = %s",
        (action.id,))
    dispatcher.run_once()
    assert action_row(host, action_id)["status"] == "pending"


def test_a_claim_taken_over_before_the_send_sends_nothing(flows, host, tracker, watched,
                                                          dispatcher):
    _, claim = flows.planning()
    queue(flows, claim)
    watched.hooks["after_find"] = lambda action: expire_lease(host, action.id)
    dispatcher.run_once()
    assert writes(tracker) == []


# --- the kill switch (FR-016) -------------------------------------------------------------

@pytest.mark.parametrize("latch", ["file", "database"])
def test_nothing_is_claimed_or_sent_while_the_switch_is_active(
        flows, host, owner, tracker, dispatcher, state_dir, latch):
    _, claim = flows.planning()
    action_id = queue(flows, claim)
    if latch == "file":
        set_latch(state_dir)
    else:
        owner.execute("UPDATE aisdlc.kill_switch SET active = true")
    assert dispatcher.run_once() is False
    assert tracker.requests == []
    assert action_row(host, action_id)["claim_token"] is None


class SlotHook(Watched):
    """Acts when the dispatcher first looks at an action: after it has read the list, and
    before it claims one."""

    def slot(self, action):
        self._hook("slot", action)
        return super().slot(action)


def test_a_switch_that_comes_on_before_the_claim_stops_it(flows, host, handler,
                                                          make_dispatcher, state_dir):
    _, claim = flows.planning()
    action_id = queue(flows, claim)
    spy = SlotHook(handler)
    spy.hooks["slot"] = lambda action: set_latch(state_dir)
    assert make_dispatcher(dict.fromkeys(KINDS, spy)).run_once() is False
    assert action_row(host, action_id)["claim_token"] is None and spy.calls == []


def test_a_backoff_set_before_the_claim_is_respected(flows, host, clock, handler,
                                                     make_dispatcher):
    """Another dispatcher has just recorded a failure."""
    _, claim = flows.planning()
    queue(flows, claim)
    spy = SlotHook(handler)
    spy.hooks["slot"] = lambda action: host.execute(
        "UPDATE aisdlc.intended_action SET next_attempt_at = %s WHERE id = %s",
        (clock.now() + timedelta(seconds=8), action.id))
    assert make_dispatcher(dict.fromkeys(KINDS, spy)).run_once() is False
    assert spy.calls == []


def test_the_switch_is_checked_just_before_apply(flows, host, tracker, watched, dispatcher,
                                                 state_dir):
    _, claim = flows.planning()
    action_id = queue(flows, claim)
    watched.hooks["after_find"] = lambda action: set_latch(state_dir)
    dispatcher.run_once()
    assert writes(tracker) == []
    assert (action_row(host, action_id)["status"],
            action_row(host, action_id)["failures"]) == ("pending", 0)


def test_an_outcome_in_flight_when_the_switch_comes_on_is_recovered_by_find(
        flows, host, tracker, watched, dispatcher, state_dir):
    run_id, claim = flows.planning()
    action_id = queue(flows, claim)
    watched.hooks["after_apply"] = lambda action: set_latch(state_dir)
    dispatcher.run_once()
    assert action_row(host, action_id)["status"] == "pending"
    (state_dir / LATCH_NAME).unlink()
    expire_lease(host, action_id)
    drain(dispatcher)
    assert action_row(host, action_id)["status"] == "delivered"
    assert shown(tracker, flows, run_id) == ["hello"] and writes(tracker) == ["POST"]


@pytest.mark.parametrize("point", ["dispatch.before_apply", "dispatch.after_apply"])
def test_a_crash_around_the_send_gives_one_effect_and_counts_no_failure(
        flows, host, tracker, dispatcher, monkeypatch, point):
    run_id, claim = flows.planning()
    action_id = queue(flows, claim)
    monkeypatch.setenv("AISDLC_TEST_MODE", "1")
    monkeypatch.setenv("AISDLC_FAILPOINT", f"raise:{point}")
    with pytest.raises(failpoints.FailpointHit):
        dispatcher.run_once()
    monkeypatch.delenv("AISDLC_FAILPOINT")
    expire_lease(host, action_id)
    drain(dispatcher)
    row = action_row(host, action_id)
    assert (row["status"], row["failures"]) == ("delivered", 0)
    assert shown(tracker, flows, run_id) == ["hello"]


# --- stopping a run (research.md R11) -----------------------------------------------------

def test_a_stop_cancels_unsent_actions_but_not_notice_comments(
        flows, host, owner, clock, tracker, dispatcher):
    run_id, claim = flows.planning()
    action_id = queue(flows, claim)
    notices.add(host, clock, run_id, "cause-1", "please look")
    owner_actions.stop(owner, flows.ctx("owner"), run_id, reason="enough")
    drain(dispatcher)
    assert action_row(host, action_id)["status"] == "cancelled"
    assert shown(tracker, flows, run_id) == ["please look"]


def test_a_run_stopped_after_find_gets_no_write(flows, host, owner, tracker, watched,
                                                dispatcher):
    run_id, claim = flows.planning()
    action_id = queue(flows, claim)
    watched.hooks["after_find"] = lambda action: owner_actions.stop(
        owner, flows.ctx("owner"), run_id, reason="enough")
    dispatcher.run_once()
    assert writes(tracker) == []
    assert action_row(host, action_id)["status"] == "cancelled"


def test_a_send_that_a_stop_overtook_is_still_audited(flows, host, owner, watched,
                                                      dispatcher):
    run_id, claim = flows.planning()
    action_id = queue(flows, claim)
    watched.hooks["after_apply"] = lambda action: owner_actions.stop(
        owner, flows.ctx("owner"), run_id, reason="enough")
    dispatcher.run_once()
    assert action_row(host, action_id)["status"] == "cancelled"
    assert audited(host, run_id)[-1] == "sent_after_cancel"


def test_a_failure_that_a_stop_overtook_is_still_audited(flows, host, owner, tracker,
                                                         watched, dispatcher):
    run_id, claim = flows.planning()
    action_id = queue(flows, claim)

    def stop_then_fail(action):
        owner_actions.stop(owner, flows.ctx("owner"), run_id, reason="enough")
        tracker.fault = "drop_reply"

    watched.hooks["before_apply"] = stop_then_fail
    dispatcher.run_once()
    assert (action_row(host, action_id)["status"],
            action_row(host, action_id)["failures"]) == ("cancelled", 0)
    assert audited(host, run_id)[-1] == "failed_after_cancel"


# --- one slot: the newest action wins ------------------------------------------------------

def test_only_the_newest_action_of_a_slot_is_sent(flows, host, tracker, watched, dispatcher):
    run_id, claim = flows.planning()
    old = queue(flows, claim, "draft")
    new = queue(flows, claim, "final")
    drain(dispatcher)
    assert shown(tracker, flows, run_id) == ["final"]
    assert watched.calls == [("find", new), ("apply", new)]
    row = action_row(host, old)
    assert (row["status"], row["last_error"]) == ("cancelled", f"replaced by action {new}")
    assert "action_superseded" in audited(host, run_id)


def test_the_later_of_two_actions_in_one_result_wins(flows, tracker, dispatcher):
    run_id, claim = flows.planning()
    flows.commit(claim, StepResult(actions=(spec("first"), spec("second"))))
    drain(dispatcher)
    assert shown(tracker, flows, run_id) == ["second"]


def test_a_replaced_action_does_not_wait_for_its_backoff(flows, host, clock, tracker,
                                                         dispatcher):
    _, claim = flows.planning()
    old = queue(flows, claim, "draft")
    host.execute("UPDATE aisdlc.intended_action SET next_attempt_at = %s WHERE id = %s",
                 (clock.now() + timedelta(hours=1), old))
    queue(flows, claim, "final")
    drain(dispatcher)
    assert action_row(host, old)["status"] == "cancelled"


def test_a_cancelled_newer_action_replaces_nothing(flows, host, tracker, dispatcher):
    run_id, claim = flows.planning()
    queue(flows, claim, "kept")
    new = queue(flows, claim, "dropped")
    host.execute("UPDATE aisdlc.intended_action SET status = 'cancelled' WHERE id = %s",
                 (new,))
    drain(dispatcher)
    assert shown(tracker, flows, run_id) == ["kept"]


@pytest.mark.parametrize("other", [
    {"target": "item-of-someone-else"}, {"kind": "push"}], ids=["bad_target", "bad_kind"])
def test_a_newer_action_that_cannot_be_sent_replaces_nothing(flows, host, tracker,
                                                             dispatcher, other):
    run_id, claim = flows.planning()
    old = queue(flows, claim, "good")
    queue(flows, claim, "refused", **other)
    dispatcher.run_once()
    assert action_row(host, old)["status"] == "delivered"


@pytest.mark.parametrize("status", ["pending", "set_aside", "delivered"])
def test_any_newer_action_that_is_not_cancelled_replaces(flows, host, watched, dispatcher,
                                                         status):
    """The newer one need not be delivered: its text may be in the tracker all the same."""
    _, claim = flows.planning()
    old = queue(flows, claim, "draft")
    new = queue(flows, claim, "final")
    host.execute("UPDATE aisdlc.intended_action SET status = %s WHERE id = %s",
                 (status, new))
    drain(dispatcher)
    assert action_row(host, old)["status"] == "cancelled"
    assert ("apply", old) not in watched.calls


def test_a_retried_action_that_rework_replaces_is_never_sent(
        flows, host, owner, clock, tracker, watched, dispatcher):
    run_id, claim = flows.planning()
    old = queue(flows, claim, "draft")
    tracker.fault = "down"
    fail_until_set_aside(dispatcher, host, clock, old)
    owner_actions.retry_action(owner, flows.ctx("owner"), old)
    new = queue(flows, flows.claim(run_id), "final")
    tracker.fault = None
    watched.calls.clear()
    drain(dispatcher)
    assert action_row(host, old)["status"] == "cancelled"
    assert action_row(host, new)["status"] == "delivered"
    assert ("apply", old) not in watched.calls
    assert "final" in shown(tracker, flows, run_id)
    assert "draft" not in shown(tracker, flows, run_id)


@pytest.mark.parametrize("earlier_failures", [0, 4])
def test_a_failure_of_a_replaced_action_is_not_counted(flows, host, tracker, watched,
                                                       dispatcher, earlier_failures):
    run_id, claim = flows.planning()
    old = queue(flows, claim, "draft")
    host.execute("UPDATE aisdlc.intended_action SET failures = %s WHERE id = %s",
                 (earlier_failures, old))

    def replace_then_fail(action):
        queue(flows, claim, "final")
        tracker.fault = "down"

    watched.hooks["after_find"] = replace_then_fail
    dispatcher.run_once()
    row = action_row(host, old)
    assert (row["status"], row["failures"]) == ("cancelled", earlier_failures)
    assert flows.run(run_id)["state"] == "planning" and flows.open_blockers(run_id) == []
    assert flows.rows("notice", run_id) == []


def test_a_slot_in_use_is_left_for_later(flows, tracker, watched, make_dispatcher):
    """A newer action arrives while the older one is being sent."""
    run_id, claim = flows.planning()
    queue(flows, claim, "draft")
    first, second = make_dispatcher(), make_dispatcher()
    meanwhile = []

    def arrive(action):
        queue(flows, claim, "final")
        meanwhile.append(second.run_once())

    watched.hooks["before_apply"] = arrive
    first.run_once()
    assert meanwhile == [False]
    drain(second)
    assert shown(tracker, flows, run_id) == ["final"]
    assert writes(tracker) == ["POST", "PUT"]


def test_another_slot_does_not_wait(flows, watched, make_dispatcher):
    _, claim = flows.planning()
    queue(flows, claim, "plan text")
    first, second = make_dispatcher(), make_dispatcher()
    meanwhile = []

    def arrive(action):
        queue(flows, claim, "change text", slot="change")
        meanwhile.append(second.run_once())

    watched.hooks["before_apply"] = arrive
    first.run_once()
    assert meanwhile == [True]


@pytest.mark.parametrize("ending", ["delivered", "failed", "crashed"])
def test_the_slot_is_free_again_after_any_ending(flows, host, tracker, watched,
                                                 dispatcher, ending):
    _, claim = flows.planning()
    queue(flows, claim)

    def crash(action):
        raise KeyError("a bug")

    if ending == "failed":
        tracker.fault = "down"
    if ending == "crashed":
        watched.hooks["before_find"] = crash
        with pytest.raises(KeyError):
            dispatcher.run_once()
    else:
        dispatcher.run_once()
    held = host.execute(
        "SELECT count(*) AS n FROM pg_locks WHERE locktype = 'advisory' AND database ="
        " (SELECT oid FROM pg_database WHERE datname = current_database())").fetchone()
    assert held["n"] == 0


def test_an_unexpected_error_is_not_a_recorded_failure(flows, host, watched, dispatcher):
    _, claim = flows.planning()
    action_id = queue(flows, claim)

    def crash(action):
        raise KeyError("a bug")

    watched.hooks["before_find"] = crash
    with pytest.raises(KeyError):
        dispatcher.run_once()
    row = action_row(host, action_id)
    assert (row["status"], row["failures"]) == ("pending", 0)


# --- failures, backoff and setting aside (FR-010) -----------------------------------------

def test_the_waits_are_1_2_4_and_8_seconds(flows, host, clock, tracker, dispatcher):
    _, claim = flows.planning()
    action_id = queue(flows, claim)
    tracker.fault = "down"
    for failures, wait in enumerate((1, 2, 4, 8), start=1):
        assert dispatcher.run_once() is True
        row = action_row(host, action_id)
        assert (row["status"], row["failures"]) == ("pending", failures)
        assert row["next_attempt_at"] == clock.now() + timedelta(seconds=wait)
        assert "503" in row["last_error"] and row["lease_expires_at"] is None
        clock.advance(seconds=wait - 0.5)
        assert dispatcher.run_once() is False
        clock.advance(seconds=0.5)


def test_the_fifth_failure_sets_the_action_aside_and_parks_the_run(
        flows, host, clock, tracker, dispatcher):
    run_id, claim = flows.planning()
    action_id = queue(flows, claim)
    tracker.fault = "down"
    fail_until_set_aside(dispatcher, host, clock, action_id)
    run = flows.run(run_id)
    assert (run["state"], run["parked_from"]) == ("parked", "planning")
    assert "503" in run["reason"] and "server text" not in run["reason"]
    (blocker,) = flows.rows("run_blocker", run_id)
    assert (blocker["kind"], blocker["ref"]) == ("set_aside_action", str(action_id))
    assert flows.open_jobs(run_id) == []
    (notice,) = flows.rows("notice", run_id)
    assert str(action_id) in notice["message"]
    assert action_row(host, action_id)["failures"] == 5
    assert audited(host, run_id)[-1] == "action_set_aside"


def test_the_notice_never_repeats_what_the_step_chose(flows, host, clock, tracker,
                                                      dispatcher):
    run_id, claim = flows.planning()
    action_id = queue(flows, claim, "step body", kind="@everyone", slot="step slot")
    fail_until_set_aside(dispatcher, host, clock, action_id)
    message = flows.rows("notice", run_id)[0]["message"]
    assert "@everyone" not in message and "step" not in message


def test_a_service_that_stays_down_gives_one_notice_and_no_second_park(
        flows, host, clock, tracker, dispatcher):
    run_id, claim = flows.planning()
    action_id = queue(flows, claim)
    tracker.fault = "down"
    fail_until_set_aside(dispatcher, host, clock, action_id)
    for _ in range(10):
        dispatcher.run_once()
        clock.advance(seconds=60)
    assert len(flows.rows("notice", run_id)) == 1
    assert flows.rows("notice", run_id)[0]["comment_status"] == "failed"
    assert flows.open_blockers(run_id) == ["set_aside_action"]
    assert [a["status"] for a in flows.rows("intended_action", run_id)] == [
        "set_aside", "set_aside"]


def test_a_retry_after_recovery_gives_one_effect_and_the_run_resumes(
        flows, host, owner, clock, tracker, dispatcher):
    run_id, claim = flows.planning()
    action_id = queue(flows, claim)
    tracker.fault = "down"
    fail_until_set_aside(dispatcher, host, clock, action_id)
    tracker.fault = None
    owner_actions.retry_action(owner, flows.ctx("owner"), action_id)
    assert flows.run(run_id)["state"] == "planning"
    drain(dispatcher)
    assert action_row(host, action_id)["status"] == "delivered"
    assert shown(tracker, flows, run_id).count("hello") == 1
    assert len(flows.open_jobs(run_id)) == 1


def test_a_second_setting_aside_after_a_retry_gives_a_new_notice(
        flows, host, owner, clock, tracker, dispatcher):
    run_id, claim = flows.planning()
    action_id = queue(flows, claim)
    tracker.fault = "down"
    fail_until_set_aside(dispatcher, host, clock, action_id)
    drain(dispatcher)
    owner_actions.retry_action(owner, flows.ctx("owner"), action_id)
    fail_until_set_aside(dispatcher, host, clock, action_id)
    mine = [n for n in flows.rows("notice", run_id) if str(action_id) in n["message"]]
    assert len(mine) == 2


def test_a_final_run_stays_final_and_its_action_can_be_retried(
        flows, host, owner, clock, tracker, dispatcher):
    run_id, claim = flows.planning()
    action_id = queue(flows, claim)
    flows.walk(claim, "shadow_complete")
    tracker.fault = "down"
    fail_until_set_aside(dispatcher, host, clock, action_id)
    assert flows.run(run_id)["state"] == "shadow_complete"
    assert flows.rows("run_blocker", run_id) == []
    last = host.execute("SELECT detail FROM aisdlc.audit_entry WHERE run_id = %s"
                        " ORDER BY seq DESC LIMIT 1", (run_id,)).fetchone()["detail"]
    assert last["to"] is None  # the log must not say it was parked
    assert len(flows.rows("notice", run_id)) == 1
    drain(dispatcher)
    tracker.fault = None
    owner_actions.retry_action(owner, flows.ctx("owner"), action_id)
    drain(dispatcher)
    assert action_row(host, action_id)["status"] == "delivered"
    assert flows.run(run_id)["state"] == "shadow_complete"
    assert shown(tracker, flows, run_id) == ["hello"]


def test_an_already_parked_run_gains_the_cause(flows, host, clock, tracker, dispatcher):
    run_id, claim = flows.planning()
    action_id = queue(flows, claim)
    flows.park(claim, "step")
    tracker.fault = "down"
    for _ in range(40):
        dispatcher.run_once()
        clock.advance(seconds=60)
    assert action_row(host, action_id)["status"] == "set_aside"
    assert flows.open_blockers(run_id) == ["step", "set_aside_action"]
    assert flows.run(run_id)["parked_from"] == "planning"


def test_a_reply_lost_after_the_write_is_delivered_on_the_next_try(
        flows, host, clock, tracker, watched, dispatcher):
    run_id, claim = flows.planning()
    action_id = queue(flows, claim)

    def lose_the_reply(action):
        tracker.fault = "drop_reply"

    watched.hooks["after_find"] = lose_the_reply
    dispatcher.run_once()
    tracker.fault = None
    clock.advance(seconds=1)
    drain(dispatcher)
    row = action_row(host, action_id)
    assert (row["status"], row["failures"], row["last_error"]) == ("delivered", 1, None)
    assert shown(tracker, flows, run_id) == ["hello"] and writes(tracker) == ["POST"]


def test_a_slow_tracker_is_a_counted_failure(flows, host, tracker, make_dispatcher):
    _, claim = flows.planning()
    action_id = queue(flows, claim)
    tracker.fault = "silent"
    slow = make_dispatcher(dict.fromkeys(KINDS, TrackerComments(tracker.url, timeout=0.5)))
    slow.run_once()
    assert action_row(host, action_id)["failures"] == 1


def test_a_kind_without_a_handler_is_a_counted_failure(flows, host, tracker, dispatcher):
    _, claim = flows.planning()
    action_id = queue(flows, claim, kind="push")
    dispatcher.run_once()
    row = action_row(host, action_id)
    assert (row["failures"], row["last_error"]) == (1, "no handler for this kind")
    assert tracker.requests == []


class Answers:
    """A handler whose outside system gives back `ref`."""

    def __init__(self, ref) -> None:
        self.ref = ref

    def slot(self, action):
        return f"answers:{action.id}"

    def find(self, action):
        return None

    def apply(self, action, existing):
        return self.ref


@pytest.mark.parametrize("ref", ["a\x00b", "x" * 501, "", "\ud800", 7],
                         ids=["nul", "long", "empty", "surrogate", "number"])
def test_a_reference_that_cannot_be_saved_is_a_counted_failure(flows, host,
                                                               make_dispatcher, ref):
    _, claim = flows.planning()
    action_id = queue(flows, claim)
    make_dispatcher(dict.fromkeys(KINDS, Answers(ref))).run_once()
    row = action_row(host, action_id)
    assert (row["status"], row["failures"]) == ("pending", 1)
    assert "reference" in row["last_error"]


# --- the tick and the process -------------------------------------------------------------

def test_the_tick_sends_the_approval_reminder(flows, clock, tracker, dispatcher):
    run_id = flows.waiting("plan")
    clock.advance(hours=4)
    assert dispatcher.tick() is True
    assert len(flows.rows("notice", run_id)) == 1
    assert len(tracker.bodies(flows.run(run_id)["tracker_item_id"])) == 1


def test_the_tick_does_nothing_while_the_switch_is_active(flows, clock, dispatcher,
                                                          state_dir):
    run_id = flows.waiting("plan")
    clock.advance(hours=80)
    set_latch(state_dir)
    assert dispatcher.tick() is False
    assert flows.rows("notice", run_id) == []


def test_run_ticks_until_told_to_stop(flows, host, clock, dispatcher):
    run_id = flows.waiting("plan")
    clock.advance(hours=4)
    dispatcher.idle_seconds = 0.05
    stop = threading.Event()
    thread = threading.Thread(target=dispatcher.run, args=(stop,), daemon=True)
    thread.start()
    try:
        wait_for(lambda: flows.rows("notice", run_id)
                 and flows.rows("notice", run_id)[0]["comment_status"] == "delivered")
    finally:
        stop.set()
        thread.join(10)
    assert not thread.is_alive()


def wait_for(done, timeout: float = 10) -> None:
    deadline = time.monotonic() + timeout
    while not done():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.05)


def with_tracker(env_dir, url: str) -> None:
    path = env_dir / ".env.host"
    kept = [line for line in path.read_text().splitlines()
            if not line.startswith("AISDLC_TRACKER_URL=")]
    path.write_text("".join(f"{line}\n" for line in [*kept, f"AISDLC_TRACKER_URL={url}"]))


def test_the_executor_is_built_from_the_host_settings(env_dir, clean_database, tracker,
                                                      anchor):
    with_tracker(env_dir, tracker.url)
    anchor.intent(999, "0" * 64)  # a commit that never happened
    with dispatching.open_dispatcher(load_settings("host", env_dir)) as made:
        assert [(e.seq, e.status) for e in anchor.read()] == [(999, "aborted")]
        assert made.ctx.role == "dispatcher" and set(made.handlers) == set(KINDS)
        assert {h.timeout for h in made.handlers.values()} == {10}
        opened = made.conn
    assert opened.closed


def test_the_executor_needs_a_tracker_address(env_dir, clean_database):
    with_tracker(env_dir, "")
    with pytest.raises(ConfigError, match="AISDLC_TRACKER_URL"):
        with dispatching.open_dispatcher(load_settings("host", env_dir)):
            pass


def test_the_executor_does_nothing_without_the_start_signal(monkeypatch):
    def opened(*args):
        raise AssertionError("settings were read before the start signal")

    monkeypatch.setattr(dispatching, "load_settings", opened)
    assert dispatching.main(io.BytesIO(b"")) == 0


def test_the_executor_loads_only_the_host_settings_file(env_dir, clean_database, tracker,
                                                        monkeypatch):
    with_tracker(env_dir, tracker.url)
    asked = []

    def load(role, directory):
        asked.append((role, str(directory)))
        return load_settings(role, directory)

    monkeypatch.setenv("AISDLC_ENV_DIR", str(env_dir))
    monkeypatch.setattr(dispatching, "load_settings", load)
    monkeypatch.setattr(Dispatcher, "run", lambda self, stop: None)
    assert dispatching.main(io.BytesIO(b"start executor-abc\n")) == 0
    assert asked == [("host", str(env_dir))]


def test_a_supervised_executor_delivers(env_dir, settings, flows, tracker, switch,
                                        state_dir, monkeypatch):
    with_tracker(env_dir, tracker.url)
    monkeypatch.setenv("AISDLC_ENV_DIR", str(env_dir))
    run_id, claim = flows.planning()
    action_id = queue(flows, claim)
    registry = Registry(state_dir)
    supervisor = Supervisor(registry, [sys.executable, "-m", "aisdlc.outbox.dispatcher"],
                            check_switch=switch.file_state, restart_delay=0.1)
    stop = threading.Event()
    thread = threading.Thread(target=supervisor.run, args=(stop,), daemon=True)
    thread.start()
    try:
        with connect(settings["host"]) as watching:
            wait_for(lambda: action_row(watching, action_id)["status"] == "delivered",
                     timeout=30)
        assert [e.kind for e in registry.read().entries] == ["executor"]
    finally:
        stop.set()
        thread.join(20)
    assert registry.read().entries == ()
    assert shown(tracker, flows, run_id) == ["hello"]


def test_the_executor_module_exits_cleanly_when_its_pipe_closes_before_the_start():
    done = subprocess.run([sys.executable, "-m", "aisdlc.outbox.dispatcher"],
                          stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
    assert done.returncode == 0, done.stderr
