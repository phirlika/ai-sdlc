# AI-SDLC Learning Build Constitution

## Core Principles

### I. The Model Is an Untrusted Worker
Every model output MUST be treated as untrusted input. Permissions, risk tiers, push and merge
decisions, rollouts and rollbacks MUST be made by deterministic rules or by a human. No model
output can raise its own permissions or lower a risk tier.
**Rationale**: a model can be wrong or manipulated; the controls must hold either way.

### II. Untrusted Text Never Becomes Instructions
Ticket text, alerts, logs, code comments and tool output MUST be handled as data. Raw ticket and
log text MUST NOT reach the planning or verifying agent as instructions.
**Rationale**: these are the cheapest places to plant a prompt injection.

### III. Least Privilege and No Secrets in Execution
Each agent role MUST receive only the tools its spec lists. Agent-generated code MUST run only in
isolated, disposable environments with no credentials and no network. Anything not listed as
allowed is denied.

### IV. No Self-Grading
The agent that writes a change MUST NOT write, edit or see the hidden tests that judge it. The
reviewer MUST use a different model family and MUST NOT see the author's transcript. Benchmark
answers MUST NOT be visible to any agent.

### V. Humans Approve Exact Versions
An approval MUST name a human, one exact artifact fingerprint and a time. A changed artifact
voids the approval, except for the recorded trusted rebase defined in feature 004. The one
exception to human approval is the owner-enabled eligibility policy in feature 006. No agent
identity can approve its own work or merge outside these rules.

### VI. Side Effects Are Idempotent, Recorded and Stoppable
Every action that changes something in an outside system MUST pass through one recorded
delivery path, check current state before writing, and appear in an audit log agents cannot
alter. Every model call MUST pass through one gateway that records it and enforces spend caps.
Telemetry sent to another host MUST use the delivery path; telemetry kept on the same host is
internal logging. One kill switch MUST stop all agent activity in under 30 seconds.

### VII. Measured, Not Demonstrated
A phase is complete only when its exit gate passes with recorded evidence. A change to a prompt,
model or agent tool MUST rerun the benchmark and red-team suite before use.

### VIII. Honest Labels
Every requirement MUST carry exactly one label:
- **[Build]**: implemented and tested to the stated requirement.
- **[Simplify]**: a smaller stand-in; the spec MUST state the gap to production.
- **[Study]**: specified and explained, not implemented.

A simplified control MUST NOT be described as production-grade.

## Specification Standards

- Each specification, constitution and design file MUST be shorter than 200 lines. A longer
  specification MUST be split into separate numbered features or companion files.
- `spec.md` states behavior and avoids technology choices. Those belong in `plan.md`.
- Every functional requirement MUST have an ID, a label and a **Check** that can pass or fail.
- Requirement IDs are unique within a feature. Cross-feature references use `001/FR-003`.
- Lab values and production values MUST both be shown where they differ.
- A term is defined in one feature only; others reference it.
- No `[NEEDS CLARIFICATION]` marker may remain when planning starts.

## Development Workflow

1. Features are built in numeric order: specify, clarify, plan, tasks, analyze, implement,
   converge. A feature MUST NOT start implementation before the previous exit gate passes.
2. Tests for a requirement MUST exist and fail before the code that satisfies it.
3. Each feature MUST finish its "break it" exercise and record what happened.
4. The lab MUST contain no real secrets and no real personal data.
5. Spending is capped at USD 2 per run and USD 50 per calendar month unless the owner changes
   the configured values.

## Governance

This constitution overrides specs, plans and tasks. The owner is the only person who can amend
it. An amendment records the reason, bumps the version (major: a principle removed or reversed;
minor: a principle or rule added; patch: wording), and triggers a consistency check of affected
features. Every plan MUST include a constitution check; a violation blocks the plan unless the
constitution is amended first.

**Version**: 1.1.0 | **Ratified**: 2026-11-27 | **Last Amended**: 2026-11-28
