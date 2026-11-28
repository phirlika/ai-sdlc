"""FR-003: the code's transition table matches lifecycle.md exactly (T006)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from aisdlc.core import transitions as t

LIFECYCLE = Path(__file__).resolve().parents[2] / "specs/001-control-plane/lifecycle.md"
TEXT = LIFECYCLE.read_text()


def spec_states() -> set[str]:
    paragraph = TEXT.split("A run is in exactly one state:")[1].split("\n\n")[0]
    listed = paragraph.split("`stopped` and `parked` MUST")[0]
    return set(re.findall(r"`([a-z_]+)`", listed))


def spec_table() -> dict[str, set[str]]:
    table = {}
    for line in TEXT.splitlines():
        match = re.match(r"\| ([a-z_]+) \| (.+) \|$", line)
        if match and match[1] != "From":
            targets = re.sub(r"\([^)]*\)", "", match[2])
            table[match[1]] = {x.strip() for x in targets.split(",")}
    return table


STATES = spec_states()
TABLE = spec_table()


def expected(state: str, release: bool, parked_from: str | None) -> set[str]:
    """The table plus the three rules written under it."""
    final = {"released", "rolled_back", "shadow_complete", "stopped"}
    if state in final or (state == "merged" and not release):
        return set()
    if state == "parked":
        return {parked_from, "stopped"}
    return TABLE[state] | {"stopped", "parked"}


def test_the_spec_was_parsed():
    assert len(STATES) == 17
    assert set(TABLE) == {
        "received", "clarifying", "triaging", "planning", "awaiting_plan_approval",
        "test_authoring", "coding", "verifying", "push_check", "awaiting_change_approval",
        "merged", "releasing", "parked",
    }


def test_states_match():
    assert set(t.STATES) == STATES


def _cases():
    for release in (False, True):
        for state in sorted(STATES):
            if state != "parked":
                yield state, release, None
        for origin in sorted(TABLE):
            if origin != "parked" and not (origin == "merged" and not release):
                yield "parked", release, origin


@pytest.mark.parametrize("state,release,parked_from", list(_cases()))
def test_every_pair_is_allowed_or_rejected_as_the_spec_says(state, release, parked_from):
    allowed = expected(state, release, parked_from)
    for target in STATES:
        if target in allowed:
            t.check(state, target, release_enabled=release, parked_from=parked_from)
        else:
            with pytest.raises(t.TransitionError):
                t.check(state, target, release_enabled=release, parked_from=parked_from)


def test_unknown_states_are_rejected():
    with pytest.raises(t.TransitionError):
        t.check("received", "nonsense", release_enabled=False, parked_from=None)
    with pytest.raises(t.TransitionError):
        t.check("nonsense", "stopped", release_enabled=False, parked_from=None)


@pytest.mark.parametrize("release", [False, True])
def test_finality(release):
    finals = {s for s in STATES if t.is_final(s, release)}
    base = {"released", "rolled_back", "shadow_complete", "stopped"}
    assert finals == (base if release else base | {"merged"})


def test_waiting_states():
    assert t.WAITING == {"awaiting_plan_approval": "plan", "awaiting_change_approval": "change"}
