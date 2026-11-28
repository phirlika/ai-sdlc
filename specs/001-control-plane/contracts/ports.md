# Contract: Internal Interfaces

Later features plug into these. Names are indicative; the rules are binding.

## Step

A step receives a read-only run snapshot and a `StepContext` (model calls, tool calls,
idempotent artifact reads). It returns a `StepResult`:

| Field | Meaning |
|---|---|
| `next_state` | Requested move, or none |
| `actions` | Intended actions (kind, target, content, work item, fingerprint) |
| `approval_request` | Gate and fingerprint, when moving to a waiting state |
| `reason` | Required for `parked` and `stopped` |
| `output` | Data a rerun can reuse |

A step MUST NOT write to an external system, the database or the audit log. It may run more
than once. 001 ships scripted fake steps that walk each lifecycle path. A script declares
whether release is enabled.

## Processes and supervision

```text
supervisor (`aisdlc worker`) -> executor (claims, graph, gateway, commits)
                                  -> step runner (one new process per step)
supervisor (`aisdlc dispatcher`) -> executor (delivery, timers)
```

- A supervisor does no run work. If its executor exits, it first kills the registered runner
  groups that executor started, then restarts it. A runner also exits when its pipe closes.
- A step runner starts in its own process group with an allow-listed environment (no database,
  provider or tracker credential, no state directory path) and an empty temporary directory.
- Its only channel is JSON lines on its pipes: `model_call`, `tool_call` and
  `artifact_read` requests, then one `StepResult`. The executor refuses anything else,
  validates every message and treats the result as untrusted input.
- The **process registry** is a directory in the host state directory with one file per
  executor, runner or environment: kind, process id, group, start time and owning executor.
  Each file is written to a temporary name, synced and renamed. No lock is shared, so a frozen
  process cannot block a reader. The start time prevents killing a reused process id.
- A new process or environment waits for a start signal. Its parent writes the entry, then
  checks the switch, then signals. If the parent dies first, the closed pipe ends the child.
- An entry is removed only after its process group is confirmed gone. An unreadable entry is
  never skipped silently: `kill on` reports an incomplete shutdown.
- Each executor has a watchdog that checks the switch every 1 s. If it is active while work is
  in progress, the watchdog kills the runner group and exits the executor, which also drops
  any model call in flight. After the exit, the supervisor starts no new executor while the
  switch is active or cannot be checked. It keeps trying and needs no manual restart. A running
  executor with no work waits, claiming and sending nothing, while the switch is active.
- `kill on` also force-kills every registered process itself, so a frozen one cannot survive.
  It rescans until no live entry remains or its time limit passes. It needs no database.

See FR-025 for what this does not isolate.

## Step failures (FR-026)

The executor records a `step_attempt`, starts the runner and enforces the 15-minute limit
(configurable) with the watchdog. The limit covers running the step, not saving its result.

| Event | Attempt | Then |
|---|---|---|
| Result committed | succeeded | continue |
| Runner crash, invalid message or result, refused request, disallowed move | failed | end runner; retry or park |
| Time limit, including time inside a model or tool call | failed | end runner; if a call is in flight, record, then exit the executor to drop it. Also record and exit if the executor is not back 10 s after the runner is ended |
| Provider error other than throttling | failed | end runner; retry or park |
| Unknown price or model, unchecked real model, token bound breached | failed | end runner; park now with step_failure |
| Cap would be exceeded | abandoned | end runner; stop the run (FR-019) |
| Rate-limit attempts used up | abandoned | end runner; park with rate_limit |
| Lost claim, stopped or parked run, changed snapshot | abandoned | end runner; commit nothing from the step |
| Kill switch active | left empty | runner ends; no run change |
| Audit or database unavailable | left empty | nothing proceeds; the job is reclaimed later |

A gateway refusal is never returned to the runner. After the third failure the executor parks
the run with a step_failure blocker, writes a notice and closes the job. Before any start it
checks both limits, so a crash between recording a failure and parking cannot add attempts.
A retry is a new runner for the same step number. After a time-limit exit, the retry or park
waits until the job is claimed again. That needs the old claim to expire, and other jobs may
run first, so the notice can be late.

The executor also parks at once, with a step_failure blocker, a notice and a closed job, a run
whose script does not exist or that makes 500 moves in one job without waiting or ending.

## commit_step(job_claim, run_snapshot, result)

One transaction, in this order:

