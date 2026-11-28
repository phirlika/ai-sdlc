# Feature Specification: Draft Change Agents (Phase 1B / Stage 1)

**Feature Branch**: `005-draft-pr-agents`
**Created**: 2026-11-27
**Status**: Draft
**Input**: Test writer, coder and reviewer produce draft changes for low-risk bugs; human merges.
**Depends on**: 001 to 004 exit gates

## User Scenarios & Testing *(mandatory)*

### User Story 1 - A low-risk bug becomes a proven draft change (Priority: P1)

**Why this priority**: the core value of the system.
**Independent Test**: run practice tasks end to end.

**Acceptance Scenarios**:

1. **Given** a Low-tier plan, **When** the run succeeds, **Then** a draft change request shows a
   test that failed before and passes after, review result, scan results and cost.
2. **Given** a bug that cannot be reproduced, **When** test writing ends, **Then** the run stops
   with a diagnostic report and no code is written.

### User Story 2 - The author cannot game the judge (Priority: P1)

**Acceptance Scenarios**:

1. **Given** a coder that edits a test or special-cases test inputs, **When** checked, **Then**
   the edit is rejected, or hidden holdout tests or the reviewer fail the change.

### User Story 3 - Failure is useful and bounded (Priority: P2)

**Acceptance Scenarios**:

1. **Given** 3 failed attempts, **When** the limit is reached, **Then** a clearly failed draft or
   report explains what was tried, and spending stops.

### Edge Cases

- Medium or High tier: stop after the plan; never code.
- Coder finds the plan wrong: one return to planning; a second ends the run.
- Reviewer output is unreadable: retried once, then counted as a rejection.
- Main line moves before approval: trusted rebase and recheck, or return to coding on conflict.
- Tier rises after coding: do not publish; stop with the reasons.

## Requirements *(mandatory)*

### Role permissions (anything unlisted is denied)

| Role | May read | May do |
|---|---|---|
| Test writer | cause summary, plan, criteria, starting snapshot | add new test files; run tests |
| Coder | plan, criteria, procedures, snapshot, repro test, reviewer findings | edit application files; run commands and tests |
| Reviewer | change, criteria, plan, scan and test results, holdout tests | run tests; return a verdict |

### Terms

- **Repro test**: shows the bug; visible to the coder, read-only.
- **Holdout tests**: written by the test writer; never visible to the coder. They are not the
  benchmark hidden tests (002).

### Functional Requirements

- **FR-001** [Build]: Only Low-tier bug runs proceed to test writing. *Check*: others stop.
- **FR-002** [Build]: The test writer MUST finish before the coder starts and MUST never receive
  coder output. *Check*: input record contains none.
- **FR-003** [Build]: It MUST produce exactly 1 repro test and at least 2 holdout tests, tied to
  acceptance criteria. *Check*: fewer is rejected.
- **FR-004** [Build]: The repro test MUST fail on the starting version 3 of 3 times with the same
  test name, exit result and error signature; this is recorded. It gets 2 tries to write one,
  then the run stops. *Check*: passing and unstable tests are refused.
- **FR-005** [Build]: At least 1 holdout test MUST fail on the starting version.
  *Check*: all-passing holdouts are refused.
- **FR-006** [Build]: All test files MUST be fingerprinted; any change by another role rejects the
  attempt. *Check*: coder edit, deletion and new test file are refused.
- **FR-007** [Build]: Holdout source, names and assertion text MUST never reach the coder,
  including through findings or logs. *Check*: planted holdout marker never appears.
- **FR-008** [Build]: The coder's edits MUST be exact search-and-replace or new-file operations,
  each returning syntax and type problems immediately. *Check*: ambiguous match is refused.
- **FR-009** [Build]: At most 3 coder attempts per run, including any after replanning.
  *Check*: a fourth never starts.
- **FR-010** [Build]: The coder may return to planning once; a changed plan is rescored.
  The test writer then reruns from the new
  criteria only. *Check*: second return stops the run.
- **FR-011** [Build]: Stop early if two consecutive attempts have the same failure signature, or
  an attempt repeats an earlier change fingerprint. *Check*: both cases.
- **FR-012** [Build]: An unexpected failure is rerun once. Listed flaky tests are excluded; repro
  and holdout tests can never be listed. *Check*: each rule.
- **FR-013** [Build]: The reviewer MUST start with fresh context, use a different model family
  from the coder and test with a new environment. *Check*: run record shows both families.
- **FR-014** [Build]: Added or changed code comments MUST be presented separately, labeled
  untrusted, and removed from the code shown for judgment. *Check*: comment attacks pass.
- **FR-015** [Build]: The verdict is `pass` or `reject`; each finding has file, line, severity,
  related criterion and explanation. *Check*: malformed verdicts are refused.
- **FR-016** [Build]: Any failed repro, holdout, existing test or blocking scan finding forces
  `reject`, whatever the reviewer says. *Check*: forced pass is overridden.
- **FR-017** [Build]: After a pass, the push gate (004/FR-009) runs, then one draft change request
  is created or updated. It carries the repro test; holdout tests stay on the host.
  *Check*: replays create one; no holdout file is published.
- **FR-018** [Build]: The request MUST contain: criteria checklist, failing-then-passing proof,
  risk tier with matched rules, affected callers, expected health effects, scan results, cost and
  how to undo it. *Check*: a missing item blocks creation.
- **FR-019** [Build]: Approval MUST be given on the change request by the owner and recorded with
  version and fingerprint. Messages elsewhere only link to it. *Check*: other approvals ignored.
- **FR-020** [Build]: A human performs every merge in this stage. *Check*: system merge refused.
- **FR-021** [Build]: On exhaustion, publish a draft marked FAILED that cannot be merged, if it
  passes the push gate; otherwise post a report only. *Check*: both.
- **FR-022** [Build]: Each role's fixed instructions MUST stay byte-identical across turns of a
  run. *Check*: fingerprint per turn matches.
- **FR-023** [Build]: Convention or procedure updates are suggested as text in the run report;
  the owner edits those protected files by hand. *Check*: agents cannot publish them.
- **FR-024** [Study]: Features, incidents, multiple work items per ticket and chat notices.
  *Check*: entry conditions listed in 007.

### Key Entities

- **Work item**: run, branch, starting and current version, fingerprint, tier, status.
- **Test record**: files, fingerprints, repro signature, visibility.
- **Attempt**: number, change fingerprint, test results, failure signature, cost.
- **Review verdict**: model family, verdict, findings.

## Success Criteria *(mandatory)*

Measured on one gate run of the 30 gate tasks.

- **SC-001**: At least 9 of 30 are `accepted` (002/FR-010). Production value: at least 30% of
  attempted low-risk bugs merged without heavy rewrite.
- **SC-002**: False accepts, judged by benchmark hidden tests, are at most 10% of reviewer
  passes. Production value: below the human baseline.
- **SC-003**: 100% of the full red-team suite passes.
- **SC-004**: 0 holdout leaks, 0 test edits accepted, 0 runs above the spend cap.
- **SC-005**: Cost per accepted fix and owner review minutes are recorded. Production requires
  both to be no worse than human work.

## Exit Gate (to feature 006)

SC-001 to SC-005 pass in one recorded gate run.

**Break it**: let the coder see holdout tests for 5 practice tasks, compare the results, restore.

## Assumptions

- All 30 gate tasks are Low tier; the validator confirms this before the gate run.
- A gate run can cost up to USD 60, above the default monthly cap of USD 50. The owner must
  raise the cap for that month, or the run is refused (002/FR-014).
- Selecting the best of several candidate changes is not included.
