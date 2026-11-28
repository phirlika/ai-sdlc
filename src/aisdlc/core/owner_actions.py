"""Owner commands that act on runs and actions (contracts/cli.md).

For a run with an unsupported saved format, only stop and retry are allowed (FR-012).
"""

from __future__ import annotations

from psycopg import Connection

from aisdlc.core import blockers
from aisdlc.core.commit import CommitContext, CommitRefused, commit_owner
from aisdlc.core.types import Change
from aisdlc.graph.build import check_checkpoint, open_checkpointer
from aisdlc.graph.versions import CURRENT_FORMAT_VERSION, FormatRefused, is_supported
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


def stop(conn: Connection, ctx: CommitContext, run_id: int, *, reason: str) -> None:
    """Allowed while the kill switch is active. It reads and writes only what is stable
    between format versions."""

    def plan(conn: Connection, run: dict) -> Change:
        if not reason.strip():
            raise CommitRefused("reason_required", "stopping needs a reason")
        return Change(event="run_stopped", next_state="stopped", reason=reason)

    commit_owner(conn, ctx, run_id, plan)


def resume(conn: Connection, ctx: CommitContext, run_id: int) -> None:
    """Clear the causes that need no other command, and grant the step new attempts."""

    def plan(conn: Connection, run: dict) -> Change:
        clearable = [b for b in blockers.open_blockers(conn, run_id)
                     if b["kind"] in blockers.RESUMABLE]
        if not clearable:
            raise CommitRefused("nothing_to_resume", "no cause that resume can clear")
        if not is_supported(run["format_version"]):
            raise CommitRefused("unsupported_format")
        try:
            check_checkpoint(open_checkpointer(conn), run_id)
        except FormatRefused as refusal:
            raise CommitRefused("unsupported_format", str(refusal)) from None
        conn.execute(
            "UPDATE aisdlc.step_attempt SET reset_at = clock_timestamp()"
            " WHERE run_id = %s AND step_seq = %s AND reset_at IS NULL",
            (run_id, run["step_seq"]))
        return blockers.clearing(conn, run, [b["id"] for b in clearable], event="run_resumed",
                                 detail={"cleared": [b["kind"] for b in clearable]})

    commit_owner(conn, ctx, run_id, plan)


def retry_action(conn: Connection, ctx: CommitContext, action_id: int) -> None:
    """Send a set-aside action again, with a new failure count (FR-010)."""
    found = conn.execute(
        "SELECT run_id FROM aisdlc.intended_action WHERE id = %s", (action_id,)).fetchone()
    if found is None:
        raise CommitRefused("no_such_action")

    def plan(conn: Connection, run: dict) -> Change:
        if not is_supported(run["format_version"]):
            raise CommitRefused("unsupported_format")
        retried = conn.execute(
            "UPDATE aisdlc.intended_action SET status = 'pending', failures = 0,"
            " next_attempt_at = NULL, claim_token = NULL, lease_expires_at = NULL"
            " WHERE id = %s AND status = 'set_aside' RETURNING fingerprint",
            (action_id,)).fetchone()
        if retried is None:
            raise CommitRefused("not_set_aside", "only a set-aside action can be retried")
        cleared = [b["id"] for b in blockers.open_blockers(conn, run["id"])
                   if (b["kind"], b["ref"]) == ("set_aside_action", str(action_id))]
        return blockers.clearing(conn, run, cleared, event="action_retried",
                                 detail={"action_id": action_id},
                                 fingerprints=[retried["fingerprint"]])

    commit_owner(conn, ctx, found["run_id"], plan)
