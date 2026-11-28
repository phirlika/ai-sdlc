"""The executor's watchdog (contracts/ports.md "Step failures").

At a step's time limit it ends the executor's runners, so an executor that is reading from
one gets control back. If the executor does not come back, because a model or tool call is
in flight or something else holds it, the watchdog records the failure and exits the
process, which drops the call. The supervisor then starts a new executor.

The limit is measured on the monotonic clock: it is not a business timer.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager

from aisdlc.safety.registry import Registry, kill_group

log = logging.getLogger(__name__)

EXIT_TIME_LIMIT = 70


class TimeLimitReached(Exception):
    """The step has no time left, so it may start no call."""


class Watch:
    """One step under its time limit. Read `expired` after the watch has ended."""

    def __init__(self) -> None:
        self.expired = False
        self._done = threading.Event()
        # Held while exiting, so the executor cannot move on past a failure being recorded.
        self._lock = threading.Lock()
        self._in_call = False

    @contextmanager
    def call(self) -> Iterator[None]:
        """Wrap each model or tool call: it cannot be ended without ending the executor."""
        with self._lock:
            if self.expired:
                raise TimeLimitReached
            self._in_call = True
        try:
            yield
        finally:
            with self._lock:
                self._in_call = False


class Watchdog:
    def __init__(
        self, registry: Registry, owner: str, *, time_limit: float, interval: float,
        grace: float = 10.0, kill_timeout: float = 5.0, record_timeout: float = 20.0,
        exit: Callable[[int], object] = os._exit,
    ) -> None:
        """`owner` is the executor's own registry entry id. `grace` is how long the
        executor has to come back once its runner is ended."""
        self.registry = registry
        self.owner = owner
        self.time_limit = time_limit
        self.interval = interval
        self.grace = grace
        self.kill_timeout = kill_timeout
        self.record_timeout = record_timeout
        self.exit = exit

    @contextmanager
    def watch(self, record: Callable[[], None]) -> Iterator[Watch]:
        """`record` saves the failure just before an exit. It runs on another thread, so
        it needs a database connection of its own."""
        watch = Watch()
        thread = threading.Thread(target=self._run, args=(watch, record), daemon=True)
        thread.start()
        try:
            yield watch
        finally:
            with watch._lock:
                watch._done.set()
            thread.join()

    def _run(self, watch: Watch, record: Callable[[], None]) -> None:
        deadline = time.monotonic() + self.time_limit
        while time.monotonic() < deadline:
            if watch._done.wait(min(self.interval, max(0.0, deadline - time.monotonic()))):
                return
        with watch._lock:
            if watch._done.is_set():
                return
            watch.expired = True
        # From here no new call can start.
        self.end_runners()
        with watch._lock:
            if watch._in_call:
                self._exit(record)
                return
        if watch._done.wait(self.grace):
            return
        with watch._lock:
            if not watch._done.is_set():
                self._exit(record)

    def end_runners(self) -> None:
        """End every runner this executor started. Also used when a claim is lost."""
        # Never raises: at the time limit an exit must still follow. The supervisor ends
        # any runner that survives its executor.
        try:
            for entry in self.registry.read().entries:
                if entry.kind == "runner" and entry.owner == self.owner:
                    if not kill_group(self.registry, entry, timeout=self.kill_timeout):
                        log.error("runner %s could not be ended", entry.id)
        except Exception:
            log.exception("could not end the runners")

    def _exit(self, record: Callable[[], None]) -> None:
        def attempt() -> None:
            try:
                record()
            except Exception:
                # The attempt stays empty and counts towards the second limit.
                log.exception("could not record the time limit")

        recorder = threading.Thread(target=attempt, daemon=True)
        recorder.start()
        recorder.join(self.record_timeout)
        log.error("step time limit reached: the executor exits")
        self.exit(EXIT_TIME_LIMIT)
