"""Intake and the commands on runs, approvals and actions (contracts/cli.md).

`intake submit` stands in for the trigger and uses the host role. The rest are the owner's.
Each rule lives with the service a command calls; a refusal reaches `cli.main`.
"""

from __future__ import annotations

import argparse

from aisdlc.approvals import decisions
from aisdlc.cli.common import as_owner, settings_for, shown, writing
from aisdlc.core import owner_actions, transitions
from aisdlc.core.config import ConfigError
from aisdlc.db.connection import connect
from aisdlc.fakes import steps
from aisdlc.queue import intake

# quickstart.md "Run it by hand".
_DEFAULT_SCRIPT = steps.medium_plan.name

# One statement, so the state, the fingerprint and the blockers are from the same moment.
# It reads only what an unsupported saved format cannot change.
_RUNS = """
    SELECT r.id, r.tracker_item_id AS item, r.state, r.parked_from, r.reason,
        (SELECT json_build_object('gate', a.gate, 'fingerprint', a.fingerprint)
         FROM aisdlc.approval a
         WHERE a.run_id = r.id AND a.status = 'waiting'
           AND a.gate = CASE coalesce(r.parked_from, r.state) {gates} END) AS approval,
        (SELECT coalesce(json_agg(json_build_object(
                    'kind', b.kind, 'ref', b.ref, 'reason', b.reason) ORDER BY b.id), '[]')
         FROM aisdlc.run_blocker b
         WHERE b.run_id = r.id AND b.cleared_at IS NULL) AS blockers
    FROM aisdlc.run r
    WHERE %(state)s::text IS NULL OR r.state = %(state)s
    ORDER BY r.id
""".format(gates=" ".join(
    f"WHEN '{state}' THEN '{gate}'" for state, gate in transitions.WAITING.items()))


def _text(value: str) -> str:
    if not value.strip():
        raise argparse.ArgumentTypeError("must not be empty")
    return value


# --- intake --------------------------------------------------------------------------------

def _submit(args):
    settings = settings_for("host")
    if not settings.repository:
        raise ConfigError("intake needs AISDLC_REPOSITORY")
    with writing(settings, role="intake") as (conn, ctx):
        outcome = intake.submit(
            conn, ctx, item=args.item, delivery_id=args.delivery,
            repository=settings.repository, script=args.script,
            scripts=steps.release_declarations(), priority=args.priority, kind=args.kind)
    text = (f"run {outcome.run_id} created" if outcome.created
            else f"run {outcome.run_id} already exists; nothing created")
    return 0, {"run_id": outcome.run_id, "created": outcome.created}, text


# --- runs ----------------------------------------------------------------------------------

def _run_lines(run: dict) -> list[str]:
    state = run["state"]
    if run["parked_from"]:
        state += f" from {run['parked_from']}"
    lines = [f"run {run['id']}  {state}  item {shown(run['item'])}"]
    if run["approval"]:
        lines.append(f"  {run['approval']['gate']} approval pending:"
                     f" {shown(run['approval']['fingerprint'])}")
    for blocker in run["blockers"]:
        ref = f" {shown(blocker['ref'])}" if blocker["ref"] else ""
        lines.append(f"  blocker {blocker['kind']}{ref}: {shown(blocker['reason'])}")
    # A parked run repeats its oldest blocker's reason.
    if run["reason"] and not run["blockers"]:
        lines.append(f"  reason: {shown(run['reason'])}")
    return lines


def _run_list(args):
    with connect(settings_for("owner")) as conn:
        found = conn.execute(_RUNS, {"state": args.state}).fetchall()
    text = "\n".join(line for run in found for line in _run_lines(run))
    return 0, {"runs": found}, text or "no runs"


def _stop(args):
    with as_owner() as (conn, ctx, _):
        owner_actions.stop(conn, ctx, args.run_id, reason=args.reason)
    return 0, {"run_id": args.run_id}, f"run {args.run_id} stopped"


def _retry(args):
    with as_owner() as (conn, ctx, _):
        new_id = owner_actions.retry(conn, ctx, args.run_id)
    return (0, {"run_id": new_id, "retry_of": args.run_id},
            f"run {new_id} created as a retry of run {args.run_id}")


