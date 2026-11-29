"""T030: the fake tracker service (contracts/ports.md "Fake tracker"). It serves the protocol
set out in `outbox/tracker_comment.py` from a separate process with an on-disk store.
"""

from __future__ import annotations

import http.client
import json
import os
import select
import signal
import socket
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote

import pytest

from aisdlc.outbox.handler import Action, DeliveryError
from aisdlc.outbox.tracker_comment import TrackerComments

ITEM = "team/repo #7?"  # every character here must survive the path
COMMAND = [sys.executable, "-m", "aisdlc.fakes.tracker_service"]


class Service:
    """The service as its own process, on a port that it picks."""

    def __init__(self, store, *flags: str, port: int = 0) -> None:
        self.process = subprocess.Popen(
            [*COMMAND, "--store", str(store), "--port", str(port), *flags],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        ready, _, _ = select.select([self.process.stdout], [], [], 20)
        line = self.process.stdout.readline() if ready else ""
        if "listening on http://" not in line:
            self.process.kill()
            pytest.fail(f"the service did not start: {self.process.communicate()[1]}")
        self.url = line.split()[-1]
        self.port = int(self.url.rsplit(":", 1)[1])

    def stop(self, how: int = signal.SIGKILL) -> int:
        if self.process.poll() is None:
            self.process.send_signal(how)
        self.process.communicate(timeout=20)
        return self.process.returncode


@pytest.fixture
def start(tmp_path):
    started = []

    def factory(*flags: str, store=None, port: int = 0) -> Service:
        started.append(Service(store or tmp_path / "tracker.json", *flags, port=port))
        return started[-1]

    yield factory
    for service in started:
        service.stop()


def send(service: Service, method: str, path: str, body: bytes | None = None,
         headers: dict | None = None) -> tuple[int, object]:
    connection = http.client.HTTPConnection("127.0.0.1", service.port, timeout=10)
    try:
        connection.request(method, path, body, headers or {})
        response = connection.getresponse()
        return response.status, json.loads(response.read())
    finally:
        connection.close()


def comments_path(item: str = ITEM) -> str:
    return f"/items/{quote(item, safe='')}/comments"


def post(service: Service, text: str, item: str = ITEM) -> str:
    status, reply = send(service, "POST", comments_path(item),
                         json.dumps({"body": text}).encode())
    assert status == 201
    return reply["id"]


def listed(service: Service, item: str = ITEM) -> list[dict]:
    status, reply = send(service, "GET", comments_path(item))
    assert status == 200
    return reply["comments"]


def bodies(service: Service, item: str = ITEM) -> list[str]:
    return [c["body"] for c in listed(service, item)]


def action(body: str = "hello") -> Action:
    return Action(id=1, run_id=1, work_item_id="main", kind="tracker_comment",
                  target="run_item", tracker_item_id=ITEM,
                  content={"slot": "plan", "body": body})


def deliver(handler: TrackerComments, one: Action) -> str:
    return handler.apply(one, handler.find(one))


def shown(service: Service) -> list[str]:
    """The comments without their markers."""
    return [body.split("\n", 1)[1] for body in bodies(service)]


# --- the protocol ----------------------------------------------------------------------------

def test_comments_are_listed_by_item_in_the_order_made(start):
    service = start()
    assert listed(service) == []
    first, second = post(service, "one"), post(service, "two")
    post(service, "elsewhere", item="team")
    assert first != second
    assert listed(service) == [{"id": first, "body": "one"}, {"id": second, "body": "two"}]
    assert bodies(service, "team") == ["elsewhere"]


def test_encoded_and_plain_spellings_name_the_same_item(start):
    service = start()
    post(service, "one", item="item")
    status, reply = send(service, "GET", "/items/it%65m/comments")
    assert status == 200 and [c["body"] for c in reply["comments"]] == ["one"]


def test_a_put_changes_only_the_comment_it_names(start):
    service = start()
    first, second = post(service, "one"), post(service, "two")
    status, reply = send(service, "PUT", f"{comments_path()}/{first}", b'{"body": "new"}')
    assert (status, reply["id"]) == (200, first)
    assert listed(service) == [{"id": first, "body": "new"}, {"id": second, "body": "two"}]


def test_a_put_cannot_reach_another_items_comment(start):
    service = start()
    other = post(service, "theirs", item="other")
    status, _ = send(service, "PUT", f"{comments_path()}/{other}", b'{"body": "mine"}')
    assert status == 404
    assert bodies(service, "other") == ["theirs"] and bodies(service) == []


@pytest.mark.parametrize("method, path", [
    ("GET", "/"), ("GET", "/items/a"), ("GET", "/items//comments"),
    ("GET", "/items/a/labels"),
    ("GET", "/things/a/comments"), ("GET", "/items/a/comments/c1"),
    ("POST", "/items/a/comments/c1"), ("PUT", "/items/a/comments"),
    ("PUT", "/items/a/comments/c1/more"),
])
def test_a_path_outside_the_protocol_is_not_found(start, method, path):
    service = start()
    status, _ = send(service, method, path, None if method == "GET" else b'{"body": "x"}')
    assert status == 404
    assert bodies(service, "a") == []


@pytest.mark.parametrize("sent", [
    None, b"", b"not json", b"[1]", b"{}", b'{"body": 3}', b'{"body": ""}', b"[" * 100_000,
], ids=["none", "empty", "text", "list", "no-body", "number", "blank", "too-deep"])
def test_a_write_without_a_text_body_is_refused(start, sent):
    service = start()
    status, _ = send(service, "POST", comments_path(), sent)
    assert status == 400
    assert bodies(service) == []


@pytest.mark.parametrize("length, expected", [("many", 400), ("-1", 400), ("999999999", 413)])
def test_a_bad_or_huge_length_is_refused_without_waiting_for_it(start, length, expected):
    service = start()
    connection = http.client.HTTPConnection("127.0.0.1", service.port, timeout=5)
    try:
        connection.putrequest("POST", comments_path())
        connection.putheader("Content-Length", length)
        connection.endheaders()
        assert connection.getresponse().status == expected
    finally:
        connection.close()
    assert bodies(service) == []


def test_writes_made_at_once_all_stay(start, tmp_path):
    service = start()
    with ThreadPoolExecutor(8) as pool:
        made = list(pool.map(lambda n: post(service, f"c{n}"), range(40)))
    assert len(set(made)) == 40
    service.stop()
    assert sorted(bodies(start())) == sorted(f"c{n}" for n in range(40))


def test_it_listens_on_this_machine_only(start):
    service = start()
    assert service.url == f"http://127.0.0.1:{service.port}"
    done = subprocess.run([*COMMAND, "--help"], capture_output=True, text=True, timeout=30)
    assert "--host" not in done.stdout


# --- the store -------------------------------------------------------------------------------

def test_comments_and_ids_survive_a_kill(start):
    service = start()
    first = post(service, "kept")
    service.stop(signal.SIGKILL)
    again = start()
    assert listed(again) == [{"id": first, "body": "kept"}]
    assert post(again, "later") != first


def test_the_store_directory_is_made(start, tmp_path):
    store = tmp_path / "not" / "yet" / "tracker.json"
    post(start(store=store), "hello")
    assert store.exists()


@pytest.mark.parametrize("text", [
    "{half", "[]", '{"next": 1}', '{"next": "1", "items": {}}',
    '{"next": 1, "items": {"a": [{"id": "c1"}]}}',
], ids=["torn", "list", "no-items", "bad-next", "no-body"])
def test_a_store_it_cannot_read_is_left_as_it_is(tmp_path, text):
    """Starting empty would hide the comments that were there, duplicates among them."""
    store = tmp_path / "tracker.json"
    store.write_text(text)
    done = subprocess.run([*COMMAND, "--store", str(store), "--port", "0"],
                          capture_output=True, text=True, timeout=30)
    assert done.returncode == 1 and "store" in done.stderr
    assert "listening" not in done.stdout
    assert store.read_text() == text


def test_a_write_that_cannot_be_saved_is_not_confirmed_or_kept(start, tmp_path):
    if os.geteuid() == 0:
        pytest.skip("root may write to a read-only directory")
    directory = tmp_path / "store"
    directory.mkdir()
    service = start(store=directory / "tracker.json")
    post(service, "saved")
    directory.chmod(0o500)
    try:
        status, _ = send(service, "POST", comments_path(), b'{"body": "lost"}')
        assert status == 500
        assert bodies(service) == ["saved"]
    finally:
        directory.chmod(0o700)


# --- how it is started and ended -------------------------------------------------------------

def test_it_ends_cleanly_when_interrupted(start):
    assert start().stop(signal.SIGINT) == 0


def test_a_port_in_use_is_an_error(tmp_path):
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        done = subprocess.run(
            [*COMMAND, "--store", str(tmp_path / "t.json"),
             "--port", str(taken.getsockname()[1])],
            capture_output=True, text=True, timeout=30)
    assert done.returncode == 1 and "cannot listen" in done.stderr


@pytest.mark.parametrize("seconds", ["-1", "0", "nan", "inf", "soon"])
def test_slow_needs_a_sensible_number_of_seconds(tmp_path, seconds):
    done = subprocess.run([*COMMAND, "--store", str(tmp_path / "t.json"), "--port", "0",
                           f"--slow={seconds}"], capture_output=True, text=True, timeout=30)
    assert done.returncode == 2, done.stderr


def test_the_defaults_are_the_example_address_and_the_state_directory():
    from aisdlc.fakes import tracker_service

    args = tracker_service.build_parser().parse_args([])
    assert (args.port, str(args.store)) == (8765, ".state/fake-tracker.json")
    assert (args.down, args.slow, args.drop_reply) == (False, None, False)
    # Past the dispatcher's 10 s limit, so a bare --slow makes each request time out.
    assert tracker_service.build_parser().parse_args(["--slow"]).slow == 30


# --- the client against the service ----------------------------------------------------------

def test_the_dispatchers_client_posts_once_then_updates_in_place(start):
    service = start()
    handler = TrackerComments(service.url, timeout=5)
    ref = deliver(handler, action("draft"))
    assert deliver(handler, action("draft")) == ref
    assert deliver(handler, action("final")) == ref
    assert shown(service) == ["final"]


# --- the faults -------------------------------------------------------------------------------

def test_down_refuses_every_request_and_changes_nothing(start):
    service = start()
    post(service, "before")
    service.stop()
    down = start("--down")
    for method, path in [("GET", comments_path()), ("POST", comments_path()),
                         ("PUT", f"{comments_path()}/c1")]:
        status, _ = send(down, method, path, b'{"body": "x"}')
        assert status == 503
    with pytest.raises(DeliveryError, match="503"):
        deliver(TrackerComments(down.url, timeout=5), action())
    down.stop()
    assert bodies(start()) == ["before"]


def test_slow_delays_each_request_and_still_serves_it(start):
    service = start("--slow", "0.5")
    began = time.monotonic()
    deliver(TrackerComments(service.url, timeout=5), action())
    assert time.monotonic() - began >= 1  # the list, then the post
    assert shown(service) == ["hello"]


def test_slow_past_the_clients_limit_fails_the_delivery(start):
    service = start("--slow", "3")
    with pytest.raises(DeliveryError):
        TrackerComments(service.url, timeout=0.3).find(action())


def test_a_write_still_lands_after_a_slow_clients_limit(start):
    """As a real service might: `find` must then recover it."""
    service = start("--slow", "0.8")
    with pytest.raises(DeliveryError):
        TrackerComments(service.url, timeout=0.2).apply(action(), None)
    assert shown(service) == ["hello"]  # this list is slow too, so the write has landed


def test_one_slow_request_does_not_hold_up_another(start):
    service = start("--slow", "1")
    began = time.monotonic()
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(lambda _: listed(service), range(4)))
    assert time.monotonic() - began < 3