1. Take the shared kill-switch lock. Refuse if the switch is active or unreadable.
2. Lock the run and job rows. Refuse if the claim token differs or the lease has expired.
3. Refuse if `state` or `step_seq` differ from the snapshot (for example, the owner stopped
   the run).
4. Validate the result and the move against the transition table. Leaving a waiting state
   (other than to park or stop) also needs the matching human decision as the latest
   non-void approval for that gate: approved to go forward, rejected to go back.
5. Write `step_result`, the attempt as succeeded, the run update, intended actions, any approval
   row and notices.
6. Append audit entries (anchor intent first, R7).

A refusal writes nothing from the result and records a rejection audit entry where possible.
If the audit append fails, the whole transaction fails. This is the only path by which a
worker changes a run. A move to `parked` also writes its blocker (data-model.md). A move to a
waiting, parked or final state closes the job in the same transaction. Host and owner
connections end a transaction left idle for 5 s.

A step that asks to park (blocker `step`) is consumed. The executor's own parks (rate_limit,
format_version, step_failure) and stops set `consumes_step` to false: no step result is saved
and the step number does not advance, so that step runs again after the run resumes. A move
to a waiting state must carry an approval request for its gate.

Owner commands use a separate `commit_owner` path: same transition check and audit, no job
claim, only for the owner database role, and allowed while the switch is active only for
stopping runs.

The dispatcher uses `commit_system`, only to record delivery outcomes, park a run for a
set-aside action or approval timeout, and record reminders. It takes the shared switch lock
and refuses while the switch is active, locks the run row, checks the action claim where one
applies, checks the transition, writes any blocker and appends audit. The outcome of a send already in flight when
the switch came on is dropped; `find` recovers it after clearing.

All three paths share one transition check and one audit append. No other code writes
`run.state`.

## Action handler

| Operation | Contract |
|---|---|
| `slot(action)` | Name the one outside object the action writes, within one run and work item; calls nothing outside. A handler whose actions must all be sent gives each its own |
| `find(action)` | Return the existing external object for this action, or none |
| `apply(action, existing)` | Create or update so the content is present exactly once |

- The dispatcher locks the slot, and cancels the action unsent if a newer one for the slot is
  not cancelled (research.md R5). An action with no usable slot replaces nothing.
- The dispatcher always calls `find` first and checks the switch just before `apply`, with
  the claim and the action's status.
- A send or failure that a stop overtook leaves the action cancelled and is audited.
- Comments carry a hidden marker built from run, work item and comment slot; a later action
  for the same slot updates that comment.
- Each call has a 10 s timeout. Backoff is 1, 2, 4, 8 s; the 5th failure sets the action aside.
- A set-aside `notice_comment` only marks the notice `failed`: no new notice, no parking.
- Every handler must pass the shared replay test: run twice, one effect (FR-009).

## Fake tracker

A separate local HTTP process that stores to disk, so it survives worker kills. It can be
told to be down, to be slow, or to apply a write and then drop the reply.

## Model gateway

`call(token, prompt_version, messages, max_output_tokens) -> response`

Runs in the executor. The role and run come from the token record, never from the caller.
In order: check switch, token (not revoked or expired) and job claim; resolve the pinned
model; reserve worst-case cost (R8); call the provider once; settle; record span and audit.

| Failure | Behavior |
|---|---|
| Would exceed run or monthly cap | No call; run stopped with that reason (FR-019) |
| Rate limited | Retry the same model, 5 attempts with 1, 2, 4, 8 s waits (configurable); check switch and claim before each; each attempt reserves, and one the provider rejects as throttled settles at zero |
| Still limited after the last attempt | Park the run with a rate_limit blocker and notify; `run resume` continues it |
| Fallback | Only to a configured, benchmarked model; the list is empty in 001 |
| Unknown price or model | Refused |
| Real provider model without both recorded checks (FR-027) | Refused; only the live test may override (R8) |

What each refusal does to the run is in "Step failures".

## Environment manager

`create(run) -> handle`, `destroy(handle)`, `destroy_all()`. `destroy_all` is safe to repeat.
`create` registers the handle locally before the environment may run anything. `destroy_all`
reads the local registry only, so it works with the database down; the table is updated
afterwards when possible.
It stands for 004's execution environment, not the step runner. 001 uses a stand-in
subprocess group; 004 replaces it with containers.

## Credentials

Provider and tracker credentials are read by host processes only and held in a wrapper that
prints as redacted. Each command loads only its own role's settings file. A step runner
receives a short-lived gateway token and no credential.
