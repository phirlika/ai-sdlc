"""The reminder at 4 hours and the park at 72 hours (FR-011).

The dispatcher calls `tick`. Time under the kill switch counts, so after a pause every
overdue step happens, in order.
"""

from __future__ import annotations

from datetime import timedelta

from psycopg import Connection

from aisdlc.core.commit import CommitContext, CommitRefused, commit_system
from aisdlc.core.config import Limits
from aisdlc.core.transitions import WAITING
from aisdlc.core.types import BlockerSpec, Change
from aisdlc.notices import service as notices

# Approvals still undecided for a run that is waiting on them, parked or not.
_PENDING = """
    SELECT a.* FROM aisdlc.approval a JOIN aisdlc.run r ON r.id = a.run_id
    WHERE a.status = 'waiting' AND NOT r.is_final
      AND a.gate = CASE coalesce(r.parked_from, r.state) {gates} END
""".format(gates=" ".join(f"WHEN '{state}' THEN '{gate}'" for state, gate in WAITING.items()))


class _NoLongerDue(Exception):
    """Something changed before the run was locked. The transaction writes nothing."""


def tick(conn: Connection, ctx: CommitContext, limits: Limits) -> None:
    """Do every step that is due. Does nothing while the kill switch is active."""
    if ctx.switch.state(conn).active:
        return
    now = ctx.clock.now()
    # (column that records the step, how old the request must be, what to do)
    steps = (("reminded_at", timedelta(seconds=limits.approval_reminder_seconds), _remind),
             ("timed_out_at", timedelta(seconds=limits.approval_park_seconds), _time_out))
    for approval in conn.execute(_PENDING + " ORDER BY a.requested_at, a.id").fetchall():
        for column, age, act in steps:
            if approval[column] is not None or now - approval["requested_at"] < age:
                continue
            try:
                _apply(conn, ctx, approval, column, act, now)
            except _NoLongerDue:
                break
            except CommitRefused as refusal:
                if refusal.reason == "switch_active":
                    return
                raise


def _apply(conn, ctx, approval, column, act, now) -> None:
    def plan(conn: Connection, run: dict) -> Change:
        current = conn.execute(_PENDING + " AND a.id = %s", (approval["id"],)).fetchone()
        if current is None or current[column] is not None:
            raise _NoLongerDue
        conn.execute(f"UPDATE aisdlc.approval SET {column} = %s WHERE id = %s",
                     (now, approval["id"]))
        return act(conn, ctx, current)

    commit_system(conn, ctx, approval["run_id"], plan)


def _remind(conn: Connection, ctx: CommitContext, approval: dict) -> Change:
    notices.add(conn, ctx.clock, approval["run_id"], f"approval_reminder:{approval['id']}",
                f"The {approval['gate']} is still waiting for your decision.")
    return Change(event="approval_reminder", detail={"gate": approval["gate"]},
                  fingerprints=(approval["fingerprint"],))


def _time_out(conn: Connection, ctx: CommitContext, approval: dict) -> Change:
    reason = f"the {approval['gate']} approval timed out"
    notices.add(conn, ctx.clock, approval["run_id"], f"approval_timeout:{approval['id']}",
                f"Run parked: {reason}.")
    return Change(event="approval_timed_out", next_state="parked",
                  detail={"gate": approval["gate"]},
                  fingerprints=(approval["fingerprint"],),
                  blocker=BlockerSpec("approval_timeout", str(approval["id"]), reason))
