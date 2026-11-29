"""What `cli.main` and the command modules share.

It is apart from `main` because `python -m aisdlc.cli.main` loads that file a second time,
as `__main__`, and a command module that imported it would raise a different `Refused`.
"""

from __future__ import annotations

import os
from pathlib import Path

from aisdlc.core.config import Settings, load_settings


class Refused(Exception):
    """A rule refused the command, and nothing was changed."""


def settings_for(role: str) -> Settings:
    """Load only this role's settings file."""
    return load_settings(role, Path(os.environ.get("AISDLC_ENV_DIR", ".")))
