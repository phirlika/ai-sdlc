"""The only code that changes `run.state` (contracts/ports.md).

Three paths share one transition check and one audit append:
`commit_step` (worker), `commit_owner` (owner commands) and `commit_system` (dispatcher).
Lock order: kill switch, run, action or job, audit.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass

from psycopg import Connection
from psycopg.types.json import Jsonb

from aisdlc.audit.anchor import Anchor
from aisdlc.audit.chain import audited_transaction
from aisdlc.core import transitions
from aisdlc.core.blockers import open_blockers
from aisdlc.core.types import ActionClaim, Change, JobClaim, RunSnapshot, StepResult
from aisdlc.notices import service as notices
from aisdlc.safety.switch import SwitchReader

_log = logging.getLogger(__name__)

# Blocker kinds each path may raise.
_STEP_PARK = frozenset({"step"})
_EXECUTOR_PARK = frozenset({"rate_limit", "format_version", "step_failure"})
_SYSTEM_PARK = frozenset({"set_aside_action", "approval_timeout"})


@dataclass(frozen=True)
class CommitContext:
    switch: SwitchReader
    anchor: Anchor
    clock: object
    role: str  # recorded in every audit entry
    actor: str | None = None  # the person, if one asked: the configured owner name

    def audit_detail(self, detail: dict) -> dict:
        return detail if self.actor is None else detail | {"actor": self.actor}


class CommitRefused(Exception):
    """A rule refused the change. Nothing from it was written."""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason


# --- shared pieces ------------------------------------------------------------------------

def _lock_run(conn: Connection, run_id: int) -> dict:
    run = conn.execute("SELECT * FROM aisdlc.run WHERE id = %s FOR UPDATE", (run_id,)).fetchone()
    if run is None:
        raise CommitRefused("no_such_run")
    return run


def _check_move(conn: Connection, run: dict, target: str) -> None:
    """The one transition check: the lifecycle table, then the human decision guard."""
    try:
        transitions.check(run["state"], target, release_enabled=run["release_enabled"],
                          parked_from=run["parked_from"])
    except transitions.TransitionError as error:
        raise CommitRefused("bad_transition", str(error)) from None
    needed = transitions.REQUIRED_DECISION.get((run["state"], target))
    if needed is None:
        return
    gate, decision = needed
    latest = conn.execute(
        "SELECT status FROM aisdlc.approval WHERE run_id = %s AND gate = %s"
        " AND status <> 'void' ORDER BY id DESC LIMIT 1", (run["id"], gate)).fetchone()
    if latest is None or latest["status"] != decision:
        raise CommitRefused("approval_missing",
                            f"{run['state']} -> {target} needs a {decision} {gate}")


def _add_blocker(conn: Connection, run_id: int, blocker) -> None:
    conn.execute(
        "INSERT INTO aisdlc.run_blocker (run_id, kind, ref, reason) VALUES (%s, %s, %s, %s)"
        " ON CONFLICT (run_id, kind, ref) WHERE cleared_at IS NULL DO NOTHING",
        (run_id, blocker.kind, blocker.ref, blocker.reason))


def _move(conn: Connection, run: dict, target: str, reason: str | None) -> None:
    """Write a checked move, with what it implies for blockers, actions and jobs."""
    run_id, release = run["id"], run["release_enabled"]
    parked_from = run["state"] if target == "parked" else None
    if target == "parked":
        reason = open_blockers(conn, run_id)[0]["reason"]
    elif target != "stopped":
        reason = None
    final = transitions.is_final(target, release)
    if target == "stopped":
        conn.execute("UPDATE aisdlc.run_blocker SET cleared_at = clock_timestamp()"
                     " WHERE run_id = %s AND cleared_at IS NULL", (run_id,))
        # A stopped run must not publish later; reports about it may still be sent.
        conn.execute("UPDATE aisdlc.intended_action SET status = 'cancelled'"
                     " WHERE run_id = %s AND status IN ('pending', 'set_aside')"
                     " AND kind <> 'notice_comment'", (run_id,))
    attempts = int(target == "coding" and run["state"] not in ("coding", "parked"))
    conn.execute(
        "UPDATE aisdlc.run SET state = %s, parked_from = %s, reason = %s, is_final = %s,"
        " attempts = attempts + %s WHERE id = %s",
        (target, parked_from, reason, final, attempts, run_id))
    if final or target == "parked" or target in transitions.WAITING:
        conn.execute("UPDATE aisdlc.job SET status = 'done' WHERE run_id = %s"
                     " AND status <> 'done'", (run_id,))


def _record_refusal(conn: Connection, ctx: CommitContext, run_id: int,
                    refusal: CommitRefused) -> None:
    try:
        with audited_transaction(conn, ctx.anchor, ctx.clock) as audit:
            audit.append(role=ctx.role, event="commit_rejected", run_id=run_id,
                         detail=ctx.audit_detail({"reason": refusal.reason}))
    except Exception:  # "where possible": the refusal itself must still reach the caller
        _log.warning("could not audit a refused commit for run %s", run_id, exc_info=True)


# --- worker -------------------------------------------------------------------------------

def lock_claimed_run(conn: Connection, ctx: CommitContext, claim: JobClaim,
                     snapshot: RunSnapshot) -> dict:
    """The checks a worker passes before it writes anything about a step. Call inside a
    transaction.

    A "switch_active" refusal may leave the transaction unusable. Every other refusal
    leaves the run locked and the transaction usable.
    """
    switch = ctx.switch.check_for_commit(conn)
    if switch.active:
        raise CommitRefused("switch_active", switch.reason)
    run = _lock_run(conn, claim.run_id)
    job = conn.execute(
        "SELECT run_id, status, claim_token,"
        " lease_expires_at > clock_timestamp() AS live"
        " FROM aisdlc.job WHERE id = %s FOR UPDATE", (claim.job_id,)).fetchone()
    if (job is None or job["run_id"] != claim.run_id or job["status"] != "claimed"
            or job["claim_token"] != claim.claim_token):
        raise CommitRefused("bad_claim")
    if not job["live"]:
        raise CommitRefused("lease_expired")
    if (snapshot.run_id, snapshot.state, snapshot.step_seq) != (
            run["id"], run["state"], run["step_seq"]):
        raise CommitRefused("snapshot_changed")
    return run


def _check_shape(result: StepResult) -> None:
    def invalid(why: str):
        raise CommitRefused("invalid_result", why)

    target = result.next_state
    if not result.consumes_step:
        if target not in ("parked", "stopped"):
            invalid("only a park or a stop may leave the step unconsumed")
        if result.output is not None or result.approval_request is not None:
            invalid("an unconsumed step has no output or approval request")
    if target == "parked":
        allowed = _STEP_PARK if result.consumes_step else _EXECUTOR_PARK
        if result.blocker is None or result.blocker.kind not in allowed:
            invalid(f"parking here needs a blocker of kind {sorted(allowed)}")
    elif result.blocker is not None:
        invalid("a blocker is only valid when parking")
    if target == "stopped" and not result.reason:
        invalid("stopping needs a reason")
    gate = transitions.WAITING.get(target)
    request = result.approval_request
    if (gate is None) != (request is None) or (gate and request.gate != gate):
        invalid("a move to a waiting state needs an approval request for its gate")


def commit_step(conn: Connection, ctx: CommitContext, claim: JobClaim, snapshot: RunSnapshot,
                result: StepResult, *, node: str, attempt_id: int | None = None
                ) -> RunSnapshot:
    try:
        with audited_transaction(conn, ctx.anchor, ctx.clock) as audit:
            run = lock_claimed_run(conn, ctx, claim, snapshot)
            _check_shape(result)
            if run["state"] == "parked":
                raise CommitRefused("bad_transition", "a worker cannot unpark a run")
            target = result.next_state
            if target is not None:
                _check_move(conn, run, target)
            step_seq = _write_step(conn, ctx, run, claim, result, node, attempt_id)
            if result.blocker is not None:
                _add_blocker(conn, run["id"], result.blocker)
            if target is not None:
                _move(conn, run, target, result.reason)
            fingerprints = [a.fingerprint for a in result.actions]
            if result.approval_request:
                fingerprints.append(result.approval_request.fingerprint)
            audit.append(
                role=ctx.role, run_id=run["id"],
                event="step_committed" if result.consumes_step else "run_halted_by_executor",
                input_fingerprints=fingerprints,
                detail={"node": node, "from": run["state"], "to": target,
                        "step_seq": run["step_seq"],
                        "reason": result.blocker.reason if result.blocker else result.reason,
                        "actions": [[a.work_item_id, a.step, a.fingerprint]
                                    for a in result.actions]})
    except CommitRefused as refusal:
        _record_refusal(conn, ctx, claim.run_id, refusal)
        raise
    return RunSnapshot(claim.run_id, target or snapshot.state, step_seq)


def _write_step(conn: Connection, ctx: CommitContext, run: dict, claim: JobClaim,
                result: StepResult, node: str, attempt_id: int | None) -> int:
    """Everything a result carries apart from the move. Returns the new step number."""
    run_id, step_seq = run["id"], run["step_seq"]
    if result.consumes_step:
        output = None if result.output is None else Jsonb(result.output)
        conn.execute(
            "INSERT INTO aisdlc.step_result (run_id, step_seq, node, output, claim_token)"
            " VALUES (%s, %s, %s, %s, %s)", (run_id, step_seq, node, output, claim.claim_token))
        if attempt_id is not None:
            marked = conn.execute(
                "UPDATE aisdlc.step_attempt SET outcome = 'succeeded',"
                " ended_at = clock_timestamp() WHERE id = %s AND run_id = %s"
                " AND step_seq = %s AND claim_token = %s AND outcome IS NULL",
                (attempt_id, run_id, step_seq, claim.claim_token))
            if marked.rowcount != 1:
                raise CommitRefused("invalid_result", "the step attempt does not match")
        step_seq += 1
        conn.execute("UPDATE aisdlc.run SET step_seq = %s WHERE id = %s", (step_seq, run_id))
    for action in result.actions:
        conn.execute(
            "INSERT INTO aisdlc.intended_action (run_id, work_item_id, step, fingerprint,"
            " kind, target, content) VALUES (%s, %s, %s, %s, %s, %s, %s)"
            " ON CONFLICT ON CONSTRAINT action_key DO NOTHING",
            (run_id, action.work_item_id, action.step, action.fingerprint, action.kind,
             action.target, Jsonb(dict(action.content))))
    request = result.approval_request
    if request is not None:
        # Every entry into a waiting state needs a fresh decision: an earlier approval,
        # or a request for another artifact, no longer counts.
        conn.execute(
            "UPDATE aisdlc.approval SET status = 'void' WHERE run_id = %s AND gate = %s"
            " AND (status = 'approved' OR (status = 'waiting' AND fingerprint <> %s))",
            (run_id, request.gate, request.fingerprint))
        conn.execute(
            "INSERT INTO aisdlc.approval (run_id, gate, fingerprint, requested_at)"
            " VALUES (%s, %s, %s, %s)"
            " ON CONFLICT (run_id, gate) WHERE status = 'waiting' DO NOTHING",
            (run_id, request.gate, request.fingerprint, ctx.clock.now()))
    for notice in result.notices:
        notices.add(conn, ctx.clock, run_id, notice.cause_key, notice.message)
    return step_seq


# --- owner commands and dispatcher ----------------------------------------------------------

Plan = Callable[[Connection, dict], Change]


def _audit_change(conn: Connection, audit, ctx: CommitContext, run: dict,
                  change: Change) -> None:
    audit.append(role=ctx.role, event=change.event, run_id=run["id"],
                 input_fingerprints=change.fingerprints,
                 detail=ctx.audit_detail(dict(change.detail) | {
                     "from": run["state"], "to": change.next_state,
                     "reason": change.blocker.reason if change.blocker else change.reason}))


def commit_owner(conn: Connection, ctx: CommitContext, run_id: int, plan: Plan) -> dict:
    """`plan` runs under the locks. It may write related rows and returns the change.
    While the switch is active only a stop is accepted."""
    try:
        with audited_transaction(conn, ctx.anchor, ctx.clock) as audit:
            user = conn.execute("SELECT current_user AS u").fetchone()["u"]
            if user != "aisdlc_owner":
                raise CommitRefused("not_owner", "this command needs the owner role")
            switch = ctx.switch.check_for_commit(conn)
            if not switch.lock_held:
                raise CommitRefused("switch_active", switch.reason)
            run = _lock_run(conn, run_id)
            change = plan(conn, run)
            target = change.next_state
            if switch.active and target != "stopped":
                raise CommitRefused("switch_active", "only stopping a run is allowed")
            if change.blocker is not None or target == "parked":
                raise CommitRefused("invalid_result", "owner commands do not park runs")
            if target == "stopped" and not change.reason:
                raise CommitRefused("invalid_result", "stopping needs a reason")
            if change.clear_blockers:
                conn.execute(
                    "UPDATE aisdlc.run_blocker SET cleared_at = clock_timestamp()"
                    " WHERE run_id = %s AND id = ANY(%s) AND cleared_at IS NULL",
                    (run_id, list(change.clear_blockers)))
            if target is not None:
                _check_move(conn, run, target)
            if run["state"] == "parked" and target != "stopped":
                remaining = open_blockers(conn, run_id)
                if target is not None and remaining:
                    raise CommitRefused("blockers_remain", "the run has other open causes")
                if target is None and not remaining:
                    raise CommitRefused("invalid_result", "a run with no cause must unpark")
            if target is not None:
                _move(conn, run, target, change.reason)
            elif run["state"] == "parked" and change.clear_blockers:
                conn.execute("UPDATE aisdlc.run SET reason = %s WHERE id = %s",
                             (open_blockers(conn, run_id)[0]["reason"], run_id))
            if change.enqueue_class is not None:
                conn.execute("INSERT INTO aisdlc.job (run_id, class) VALUES (%s, %s)",
                             (run_id, change.enqueue_class))
            _audit_change(conn, audit, ctx, run, change)
            after = _lock_run(conn, run_id)
    except CommitRefused as refusal:
        if refusal.reason not in ("no_such_run", "not_owner"):
            _record_refusal(conn, ctx, run_id, refusal)
        raise
    return after


def commit_system(conn: Connection, ctx: CommitContext, run_id: int, plan: Plan, *,
                  action_claim: ActionClaim | None = None) -> dict:
    """For the dispatcher: record outcomes and reminders, or park a run. Nothing else."""
    try:
        with audited_transaction(conn, ctx.anchor, ctx.clock) as audit:
            switch = ctx.switch.check_for_commit(conn)
            if switch.active:
                raise CommitRefused("switch_active", switch.reason)
            run = _lock_run(conn, run_id)
            if action_claim is not None:
                action = conn.execute(
                    "SELECT claim_token, lease_expires_at > clock_timestamp() AS live"
                    " FROM aisdlc.intended_action WHERE id = %s AND run_id = %s FOR UPDATE",
                    (action_claim.action_id, run_id)).fetchone()
                if action is None or action["claim_token"] != action_claim.claim_token:
                    raise CommitRefused("bad_claim")
                if not action["live"]:
                    raise CommitRefused("lease_expired")
            change = plan(conn, run)
            if change.next_state not in (None, "parked") or change.clear_blockers \
                    or change.enqueue_class is not None:
                raise CommitRefused("invalid_result", "the dispatcher may only record or park")
            parking = change.next_state == "parked"
            if parking != (change.blocker is not None) or (
                    parking and change.blocker.kind not in _SYSTEM_PARK):
                raise CommitRefused("invalid_result", "parking needs a dispatcher blocker")
            if parking and not run["is_final"]:
                if run["state"] != "parked":
                    _check_move(conn, run, "parked")
                _add_blocker(conn, run_id, change.blocker)
                if run["state"] != "parked":
                    _move(conn, run, "parked", None)
            _audit_change(conn, audit, ctx, run, change)
            after = _lock_run(conn, run_id)
    except CommitRefused as refusal:
        if refusal.reason != "no_such_run":
            _record_refusal(conn, ctx, run_id, refusal)
        raise
    return after
