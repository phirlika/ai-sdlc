"""Scripted fake steps that walk the lifecycle (contracts/ports.md "Step").

001 has no agents. Each script is a step, imported by the step runner as
"aisdlc.fakes.steps:<script>", where <script> is `run.script`. A step sees only the run
id, its state and the step number, and may run more than once, so a script decides from
those alone. They call no model and no tool yet (T071).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType

from aisdlc.core.transitions import WAITING
from aisdlc.core.types import ActionSpec, ApprovalRequest, RunSnapshot, StepResult
from aisdlc.graph.step import StepContext

# One per state that runs a step. A real step would send it with its model call.
PROMPT_VERSIONS: Mapping[str, str] = MappingProxyType({
    state: f"fake-{state}-1" for state in (
        "received", "clarifying", "triaging", "planning", "test_authoring", "coding",
        "verifying", "push_check", "merged", "releasing")})

COMMENT_KIND = "tracker_comment"
# A step does not know the run's tracker item, and must not choose where a comment goes.
ITEM_TARGET = "run_item"
# The states whose result is commented on, with the comment's slot.
_COMMENTS = {"planning": "plan", "push_check": "change"}


class UnknownScript(Exception):
    """`run.script` names no script."""


class UnscriptedState(Exception):
    """The script has no step for this state."""


@dataclass(frozen=True)
class Script:
    """`moves` gives the next state for each state the script covers.

    `detours` gives a different one while the step number is below a limit. That is how a
    script takes a loop, a park or a stop once: the limit is the step number of that visit
    when no review has been rejected. A rejection only raises later step numbers, so a
    detour is then skipped and the script still ends.
    """

    name: str
    release_enabled: bool
    moves: Mapping[str, str]
    detours: Mapping[str, tuple[int, str]] = field(default_factory=dict)

    @property
    def states(self) -> frozenset:
        return frozenset(self.moves)

    def __call__(self, snapshot: RunSnapshot, context: StepContext) -> StepResult:
        state = snapshot.state
        if state not in self.moves:
            raise UnscriptedState(f"{self.name} has no step for {state}")
        limit, detour = self.detours.get(state, (0, ""))
        target = detour if snapshot.step_seq < limit else self.moves[state]
        output = {"script": self.name, "prompt_version": PROMPT_VERSIONS[state]}
        if target in ("parked", "stopped"):
            return StepResult(next_state=target, output=output,
                              reason=f"script {self.name}: {target} in {state}")
        artifact = _fingerprint(self.name, snapshot, output["prompt_version"])
        gate = WAITING.get(target)
        slot = _COMMENTS.get(state)
        actions = () if slot is None else (ActionSpec(
            kind=COMMENT_KIND, target=ITEM_TARGET, work_item_id="main", step=f"{slot}/comment",
            fingerprint=artifact,
            content={"slot": slot, "body": f"Fake {slot} for run {snapshot.run_id}:"
                                           f" {artifact}"}),)
        return StepResult(
            next_state=target, output=output | {"fingerprint": artifact}, actions=actions,
            approval_request=None if gate is None else ApprovalRequest(gate, artifact))


def _fingerprint(script: str, snapshot: RunSnapshot, prompt_version: str) -> str:
    """Stands for the hash of an artifact. A rerun gives the same one; rework gives a new
    one, because the step number has moved on."""
    parts = [script, snapshot.run_id, snapshot.state, snapshot.step_seq, prompt_version]
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


_TO_PLAN = {"received": "triaging", "triaging": "planning"}
_PLAN_REVIEW = _TO_PLAN | {"planning": "awaiting_plan_approval"}
_TO_CHANGE_REVIEW = _TO_PLAN | {"planning": "test_authoring", "test_authoring": "coding",
                                "coding": "push_check",
                                "push_check": "awaiting_change_approval"}
_TO_RELEASE = _TO_CHANGE_REVIEW | {"merged": "releasing", "releasing": "released"}

# quickstart.md "Run it by hand".
medium_plan = Script("medium_plan", False, _PLAN_REVIEW)
clarified_shadow = Script(
    "clarified_shadow", False,
    {"received": "clarifying", "clarifying": "triaging", "triaging": "planning",
     "planning": "shadow_complete"})
change = Script("change", False, _TO_CHANGE_REVIEW)
# Coding goes back to planning once, then verification fails once.
rework = Script(
    "rework", False,
    _TO_CHANGE_REVIEW | {"coding": "verifying", "verifying": "push_check"},
    detours={"coding": (5, "planning"), "verifying": (9, "coding")})
release = Script("release", True, _TO_RELEASE)
rollback = Script("rollback", True, _TO_RELEASE | {"releasing": "rolled_back"})
# Asks to park once in every state that runs a step.
parks = Script(
    "parks", True,
    _TO_RELEASE | {"received": "clarifying", "clarifying": "triaging",
                   "coding": "verifying", "verifying": "push_check"},
    detours={state: (limit, "parked") for state, limit in (
        ("received", 1), ("clarifying", 3), ("triaging", 5), ("planning", 7),
        ("test_authoring", 9), ("coding", 11), ("verifying", 13), ("push_check", 15),
        ("merged", 18), ("releasing", 20))})
gives_up = Script("gives_up", False, {"received": "stopped"})

SCRIPTS: Mapping[str, Script] = MappingProxyType({s.name: s for s in (
    medium_plan, clarified_shadow, change, rework, release, rollback, parks, gives_up)})


def release_declarations() -> dict[str, bool]:
    """What intake needs: each script and whether it declares release enabled."""
    return {name: script.release_enabled for name, script in SCRIPTS.items()}


def step_ref(script: str, state: str) -> str:
    """The graph's `StepRef`. One function per script covers all its states."""
    if script not in SCRIPTS:
        raise UnknownScript(script)
    return f"{__name__}:{script}"
