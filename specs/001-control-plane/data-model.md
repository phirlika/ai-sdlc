# Data Model: Control Plane

Schema `aisdlc`. LangGraph's checkpoint tables sit beside it and are not authoritative (R1).
Times are UTC. Business timers use the injected clock; lease expiry uses the database clock.

## Database roles

| Role | Used by | Limits |
|---|---|---|
| `aisdlc_admin` | `db init` only | Owns the schema |
| `aisdlc_owner` | owner commands | Only role that may set or clear the switch, retry, decide |
| `aisdlc_host` | worker, dispatcher, gateway | See "Enforced in the database" |

Agent processes get no database role or credential (FR-025). Each database role has its own
settings file (`.env.admin`, `.env.owner`, `.env.host`); a command loads only its role's file.
The owner and host files hold only their own role's password. The admin file also holds those
two, because `db init` creates both roles and the admin could reset them anyway.

## Tables

### run
`id`, `tracker_item_id`, `repository`, `kind` (normal, evaluation), `priority` (p0, normal),
`state`, `parked_from`, `reason`, `is_final`, `release_enabled`, `retry_of` (run),
`risk_tier` (empty until 003), `attempts`, `step_seq`, `format_version`, `created_at`,
`script` (names the fake step script; used by 001 fakes only, copied on retry).

- `repository` comes from configuration at intake. `release_enabled` comes from the script's
  declaration at intake. Both are copied on retry.
- `attempts` starts at 0 and `commit_step` adds 1 on each move into `coding`.

- Unique `tracker_item_id` where `retry_of` is empty: one run from triggers (FR-001).
- Unique `tracker_item_id` where not `is_final`: one unfinished run (FR-001).
- `reason` required for `parked` and `stopped`; `parked_from` required for `parked`. For a
  parked run, `reason` is that of the oldest open blocker.
- Total cost is summed from `spend_entry`, not stored.

### job
`id`, `run_id`, `class` (0 P0, 1 rework, 2 new), `status` (queued, claimed, done),
`enqueued_at`, `claim_token`, `claimed_by`, `lease_expires_at`.

- At most one job per run that is not `done`. Claim order: `class`, `enqueued_at`.
- Renew every 15 s; claimable again 60 s after the last renewal (FR-004).
- A first job (run `received`, normal kind, not P0) is not claimable while the repository has
  3 or more runs awaiting review. A run awaits review if its state, or `parked_from` when
  parked, is a waiting-approval state with no decision for the current artifact (FR-013).

### run_blocker
`id`, `run_id`, `kind` (approval_timeout, set_aside_action, rate_limit, format_version, step,
step_failure),
`ref`, `reason`, `created_at`, `cleared_at`.

- One open row per (`run_id`, `kind`, `ref`). A run that is not final is `parked` exactly when
  it has an open blocker. `parked_from` is set on entering `parked` and kept as blockers add.

| Kind | Raised when | Cleared by |
|---|---|---|
| approval_timeout | undecided approval reaches 72 h, even if already parked | approve or reject |
| set_aside_action | an action other than a notice comment, of an unfinished run, is set aside | `action retry` |
| step_failure | a step reaches an FR-026 limit, or meets a refusal retrying cannot fix | `run resume`, which resets the counts |
| rate_limit | rate-limit retries run out | `run resume` |
| format_version | saved state is refused | `run resume`, after the version check passes |
| step | a step asks to park | `run resume` |

- Stopping a run clears all its blockers.
- Clearing the last blocker returns the run to `parked_from` and queues a job if a step is
  runnable or a recorded decision is unapplied.
- A decision made while other blockers remain is recorded and applied when the run leaves
  `parked`.

### step_attempt
`id`, `run_id`, `step_seq`, `claim_token`, `started_at`, `ended_at`, `outcome` (empty,
succeeded, failed, abandoned), `reason`, `reset_at`.

- Written before the runner starts, only under a valid claim and an inactive switch.
- `failed`: crash, time limit, invalid result or channel request, or provider error. Three
  unreset `failed` rows for one (`run_id`, `step_seq`) park the run (FR-026).
- Empty: no outcome was recorded (for example, the executor died). Ten unreset empty or
  `abandoned` rows for one step park the run before another start.
- `abandoned`: the executor gave up without fault, such as a lost claim or a stopped run.
  Throttling that parks the run and a cap stop also end as `abandoned`.
- `run resume` sets `reset_at` on that step's rows. `kill off` sets it on every empty and
  `abandoned` row, never on `failed` rows.

### step_result
`run_id`, `step_seq`, `node`, `output`, `claim_token`, `committed_at`.
Unique (`run_id`, `step_seq`). Lets a rerun node reuse committed work.

