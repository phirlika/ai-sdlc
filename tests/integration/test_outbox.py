"""T041, and the handler part of T021: the action handler contract and tracker comments
(contracts/ports.md "Action handler", research.md R5).

A small tracker in this process stands in for the fake tracker service (T030). It serves
the protocol set out in `outbox/tracker_comment.py`.
"""

from __future__ import annotations

import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote

import pytest

from aisdlc.core.config import Limits
from aisdlc.outbox.handler import Action, DeliveryError
from aisdlc.outbox.tracker_comment import TrackerComments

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