@pytest.mark.parametrize("method", ["POST", "PUT"])
def test_drop_reply_applies_the_write_and_says_nothing(start, method):
    service = start()
    ref = post(service, "old")
    service.stop()
    dropping = start("--drop-reply")
    path = comments_path() + (f"/{ref}" if method == "PUT" else "")
    with pytest.raises(http.client.RemoteDisconnected):
        send(dropping, method, path, b'{"body": "new"}')
    assert bodies(dropping) == (["new"] if method == "PUT" else ["old", "new"])


def test_drop_reply_still_answers_a_write_it_refuses(start):
    """Only an applied write loses its reply."""
    status, _ = send(start("--drop-reply"), "POST", comments_path(), b"{}")
    assert status == 400


def test_after_a_dropped_reply_find_recovers_the_comment(start):
    service = start("--drop-reply")
    handler = TrackerComments(service.url, timeout=5)
    with pytest.raises(DeliveryError):
        deliver(handler, action())
    deliver(handler, action())  # found, unchanged, so nothing is written
    assert shown(service) == ["hello"]


def test_the_break_exercise_gives_a_duplicate(start, monkeypatch):
    """quickstart.md "Break exercise": without `find`, a dropped reply leaves two comments."""
    monkeypatch.setenv("AISDLC_TEST_MODE", "1")
    monkeypatch.setenv("AISDLC_BREAK", "skip_find_comment")
    service = start("--drop-reply")
    handler = TrackerComments(service.url, timeout=5)
    for _ in range(2):
        with pytest.raises(DeliveryError):
            deliver(handler, action())
    assert shown(service) == ["hello", "hello"]


def test_it_restarts_on_the_same_port_without_the_fault(start):
    """The recovery in quickstart.md "Service down": same address, same store."""
    down = start("--down")
    handler = TrackerComments(down.url, timeout=5)
    with pytest.raises(DeliveryError):
        deliver(handler, action())
    down.stop()
    healthy = start(port=down.port)
    deliver(handler, action())
    assert shown(healthy) == ["hello"]
