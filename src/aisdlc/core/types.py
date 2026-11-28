"""Values passed to the three commit paths (contracts/ports.md)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field


@dataclass(frozen=True)
class JobClaim:
    job_id: int
    run_id: int
    claim_token: int


@dataclass(frozen=True)
class RunSnapshot:
    run_id: int
    state: str
    step_seq: int


@dataclass(frozen=True)
class ActionSpec:
    kind: str
    target: str
    content: Mapping
    work_item_id: str
    step: str  # step name and action kind
    fingerprint: str


@dataclass(frozen=True)
class ApprovalRequest:
    gate: str
    fingerprint: str


@dataclass(frozen=True)
class BlockerSpec:
    kind: str
    ref: str
    reason: str


@dataclass(frozen=True)
class NoticeSpec:
    cause_key: str
    message: str


@dataclass(frozen=True)
class StepResult:
    """What a step proposes. `consumes_step=False` is for the executor's own parks and
    stops: nothing is saved for the step, so the same step number runs again later."""

    next_state: str | None = None
    actions: tuple[ActionSpec, ...] = ()
    approval_request: ApprovalRequest | None = None
    reason: str | None = None
    output: object = None
    notices: tuple[NoticeSpec, ...] = ()
    blocker: BlockerSpec | None = None
    consumes_step: bool = True


@dataclass(frozen=True)
class Change:
    """What an owner command or the dispatcher wants done to a run."""

    event: str
    next_state: str | None = None
    reason: str | None = None
    blocker: BlockerSpec | None = None
    clear_blockers: tuple[int, ...] = ()
    enqueue_class: int | None = None
    detail: Mapping = field(default_factory=dict)
    fingerprints: tuple[str, ...] = ()


@dataclass(frozen=True)
class ActionClaim:
    action_id: int
    claim_token: int