### intended_action
`id`, `run_id`, `work_item_id`, `step` (step name and action kind), `fingerprint`, `kind`,
`target`, `content`, `status` (pending, delivered, set_aside, cancelled), `failures`,
`next_attempt_at`, `claim_token`, `lease_expires_at`, `external_ref`, `last_error`.
Unique (`run_id`, `work_item_id`, `step`, `fingerprint`) (FR-008).

| From | To | When |
|---|---|---|
| pending | delivered | handler confirms the effect |
| pending | set_aside | 5th failure (FR-010) |
| pending, set_aside | cancelled | run stopped (notice comments excepted, R11) |
| pending | cancelled | replaced: a newer action for its slot exists and is not cancelled (R5); `last_error` and the audit entry name it |
| set_aside | pending | owner retry; failures reset |

### approval
`id`, `run_id`, `gate` (plan, change), `fingerprint`, `status` (waiting, approved, rejected,
void), `approver`, `decided_at`, `requested_at`, `reminded_at`, `timed_out_at`.
A decision needs a human `approver`, the exact fingerprint and a time. Each entry into a
waiting state needs a fresh decision: it voids that gate's earlier approvals, and any waiting
request for another fingerprint. One waiting row per (`run_id`, `gate`). Reminder at 4 h, park
at 72 h (FR-011).

### audit_entry
`seq`, `at`, `role` (required), `event`, `run_id`, `input_fingerprints`, `detail`,
`prev_hash`, `hash`. Insert only. `seq` has no gaps because it is assigned under the audit
lock, not from a sequence. The anchor file is described in R7.

### kill_switch
One row: `active`, `changed_by`, `changed_at`, `activation_audited`. Paired with a file latch.

### agent_token and environment
`agent_token`: `token_hash`, `run_id`, `role`, `expires_at`, `revoked_at`.
`environment`: `id`, `run_id`, `handle`, `status` (active, destroyed). A stand-in until 004.
This row is the history. The local process registry, not this table, is what teardown reads.

### spend_entry
`id`, `run_id`, `role`, `model`, `reserved_usd`, `actual_usd`, `input_tokens`,
`output_tokens`, `status` (reserved, settled), `at`.
A cap check counts `actual_usd` when settled, else `reserved_usd`.

### notice
`id`, `run_id`, `cause_key` (unique), `message`, `created_at`, `acknowledged_at`,
`comment_status` (pending, delivered, failed). The official record (FR-024).

### trace_span
`id`, `run_id`, `parent_id`, `kind` (step, model_call, tool_call), `name`,
`prompt_version`, `model`, `started_at`, `ended_at`, `outcome`.

## Run states

States and allowed moves are exactly the table in lifecycle.md. They are defined
once in code (`core/transitions.py`); a test compares that table with the spec (FR-003).

- `is_final`: `released`, `rolled_back`, `shadow_complete`, `stopped`, and `merged` when
  `release_enabled` is false.
- `parked` may go only to `parked_from` or `stopped`.
- A run leaves `parked` only when its last blocker is cleared, or when it is stopped.
- The kill switch changes no run state.

## Enforced in the database

- `audit_entry`: host and owner get insert and select; a trigger rejects update and delete.
- `kill_switch`: only `aisdlc_owner` may update it.
- A trigger allows a non-empty `run.retry_of` only from `aisdlc_owner`.
- A trigger allows `approval.status` to become approved or rejected only from `aisdlc_owner`.
- A trigger allows `step_attempt.reset_at` to be set only by `aisdlc_owner`.
- What an approval asks for cannot change, and a decision can only be voided, not rewritten.
- A trigger allows only the `intended_action.status` moves listed above.
- A check at commit requires a run that is not final to be `parked` exactly when it has an
  open blocker. Neither host nor owner may delete any row.

**Gap** (FR-025): agent processes run as the same operating system user as the host. They are
given no password or path, but hostile code could read the settings files and read or write
the anchor and switch files. These grants and the process split stop programming mistakes and
role confusion, not hostile code or a compromised host. No lab feature isolates this process:
004 isolates the environments that run agent-written code, which never runs in the step runner.

## Format versions (FR-012)

`run.format_version` and the checkpoint's `format_version` are checked on every load. A known
older version goes through a registered migration. Any other version, older or newer, is
refused: an unfinished run gets a format_version blocker and a notice, and its job is closed.
For such a run, `run list`, `run show` and `run stop` stay allowed; `approve`, `reject`,
`action retry` and, until the check passes, `run resume` are refused. `run retry` of it once
stopped is allowed, since it starts a new run. These commands read only columns whose meaning
does not change between versions. Stopping writes only `state`, `reason`, `is_final`, blockers,
unsent action status and the job.
Parking writes only `state`, `parked_from`, `reason` and the blocker, whose meaning must not
change between format versions.
