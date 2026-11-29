# STATE: feature 001 (T030 committed; next T046). Branch `001-us1-durable-runs`; pushed to `origin`.
## Approved, committed, pushed (T042 approved 2026-11-28)
- Docs and `CLAUDE.md` edits, fixes, tasks through T042 as marked in `tasks.md`, and T044.
  `T069` names the gateway rows in `attempts.py`; the extra 10 s exit, late park and
  supervisor switch rule are in `ports.md`. An existing `.env.host` needs
  `AISDLC_TRACKER_URL`.
- "Every allowed transition": all forward moves, a park and return per stepped state, one stop.
  T040: unknown script, 500 moves park (`step_failure`); other errors end the executor. Runners
  check both latches. A refused renewal ends runners (15 s), not calls; failed ones end nothing.
## Approved 2026-11-28, committed (eaab3a1) and pushed: T030
- T030 [X]: `fakes/tracker_service.py` and its unit test; `.env.host.example` comment. 922
  tests, lint pass. 27 safeguards each fail a test; `fsync` and client-left handling have none.
- Choices: faults are start flags (restart to clear). `--down` answers 503. `--slow` takes
  seconds (default 30); late writes land. `--drop-reply` drops only applied writes. Store
  `.state/fake-tracker.json`; an unreadable one stops the start. 127.0.0.1 only.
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
- T041: comments go only to the run's item. Marker: first line, hash of run, work item, slot.
  Notice slots get `notice/`; steps may not use it. The 10 s limit covers each request.
## Carry forward
- Partial: T020 (left: kill/resume, list, show). Before T078: D-001, D-002.
- T028: failpoints `dispatch.before_apply`, `dispatch.after_apply`. T055: the dispatcher has no
  switch watchdog yet. An error other than `DeliveryError` restarts it and counts no failure.
- T047: default script; pass `release_declarations()` to intake. Old lab database: rerun
  `db init`. T047: call `audit.anchor.recover` at start, as the worker does (R7).
- T046: executors are `python -m aisdlc.worker.loop`, `-m aisdlc.outbox.dispatcher`
  (`AISDLC_ENV_DIR`); `fake-tracker serve` passes arguments to `tracker_service.main`. Give
  `Supervisor` a check of both latches; stop on SIGTERM. T054: if a supervisor dies, only
  `kill on` can clean up (reuse `kill_group`). Format 2: `commit.py` saves the new version.
- Outdated, unchanged: contracts "Step" (`StepResult` in `core/types.py`, 3 more fields),
  `quickstart.md` ("none exist yet"; `cp` overwrites env files), `plan.md` ("to be created",
  old branch), `specs/README.md`, `tasks.md` ("if ... a Git repository"), runner token.
