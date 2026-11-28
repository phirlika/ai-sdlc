"""FR-005, FR-007: the three commit paths are the only way a run changes (T009)."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import textwrap
import time

import pytest
from psycopg import errors

from aisdlc.audit.anchor import Anchor, recover
from aisdlc.core.commit import (
    CommitContext,
    CommitRefused,
    commit_owner,
    commit_step,
    commit_system,
)
from aisdlc.core.types import (
    ActionClaim,
    ActionSpec,
    ApprovalRequest,
    BlockerSpec,
    Change,
    JobClaim,
    NoticeSpec,
    RunSnapshot,
    StepResult,
)
from aisdlc.safety.switch import KILL_LOCK

pytestmark = pytest.mark.integration


@pytest.fixture
def ctx(switch, anchor, clock):
    return CommitContext(switch=switch, anchor=anchor, clock=clock, role="worker")


@pytest.fixture
def claimed(host, make_run):
    """A run in a given state with a live claimed job."""

    def factory(state="planning", **kwargs):
        run_id = make_run(state, **kwargs)
        job = host.execute(
            "INSERT INTO aisdlc.job (run_id, class, status, claim_token, lease_expires_at)"
            " VALUES (%s, 2, 'claimed', 11, clock_timestamp() + interval '60 seconds')"
            " RETURNING id", (run_id,)).fetchone()["id"]
        return JobClaim(job, run_id, 11), RunSnapshot(run_id, state, 0)

    return factory


ACTION = ActionSpec(kind="comment", target="i1", content={"body": "hi"}, work_item_id="main",
                    step="plan/comment", fingerprint="f1")


def run_row(conn, run_id):
    return conn.execute("SELECT * FROM aisdlc.run WHERE id=%s", (run_id,)).fetchone()


def rows(conn, table, run_id):
    return conn.execute(
        f"SELECT * FROM aisdlc.{table} WHERE run_id=%s ORDER BY 1", (run_id,)).fetchall()


def events(conn):
    return [r["event"] for r in conn.execute("SELECT event FROM aisdlc.audit_entry ORDER BY seq")]


def assert_untouched(conn, claim, state="planning"):
    run = run_row(conn, claim.run_id)
    assert (run["state"], run["step_seq"]) == (state, 0)
    for table in ("step_result", "intended_action", "approval", "run_blocker", "notice"):
        assert rows(conn, table, claim.run_id) == [], table


# --- commit_step ---------------------------------------------------------------------------

def test_state_result_actions_and_audit_are_written_together(host, ctx, claimed):
    claim, snapshot = claimed()
    after = commit_step(host, ctx, claim, snapshot, StepResult(
        next_state="awaiting_plan_approval", actions=(ACTION,), output={"plan": "p"},
        approval_request=ApprovalRequest("plan", "f1"),
        notices=(NoticeSpec("cause-1", "look"),)), node="plan")
    assert (after.state, after.step_seq) == ("awaiting_plan_approval", 1)
    assert run_row(host, claim.run_id)["state"] == "awaiting_plan_approval"
    assert rows(host, "step_result", claim.run_id)[0]["output"] == {"plan": "p"}
    # The step's own action, and the comment that goes with its notice.
    assert [a["kind"] for a in rows(host, "intended_action", claim.run_id)] == [
        "comment", "notice_comment"]
    approval = rows(host, "approval", claim.run_id)[0]
    assert (approval["status"], approval["requested_at"]) == ("waiting", ctx.clock.now())
    assert len(rows(host, "notice", claim.run_id)) == 1
    assert events(host) == ["step_committed"]


def test_reaching_a_waiting_state_closes_the_job(host, ctx, claimed):
    claim, snapshot = claimed()
    commit_step(host, ctx, claim, snapshot, StepResult(
        next_state="awaiting_plan_approval",
        approval_request=ApprovalRequest("plan", "f1")), node="plan")
    assert rows(host, "job", claim.run_id)[0]["status"] == "done"


def test_a_running_state_keeps_the_job(host, ctx, claimed):
    claim, snapshot = claimed()
    commit_step(host, ctx, claim, snapshot, StepResult(next_state="test_authoring"), node="p")
    assert rows(host, "job", claim.run_id)[0]["status"] == "claimed"


def test_reaching_a_final_state_marks_it_final_and_closes_the_job(host, ctx, claimed):
    claim, snapshot = claimed()
    commit_step(host, ctx, claim, snapshot, StepResult(next_state="shadow_complete"), node="p")
    assert run_row(host, claim.run_id)["is_final"] is True
    assert rows(host, "job", claim.run_id)[0]["status"] == "done"


def test_a_result_without_a_move_still_records_the_step(host, ctx, claimed):
    claim, snapshot = claimed()
    after = commit_step(host, ctx, claim, snapshot, StepResult(output={"n": 1}), node="p")
    assert (after.state, after.step_seq) == ("planning", 1)


def test_each_move_into_coding_counts_an_attempt(host, ctx, claimed):
    claim, snapshot = claimed("test_authoring")
    snapshot = commit_step(host, ctx, claim, snapshot, StepResult(next_state="coding"), node="a")
    snapshot = commit_step(host, ctx, claim, snapshot, StepResult(next_state="verifying"),
                           node="b")
    commit_step(host, ctx, claim, snapshot, StepResult(next_state="coding"), node="c")
    assert run_row(host, claim.run_id)["attempts"] == 2


def test_a_repeated_action_key_creates_no_second_action(host, ctx, claimed):
    claim, snapshot = claimed()
    snapshot = commit_step(host, ctx, claim, snapshot, StepResult(actions=(ACTION,)), node="a")
    commit_step(host, ctx, claim, snapshot, StepResult(actions=(ACTION,)), node="b")
    assert len(rows(host, "intended_action", claim.run_id)) == 1


def test_the_attempt_is_marked_succeeded_in_the_same_commit(host, ctx, claimed):
    claim, snapshot = claimed()
    attempt = host.execute(
        "INSERT INTO aisdlc.step_attempt (run_id, step_seq, claim_token) VALUES (%s, 0, 11)"
        " RETURNING id", (claim.run_id,)).fetchone()["id"]
    commit_step(host, ctx, claim, snapshot, StepResult(), node="p", attempt_id=attempt)
    assert rows(host, "step_attempt", claim.run_id)[0]["outcome"] == "succeeded"


def test_a_new_fingerprint_voids_the_earlier_approval(host, owner, ctx, claimed):
    claim, snapshot = claimed()
    host.execute("INSERT INTO aisdlc.approval (run_id, gate, fingerprint) VALUES (%s,'plan','old')",
                 (claim.run_id,))
    owner.execute("UPDATE aisdlc.approval SET status='approved', approver='h', decided_at=now()")
    commit_step(host, ctx, claim, snapshot, StepResult(
        next_state="awaiting_plan_approval",
        approval_request=ApprovalRequest("plan", "new")), node="p")
    assert [(r["fingerprint"], r["status"]) for r in rows(host, "approval", claim.run_id)] == [
        ("old", "void"), ("new", "waiting")]


@pytest.mark.parametrize("result", [
    StepResult(next_state="awaiting_plan_approval"),
    StepResult(next_state="awaiting_plan_approval",
               approval_request=ApprovalRequest("change", "f")),
    StepResult(next_state="test_authoring", approval_request=ApprovalRequest("plan", "f")),
    StepResult(next_state="parked"),
    StepResult(next_state="parked", blocker=BlockerSpec("set_aside_action", "1", "r")),
    StepResult(next_state="parked", blocker=BlockerSpec("approval_timeout", "1", "r")),
    StepResult(next_state="test_authoring", blocker=BlockerSpec("step", "1", "r")),
    StepResult(next_state="stopped"),
    StepResult(next_state="test_authoring", consumes_step=False),
])
def test_incomplete_or_inconsistent_results_are_refused(host, ctx, claimed, result):
    claim, snapshot = claimed()
    with pytest.raises(CommitRefused) as caught:
        commit_step(host, ctx, claim, snapshot, result, node="p")
    assert caught.value.reason == "invalid_result"
    assert_untouched(host, claim)


# A step may not leave a waiting state without the human decision that allows it.
@pytest.mark.parametrize("state,target,gate,needed", [
    ("awaiting_plan_approval", "shadow_complete", "plan", "approved"),
    ("awaiting_plan_approval", "planning", "plan", "rejected"),
    ("awaiting_change_approval", "merged", "change", "approved"),
    ("awaiting_change_approval", "coding", "change", "rejected"),
])
@pytest.mark.parametrize("have", [None, "waiting", "approved", "rejected", "void",
                                  "other_gate"])
def test_leaving_a_waiting_state_needs_the_matching_decision(
        host, owner, ctx, claimed, state, target, gate, needed, have):
    claim, snapshot = claimed(state)
    if have is not None:
        row_gate = gate if have != "other_gate" else ("change" if gate == "plan" else "plan")
        host.execute("INSERT INTO aisdlc.approval (run_id, gate, fingerprint) VALUES (%s,%s,'f')",
                     (claim.run_id, row_gate))
        decision = needed if have == "other_gate" else have
        if decision in ("approved", "rejected"):
            owner.execute("UPDATE aisdlc.approval SET status=%s, approver='h', decided_at=now()",
                          (decision,))
        elif decision == "void":
            owner.execute("UPDATE aisdlc.approval SET status='void'")
    if have == needed:
        commit_step(host, ctx, claim, snapshot, StepResult(next_state=target), node="p")
        assert run_row(host, claim.run_id)["state"] == target
    else:
        with pytest.raises(CommitRefused) as caught:
            commit_step(host, ctx, claim, snapshot, StepResult(next_state=target), node="p")
        assert caught.value.reason == "approval_missing"
        assert run_row(host, claim.run_id)["state"] == state


def test_a_newer_undecided_request_hides_an_older_approval(host, owner, ctx, claimed):
    claim, snapshot = claimed("awaiting_change_approval")
    host.execute("INSERT INTO aisdlc.approval (run_id, gate, fingerprint) VALUES (%s,'change','a')",
                 (claim.run_id,))
    owner.execute("UPDATE aisdlc.approval SET status='approved', approver='h', decided_at=now()")
    host.execute("INSERT INTO aisdlc.approval (run_id, gate, fingerprint) VALUES (%s,'change','b')",
                 (claim.run_id,))
    with pytest.raises(CommitRefused):
        commit_step(host, ctx, claim, snapshot, StepResult(next_state="merged"), node="p")


def test_a_step_may_ask_to_park_and_the_step_is_consumed(host, ctx, claimed):
    claim, snapshot = claimed()
    after = commit_step(host, ctx, claim, snapshot, StepResult(
        next_state="parked", blocker=BlockerSpec("step", "reserve", "file busy")), node="p")
    run = run_row(host, claim.run_id)
    assert (run["state"], run["parked_from"], run["reason"], after.step_seq) == (
        "parked", "planning", "file busy", 1)
    assert rows(host, "run_blocker", claim.run_id)[0]["kind"] == "step"
    assert rows(host, "job", claim.run_id)[0]["status"] == "done"


@pytest.mark.parametrize("kind", ["rate_limit", "format_version", "step_failure"])
def test_the_executor_can_park_without_consuming_the_step(host, ctx, claimed, kind):
    claim, snapshot = claimed()
    after = commit_step(host, ctx, claim, snapshot, StepResult(
        next_state="parked", blocker=BlockerSpec(kind, "0", "why"), consumes_step=False),
        node="p")
    assert after.step_seq == 0
    assert rows(host, "step_result", claim.run_id) == []
    assert run_row(host, claim.run_id)["state"] == "parked"


def test_stopping_cancels_unsent_actions_except_notice_comments(host, ctx, claimed):
    claim, snapshot = claimed()
    notice = ActionSpec(kind="notice_comment", target="i1", content={}, work_item_id="main",
                        step="notice/comment", fingerprint="n1")
    snapshot = commit_step(host, ctx, claim, snapshot, StepResult(actions=(ACTION, notice)),
                           node="a")
    commit_step(host, ctx, claim, snapshot, StepResult(
        next_state="stopped", reason="cap reached", consumes_step=False), node="b")
    statuses = {r["kind"]: r["status"] for r in rows(host, "intended_action", claim.run_id)}
    assert statuses == {"comment": "cancelled", "notice_comment": "pending"}
    assert run_row(host, claim.run_id)["reason"] == "cap reached"


def refuse(host, ctx, claim, snapshot, reason, result=None):
    result = result or StepResult(next_state="test_authoring", actions=(ACTION,))
    with pytest.raises(CommitRefused) as caught:
        commit_step(host, ctx, claim, snapshot, result, node="p")
    assert caught.value.reason == reason


def test_file_latch_refuses_the_commit(host, ctx, claimed, state_dir):
    claim, snapshot = claimed()
    (state_dir / "kill-switch").write_text("on")
    refuse(host, ctx, claim, snapshot, "switch_active")
    assert_untouched(host, claim)
    assert events(host) == ["commit_rejected"]


def test_database_latch_refuses_the_commit(host, owner, ctx, claimed):
    claim, snapshot = claimed()
    owner.execute("UPDATE aisdlc.kill_switch SET active = true")
    refuse(host, ctx, claim, snapshot, "switch_active")
    assert_untouched(host, claim)


def test_a_missing_switch_row_counts_as_active(host, admin, ctx, claimed):
    claim, snapshot = claimed()
    admin.execute("DELETE FROM aisdlc.kill_switch")
    try:
        refuse(host, ctx, claim, snapshot, "switch_active")
        assert_untouched(host, claim)
    finally:
        admin.execute("INSERT INTO aisdlc.kill_switch (id) VALUES (true)")


def test_an_unreadable_state_directory_counts_as_active(host, anchor, clock, claimed, tmp_path):
    from aisdlc.safety.switch import SwitchReader

    claim, snapshot = claimed()
    ctx = CommitContext(SwitchReader(tmp_path / "gone"), anchor, clock, "worker")
    refuse(host, ctx, claim, snapshot, "switch_active")
    assert_untouched(host, claim)


def test_activation_in_progress_blocks_and_then_refuses(host, admin, ctx, claimed):
    claim, snapshot = claimed()
    host.execute("SET lock_timeout = '500ms'")
    with admin.transaction():
        admin.execute("SELECT pg_advisory_xact_lock(%s, %s)", KILL_LOCK)
        started = time.monotonic()
        refuse(host, ctx, claim, snapshot, "switch_active")
        assert time.monotonic() - started >= 0.4
    assert_untouched(host, claim)


def test_wrong_claim_token_is_refused(host, ctx, claimed):
    claim, snapshot = claimed()
    refuse(host, ctx, JobClaim(claim.job_id, claim.run_id, 999), snapshot, "bad_claim")
    assert_untouched(host, claim)


def test_expired_claim_is_refused_with_its_actions(host, ctx, claimed):
    claim, snapshot = claimed()
    host.execute("UPDATE aisdlc.job SET lease_expires_at = clock_timestamp() - interval '1 s'")
    refuse(host, ctx, claim, snapshot, "lease_expired")
    assert_untouched(host, claim)


def test_a_job_for_another_run_is_refused(host, ctx, claimed):
    claim, snapshot = claimed()
    other_claim, _ = claimed()
    refuse(host, ctx, JobClaim(other_claim.job_id, claim.run_id, 11), snapshot, "bad_claim")
    assert_untouched(host, claim)


@pytest.mark.parametrize("state,step_seq", [("coding", 0), ("planning", 5)])
def test_changed_snapshot_is_refused(host, ctx, claimed, state, step_seq):
    claim, _ = claimed()
    refuse(host, ctx, claim, RunSnapshot(claim.run_id, state, step_seq), "snapshot_changed")
    assert_untouched(host, claim)


@pytest.mark.parametrize("target", ["released", "merged", "planning", "nonsense"])
def test_disallowed_move_is_refused(host, ctx, claimed, target):
    claim, snapshot = claimed()
    refuse(host, ctx, claim, snapshot, "bad_transition", StepResult(next_state=target))
    assert_untouched(host, claim)


def test_audit_failure_fails_the_whole_commit(host, switch, clock, claimed, tmp_path):
    claim, snapshot = claimed()
    ctx = CommitContext(switch, Anchor(tmp_path / "missing" / "a.jsonl"), clock, "worker")
    with pytest.raises(OSError):
        commit_step(host, ctx, claim, snapshot, StepResult(
            next_state="test_authoring", actions=(ACTION,)), node="p")
    assert_untouched(host, claim)


CHILD = textwrap.dedent("""
    import sys
    from pathlib import Path
    from aisdlc.audit.anchor import Anchor
    from aisdlc.core.clock import SystemClock
    from aisdlc.core.commit import CommitContext, commit_step
    from aisdlc.core.config import load_settings
    from aisdlc.core.types import ActionSpec, JobClaim, RunSnapshot, StepResult
    from aisdlc.db.connection import connect
    from aisdlc.safety.switch import SwitchReader

    env_dir, job, run = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
    settings = load_settings("host", Path(env_dir))
    ctx = CommitContext(SwitchReader(settings.state_dir),
                        Anchor(settings.state_dir / "audit-anchor.jsonl"),
                        SystemClock(), "worker")
    with connect(settings) as conn:
        commit_step(conn, ctx, JobClaim(job, run, 11), RunSnapshot(run, "planning", 0),
                    StepResult(next_state="test_authoring", actions=(ActionSpec(
                        "comment", "i1", {}, "main", "s", "f"),)), node="p")
