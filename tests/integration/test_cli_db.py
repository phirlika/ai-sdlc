"""The command line frame and `db init` (T017, contracts/cli.md)."""

from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

from aisdlc.cli.main import Refused, main
from aisdlc.core.commit import CommitRefused
from aisdlc.core.config import load_settings
from aisdlc.db.connection import connect
from tests.conftest import write_env_dir

pytestmark = pytest.mark.integration


def cli(env_dir, *args):
    return subprocess.run(
        [sys.executable, "-m", "aisdlc.cli.main", *args],
        env=os.environ | {"AISDLC_ENV_DIR": str(env_dir)},
        capture_output=True, text=True, timeout=60)


def passwords(env_dir):
    admin = load_settings("admin", env_dir)
    return [s.reveal() for s in
            (admin.db_password, admin.owner_db_password, admin.host_db_password)]


@pytest.fixture
def empty_database(tmp_path, env_dir):
    admin = load_settings("admin", env_dir)
    name = f"aisdlc_cli_{os.getpid()}"
    with connect(admin, dbname="postgres") as server:
        server.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        server.execute(f'CREATE DATABASE "{name}"')
    state = tmp_path / "fresh" / "state"
    yield write_env_dir(tmp_path / "cli-env", name, state), state
    with connect(admin, dbname="postgres") as server:
        server.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def test_db_init_creates_everything_and_is_safe_to_repeat(empty_database):
    env_dir, state = empty_database
    first = cli(env_dir, "db", "init", "--json")
    assert first.returncode == 0, first.stderr
    assert json.loads(first.stdout) == {"applied": ["001_core.sql"]}
    assert state.is_dir()
    again = cli(env_dir, "db", "init", "--json")
    assert (again.returncode, json.loads(again.stdout)) == (0, {"applied": []})
    with connect(load_settings("host", env_dir)) as conn:
        assert conn.execute("SELECT active FROM aisdlc.kill_switch").fetchone() == {
            "active": False}
    for secret in passwords(env_dir):
        for done in (first, again):
            assert secret not in done.stdout + done.stderr


def test_missing_settings_is_an_error(tmp_path):
    done = cli(tmp_path, "db", "init")
    assert done.returncode == 1
    assert ".env.admin" in done.stderr
    assert "Traceback" not in done.stderr


def test_a_failed_login_does_not_print_the_password(tmp_path, env_dir):
    path = env_dir / ".env.admin"
    wrong = "wrong-password-77aa"
    path.write_text("".join(
        f"POSTGRES_PASSWORD={wrong}\n" if line.startswith("POSTGRES_PASSWORD=") else line + "\n"
        for line in path.read_text().splitlines()))
    done = cli(env_dir, "db", "init")
    assert done.returncode == 1
    assert wrong not in done.stdout + done.stderr
    assert "Traceback" not in done.stderr


@pytest.mark.parametrize("args", [[], ["nonsense"], ["db"], ["db", "init", "--bogus"]])
def test_bad_usage_exits_2(tmp_path, args):
    assert cli(tmp_path, *args).returncode == 2


def command(error):
    def register(commands, common):
        parser = commands.add_parser("boom", parents=[common])

        def run(args):
            raise error

        parser.set_defaults(run=run)

    return register


@pytest.mark.parametrize("error", [
    Refused("only the owner may do this"),
    CommitRefused("approval_missing", "needs an approval"),
])
def test_a_refusal_prints_the_rule_and_exits_3(capsys, error):
    assert main(["boom"], registrations=[command(error)]) == 3
    assert str(error) in capsys.readouterr().err


def test_a_command_can_report_a_failed_check_with_exit_1(capsys):
    def register(commands, common):
        parser = commands.add_parser("check", parents=[common])
        parser.set_defaults(run=lambda args: (1, {"ok": False}, "check failed"))

    assert main(["check"], registrations=[register]) == 1
    assert capsys.readouterr().out.strip() == "check failed"
    assert main(["check", "--json"], registrations=[register]) == 1
    assert json.loads(capsys.readouterr().out) == {"ok": False}
