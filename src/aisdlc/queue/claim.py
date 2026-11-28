"""Claiming and renewing jobs (research.md R4, data-model.md "job").

Lease expiry uses the database clock, so workers need not agree on the time.
"""

from __future__ import annotations

from psycopg import Connection, Rollback

from aisdlc.core.config import Limits
from aisdlc.core.transitions import WAITING
from aisdlc.core.types import JobClaim
from aisdlc.queue.jobs import NEW
from aisdlc.safety.switch import SwitchReader

# Advisory lock namespace for the per-repository claim lock.
_REPOSITORY_LOCK = 0x41495345

# A job that a worker could take now.
_OPEN = ("(j.status = 'queued'"
         " OR (j.status = 'claimed' AND j.lease_expires_at <= clock_timestamp()))")

# A run waiting for a decision, directly or while parked (FR-013). A decision or a stop
# takes it out of this set.
_AWAITING_REVIEW = """
    SELECT count(*) FROM aisdlc.run w
    WHERE w.repository = r.repository AND EXISTS (
        SELECT 1 FROM aisdlc.approval a
        WHERE a.run_id = w.id AND a.status = 'waiting'
          AND a.gate = CASE coalesce(w.parked_from, w.state)
                       {gates} END)
""".format(gates=" ".join(f"WHEN '{state}' THEN '{gate}'" for state, gate in WAITING.items()))

# The review limit holds back only the first job of a normal, non-urgent run.
_CLAIMABLE = f"""
    SELECT j.id, j.run_id FROM aisdlc.job j JOIN aisdlc.run r ON r.id = j.run_id
    WHERE {_OPEN}
      AND NOT (j.class = {NEW} AND r.state = 'received' AND r.kind = 'normal' AND r.priority <> 'p0'
               AND ({_AWAITING_REVIEW}) >= %(review_limit)s)
    ORDER BY j.class, j.enqueued_at, j.id
    LIMIT 1
    FOR UPDATE OF j SKIP LOCKED
"""


def claim_next(conn: Connection, switch: SwitchReader, limits: Limits,
               worker: str) -> JobClaim | None:
    """Take the next job, or return None. Nothing is claimed while the switch is active."""
    claimed = None
    with conn.transaction() as transaction:
        state = switch.check_for_commit(conn)
        if state.active:
            # Also covers a lock that could not be taken, which spoils the transaction.
            raise Rollback(transaction)
        # One claim at a time per repository (T038). This does not reserve a review slot:
        # two workers could each start a first job before either reaches review (R12).
        conn.execute(
            "SELECT pg_advisory_xact_lock(%s, hashtext(repository)) FROM ("
            f" SELECT DISTINCT r.repository FROM aisdlc.job j"
            f" JOIN aisdlc.run r ON r.id = j.run_id WHERE {_OPEN}"
            " ORDER BY 1) AS waiting_repositories", (_REPOSITORY_LOCK,))
        job = conn.execute(_CLAIMABLE, {"review_limit": limits.review_limit}).fetchone()
        if job is None:
            raise Rollback(transaction)
        token = conn.execute(
            "UPDATE aisdlc.job SET status = 'claimed',"
            " claim_token = nextval('aisdlc.claim_token_seq'), claimed_by = %s,"
            " lease_expires_at = clock_timestamp() + make_interval(secs => %s)"
            " WHERE id = %s RETURNING claim_token",
            (worker, limits.claim_expiry_seconds, job["id"])).fetchone()["claim_token"]
        claimed = JobClaim(job["id"], job["run_id"], token)
    return claimed


def renew(conn: Connection, limits: Limits, claim: JobClaim) -> bool:
    """False means the claim is lost: expired, taken over or closed."""
    renewed = conn.execute(
        "UPDATE aisdlc.job SET lease_expires_at ="
        " clock_timestamp() + make_interval(secs => %s)"
        " WHERE id = %s AND claim_token = %s AND status = 'claimed'"
        " AND lease_expires_at > clock_timestamp()",
        (limits.claim_expiry_seconds, claim.job_id, claim.claim_token))
    return renewed.rowcount == 1
