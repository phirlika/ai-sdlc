"""The format version of saved run state (FR-012, data-model.md "Format versions").

Every load of `run.format_version` or of checkpoint state goes through here. A known older
version goes through registered migrations; any other version is refused. None is
registered yet, because version 1 is the first.
"""

from __future__ import annotations

import copy
from collections.abc import Callable, Mapping
from types import MappingProxyType

from aisdlc.core.types import BlockerSpec, NoticeSpec, StepResult

CURRENT_FORMAT_VERSION = 1

# Version -> the function that turns state of that version into the next one.
Migration = Callable[[dict], dict]
MIGRATIONS: Mapping[int, Migration] = MappingProxyType({})


class FormatRefused(Exception):
    """Saved state has a version that this code must not read."""


def is_supported(version: object, *, current: int = CURRENT_FORMAT_VERSION,
                 migrations: Mapping[int, Migration] = MIGRATIONS) -> bool:
    """Whether saved state of this version is current or can be migrated to it."""
    # `type`, not `isinstance`: True is an int and equals 1.
    if type(version) is not int or version > current:
        return False
    return all(step in migrations for step in range(version, current))


def check(version: object, *, current: int = CURRENT_FORMAT_VERSION,
          migrations: Mapping[int, Migration] = MIGRATIONS) -> None:
    if not is_supported(version, current=current, migrations=migrations):
        # The value comes from saved state, so only a number is repeated.
        found = f"format version {version}" if type(version) is int else "no valid format version"
        raise FormatRefused(
            f"saved state has {found}; this code reads version {current}"
            " or an older one it can migrate")


def upgrade(state: Mapping, *, current: int = CURRENT_FORMAT_VERSION,
            migrations: Mapping[int, Migration] = MIGRATIONS) -> dict:
    """A copy of checkpoint state at the current version. The input is not changed."""
    version = state.get("format_version")
    check(version, current=current, migrations=migrations)
    upgraded = copy.deepcopy(dict(state))
    for step in range(version, current):
        upgraded = migrations[step](upgraded)
        upgraded["format_version"] = step + 1
    return upgraded


def refusal_result(run_id: int, refusal: FormatRefused) -> StepResult:
    """The executor's park for refused state. `commit_step` also closes the job."""
    message = str(refusal)
    return StepResult(
        next_state="parked", consumes_step=False,
        blocker=BlockerSpec("format_version", "", message),
        notices=(NoticeSpec(f"format_version:{run_id}", message),))
