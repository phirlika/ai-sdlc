"""Owner approval and rejection (FR-011, contracts/cli.md).

A decision is only recorded here. The worker applies it in the run's next job, and the
commit paths allow only the move that matches it.
"""

from __future__ import annotations

from psycopg import Connection

from aisdlc.core import blockers
from aisdlc.core.commit import CommitContext, CommitRefused, commit_owner
from aisdlc.core.transitions import WAITING
from aisdlc.core.types import Change
from aisdlc.graph.versions import is_supported
from aisdlc.queue.jobs import enqueue


def approve(conn: Connection, ctx: CommitContext, run_id: int, *, gate: str,
            fingerprint: str, approver: str) -> None:
    _decide(conn, ctx, run_id, gate, fingerprint, approver, "approved", None)


def reject(conn: Connection, ctx: CommitContext, run_id: int, *, gate: str,
           fingerprint: str, approver: str, reason: str) -> None:
    _decide(conn, ctx, run_id, gate, fingerprint, approver, "rejected", reason)


def _decide(conn: Connection, ctx: CommitContext, run_id: int, gate: str, fingerprint: str,
            approver: str, status: str, reason: str | None) -> None:
    def plan(conn: Connection, run: dict) -> Change:
        if status == "rejected" and not (reason or "").strip():
            raise CommitRefused("reason_required", "rejecting needs a reason")
        if not is_supported(run["format_version"]):
            raise CommitRefused("unsupported_format")
        if WAITING.get(run["parked_from"] or run["state"]) != gate:
            raise CommitRefused("not_waiting", f"the run is not waiting at the {gate} gate")
        waiting = conn.execute(
            "SELECT id, fingerprint FROM aisdlc.approval WHERE run_id = %s AND gate = %s"
            " AND status = 'waiting'", (run_id, gate)).fetchone()
        if waiting is None:
            raise CommitRefused("no_pending_approval")
        if waiting["fingerprint"] != fingerprint:
            raise CommitRefused("wrong_fingerprint", "it is not the artifact awaiting review")
        conn.execute(
            "UPDATE aisdlc.approval SET status = %s, approver = %s, decided_at = %s"
            " WHERE id = %s", (status, approver, ctx.clock.now(), waiting["id"]))
        detail = {"gate": gate, "approver": approver}
        if reason is not None:
            detail["rejection_reason"] = reason
        timeouts = [b["id"] for b in blockers.open_blockers(conn, run_id)
                    if b["kind"] == "approval_timeout"]
        change = blockers.clearing(conn, run, timeouts, event=f"approval_{status}",
                                   detail=detail, fingerprints=[fingerprint])
        if run["state"] != "parked":
            enqueue(conn, run_id, blockers.follow_on_class(run))
        return change

    commit_owner(conn, ctx, run_id, plan)
