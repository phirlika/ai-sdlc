# Tasks: Control Plane

**Input**: `specs/001-control-plane/`: plan.md, spec.md, lifecycle.md, research.md,
data-model.md, contracts/, quickstart.md. Paths below are from the repository root.

**Tests**: required (constitution, Development Workflow 2). In each phase, write the tests
first, run them and see them fail for the expected reason, then write the code.

**Format**: `[ID] [P?] [Story?] Description`. [P] = different files and no dependency on an
unfinished task in the same group.

## Phase 1: Setup

- [X] T001 Create `pyproject.toml` and `uv.lock`: Python 3.13, package `src/aisdlc`, script `aisdlc`, dependencies per research.md R10 (`langfuse` as an optional extra), boto3 release at least two weeks old, ruff and pytest settings, markers `integration`, `drill`, `live` (`live` off by default)
- [X] T002 [P] Create `docker-compose.yml` (`postgres:16-alpine`, localhost only, password required, healthcheck), `.env.admin.example`, `.env.owner.example`, `.env.host.example` (lab-only values, data-model.md "Database roles") and extend `.gitignore` if needed (local state is `.state/`)
- [X] T003 [P] Create package directories with `__init__.py` under `src/aisdlc/` as listed in plan.md "Source Code", and `tests/unit/`, `tests/integration/`, `tests/drills/`

## Phase 2: Foundational (blocks all stories)

### Tests

- [X] T004 Create `tests/conftest.py`: fresh database per session, clean tables per test, one connection per database role, simulated clock, temporary state directory for anchor, switch and registry files
- [X] T005 [P] Write `tests/unit/test_secrets.py`: the secret wrapper never reveals its value through string forms, formatting, logging, serialization or exception text; each role's loader reads only its own settings file (FR-022)
- [X] T006 [P] Write `tests/unit/test_transitions.py`: parse the table in `specs/001-control-plane/lifecycle.md` and compare with code; every disallowed pair is rejected; finality per data-model.md "Run states" (FR-003)
- [X] T007 [P] Write `tests/integration/test_db_rules.py`: every constraint, grant and trigger in data-model.md "Enforced in the database" and "Tables" for run, job, run_blocker, step_attempt, step_result, intended_action, approval, notice, audit_entry, kill_switch
- [X] T008 [P] Write `tests/integration/test_audit_append.py`: gapless `seq`, chain links, role required, concurrent appends, anchor intent and confirm, recovery of unconfirmed intents under the audit lock (research.md R7; FR-014, FR-015)
- [X] T009 [P] Write `tests/integration/test_commit.py`: the three commit paths in contracts/ports.md; refusal on active or unreadable switch, wrong or expired claim, changed snapshot, bad transition; a move to `parked` writes its blocker; an idle transaction is ended; a crash or audit failure leaves nothing partial (FR-005, FR-007)

### Implementation

