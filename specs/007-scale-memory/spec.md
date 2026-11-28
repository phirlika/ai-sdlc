# Feature Specification: Scale and Memory (Phase 3, study outline)

**Feature Branch**: `007-scale-memory`
**Created**: 2026-11-27
**Status**: Draft (study only; no implementation is planned)
**Input**: Larger work, longer-term memory and wider evidence, admitted only on measured value.
**Depends on**: 006 exit gate

## User Scenarios & Testing *(mandatory)*

### User Story 1 - Decide whether an addition earns its place (Priority: P1)

The owner proposes a memory tier or capability and gets an evidence-based admit or reject
decision.

**Why this priority**: it prevents complexity without proof.
**Independent Test**: write the experiment for one proposal and review it against FR-001.

**Acceptance Scenarios**:

1. **Given** a proposal, **When** its study document is complete, **Then** it names the baseline,
   measure, threshold, cost and main new risk.

### Edge Cases

- A gain smaller than benchmark noise: reject.
- A gain with any regression or attack failure: reject.
- Stored knowledge that no longer matches the code: it must be unusable, not merely old.

## Requirements *(mandatory)*

### Functional Requirements

- **FR-001** [Study]: An addition is admitted only if, compared on and off over the same tasks, it
  raises accepted fixes by at least 5 percentage points or lowers cost per accepted fix by at
  least 15%, with no regression and a 100% red-team pass. *Check*: experiment template.
- **FR-002** [Study]: Stored facts about code MUST be tied to named symbols and become invalid
  when related callers, callees or settings change; unused facts expire. *Check*: worked example.
- **FR-003** [Study]: Fact validity MUST follow version ancestry, not dates, so that release
  branches and copied fixes resolve correctly. *Check*: branch diagram with expected answers.
- **FR-004** [Study]: Past-run memory MUST exclude anything created after a benchmark task.
  *Check*: leak test design.
- **FR-005** [Study]: Retrieval is measured by how many files and symbols actually changed in
  merged fixes it returns; the size of the repository overview is tuned from results.
  *Check*: metric definition.
- **FR-006** [Study]: Stored memory is untrusted input and can carry injections.
  *Check*: attack cases for poisoned memory.
- **FR-007** [Study]: Large features are split into ordered, dependent work items, interfaces
  first, each with its own tests and approval. *Check*: one worked decomposition.
- **FR-008** [Study]: Automated repository onboarding proposes the 004/FR-022 checklist; a human
  approves every item. *Check*: proposal format.
- **FR-009** [Study]: Read-only data store inspection, failed-message queues and flag history are
  admitted only after redaction is proven. *Check*: redaction acceptance test design.
- **FR-010** [Study]: Scaling adds workers only when measured queue delay requires it.
  *Check*: stated delay threshold and method.
- **FR-011** [Study]: Running two candidate solutions and keeping the better one is admitted only
  under FR-001. *Check*: cost comparison design.

### Key Entities

- **Proposal**: capability, hypothesis, measure, threshold, risk, decision.
- **Stored fact**: statement, symbols, source version, validity, last use.

## Success Criteria *(mandatory)*

- **SC-001**: Each of FR-002 to FR-011 has a study note of one page or less.
- **SC-002**: At least one complete experiment design meets FR-001.
- **SC-003**: Every note names what would cause rejection.

## Exit Gate

None. This feature closes the learning track with the study notes.

**Break it** (thought exercise): plant a false stored fact and trace which controls from 001 to
006 would still stop a bad change.

## Assumptions

- With 30 tasks, a 5-point gain is under 2 tasks and is weak evidence; a real experiment needs a
  larger benchmark and repeated runs.
- Converting any item here to Build requires a new numbered feature.
