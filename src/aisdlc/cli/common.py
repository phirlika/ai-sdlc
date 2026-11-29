"""What `cli.main` and the command modules share.

It is apart from `main` because `python -m aisdlc.cli.main` loads that file a second time,
as `__main__`, and a command module that imported it would raise a different `Refused`.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from psycopg import Connection

from aisdlc.audit.anchor import ANCHOR_NAME, Anchor, recover
from aisdlc.core.clock import SystemClock
from aisdlc.core.commit import CommitContext
from aisdlc.core.config import Settings, load_settings
from aisdlc.db.connection import connect
from aisdlc.safety.switch import SwitchReader


class Refused(Exception):
    """A rule refused the command, and nothing was changed."""


def settings_for(role: str) -> Settings:
    """Load only this role's settings file."""
    return load_settings(role, Path(os.environ.get("AISDLC_ENV_DIR", ".")))


@contextmanager
def writing(settings: Settings, *, role: str, actor: str | None = None
            ) -> Iterator[tuple[Connection, CommitContext]]:
    """What a command that writes audit entries needs. `role` is recorded in each one."""
    anchor = Anchor(settings.state_dir / ANCHOR_NAME)
    with connect(settings) as conn:
        recover(conn, anchor)  # before this process writes any audit entry (research.md R7)
        yield conn, CommitContext(SwitchReader(settings.state_dir), anchor, SystemClock(),
                                  role=role, actor=actor)


@contextmanager
def as_owner() -> Iterator[tuple[Connection, CommitContext, str]]:
    """`writing` for an owner command, with the configured owner name."""
    settings = settings_for("owner")
    with writing(settings, role="owner", actor=settings.owner_name) as (conn, ctx):
        yield conn, ctx, settings.owner_name


def shown(value: object) -> str:
    """Stored text as one line for a terminal. A step or a trigger may have chosen it, and
    it must not forge a line or move the cursor."""
    return "".join(c if c.isprintable() else repr(c)[1:-1] for c in str(value))
