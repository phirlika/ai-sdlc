"""Named crash points for tests. Inert unless AISDLC_TEST_MODE is "1"."""

from __future__ import annotations

import os
import signal


class FailpointHit(Exception):
    pass


def hit(name: str) -> None:
    """AISDLC_FAILPOINT=<name> kills the process here; raise:<name> raises instead."""
    if os.environ.get("AISDLC_TEST_MODE") != "1":
        return
    wanted = os.environ.get("AISDLC_FAILPOINT")
    if wanted == name:
        os.kill(os.getpid(), signal.SIGKILL)
    if wanted == f"raise:{name}":
        raise FailpointHit(name)
