"""FR-011 and US1 scenario 2: owner decisions, reminders and timeouts (T023)."""

from __future__ import annotations

import pytest
from psycopg import errors

from aisdlc.approvals.decisions import approve, reject
from aisdlc.approvals.timers import tick
from aisdlc.core.commit import CommitRefused
from aisdlc.core.types import StepResult
from aisdlc.safety.switch import LATCH_NAME

pytestmark = pytest.mark.integration

GATES = {"plan": ("awaiting_plan_approval", "shadow_complete", "planning"),
         "change": ("awaiting_change_approval", "merged", "coding")}


@pytest.fixture
def decide(owner, flows):
    def run(what, run_id, gate="plan", fingerprint="f1", conn=None, **extra):
        if what == "reject":
            extra.setdefault("reason", "not good enough")
        function = approve if what == "approve" else reject
        return function(conn or owner, flows.ctx("owner"), run_id, gate=gate,
                        fingerprint=fingerprint, approver="the-owner", **extra)

    return run


@pytest.fixture
def run_timers(host, flows):
    def run():
        tick(host, flows.ctx("dispatcher"), flows.limits)

    return run


def approvals(flows, run_id):
    return flows.rows("approval", run_id)


def events(conn, run_id):
    return [r["event"] for r in conn.execute(
        "SELECT event FROM aisdlc.audit_entry WHERE run_id = %s ORDER BY seq", (run_id,))]


# --- decisions -----------------------------------------------------------------------------

@pytest.mark.parametrize("gate", sorted(GATES))
def test_approval_is_recorded_and_queues_a_job_to_apply_it(flows, decide, clock, gate):
    run_id = flows.waiting(gate)
    clock.advance(minutes=5)
    decide("approve", run_id, gate)
    (row,) = approvals(flows, run_id)
    assert (row["status"], row["approver"], row["decided_at"]) == (
        "approved", "the-owner", clock.now())
    assert flows.run(run_id)["state"] == GATES[gate][0]
    (job,) = flows.open_jobs(run_id)
    assert (job["status"], job["class"]) == ("queued", 1)


@pytest.mark.parametrize("gate", sorted(GATES))
@pytest.mark.parametrize("what", ["approve", "reject"])
def test_the_decision_sets_which_way_the_worker_can_move(flows, decide, gate, what):
    waiting, forward, back = GATES[gate]
    run_id = flows.waiting(gate)
    decide(what, run_id, gate)
    claim = flows.claim(run_id)
    right, wrong = (forward, back) if what == "approve" else (back, forward)
    with pytest.raises(CommitRefused):
        flows.commit(claim, StepResult(next_state=wrong))
    flows.commit(claim, StepResult(next_state=right))
    assert flows.run(run_id)["state"] == right


def test_a_rejection_keeps_its_reason_in_the_audit_log(flows, host, decide):
    run_id = flows.waiting()
    decide("reject", run_id, reason="missing tests")
    entry = host.execute("SELECT * FROM aisdlc.audit_entry WHERE event = 'approval_rejected'"
                         ).fetchone()
    assert entry["detail"]["rejection_reason"] == "missing tests"
    assert (entry["input_fingerprints"], entry["role"]) == (["f1"], "owner")


def test_a_rejection_needs_a_reason(flows, decide):
    run_id = flows.waiting()
    with pytest.raises(CommitRefused) as refusal:
        decide("reject", run_id, reason=" ")
    assert refusal.value.reason == "reason_required"
    assert approvals(flows, run_id)[0]["status"] == "waiting"


@pytest.mark.parametrize("what", ["approve", "reject"])
def test_a_wrong_fingerprint_is_refused(flows, decide, what):
    run_id = flows.waiting()
    with pytest.raises(CommitRefused) as refusal:
        decide(what, run_id, fingerprint="other")
    assert refusal.value.reason == "wrong_fingerprint"
    assert approvals(flows, run_id)[0]["status"] == "waiting"
    assert flows.open_jobs(run_id) == []


def test_a_decision_for_the_wrong_gate_is_refused(flows, decide):
    run_id = flows.waiting("plan")
    with pytest.raises(CommitRefused) as refusal:
        decide("approve", run_id, "change")
    assert refusal.value.reason == "not_waiting"


