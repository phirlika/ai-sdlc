"""FR-010 to FR-012: what parks a run, and what lets it leave (T024)."""

from __future__ import annotations

import pytest

from aisdlc.approvals.decisions import approve
from aisdlc.approvals.timers import tick
from aisdlc.core.commit import CommitRefused
from aisdlc.core.owner_actions import resume, retry_action, stop
from aisdlc.core.types import StepResult
from aisdlc.safety.switch import LATCH_NAME

pytestmark = pytest.mark.integration

RESUMABLE = ("rate_limit", "format_version", "step", "step_failure")


@pytest.fixture
def owner_ctx(flows):
    return flows.ctx("owner")


def refused(function, *args, **kwargs) -> str:
    with pytest.raises(CommitRefused) as refusal:
        function(*args, **kwargs)
    return refusal.value.reason


def action_of(flows, run_id, action_id):
    return [a for a in flows.rows("intended_action", run_id) if a["id"] == action_id][0]


# --- resume --------------------------------------------------------------------------------

@pytest.mark.parametrize("kind", RESUMABLE)
def test_resume_clears_the_cause_and_queues_the_run(flows, owner, owner_ctx, kind):
    run_id, claim = flows.planning()
    flows.park(claim, kind)
    assert (flows.run(run_id)["state"], flows.open_blockers(run_id)) == ("parked", [kind])
    assert flows.open_jobs(run_id) == []

    resume(owner, owner_ctx, run_id)

    run = flows.run(run_id)
    assert (run["state"], run["parked_from"], run["reason"]) == ("planning", None, None)
    assert flows.open_blockers(run_id) == []
    (job,) = flows.open_jobs(run_id)
    assert (job["status"], job["class"]) == ("queued", 1)


def test_resume_keeps_an_urgent_run_urgent(flows, owner, owner_ctx):
    run_id = flows.new_run(priority="p0")
    flows.park(flows.claim(run_id), "step")
    resume(owner, owner_ctx, run_id)
    assert flows.open_jobs(run_id)[0]["class"] == 0


def test_resume_resets_the_attempts_of_the_current_step_only(flows, host, owner, owner_ctx):
    run_id, claim = flows.planning()
    step = flows.run(run_id)["step_seq"]
    for seq in (step, step, step - 1):
        host.execute("INSERT INTO aisdlc.step_attempt (run_id, step_seq, claim_token, outcome)"
                     " VALUES (%s, %s, %s, 'failed')", (run_id, seq, claim.claim_token))
    flows.park(claim, "step_failure")
    resume(owner, owner_ctx, run_id)
    reset = [(a["step_seq"], a["reset_at"] is not None)
             for a in flows.rows("step_attempt", run_id)]
    assert reset == [(step, True), (step, True), (step - 1, False)]


def test_a_run_resumed_before_its_first_step_is_not_held_by_the_review_limit(
        flows, owner, owner_ctx):
    parked = flows.new_run()
    flows.park(flows.claim(parked), "step_failure")
    for _ in range(3):
        flows.waiting()
    resume(owner, owner_ctx, parked)
    flows.claim(parked)


def test_resume_of_a_run_that_is_not_parked_is_refused(flows, owner, owner_ctx):
    run_id, _ = flows.planning()
    assert refused(resume, owner, owner_ctx, run_id) == "nothing_to_resume"


def test_resume_does_not_clear_a_set_aside_action(flows, owner, owner_ctx):
    run_id, claim = flows.planning()
    flows.set_aside(run_id, flows.add_action(claim))
    assert refused(resume, owner, owner_ctx, run_id) == "nothing_to_resume"
    assert flows.open_blockers(run_id) == ["set_aside_action"]


def test_resume_does_not_clear_an_approval_timeout(flows, host, owner, owner_ctx, clock):
    run_id = flows.waiting()
    clock.advance(hours=72)
    tick(host, flows.ctx("dispatcher"), flows.limits)
    assert refused(resume, owner, owner_ctx, run_id) == "nothing_to_resume"


def test_format_version_unknown_cannot_be_resumed(flows, host, owner, owner_ctx):
    run_id, claim = flows.planning()
    host.execute("UPDATE aisdlc.run SET format_version = 99 WHERE id = %s", (run_id,))
    flows.park(claim, "format_version")
    assert refused(resume, owner, owner_ctx, run_id) == "unsupported_format"
    assert flows.open_blockers(run_id) == ["format_version"]
    host.execute("UPDATE aisdlc.run SET format_version = 1 WHERE id = %s", (run_id,))
    resume(owner, owner_ctx, run_id)
    assert flows.run(run_id)["state"] == "planning"


