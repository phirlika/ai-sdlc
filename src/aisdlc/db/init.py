"""`db init`: create the database roles and run the numbered migrations. Safe to repeat."""

from __future__ import annotations

from importlib import resources

from psycopg import Connection, errors, sql

from aisdlc.core.config import Settings
from aisdlc.db.connection import connect
from aisdlc.graph.build import open_checkpointer

_LOCK = (0x41495344, 100)


def _ensure_role(conn: Connection, name: str, password: str) -> None:
    if conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (name,)).fetchone() is None:
        try:
            conn.execute(sql.SQL("CREATE ROLE {}").format(sql.Identifier(name)))
        except (errors.DuplicateObject, errors.UniqueViolation):
            pass  # roles are server-wide; another init created it first
    # Hash on this side so the plain password never appears in a statement or server log.
    hashed = conn.pgconn.encrypt_password(
        password.encode(), name.encode(), b"scram-sha-256"
    ).decode()
    conn.execute(
        sql.SQL(
            "ALTER ROLE {} WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS "
            "NOREPLICATION PASSWORD {}"
        ).format(sql.Identifier(name), sql.Literal(hashed))
    )


def migrations() -> list[tuple[str, str]]:
    folder = resources.files("aisdlc.db") / "migrations"
    return sorted(
        (item.name, item.read_text()) for item in folder.iterdir() if item.name.endswith(".sql")
    )


def _checkpoint_tables(conn: Connection) -> None:
    """LangGraph's own tables, in `public` beside our schema (research.md R1).

    Its setup builds indexes concurrently, so it runs outside any transaction.
    """
    conn.execute("SET search_path TO public")
    open_checkpointer(conn).setup()
    tables = "public.checkpoints, public.checkpoint_blobs, public.checkpoint_writes"
    conn.execute(f"GRANT SELECT ON {tables} TO aisdlc_owner, aisdlc_host")
    conn.execute(f"GRANT INSERT, UPDATE ON {tables} TO aisdlc_host")


def run_init(admin: Settings) -> list[str]:
    """Returns the names of the migrations applied by this call."""
    if admin.role != "admin":
        raise ValueError("db init needs the admin settings")
    applied: list[str] = []
    with connect(admin) as conn:
        _ensure_role(conn, "aisdlc_owner", admin.owner_db_password.reveal())
        _ensure_role(conn, "aisdlc_host", admin.host_db_password.reveal())
        with conn.transaction():
            conn.execute("SELECT pg_advisory_xact_lock(%s, %s)", _LOCK)
            conn.execute("CREATE SCHEMA IF NOT EXISTS aisdlc")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS aisdlc.schema_migration ("
                " name text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"
            )
            done = {r["name"] for r in conn.execute("SELECT name FROM aisdlc.schema_migration")}
            for name, text in migrations():
                if name in done:
                    continue
                conn.execute(text)
                conn.execute("INSERT INTO aisdlc.schema_migration (name) VALUES (%s)", (name,))
                applied.append(name)
        _checkpoint_tables(conn)
    admin.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    return applied