- [X] T010 [P] Create `src/aisdlc/core/config.py` (all defaults in plan.md "Constraints" configurable; per-role settings loading; redacting secret wrapper) and `src/aisdlc/core/clock.py` (system and simulated)
- [X] T011 [P] Create `src/aisdlc/core/transitions.py` with the single transition table and finality rule (data-model.md `run.state`, `run.is_final`, `run.parked_from`)
- [X] T012 Create `src/aisdlc/db/migrations/001_core.sql` for data-model.md `run.tracker_item_id`, `run.repository`, `run.kind`, `run.priority`, `run.state`, `run.parked_from`, `run.reason`, `run.is_final`, `run.release_enabled`, `run.retry_of`, `run.risk_tier`, `run.attempts`, `run.step_seq`, `run.format_version`, `run.script`, `job.run_id`, `job.class`, `job.enqueued_at`, `job.status`, `job.claim_token`, `job.lease_expires_at`, `run_blocker.run_id`, `run_blocker.kind`, `run_blocker.ref`, `run_blocker.cleared_at`, `step_attempt.run_id`, `step_attempt.step_seq`, `step_attempt.claim_token`, `step_attempt.outcome`, `step_attempt.reset_at`, `step_result.run_id`, `step_result.step_seq`, `intended_action.run_id`, `intended_action.fingerprint`, `intended_action.work_item_id`, `intended_action.step`, `intended_action.status`, `intended_action.failures`, `approval.gate`, `approval.fingerprint`, `approval.status`, `approval.approver`, `approval.decided_at`, `notice.cause_key`, `notice.comment_status`, `audit_entry.seq`, `audit_entry.role`, `audit_entry.prev_hash`, `audit_entry.hash`, `kill_switch.active`, `kill_switch.activation_audited`, with the listed grants and triggers
- [X] T013 Create `src/aisdlc/db/connection.py` (pool per role; lock, statement and 5 s idle-transaction limits) and `src/aisdlc/db/init.py` (numbered migration runner, role creation, safe to repeat)
- [X] T014 Create `src/aisdlc/audit/chain.py` and `src/aisdlc/audit/anchor.py`: canonical JSON, SHA-256 chain, advisory lock, synced intent and confirm lines, recovery (research.md R7)
- [X] T015 Create `src/aisdlc/safety/switch.py` read side: file and database latches, active if either is set or unreadable, shared advisory lock for commits (research.md R6)
- [X] T016 Create `src/aisdlc/core/commit.py`: `commit_step`, `commit_owner`, `commit_system` sharing one transition check, blocker write and audit append, lock order from plan.md "Design Overview", rejection audit entry; add named failpoints (`AISDLC_FAILPOINT`, test mode only) in `src/aisdlc/core/failpoints.py`
- [X] T017 Create `src/aisdlc/cli/main.py`: command registration per module, `--json`, exit codes in contracts/cli.md, `db init` command

**Checkpoint**: T005 to T009 pass.

## Phase 3: User Story 1 - Work survives failure without duplicate actions (P1) 🎯 MVP

**Goal**: runs advance, wait, fail and resume with no lost work or duplicate external action.

**Independent test**: fake agent and fake tracker; kill worker and dispatcher repeatedly.

### Tests

- [X] T018 [P] [US1] Write `tests/integration/test_intake_retry.py`: 5 redeliveries plus 1 edit give 1 run; delivery id appears in the intake audit entry; owner retry gives 1 linked run and leaves the old record unchanged; retry refused for the host database role, a non-stopped run or an unfinished run (step-process refusal is in T025) (FR-001)
- [X] T019 [P] [US1] Write `tests/integration/test_queue.py`: exclusive claim with two workers, renewal, reclaim after expiry, rejected results and actions from a paused worker (named `expired_claim`), class then age order, and `review_limit` including parked reviews, decided approvals, P0, evaluation and rework (FR-004, FR-005, FR-006, FR-013)
- [ ] T020 [P] [US1] Write `tests/integration/test_resume.py`: kill after each step of every fake script and complete; deleting checkpoints changes no outcome; committed step output is reused; `format_version` old fixture is migrated, unknown one parks the run, closes its job and does not block the next run; on it, list, show and stop work, approve, reject, resume and action retry are refused, and retry works once stopped (FR-002, FR-012, research.md R1)
- [X] T021 [P] [US1] Write `tests/integration/test_outbox.py`: no split of state and action on crash, repeated key creates nothing, shared replay-twice test for every handler, one updated comment per slot, service down, slow and dropped reply; set-aside parks the run and its retry works; final runs stay final; stop cancels unsent actions except notice comments (FR-007 to FR-010, research.md R5, R11)
- [X] T022 [P] [US1] Write `tests/integration/test_notices.py`: with the tracker down one cause gives one local notice, no second notice and no parking from the failed comment (FR-024)
- [X] T023 [P] [US1] Write `tests/integration/test_approvals.py`: wrong fingerprint refused, host database role cannot decide, new fingerprint voids old rows, reject returns to the right state, wait survives restart; `approval_timers` for 4 h reminder, 72 h park, approval of a timed-out run (FR-011, US1 scenario 2)
- [X] T024 [P] [US1] Write `tests/integration/test_blockers.py`: every row of data-model.md "run_blocker"; `two_blockers` (timeout plus set-aside action, in both clearing orders) stays `parked` until both clear; a decision made meanwhile is applied on leaving; `run resume` refusals; stop clears all (FR-010, FR-011, FR-012)
- [X] T025 [P] [US1] Write `tests/integration/test_step_runner.py`: runner environment and working directory hold no credential or state path; owner, write, unknown and malformed requests are refused (the step-process refusals for FR-001, FR-014 and FR-017); invalid results rejected; no child works before its start signal; one registry file per entry, written atomically, safe under concurrent writers and a frozen writer; entries record start times; when an executor is killed, the supervisor kills its leftover runners, including a hung one, then restarts it (FR-025, FR-022)
- [X] T026 [P] [US1] Write `tests/integration/test_step_failures.py` (names include `step_failure`): every row of contracts/ports.md "Step failures" that needs no model gateway; crash, hang and invalid output park after 3 and the next run proceeds; executor deaths add no failure; 10 starts without outcome park; a crash between third failure and parking adds no attempt; `run resume` resets (FR-026)
- [X] T027 [P] [US1] Write `tests/integration/test_cli_runs.py`: intake, run list showing pending gate, full fingerprint and blockers, stop, retry, resume, approve, reject, action list and retry, attention list and ack, exit codes; intake sets `release_enabled` from the script (contracts/cli.md)
- [ ] T028 [P] [US1] Write `tests/drills/test_random_kills.py`: 100 seeded SIGKILLs of the worker executor and a separate 100 of the dispatcher executor, at random times and named failpoints, seed printed; 0 lost runs, 0 duplicate effects (SC-001)

