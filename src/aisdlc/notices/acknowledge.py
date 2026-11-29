"""The owner has seen a notice (FR-024).

Apart from `service`, which `core.commit` imports. It changes no run, so it is allowed
while the kill switch is active.
"""

from __future__ import annotations

from psycopg import Connection

from aisdlc.audit.chain import audited_transaction
from aisdlc.core.commit import CommitContext, CommitRefused


def acknowledge(conn: Connection, ctx: CommitContext, notice_id: int) -> None:
    with audited_transaction(conn, ctx.anchor, ctx.clock) as audit:
        if conn.execute("SELECT current_user AS u").fetchone()["u"] != "aisdlc_owner":
            raise CommitRefused("not_owner", "this command needs the owner role")
        notice = conn.execute(
            "SELECT run_id, acknowledged_at FROM aisdlc.notice WHERE id = %s FOR UPDATE",
            (notice_id,)).fetchone()
        if notice is None:
            raise CommitRefused("no_such_notice")
        if notice["acknowledged_at"] is not None:
            raise CommitRefused("already_acknowledged")
        conn.execute("UPDATE aisdlc.notice SET acknowledged_at = %s WHERE id = %s",
                     (ctx.clock.now(), notice_id))
        audit.append(role=ctx.role, event="notice_acknowledged", run_id=notice["run_id"],
                     detail=ctx.audit_detail({"notice_id": notice_id}))