def test_a_second_decision_is_refused(flows, decide):
    run_id = flows.waiting()
    decide("approve", run_id)
    with pytest.raises(CommitRefused) as refusal:
        decide("reject", run_id)
    assert refusal.value.reason == "no_pending_approval"
    assert approvals(flows, run_id)[0]["status"] == "approved"


def test_a_stopped_run_cannot_be_approved(flows, host, decide):
    run_id = flows.waiting()
    host.execute("UPDATE aisdlc.run SET state = 'stopped', reason = 'x', is_final = true"
                 " WHERE id = %s", (run_id,))
    with pytest.raises(CommitRefused) as refusal:
        decide("approve", run_id)
    assert refusal.value.reason == "not_waiting"


def test_the_host_role_cannot_decide(flows, host, decide):
    run_id = flows.waiting()
    with pytest.raises(CommitRefused) as refusal:
        decide("approve", run_id, conn=host)
    assert refusal.value.reason == "not_owner"
    with pytest.raises(errors.RaiseException):
        host.execute("UPDATE aisdlc.approval SET status = 'approved', approver = 'h',"
                     " decided_at = now() WHERE run_id = %s", (run_id,))
    assert approvals(flows, run_id)[0]["status"] == "waiting"


@pytest.mark.parametrize("what", ["approve", "reject"])
def test_decisions_are_refused_while_the_switch_is_active(flows, decide, state_dir, what):
    run_id = flows.waiting()
    (state_dir / LATCH_NAME).touch()
    with pytest.raises(CommitRefused) as refusal:
        decide(what, run_id)
    assert refusal.value.reason == "switch_active"
    assert approvals(flows, run_id)[0]["status"] == "waiting"


@pytest.mark.parametrize("what", ["approve", "reject"])
def test_format_version_unknown_refuses_decisions(flows, host, decide, what):
    run_id = flows.waiting()
    host.execute("UPDATE aisdlc.run SET format_version = 99 WHERE id = %s", (run_id,))
    with pytest.raises(CommitRefused) as refusal:
        decide(what, run_id)
    assert refusal.value.reason == "unsupported_format"
    assert approvals(flows, run_id)[0]["status"] == "waiting"


def test_a_new_fingerprint_needs_a_new_decision(flows, decide):
    run_id = flows.waiting(fingerprint="f1")
    decide("reject", run_id)
    claim = flows.claim(run_id)
    flows.walk(claim, "planning", "awaiting_plan_approval", fingerprint="f2")
    with pytest.raises(CommitRefused) as refusal:
        decide("approve", run_id, fingerprint="f1")
    assert refusal.value.reason == "wrong_fingerprint"
    decide("approve", run_id, fingerprint="f2")
    assert [(a["fingerprint"], a["status"]) for a in approvals(flows, run_id)][-1] == (
        "f2", "approved")


def test_the_wait_survives_new_connections(flows, decide, open_connection):
    run_id = flows.waiting()
    flows.host.close()
    flows.host = open_connection("host")
    assert flows.run(run_id)["state"] == "awaiting_plan_approval"
    decide("approve", run_id, conn=open_connection("owner"))
    flows.commit(flows.claim(run_id), StepResult(next_state="shadow_complete"))
    assert flows.run(run_id)["state"] == "shadow_complete"


# --- reminders and timeouts ----------------------------------------------------------------

def notices(flows, run_id):
    return flows.rows("notice", run_id)


def test_approval_timers_do_nothing_before_four_hours(flows, run_timers, clock):
    run_id = flows.waiting()
    clock.advance(hours=3, minutes=59)
    run_timers()
    assert notices(flows, run_id) == []
    assert approvals(flows, run_id)[0]["reminded_at"] is None


def test_approval_timers_send_one_reminder_at_four_hours(flows, run_timers, clock):
    run_id = flows.waiting()
    clock.advance(hours=4)
    run_timers()
    clock.advance(hours=1)
    run_timers()
    assert len(notices(flows, run_id)) == 1
    assert approvals(flows, run_id)[0]["reminded_at"] is not None
    assert flows.run(run_id)["state"] == "awaiting_plan_approval"