""")


def kill_during_commit(env_dir, claim, failpoint):
    env = os.environ | {"AISDLC_TEST_MODE": "1", "AISDLC_FAILPOINT": failpoint}
    done = subprocess.run(
        [sys.executable, "-c", CHILD, str(env_dir), str(claim.job_id), str(claim.run_id)],
        env=env, capture_output=True, text=True, timeout=60)
    assert done.returncode == -signal.SIGKILL, done.stderr


def test_process_killed_before_commit_leaves_nothing(host, env_dir, anchor, claimed):
    claim, _ = claimed()
    kill_during_commit(env_dir, claim, "commit.before_commit")
    assert_untouched(host, claim)
    recover(host, anchor)
    assert [x.status for x in anchor.read()] == ["aborted"]


def test_process_killed_after_commit_leaves_everything(host, env_dir, anchor, claimed):
    claim, _ = claimed()
    kill_during_commit(env_dir, claim, "commit.after_commit")
    assert run_row(host, claim.run_id)["state"] == "test_authoring"
    assert len(rows(host, "intended_action", claim.run_id)) == 1
    assert [x.status for x in anchor.read()] == ["unconfirmed"]
    recover(host, anchor)
    assert [x.status for x in anchor.read()] == ["confirmed"]


def test_failpoints_do_nothing_outside_test_mode(host, ctx, claimed, monkeypatch):
    claim, snapshot = claimed()
    monkeypatch.delenv("AISDLC_TEST_MODE", raising=False)
    monkeypatch.setenv("AISDLC_FAILPOINT", "raise:commit.before_commit")
    commit_step(host, ctx, claim, snapshot, StepResult(), node="p")
    assert run_row(host, claim.run_id)["step_seq"] == 1


def test_an_idle_host_transaction_is_ended(open_connection, settings):
    from dataclasses import replace

    from aisdlc.db.connection import connect

    quick = replace(settings["host"],
                    limits=replace(settings["host"].limits, idle_transaction_seconds=1))
    conn = connect(quick)
    try:
        with pytest.raises(errors.IdleInTransactionSessionTimeout), conn.transaction():
            conn.execute("SELECT 1")
            time.sleep(1.8)
            conn.execute("SELECT 1")
    finally:
        conn.close()


# --- commit_owner --------------------------------------------------------------------------

def stop(conn, run):
    return Change(event="run_stopped", next_state="stopped", reason="owner said so")


@pytest.fixture
def owner_ctx(switch, anchor, clock):
    return CommitContext(switch=switch, anchor=anchor, clock=clock, role="owner")


def test_owner_stop_closes_a_claimed_job_and_clears_blockers(host, owner, owner_ctx, make_run):
    run_id = make_run("parked", parked_from="coding")
    commit_owner(owner, owner_ctx, run_id, stop)
    run = run_row(host, run_id)
    assert (run["state"], run["is_final"], run["parked_from"]) == ("stopped", True, None)
    assert rows(host, "run_blocker", run_id)[0]["cleared_at"] is not None
    assert events(host) == ["run_stopped"]


def test_a_stopped_run_refuses_the_workers_late_result(host, owner, ctx, owner_ctx, claimed):
    claim, snapshot = claimed()
    commit_owner(owner, owner_ctx, claim.run_id, stop)
    with pytest.raises(CommitRefused):
        commit_step(host, ctx, claim, snapshot, StepResult(next_state="test_authoring"),
                    node="p")
    assert run_row(host, claim.run_id)["state"] == "stopped"


def test_owner_may_stop_while_the_switch_is_active(host, owner, owner_ctx, make_run, state_dir):
    run_id = make_run("coding")
    (state_dir / "kill-switch").write_text("on")
    commit_owner(owner, owner_ctx, run_id, stop)
    assert run_row(host, run_id)["state"] == "stopped"


@pytest.mark.parametrize("change", [
    Change(event="x", next_state="verifying"),
    Change(event="x"),
])
def test_owner_may_do_nothing_else_while_active(host, owner, owner_ctx, make_run, state_dir,
                                                change):
    run_id = make_run("coding")
    (state_dir / "kill-switch").write_text("on")
    with pytest.raises(CommitRefused) as caught:
        commit_owner(owner, owner_ctx, run_id, lambda conn, run: change)
    assert caught.value.reason == "switch_active"
    assert run_row(host, run_id)["state"] == "coding"


def test_writes_made_by_a_refused_owner_change_are_rolled_back(host, owner, owner_ctx,
                                                               make_run):
    run_id = make_run("coding")

    def plan(conn, run):
        conn.execute("INSERT INTO aisdlc.notice (run_id, cause_key, message)"
                     " VALUES (%s, 'x', 'm')", (run["id"],))
        return Change(event="x", next_state="released")

    with pytest.raises(CommitRefused):
        commit_owner(owner, owner_ctx, run_id, plan)
    assert rows(host, "notice", run_id) == []


def test_owner_path_needs_the_owner_database_role(host, owner_ctx, make_run):
    run_id = make_run("coding")
    with pytest.raises(CommitRefused) as caught:
        commit_owner(host, owner_ctx, run_id, stop)
    assert caught.value.reason == "not_owner"
    assert run_row(host, run_id)["state"] == "coding"


def test_owner_unparks_by_clearing_the_last_blocker_and_queues_a_job(host, owner, owner_ctx,
                                                                     make_run):
    run_id = make_run("parked", parked_from="coding")
    blocker = rows(host, "run_blocker", run_id)[0]["id"]
    commit_owner(owner, owner_ctx, run_id, lambda conn, run: Change(
        event="resumed", next_state="coding", clear_blockers=(blocker,), enqueue_class=1))
    assert run_row(host, run_id)["state"] == "coding"
    assert [(j["class"], j["status"]) for j in rows(host, "job", run_id)] == [(1, "queued")]


def test_owner_cannot_unpark_while_a_blocker_remains(host, owner, owner_ctx, make_run):
    run_id = make_run("parked", parked_from="coding")
    with pytest.raises(CommitRefused):
        commit_owner(owner, owner_ctx, run_id,
                     lambda conn, run: Change(event="x", next_state="coding"))
    assert run_row(host, run_id)["state"] == "parked"


# --- commit_system -------------------------------------------------------------------------

@pytest.fixture
def system_ctx(switch, anchor, clock):
    return CommitContext(switch=switch, anchor=anchor, clock=clock, role="dispatcher")


def park(kind, ref="1", reason="set aside"):
    return lambda conn, run: Change(event="parked", next_state="parked",
                                    blocker=BlockerSpec(kind, ref, reason))


@pytest.mark.parametrize("kind", ["set_aside_action", "approval_timeout"])
def test_system_parks_a_run_and_closes_its_job(host, system_ctx, claimed, kind):
    claim, _ = claimed("coding")
    commit_system(host, system_ctx, claim.run_id, park(kind))
    run = run_row(host, claim.run_id)
    assert (run["state"], run["parked_from"]) == ("parked", "coding")
    assert rows(host, "job", claim.run_id)[0]["status"] == "done"


def test_a_second_cause_keeps_the_origin_and_the_oldest_reason(host, system_ctx, make_run):
    run_id = make_run("coding")
    commit_system(host, system_ctx, run_id, park("set_aside_action", "1", "first"))
    commit_system(host, system_ctx, run_id, park("approval_timeout", "2", "second"))
    run = run_row(host, run_id)
    assert (run["parked_from"], run["reason"]) == ("coding", "first")
    assert len(rows(host, "run_blocker", run_id)) == 2


def test_a_final_run_gets_no_blocker_and_stays_final(host, system_ctx, make_run):
    run_id = make_run("shadow_complete")
    commit_system(host, system_ctx, run_id, park("set_aside_action"))
    assert run_row(host, run_id)["state"] == "shadow_complete"
    assert rows(host, "run_blocker", run_id) == []


@pytest.mark.parametrize("change", [
    Change(event="x", next_state="stopped", reason="r"),
    Change(event="x", next_state="verifying"),
    Change(event="x", next_state="parked", blocker=BlockerSpec("step", "1", "r")),
    Change(event="x", next_state="parked", blocker=BlockerSpec("rate_limit", "1", "r")),
    Change(event="x", next_state="parked"),
    Change(event="x", enqueue_class=1),
    Change(event="x", clear_blockers=(1,)),
])
def test_system_can_only_record_or_park(host, system_ctx, make_run, change):
    run_id = make_run("coding")
    with pytest.raises(CommitRefused):
        commit_system(host, system_ctx, run_id, lambda conn, run: change)
    assert run_row(host, run_id)["state"] == "coding"


def test_system_is_refused_while_the_switch_is_active(host, system_ctx, make_run, state_dir):
    run_id = make_run("coding")
    (state_dir / "kill-switch").write_text("on")
    with pytest.raises(CommitRefused) as caught:
        commit_system(host, system_ctx, run_id, park("set_aside_action"))
    assert caught.value.reason == "switch_active"
    assert run_row(host, run_id)["state"] == "coding"


@pytest.mark.parametrize("token,lease,ok", [
    (5, "60 seconds", True), (6, "60 seconds", False), (5, "-1 seconds", False)])
def test_system_checks_the_action_claim(host, system_ctx, make_run, token, lease, ok):
    run_id = make_run("coding")
    action = host.execute(
        "INSERT INTO aisdlc.intended_action (run_id, work_item_id, step, fingerprint, kind,"
        " target, content, claim_token, lease_expires_at) VALUES (%s,'m','s','f','comment',"
        " 't','{}', 5, clock_timestamp() + %s::interval) RETURNING id",
        (run_id, lease)).fetchone()["id"]

    def plan(conn, run):
        conn.execute("UPDATE aisdlc.intended_action SET status='delivered' WHERE id=%s",
                     (action,))
        return Change(event="delivered")

    def call():
        commit_system(host, system_ctx, run_id, plan, action_claim=ActionClaim(action, token))

    if ok:
        call()
    else:
        with pytest.raises(CommitRefused):
            call()
    status = rows(host, "intended_action", run_id)[0]["status"]
    assert status == ("delivered" if ok else "pending")


def test_every_commit_path_audits_with_its_role(host, owner, ctx, owner_ctx, system_ctx,
                                                claimed):
    claim, snapshot = claimed()
    commit_step(host, ctx, claim, snapshot, StepResult(), node="p")
    commit_system(host, system_ctx, claim.run_id, lambda c, r: Change(event="reminded"))
    commit_owner(owner, owner_ctx, claim.run_id, stop)
    got = host.execute("SELECT role, event FROM aisdlc.audit_entry ORDER BY seq").fetchall()
    assert [(r["role"], r["event"]) for r in got] == [
        ("worker", "step_committed"), ("dispatcher", "reminded"), ("owner", "run_stopped")]


# --- lock handling and pools ----------------------------------------------------------------

@pytest.mark.parametrize("path", ["owner", "system"])
def test_other_paths_refuse_cleanly_while_activation_holds_the_lock(
        admin, owner, host, switch, anchor, clock, make_run, path):
    run_id = make_run("coding")
    conn = owner if path == "owner" else host
    commit = commit_owner if path == "owner" else commit_system
    conn.execute("SET lock_timeout = '500ms'")
    with admin.transaction():
        admin.execute("SELECT pg_advisory_xact_lock(%s, %s)", KILL_LOCK)
        with pytest.raises(CommitRefused) as caught:
            commit(conn, CommitContext(switch, anchor, clock, path), run_id, stop)
    assert caught.value.reason == "switch_active"
    assert run_row(host, run_id)["state"] == "coding"


def test_switch_state_says_when_the_transaction_can_no_longer_be_used(admin, host, switch):
    host.execute("SET lock_timeout = '300ms'")
    with admin.transaction():
        admin.execute("SELECT pg_advisory_xact_lock(%s, %s)", KILL_LOCK)
        with host.transaction(force_rollback=True):
            state = switch.check_for_commit(host)
    assert (state.active, state.lock_held) == (True, False)
    with host.transaction():
        state = switch.check_for_commit(host)
    assert (state.active, state.lock_held) == (False, True)


@pytest.mark.parametrize("role", ["owner", "host"])
def test_each_role_has_its_own_pool_with_bounded_waits(settings, clean_database, role):
    from aisdlc.db.connection import make_pool

    with make_pool(settings[role]) as pool, pool.connection() as conn:
        row = conn.execute(
            "SELECT current_user AS who, current_setting('lock_timeout') AS lock,"
            " current_setting('statement_timeout') AS statement,"
            " current_setting('idle_in_transaction_session_timeout') AS idle").fetchone()
        assert conn.autocommit
    assert row == {"who": f"aisdlc_{role}", "lock": "5s", "statement": "15s", "idle": "5s"}
