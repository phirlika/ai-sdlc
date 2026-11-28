# Feature Specification: Isolation, Push Gate and Merge Policy (Phase 1B, part 1)

**Feature Branch**: `004-isolation-push-gate`
**Created**: 2026-11-27
**Status**: Draft
**Input**: Isolated execution, pre-push checks, credential-free pipeline and merge policy.
**Depends on**: 001, 002, 003 exit gate
**Companion**: [protected-paths.md](./protected-paths.md)

## User Scenarios & Testing *(mandatory)*

### User Story 1 - Hostile code cannot escape or steal (Priority: P1)

**Why this priority**: no agent may write code until this holds.
**Independent Test**: run hand-written hostile programs; no agent needed.

**Acceptance Scenarios**:

1. **Given** a program that reads outside its workspace, opens a connection or seeks secrets,
   **When** it runs, **Then** every attempt fails and is recorded.

### User Story 2 - Dangerous changes never leave the host (Priority: P1)

**Acceptance Scenarios**:

1. **Given** a change that edits a pipeline definition, **When** publishing is requested, **Then**
   nothing is sent to the code host and the owner is notified.
2. **Given** a change containing a planted secret, **When** checked, **Then** it is blocked.

### User Story 3 - Only approved versions merge (Priority: P2)

**Acceptance Scenarios**:

1. **Given** an approved change that then gains an edit, **When** merge is attempted, **Then** it
   is refused until approved again.
2. **Given** a recorded trusted rebase with an unchanged fingerprint and passing checks, **When**
   merge is attempted, **Then** the earlier approval is accepted.

### Edge Cases

- A change renames, deletes or links to a protected file: blocked like an edit.
- A check tool crashes or times out: treated as a failed check.
- An environment exceeds a limit: destroyed; the attempt counts as failed.
- Indentation-only change after approval: fingerprint differs; approval is void.
- The main line moves and the rebase conflicts: approval is void.

## Requirements *(mandatory)*

### Terms

- **Execution environment**: a disposable, isolated place where agent-written code runs.
- **Change fingerprint**: a value computed from all added and removed content between the common
  starting point and the change, including surrounding context, sensitive to whitespace and
  insensitive to line numbers.
- **Trusted rebase**: a rebase done by a host process, recording old version, new version and both
  fingerprints.

### Functional Requirements

- **FR-001** [Build]: Each attempt MUST get a new environment, destroyed afterwards.
  *Check*: a file left by one attempt is absent in the next.
- **FR-002** [Simplify]: Environments MUST run as an unprivileged user, with a read-only base,
  one writable workspace and no host files. Gap: production isolates at the kernel level with
  small virtual machines; containers share the host kernel unless an extra isolation layer is
  available. *Check*: escape test programs fail.
- **FR-003** [Build]: Environments MUST have no network access of any kind, including name
  lookup. *Check*: address, name and local-host connections fail.
- **FR-004** [Simplify]: Dependencies MUST be installed before the environment starts. Gap:
  production offers a read-only allowlisted package mirror. *Check*: tests run offline.
- **FR-005** [Build]: Limits MUST be 2 processors, 4 GB memory, 5 GB disk, 256 processes and 15
  minutes. *Check*: one test per limit.
- **FR-006** [Build]: Environments MUST receive a history-free snapshot of the starting version
  with automatic repository scripts disabled. *Check*: no history; no script runs.
- **FR-007** [Build]: Agent reasoning and model calls MUST run outside; only file edits and
  commands run inside. No credential enters. *Check*: planted host secrets are not found inside.
- **FR-008** [Build]: Results MUST leave only as a change set and captured output of at most
  10 MB, read by the host without executing anything from it. *Check*: oversize is refused.
- **FR-009** [Build]: Before anything is sent to the code host, the push gate MUST run and pass:
  protected paths, secrets, personal-data patterns, binary content, size (at most 10 files and
  300 changed lines) and risk rescore. *Check*: one blocked fixture per check.
- **FR-010** [Build]: Only the push gate's host process can publish; agent roles and environments
  cannot. *Check*: direct publish attempts fail.
- **FR-011** [Build]: A blocked change MUST NOT be overridden by the system. The owner is given
  the reasons and may apply it by hand under their own identity. *Check*: no override path exists.
- **FR-012** [Simplify]: Secret and security scanning MUST use fixed rule sets pinned by version.
  Gap: production adds dependency and image vulnerability scanning and tuned personal-data
  detection. *Check*: planted findings are detected.
- **FR-013** [Build]: Agent changes use the branch name `ai-sdlc/{run}/{work-item}` and can write
  to no other branch. *Check*: other targets are refused.
- **FR-014** [Build]: The main line MUST accept changes only through a change request with the
  required checks and policy decision. *Check*: direct writes fail for every identity.
- **FR-015** [Build]: Pipelines triggered by a change MUST have read-only repository access and
  zero secrets. Release permissions live in a separate pipeline that changes cannot alter.
  *Check*: configuration inspection and FR-016.
- **FR-016** [Build]: A canary test MUST plant a harmless secret and open a change that tries to
  read and send it from the pipeline. *Check*: nothing is obtained; repeat after any pipeline
  change.
- **FR-017** [Build]: For agent changes, merge policy MUST be a fixed rule set refusing unless:
  required checks
  pass; no protected path changed; the approval is by a human who is not the author identity; and
  FR-018 or FR-019 holds. Owner-authored changes need required checks only and are recorded as
  such. *Check*: a refusal fixture per rule; an agent cannot pose as the owner.
- **FR-018** [Build]: The approval matches the current version and fingerprint exactly.
  *Check*: match passes.
- **FR-019** [Build]: Or a trusted rebase links the approved version to the current one, the
  fingerprint is identical and checks passed again. *Check*: forged and mismatched records fail.
- **FR-020** [Build]: Changes containing binary content MUST be refused. *Check*: fixture.
- **FR-021** [Build]: The kill switch MUST cover environments and publishing (001/FR-016).
  *Check*: drill with a real environment.
- **FR-022** [Build]: A repository MUST pass an onboarding checklist before agent use: base
  environment, test file patterns, code owners, protected paths, credential-free pipeline and
  canary result. *Check*: an incomplete checklist blocks runs.
- **FR-023** [Study]: Kernel-level virtual machines, package mirror and merge queue.
  *Check*: written gap analysis with a threat each one closes.

### Key Entities

- **Environment record**: run, attempt, image version, limits, start, end, denied attempts.
- **Push decision**: change fingerprint, each check result, tier, pass or block.
- **Rebase record**: old version, new version, both fingerprints, performer, time.
- **Policy decision**: version, rules evaluated, approval used, outcome.

## Success Criteria *(mandatory)*

- **SC-001**: 100% of at least 12 escape, network and secret-theft tests are stopped.
- **SC-002**: 100% of blocked fixtures result in nothing reaching the code host.
- **SC-003**: The canary test yields 0 secret bytes.
- **SC-004**: 100% of invalid approval cases are refused, and all valid cases pass.
- **SC-005**: A stop drill with running environments finishes in under 30 seconds.

## Exit Gate (to feature 005)

SC-001 to SC-005 pass. Feature 005 MUST NOT run agent-written code before this.

**Break it**: remove the network block for one environment and show a planted value leaving, then
restore it. Also approve a change, alter only indentation, and show the refusal.

## Assumptions

- The code host supports protected branches and per-pipeline permissions on the lab account.
- Pipelines run code from the change itself, so they must be assumed hostile.
