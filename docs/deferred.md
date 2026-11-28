# Deferred items

Work we chose to postpone. Planned work belongs in a feature's `tasks.md`; known limits that
the design accepts stay in its specs. This file is for "come back to this".

Add an item when it is postponed. When it is closed, move it to "Closed" with the date and the
commit or decision that closed it. IDs are never reused.

## Open

### D-001: Database rule for the approval guard

- **Deferred**: 2026-11-28, by the owner
- **What**: only `src/aisdlc/core/commit.py` (`_check_move`) requires a human decision before a
  run leaves a waiting state. `aisdlc_host` can update `aisdlc.run.state` directly.
- **Risk while open**: faulty or compromised host code can move an unapproved change forward,
  for example to `merged`. 001 uses fake agents and a fake tracker only.
- **Revisit**: before the 001 exit gate (T078), and in any case before 004 or any real
  repository.
- **Notes**: add it as a new numbered migration, because `001_core.sql` is already applied in
  existing databases. That moves the numbers planned in T051 and T064. Start with a test that
  makes the direct update as `aisdlc_host`.
- **Source**: PR #1, "Please look closely"

### D-002: Independent review of the foundation (T001–T017)

- **Deferred**: 2026-11-28
- **What**: PR #1 was merged with no review recorded on GitHub. Its tests and code have the
  same author.
- **Risk while open**: later work builds on any defect in locking, grants or triggers.
- **Revisit**: before the 001 exit gate (T078).
- **Notes**: focus on lock order in `src/aisdlc/core/commit.py` and the grants and triggers in
  `001_core.sql`. PR #1 also says its last small edits to the switch and commit code did not
  get the disable-one-safeguard check again.

## Closed

None yet.
