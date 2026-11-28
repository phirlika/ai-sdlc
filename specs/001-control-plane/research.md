# Research: Control Plane

Date: 2026-11-27. "[call]" marks a decision made by Claude, open to change.

## R1. Source of truth: app tables, not the LangGraph checkpoint [call]

**Decision**: Run state lives in our own tables. Each step ends in one `commit_step`
transaction (contracts/ports.md). The LangGraph checkpoint is only a resumable working memory,
and the graph chooses the next node from the run row, never from checkpoint position.

**Rationale**: The checkpointer saves in its own writes, so it cannot meet FR-007 (state and
intended action in one atomic write) or FR-005 (reject an expired claim). Nodes can run again
after a failure ([checkpointers](https://docs.langchain.com/oss/python/langgraph/checkpointers)).
A node first looks for a committed result for its step number and reuses it. A stale or lost
checkpoint can then waste work but cannot change a run.

**Rejected**: subclassing the Postgres saver to join our transaction (depends on its
internals); checkpoint as truth with a reconciler (two truths); plain Python with no LangGraph
(conflicts with the design; later agent features use it).

**Cost**: LangGraph adds little in 001. Its value starts with the agents in 003 and 005.

## R2. Waiting for approval: end the graph, no `interrupt()` [call]

**Decision**: At a waiting or final state the graph ends and the job completes. An approval
enqueues a new job on the same thread.

**Rationale**: With `interrupt()` the whole node reruns on resume and interrupts are matched by
position ([interrupts](https://docs.langchain.com/oss/python/langgraph/interrupts)). The
approval must be read from our tables anyway, so a resume value adds nothing.

## R3. Checkpointer settings

`durability="sync"`, `thread_id` = run id, connections with `autocommit=True` and
`row_factory=dict_row`, and `LANGGRAPH_STRICT_MSGPACK=true`, because loading a tampered
checkpoint can otherwise execute code
([package notes](https://pypi.org/project/langgraph-checkpoint-postgres/)).
Checkpoint state holds ids and a `format_version` only.

## R4. Job queue

**Decision**: A Postgres table claimed with `FOR UPDATE SKIP LOCKED`. Each claim takes a new
number from a sequence (the claim token). Lease expiry uses the database clock. One job means
"advance this run until it waits or ends"; every step inside it is committed separately.

**Rationale**: With one worker, a run reaches review before the next one starts, so the
three-awaiting-review limit (FR-013) takes effect during intake. A job per step would start
every new item first.

**Rejected**: Redis or a queue library (second store, no atomic write with run state).

## R5. External actions and the duplicate window

**Decision**: An outbox table and a separate dispatcher process. A delivery holds a session
advisory lock on the action's slot, the one outside object it writes, such as one comment. The
handler reads current state, then writes only if needed.

**One slot** [call]: newest wins. An action is never sent once a newer one for its slot exists
and is not cancelled; when next picked up it is cancelled, and a failure then does not count.
"At least once" and retry (FR-009, FR-010) apply to the newest action. **Rejected**: skipping
only what a newer delivered action replaced. A set-aside send may have landed, if its last
reply was lost. **Cost**: if the newest keeps failing, no older text is sent in its place.

**Residual risk**: Read-then-write is not atomic against an outside service. The lock stops a
second live dispatcher. If a dispatcher is frozen after its read, loses its database
connection and wakes later, it can still send. `kill on` force-kills registered dispatchers,
but without a kill no local design closes this unless the service accepts an idempotency key.
Each send has a 10 s timeout.

## R6. Kill switch

**Decision**: Two latches, a local file and a database row. The switch is active if either is
set or either cannot be read. `commit_step` takes a shared advisory lock and reads the switch;
activation takes the exclusive lock. After activation returns, no step can commit.

**Rationale**: The file works when the database is down. Advisory locks are used because
`SELECT ... FOR SHARE` needs update rights, which the host role must not have on the switch.

**Order**: set file, force-kill registered processes, set row, revoke agent tokens, destroy
environments, audit. Killing first releases any shared lock a frozen process holds. Database
calls have lock and statement time limits, and host transactions idle for 5 s are ended.
Stopping never waits for the audit write. If it fails, clearing is refused until the entry is
written.

## R7. Tamper-evident audit log

**Decision**: One table, SHA-256 chain over canonical JSON, appended under an advisory lock.
The host role can only insert and select. The outside copy is an anchor file: write and sync
`intent(seq, hash)` before commit, then `confirm(seq)` after. At startup, an unconfirmed intent
is confirmed if the entry exists, otherwise marked aborted. Recovery takes the audit lock first,
so it cannot judge another process's write that is still in progress.

**Residual risk**: Removing an entry committed but not yet confirmed looks like an abort.
Someone controlling both the database admin account and the file can rewrite both.
Production would sign anchors and store them on a separate system.

## R8. Model gateway and spend

**Decision**: One gateway with a provider interface: a scripted fake (all tests) and an AWS
Bedrock adapter (design choice) with automatic retries off, so every attempt is reserved.
Before a call it locks the run and month totals and reserves the worst case:
`input bound x highest input price + max output tokens x output price`. It settles to actual
usage afterwards. An unsettled reservation stays counted. Months are UTC.

**Assumption to verify**: input tokens are no more than the request's UTF-8 byte count plus a
configured overhead. At every settlement the gateway compares actual usage with the bound. If
usage is higher, it records an error and refuses further calls to that model. The opt-in live
test checks the assumption against the real provider. A model with no configured price is
refused. Model ids and prices are config, not chosen in 001.

**Gate** (FR-027): the gateway refuses a real provider model unless its config records both
`bound_checked_on` (date the live test passed) and `throttle_billing_confirmed_on` (date the
owner confirmed with the provider that throttled calls are not billed), both set by the owner.
The live test alone overrides this, within the caps. Its own calls are where the bound is not
yet proven. A pass shows the bound held for the tested requests, not for every request.

**Rate limits** [call]: attempts are bounded, then the run is parked (FR-020). An attempt the
provider rejects as throttled settles at zero, so retries alone cannot use up a cap. FR-027
requires confirming that such rejections are not billed. Any other failed call stays counted at
its reservation.

## R9. Tracing

**Decision**: Spans are written to a local table, which satisfies FR-021 and is what tests
read. A Langfuse exporter (design choice) is optional and off by default.

**Rule**: under constitution 1.1.0 VI, telemetry kept on this host is internal logging, so
export to a local Langfuse does not use the outbox. 001 allows only a local instance and
refuses any other address; sending to another host would require the delivery path and is not
built. Export stops while the kill switch is active.

## R10. Stack

| Item | Choice | Version seen on PyPI 2026-11-27 |
|---|---|---|
| Python | 3.13, managed by uv | 3.13.15 installed locally |
| Workflow | langgraph, langgraph-checkpoint-postgres | 1.2.24, 3.2.1 |
| Database | PostgreSQL 16 in Docker (`postgres:16-alpine`) | no 17 feature is needed |
| Driver | psycopg 3, psycopg-pool; plain SQL, no ORM | 3.3.9, 3.3.3 |
| Model SDK | boto3 | a release at least two weeks old |
| Tracing | langfuse (optional extra) | 5.2.0 |
| Tests, lint | pytest, ruff | 9.2.0, 0.17.6 |

Exact versions are fixed in `uv.lock`; every package must be at least two weeks old when locked. The default `python3` here is 3.15.0, so the project
pins 3.13 rather than rely on library support for 3.15 [call]. CLI and the fake tracker use
the standard library. Plain SQL keeps locks and grants visible.

## R11. Choices that fill gaps in the spec [call]

- **Stopping a run** cancels its unsent actions, except notice comments, so a stopped run
  cannot later publish. Actions set aside after a run is final stay retryable.
- **"Rework"** in queue order means any later job of a run that has already started.
- **Review limit** gates only a run's first job. P0 and evaluation runs are not gated.
- **Failed attempts** count only recorded failures, not a dispatcher crash.
- **Approving a timed-out run** clears that blocker; if it was the last, the run leaves
  `parked` and the approval is applied in the same step.

## R12. FR-023 [Study]: when scaling parts become necessary

- **More workers**: when queue wait regularly exceeds run time, or one long run blocks P0
  work. Claims and fencing already allow it; the review limit would need a reservation so
  parallel intake cannot overshoot.
- **Repository-affinity routing**: with several repositories and large checkouts or indexes,
  when rebuilding them costs more than waiting for the worker that already has them.
- **Separate cache tier**: when repeated reads of indexes or summaries measurably load the
  database or delay steps. It must never hold run state, claims or the kill switch.

## R13. Agent steps in separate processes

**Decision** [call]: one new runner process per step, with no credentials, talking to the
executor over pipes. Supervisors, a process registry and a watchdog let the kill switch end
running steps and calls in flight (contracts/ports.md "Processes and supervision").

**Rationale**: constitution VI requires all agent activity to stop within 30 s. Code running
inside the worker cannot be reliably interrupted. Ending the process also drops a long model
call, so calls need no limit under 30 s. The provider may still bill a dropped call; its
reservation stays counted.

**Rejected**: threads with a cancel flag (a hung step ignores it); a separate OS user or a
sandbox for the runner (more setup; not planned in any lab feature).

**Gap**: same OS user, so no protection for host files (FR-025, labeled Simplify). **Cost**:
process start time per step, and more moving parts in 001.

## R14. Step limits and retries (FR-026)

**Decision** (owner-approved limits): 15 minutes per step, matching 004's environment limit,
and 3 failed attempts, then park. Attempts are rows written before the runner starts
(data-model.md "step_attempt").

**What counts** [call]: only recorded failures, as for delivery (R11), so executor kills and
kill-switch pauses cannot park a healthy run. A second limit of 10 starts with no recorded
outcome stops a step that keeps taking down its executor. `kill off` resets only that count.

**No retry** [call]: configuration refusals park at once, because repeating them cannot help.

**Rejected**: counting every start (random kills would park healthy runs); no second limit
(an endless crash loop would block the only worker).
