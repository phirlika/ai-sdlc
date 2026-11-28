"""The dispatcher's executor: it delivers intended actions and runs the approval timers
(contracts/ports.md "Action handler", research.md R5).

`python -m aisdlc.outbox.dispatcher` runs it, under a supervisor. One delivery:
- takes a session advisory lock on the action's slot, so one slot has one send at a time,
  then a lease on the action;
- cancels the action unsent if a newer one for the slot is not cancelled: newest wins;
- calls `find`, checks the switch and the claim, calls `apply`;
- records the outcome through `commit_system`.

Only a recorded `DeliveryError` counts as a failure. Any other error ends the executor, and
the supervisor starts a new one. An outcome that arrives after the switch came on, or after
the claim was lost, is dropped: `find` recovers it on the next try. While the switch is
active nothing is claimed or sent.
"""

from __future__ import annotations

import logging
import os
import sys
import threading
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from typing import BinaryIO

from psycopg import Connection, Rollback

from aisdlc.approvals import timers
from aisdlc.audit.anchor import ANCHOR_NAME, Anchor, recover
from aisdlc.core import failpoints
from aisdlc.core.clock import SystemClock
from aisdlc.core.commit import CommitContext, CommitRefused, commit_system
from aisdlc.core.config import ConfigError, Limits, Settings, load_settings
from aisdlc.core.types import ActionClaim, BlockerSpec, Change
from aisdlc.db.connection import connect
from aisdlc.notices import service as notices
from aisdlc.outbox.handler import Action, ActionHandler, DeliveryError
from aisdlc.outbox.tracker_comment import KINDS, TrackerComments
from aisdlc.safety.registry import wait_for_start
from aisdlc.safety.switch import SwitchReader

log = logging.getLogger(__name__)

# Advisory lock namespace for the per-slot delivery lock.
_SLOT_LOCK = 0x41495346
MAX_REF_LENGTH = 500
# Why an outcome may be dropped. Any other refusal is a fault.
_LOST = frozenset({"switch_active", "bad_claim", "lease_expired"})

_FREE = "(a.lease_expires_at IS NULL OR a.lease_expires_at <= clock_timestamp())"
_ACTIONS = ("SELECT a.*, r.tracker_item_id FROM aisdlc.intended_action a"
            " JOIN aisdlc.run r ON r.id = a.run_id")


class _Dropped(Exception):
    """The action is no longer pending. The transaction writes nothing."""