### Implementation

- [X] T029 [P] [US1] Create `src/aisdlc/graph/step.py` (`StepContext`, `StepResult` per contracts/ports.md "Step") and `src/aisdlc/graph/versions.py` (checks and migrations for data-model.md `run.format_version` and checkpoint state)
- [X] T030 [P] [US1] Create `src/aisdlc/fakes/tracker_service.py`: separate HTTP process with on-disk store and `--down`, `--slow`, `--drop-reply` (contracts/ports.md "Fake tracker")
- [X] T031 [US1] Create `src/aisdlc/core/blockers.py`: raise and clear rules, leave `parked` only when none remain, queue the follow-on job (data-model.md `run_blocker.kind`, `run_blocker.cleared_at`)
- [X] T032 [US1] Create `src/aisdlc/notices/service.py`: local notice plus `notice_comment` action, deduplicated by data-model.md `notice.cause_key`; failed comment only sets `notice.comment_status` (FR-024)
- [X] T033 [US1] Create `src/aisdlc/safety/registry.py` and `src/aisdlc/safety/supervisor.py`: one-file-per-entry registry with atomic writes and start signal, and executor restart (contracts/ports.md "Processes and supervision")
- [X] T034 [US1] Create `src/aisdlc/runner/host.py` and `src/aisdlc/runner/child.py`: own process group, allow-listed environment, empty directory, JSON-line channel with validation, parent registers and checks switch before the start signal (research.md R13)
- [X] T035 [US1] Create `src/aisdlc/graph/build.py`: LangGraph graph routing from `run.state`, each node using the step runner, committed-result reuse, end at waiting and final states, settings in research.md R2 and R3
- [X] T036 [US1] Create `src/aisdlc/fakes/steps.py`: named scripts, including `medium_plan`, that together walk every allowed transition, each declaring release enabled or not, with fingerprints and prompt versions (data-model.md `run.script`, `run.release_enabled`)
- [X] T037 [US1] Create `src/aisdlc/queue/intake.py`: run and first job in one transaction, `repository` from config, duplicates report the existing run, accepted while the switch is active but not claimed (FR-001)
- [X] T038 [US1] Create `src/aisdlc/queue/claim.py`: `SKIP LOCKED` claim with new token, renewal, database-clock expiry, class order, per-repository lock and review limit on first jobs (research.md R4, R11; data-model.md "job")
- [X] T039 [US1] Create `src/aisdlc/worker/attempts.py` and `src/aisdlc/safety/watchdog.py`: record attempts, enforce both limits and the time limit, handle each outcome, exit the executor to drop a call in flight (data-model.md `step_attempt.outcome`, `step_attempt.reset_at`; contracts/ports.md "Step failures")
- [X] T040 [US1] Create `src/aisdlc/worker/loop.py`: supervised executor that claims, heartbeats, advances until waiting or final with `commit_step` and T039, counts `run.attempts`, parks on format refusal and closes the job, abandons on refusal; claims nothing while the switch is active
- [X] T041 [P] [US1] Create `src/aisdlc/outbox/handler.py` (`find`/`apply` contract) and `src/aisdlc/outbox/tracker_comment.py` (hidden marker, update in place, 10 s timeout; `AISDLC_BREAK=skip_find_comment` honored in test mode only)
- [X] T042 [US1] Create `src/aisdlc/outbox/dispatcher.py`: supervised, registered executor with per-slot advisory lock and per-action lease, newest action of a slot only, switch check before `apply`, backoff, recorded failures only, set-aside via `commit_system` that raises a blocker and closes the job (data-model.md "intended_action" transitions)
- [X] T043 [US1] Create `src/aisdlc/approvals/decisions.py`: approve and reject through `commit_owner`, clear a timeout blocker, queue rework when the run is not otherwise blocked, void superseded rows (data-model.md `approval.status`, `approval.fingerprint`, `approval.approver`)
- [X] T044 [US1] Create `src/aisdlc/approvals/timers.py` and call it from the dispatcher tick: reminder and timeout blocker using the injected clock, also for already parked runs, overdue steps in order after a pause (data-model.md `approval.reminded_at`, `approval.timed_out_at`)
- [X] T045 [US1] Create `src/aisdlc/core/owner_actions.py`: stop (cancels actions per research.md R11, clears blockers, closes job), retry (data-model.md `run.retry_of`), resume (resets step attempts), action retry, with the unsupported-format refusals
- [X] T046 [P] [US1] Create `src/aisdlc/cli/processes.py`: `worker`, `dispatcher`, `fake-tracker serve`
- [X] T047 [P] [US1] Create `src/aisdlc/cli/runs.py`: `intake submit`, `run list|stop|retry|resume`, `approve`, `reject`, `action list|retry`
- [X] T048 [P] [US1] Create `src/aisdlc/cli/attention.py`: `attention list|ack`

