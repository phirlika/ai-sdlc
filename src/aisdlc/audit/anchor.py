"""The copy of the audit chain's fingerprints kept outside the database (research.md R7).

An `intent` line is synced to disk before the database commit and a `confirm` line is
added after it. An intent left unconfirmed is settled by `recover`.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

from psycopg import Connection

# The anchor file's name in the host state directory.
ANCHOR_NAME = "audit-anchor.jsonl"

# Advisory lock held while an entry is being written, until its transaction ends.
AUDIT_LOCK = (0x41495344, 2)


@dataclass(frozen=True)
class AnchorEntry:
    seq: int
    hash: str
    status: str  # unconfirmed, confirmed or aborted


class Anchor:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def intent(self, seq: int, digest: str) -> None:
        self._write("intent", seq, digest)

    def confirm(self, seq: int, digest: str) -> None:
        self._write("confirm", seq, digest)

    def abort(self, seq: int, digest: str) -> None:
        self._write("abort", seq, digest)

    def _write(self, kind: str, seq: int, digest: str) -> None:
        line = json.dumps({"t": kind, "seq": seq, "hash": digest}, separators=(",", ":"))
        data = (line + "\n").encode()
        created = not self.path.exists()
        descriptor = os.open(self.path, os.O_RDWR | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            size = os.fstat(descriptor).st_size
            # Keep a line torn by an earlier crash from swallowing this one.
            if size and os.pread(descriptor, 1, size - 1) != b"\n":
                data = b"\n" + data
            if os.write(descriptor, data) != len(data):
                raise OSError("the audit anchor was only partly written")
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        if created:
            directory = os.open(self.path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)

    def read(self) -> list[AnchorEntry]:
        """One entry per (seq, hash). Unreadable lines are skipped."""
        try:
            text = self.path.read_text()
        except FileNotFoundError:
            return []
        found: dict[tuple[int, str], str] = {}
        statuses = {"intent": "unconfirmed", "confirm": "confirmed", "abort": "aborted"}
        for line in text.splitlines():
            try:
                record = json.loads(line)
                key = (record["seq"], record["hash"])
                found[key] = statuses[record["t"]]
            except (ValueError, KeyError, TypeError):
                continue
        return [AnchorEntry(seq, digest, status) for (seq, digest), status in found.items()]


def recover(conn: Connection, anchor: Anchor) -> None:
    """Settle unconfirmed intents. Run when a process that writes audit entries starts."""
    with conn.transaction():
        # Waiting for the lock means no write is still in progress while we judge.
        conn.execute("SELECT pg_advisory_xact_lock(%s, %s)", AUDIT_LOCK)
        for entry in anchor.read():
            if entry.status != "unconfirmed":
                continue
            row = conn.execute(
                "SELECT hash FROM aisdlc.audit_entry WHERE seq = %s", (entry.seq,)
            ).fetchone()
            if row is not None and row["hash"] == entry.hash:
                anchor.confirm(entry.seq, entry.hash)
            else:
                anchor.abort(entry.seq, entry.hash)
