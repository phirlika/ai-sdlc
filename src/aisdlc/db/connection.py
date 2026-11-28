"""Connections and pools, one per database role.

Passwords are passed as separate arguments, never inside a URL, so they stay out of
connection strings that errors might repeat.
"""

from __future__ import annotations

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from aisdlc.core.config import Settings


def connection_arguments(settings: Settings, dbname: str | None = None) -> dict:
    limits = settings.limits
    options = {"timezone": "UTC"}
    if settings.role != "admin":
        # Bounded waits, and a transaction left idle (a frozen process) is ended so it
        # cannot hold a lock for long (research.md R6).
        options |= {
            "lock_timeout": f"{limits.lock_timeout_seconds}s",
            "statement_timeout": f"{limits.statement_timeout_seconds}s",
            "idle_in_transaction_session_timeout": f"{limits.idle_transaction_seconds}s",
        }
    return {
        "host": settings.db_host,
        "port": settings.db_port,
        "dbname": dbname or settings.db_name,
        "user": settings.db_user,
        "password": settings.db_password.reveal(),
        "connect_timeout": 5,
        "options": " ".join(f"-c {key}={value}" for key, value in options.items()),
    }


def connect(settings: Settings, dbname: str | None = None) -> psycopg.Connection:
    """An autocommit connection; group statements with `conn.transaction()`."""
    return psycopg.connect(
        autocommit=True, row_factory=dict_row, **connection_arguments(settings, dbname)
    )


def make_pool(settings: Settings, max_size: int = 4) -> ConnectionPool:
    return ConnectionPool(
        kwargs=connection_arguments(settings) | {"autocommit": True, "row_factory": dict_row},
        min_size=1,
        max_size=max_size,
        open=True,
    )
