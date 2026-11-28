"""T036: the named fake step scripts (contracts/ports.md "Step", data-model.md `run.script`)."""

from __future__ import annotations

import pytest

from aisdlc.core import transitions
from aisdlc.core.types import RunSnapshot
from aisdlc.fakes import steps
from aisdlc.graph.step import StepContext

# The states a step runs in: not final, not parked, and not waiting for a person.
STEPPED = {s for s in transitions.STATES
           if s != "parked" and s not in transitions.WAITING
           and transitions.allowed_next(s, release_enabled=True, parked_from=None)}


def no_requests(kind, payload):
    raise AssertionError(f"a fake step made a {kind} request before the gateway exists")


def call(script: str, state: str, step_seq: int = 0, run_id: int = 1):
    return steps.SCRIPTS[script](RunSnapshot(run_id, state, step_seq), StepContext(no_requests))


def every_result():
    """Each result any script can give, with where it came from."""
    for name, script in steps.SCRIPTS.items():
        for state in script.states:
            for step_seq in range(40):
                yield name, state, step_seq, call(name, state, step_seq)


def test_each_script_declares_release_enabled_as_a_boolean():
    declared = steps.release_declarations()
    assert set(declared) == set(steps.SCRIPTS)
    assert all(type(value) is bool for value in declared.values())
    assert set(declared.values()) == {True, False}


def test_medium_plan_is_a_script_without_release():
    assert steps.release_declarations()["medium_plan"] is False


def test_each_script_is_named_so_that_the_step_runner_can_import_it():
    for name, script in steps.SCRIPTS.items():
        module, _, attribute = steps.step_ref(name, "received").partition(":")
        assert module == "aisdlc.fakes.steps"
        assert getattr(steps, attribute) is script


@pytest.mark.parametrize("name", ["no_such_script", "step_ref", "SCRIPTS", "os", ""])
def test_a_name_that_is_not_a_script_has_no_step(name):
    with pytest.raises(steps.UnknownScript):
        steps.step_ref(name, "received")


def test_a_script_without_release_never_reaches_a_state_past_merged():
    for name, script in steps.SCRIPTS.items():
        if not script.release_enabled:
            assert not script.states & {"merged", "releasing"}, name


def test_every_move_a_script_makes_is_in_the_lifecycle_table():
    for name, state, _, result in every_result():
        release = steps.SCRIPTS[name].release_enabled
        assert result.next_state in transitions.allowed_next(
            state, release_enabled=release, parked_from=None), (name, state)


def test_no_script_has_a_step_for_a_state_that_takes_no_step():
    for name, script in steps.SCRIPTS.items():
        assert script.states <= STEPPED, name


def test_a_state_the_script_does_not_cover_is_an_error():
    with pytest.raises(steps.UnscriptedState):
        call("medium_plan", "coding")


def test_a_rerun_of_the_same_snapshot_gives_the_same_result():
    for name, state, step_seq, result in every_result():
        assert call(name, state, step_seq) == result


def test_a_move_to_a_waiting_state_asks_for_that_gate_and_no_other_move_asks():
    for name, state, _, result in every_result():
        gate = transitions.WAITING.get(result.next_state)
        request = result.approval_request
        assert (request.gate if request else None) == gate, (name, state)


def test_every_result_records_the_prompt_version_of_its_state():
    assert set(steps.PROMPT_VERSIONS) == STEPPED
    assert len(set(steps.PROMPT_VERSIONS.values())) == len(STEPPED)
    for name, state, _, result in every_result():
        assert result.output["prompt_version"] == steps.PROMPT_VERSIONS[state], (name, state)


def test_a_fingerprint_depends_on_the_run_the_script_and_the_step_number():
    def of(script="medium_plan", step_seq=2, run_id=1):
        return call(script, "planning", step_seq, run_id).output["fingerprint"]

    first = of()
    assert len(first) == 64 and int(first, 16) >= 0
    assert len({first, of(step_seq=4), of(run_id=2), of(script="release")}) == 4


def test_a_fingerprint_changes_with_the_prompt_version(monkeypatch):
    before = call("medium_plan", "planning", 2).approval_request.fingerprint
    monkeypatch.setattr(steps, "PROMPT_VERSIONS",
                        dict(steps.PROMPT_VERSIONS) | {"planning": "fake-planning-2"})
    assert call("medium_plan", "planning", 2).approval_request.fingerprint != before


def test_the_plan_comment_names_the_artifact_that_awaits_approval():
    result = call("medium_plan", "planning", 2)
    (action,) = result.actions
    assert (action.kind, action.work_item_id, action.step) == (
        "tracker_comment", "main", "plan/comment")
    assert action.fingerprint == result.approval_request.fingerprint
    assert action.content["slot"] == "plan"
    assert action.fingerprint in action.content["body"]


def test_only_a_plan_and_a_pushed_change_are_commented_on():
    for name, state, _, result in every_result():
        moved_on = result.next_state not in ("parked", "stopped")
        expected = 1 if state in ("planning", "push_check") and moved_on else 0
        assert len(result.actions) == expected, (name, state, result.next_state)


def test_a_park_or_a_stop_carries_a_reason_and_no_artifact():
    seen = set()
    for name, _, _, result in every_result():
        if result.next_state in ("parked", "stopped"):
            seen.add(result.next_state)
            assert result.reason and not result.actions, name
            # The host adds the blocker; a runner may not send one.
            assert result.blocker is None and result.consumes_step
    assert seen == {"parked", "stopped"}
