"""FR-024: the local notice is the record; its comment goes through the outbox."""

from __future__ import annotations

import socket

import pytest

from aisdlc.core.types import NoticeSpec, StepResult
from aisdlc.notices import service
from aisdlc.outbox.dispatcher import Dispatcher
from aisdlc.outbox.tracker_comment import KINDS, TrackerComments

pytestmark = pytest.mark.integration


def comments(flows, run_id):
    return [a for a in flows.rows("intended_action", run_id) if a["kind"] == "notice_comment"]


def test_a_notice_is_saved_with_a_comment_action(flows, host, clock):
    run_id, _ = flows.planning()
    assert service.add(host, clock, run_id, "cause-1", "please look") is True
    (notice,) = flows.rows("notice", run_id)
    (comment,) = comments(flows, run_id)
    assert (notice["message"], notice["comment_status"], notice["created_at"]) == (
        "please look", "pending", clock.now())
    assert (comment["status"], comment["target"]) == (
        "pending", flows.run(run_id)["tracker_item_id"])
    assert comment["content"] == {"body": "please look", "slot": "cause-1",
                                  "notice_id": notice["id"]}


def test_one_cause_gives_one_notice_and_one_comment(flows, host, clock):
    run_id, _ = flows.planning()
    service.add(host, clock, run_id, "cause-1", "first")
    assert service.add(host, clock, run_id, "cause-1", "second") is False
    assert [n["message"] for n in flows.rows("notice", run_id)] == ["first"]
    assert len(comments(flows, run_id)) == 1


def test_a_step_result_notice_also_gets_a_comment(flows):
    run_id, claim = flows.planning()
    flows.commit(claim, StepResult(notices=(NoticeSpec("cause-1", "look"),)))
    assert len(flows.rows("notice", run_id)) == 1
    assert len(comments(flows, run_id)) == 1


def test_a_failed_comment_changes_only_the_notice_status(flows, host, clock):
    run_id, _ = flows.planning()
    service.add(host, clock, run_id, "cause-1", "look")
    before = flows.run(run_id)
    notice_id = flows.rows("notice", run_id)[0]["id"]
    service.set_comment_status(host, notice_id, "failed")
    assert flows.rows("notice", run_id)[0]["comment_status"] == "failed"
    assert (flows.run(run_id), flows.open_blockers(run_id)) == (before, [])
    assert (len(flows.rows("notice", run_id)), len(comments(flows, run_id))) == (1, 1)


def test_with_the_tracker_down_one_cause_gives_one_notice_and_parks_nothing(
        flows, host, clock, settings):
    run_id, _ = flows.planning()
    service.add(host, clock, run_id, "cause-1", "look")
    before = flows.run(run_id)
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        down = TrackerComments(f"http://127.0.0.1:{free.getsockname()[1]}", timeout=1)
    dispatcher = Dispatcher(host, flows.ctx("dispatcher"), dict.fromkeys(KINDS, down),
                            limits=settings["host"].limits)
    for _ in range(8):
        dispatcher.run_once()
        clock.advance(seconds=60)
    (notice,) = flows.rows("notice", run_id)
    (comment,) = comments(flows, run_id)
    assert (notice["message"], notice["comment_status"]) == ("look", "failed")
    assert (comment["status"], comment["failures"]) == ("set_aside", 5)
    assert (flows.run(run_id), flows.open_blockers(run_id)) == (before, [])
