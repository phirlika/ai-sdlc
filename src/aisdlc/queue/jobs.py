"""Job classes and queuing. Claim order is class, then age (FR-006)."""

from __future__ import annotations

from psycopg import Connection

URGENT, REWORK, NEW = 0, 1, 2


def first_job_class(priority: str) -> int:
    return URGENT if priority == "p0" else NEW


def enqueue(conn: Connection, run_id: int, job_class: int) -> None:
    conn.execute("INSERT INTO aisdlc.job (run_id, class) VALUES (%s, %s)", (run_id, job_class))
