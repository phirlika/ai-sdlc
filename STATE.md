# STATE: feature 001 (next T039). Branch `001-us1-durable-runs`; not pushed.
## Approved and committed
- Docs rule, `AGENTS.md` pointer, fixes 1-3 and A, T025, T029, T033-T035 (53659f3, 7c20761,
  a273d8f). T036 (the commit that adds this line): `fakes/steps.py`, 8 scripts, loops by step
  number. 648 tests, lint pass; 14 safeguards disabled one at a time, each failed a test.
- Approved reading of "every allowed transition": every forward move, a park and return from
  each stepped state, one stop. Waiting-state parks and stops belong to owner and dispatcher.
## Waiting for the owner's decision
- Reword `contracts/ports.md` to match the supervisor rule (not edited yet).
- Fix 4 (not reproduced): `--wait` on `docker compose up -d db`. B: repo lock in lock order.
  C: say tests read `.env.<role>`, reset role passwords. D: repeated rules (advice: keep).
## Feature 001
- T020 partial (format checks only; left: kill/resume, list, show). Next: T039, then T040.
  Before the exit gate (T078): D-001, D-002 (`docs/deferred.md`).
## Decisions
- Docs rule covers coding conventions only. T029 registers no migration; tests pass their own.
- A step parks with state and reason; the host builds the `step` blocker (ref: step number).
  Runner actions of kind `notice_comment` or step `notice/...` are refused.
- Graph: every call starts from the run row; checkpoint holds run id and format version.
  Tracing is off during a run. `db init` makes checkpoint tables in `public`, no DELETE.
- Runner stderr is discarded. Lines are at most 1 MiB. No gateway token yet (T052, T071).
## Carry forward
- Executor calls `wait_for_start` first; its id is `StepHost(owner=...)`.
  T039: `StepHost.run` has no time limit; the watchdog kills the runner (shows as `crash`).
  `StartRefused` leaves the attempt empty. T039/T040: decide who adds a step park's notice.
  `advance` does not yet pass attempt ids to `commit_step`.
- T040: call `build.advance` with `fakes.steps.step_ref`; it raises `FormatRefused`,
  `CommitRefused`, step errors and `UnknownScript`. The loop parks, using
  `versions.refusal_result`. Graph stops after 500 moves in one call.
- T041: fake comments target `run_item`; use the run's tracker item. T047: pick the default
  script and pass `release_declarations()` to intake. Old lab database: rerun `db init`.
- T046: give `Supervisor` and `StepHost` a check of both latches; stop on SIGTERM. T054:
  nothing cleans up if a supervisor dies; `kill on` must. Reuse `kill_group`.
  First version 2: `commit.py` must save the migrated `run.format_version`.
## Outdated text, not changed
- T029, "Step" in contracts: `StepResult` is in `core/types.py`, with 3 more fields.
- `quickstart.md` ("none exist yet"; `cp` overwrites env files), `plan.md` ("to be created",
  old branch name), `specs/README.md` (old next steps), `tasks.md` ("if ... a Git repository").
  `approvals/timers.py` names a missing dispatcher. Contracts: runner token not built.
