"""The "needs attention" list (FR-024).

The `notice` row is the official record. A tracker comment is also queued; what happens
to that comment changes only `notice.comment_status`.
"""

from __future__ import annotations

from psycopg import Connection
from psycopg.types.json import Jsonb

COMMENT_KIND = "notice_comment"


def add(conn: Connection, clock, run_id: int, cause_key: str, message: str) -> bool:
    """Call inside the transaction that records the cause. False if it is already listed."""
    with conn.transaction():
        notice = conn.execute(
            "INSERT INTO aisdlc.notice (run_id, cause_key, message, created_at)"
            " VALUES (%s, %s, %s, %s) ON CONFLICT (cause_key) DO NOTHING RETURNING id",
            (run_id, cause_key, message, clock.now())).fetchone()
        if notice is None:
            return False
        item = conn.execute(
            "SELECT tracker_item_id FROM aisdlc.run WHERE id = %s", (run_id,)).fetchone()
        content = {"body": message, "slot": cause_key, "notice_id": notice["id"]}
        conn.execute(
            "INSERT INTO aisdlc.intended_action (run_id, work_item_id, step, fingerprint,"
            " kind, target, content) VALUES (%s, 'main', %s, %s, %s, %s, %s)"
            " ON CONFLICT ON CONSTRAINT action_key DO NOTHING",
            (run_id, f"notice/{COMMENT_KIND}", cause_key, COMMENT_KIND,
             item["tracker_item_id"], Jsonb(content)))
    return True


def set_comment_status(conn: Connection, notice_id: int, status: str) -> None:
    conn.execute("UPDATE aisdlc.notice SET comment_status = %s WHERE id = %s",
                 (status, notice_id))
