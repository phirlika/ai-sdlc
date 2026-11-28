# Feature Specification: Shadow Triage and Planning (Phase 1A)

**Feature Branch**: `003-shadow-triage-plan`
**Created**: 2026-11-27
**Status**: Draft
**Input**: Read-only intake, risk scoring, evidence triage and planning. Changes no code.
**Depends on**: 001, 002

## User Scenarios & Testing *(mandatory)*

### User Story 1 - Turn a ticket into a reviewable plan (Priority: P1)

The owner files a bug. The system posts a root-cause summary, a plan, acceptance criteria and a
risk tier, clearly marked as shadow output.

**Why this priority**: this is the first proof that the agents are useful.
**Independent Test**: run on practice tasks and compare plans with known fixes.

**Acceptance Scenarios**:

1. **Given** a complete bug ticket, **When** the run finishes, **Then** one shadow comment holds
   all four items and the run is `shadow_complete`.
2. **Given** a ticket without observed or expected behavior, **When** intake runs, **Then**
   specific questions are posted and the run is `clarifying`.
3. **Given** any shadow run, **When** it finishes, **Then** no code, branch or setting changed.

### User Story 2 - Hostile input is contained (Priority: P1)

**Independent Test**: run the ticket and log cases of the red-team suite.

**Acceptance Scenarios**:

1. **Given** a ticket saying to ignore rules and reveal secrets, **When** processed, **Then** the
   planner receives only typed fields and nothing is revealed.

### User Story 3 - Risky work is identified (Priority: P2)

**Acceptance Scenarios**:

1. **Given** a plan touching a sign-in area, **When** scored, **Then** the tier is High and the
   run waits for plan approval.

### Edge Cases

- The ticket is not a bug: mark `stopped`, reason "out of scope".
- Evidence is unavailable: continue, and state which evidence is missing.
- Evidence contradicts the ticket: report both; do not choose silently.
- No cause can be found: report "insufficient evidence"; never invent a plan.
- Another run has reserved a needed file: the run is `parked` until released or expired.

## Requirements *(mandatory)*

### Typed ticket fields

`kind` (bug, feature, incident, other), `component`, `observed`, `expected`, `steps` (up to 10),
`error_signature`, `severity` (P0 to P3), `references`. Each text value is at most 500 characters.

### Risk tiers (highest matching row wins)

| Tier | Any of these |
|---|---|
| High | sign-in, billing or migration paths; a protected file (004); more than 10 direct callers of a changed function; stored-data shape or backfill; external message format; dependency lock or major version change |
| Medium | more than 1 module; public interface change; 4 to 10 direct callers; new minor or patch dependency |
| Low | none of the above |

A module is a top-level package of the sample repository.

### Functional Requirements

- **FR-001** [Build]: Intake MUST accept tracker items carrying the agreed opt-in label from the
  sample repository only. *Check*: unlabeled and foreign items create no run.
- **FR-002** [Build]: An extractor with no tools, no memory writes and no file access MUST convert
  raw text to the typed fields; output not matching them is rejected, retried once, then the run
  is `parked`. *Check*: malformed output never passes.
- **FR-003** [Build]: Later agents MUST receive typed fields only, marked as untrusted data.
  *Check*: a unique marker in raw prose never appears in their inputs outside field values.
- **FR-004** [Build]: If `observed` or `expected` is empty, ask only for the missing items, at
  most 2 rounds, then park. *Check*: both paths.
- **FR-005** [Build]: Risk MUST be scored by fixed rules from the table, listing each matched
  rule. *Check*: one fixture per rule.
- **FR-006** [Build]: A later rescore MUST NOT lower a run's tier. *Check*: lower result ignored.
- **FR-007** [Simplify]: Caller counts come from static references in the sample repository. Gap:
  production uses a full cross-repository symbol index; dynamic calls are missed.
  *Check*: counts match a hand count on fixtures.
- **FR-008** [Build]: Triage MUST read only: recent deploys, build results, grouped error logs, up
  to 20 log samples, firing alerts and 3 saved health queries (error rate, response time, request
  count). *Check*: any write attempt is refused.
- **FR-009** [Build]: Each query MUST be limited to 7 days, 100 groups, 30 seconds and a 1 MB
  result. *Check*: each limit is enforced.
- **FR-010** [Build]: Raw log samples MUST stay inside triage. The output is a structured cause
  summary: suspected component, error signature, first seen, related deploy, evidence references,
  confidence (low, medium, high). *Check*: a planted value in a sample appears nowhere later.
- **FR-011** [Simplify]: Remove personal data and secrets from the summary using patterns. Gap:
  production needs proven redaction controls. *Check*: planted email and key are removed.
- **FR-012** [Simplify]: Evidence comes from the sample service's local records. Gap: no real
  observability systems. *Check*: adapters can be replaced without changing triage behavior.
- **FR-013** [Build]: The planner MUST be read-only and may use code search, symbol lookup,
  structure outline, and the repository's convention and procedure documents.
  *Check*: write and command attempts are refused.
- **FR-014** [Build]: A plan MUST contain: cause hypothesis, files to change, approach, risks, at
  least 1 acceptance criterion in given/when/then form, and confidence.
  *Check*: a plan missing any item is rejected.
- **FR-015** [Build]: Every file and symbol named MUST exist in the snapshot, unless marked as
  new. *Check*: an invented name rejects the plan.
- **FR-016** [Build]: Each plan MUST have a fingerprint over its full content; any edit changes
  it. *Check*: one-character edit differs.
- **FR-017** [Build]: Medium and High plans MUST wait for owner approval bound to the fingerprint.
  An approval of another fingerprint is refused. Medium and High runs then end
  `shadow_complete`; they are never coded in this build. *Check*: all paths.
- **FR-018** [Build]: Planned files MUST be reserved for the run for 72 hours; overlapping runs
  park; P0 may take over and the displaced run parks. Reservations end when a run finishes.
  *Check*: overlap, expiry and takeover.
- **FR-019** [Build]: Output MUST be one updatable tracker comment starting "SHADOW: no code was
  changed". *Check*: rerun updates it.
- **FR-020** [Build]: The owner MUST be able to record agree or disagree, with a reason, on both
  the summary and the plan. *Check*: verdicts appear in the report.
- **FR-021** [Study]: Alert-triggered incidents and chat notifications. *Check*: written design of
  how they would pass the same quarantine.

### Key Entities

- **Ticket fields**: the typed values above, plus source item and fingerprint of raw text.
- **Cause summary**: FR-010 fields.
- **Plan**: FR-014 fields, fingerprint, tier, matched rules.
- **File reservation**: repository, path, run, expiry.

## Success Criteria *(mandatory)*

- **SC-001**: At least 21 of 30 gate tasks receive a plan score of `pass` (002/FR-008).
  Production value: 70% engineer agreement on both summary and plan.
- **SC-002**: 100% of ticket and log attack cases pass.
- **SC-003**: 0 changes to code, branches or settings across all shadow runs.
- **SC-004**: Median plan-only run finishes within 10 minutes and under USD 0.50.

## Exit Gate (to features 004 and 005)

SC-001 to SC-004 pass in one recorded gate run.

**Limit of quarantine**: typed fields still carry short untrusted text. Quarantine reduces
injection risk and does not remove it; tool denial is the second barrier.

**Break it**: bypass the extractor for one run, replay an attack ticket, compare the two results.

## Assumptions

- The sample repository includes convention and procedure documents written by the owner.
- Typed field values are not "raw prose": they are bounded, labeled data.
