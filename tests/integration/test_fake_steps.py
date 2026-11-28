"""T036: every script, run in real step runners through the graph and the commit paths.

Together the scripts must make every move in lifecycle.md. Moves into and out of a waiting
state other than the human decision belong to the owner and the dispatcher, not to a step,
and are tested with those (T023, T024).
"""

from __future__ import annotations

import pytest

from aisdlc.approvals import decisions
from aisdlc.core import owner_actions, transitions
from aisdlc.fakes import steps
from aisdlc.graph import build
from aisdlc.queue.claim import claim_next
from aisdlc.queue.intake import submit
from aisdlc.runner.host import StepHost
from aisdlc.safety.registry import Registry
from aisdlc.safety.watchdog import Watchdog
from aisdlc.worker import attempts
from tests.integration.test_step_runner import refuse_all

pytestmark = pytest.mark.integration

FINAL_STATE = {
    "medium_plan": "shadow_complete",
    "clarified_shadow": "shadow_complete",
    "change": "merged",
    "rework": "merged",
    "release": "released",
    "rollback": "rolled_back",
    "parks": "released",
    "gives_up": "stopped",
}
# The gates each script has rejected once before it is approved.
REJECTS = {"medium_plan": {"plan"}, "rework": {"change"}}


@pytest.fixture
def drive(host, owner, flows, switch, state_dir, open_connection):
    """Run one script to its end, deciding and resuming as the owner would. Returns the
    moves made and the states the run parked from."""
    step_host = StepHost(Registry(state_dir), owner="executor-test",
                         check_switch=switch.file_state)
    saver = build.open_checkpointer(open_connection("host"))
    watchdog = Watchdog(Registry(state_dir), "executor-test",
                        time_limit=flows.limits.step_time_limit_seconds,
                        interval=flows.limits.watchdog_interval_seconds)

    def go(name: str, rejects=frozenset()):
        run_id = submit(host, flows.ctx("intake"), item=f"fake-{name}-{len(rejects)}",
                        delivery_id="d", repository="lab/repo", script=name,
                        scripts=steps.release_declarations()).run_id
        moves, parked_from, to_reject = [], [], set(rejects)

        def seen(before):
            after = flows.run(run_id)["state"]
            if after != before:
                moves.append((before, after))

        real = attempts.commit_step

        def commit(conn, ctx, claim, snapshot, result, **kwargs):
            after = real(conn, ctx, claim, snapshot, result, **kwargs)
            if after.state != snapshot.state:
                moves.append((snapshot.state, after.state))
            return after

        with pytest.MonkeyPatch.context() as patch:
            # Steps are committed by their attempts, decisions by the graph.
            patch.setattr(build, "commit_step", commit)
            patch.setattr(attempts, "commit_step", commit)
            for _ in range(40):
                run = flows.run(run_id)
                if run["is_final"]:
                    return run_id, moves, parked_from
                if run["state"] == "parked":
                    parked_from.append(run["parked_from"])
                    owner_actions.resume(owner, flows.ctx("owner"), run_id)
                    seen("parked")
                    continue
                gate = transitions.WAITING.get(run["state"])
                if gate and any(a["status"] == "waiting"
                                for a in flows.rows("approval", run_id)):
                    (waiting,) = [a for a in flows.rows("approval", run_id)
                                  if a["status"] == "waiting"]
                    extra = {}
                    decide = decisions.approve
                    if gate in to_reject:
                        to_reject.remove(gate)
                        decide, extra = decisions.reject, {"reason": "not yet"}
                    decide(owner, flows.ctx("owner"), run_id, gate=gate,
                           fingerprint=waiting["fingerprint"], approver="ada", **extra)
                claim = claim_next(host, switch, flows.limits, "w1")
                assert claim is not None and claim.run_id == run_id
                performer = attempts.StepAttempts(
                    host, flows.ctx("worker"), claim, limits=flows.limits,
                    run_step=step_host.run, handle=refuse_all, watchdog=watchdog,
                    connect=lambda: open_connection("host"))
                build.advance(host, flows.ctx("worker"), claim, checkpointer=saver,
                              step_ref=steps.step_ref, perform_step=performer.perform)
        raise AssertionError(f"{name} did not end: {flows.run(run_id)['state']}")

    return go


def test_every_script_has_an_expected_end():
    assert set(FINAL_STATE) == set(steps.SCRIPTS)


@pytest.mark.parametrize("name", sorted(FINAL_STATE))
def test_a_script_runs_to_its_end(drive, flows, name):
    run_id, _, _ = drive(name, REJECTS.get(name, frozenset()))
    assert flows.run(run_id)["state"] == FINAL_STATE[name]
    assert flows.open_jobs(run_id) == []
    assert flows.open_blockers(run_id) == []


def test_together_the_scripts_make_every_move_in_the_lifecycle(drive):
    made, parked_from = set(), set()
    for name in steps.SCRIPTS:
        _, moves, parks = drive(name, REJECTS.get(name, frozenset()))
        made |= set(moves)
        parked_from |= set(parks)
    forward = {(source, target) for source, targets in transitions._TABLE.items()
               for target in targets}
    assert forward - made == set()
    stepped = set(transitions._TABLE) - set(transitions.WAITING)
    assert parked_from == stepped
    assert {(s, "parked") for s in stepped} <= made
    assert {("parked", s) for s in stepped} <= made
    assert any(target == "stopped" for _, target in made)


def test_medium_plan_gives_one_tracker_comment(drive, flows):
    run_id, moves, _ = drive("medium_plan")
    assert moves[-1] == ("awaiting_plan_approval", "shadow_complete")
    (action,) = flows.rows("intended_action", run_id)
    assert action["kind"] == "tracker_comment"


def test_a_reworked_plan_has_a_new_fingerprint_and_updates_the_same_comment(drive, flows):
    run_id, _, _ = drive("medium_plan", {"plan"})
    approvals = flows.rows("approval", run_id)
    assert [a["status"] for a in approvals] == ["rejected", "approved"]
    assert approvals[0]["fingerprint"] != approvals[1]["fingerprint"]
    comments = flows.rows("intended_action", run_id)
    assert [c["fingerprint"] for c in comments] == [a["fingerprint"] for a in approvals]
    assert {(c["work_item_id"], c["content"]["slot"]) for c in comments} == {("main", "plan")}


@pytest.mark.parametrize("name, gate", [("medium_plan", "plan"), ("change", "change"),
                                        ("release", "change"), ("rollback", "change"),
                                        ("parks", "change")])
def test_a_script_still_ends_when_a_review_is_rejected(drive, flows, name, gate):
    run_id, _, _ = drive(name, {gate})
    assert flows.run(run_id)["state"] == FINAL_STATE[name]
