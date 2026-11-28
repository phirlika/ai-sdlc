"""The step interface in contracts/ports.md "Step" (T029)."""

from __future__ import annotations

import dataclasses

import pytest

from aisdlc.core import types
from aisdlc.graph import step as s


class Channel:
    def __init__(self) -> None:
        self.sent: list[tuple[str, dict]] = []

    def __call__(self, kind: str, payload: dict) -> object:
        self.sent.append((kind, payload))
        return f"reply to {kind}"


def test_a_step_returns_the_result_type_that_commit_step_takes():
    assert s.StepResult is types.StepResult
    assert s.RunSnapshot is types.RunSnapshot


def test_a_step_cannot_change_its_snapshot_or_result():
    snapshot = s.RunSnapshot(run_id=1, state="planning", step_seq=2)
    with pytest.raises(dataclasses.FrozenInstanceError):
        snapshot.state = "merged"
    with pytest.raises(dataclasses.FrozenInstanceError):
        s.StepResult().next_state = "merged"


def test_context_sends_each_call_as_its_request_kind_and_returns_the_reply():
    channel = Channel()
    context = s.StepContext(channel)
    replies = [
        context.model_call(prompt_version="p1", messages=[{"role": "user", "content": "x"}],
                           max_output_tokens=10),
        context.tool_call("search", {"query": "q"}),
        context.read_artifact("plan/1"),
    ]
    assert replies == ["reply to model_call", "reply to tool_call", "reply to artifact_read"]
    assert channel.sent == [
        ("model_call", {"prompt_version": "p1",
                        "messages": [{"role": "user", "content": "x"}],
                        "max_output_tokens": 10}),
        ("tool_call", {"name": "search", "arguments": {"query": "q"}}),
        ("artifact_read", {"ref": "plan/1"}),
    ]


def test_context_offers_exactly_the_allowed_requests():
    public = {name for name in dir(s.StepContext) if not name.startswith("_")}
    assert public == {"model_call", "tool_call", "read_artifact"}
    assert s.REQUEST_KINDS == {"model_call", "tool_call", "artifact_read"}
