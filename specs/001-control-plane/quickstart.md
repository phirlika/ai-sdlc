# Quickstart: Validating the Control Plane

These are the expected commands once 001 is implemented; none exist yet.
Command details: contracts/cli.md. Tables and states: data-model.md.

## Prerequisites

- Docker running, and `uv` installed. No local PostgreSQL is needed.
- No cloud account: every check below uses the fake provider and fake tracker.

## Setup

```bash
uv sync --python 3.13
docker compose up -d db
for r in admin owner host; do cp .env.$r.example .env.$r; done   # lab-only passwords
uv run aisdlc db init
uv run pytest tests/unit tests/integration
```

## Run it by hand

In three terminals: `aisdlc fake-tracker serve`, `aisdlc worker`, `aisdlc dispatcher`
(each with `uv run`). Then:

```bash
uv run aisdlc intake submit --item 1 --delivery a --script medium_plan
uv run aisdlc run list
```

Expected: one run reaching `awaiting_plan_approval`. Repeating the submit creates nothing.
Restart all three processes: it is still waiting. `run list` shows the pending gate and
fingerprint. Approve with it: the run ends
`shadow_complete`, with one tracker comment.

## Scenario checks

| Scenario | How | Expected |
|---|---|---|
| Redelivery (US1.3, FR-001) | submit 5 times and once edited | 1 run |
| Owner retry (FR-001) | stop a run, `run retry` | 1 new linked run; second retry refused |
| Expired claim (FR-005) | `pytest -k expired_claim` | result and actions rejected |
| Service down (FR-010, 024) | fake tracker `--down` | action set aside, run `parked`, one local notice; `action retry` after recovery gives one effect |
| Review limit (FR-013) | `pytest -k review_limit` | 4th new item waits, also after one review parks |
| Timers (FR-011) | `pytest -k approval_timers` | reminder, park, and overdue steps after a kill pause |
| Kill and clear (US2) | `kill on`, restart processes, `kill off` | stays stopped across restart; runs resume without a further restart, no duplicates |
| Hung step (FR-016) | `pytest -k hung_step` | step and executor ended in under 30 s |
| Two causes (FR-010) | `pytest -k two_blockers` | run stays `parked` until both are cleared |
| Step isolation (FR-025) | `pytest -k step_runner` | no credential in its environment; other requests refused |
| Database down | stop `db`, `kill status` | reports active |
| Teardown without database | `pytest -k teardown_db_down` | registered processes and environments are gone |
| Run record (US3) | `run show RUN --trace` | complete ordered record with cost |
| Format version (FR-012) | `pytest -k format_version` | old fixture migrated or refused; view and stop work, approval refused |
| Step failures (FR-026) | `pytest -k step_failure` | crash, hang, invalid output end `parked` after 3; next run proceeds |
| Unchecked model (FR-027) | `pytest -k unchecked_model` | refused when either record is missing |
| Secrets (FR-022) | `pytest -k planted_secret` | no planted value in state, checkpoints, traces, audit |

## Success criteria

```bash
uv run pytest tests/drills/test_random_kills.py     # SC-001: 100 seeded kills
uv run pytest tests/drills/test_stop_drill.py       # SC-002: 3 drills, each under 30 s
uv run pytest tests/drills/test_audit_tamper.py     # SC-003: edit, delete, tail removal
uv run pytest tests/drills/test_spend_cap.py        # SC-004: no call exceeds a cap
```

- SC-001 does 100 worker-executor kills and, separately, 100 dispatcher-executor kills, at
  random and at named failpoints. It prints its seed and
  asserts every run ends and every effect exists exactly once.
- SC-002 runs with an active run, an in-flight slow action and a live stand-in environment.

## Break exercise (exit gate)

1. Set `AISDLC_BREAK=skip_find_comment` (honored only in test mode).
2. Use fake tracker `--drop-reply`, then kill the dispatcher mid-action.
3. Restart it and observe the duplicate comment.
4. Unset the variable, repeat, and observe one comment.
5. Record both results in `docs/exercises/001-break-it.md`.

## Optional live model check

Needs AWS credentials, a configured model id and price, and spends real money within the
caps: `uv run pytest -m live`. It checks the input token bound in research.md R8 on its test
requests. It is not part of the exit gate. The gateway refuses a real model until it passes and
the owner records both `bound_checked_on` and `throttle_billing_confirmed_on` (FR-027).

## Exit gate

SC-001 to SC-004 pass and the break exercise is written up.
