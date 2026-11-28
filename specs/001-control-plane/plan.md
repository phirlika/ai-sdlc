# Implementation Plan: Control Plane

**Branch**: `001-control-plane` | **Date**: 2026-11-27 | **Spec**: [spec.md](spec.md)

**Input**: `specs/001-control-plane/spec.md`;
`docs/superpowers/specs/2026-11-27-ai-sdlc-design.md`

## Summary

A durable single-worker control plane with a job queue, recorded external actions,
tamper-evident audit log, kill switch, spend limits and an owner command line, driven by fake
agents and a fake tracker. Built in Python with LangGraph and PostgreSQL. The key choice:
our own tables hold the truth and every worker change goes through one fenced transaction;
the LangGraph checkpoint is only working memory (research.md R1).

## Technical Context

**Language/Version**: Python 3.13, managed with uv

**Primary Dependencies**: LangGraph, langgraph-checkpoint-postgres, psycopg 3, boto3
(Bedrock adapter); Langfuse as an optional extra (research.md R10)

**Storage**: PostgreSQL 16 in Docker; local anchor file, kill-switch file and process
registry directory

**Testing**: pytest against a real PostgreSQL; process-kill drills; simulated clock

**Target Platform**: macOS on arm64 for the lab

**Project Type**: command-line application; two supervised long-running processes and one
short-lived process per agent step

**Performance Goals**: stop in under 30 s (FR-016); no throughput target

**Constraints**: claim renewal 15 s, expiry 60 s, 5 delivery attempts, 3 awaiting review,
5 rate-limit attempts, 15 minutes and 3 failures per step, 10 starts without outcome, 5 s
idle-transaction limit, caps USD 2 per run and 50 per month, all configurable; no real secrets
or personal data

**Scale/Scope**: one owner, one repository, one active worker; claims safe with two

No item needs clarification. The input token bound is checked only by the live test, which is
outside the exit gate; a real model is refused until it passes and throttle billing is
confirmed (FR-027, R8).

## Constitution Check

Against constitution 1.1.0. Revised 2026-11-28 after `/speckit-analyze` found that the first
version of this table passed items that did not meet the constitution.

| Principle | How the design meets it | Result |
|---|---|---|
| I Model untrusted | Steps only propose; `commit_step` and the transition table decide | Pass |
| II Untrusted text | No ticket or log text is interpreted in 001; stored as data | Pass |
| III Least privilege | Step runners get a gateway token and no credential; unlisted requests refused. No agent-written code runs in runners | Pass, gap in FR-025 |
| IV No self-grading | No judging agents in 001 | Not applicable |
| V Exact approvals | Human, fingerprint, time; changed artifact voids; owner role only | Pass |
| VI Recorded, stoppable | Outbox for outside changes, one gateway for model calls, local-only telemetry; kill ends running processes (R13). Audit has no agent write path | Pass; same-user gap in FR-025 |
| VII Measured | SC-001 to SC-004 drills and the break exercise | Pass |
| VIII Honest labels | FR-015 and FR-025 gaps stated; FR-023 explained in R12; limits in R5, R7 | Pass |
| Spec standards | spec.md stays technology-free; each file under 200 lines | Pass |

**Test-first** (Development Workflow 2): each requirement's check is written and seen to fail
before its code. `tasks.md` must order work that way.

## Project Structure

### Documentation (this feature)

```text
specs/001-control-plane/
├── spec.md  lifecycle.md  entities.md  plan.md  research.md  data-model.md  quickstart.md
├── contracts/   cli.md  ports.md
├── checklists/  requirements.md
└── tasks.md     # created later by /speckit-tasks
```

### Source Code (repository root, to be created)

```text
pyproject.toml  uv.lock  docker-compose.yml  README.md  .gitignore
.env.admin.example  .env.owner.example  .env.host.example
src/aisdlc/
├── core/        # transitions, three commit paths, blockers, owner actions, clock, config
├── db/          # connections, numbered SQL migrations, grants
├── queue/       # intake, claim, renew, review limit
├── graph/       # LangGraph wiring, step interface, format versions
├── worker/      # worker executor loop
├── runner/      # step process: host side of the pipe channel, child entry
├── outbox/      # dispatcher, handler interface, tracker comment handler
├── approvals/   # decisions, reminders, timeouts
├── notices/     # needs-attention list
├── audit/       # hash chain, anchor, verification, redaction
├── safety/      # kill switch, process registry, supervisor, watchdog, tokens, environments
├── gateway/     # reservations, pinning, fake and Bedrock providers
├── tracing/     # span store, optional Langfuse export
├── fakes/       # scripted steps, fake tracker service
└── cli/         # `aisdlc` commands
tests/
├── unit/        # transitions, secret wrapper
├── integration/ # one file per requirement group, real database
└── drills/      # SC-001 to SC-004
docs/exercises/  001-break-it.md  001-exit-gate.md
```

**Structure Decision**: one Python package. Modules follow the safety boundaries so later
features replace a port (steps, handlers, environments, provider) without touching
`core/`.

## Design Overview

```text
trigger -> run + job            (one transaction)
worker: claim job -> graph picks node from run.state -> step runner returns StepResult
        -> commit_step: switch, claim, snapshot, transition, state + actions + audit
        -> repeat until waiting or final -> job done
dispatcher: pending action -> lock -> find -> check switch -> apply -> record
owner CLI: approve / reject / stop / retry / kill -> commit_owner -> new job if needed
```

Lock order in every transaction: kill switch, run, job, audit. This avoids deadlocks.

## Requirement Coverage

| Requirements | Module | Proof |
|---|---|---|
| FR-001, 004, 006, 013 | queue, db constraints | integration; two-worker test |
| FR-002, 003, 005, 012 | core, graph, worker | kill after each step; every disallowed pair |
| FR-007 to 010 | core, outbox | crash injection; replay each handler |
| FR-011 | approvals | simulated clock |
| FR-014, 015, 022 | audit, db grants | tamper drill; planted-secret scan |
| FR-016, 017 | safety | stop drill with hung step; host role refused |
| FR-025 | runner | environment scan; refused channel requests |
| FR-018 to 020 | gateway | ledger totals; tiny cap; forced rate limit |
| FR-021 | tracing | complete sample trace |
| FR-023 | research.md R12 | written explanation |
| FR-026 | worker, runner, safety | crash, hang, invalid and interrupted attempts |
| FR-027 | gateway | each missing record refuses the model |
| FR-024 | notices | tracker-down test |

## Decisions for Owner Review

These fill gaps in the spec and are open to change: research.md R1, R2, R8 (rate limits),
R11, R13 and R14 (what counts as an attempt), and the commands refused during a kill pause
(contracts/cli.md).

## Risks

| Risk | Handling |
|---|---|
| A frozen dispatcher can still send late | Stated in R5; one dispatcher, short timeouts, kill ends it |
| Supervision adds complexity | One registry and watchdog shared by both executors; drills cover them |
| A healthy long step exceeds its limit | Limit is configurable; the run parks and can resume |
| Anchor has a small unconfirmed window and shares the host | Stated in R7 |
| Token bound too low would break a cap | Margin, live comparison, refuse model on breach |
| Checkpoint and run row disagree | Run row wins; tested by deleting checkpoints |
| One person holds all lab credentials | Gap stated; not described as production-grade |

## Complexity Tracking

No justified violations are recorded. Re-run `/speckit-analyze` to check this revision.
