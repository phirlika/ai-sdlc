"""The trigger entry point: one run per tracker item (FR-001).

Accepted while the kill switch is active, so that no trigger is lost; nothing claims the
job until the switch is cleared (contracts/cli.md).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from psycopg import Connection

from aisdlc.audit.chain import audited_transaction
from aisdlc.core.commit import CommitContext, CommitRefused
from aisdlc.graph.versions import CURRENT_FORMAT_VERSION
from aisdlc.queue.jobs import enqueue, first_job_class


@dataclass(frozen=True)
class IntakeOutcome:
    run_id: int
    created: bool


def submit(conn: Connection, ctx: CommitContext, *, item: str, delivery_id: str,
           repository: str, script: str, scripts: Mapping[str, bool],
           priority: str = "normal", kind: str = "normal") -> IntakeOutcome:
    """`scripts` maps each known script to whether it declares release enabled.

    A repeat or an edit of a known item reports its newest run and writes nothing.
    """
    if script not in scripts:
        raise CommitRefused("unknown_script", script)
    with audited_transaction(conn, ctx.anchor, ctx.clock) as audit:
        # No conflict target: either unique index on the item may be the one that fires.
        created = conn.execute(
            "INSERT INTO aisdlc.run (tracker_item_id, repository, kind, priority, state,"
            " is_final, release_enabled, format_version, script)"
            " VALUES (%s, %s, %s, %s, 'received', false, %s, %s, %s)"
            " ON CONFLICT DO NOTHING RETURNING id",
            (item, repository, kind, priority, scripts[script], CURRENT_FORMAT_VERSION,
             script)).fetchone()
        if created is None:
            existing = conn.execute(
                "SELECT id FROM aisdlc.run WHERE tracker_item_id = %s ORDER BY id DESC LIMIT 1",
                (item,)).fetchone()
            return IntakeOutcome(existing["id"], False)
        run_id = created["id"]
        enqueue(conn, run_id, first_job_class(priority))
        audit.append(role=ctx.role, event="run_received", run_id=run_id,
                     detail={"tracker_item_id": item, "delivery_id": delivery_id,
                             "repository": repository, "kind": kind, "priority": priority,
                             "script": script, "release_enabled": scripts[script]})
    return IntakeOutcome(run_id, True)
