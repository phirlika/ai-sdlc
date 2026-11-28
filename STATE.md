# STATE: feature 001 (T042 committed; next T030). Branch `001-us1-durable-runs`; pushed to `origin`.
## Approved, committed, pushed
- Docs rule (conventions only), `AGENTS.md` pointer, fixes 1-3, A, T025, T029, T033-T036,
  T026+T039 (`T069` names the gateway rows in `attempts.py`; extra 10 s exit, late park,
  supervisor switch rule are in `ports.md`), `CLAUDE.md` edits, T040, runner fix, T041.
- "Every allowed transition": all forward moves, a park and return per stepped state, one stop.
- T040: unknown script and 500 moves park with `step_failure`. Other errors end the executor.
  Runners check both latches. A refused claim renewal ends runners every 15 s, not calls in
  flight; failed renewals alone end nothing.
## Approved and committed 2026-11-28: T042 (with the stop audit rule and tracker URL setting)
- T042, T044, T021, T022 [X]: `outbox/dispatcher.py`. 868 tests, lint pass. 30 safeguards
  disabled one at a time: each fails a test.
- New setting `AISDLC_TRACKER_URL`: add it to an existing `.env.host`.
## Decisions
- Approved (T042): one slot, newest wins. An older action is never sent once a newer one that
  is not cancelled exists; it ends `cancelled`, and its failure then is not counted. Edited
  FR-009, FR-010, `data-model.md`, R5, `ports.md`, T042 text. `ActionHandler.slot` is new.
- T029 registers no migration. A step parks with state and reason; the host builds the `step`
  blocker (ref: step number). Runner actions of kind `notice_comment` or step `notice/...` are
  refused. The graph calls `perform_step`. A step park's notice is fixed host text.
- Graph: every call starts from the run row; checkpoint holds run id and format version.
  Tracing is off during a run. `db init` makes checkpoint tables in `public`, no DELETE.
  Runner stderr is discarded. Lines at most 1 MiB. No gateway token yet (T052, T071).
- T041: comments go only to the run's item. Marker: first line, a hash of run, work item, slot.
  Notice slots get `notice/`; steps may not use it. The 10 s limit covers each request.
## Carry forward
- Partial: T020 (left: kill/resume, list, show). Before T078: D-001, D-002.
- T030: serve the protocol in `tracker_comment.py` (example URL port 8765).
- T028: failpoints `dispatch.before_apply`, `dispatch.after_apply`. T055: the dispatcher has no
  switch watchdog yet. An error other than `DeliveryError` restarts it and counts no failure.
- T047: default script; pass `release_declarations()` to intake. Old lab database: rerun
  `db init`. T047: call `audit.anchor.recover` at start, as the worker does (R7).
- T046: executors are `python -m aisdlc.worker.loop` and `-m aisdlc.outbox.dispatcher`
  (`AISDLC_ENV_DIR`). Give `Supervisor` a check of both latches; stop on SIGTERM. T054: nothing
  cleans up if a supervisor dies; `kill on` must (reuse `kill_group`). First format version 2:
  `commit.py` saves the migrated `run.format_version`.
## Outdated text, not changed
- Contracts "Step" (T029): `StepResult` is in `core/types.py`, 3 more fields. `quickstart.md`
  ("none exist yet"; `cp` overwrites env files), `plan.md` ("to be created", old branch),
  `specs/README.md` (old next steps), `tasks.md` ("if ... a Git repository"). Runner token.