class Dispatcher:
    def __init__(self, conn: Connection, ctx: CommitContext,
                 handlers: Mapping[str, ActionHandler], *, limits: Limits,
                 idle_seconds: float = 1.0) -> None:
        """`handlers` maps each action kind to its handler."""
        self.conn, self.ctx, self.handlers = conn, ctx, handlers
        self.limits, self.idle_seconds = limits, idle_seconds

    def run(self, stop: threading.Event) -> None:
        while not stop.is_set():
            if not self.tick():
                stop.wait(self.idle_seconds)

    def tick(self) -> bool:
        """The approval timers, then one action. False if there was no action to handle."""
        timers.tick(self.conn, self.ctx, self.limits)
        return self.run_once()

    def run_once(self) -> bool:
        """Handle the oldest action that is ready. False if there was none."""
        # `_claim` alone decides what is ready.
        pending = self.conn.execute(
            f"{_ACTIONS} WHERE a.status = 'pending' ORDER BY a.id").fetchall()
        for row in pending:
            action = _action(row)
            slot = self._slot(action)
            with self._holding(slot or f"action:{action.id}") as held:
                if not held:
                    continue
                # A replaced action is cancelled at once: it has no send to wait for.
                replaced = self._replacement(action, slot) is not None
                claim = self._claim(action.id, replaced)
                if claim is None:
                    continue
                try:
                    self._handle(action, slot, claim)
                except _Dropped:
                    log.warning("action %s is no longer pending", action.id)
                except CommitRefused as refusal:
                    if refusal.reason not in _LOST:
                        raise
                    log.warning("outcome of action %s dropped: %s", action.id, refusal)
                return True
        return False

    def _slot(self, action: Action) -> str | None:
        """None for an action that cannot be sent: it replaces nothing."""
        handler = self.handlers.get(action.kind)
        if handler is None:
            return None
        try:
            return handler.slot(action)
        except DeliveryError:
            return None

    def _replacement(self, action: Action, slot: str | None) -> int | None:
        """The newest later action for the same slot that is not cancelled. It need not be
        delivered: its text may have reached the outside system all the same."""
        if slot is None:
            return None
        newer = self.conn.execute(
            f"{_ACTIONS} WHERE a.run_id = %s AND a.work_item_id = %s AND a.id > %s"
            " AND a.status <> 'cancelled' ORDER BY a.id DESC",
            (action.run_id, action.work_item_id, action.id)).fetchall()
        return next((row["id"] for row in newer if self._slot(_action(row)) == slot), None)

    @contextmanager
    def _holding(self, key: str) -> Iterator[bool]:
        """A session lock, so it outlasts the transactions of one delivery."""
        held = self.conn.execute("SELECT pg_try_advisory_lock(%s, hashtext(%s)) AS held",
                                 (_SLOT_LOCK, key)).fetchone()["held"]
        try:
            yield held
        finally:
            if held:
                self.conn.execute("SELECT pg_advisory_unlock(%s, hashtext(%s))",
                                  (_SLOT_LOCK, key))

    def _claim(self, action_id: int, replaced: bool) -> ActionClaim | None:
        """Lease the action if it is ready: pending, free and, unless replaced, past its
        backoff. Nothing is claimed while the switch is active."""
        claim = None
        with self.conn.transaction() as transaction:
            if self.ctx.switch.check_for_commit(self.conn).active:
                raise Rollback(transaction)
            row = self.conn.execute(
                "UPDATE aisdlc.intended_action a SET"
                " claim_token = nextval('aisdlc.claim_token_seq'),"
                " lease_expires_at = clock_timestamp() + make_interval(secs => %s)"
                f" WHERE a.id = %s AND a.status = 'pending' AND {_FREE}"
                " AND (%s OR a.next_attempt_at IS NULL OR a.next_attempt_at <= %s)"
                " RETURNING claim_token",
                (self.limits.claim_expiry_seconds, action_id, replaced,
                 self.ctx.clock.now())).fetchone()
            if row is not None:
                claim = ActionClaim(action_id, row["claim_token"])
        return claim

    def _handle(self, action: Action, slot: str | None, claim: ActionClaim) -> None:
        newer = self._replacement(action, slot)
        if newer is not None:
            self._record(action, claim, lambda conn, run: self._cancel(action, newer))
            return
        try:
            ref = self._send(action, claim)
        except DeliveryError as failure:
            why = str(failure)
            self._record(action, claim,
                         lambda conn, run: self._failed(action, slot, claim, run, why))
            return
        if ref is not None:
            self._record(action, claim, lambda conn, run: self._delivered(action, ref))

    def _send(self, action: Action, claim: ActionClaim) -> str | None:
        """None if nothing was sent."""
        handler = self.handlers.get(action.kind)
        if handler is None:
            raise DeliveryError("no handler for this kind")
        existing = handler.find(action)
        failpoints.hit("dispatch.before_apply")
        if not self._may_apply(claim):
            return None
        ref = handler.apply(action, existing)
        failpoints.hit("dispatch.after_apply")
        # The outside system chose it, and a value the database refuses would never count.
        if not (isinstance(ref, str) and 0 < len(ref) <= MAX_REF_LENGTH and ref.isprintable()):
            raise DeliveryError("the reference cannot be saved")
        return ref

    def _may_apply(self, claim: ActionClaim) -> bool:
        """Just before the write: the switch is clear, and no stop or other claim has taken
        the action."""
        if self.ctx.switch.state(self.conn).active:
            return False
        return self.conn.execute(
            "SELECT 1 FROM aisdlc.intended_action WHERE id = %s AND status = 'pending'"
            " AND claim_token = %s AND lease_expires_at > clock_timestamp()",
            (claim.action_id, claim.claim_token)).fetchone() is not None

    # --- outcomes. Each plan runs under the run and action locks --------------------------

    def _record(self, action: Action, claim: ActionClaim, plan) -> None:
        commit_system(self.conn, self.ctx, action.run_id, plan, action_claim=claim)

    def _update(self, action: Action, **values: object) -> None:
        """Change a pending action and end its lease."""
        columns = "".join(f", {name} = %s" for name in values)
        changed = self.conn.execute(
            f"UPDATE aisdlc.intended_action SET lease_expires_at = NULL{columns}"
            " WHERE id = %s AND status = 'pending'", (*values.values(), action.id))
        if changed.rowcount != 1:
            raise _Dropped

    def _status(self, action: Action) -> str:
        return self.conn.execute("SELECT status FROM aisdlc.intended_action WHERE id = %s",
                                 (action.id,)).fetchone()["status"]

    def _cancel(self, action: Action, newer: int) -> Change:
        self._update(action, status="cancelled", next_attempt_at=None,
                     last_error=f"replaced by action {newer}")
        return _change("action_superseded", action, replaced_by=newer)

    def _delivered(self, action: Action, ref: str) -> Change:
        if self._status(action) == "cancelled":
            # A stop overtook the send. The write happened, so the log must show it.
            return _change("sent_after_cancel", action)
        self._update(action, status="delivered", external_ref=ref, next_attempt_at=None,
                     last_error=None)
        self._mark_notice(action, "delivered")
        return _change("action_delivered", action)

    def _failed(self, action: Action, slot: str | None, claim: ActionClaim, run: dict,
                why: str) -> Change:
        if self._status(action) == "cancelled":
            # The write may have happened before the failure.
            return _change("failed_after_cancel", action, error=why)
        newer = self._replacement(action, slot)
        if newer is not None:
            return self._cancel(action, newer)  # it must not park the run
        failures = self.conn.execute(
            "SELECT failures FROM aisdlc.intended_action WHERE id = %s",
            (action.id,)).fetchone()["failures"] + 1
        if failures < self.limits.delivery_attempts:
            wait = timedelta(seconds=2 ** (failures - 1))
            self._update(action, failures=failures, last_error=why,
                         next_attempt_at=self.ctx.clock.now() + wait)
            return _change("delivery_failed", action, failures=failures)
        self._update(action, status="set_aside", failures=failures, last_error=why,
                     next_attempt_at=None)
        if action.kind == notices.COMMENT_KIND:
            # No new notice and no park: either would only send another comment (FR-024).
            self._mark_notice(action, "failed")
            return _change("action_set_aside", action, failures=failures)
        # Host text only: a step chose the kind, target and content.
        reason = f"action {action.id} was set aside after {failures} failed deliveries: {why}"
        parked = "" if run["is_final"] else " is parked"
        # The claim token gives a new notice if a retried action is set aside again.
        notices.add(self.conn, self.ctx.clock, action.run_id,
                    f"set_aside:{action.id}:claim-{claim.claim_token}",
                    f"run {action.run_id}{parked}: {reason}")
        change = _change("action_set_aside", action, failures=failures)
        if run["is_final"]:
            return change  # a final run keeps its state (FR-010)
        return Change(
            event=change.event, detail=change.detail, fingerprints=change.fingerprints,
            next_state="parked",
            blocker=BlockerSpec("set_aside_action", str(action.id), reason))

    def _mark_notice(self, action: Action, status: str) -> None:
        if action.kind == notices.COMMENT_KIND:
            notices.set_comment_status(self.conn, action.content.get("notice_id"), status)