# --- action retry --------------------------------------------------------------------------

def test_action_retry_returns_the_action_and_the_run(flows, owner, owner_ctx):
    run_id, claim = flows.planning()
    action_id = flows.add_action(claim)
    flows.set_aside(run_id, action_id)
    assert flows.open_jobs(run_id) == []

    retry_action(owner, owner_ctx, action_id)

    action = action_of(flows, run_id, action_id)
    assert (action["status"], action["failures"], action["next_attempt_at"],
            action["claim_token"]) == ("pending", 0, None, None)
    assert (flows.run(run_id)["state"], flows.open_blockers(run_id)) == ("planning", [])
    assert len(flows.open_jobs(run_id)) == 1


def test_action_retry_of_an_undecided_wait_queues_no_job(flows, host, owner, owner_ctx):
    run_id = flows.waiting()
    action_id = host.execute(
        "INSERT INTO aisdlc.intended_action (run_id, work_item_id, step, fingerprint, kind,"
        " target, content) VALUES (%s, 'main', 's', 'a', 'tracker_comment', 't', '{}')"
        " RETURNING id", (run_id,)).fetchone()["id"]
    flows.set_aside(run_id, action_id)
    retry_action(owner, owner_ctx, action_id)
    assert flows.run(run_id)["state"] == "awaiting_plan_approval"
    assert flows.open_jobs(run_id) == []


def test_action_retry_leaves_a_final_run_final(flows, host, owner, owner_ctx):
    run_id, claim = flows.planning()
    action_id = flows.add_action(claim)
    flows.commit(claim, StepResult(next_state="shadow_complete"))
    host.execute("UPDATE aisdlc.intended_action SET status = 'set_aside' WHERE id = %s",
                 (action_id,))
    retry_action(owner, owner_ctx, action_id)
    assert action_of(flows, run_id, action_id)["status"] == "pending"
    assert flows.run(run_id)["state"] == "shadow_complete"
    assert flows.open_jobs(run_id) == []


def test_action_retry_of_an_action_that_is_not_set_aside_is_refused(flows, owner, owner_ctx):
    run_id, claim = flows.planning()
    action_id = flows.add_action(claim)
    assert refused(retry_action, owner, owner_ctx, action_id) == "not_set_aside"
    assert refused(retry_action, owner, owner_ctx, 999_999) == "no_such_action"


def test_format_version_unknown_refuses_action_retry(flows, host, owner, owner_ctx):
    run_id, claim = flows.planning()
    action_id = flows.add_action(claim)
    flows.set_aside(run_id, action_id)
    host.execute("UPDATE aisdlc.run SET format_version = 99 WHERE id = %s", (run_id,))
    assert refused(retry_action, owner, owner_ctx, action_id) == "unsupported_format"
    assert action_of(flows, run_id, action_id)["status"] == "set_aside"


# --- two causes ----------------------------------------------------------------------------

@pytest.mark.parametrize("order", ["decision_first", "action_first"])
def test_two_blockers_stay_parked_until_both_are_cleared(
        flows, host, owner, owner_ctx, clock, order):
    run_id = flows.waiting()
    clock.advance(hours=72)
    tick(host, flows.ctx("dispatcher"), flows.limits)
    action_id = host.execute(
        "INSERT INTO aisdlc.intended_action (run_id, work_item_id, step, fingerprint, kind,"
        " target, content) VALUES (%s, 'main', 's', 'a', 'tracker_comment', 't', '{}')"
        " RETURNING id", (run_id,)).fetchone()["id"]
    flows.set_aside(run_id, action_id)
    timeout_reason = flows.run(run_id)["reason"]
    assert timeout_reason != "tracker down"

    def decision():
        approve(owner, owner_ctx, run_id, gate="plan", fingerprint="f1", approver="o")

    def action():
        retry_action(owner, owner_ctx, action_id)

    first, second = ((decision, action) if order == "decision_first"
                     else (action, decision))
    first()
    run = flows.run(run_id)
    assert (run["state"], run["parked_from"]) == ("parked", "awaiting_plan_approval")
    assert len(flows.open_blockers(run_id)) == 1
    # The reason follows the oldest cause still open.
    assert run["reason"] == ("tracker down" if order == "decision_first" else timeout_reason)
    assert flows.open_jobs(run_id) == []

    second()
    assert flows.run(run_id)["state"] == "awaiting_plan_approval"
    assert flows.open_blockers(run_id) == []
    # The decision, whenever it was made, is now ready to be applied.
    flows.commit(flows.claim(run_id), StepResult(next_state="shadow_complete"))
    assert flows.run(run_id)["state"] == "shadow_complete"


