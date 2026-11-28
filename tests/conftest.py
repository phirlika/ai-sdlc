"""Shared fixtures: a fresh database per session and one connection per database role (T004)."""

from __future__ import annotations

import os
from datetime import UTC, datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
ROLES = ("admin", "owner", "host")


def _read_env_file(role: str) -> dict[str, str]:
    # Database roles are shared by the whole server, so tests must use the same lab
    # passwords as the developer's local setup, or `db init` here would change them.
    path = ROOT / f".env.{role}"
    if not path.exists():
        path = ROOT / f".env.{role}.example"
    pairs = {}
    for line in path.read_text().splitlines():
        if line.strip() and not line.lstrip().startswith("#"):
            key, _, value = line.partition("=")
            pairs[key.strip()] = value.strip()
    return pairs


def write_env_dir(directory: Path, db_name: str, state_dir: Path, **extra: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    for role in ROLES:
        pairs = _read_env_file(role)
        pairs.update({"AISDLC_DB_NAME": db_name, "AISDLC_STATE_DIR": str(state_dir)}, **extra)
        (directory / f".env.{role}").write_text(
            "".join(f"{k}={v}\n" for k, v in pairs.items())
        )
    return directory


@pytest.fixture(scope="session")
def test_database(tmp_path_factory):
    """Create a database for this session, initialise it, and drop it afterwards."""
    from aisdlc.core.config import load_settings
    from aisdlc.db.connection import connect
    from aisdlc.db.init import run_init

    name = f"aisdlc_test_{os.getpid()}"
    base = tmp_path_factory.mktemp("session")
    env_dir = write_env_dir(base / "env", name, base / "state")
    admin = load_settings("admin", env_dir)

    with connect(admin, dbname="postgres") as server:
        server.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        server.execute(f'CREATE DATABASE "{name}"')
    try:
        run_init(admin)
        yield name
    finally:
        with connect(admin, dbname="postgres") as server:
            server.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


@pytest.fixture
def state_dir(tmp_path) -> Path:
    path = tmp_path / "state"
    path.mkdir()
    return path


@pytest.fixture
def env_dir(tmp_path, state_dir, test_database) -> Path:
    return write_env_dir(tmp_path / "env", test_database, state_dir)


@pytest.fixture
def settings(env_dir):
    from aisdlc.core.config import load_settings

    return {role: load_settings(role, env_dir) for role in ROLES}


@pytest.fixture
def clean_database(settings):
    from aisdlc.db.connection import connect

    with connect(settings["admin"]) as conn:
        tables = [
            row["tablename"]
            for row in conn.execute(
                "SELECT tablename FROM pg_tables WHERE schemaname = 'aisdlc' "
                "AND tablename NOT IN ('schema_migration', 'kill_switch')"
            )
        ]
        if tables:
            names = ", ".join(f"aisdlc.{t}" for t in tables)
            # Run ids restart, so old checkpoint threads must go too.
            names += ", public.checkpoints, public.checkpoint_blobs, public.checkpoint_writes"
            conn.execute(f"TRUNCATE {names} RESTART IDENTITY CASCADE")
        conn.execute(
            "UPDATE aisdlc.kill_switch SET active = false, activation_audited = true"
        )


@pytest.fixture
def open_connection(settings, clean_database):
    """Open extra connections for a role; all are closed after the test."""
    from aisdlc.db.connection import connect

    opened = []

    def factory(role: str):
        conn = connect(settings[role])
        opened.append(conn)
        return conn

    yield factory
    for conn in opened:
        conn.close()


@pytest.fixture
def admin(open_connection):
    return open_connection("admin")


@pytest.fixture
def owner(open_connection):
    return open_connection("owner")


@pytest.fixture
def host(open_connection):
    return open_connection("host")


@pytest.fixture
def clock():
    from aisdlc.core.clock import SimulatedClock

    return SimulatedClock(datetime(2026, 1, 1, 12, 0, tzinfo=UTC))


@pytest.fixture
def anchor(state_dir):
    from aisdlc.audit.anchor import Anchor

    return Anchor(state_dir / "audit-anchor.jsonl")


@pytest.fixture
def switch(state_dir):
    from aisdlc.safety.switch import SwitchReader

    return SwitchReader(state_dir)


@pytest.fixture
def make_run(host):
    """Insert a run (and, for a parked run, its blocker) the way the host role would."""
    from aisdlc.core.transitions import is_final

    counter = iter(range(1, 10_000))

    def factory(state="received", *, parked_from=None, release_enabled=False, item=None):
        item = item or f"item-{next(counter)}"
        reason = "test reason" if state in ("parked", "stopped") else None
        with host.transaction():
            row = host.execute(
                "INSERT INTO aisdlc.run (tracker_item_id, repository, kind, priority, state,"
                " parked_from, reason, is_final, release_enabled, format_version, script)"
                " VALUES (%s, 'lab/repo', 'normal', 'normal', %s, %s, %s, %s, %s, 1, 's')"
                " RETURNING id",
                (item, state, parked_from, reason, is_final(state, release_enabled),
                 release_enabled),
            ).fetchone()
            if state == "parked":
                host.execute(
                    "INSERT INTO aisdlc.run_blocker (run_id, kind, ref, reason)"
                    " VALUES (%s, 'step', 'seed', 'test reason')",
                    (row["id"],),
                )
        return row["id"]

    return factory


@pytest.fixture
def flows(host, switch, anchor, clock, settings):
    from tests.integration.flows import Flows

    return Flows(host, switch, anchor, clock, settings["host"].limits)
