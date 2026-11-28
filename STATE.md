# STATE: feature 001 (T040 committed; next T041). Branch `001-us1-durable-runs`; not pushed.
## Approved and committed
- Docs rule (conventions only), `AGENTS.md` pointer, fixes 1-3, A, T025, T029, T033-T036 (53659f3, 7c20761, a273d8f, d3e3bbd), T026+T039 (daf10b4), T040 (e33868d).
- "Every allowed transition": every forward move, a park and return from each stepped state, one stop.
  Waiting-state parks and stops belong to owner and dispatcher.
- Approved 2026-11-28: T026+T039. `T069` names the gateway rows in `attempts.py`. The extra
  10 s exit, late park and supervisor switch rule are in `ports.md`. `CLAUDE.md` edits too.
## T040, approved 2026-11-28
- T040 [X]: `worker/loop.py`, `RunawayGraph` in `graph/build.py`, `test_worker_loop.py` (33).
  743 tests and lint pass. 20 safeguards disabled one at a time: each fails a test.
- Unknown script and 500 moves park with `step_failure` (now in `ports.md`). Other errors end
  the executor. Runners check both latches (done, no longer part of T046).
## Open: the owner has not chosen fix or defer
- `ports.md` says a lost claim, stopped or parked run means "end runner". Nothing is committed,
  but the runner ends only on return or time limit (up to 15 min). Possible fix: the heartbeat
  ends it; a closed job also fails renewal, and a call in flight cannot be ended that way.
## Feature 001
- T020 partial (left: kill/resume, list, show). Next: T041. Before T078: D-001, D-002.
## Decisions
- T029 registers no migration. A step parks with state and reason; the host builds the `step` blocker (ref: step number).
  Runner actions of kind `notice_comment` or step `notice/...` are refused.
- (T039) The graph calls `perform_step` (runs and commits). A step park's notice is fixed host text.
- Graph: every call starts from the run row; checkpoint holds run id and format version.
  Tracing is off during a run. `db init` makes checkpoint tables in `public`, no DELETE.
- Runner stderr is discarded. Lines at most 1 MiB. No gateway token yet (T052, T071).
## Carry forward
- T041: fake comments target `run_item`; use the run's tracker item. T047: pick the default
  script and pass `release_declarations()` to intake. Old lab database: rerun `db init`.
- T042, T047: call `audit.anchor.recover` at start, as the worker does (R7).
- T046: executor is `python -m aisdlc.worker.loop` (`AISDLC_ENV_DIR`). Give `Supervisor` a
  check of both latches; stop on SIGTERM. T054: nothing cleans up if a
  supervisor dies; `kill on` must (reuse `kill_group`). First version 2: `commit.py` saves migrated `run.format_version`.
## Outdated text, not changed
- Contracts "Step" (T029): `StepResult` is in `core/types.py`, 3 more fields. `quickstart.md`
  ("none exist yet"; `cp` overwrites env files), `plan.md` ("to be created", old branch),
  `specs/README.md` (old next steps), `tasks.md` ("if ... a Git repository").
  `approvals/timers.py` names a missing dispatcher. Contracts: runner token not built.
