"""The `aisdlc` command (contracts/cli.md).

Exit codes: 0 success, 1 failed check or error, 2 bad usage, 3 refused by a rule.
A command module provides `register(commands, common)`; each command sets
`run(args) -> (exit_code, data, text)`.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

import psycopg

from aisdlc.core.commit import CommitRefused
from aisdlc.core.config import ConfigError, Settings, load_settings
from aisdlc.db.init import run_init


class Refused(Exception):
    """A rule refused the command, and nothing was changed."""


def settings_for(role: str) -> Settings:
    """Load only this role's settings file."""
    return load_settings(role, Path(os.environ.get("AISDLC_ENV_DIR", ".")))


def _register_db(commands, common) -> None:
    db = commands.add_parser("db", help="database setup")
    actions = db.add_subparsers(required=True, metavar="ACTION")
    init = actions.add_parser("init", parents=[common], help="create schema, roles and grants")

    def run(args):
        applied = run_init(settings_for("admin"))
        text = f"applied: {', '.join(applied)}" if applied else "already up to date"
        return 0, {"applied": applied}, text

    init.set_defaults(run=run)


# Later features add their command modules' `register` functions here.
REGISTRATIONS = [_register_db]


def build_parser(registrations) -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", help="machine-readable output")
    parser = argparse.ArgumentParser(prog="aisdlc", description="AI-SDLC control plane")
    commands = parser.add_subparsers(required=True, metavar="COMMAND")
    for register in registrations:
        register(commands, common)
    return parser


def main(argv: list[str] | None = None, *, registrations=None) -> int:
    parser = build_parser(REGISTRATIONS if registrations is None else registrations)
    args = parser.parse_args(argv)  # exits with 2 on bad usage
    try:
        code, data, text = args.run(args)
    except (Refused, CommitRefused) as refusal:
        print(f"refused: {refusal}", file=sys.stderr)
        return 3
    except ConfigError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    except (psycopg.Error, OSError) as error:
        print(f"error: {type(error).__name__}: {error}", file=sys.stderr)
        return 1
    print(json.dumps(data) if args.json else text)
    return code


if __name__ == "__main__":
    sys.exit(main())
