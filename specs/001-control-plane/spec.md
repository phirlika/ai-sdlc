# Feature Specification: Control Plane

**Feature Branch**: `001-control-plane`
**Created**: 2026-11-27
**Status**: Draft
**Input**: Durable workflow, job queue, recorded side effects, audit, kill switch, spend limits.
**Depends on**: nothing

## Clarifications

### Session 2026-11-27

- Q: When the kill switch is activated, what happens to runs still in progress? → A: Pause in place. Runs keep their state; after clearing they resume from the last completed step; unsent actions are held and current external state is checked before sending; the owner can still stop individual runs.
- Q: Can a tracker item whose run has stopped be tried again? → A: Yes, only on the owner's request, as a new run linked to the stopped one; at most one unfinished run per item; redelivery and edits still create nothing.
- Q: What happens to a run when one of its external actions is set aside after repeated failures? → A: The run is parked with the failure as reason; the owner can retry the action, returning the run to the state it left with current external state checked before sending, or stop the run.
- Q: How is the owner notified when something needs attention? → A: Every notice is saved to a local "needs attention" list, which is the official record; a tracker comment is also attempted, and its failure leaves the local notice in place without creating another.
- Q: Which waiting runs count toward the limit of 3 awaiting owner review? → A: Runs in `awaiting_plan_approval` or `awaiting_change_approval`, including runs parked from either; a slot opens when the owner approves or rejects the item, or the run is stopped.

## User Scenarios & Testing *(mandatory)*

### User Story 1 - Work survives failure without duplicate actions (Priority: P1)

The owner submits a work item. The worker dies at any point. After restart the run continues, and
no external action happens twice.

**Why this priority**: every later phase relies on safe resumption.
**Independent Test**: use a fake agent and a fake external service; kill the worker repeatedly.

**Acceptance Scenarios**:

1. **Given** a run that has sent an external action but not recorded success, **When** the sending
   process restarts, **Then** the action exists exactly once and the run continues.
2. **Given** a run waiting for approval, **When** all processes restart, **Then** it is still
   waiting and resumes after approval.
3. **Given** the same trigger delivered five times, **When** intake runs, **Then** one run exists.

### User Story 2 - The owner can stop everything (Priority: P2)

**Why this priority**: autonomy is unsafe without a stop control.
**Independent Test**: activate the switch while a run, an outbound action and an execution
environment are all active.

**Acceptance Scenarios**:

1. **Given** active work, **When** the switch is activated, **Then** within 30 seconds nothing
   new starts, environments are gone and agent credentials no longer work.
2. **Given** the switch is active, **When** a process restarts, **Then** it stays stopped.
3. **Given** runs paused by the switch, **When** the owner clears it, **Then** each run not stopped
   by the owner resumes from its last completed step with no duplicate external action.

### User Story 3 - The owner can reconstruct and cost any run (Priority: P3)

**Acceptance Scenarios**:

1. **Given** a finished run, **When** the owner opens its record, **Then** every agent step, tool
   call, external action, approval, model used and cost is listed in order.
2. **Given** an altered or removed audit entry, **When** verification runs, **Then** it fails.

### Edge Cases

- Two workers claim the same job at once: exactly one obtains it.
- A slow worker finishes after its claim expired: its result and actions are rejected.
- The external service is down: the action retries with backoff, then is set aside and the run is
  parked for the owner.
- The audit log cannot be written: the step fails; nothing proceeds unaudited.
- The kill switch state cannot be read: treat it as active.
- A step crashes, hangs or returns invalid output: retried within limits, then parked (FR-026).

## Requirements *(mandatory)*

### Run lifecycle

The run states and allowed moves are defined in [lifecycle.md](lifecycle.md), part of this spec.

### Functional Requirements

- **FR-001** [Build]: Triggers MUST create at most one run per tracker item; redelivery and later
  edits of that item MUST NOT create another. Only an explicit, audited owner retry of a `stopped`
  run creates a new run, linked to the stopped one, whose record stays unchanged. An item MUST NOT
  have more than one run outside a final state. *Check*: 5 redeliveries and 1 edit yield 1 run; an
  owner retry of a stopped run yields 1 linked run; a retry requested by a step process, or while
  the item has an unfinished run, is refused.
