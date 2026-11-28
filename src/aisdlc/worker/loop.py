"""The worker's executor (contracts/ports.md "Processes and supervision"): it claims one job
at a time, keeps the claim alive and advances the run until it waits, parks or ends.

`python -m aisdlc.worker.loop` runs it, under a supervisor. What ends a job early:
- A refused commit: the job is abandoned. A claim that is still open expires.
- A runner that may not start: the same.
- Saved state that must not be read, a script that does not exist, or a run that never
  waits or ends: the run is parked, which closes the job.
- Any other error: the executor exits and the supervisor starts a new one. The job is
  claimed again once its claim expires.

A lost claim, which includes a job closed by a stop or a park, also ends the runner. A
model or tool call in flight is not ended that way.

While the switch is active it claims nothing. `StepAttempts` handles each step's attempts,
and `commit_step` counts `run.attempts`.
"""

from __future__ import annotations

import logging
import os
import sys
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO

from psycopg import Connection

from aisdlc.audit.anchor import Anchor, recover
from aisdlc.core.clock import SystemClock
from aisdlc.core.commit import CommitContext, CommitRefused, commit_step
from aisdlc.core.config import Limits, Settings, load_settings
from aisdlc.core.types import BlockerSpec, JobClaim, NoticeSpec, RunSnapshot, StepResult
from aisdlc.db.connection import connect
from aisdlc.fakes import steps
from aisdlc.graph import build, versions
from aisdlc.queue.claim import claim_next, renew
from aisdlc.runner.host import Handler, StepFailed, StepHost
from aisdlc.safety.registry import Registry, StartRefused, wait_for_start
from aisdlc.safety.switch import SwitchReader
from aisdlc.safety.watchdog import Watchdog
from aisdlc.worker.attempts import RunStep, StepAttempts

log = logging.getLogger(__name__)

ANCHOR_NAME = "audit-anchor.jsonl"

Connect = Callable[[], Connection]


def refuse_requests(kind: str, payload: dict) -> object:
    """001 has no gateway or tools yet (T071), so every request is refused."""
    raise StepFailed("refused_request", "no handler for this request")


class Heartbeat:
    """Renews one claim while its job is worked on.

    It has a thread and a connection of its own, because the working connection is busy
    during commits. It never revives a lost claim. Once a renewal is refused it calls
    `on_lost` at every interval, so a runner that starts later is ended too. It writes
    nothing about the loss: the next commit is what refuses. A renewal that only raises
    does not show the claim is lost.
    """

    def __init__(self, connect: Connect, limits: Limits, claim: JobClaim,
                 on_lost: Callable[[], None]) -> None:
        self._connect, self._limits, self._claim = connect, limits, claim
        self._on_lost = on_lost
        self._done = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def __enter__(self) -> Heartbeat:
        self._thread.start()
        return self

    def __exit__(self, *raised: object) -> None:
        self._done.set()
        self._thread.join()

    def _run(self) -> None:
        conn = None
        lost = False
        try:
            while not self._done.wait(self._limits.claim_renew_seconds):
                if lost:
                    self._on_lost()
                    continue
                try:
                    conn = conn or self._connect()
                    if not renew(conn, self._limits, self._claim):
                        # Expired, taken over, or closed: by a stop, a park or the job's
                        # own last commit, which leaves no runner.
                        lost = True
                        self._on_lost()
                except Exception:
                    # The claim outlasts several intervals, so try again with a new
                    # connection.
                    log.warning("could not renew job %s", self._claim.job_id, exc_info=True)
                    if conn is not None:
                        conn.close()
                    conn = None
        finally:
            if conn is not None:
                conn.close()


