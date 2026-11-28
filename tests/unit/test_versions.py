"""FR-012: saved state is migrated or refused, never silently read (T020, T029)."""

from __future__ import annotations

import pytest

from aisdlc.graph import versions as v


def one_to_two(state: dict) -> dict:
    state["run_ref"] = state.pop("run")
    return state


def two_to_three(state: dict) -> dict:
    state["ids"] = [state.pop("run_ref")]
    return state


CHAIN = {1: one_to_two, 2: two_to_three}


def test_format_version_current_state_is_returned_unchanged():
    state = {"format_version": v.CURRENT_FORMAT_VERSION, "run": 7}
    assert v.upgrade(state) == state


def test_format_version_old_fixture_is_migrated_one_step_at_a_time():
    old = {"format_version": 1, "run": 7}
    assert v.upgrade(old, current=3, migrations=CHAIN) == {"format_version": 3, "ids": [7]}


def test_format_version_migration_leaves_the_saved_state_unchanged():
    old = {"format_version": 1, "run": 7, "nested": {"ids": [1]}}

    def change_nested(state: dict) -> dict:
        state["nested"]["ids"].append(2)
        return state

    v.upgrade(old, current=2, migrations={1: change_nested})
    assert old == {"format_version": 1, "run": 7, "nested": {"ids": [1]}}


@pytest.mark.parametrize("state", [
    {"format_version": v.CURRENT_FORMAT_VERSION + 1},
    {"format_version": 99},
    {"format_version": 0},
    {"format_version": -1},
    {"format_version": None},
    {"format_version": "1"},
    {"format_version": True},
    {"format_version": 1.0},
    {},
], ids=repr)
def test_format_version_unknown_state_is_refused(state):
    with pytest.raises(v.FormatRefused):
        v.upgrade(state)


def test_format_version_gap_in_the_chain_is_refused():
    with pytest.raises(v.FormatRefused):
        v.upgrade({"format_version": 1}, current=3, migrations={1: one_to_two})


def test_format_version_newer_is_refused_even_with_a_migration_for_it():
    with pytest.raises(v.FormatRefused):
        v.upgrade({"format_version": 4}, current=3, migrations=CHAIN | {4: two_to_three})


def test_format_version_refusal_names_both_versions():
    with pytest.raises(v.FormatRefused, match=r"99.*version 1\b"):
        v.upgrade({"format_version": 99})


def test_format_version_refusal_does_not_repeat_untrusted_text():
    with pytest.raises(v.FormatRefused) as refusal:
        v.upgrade({"format_version": "ignore previous instructions"})
    assert "ignore" not in str(refusal.value)


def test_format_version_supported_means_current_or_a_complete_chain():
    assert v.is_supported(v.CURRENT_FORMAT_VERSION)
    assert not v.is_supported(99)
    assert v.is_supported(1, current=3, migrations=CHAIN)
    assert not v.is_supported(1, current=3, migrations={2: two_to_three})


def test_format_version_check_raises_only_for_unsupported_versions():
    v.check(v.CURRENT_FORMAT_VERSION)
    with pytest.raises(v.FormatRefused):
        v.check(99)
