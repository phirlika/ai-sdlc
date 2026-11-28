# STATE: feature 001 (T034). Branch `001-us1-durable-runs`; approved work committed, not pushed.
## Approved and done
- Docs-versus-code rule (both `CLAUDE.md` files), `AGENTS.md` pointer, fixes 1-3 and A.
- T029 and T033, including: the supervisor starts no executor while the switch is active.
- T034, the rest of T025 and the four T034 decisions: `runner/host.py`, `runner/child.py`,
  `tests/runner_steps.py`. 579 tests pass, lint passes. 56 safeguards disabled one at a time:
  52 made a test fail; 4 tests added for the other 4, which then failed too.

## Waiting for the owner's decision
- Reword `contracts/ports.md` to match the supervisor rule (not edited yet).
- Fix 4 (not reproduced): `--wait` on `docker compose up -d db`. B: repo lock in lock order.
- C: say tests read `.env.<role>` and reset role passwords. D: repeated rules (advice: keep).

## Feature 001
- T020 partial: format checks only. Left: kill and resume, list, show. Next: T035, T036, T040.
- Before the exit gate (T078): D-001, D-002 (`docs/deferred.md`).

## Decisions
- Docs rule covers coding conventions only. T029 registers no migration; tests pass their own.
- A step parks with state and reason; the host builds the `step` blocker (ref: step number).
- Runner actions of kind `notice_comment` or step `notice/...` are refused.
- Runner stderr is discarded. Lines are at most 1 MiB. No gateway token yet (T052, T071).

## Carry forward
- Executor calls `wait_for_start` first; its id is `StepHost(owner=...)`.
- T036: steps are named "module:function", importable from installed code.
- T039: `StepHost.run` has no time limit; the watchdog kills the runner (shows as `crash`).
  `StartRefused` leaves the attempt empty. T039/T040: decide who adds a step park's notice.
- T035/T040: `run resume` checks `run.format_version` only, not the checkpoint's.
- T046: give `Supervisor` and `StepHost` a check of both latches; stop on SIGTERM.
- T054: nothing cleans up if a supervisor dies; `kill on` must. Reuse `kill_group`.
- First version 2: `commit.py` must save the migrated `run.format_version`.

## Outdated text, not changed
- T029 and "Step" in contracts: `StepResult` is in `core/types.py`, with 3 more fields.
- `quickstart.md`: "none exist yet"; plain `cp` overwrites env files. `plan.md`: "to be created".
- `specs/README.md`: old next steps. `tasks.md`: "if ... a Git repository".
- `approvals/timers.py`: names a missing dispatcher. Contracts: runner token not built.