def _action(row: dict) -> Action:
    return Action(row["id"], row["run_id"], row["work_item_id"], row["kind"], row["target"],
                  row["content"], row["tracker_item_id"])


def _change(event: str, action: Action, **detail: object) -> Change:
    return Change(event=event, detail={"action_id": action.id} | detail)


@contextmanager
def open_dispatcher(settings: Settings) -> Iterator[Dispatcher]:
    """The executor's real parts."""
    if not settings.tracker_url:
        raise ConfigError("the dispatcher needs AISDLC_TRACKER_URL")
    comments = TrackerComments(settings.tracker_url,
                               timeout=settings.limits.delivery_timeout_seconds)
    anchor = Anchor(settings.state_dir / ANCHOR_NAME)
    with connect(settings) as conn:
        recover(conn, anchor)  # before this process writes any audit entry (research.md R7)
        yield Dispatcher(
            conn, CommitContext(SwitchReader(settings.state_dir), anchor, SystemClock(),
                                role="dispatcher"),
            dict.fromkeys(KINDS, comments), limits=settings.limits)


def main(start: BinaryIO | None = None) -> int:
    # Nothing is read or opened until the supervisor has registered this process.
    if wait_for_start(sys.stdin.buffer if start is None else start) is None:
        return 0
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    settings = load_settings("host", Path(os.environ.get("AISDLC_ENV_DIR", ".")))
    with open_dispatcher(settings) as dispatcher:
        dispatcher.run(threading.Event())
    return 0


if __name__ == "__main__":
    sys.exit(main())
