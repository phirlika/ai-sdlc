"""The kill switch, read side. Two latches: a local file and a database row.

The switch is active if either latch is set or either cannot be read (research.md R6).
"""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from pathlib import Path

import psycopg
from psycopg import Connection

# Commits hold this advisory lock shared; activation takes it exclusively.
KILL_LOCK = (0x41495344, 1)
LATCH_NAME = "kill-switch"


@dataclass(frozen=True)
class SwitchState:
    active: bool
    reason: str | None = None
    # False when the shared lock could not be taken: the transaction must then be rolled back.
    lock_held: bool = True


class SwitchReader:
    def __init__(self, state_dir: Path) -> None:
        self.state_dir = Path(state_dir)
        self.latch_path = self.state_dir / LATCH_NAME

    def file_state(self) -> SwitchState:
        try:
            if not stat.S_ISDIR(os.stat(self.state_dir).st_mode):
                return SwitchState(True, "the state directory is not a directory")
            os.lstat(self.latch_path)
        except FileNotFoundError:
            if self.state_dir.is_dir():
                return SwitchState(False)
            return SwitchState(True, "the state directory is missing")
        except OSError:
            return SwitchState(True, "the file latch cannot be read")
        return SwitchState(True, "the file latch is set")

    def database_state(self, conn: Connection) -> SwitchState:
        try:
            rows = conn.execute("SELECT active FROM aisdlc.kill_switch").fetchall()
        except psycopg.Error:
            return SwitchState(True, "the database latch cannot be read")
        if len(rows) != 1:
            return SwitchState(True, "the database latch is missing")
        if rows[0]["active"] is not False:
            return SwitchState(True, "the database latch is set")
        return SwitchState(False)

    def state(self, conn: Connection) -> SwitchState:
        found = self.file_state()
        return found if found.active else self.database_state(conn)

    def check_for_commit(self, conn: Connection) -> SwitchState:
        """Call inside a transaction. The shared lock lasts until it ends, so activation
        cannot complete between this check and the commit.

        If the lock cannot be taken the transaction is unusable and must be rolled back.
        """
        try:
            conn.execute("SELECT pg_advisory_xact_lock_shared(%s, %s)", KILL_LOCK)
        except psycopg.Error:
            return SwitchState(True, "the kill-switch lock is unavailable", lock_held=False)
        return self.state(conn)