**Checkpoint**: T018 to T028 pass; quickstart.md "Run it by hand" works.

## Phase 4: User Story 2 - The owner can stop everything (P2)

**Goal**: one switch halts all activity in under 30 s and loses no work.

**Independent test**: activate it with an active run, a hung step, an in-flight slow action and
a live stand-in environment.

### Tests

- [ ] T049 [P] [US2] Write `tests/integration/test_kill_switch.py`: no claim, commit or delivery after activation; `hung_step` and a stalled call inside the executor are ended; a process frozen mid-commit (SIGSTOP) neither blocks activation nor commits; no run state change; stays on across restart; resume after clear without manual restart or duplicates; database down reports active; failed activation audit blocks clearing; `kill off` needs typed confirmation; host database role refused; run stop allowed and other owner changes refused; revoked token fails verification; `teardown_db_down` removes registered processes and environments; an unreadable registry entry reports incomplete shutdown; `kill off` resets interrupted-attempt counts but not failures; database rules for agent_token and environment (FR-016, FR-017, FR-026)
- [ ] T050 [P] [US2] Write `tests/drills/test_stop_drill.py`: 3 consecutive drills, each under 30 s, with a hung step, a hung environment process and a slow action; a further drill with the database unreachable ends all processes, destroys all registered environments within 30 s and reports what remains undone (SC-002)

### Implementation

