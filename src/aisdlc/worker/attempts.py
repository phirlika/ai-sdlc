"""Step attempts and what each outcome does to a run (contracts/ports.md "Step failures",
data-model.md "step_attempt", FR-026).

An attempt is written before its runner starts, so an executor that dies leaves a row with
no outcome. Both limits are checked before every start; that check is also the only place
that parks, so a crash between a failure and its park cannot add an attempt.

Three kinds of end:
- failed: the step's fault. A new runner tries the same step number, up to the limit.
- abandoned: the executor lost the step. The `CommitRefused` reaches the caller.
- left empty: nobody can say what happened (the switch is active, the database or audit
  log is unavailable, the runner never started). The error reaches the caller.

The gateway's own rows of that table are not handled here yet (T069).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace

from psycopg import Connection

from aisdlc.core import failpoints
from aisdlc.core.commit import CommitContext, CommitRefused, commit_step, lock_claimed_run
from aisdlc.core.config import Limits
from aisdlc.core.types import BlockerSpec, JobClaim, NoticeSpec, RunSnapshot, StepResult
from aisdlc.runner.host import Handler, StepFailed
from aisdlc.safety.watchdog import Watch, Watchdog

# `StepHost.run`: runs the named step and returns its checked result.
RunStep = Callable[[str, RunSnapshot, Handler], StepResult]

# Commit refusals that are the step's fault, and the reason recorded for each.
_STEP_FAULTS = {"bad_transition": "disallowed_move", "approval_missing": "disallowed_move",
                "invalid_result": "invalid_result"}
_LOST_STEP = frozenset({"bad_claim", "lease_expired", "snapshot_changed"})
_TIME_LIMIT = "time_limit"


class _Failed(Exception):
    """This attempt is recorded as failed. The limits decide what comes next."""


class StepAttempts:
    """Performs the steps of one claimed job."""

    def __init__(
        self, conn: Connection, ctx: CommitContext, claim: JobClaim, *, limits: Limits,
        run_step: RunStep, handle: Handler, watchdog: Watchdog,
        connect: Callable[[], Connection],
    ) -> None:
        """`handle` answers a step's requests. `connect` opens the connection that records
        a time limit while `conn` is busy."""
        self.conn, self.ctx, self.claim = conn, ctx, claim
        self.limits = limits
        self.run_step = run_step
        self.handle = handle
        self.watchdog = watchdog
        self.connect = connect

    def perform(self, step_ref: str, snapshot: RunSnapshot) -> None:
        """Run the step until one attempt is committed or a limit parks the run.

        Raises `CommitRefused` when the step is lost or the switch is active, and passes on
        any error that is not the step's fault.
        """
        while (attempt_id := self._begin(snapshot)) is not None:
            failpoints.hit("after_attempt_start")
            try:
                self._attempt(step_ref, snapshot, attempt_id)
                return
            except _Failed:
                failpoints.hit("after_step_failure")

    def _begin(self, snapshot: RunSnapshot) -> int | None:
        """Write a new attempt, or park the run if a limit is reached and return None."""
        with self.conn.transaction():
            lock_claimed_run(self.conn, self.ctx, self.claim, snapshot)
            counts = self.conn.execute(
                "SELECT count(*) FILTER (WHERE outcome = 'failed') AS failed,"
                " count(*) FILTER (WHERE outcome IS NULL OR outcome = 'abandoned')"
                " AS unfinished, max(id) AS last,"
                " (array_agg(reason ORDER BY id DESC)"
                "  FILTER (WHERE outcome = 'failed'))[1] AS reason"
                " FROM aisdlc.step_attempt"
                " WHERE run_id = %s AND step_seq = %s AND reset_at IS NULL",
                (snapshot.run_id, snapshot.step_seq)).fetchone()
            step = f"step {snapshot.step_seq} ({snapshot.state})"
            if counts["failed"] >= self.limits.step_failure_limit:
                why = f"{step} failed {counts['failed']} times, last: {counts['reason']}"
            elif counts["unfinished"] >= self.limits.step_unfinished_limit:
                why = f"{step} started {counts['unfinished']} times with no recorded outcome"
            else:
                return self.conn.execute(
                    "INSERT INTO aisdlc.step_attempt (run_id, step_seq, claim_token)"
                    " VALUES (%s, %s, %s) RETURNING id",
                    (snapshot.run_id, snapshot.step_seq, self.claim.claim_token)
                ).fetchone()["id"]
        # The last attempt's id: a repeated park gives one notice, and a park after
        # `run resume` gives a new one.
        cause = f"step_failure:{snapshot.run_id}:{snapshot.step_seq}:{counts['last']}"
        commit_step(self.conn, self.ctx, self.claim, snapshot, StepResult(
            next_state="parked", consumes_step=False,
            blocker=BlockerSpec("step_failure", str(snapshot.step_seq), why),
            notices=(NoticeSpec(cause, f"run {snapshot.run_id} is parked: {why}"),)),
            node=snapshot.state)
        return None

    def _attempt(self, step_ref: str, snapshot: RunSnapshot, attempt_id: int) -> None:
        def record_at_exit() -> None:
            with self.connect() as other:
                self._settle(other, snapshot, attempt_id, _TIME_LIMIT)

        result = error = None
        with self.watchdog.watch(record_at_exit) as watch:
            try:
                result = self.run_step(step_ref, snapshot, self._guarded(watch))
            except Exception as raised:
                error = raised
        # Past the limit, whatever the step returned or raised came too late.
        if watch.expired:
            self._fail(snapshot, attempt_id, _TIME_LIMIT)
        if isinstance(error, StepFailed):
            self._fail(snapshot, attempt_id, error.reason)
        if error is not None:
            raise error
        try:
            commit_step(self.conn, self.ctx, self.claim, snapshot,
                        _with_park_notice(snapshot, result), node=snapshot.state,
                        attempt_id=attempt_id)
        except CommitRefused as refusal:
            if refusal.reason in _STEP_FAULTS:
                self._fail(snapshot, attempt_id, _STEP_FAULTS[refusal.reason])
            if refusal.reason in _LOST_STEP:
                self._settle(self.conn, snapshot, attempt_id, refusal.reason)
            raise

    def _guarded(self, watch: Watch) -> Handler:
        def handle(kind: str, payload: dict) -> object:
            with watch.call():
                return self.handle(kind, payload)

        return handle

    def _fail(self, snapshot: RunSnapshot, attempt_id: int, reason: str) -> None:
        self._settle(self.conn, snapshot, attempt_id, reason)
        raise _Failed

    def _settle(self, conn: Connection, snapshot: RunSnapshot, attempt_id: int,
                reason: str) -> None:
        """Record a failure, unless it is not the step's to answer for.

        While the switch is active nothing is written: `kill on` ends runners itself. If
        the step is no longer this executor's, the attempt is abandoned. Both raise
        `CommitRefused`.
        """
        lost = None
        with conn.transaction():
            try:
                lock_claimed_run(conn, self.ctx, self.claim, snapshot)
            except CommitRefused as refusal:
                if refusal.reason not in _LOST_STEP:
                    raise
                lost = refusal
            conn.execute(
                "UPDATE aisdlc.step_attempt SET outcome = %s, reason = %s,"
                " ended_at = clock_timestamp() WHERE id = %s AND outcome IS NULL",
                ("abandoned" if lost else "failed", lost.reason if lost else reason,
                 attempt_id))
        if lost:
            raise lost


def _with_park_notice(snapshot: RunSnapshot, result: StepResult) -> StepResult:
    """A step that asks to park cannot send a notice, so the host adds it (FR-024).

    The text is the host's alone. A notice comment is sent even for a stopped run, so it
    must not carry the step's reason.
    """
    if result.blocker is None or result.blocker.kind != "step":
        return result
    message = (f"run {snapshot.run_id} is parked: step {snapshot.step_seq}"
               f" ({snapshot.state}) asked to park")
    notice = NoticeSpec(f"step:{snapshot.run_id}:{snapshot.step_seq}", message)
    return replace(result, notices=(*result.notices, notice))
