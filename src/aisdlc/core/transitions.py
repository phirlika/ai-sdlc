"""The single table of run states and allowed moves (lifecycle.md, FR-003)."""

from __future__ import annotations


class TransitionError(Exception):
    pass


_TABLE: dict[str, tuple[str, ...]] = {
    "received": ("clarifying", "triaging"),
    "clarifying": ("triaging",),
    "triaging": ("planning",),
    "planning": ("awaiting_plan_approval", "test_authoring", "shadow_complete"),
    "awaiting_plan_approval": ("planning", "shadow_complete"),
    "test_authoring": ("coding",),
    "coding": ("planning", "verifying", "push_check"),
    "verifying": ("coding", "push_check"),
    "push_check": ("awaiting_change_approval",),
    "awaiting_change_approval": ("coding", "merged"),
    "merged": ("releasing",),
    "releasing": ("released", "rolled_back"),
}

_ALWAYS_FINAL = frozenset({"released", "rolled_back", "shadow_complete", "stopped"})

STATES = tuple(_TABLE) + ("released", "rolled_back", "shadow_complete", "parked", "stopped")

# Waiting state -> the approval gate that guards leaving it.
WAITING = {"awaiting_plan_approval": "plan", "awaiting_change_approval": "change"}

# (waiting state, destination) -> the decision that must exist for that move.
REQUIRED_DECISION = {
    ("awaiting_plan_approval", "shadow_complete"): ("plan", "approved"),
    ("awaiting_plan_approval", "planning"): ("plan", "rejected"),
    ("awaiting_change_approval", "merged"): ("change", "approved"),
    ("awaiting_change_approval", "coding"): ("change", "rejected"),
}


def is_final(state: str, release_enabled: bool) -> bool:
    return state in _ALWAYS_FINAL or (state == "merged" and not release_enabled)


def allowed_next(state: str, *, release_enabled: bool, parked_from: str | None) -> frozenset:
    if state not in STATES or is_final(state, release_enabled):
        return frozenset()
    if state == "parked":
        resumable = parked_from in _TABLE and not is_final(parked_from, release_enabled)
        return frozenset({"stopped"} | ({parked_from} if resumable else set()))
    return frozenset(_TABLE[state]) | {"stopped", "parked"}


def check(state: str, target: str, *, release_enabled: bool, parked_from: str | None) -> None:
    if target not in allowed_next(state, release_enabled=release_enabled,
                                  parked_from=parked_from):
        raise TransitionError(f"{state} -> {target} is not allowed")
