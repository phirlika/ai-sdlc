# STATE: feature 001 (T041 committed; next T042). Branch `001-us1-durable-runs`; pushed to `origin`.
## Approved and committed
- Docs rule (conventions only), `AGENTS.md` pointer, fixes 1-3, A, T025, T029, T033-T036 (53659f3, 7c20761, a273d8f, d3e3bbd), T026+T039 (daf10b4), T040 (e33868d).
- "Every allowed transition": every forward move, a park and return from each stepped state, one
  stop. Waiting-state parks and stops belong to owner and dispatcher.
- Approved 2026-11-28: T026+T039 (`T069` names the gateway rows in `attempts.py`; extra 10 s
  exit, late park, supervisor switch rule are in `ports.md`), `CLAUDE.md` edits, T040.
- T040: unknown script and 500 moves park with `step_failure` (in `ports.md`). Other errors end
  the executor. Runners check both latches (no longer part of T046).
## Approved and committed 2026-11-28: runner fix (9d11040), T041 (fdf2a95). 798 tests, lint pass.
- "End runner" gap (owner chose fix): a refused renewal ends this executor's runners, again at
  each interval (15 s). A call in flight is not ended; failed renewals alone end nothing. 4 tests.
- T041 [X]: `outbox/handler.py`, `outbox/tracker_comment.py`, `test_outbox.py` (51, against an
  in-test tracker). 18 safeguards disabled one at a time: each fails a test.
- Partial: T020 (left: kill/resume, list, show), T021 (handler tests only). Next: T042.
  Before T078: D-001, D-002.
## Decisions
- T029 registers no migration. A step parks with state and reason; the host builds the `step`
  blocker (ref: step number). Runner actions of kind `notice_comment` or step `notice/...` are refused.
- (T039) The graph calls `perform_step` (runs and commits). A step park's notice is fixed host text.
- Graph: every call starts from the run row; checkpoint holds run id and format version.
  Tracing is off during a run. `db init` makes checkpoint tables in `public`, no DELETE.
  Runner stderr is discarded. Lines at most 1 MiB. No gateway token yet (T052, T071).
- T041: comments go only to the run's item; another target is refused. Marker: first line, a
  hash of run, work item, slot. Notice slots get `notice/`; steps may not use it. The 10 s
  limit covers each request. `STEP_COMMENT_KIND`, `ITEM_TARGET` are in `outbox/handler.py`.
## Carry forward
- T030: serve the protocol in `tracker_comment.py`. No setting holds the tracker URL yet.
- T042: the per-action lock lets two actions for one slot both create a comment, and a retried
  old action can overwrite newer text. Decide how to order a slot.
- T047: default script; pass `release_declarations()` to intake. Old lab database: rerun
  `db init`. T042, T047: call `audit.anchor.recover` at start, as the worker does (R7).
- T046: executor is `python -m aisdlc.worker.loop` (`AISDLC_ENV_DIR`). Give `Supervisor` a
  check of both latches; stop on SIGTERM. T054: nothing cleans up if a
  supervisor dies; `kill on` must (reuse `kill_group`). First version 2: `commit.py` saves migrated `run.format_version`.
## Outdated text, not changed
- Contracts "Step" (T029): `StepResult` is in `core/types.py`, 3 more fields. `quickstart.md`
  ("none exist yet"; `cp` overwrites env files), `plan.md` ("to be created", old branch),
  `specs/README.md` (old next steps), `tasks.md` ("if ... a Git repository").
  `approvals/timers.py` names a missing dispatcher. Contracts: runner token not built.
