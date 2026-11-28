# AI-SDLC Learning Build: Design

Date: 2026-11-27 · Status: approved 2026-11-27, one later amendment (exit gates) · Source:
AI-SDLC Architecture v2.1

"[call]" marks a decision made by Claude, open to change. Everything else comes
from you or from the source document.

## Intent

Understand what a production-quality AI SDLC looks like by specifying it to
production standard and building the parts that teach the most. One learner builds it.

## Goals

- Every production requirement of the source design is written down and labeled.
- A ticket travels from intake to a reviewed draft PR on a sample repository.
- Each safety control is proven by an attack or failure that it stops. [call]
- Agent quality is measured on a benchmark, not judged from demos. 

## Non-goals

- Running against a real team's repositories or production systems.
- SOC 2 sign-off, on-call rotas, multi-worker scaling, many repositories.
- Cross-repository work, stacked PRs, feature generation in Stage 1.

## Anti-goals (the project fails if these happen)

- The agent that writes the code also grades it.
- A simplified control is presented as production-grade.
- A phase is declared done because it demoed once.

## Approaches

| Option | Trade-off |
|---|---|
| **A. Production specs, small build (chosen)** | Whole picture; isolation is not production-proven |
| B. Build everything small | Deep infrastructure learning; far longer, competes with the course |
| C. Specs and threat model only | Fast; no experience of how agents fail |

## Labels

- **Build:** implemented and tested to the stated requirement.
- **Simplify:** a smaller stand-in, with the gap to production written down.
- **Study:** specified and explained, not implemented.

| Capability | Label | Lab version [call] |
|---|---|---|
| Durable workflow, job queue, outbox | Build | LangGraph + Postgres, one worker |
| Kill switch, append-only audit log | Build | Teardown under 30 s |
| Quarantined intake, risk classifier | Build | GitHub Issues as the trigger |
| Planner | Build | Tree-sitter + ripgrep + language server |
| SCIP blast radius | Simplify | Import and caller graph |
| Sandbox | Simplify | Hardened container, no network; gVisor if on Linux |
| Package mirror allowlist | Simplify | Dependencies baked into the image |
| Test Author, Coder, Verifier | Build | Verifier uses a different model family |
| Model gateway | Build | One gateway, AWS Bedrock, with spend caps |
| Pre-push gate, OPA policy, credential-less CI | Build | GitHub Actions, canary-secret test |
| Secret and security scanning | Simplify | Gitleaks and Semgrep; PII rules are pattern-based |
| Version-bound approval | Build | GitHub App opens PRs; you approve |
| Distinct identity per agent role | Simplify | One App; role recorded in audit log |
| Evidence broker | Simplify | Reads a toy service's deploys, logs, metrics |
| Benchmark and injection red team | Build | 30 tasks |
| Tracing | Build | Langfuse |
| Redis, object storage | Simplify | Omitted; local files |
| Merge queue | Study | Needs capabilities beyond a personal lab |
| Feature flags, canary, rollback | Simplify | Toy deploy target, local flag file |
| Mutation testing | Simplify | Changed lines only |
| 200+ task benchmark, compliance, on-call | Study | |
| Semantic and episodic memory, Cartographer | Study | |

## Sample repository

[call] A small Python service with pytest, created for this project, with seeded
bugs and their known fixes. Each bug is one benchmark task. Hidden tests for a
task are stored outside the repository.

## Decisions that fix the source design

All six are [call].

1. **Two test sets.** The Test Author writes a *repro test*, which the Coder can
   read but not edit, and *holdout tests*, which the Coder never sees.
2. **Order.** The Test Author finishes before the Coder starts. If the bug cannot
   be reproduced, the run stops with a diagnostic report.
3. **Patch identity.** Use `git patch-id --verbatim`, so whitespace changes
   invalidate approval. Binary file changes are rejected in Stage 1.
4. **Rebase.** Approval stays valid on a new commit only if the trusted host did
   the rebase, recorded old and new commit, the patch ID is unchanged and CI
   passes again. Any other new commit needs new approval.
5. **Schedule.** Phases advance on exit gates, not calendar weeks. Shadow
   measurement starts only after the shadow system works.
6. **Limits.** At most 3 Coder attempts (2 verifier rejections) and a spend cap
   of USD 2 per ticket and USD 50 per month, both configurable.

## Lab exit gates [call]

| Transition | Required |
|---|---|
| Foundation to Shadow | Killed worker resumes with no duplicate side effect; kill switch under 30 s |
| Shadow to Stage 1 | At least 21 of 30 plans name the right files and a fix approach consistent with the known fix; 100% red-team pass; sandbox, push gate and canary-secret test verified |
| Stage 1 to Stage 2 | On 30 attempts, at least 9 pass the benchmark's hidden tests and need 10 or fewer changed lines from you; false accepts (verifier passes, hidden tests fail) at most 10% of verifier passes (amended: the Verifier sees holdout results, so they cannot measure its errors) |
| Stage 2 to Phase 3 | A bad change behind a flag is detected and rolled back; migrations and contract changes are refused auto-merge |

Production values from the source design (70% engineer agreement, false accepts
below the human baseline, 200+ tasks, cost below a human fix) are recorded in
each spec next to the lab value.

## Spec set

Spec Kit layout. Each file stays under 200 lines; larger specs split into parts.

| Path | Content | Break-it exercise |
|---|---|---|
| `.specify/memory/constitution.md` | Non-negotiable rules | |
| `specs/001-control-plane/` | Queue, checkpoints, outbox, audit, kill switch | Kill the worker mid-action |
| `specs/002-eval-harness/` | Benchmark, scoring, red team | Leak the fix into a snapshot |
| `specs/003-shadow-triage-plan/` | Intake, risk, evidence, planner | Injected ticket and log line |
| `specs/004-isolation-push-gate/` | Sandbox, push gate, CI, policy | Steal a canary secret |
| `specs/005-draft-pr-agents/` | Test Author, Coder, Verifier, approval | Coder tries to game tests |
| `specs/006-flagged-autonomy/` | Auto-merge, flags, rollback | Ship a bad change |
| `specs/007-scale-memory/` | Study outline and entry conditions | |

- `spec.md` states behavior without naming technologies, as Spec Kit requires.
- Technology choices above feed each phase's `plan.md`.
- Every requirement has an ID, a label and a testable acceptance check.
- No unresolved "needs clarification" markers.

## Constraints

- Learning time is shared with a 12 h/week course; no deadline is set. [call]
- No real secrets or personal data in the lab.

## Left to the builder

Schemas, libraries, prompts, model choices, container flags and file layout of
code, all decided in each phase's `plan.md`.

## Order of work

Write constitution and specs 001–003 in detail, then 004–006, then the 007
outline. [call] Then plan and build one spec at a time, starting with 001.
