"""The supervisor: it keeps one executor running and does no run work (contracts/ports.md
"Processes and supervision").

When its executor exits, it first kills the runner groups that executor started, then
starts a new one. While the switch is active, or cannot be checked, no new executor is
told to start; the supervisor tries again until it is clear.
"""

from __future__ import annotations

import logging
import subprocess
import threading
from collections.abc import Callable, Sequence

from aisdlc.safety.registry import Entry, Registry, StartRefused, kill_group, start_process
from aisdlc.safety.switch import SwitchState

log = logging.getLogger(__name__)

_POLL_SECONDS = 0.1


class Supervisor:
    def __init__(
        self, registry: Registry, argv: Sequence[str], *,
        check_switch: Callable[[], SwitchState], restart_delay: float = 1.0,
        kill_timeout: float = 5.0,
    ) -> None:
        """`argv` runs the executor, which must call `wait_for_start` first and register
        its runners with the entry id it returns."""
        self.registry = registry
        self.argv = list(argv)
        self.check_switch = check_switch
        self.restart_delay = restart_delay
        self.kill_timeout = kill_timeout

    def run(self, stop: threading.Event) -> None:
        """Until `stop` is set, which also ends the executor and its runners."""
        current: tuple[subprocess.Popen, Entry] | None = None
        try:
            while not stop.is_set():
                if current is None:
                    current = self._start()
                elif current[0].poll() is not None:
                    log.warning("executor %s exited with %s", current[1].id,
                                current[0].returncode)
                    # No new executor until the old one's runners are gone.
                    if self._reap(current[1]):
                        current = None
                else:
                    stop.wait(_POLL_SECONDS)
                    continue
                stop.wait(self.restart_delay)
        finally:
            if current is not None:
                current[0].kill()
                current[0].wait()
                if not self._reap(current[1]):
                    log.error("executor %s: some processes could not be ended", current[1].id)

    def _start(self) -> tuple[subprocess.Popen, Entry] | None:
        try:
            return start_process(
                self.registry, self.argv, kind="executor",
                check_switch=self.check_switch, kill_timeout=self.kill_timeout)
        except StartRefused as refusal:
            log.info("executor not started: %s", refusal)
        except Exception:
            # A supervisor that stops here would need a manual restart.
            log.exception("executor not started")
        return None

    def _reap(self, executor: Entry) -> bool:
        """End the exited executor's runners, then anything left in its own group.

        The executor's entry goes last, so an unfinished attempt can be repeated.
        """
        try:
            listing = self.registry.read()
            for path in listing.unreadable:
                log.error("unreadable registry entry %s: its process cannot be ended here",
                          path.name)
            gone = [
                kill_group(self.registry, entry, timeout=self.kill_timeout)
                for entry in listing.entries
                if entry.kind == "runner" and entry.owner == executor.id
            ]
            return all(gone) and kill_group(
                self.registry, executor, timeout=self.kill_timeout)
        except OSError:
            log.exception("could not end the processes of executor %s", executor.id)
            return False
