# STATE: feature 001 (T026, T039 done; next T040). Branch `001-us1-durable-runs`; not pushed.
## Approved and committed
- Docs rule (conventions only), `AGENTS.md` pointer, fixes 1-3, A, T025, T029, T033-T036 (53659f3, 7c20761, a273d8f, d3e3bbd), T026+T039 (daf10b4).
- "Every allowed transition": every forward move, a park and return from each stepped state, one stop.
  Waiting-state parks and stops belong to owner and dispatcher.
## Approved 2026-11-28 and committed (code in daf10b4)
- T026 + T039 [X]: `worker/attempts.py`, `safety/watchdog.py`. 710 tests, lint pass. Added the
  lost-database test (failed with the error swallowed, and with it recorded as a failure).
- T039 stays [X]: T069 now names the gateway rows in `attempts.py` (T059 tests them).
  T069 also fixes the docstring "only place that parks".
- Extra 10 s exit and late park after an exit: kept, now in `ports.md` "Step failures".
- `CLAUDE.md`: added `--wait`, repository lock order, test password note. Repeated rules kept.
- `ports.md` now says the supervisor starts no executor while the switch is active or cannot
  be checked (what the code does).
## Feature 001
- T020 partial (left: kill/resume, list, show). Next: T040. Before T078: D-001, D-002.
## Decisions
- T029 registers no migration. A step parks with state and reason; the host builds the `step` blocker (ref: step number).
  Runner actions of kind `notice_comment` or step `notice/...` are refused.
- (T039) The graph calls `perform_step` (runs and commits). A step park's notice is fixed host text.
- Graph: every call starts from the run row; checkpoint holds run id and format version.
  Tracing is off during a run. `db init` makes checkpoint tables in `public`, no DELETE.
- Runner stderr is discarded. Lines at most 1 MiB. No gateway token yet (T052, T071).
## Carry forward
- T040: executor calls `wait_for_start` first; its id owns `StepHost` and `Watchdog`.
  `handle` must raise `StepFailed("refused_request")`: other errors leave attempts empty.
  Heartbeat on its own connection. Exit code 70 is a time limit.
- T040: call `build.advance` with `fakes.steps.step_ref` and `StepAttempts(...).perform`;
  raises `FormatRefused`, `CommitRefused`, step errors, `UnknownScript`. The loop parks, using
  `versions.refusal_result`. Graph stops after 500 moves in one call.
- T041: fake comments target `run_item`; use the run's tracker item. T047: pick the default
  script and pass `release_declarations()` to intake. Old lab database: rerun `db init`.
- T046: give `Supervisor` and `StepHost` a check of both latches; stop on SIGTERM. T054: nothing cleans up if a
  supervisor dies; `kill on` must (reuse `kill_group`). First version 2: `commit.py` saves migrated `run.format_version`.
## Outdated text, not changed
- Contracts "Step" (T029): `StepResult` is in `core/types.py`, 3 more fields. `quickstart.md`
  ("none exist yet"; `cp` overwrites env files), `plan.md` ("to be created", old branch),
  `specs/README.md` (old next steps), `tasks.md` ("if ... a Git repository").
  `approvals/timers.py` names a missing dispatcher. Contracts: runner token not built.