@pytest.mark.parametrize("gate", sorted(GATES))
def test_approval_timers_park_the_run_at_72_hours(flows, run_timers, clock, gate):
    run_id = flows.waiting(gate)
    clock.advance(hours=4)
    run_timers()
    clock.advance(hours=68)
    run_timers()
    run_timers()
    run = flows.run(run_id)
    assert (run["state"], run["parked_from"]) == ("parked", GATES[gate][0])
    assert flows.open_blockers(run_id) == ["approval_timeout"]
    assert len(notices(flows, run_id)) == 2
    assert approvals(flows, run_id)[0]["timed_out_at"] == clock.now()


def test_approval_timers_run_overdue_steps_in_order_after_a_pause(
        flows, host, run_timers, clock, state_dir):
    run_id = flows.waiting()
    (state_dir / LATCH_NAME).touch()
    clock.advance(hours=100)
    run_timers()
    assert notices(flows, run_id) == []
    assert "commit_rejected" not in events(host, run_id)
    (state_dir / LATCH_NAME).unlink()
    run_timers()
    assert events(host, run_id)[-2:] == ["approval_reminder", "approval_timed_out"]
    assert flows.run(run_id)["state"] == "parked"
    assert len(notices(flows, run_id)) == 2


def test_approval_timers_ignore_decided_and_stopped_runs(flows, host, decide, run_timers,
                                                         clock):
    stopped = flows.waiting()
    decided = flows.waiting()
    decide("approve", decided)
    host.execute("UPDATE aisdlc.run SET state = 'stopped', reason = 'x', is_final = true"
                 " WHERE id = %s", (stopped,))
    clock.advance(hours=100)
    run_timers()
    for run_id in (decided, stopped):
        assert notices(flows, run_id) == []


def test_approval_timers_start_again_for_a_new_request(flows, decide, run_timers, clock):
    run_id = flows.waiting()
    clock.advance(hours=3)
    decide("reject", run_id)
    flows.walk(flows.claim(run_id), "planning", "awaiting_plan_approval", fingerprint="f2")
    clock.advance(hours=3)
    run_timers()
    assert notices(flows, run_id) == []


def test_approval_timers_apply_to_a_run_already_parked(flows, run_timers, clock):
    run_id = flows.waiting()
    flows.host.execute(
        "INSERT INTO aisdlc.intended_action (run_id, work_item_id, step, fingerprint, kind,"
        " target, content) VALUES (%s, 'main', 's', 'a', 'tracker_comment', 't', '{}')",
        (run_id,))
    flows.set_aside(run_id, flows.rows("intended_action", run_id)[0]["id"])
    clock.advance(hours=72)
    run_timers()
    assert flows.open_blockers(run_id) == ["set_aside_action", "approval_timeout"]
    assert flows.run(run_id)["reason"] == "tracker down"


@pytest.mark.parametrize("what", ["approve", "reject"])
def test_approval_timers_a_timed_out_run_can_be_decided(flows, decide, run_timers, clock,
                                                        what):
    run_id = flows.waiting()
    clock.advance(hours=72)
    run_timers()
    decide(what, run_id)
    run = flows.run(run_id)
    assert (run["state"], run["parked_from"], run["reason"]) == (
        "awaiting_plan_approval", None, None)
    assert flows.open_blockers(run_id) == []
    (job,) = flows.open_jobs(run_id)
    assert job["class"] == 1


def test_approval_timers_do_not_park_a_run_decided_just_before_the_lock(
        flows, decide, run_timers, clock, monkeypatch):
    from aisdlc.approvals import timers

    run_id = flows.waiting()
    clock.advance(hours=72)
    real = timers.commit_system

    def decide_first(*args, **kwargs):
        monkeypatch.setattr(timers, "commit_system", real)
        decide("approve", run_id)
        return real(*args, **kwargs)

    monkeypatch.setattr(timers, "commit_system", decide_first)
    run_timers()
    assert flows.run(run_id)["state"] == "awaiting_plan_approval"
    assert (flows.open_blockers(run_id), notices(flows, run_id)) == ([], [])
