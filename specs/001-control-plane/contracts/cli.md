# Contract: Command Line (`aisdlc`)

The only operator interface in 001. `--json` on read commands gives machine-readable output.
Exit codes: 0 success, 1 failed check or error, 2 bad usage, 3 refused by a rule.
A refusal prints the rule and changes nothing.

## Processes (host role)

| Command | Purpose |
|---|---|
| `aisdlc worker` | Supervised executor that claims and advances runs |
| `aisdlc dispatcher` | Supervised executor that delivers actions, sends reminders, applies approval timeouts |
| `aisdlc fake-tracker serve` | Test service; fault flags `--down`, `--slow`, `--drop-reply` |

## Setup and intake

| Command | Purpose |
|---|---|
| `aisdlc db init` | Create schema, roles, grants (admin role) |
| `aisdlc intake submit --item ID --delivery ID [--priority p0] [--kind evaluation] [--script NAME]` | Stand-in trigger. A repeat or edit reports the existing run and creates nothing. The delivery id is kept in the intake audit entry only. Uses the host role |

## Owner commands (owner role)

| Command | Rule |
|---|---|
| `aisdlc run list [--state S]` | Shows each run's state, pending approval gate with its full fingerprint, and open blockers |
| `aisdlc run show RUN [--trace]` | Steps, tool calls, actions, approvals, models and cost in order |
| `aisdlc run stop RUN --reason TEXT` | Allowed while the switch is active |
| `aisdlc run retry RUN` | Only for `stopped`; item must have no unfinished run (FR-001) |
| `aisdlc run resume RUN` | Clears rate_limit, format_version, step and step_failure blockers, resetting step attempt counts; refused if none or if the format check still fails |
| `aisdlc approve RUN --gate G --fingerprint F` | Refused if F is not the current fingerprint |
| `aisdlc reject RUN --gate G --fingerprint F --reason TEXT` | Returns the run for rework |
| `aisdlc action list [--set-aside]` | |
| `aisdlc action retry ACTION` | Only for `set_aside` (FR-010); the run stays `parked` while other blockers remain |
| `aisdlc attention list [--all]` | The official notice list (FR-024) |
| `aisdlc attention ack NOTICE` | |
| `aisdlc kill on [--reason TEXT]` | Reports elapsed time and anything not torn down; exit 1 if incomplete, switch stays on |
| `aisdlc kill off` | Asks for typed confirmation; refused until activation is audited; resets interrupted-attempt counts, not failures |
| `aisdlc kill status` | Reports "active" if either latch cannot be read |
| `aisdlc audit verify` | Exit 1 and first bad sequence on edit, deletion or missing tail |
| `aisdlc spend report [--month YYYY-MM]` | Per run, role and model; totals checked against ledger |

While the switch is active, `run retry`, `run resume`, `approve`, `reject` and `action retry` are refused,
because they would change a run or queue work [call]. `intake submit` still records the run
and its queued job so no trigger is lost; nothing claims it until the switch is cleared [call].

For a run with an unsupported saved format, only listing, showing and stopping act on it;
`run retry` works once it is stopped (data-model.md "Format versions").

## Identity

Owner commands load only `.env.owner`, connect as `aisdlc_owner` and record the configured owner
name as approver and actor. Host processes load only `.env.host`; `db init` loads `.env.admin`.
See the gap in data-model.md.

## Approval stand-in

`approve` and `reject` stand in for approval on the code host, which 005/FR-019 requires
from that stage on.
