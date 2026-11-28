"""What lets a run leave `parked` (data-model.md "run_blocker").

Blockers are raised only by `core/commit.py`. This decides what clearing them does.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from psycopg import Connection

from aisdlc.core.transitions import WAITING
from aisdlc.core.types import Change
from aisdlc.queue.jobs import REWORK, URGENT

# Kinds that `run resume` clears. The others have their own command.
RESUMABLE = frozenset({"rate_limit", "format_version", "step", "step_failure"})


def open_blockers(conn: Connection, run_id: int) -> list[dict]:
    return conn.execute(
        "SELECT * FROM aisdlc.run_blocker WHERE run_id = %s AND cleared_at IS NULL"
        " ORDER BY id", (run_id,)).fetchall()


def follow_on_class(run: dict) -> int:
    """The class of any job after a run's first one (research.md R11)."""
    return URGENT if run["priority"] == "p0" else REWORK


def decision(conn: Connection, run_id: int, gate: str) -> str | None:
    """The decision on the gate's latest approval that is not void, if one was made."""
    latest = conn.execute(
        "SELECT status FROM aisdlc.approval WHERE run_id = %s AND gate = %s"
        " AND status <> 'void' ORDER BY id DESC LIMIT 1", (run_id, gate)).fetchone()
    decided = latest is not None and latest["status"] in ("approved", "rejected")
    return latest["status"] if decided else None


def _has_work(conn: Connection, run_id: int, state: str) -> bool:
    """A step is runnable, or a recorded decision is waiting to be applied."""
    gate = WAITING.get(state)
    return gate is None or decision(conn, run_id, gate) is not None


def clearing(conn: Connection, run: dict, blocker_ids: Sequence[int], *, event: str,
             detail: Mapping, fingerprints: Sequence[str] = ()) -> Change:
    """The change that clears these blockers. The run leaves `parked` only if none remain.

    Call it under the run lock, after writing anything that counts as work to do.
    """
    change = {"event": event, "detail": detail, "fingerprints": tuple(fingerprints),
              "clear_blockers": tuple(blocker_ids)}
    if run["state"] != "parked":
        return Change(**change)
    if any(b["id"] not in blocker_ids for b in open_blockers(conn, run["id"])):
        return Change(**change)
    back = run["parked_from"]
    job_class = follow_on_class(run) if _has_work(conn, run["id"], back) else None
    return Change(next_state=back, enqueue_class=job_class, **change)