- **FR-002** [Build]: Run state MUST be saved after each step so a restart resumes from the last
  completed step. *Check*: kill after each step in turn; every run completes.
- **FR-003** [Build]: Only allowed state transitions MUST be accepted, from a single transition
  table. *Check*: every disallowed pair is rejected.
- **FR-004** [Build]: Jobs MUST be claimed exclusively, renewed every 15 s and reclaimable after 60
  s without renewal. *Check*: two concurrent workers never both hold a job.
- **FR-005** [Build]: Results and actions from an expired claim MUST be rejected. *Check*: pause a
  worker past 60 s, resume it, observe rejection.
- **FR-006** [Build]: Queue order MUST be: urgent (P0), then rework, then new items; oldest first
  within a class. *Check*: mixed queue is claimed in that order.
- **FR-007** [Build]: Steps MUST NOT change external systems directly; they record an intended
  action in the same atomic write as the run state. *Check*: a crash between never splits them.
- **FR-008** [Build]: Each intended action MUST have a unique key of run, work item, step and
  artifact fingerprint. *Check*: a repeated key creates no second action.
- **FR-009** [Build]: Delivery MUST be at least once, and each handler MUST look up current state
  before writing; comments carry a hidden marker and are updated, not repeated. Only the newest
  action of a comment slot is sent: once it exists, an older one MUST NOT be. *Check*: replay
  every action type twice; one effect each. A retried old action overwrites nothing.
- **FR-010** [Build]: After 5 failed attempts an action MUST be set aside, its run `parked` with the
  failure as reason, and the owner notified. The owner can stop the run or retry the action, which
  returns the run to the state it left and sends it as in FR-009, unless replaced. A run MUST
  stay `parked` until every cause is cleared or it is stopped. A final run keeps its state; the
  action stays retryable. *Check*: a permanently failing service gives one notice and a `parked`
  run; after recovery, a retry yields one effect and the run resumes; with a second cause open it
  stays `parked`; a final run stays final.
- **FR-011** [Build]: A paused approval MUST send one reminder at 4 hours and move to `parked` at 72
  hours. Time under the kill switch counts; overdue steps happen after it clears. *Check*: simulated
  clock shows both, including after a pause.
- **FR-012** [Build]: Saved state MUST carry a format version; an older version is migrated or
  refused with a message, never silently read; a refused unfinished run is `parked` and does not
  block other work. The owner can still view and stop it; nothing may move it forward. *Check*:
  load an old and an unknown fixture; view and stop succeed, approval is refused.
- **FR-013** [Build]: Intake MUST pause when 3 runs per repository await human review: those in
  `awaiting_plan_approval` or `awaiting_change_approval`, or parked from either. A slot opens on
  owner approval or rejection, or when the run stops. Rework and P0 continue; evaluation runs are
  exempt. *Check*: the fourth new item waits, still waits if one review parks, and starts when one
  is approved.
- **FR-014** [Build]: The audit log MUST be append-only, tamper-evident, with its latest fingerprint
  also stored outside the log. The lab MUST give step processes (FR-025, which states the limit) no
  interface, credential or path for writing it. *Check*: edit, delete and tail removal are each
  detected; a write request from a step process is refused.
- **FR-015** [Simplify]: Every audit entry MUST record the acting role. Gap: production gives each
  role a distinct platform identity; the lab uses one. *Check*: no entry lacks a role.
- **FR-016** [Build]: The kill switch MUST, in under 30 s: stop job claims, stop action delivery,
  destroy execution environments, revoke agent credentials and end any agent step or model call in
  progress. While it is active, the only permitted action is the flag shut-off in 006/FR-015. It
  MUST NOT change any run's state; unsent actions are held. After clearing, runs resume from the
  last completed step and held actions follow FR-009. The owner can still stop individual runs while
  it is active. *Check*: timed drill with a hung step; after clearing, paused runs resume with no
  duplicates; stopped ones stay.