class Worker:
    def __init__(
        self, conn: Connection, ctx: CommitContext, *, limits: Limits, name: str,
        run_step: RunStep, checkpointer: build.PostgresSaver, watchdog: Watchdog,
        connect: Connect, handle: Handler = refuse_requests,
        step_ref: build.StepRef = steps.step_ref, idle_seconds: float = 1.0,
    ) -> None:
        """`name` is recorded on each claim. `connect` opens a further host connection."""
        self.conn, self.ctx, self.limits, self.name = conn, ctx, limits, name
        self.run_step, self.handle, self.step_ref = run_step, handle, step_ref
        self.checkpointer = checkpointer
        self.watchdog = watchdog
        self.connect = connect
        self.idle_seconds = idle_seconds

    def run(self, stop: threading.Event) -> None:
        while not stop.is_set():
            if not self.run_once():
                stop.wait(self.idle_seconds)

    def run_once(self) -> bool:
        """Work on the next job. False if there was none to claim."""
        claim = claim_next(self.conn, self.ctx.switch, self.limits, self.name)
        if claim is None:
            return False
        with Heartbeat(self.connect, self.limits, claim, self.watchdog.end_runners):
            try:
                self._advance(claim)
            except (CommitRefused, StartRefused) as refusal:
                log.warning("job %s of run %s abandoned: %s", claim.job_id, claim.run_id,
                            refusal)
        return True

    def _advance(self, claim: JobClaim) -> None:
        attempts = StepAttempts(
            self.conn, self.ctx, claim, limits=self.limits, run_step=self.run_step,
            handle=self.handle, watchdog=self.watchdog, connect=self.connect)
        try:
            build.advance(self.conn, self.ctx, claim, checkpointer=self.checkpointer,
                          step_ref=self.step_ref, perform_step=attempts.perform)
        except versions.FormatRefused as refusal:
            result = versions.refusal_result(claim.run_id, refusal)
            self._park(claim, lambda run: result)
        except steps.UnknownScript:
            self._park(claim, lambda run: _cannot_run(claim, run, "its script does not exist"))
        except build.RunawayGraph:
            self._park(claim, lambda run: _cannot_run(
                claim, run, "it made too many moves without waiting or ending"))

    def _park(self, claim: JobClaim, result_for: Callable[[dict], StepResult]) -> None:
        # Only columns whose meaning does not change between format versions.
        run = self.conn.execute("SELECT state, step_seq FROM aisdlc.run WHERE id = %s",
                                (claim.run_id,)).fetchone()
        snapshot = RunSnapshot(claim.run_id, run["state"], run["step_seq"])
        commit_step(self.conn, self.ctx, claim, snapshot, result_for(run), node=run["state"])


def _cannot_run(claim: JobClaim, run: dict, why: str) -> StepResult:
    """A park for a refusal that retrying cannot fix (data-model.md "run_blocker")."""
    message = f"run {claim.run_id} is parked: step {run['step_seq']} ({run['state']}): {why}"
    # The claim token makes a park after `run resume` give a new notice.
    cause = f"step_failure:{claim.run_id}:{run['step_seq']}:claim-{claim.claim_token}"
    return StepResult(
        next_state="parked", consumes_step=False,
        blocker=BlockerSpec("step_failure", str(run["step_seq"]), message),
        notices=(NoticeSpec(cause, message),))


@contextmanager
def open_worker(settings: Settings, owner: str) -> Iterator[Worker]:
    """The executor's real parts. `owner` is its registry entry id."""
    switch = SwitchReader(settings.state_dir)
    anchor = Anchor(settings.state_dir / ANCHOR_NAME)
    registry = Registry(settings.state_dir)
    limits = settings.limits
    with connect(settings) as conn, connect(settings) as checkpoints:
        recover(conn, anchor)  # before this process writes any audit entry (research.md R7)
        # Both latches. Runners start on the working thread, outside any transaction.
        host = StepHost(registry, owner=owner, check_switch=lambda: switch.state(conn))
        watchdog = Watchdog(registry, owner, time_limit=limits.step_time_limit_seconds,
                            interval=limits.watchdog_interval_seconds)
        yield Worker(
            conn, CommitContext(switch, anchor, SystemClock(), role="worker"),
            limits=limits, name=owner, run_step=host.run,
            checkpointer=build.open_checkpointer(checkpoints), watchdog=watchdog,
            connect=lambda: connect(settings))


def main(start: BinaryIO | None = None) -> int:
    # Nothing is read or opened until the supervisor has registered this process.
    owner = wait_for_start(sys.stdin.buffer if start is None else start)
    if owner is None:
        return 0
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    settings = load_settings("host", Path(os.environ.get("AISDLC_ENV_DIR", ".")))
    with open_worker(settings, owner) as worker:
        worker.run(threading.Event())
    return 0


if __name__ == "__main__":
    sys.exit(main())