- [ ] T051 [US2] Create `src/aisdlc/db/migrations/002_safety.sql` for data-model.md `agent_token.token_hash`, `agent_token.expires_at`, `agent_token.revoked_at`, `environment.status`, with role grants
- [ ] T052 [P] [US2] Create `src/aisdlc/safety/tokens.py`: issue, verify and revoke all; only hashes stored; role and run held in the record
- [ ] T053 [P] [US2] Create `src/aisdlc/safety/environments.py`: `create`, `destroy`, `destroy_all` with a stand-in process group, local registry entry before it runs, teardown from the registry without the database, forced kill after a grace period, safe to repeat (contracts/ports.md)
- [ ] T054 [US2] Extend `src/aisdlc/safety/switch.py` with `activate` and `clear`: order from research.md R6 including force-killing registered processes with matching start times, rescanning, reporting unreadable entries, resetting interrupted-attempt counts on clear, time limits on every database call, report of anything not torn down (data-model.md `kill_switch.activation_audited`)
- [ ] T055 [US2] Extend `src/aisdlc/safety/watchdog.py` with the switch check and use it in both executors: 1 s check, kill the runner group and exit while work is in progress, wait idle while the switch is active (contracts/ports.md)
- [ ] T056 [US2] Create `src/aisdlc/cli/kill.py`: `kill on|off|status`, typed confirmation, elapsed time, exit codes (contracts/cli.md)
- [ ] T057 [US2] Apply switch refusals in `src/aisdlc/core/owner_actions.py` and `src/aisdlc/approvals/decisions.py`; make `src/aisdlc/worker/loop.py` create and destroy an environment and token per job

**Checkpoint**: T049 and T050 pass; User Story 1 tests still pass.

## Phase 5: User Story 3 - The owner can reconstruct and cost any run (P3)

**Goal**: a complete ordered record of each run, detected tampering and enforced spend caps.

**Independent test**: finish a scripted run with model calls; view it, verify the log, then
tamper with a copy.

### Tests

- [ ] T058 [P] [US3] Write `tests/drills/test_audit_tamper.py`: edit, middle deletion, tail removal and anchor mismatch are each detected, using the admin role to tamper (FR-014, SC-003)
- [ ] T059 [P] [US3] Write `tests/integration/test_gateway.py`: reservation arithmetic and settlement, unsettled calls stay counted, concurrent calls cannot pass a cap, unknown price refused, `unchecked_model` refused when either record is missing, each refusal and provider error has the outcome in contracts/ports.md "Step failures", role taken from the token, forced rate limit keeps the model, settles throttled attempts at zero and parks after the last attempt, other failed calls stay counted, usage above the bound blocks the model, bad token or claim or active switch refused, ledger equals per-run sum, database rules for spend_entry (FR-018 to FR-020, FR-026, FR-027, research.md R8)
- [ ] T060 [P] [US3] Write `tests/drills/test_spend_cap.py`: tiny run and month caps; the fake provider records 0 calls that exceed one; the run stops with that reason (SC-004)
- [ ] T061 [P] [US3] Write `tests/integration/test_run_record.py`: `run show --trace` lists steps, tool calls, actions, approvals, models, prompt versions and cost in order; `audit verify` and `spend report` output and exit codes; every audit entry has a role; database rules for trace_span (US3 scenario 1, FR-015, FR-021)
- [ ] T062 [P] [US3] Write `tests/integration/test_bedrock_adapter.py` with a stubbed Bedrock client and no network: exactly one client attempt per call (automatic retries off), throttling mapped to the rate-limit error, other errors not mapped to it, token usage read from the reply, model ids and prices from config, no credential in errors or logs (FR-018, FR-019, FR-020, FR-022)
- [ ] T063 [P] [US3] Write `tests/integration/test_planted_secret.py`: planted credential values never appear in run tables, checkpoint tables, trace, audit, anchor, logs, runner environments or channel messages (FR-022)

### Implementation