def _resume(args):
    with as_owner() as (conn, ctx, _):
        owner_actions.resume(conn, ctx, args.run_id)
        state = conn.execute("SELECT state FROM aisdlc.run WHERE id = %s",
                             (args.run_id,)).fetchone()["state"]
    return (0, {"run_id": args.run_id, "state": state},
            f"run {args.run_id} resumed; it is now {state}")


# --- approvals -----------------------------------------------------------------------------

def _approve(args):
    with as_owner() as (conn, ctx, owner):
        decisions.approve(conn, ctx, args.run_id, gate=args.gate,
                          fingerprint=args.fingerprint, approver=owner)
    return 0, {"run_id": args.run_id}, f"run {args.run_id}: {args.gate} approved"


def _reject(args):
    with as_owner() as (conn, ctx, owner):
        decisions.reject(conn, ctx, args.run_id, gate=args.gate,
                         fingerprint=args.fingerprint, approver=owner, reason=args.reason)
    return 0, {"run_id": args.run_id}, f"run {args.run_id}: {args.gate} rejected"


# --- actions -------------------------------------------------------------------------------

def _action_list(args):
    # No `content`: a step wrote it, and it can be long.
    with connect(settings_for("owner")) as conn:
        found = conn.execute(
            "SELECT id, run_id, kind, status, failures, work_item_id, step, target,"
            " fingerprint, last_error FROM aisdlc.intended_action"
            " WHERE NOT %s OR status = 'set_aside' ORDER BY id",
            (args.set_aside,)).fetchall()
    lines = []
    for action in found:
        error = f"  last error: {shown(action['last_error'])}" if action["last_error"] else ""
        lines.append(
            f"action {action['id']}  run {action['run_id']}  {action['status']}"
            f"  {shown(action['kind'])}  {shown(action['work_item_id'])}"
            f" {shown(action['step'])}  failures {action['failures']}{error}")
    return 0, {"actions": found}, "\n".join(lines) or "no actions"


def _action_retry(args):
    with as_owner() as (conn, ctx, _):
        owner_actions.retry_action(conn, ctx, args.action_id)
    return 0, {"action_id": args.action_id}, f"action {args.action_id} will be sent again"


# --- parser --------------------------------------------------------------------------------

def register(commands, common) -> None:
    def group(name: str, help: str):
        parser = commands.add_parser(name, help=help)
        return parser.add_subparsers(required=True, metavar="ACTION")

    def command(actions, name: str, run, help: str):
        parser = actions.add_parser(name, parents=[common], help=help)
        parser.set_defaults(run=run)
        return parser

    submit = command(group("intake", "the stand-in trigger"), "submit", _submit,
                     "start a run for a tracker item")
    submit.add_argument("--item", required=True, type=_text, metavar="ID")
    submit.add_argument("--delivery", required=True, type=_text, metavar="ID")
    submit.add_argument("--priority", choices=("normal", "p0"), default="normal")
    submit.add_argument("--kind", choices=("normal", "evaluation"), default="normal")
    submit.add_argument("--script", default=_DEFAULT_SCRIPT, metavar="NAME",
                        help=f"the fake step script (default: {_DEFAULT_SCRIPT})")

    run = group("run", "runs")
    command(run, "list", _run_list, "states, pending approvals and open blockers"
            ).add_argument("--state", choices=transitions.STATES)
    for name, handler, help in (
        ("stop", _stop, "stop a run"),
        ("retry", _retry, "start a new run for a stopped one"),
        ("resume", _resume, "clear the causes that need no other command"),
    ):
        parser = command(run, name, handler, help)
        parser.add_argument("run_id", type=int, metavar="RUN")
        if name == "stop":
            parser.add_argument("--reason", required=True, metavar="TEXT")

    for name, handler in (("approve", _approve), ("reject", _reject)):
        parser = command(commands, name, handler, f"{name} the artifact awaiting review")
        parser.add_argument("run_id", type=int, metavar="RUN")
        parser.add_argument("--gate", required=True, choices=tuple(transitions.WAITING.values()))
        parser.add_argument("--fingerprint", required=True, metavar="F")
        if name == "reject":
            parser.add_argument("--reason", required=True, metavar="TEXT")

    action = group("action", "actions on outside systems")
    command(action, "list", _action_list, "intended actions").add_argument(
        "--set-aside", action="store_true", help="only those set aside")
    command(action, "retry", _action_retry, "send a set-aside action again"
            ).add_argument("action_id", type=int, metavar="ACTION")
