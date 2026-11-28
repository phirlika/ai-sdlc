"""The action handler contract (contracts/ports.md "Action handler").

The dispatcher delivers each intended action through the handler for its kind. It sends
only the newest action of a slot. It always
calls `find` first and checks the kill switch just before `apply`, so a repeated delivery
gives one effect (FR-009). Every handler must pass the shared replay test.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol

# The kind of a comment that a step asks for.
STEP_COMMENT_KIND = "tracker_comment"
# A step does not know the run's tracker item, and must not choose where a comment goes.
ITEM_TARGET = "run_item"


@dataclass(frozen=True)
class Action:
    """One intended action, with what a handler needs from its run. A step chose
    `work_item_id`, `target` and `content`, so a handler treats them as untrusted."""

    id: int
    run_id: int
    work_item_id: str
    kind: str
    target: str
    content: Mapping
    tracker_item_id: str  # the run's, never the step's


@dataclass(frozen=True)
class ExternalObject:
    """What the outside system already holds for an action."""

    ref: str
    content: str


class DeliveryError(Exception):
    """The delivery failed, and the effect may or may not have happened. The text is
    saved with the action, so it never repeats what the outside system sent."""


class ActionHandler(Protocol):
    def slot(self, action: Action) -> str:
        """Names the one outside object that the action writes, such as one comment. A later
        action with the same slot replaces an earlier one, which is then never sent. A slot
        belongs to one run and work item. A handler whose actions must all be sent gives
        each its own. Raises DeliveryError if the action cannot be sent, and calls nothing
        outside."""

    def find(self, action: Action) -> ExternalObject | None:
        """The existing external object for this action, or None."""

    def apply(self, action: Action, existing: ExternalObject | None) -> str:
        """Create or update so the content is present exactly once. `existing` is what
        `find` just returned. Returns the object's reference."""