- [ ] T064 [US3] Create `src/aisdlc/db/migrations/003_spend_trace.sql` for data-model.md `spend_entry.status`, `spend_entry.reserved_usd`, `spend_entry.actual_usd`, `trace_span.kind`, with role grants
- [ ] T065 [P] [US3] Create `src/aisdlc/audit/verify.py`: recompute the chain and check anchors; report the first bad `seq`
- [ ] T066 [P] [US3] Create `src/aisdlc/audit/redact.py` and apply it at every audit, trace and error write
- [ ] T067 [P] [US3] Create `src/aisdlc/tracing/spans.py`: local span store for steps, model calls and tool calls
- [ ] T068 [P] [US3] Create `src/aisdlc/gateway/provider.py` and `src/aisdlc/gateway/fake_provider.py`: provider interface; scripted usage, rate limits and call record
- [ ] T069 [US3] Create `src/aisdlc/gateway/spend.py` and `src/aisdlc/gateway/gateway.py`: signature, call order and failure table in contracts/ports.md "Model gateway", pinned model per role, empty fallback list, FR-027 gate, every refusal outcome, cap stop and rate-limit park through `commit_step`, never returning a refusal to the runner; handle the gateway rows of contracts/ports.md "Step failures", including provider errors, in `src/aisdlc/worker/attempts.py`
- [ ] T070 [US3] Create `src/aisdlc/gateway/bedrock_provider.py`: automatic retries off, throttling mapped to the gateway's rate-limit error, model ids, prices, `bound_checked_on` and `throttle_billing_confirmed_on` from config, to pass T062
- [ ] T071 [US3] Connect gateway, tool calls and spans to the channel in `src/aisdlc/runner/host.py` and `src/aisdlc/graph/step.py`; make `src/aisdlc/fakes/steps.py` call models and tools
- [ ] T072 [US3] Create `src/aisdlc/cli/reports.py`: `run show [--trace]`, `audit verify`, `spend report [--month]` (contracts/cli.md)
- [ ] T073 [US3] Write `tests/integration/test_langfuse_export.py`: off by default, any non-local address refused, nothing exported while the switch is active, no secrets (research.md R9)
- [ ] T074 [US3] Create `src/aisdlc/tracing/langfuse_export.py` to pass T073; local export is internal logging under constitution 1.1.0 VI

**Checkpoint**: T058 to T063 and T073 pass; User Story 1 and 2 tests still pass.

## Phase 6: Polish and exit gate

- [ ] T075 [P] Create `tests/integration/test_live_bedrock.py` (marker `live`, skipped without credentials and config, stays within caps, the only override of the FR-027 gate) to check the token bound; run only when the owner asks, and before any other real model use; recording both dates is the owner's step
- [ ] T076 [P] Create `README.md`: setup, commands, and every stated gap (FR-015, FR-025, FR-027, research.md R5, R7, R8, R13, R14; data-model.md role gap); describe no simplified control as production-grade
- [ ] T077 Confirm `specs/001-control-plane/research.md` R12 answers FR-023's check, then run every row of `specs/001-control-plane/quickstart.md` "Scenario checks" and fix failures
- [ ] T078 Run the full suite and the four drills with all stories in place, including `tests/drills/test_random_kills.py` again; save commands, seeds and results in `docs/exercises/001-exit-gate.md`
- [ ] T079 Perform quickstart.md "Break exercise" and record both results in `docs/exercises/001-break-it.md`

## Dependencies and order

`Setup → Foundational → US1 → US2 → US3 → Polish`

- **US2** needs US1's executors, registry and owner actions to have something to stop.
- **US3** needs US2's tokens and switch for the gateway, so build it after US2.
- Audit append and the switch's read side are foundational because every commit uses them.
- Within US1: T029 → T034 → T035 → T036 → T040; T033 before T034 and T040; T037 → T038 →
  T040; T039 before T040; T031 → T032 → T039; T041 and T032 before T042; T031 → T043 → T044;
  T045 before T047.
- T051 before T052 to T054; T033 and T039 before T055; T064 before T067 and T069.

## Parallel examples

| Phase | Can run together |
|---|---|
| Setup | T002, T003 (after T001) |
| Foundational | tests T005 to T009 (after T004); then T010, T011 |
| US1 | tests T018 to T028; T029, T030, T041; CLI files T046 to T048 once their services exist |
| US2 | T049, T050; T052, T053 |
| US3 | tests T058 to T063; T065, T066, T068 |
| Polish | T075, T076 |

## Implementation strategy

- **MVP**: Setup, Foundational and US1. It shows durable runs with no duplicate actions. It has
  only the switch's read side, so use it with fake agents and the fake tracker only.
- Then add US2 and US3, checking earlier tests after each.
- The exit gate to 002 and 003 needs T078 and T079: SC-001 to SC-004 and the break exercise.
- Commit only if the folder has become a Git repository and the owner asks.
