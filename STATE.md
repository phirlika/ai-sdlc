# STATE: feature 001 (T027, T047, T048 done; next T028). Branch `001-us1-durable-runs`.
## Approved, committed, pushed (T042, T030, T046, T027, T047, T048 approved 2026-11-28)
- Docs and `CLAUDE.md` edits, fixes, tasks through T042 as marked in `tasks.md`, T027, T044, T046-T048.
  `T069` names the gateway rows in `attempts.py`; the extra 10 s exit, late park and
  supervisor switch rule are in `ports.md`. An existing `.env.host` needs `AISDLC_TRACKER_URL`.
- "Every allowed transition": all forward moves, a park and return per stepped state, one stop.
  T040: unknown script, 500 moves park (`step_failure`); other errors end the executor. Runners
  check both latches. A refused renewal ends runners (15 s), not calls; failed ones end nothing.
- T030: faults are start flags. `--down` answers 503; `--slow` takes seconds (default 30), late
  writes land; `--drop-reply` drops only applied writes. Store `.state/fake-tracker.json`; an
  unreadable one stops the start. 127.0.0.1 only. `fsync`, client-left handling untested.
- T046: SIGINT stops like SIGTERM. `dispatcher` exits 1 with no tracker URL. `serve` takes no
  `--json`, needs no settings. SIGHUP unhandled. Signal deadlock safety untested.
## Decisions
- T047/T048: owner entries carry `detail.actor` (`CommitContext.actor`). Intake's audit role
  is `intake`; default script `medium_plan`. `attention list` hides acknowledged notices. A
  second ack is refused; refused acks are not audited. Text output escapes stored text.
- T042: one slot, newest wins. An older action is never sent once a newer one that is not
  cancelled exists; it ends `cancelled`, and its failure then is not counted. Edited FR-009,
  FR-010, `data-model.md`, R5, `ports.md`, T042 text. `ActionHandler.slot` is new.
- T029 registers no migration. A step parks with state and reason; the host builds the `step`
  blocker (ref: step number). Runner actions of kind `notice_comment` or step `notice/...` are
  refused. The graph calls `perform_step`. A step park's notice is fixed host text.
- Graph: every call starts from the run row; checkpoint holds run id and format version.
  Tracing is off during a run. `db init` makes checkpoint tables in `public`, no DELETE.
  Runner stderr is discarded. Lines at most 1 MiB. No gateway token yet (T052, T071).
- T041: comments go only to the run's item. Marker: first line, hash of run, work item, slot.
  Notice slots get `notice/`; steps may not use it. The 10 s limit covers each request.
## Carry forward
- Partial: T020 (left: kill/resume, show; `run list` is tested on a bad format).
- Before T078: D-001, D-002. T072: add `show` to the `run` group made in `cli/runs.py`.
- T028: failpoints `dispatch.before_apply`, `dispatch.after_apply`. T055: the dispatcher has no
  switch watchdog yet. An error other than `DeliveryError` restarts it and counts no failure.
- Old lab database: rerun `db init`. CLI modules import `cli/common.py`, never `main.py`;
  writers use `writing` or `as_owner`. T054: if a supervisor dies (force kill, SIGHUP), only
  `kill on` can clean up (reuse `kill_group`). Format 2: `commit.py` saves the new version.
- Outdated, unchanged: contracts "Step" (`StepResult` in `core/types.py`, 3 more fields),
  `quickstart.md` ("none exist yet"; `cp` overwrites env files; manual run not done),
  `plan.md` ("to be created", old branch), `specs/README.md`, `tasks.md` ("if ... a Git repository"), runner token.
