"""What a step receives and returns (contracts/ports.md "Step").

A step gets a read-only run snapshot and a `StepContext`, and returns a `StepResult`. It
writes nothing and may run more than once. The result is untrusted: the host checks it
before `commit_step`, which is why the type lives in `core/types.py`.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence

from aisdlc.core.types import RunSnapshot, StepResult

__all__ = ["REQUEST_KINDS", "RunSnapshot", "Step", "StepContext", "StepResult"]

# The only requests a step may make. The host must refuse any other (FR-025).
REQUEST_KINDS = frozenset({"model_call", "tool_call", "artifact_read"})


class StepContext:
    """A step's only way out. `request` sends one message to the host and returns its reply.

    This limits what well-behaved step code can ask for. It is not a security boundary:
    the host's own checks on each message are.
    """

    def __init__(self, request: Callable[[str, dict], object]) -> None:
        self._request = request

    def model_call(self, *, prompt_version: str, messages: Sequence[Mapping],
                   max_output_tokens: int) -> object:
        return self._request("model_call", {
            "prompt_version": prompt_version, "messages": [dict(m) for m in messages],
            "max_output_tokens": max_output_tokens})

    def tool_call(self, name: str, arguments: Mapping) -> object:
        return self._request("tool_call", {"name": name, "arguments": dict(arguments)})

    def read_artifact(self, ref: str) -> object:
        """Safe to repeat: reading changes nothing."""
        return self._request("artifact_read", {"ref": ref})


Step = Callable[[RunSnapshot, StepContext], StepResult]