# --- stop ----------------------------------------------------------------------------------

def test_stop_clears_blockers_cancels_actions_and_closes_the_job(flows, host, owner,
                                                                 owner_ctx):
    run_id, claim = flows.planning()
    stuck = flows.add_action(claim, step="one")
    unsent = flows.add_action(claim, step="two")
    notice = flows.add_action(claim, kind="notice_comment", step="three")
    flows.set_aside(run_id, stuck)

    stop(owner, owner_ctx, run_id, reason="no longer wanted")

    run = flows.run(run_id)
    assert (run["state"], run["reason"], run["is_final"], run["parked_from"]) == (
        "stopped", "no longer wanted", True, None)
    assert (flows.open_blockers(run_id), flows.open_jobs(run_id)) == ([], [])
    assert [action_of(flows, run_id, a)["status"] for a in (stuck, unsent, notice)] == [
        "cancelled", "cancelled", "pending"]


def test_stop_closes_a_claimed_job(flows, owner, owner_ctx):
    run_id, claim = flows.planning()
    stop(owner, owner_ctx, run_id, reason="r")
    assert flows.open_jobs(run_id) == []
    assert refused(flows.commit, claim, StepResult(next_state="test_authoring")) == "bad_claim"


def test_stop_is_allowed_while_the_switch_is_active(flows, owner, owner_ctx, state_dir):
    run_id, _ = flows.planning()
    (state_dir / LATCH_NAME).touch()
    stop(owner, owner_ctx, run_id, reason="r")
    assert flows.run(run_id)["state"] == "stopped"


def test_stop_works_for_an_unknown_format_version(flows, host, owner, owner_ctx):
    run_id, _ = flows.planning()
    host.execute("UPDATE aisdlc.run SET format_version = 99 WHERE id = %s", (run_id,))
    stop(owner, owner_ctx, run_id, reason="r")
    assert flows.run(run_id)["state"] == "stopped"


@pytest.mark.parametrize("reason", ["", "   "])
def test_stop_needs_a_reason(flows, owner, owner_ctx, reason):
    run_id, _ = flows.planning()
    assert refused(stop, owner, owner_ctx, run_id, reason=reason) == "reason_required"


def test_a_final_run_cannot_be_stopped(flows, owner, owner_ctx):
    run_id, claim = flows.planning()
    flows.commit(claim, StepResult(next_state="shadow_complete"))
    assert refused(stop, owner, owner_ctx, run_id, reason="r") == "bad_transition"


@pytest.mark.parametrize("command", ["resume", "retry_action"])
def test_owner_changes_are_refused_while_the_switch_is_active(
        flows, owner, owner_ctx, state_dir, command):
    run_id, claim = flows.planning()
    if command == "resume":
        flows.park(claim, "step")
        target, function = run_id, resume
    else:
        target, function = flows.add_action(claim), retry_action
        flows.set_aside(run_id, target)
    (state_dir / LATCH_NAME).touch()
    assert refused(function, owner, owner_ctx, target) == "switch_active"
    assert flows.run(run_id)["state"] == "parked"


@pytest.mark.parametrize("command", ["resume", "retry_action", "stop"])
def test_the_host_role_cannot_use_owner_commands(flows, host, command):
    run_id, claim = flows.planning()
    action_id = flows.add_action(claim)
    flows.set_aside(run_id, action_id)
    calls = {"resume": (resume, run_id, {}), "retry_action": (retry_action, action_id, {}),
             "stop": (stop, run_id, {"reason": "r"})}
    function, target, extra = calls[command]
    assert refused(function, host, flows.ctx("owner"), target, **extra) == "not_owner"
    assert flows.run(run_id)["state"] == "parked"
