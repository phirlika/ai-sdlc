"""Owner commands that act on runs (contracts/cli.md).

Only retry is here so far; stop, resume and action retry are the rest of task T045.
"""

from __future__ import annotations

from psycopg import Connection

from aisdlc.core.commit import CommitContext, CommitRefused, commit_owner
from aisdlc.core.types import Change
from aisdlc.graph.versions import CURRENT_FORMAT_VERSION
from aisdlc.queue.jobs import enqueue, first_job_class


def retry(conn: Connection, ctx: CommitContext, run_id: int) -> int:
    """Start a new run linked to a stopped one, which stays unchanged (FR-001).

    It reads only columns whose meaning does not change between format versions.
    """
    created: list[int] = []

    def plan(conn: Connection, run: dict) -> Change:
        if run["state"] != "stopped":
            raise CommitRefused("not_stopped", "only a stopped run can be retried")
        new = conn.execute(
            "INSERT INTO aisdlc.run (tracker_item_id, repository, kind, priority, state,"
            " is_final, release_enabled, retry_of, format_version, script)"
            " VALUES (%s, %s, %s, %s, 'received', false, %s, %s, %s, %s)"
            " ON CONFLICT (tracker_item_id) WHERE NOT is_final DO NOTHING RETURNING id",
            (run["tracker_item_id"], run["repository"], run["kind"], run["priority"],
             run["release_enabled"], run_id, CURRENT_FORMAT_VERSION,
             run["script"])).fetchone()
        if new is None:
            raise CommitRefused("item_has_unfinished_run", run["tracker_item_id"])
        enqueue(conn, new["id"], first_job_class(run["priority"]))
        created.append(new["id"])
        return Change(event="run_retried", detail={"new_run_id": new["id"]})

    commit_owner(conn, ctx, run_id, plan)
    return created[0]