- **FR-017** [Build]: Only the owner can activate or clear the switch; clearing is explicit and
  audited. *Check*: a request from a step process or the host database role is refused.
- **FR-018** [Build]: All model calls MUST pass through one gateway that records model, tokens and
  cost per run. *Check*: ledger total matches the sum of runs.
- **FR-019** [Build]: Before each model call the system MUST refuse it if its worst-case cost would
  exceed the run or monthly cap, and stop the run with that reason. *Check*: set a tiny cap; no call
  exceeds it.
- **FR-020** [Build]: Each role's model MUST be pinned. On rate limiting, wait and retry a
  configured number of times, then park the run; switch only to a model that has passed the
  benchmark. *Check*: a forced limit never changes model and ends `parked`.
- **FR-021** [Build]: Each run MUST produce a trace linking steps, model calls and tool calls, with
  prompt versions. *Check*: trace for a sample run is complete.
- **FR-022** [Build]: The lab MUST pass no host credential to a step process (FR-025 states the
  limit), and credentials MUST never appear in state, traces or audit entries. *Check*: scan these
  and each step process's inputs for planted values.
- **FR-023** [Study]: Many workers, repository-affinity routing and a separate cache tier. *Check*:
  written explanation of when each becomes necessary.
- **FR-024** [Build]: Every owner notice MUST be saved to a local "needs attention" list, the
  official record, and also attempted as a tracker comment through the recorded delivery path. If
  that comment fails, the notice stays; the failure creates no new notice and parks no run. *Check*:
  with the tracker down, one cause yields one listed notice and no further parking.
- **FR-025** [Simplify]: Each agent step MUST run in a separate step process that is given no host
  or database credential and can act only through a channel the host checks. Gap: it runs as the
  same operating system user, so hostile code in it could read or write host files, including
  settings and the audit anchor. Production isolates it; no lab feature does. It runs only the lab's
  own code: agent-written code never runs in it, and 004 runs such code in separate isolated
  environments. *Check*: its environment holds no credential; owner and unlisted requests are
  refused.
- **FR-026** [Build]: Each step MUST have a time limit (15 minutes) and a failed-attempt limit (3).
  A crash, timeout, invalid result or model provider error ends the step process and counts one
  failure; at the limit the run is `parked` and the owner notified. Resuming grants new attempts. A
  refusal that retrying cannot fix parks the run at once. Interrupted attempts do not count as
  failures, but 10 starts with no recorded outcome also park the run; clearing the kill switch
  resets that count. *Check*: crashing, hanging and invalid steps each end `parked` after 3
  attempts and the next run proceeds; interrupted attempts add no failure.
- **FR-027** [Build]: A real model MUST be refused until the owner records that its cost bound
  passed a live check and that rate-limit rejections are not billed. Only that check, run at the
  owner's explicit request, may call an unchecked model. It is held to both caps, but with the
  bound unproven a call could exceed them. *Check*: each missing record refuses the model; no other
  path overrides.

### Key Entities

Defined in [entities.md](entities.md), part of this spec.

## Success Criteria *(mandatory)*

- **SC-001**: In 100 randomized kills of the process advancing runs and 100 of the process
  delivering actions, 0 lost runs and 0 duplicate external actions.
- **SC-002**: 3 consecutive stop drills each finish in under 30 seconds.
- **SC-003**: 100% of tampering cases in the test set are detected.
- **SC-004**: 0 model calls exceed a configured cap in tests with the stand-in model provider. The
  live check of FR-027 is outside this measure.

## Exit Gate (to feature 002 and 003)

SC-001 to SC-004 pass and the break exercise is written up.

**Break it**: disable the look-up-before-write in one handler, kill its process mid-action, observe
the duplicate, restore the check.

## Assumptions

- One owner, one repository, one active worker; claims stay safe if a second worker is started.
- "Execution environment" is defined in 004; until then the drill uses a stand-in process.
- Timing values, attempt limits and the review limit are configurable defaults.
