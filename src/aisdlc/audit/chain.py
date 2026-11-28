"""The hash chain and the only way to append to it."""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC

from psycopg import Connection
from psycopg.pq import TransactionStatus
from psycopg.types.json import Jsonb

from aisdlc.audit.anchor import AUDIT_LOCK, Anchor
from aisdlc.core import failpoints

GENESIS = "0" * 64
_HASHED = ("seq", "at", "role", "event", "run_id", "input_fingerprints", "detail", "prev_hash")
_log = logging.getLogger(__name__)


def _require_stable(value: object) -> None:
    """Refuse values that might read back from the database differently."""
    if value is None or isinstance(value, (str, bool, int)):
        return
    if isinstance(value, (list, tuple)):
        for item in value:
            _require_stable(item)
        return
    if isinstance(value, dict) and all(isinstance(key, str) for key in value):
        for item in value.values():
            _require_stable(item)
        return
    raise ValueError(f"audit data cannot hold a {type(value).__name__}; use text")


def entry_hash(entry: Mapping) -> str:
    body = {key: entry[key] for key in _HASHED}
    body["at"] = body["at"].astimezone(UTC).isoformat(timespec="microseconds")
    _require_stable(body)
    text = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode()).hexdigest()


@dataclass(frozen=True)
class Appended:
    seq: int
    hash: str


class AuditWriter:
    def __init__(self, conn: Connection, anchor: Anchor, clock) -> None:
        self._conn, self._anchor, self._clock = conn, anchor, clock
        self.written: list[Appended] = []

    def append(self, *, role: str, event: str, run_id: int | None = None,
               input_fingerprints: list | tuple = (), detail: dict | None = None) -> Appended:
        if not role:
            raise ValueError("every audit entry needs the acting role")
        self._conn.execute("SELECT pg_advisory_xact_lock(%s, %s)", AUDIT_LOCK)
        last = self._conn.execute(
            "SELECT seq, hash FROM aisdlc.audit_entry ORDER BY seq DESC LIMIT 1"
        ).fetchone()
        entry = {
            "seq": last["seq"] + 1 if last else 1,
            "at": self._clock.now(),
            "role": role,
            "event": event,
            "run_id": run_id,
            "input_fingerprints": list(input_fingerprints),
            "detail": detail or {},
            "prev_hash": last["hash"] if last else GENESIS,
        }
        digest = entry_hash(entry)
        self._anchor.intent(entry["seq"], digest)  # on disk before the commit
        self._conn.execute(
            "INSERT INTO aisdlc.audit_entry (seq, at, role, event, run_id,"
            " input_fingerprints, detail, prev_hash, hash)"
            " VALUES (%(seq)s, %(at)s, %(role)s, %(event)s, %(run_id)s,"
            " %(input_fingerprints)s, %(detail)s, %(prev_hash)s, %(hash)s)",
            entry | {"input_fingerprints": Jsonb(entry["input_fingerprints"]),
                     "detail": Jsonb(entry["detail"]), "hash": digest},
        )
        appended = Appended(entry["seq"], digest)
        self.written.append(appended)
        return appended


@contextmanager
def audited_transaction(conn: Connection, anchor: Anchor, clock) -> Iterator[AuditWriter]:
    """One transaction. Anchor lines are confirmed only after it has really committed."""
    if conn.info.transaction_status != TransactionStatus.IDLE:
        # Inside an outer transaction we would confirm before the commit happened.
        raise RuntimeError("audited_transaction cannot be nested in another transaction")
    writer = AuditWriter(conn, anchor, clock)
    with conn.transaction():
        yield writer
        failpoints.hit("commit.before_commit")
    failpoints.hit("commit.after_commit")
    for entry in writer.written:
        try:
            anchor.confirm(entry.seq, entry.hash)
        except OSError:
            # The commit stands. `recover` confirms this entry at the next start.
            _log.exception("could not confirm audit entry %s in the anchor", entry.seq)
