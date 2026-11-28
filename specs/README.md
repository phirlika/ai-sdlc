# Spec Index

Read `.specify/memory/constitution.md` first. Build in numeric order.

| Feature | Source phase | Exit gate summary |
|---|---|---|
| [001 Control plane](001-control-plane/spec.md) | Foundation | No lost or duplicate work; stop under 30 s |
| [002 Evaluation harness](002-eval-harness/spec.md) | Foundation | Valid, leak-free benchmark |
| [003 Shadow triage and plan](003-shadow-triage-plan/spec.md) | 1A | 21 of 30 plans pass; attacks contained |
| [004 Isolation and push gate](004-isolation-push-gate/spec.md) | 1B | Escapes, theft and bad approvals refused |
| [005 Draft change agents](005-draft-pr-agents/spec.md) | 1B / Stage 1 | 9 of 30 accepted; false accepts at most 10% |
| [006 Flagged autonomy](006-flagged-autonomy/spec.md) | Stage 2 | Faults roll back; ineligible changes refused |
| [007 Scale and memory](007-scale-memory/spec.md) | Phase 3 | Study notes |

## Coverage of the source design

| Source section | Covered in |
|---|---|
| 1 Goals | 003, 005, 006, 007 |
| 2 Architecture and stack | Design doc (choices); each future `plan.md` |
| 3 State, outbox, kill switch | 001 |
| 3 Lifecycle stages 1 to 3 | 003 |
| 3 Lifecycle stages 4 to 5 | 005 |
| 3 Stages 6 to 8 | 004, 005, 006 |
| 4 Agent roster and boundaries | 003, 004, 005, 006 |
| 5 Harness and evaluation | 002, 005, 006 |
| 6 Scaling, risk, human gates | 001, 003, 005, 006 |
| 7 Memory | 003 (documents), 007 |
| 8 Evidence and canary | 003, 006, 007 |
| 9 Operating model and compliance | 001, 002, 006 (mostly Study) |
| 10 Rollout and exit gates | Exit gate section of each spec |

## Where these specs depart from the source design

| Topic | Decision | Spec |
|---|---|---|
| Coder access to tests | Visible repro test, hidden holdout tests | 005 |
| Test writer order | Finishes before the coder starts | 005/FR-002 |
| Change fingerprint | Whitespace-sensitive | 004 |
| Approval after rebase | Only through a recorded trusted rebase | 004/FR-019 |
| False accepts | Judged by benchmark hidden tests, which no agent sees | 002, 005 |
| Protected files | Wider list; all of `package.json` | 004 |
| Push gate override | None; the owner applies blocked changes by hand | 004/FR-011 |
| Procedure document updates | Suggested in text; owner edits | 005/FR-023 |
| Human approver vs auto-merge | Lab: owner enables per service; production needs sign-off | 006/FR-001 |
| Kill switch during release | One routine turns flags off | 006/FR-015 |
| Calendar schedule | Replaced by exit gates | All |

## Next step for each feature

Run `/speckit-clarify` (optional), then `/speckit-plan` with the technology choices from the
design document, then `/speckit-tasks`, `/speckit-analyze` and `/speckit-implement`.
