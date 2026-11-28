"""The format version of saved run state (FR-012, data-model.md "Format versions").

Only the current version is defined here. Checks and migrations are task T029.
"""

CURRENT_FORMAT_VERSION = 1


def is_supported(version: int) -> bool:
    """Whether saved state of this version may be read. No older version exists yet."""
    return version == CURRENT_FORMAT_VERSION
