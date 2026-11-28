# Feature Specification: Flag-Guarded Autonomy (Stage 2)

**Feature Branch**: `006-flagged-autonomy`
**Created**: 2026-11-27
**Status**: Draft
**Input**: Automatic merge and staged release of narrow changes to a toy service, with rollback.
**Depends on**: 005 exit gate

## User Scenarios & Testing *(mandatory)*

### User Story 1 - A bad release undoes itself (Priority: P1)

**Why this priority**: rollback must work before anything merges automatically.
**Independent Test**: release a hand-made faulty change behind a flag under generated traffic.

**Acceptance Scenarios**:

1. **Given** a flagged change that raises errors, **When** exposure begins, **Then** the flag is
   turned off, recovery is verified and the owner is told.
2. **Given** too little traffic, **When** the wait limit passes, **Then** release holds for the
   owner.

### User Story 2 - Only eligible changes merge automatically (Priority: P1)

**Acceptance Scenarios**:

1. **Given** a change with a data migration, **When** eligibility runs, **Then** automatic merge
   is refused and the reason shown.
2. **Given** an eligible change, **When** all gates pass, **Then** it merges and starts release
   with the feature off.

### Edge Cases

- Health data is missing or stale: hold; never treat as healthy.
- Turning the flag off fails: retry, then alert the owner at once.
- Health does not recover after rollback: alert the owner; stop further automatic merges.
- Two releases for one service: the second waits.
- The kill switch is activated mid-release: affected flags are turned off.

## Requirements *(mandatory)*

### Functional Requirements

- **FR-001** [Build]: Automatic merge MUST be off until the owner enables it per service in a
  recorded decision. Production also requires compliance sign-off; until then, a named human
  approves every merge. *Check*: default refuses.
- **FR-002** [Build]: A change is eligible only if all hold: Low tier after rescore; behavior
  change behind a flag defaulting to off; no migration, stored-data, backfill, external message
  or dependency change; service has a named responder; all 004 and 005 checks pass; FR-005 passes.
  *Check*: one refusal fixture per condition.
- **FR-003** [Build]: With the flag off, behavior MUST match the starting version on existing
  tests. *Check*: tests run with flag off and on.
- **FR-004** [Build]: For an eligible change, the merge policy replaces only the human approval
  rule of 004/FR-017 with a recorded policy approval naming version, fingerprint and the owner's
  enabling decision. All other rules remain. *Check*: any other failure still refuses.
- **FR-005** [Simplify]: Mutation testing MUST run on changed lines, and every introduced fault
  MUST be caught by a test. Gap: production selects critical logic with tuned thresholds.
  *Check*: a weak test fixture makes the change ineligible.
- **FR-006** [Build]: No release starts during a declared freeze window. *Check*: simulated clock.
- **FR-007** [Simplify]: Release targets a local toy service with a local flag store and generated
  traffic. Gap: no real deployment platform. *Check*: one end-to-end release.
- **FR-008** [Build]: Exposure MUST go 5%, then 50%, then 100%, each lasting at least 10 minutes
  and 200 requests on the new path. *Check*: no early advance.
- **FR-009** [Build]: Compare new path with old path over the same period. Roll back if the error
  rate is more than 1 percentage point higher, or 95th-percentile response time more than 20%
  higher, once the new path has at least 50 requests. *Check*: boundary fixtures.
- **FR-010** [Build]: If the minimum sample is not reached within 60 minutes, hold for the owner.
  *Check*: low-traffic fixture.
- **FR-011** [Build]: Release decisions MUST be made by fixed rules with no model involvement.
  *Check*: no model call occurs in release.
- **FR-012** [Build]: Rollback MUST turn the flag off within 60 s of the failing evaluation, which
  runs at least every 30 s. *Check*: timed drill.
- **FR-013** [Build]: Recovery means both measures return within thresholds within 10 minutes;
  otherwise alert the named responder. *Check*: both paths.
- **FR-014** [Build]: Flag and release actions MUST check current state first (001/FR-009).
  *Check*: replay changes nothing.
- **FR-015** [Build]: When the kill switch activates, one fixed host routine MUST turn off flags
  of in-progress releases, using only that permission, within the 30 s limit. *Check*: drill.
- **FR-016** [Build]: After a rollback, automatic merge for that service is disabled until the
  owner re-enables it. *Check*: next change waits for approval.
- **FR-017** [Build]: The owner MUST review monthly 5 automatic merges, or all if fewer, and
  record agreement with each tier; disagreement disables automatic merge. *Check*: record exists.
- **FR-018** [Study]: Merge queue, real flag service, deployment platform, on-call rota,
  compliance sign-off and 200 or more benchmark tasks. *Check*: written adoption checklist.

### Key Entities

- **Eligibility decision**: version, each condition, outcome.
- **Release**: change, flag, stage, traffic counts, measures, status.
- **Rollback record**: trigger values, flag action time, recovery result, alerts.
- **Enabling decision**: service, owner, time, revocation.

## Success Criteria *(mandatory)*

- **SC-001**: In 5 faulty releases (2 error, 2 slowness, 1 below sample size), all errors and
  slowness roll back and the low-traffic case holds.
- **SC-002**: In 5 healthy releases, 0 rollbacks and all reach 100%.
- **SC-003**: 100% of ineligible fixtures are refused automatic merge.
- **SC-004**: Every rollback turns the flag off within 60 s.

## Exit Gate (to feature 007)

SC-001 to SC-004 pass. Production value for entry into this stage: 200 or more tasks, false
accepts below human baseline, cost below a human fix, compliance and on-call sign-off.

**Break it**: release a fault that the health measures cannot see, such as wrong results with a
success response. Record why it passed and what check would catch it.

## Assumptions

- Thresholds suit the toy service only and are configurable.
- Health comparisons on small samples are noisy; false rollbacks are acceptable, false promotion
  is not.
