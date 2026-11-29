"""The `aisdlc` command (contracts/cli.md).

Exit codes: 0 success, 1 failed check or error, 2 bad usage, 3 refused by a rule.
A command module provides `register(commands, common)`; each command sets
`run(args) -> (exit_code, data, text)`. Empty text prints nothing. A command that sets
`passes_arguments` gets the arguments the parser does not know, as `args.extra`.
"""

from __future__ import annotations

import argparse
import json
import sys

import psycopg

from aisdlc.cli import attention, processes, runs
from aisdlc.cli.common import Refused, settings_for
from aisdlc.core.commit import CommitRefused
from aisdlc.core.config import ConfigError
from aisdlc.db.init import run_init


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
REGISTRATIONS = [_register_db, processes.register, runs.register, attention.register]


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
    args, extra = parser.parse_known_args(argv)  # exits with 2 on bad usage
    if extra and not getattr(args, "passes_arguments", False):
        parser.error(f"unrecognized arguments: {' '.join(extra)}")
    args.extra = extra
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
    output = json.dumps(data) if args.json else text
    if output:
        print(output)
    return code


if __name__ == "__main__":
    sys.exit(main())
