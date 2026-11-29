"""The "needs attention" list, the official record of notices (FR-024, contracts/cli.md)."""

from __future__ import annotations

from aisdlc.cli.common import as_owner, settings_for, shown
from aisdlc.db.connection import connect
from aisdlc.notices.acknowledge import acknowledge


def _list(args):
    with connect(settings_for("owner")) as conn:
        found = conn.execute(
            "SELECT id, run_id, message, created_at, acknowledged_at, comment_status"
            " FROM aisdlc.notice WHERE %s OR acknowledged_at IS NULL ORDER BY id",
            (args.all,)).fetchall()
    for notice in found:
        for column in ("created_at", "acknowledged_at"):
            notice[column] = notice[column] and notice[column].isoformat()
    lines = [
        f"notice {n['id']}  run {n['run_id']}  {n['created_at']}"
        f"  comment {n['comment_status']}"
        f"{'  acknowledged' if n['acknowledged_at'] else ''}  {shown(n['message'])}"
        for n in found]
    return 0, {"notices": found}, "\n".join(lines) or "nothing needs attention"


def _ack(args):
    with as_owner() as (conn, ctx, _):
        acknowledge(conn, ctx, args.notice)
    return 0, {"notice_id": args.notice}, f"notice {args.notice} acknowledged"


def register(commands, common) -> None:
    attention = commands.add_parser("attention", help="notices for the owner")
    actions = attention.add_subparsers(required=True, metavar="ACTION")
    listing = actions.add_parser("list", parents=[common], help="notices not yet acknowledged")
    listing.add_argument("--all", action="store_true", help="include acknowledged notices")
    listing.set_defaults(run=_list)
    ack = actions.add_parser("ack", parents=[common], help="acknowledge a notice")
    ack.add_argument("notice", type=int, metavar="NOTICE")
    ack.set_defaults(run=_ack)
