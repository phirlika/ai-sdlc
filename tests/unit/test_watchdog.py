"""T039: the step time limit (contracts/ports.md "Step failures").

At the limit the watchdog ends the executor's runners. If the executor does not come back,
because a call is in flight or something else holds it, the watchdog records the failure
and exits the executor. `exit` is replaced here; test_step_failures.py runs the real one.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import time

import pytest

from aisdlc.safety import watchdog as watchdog_module
from aisdlc.safety.registry import Registry, process_start_time
from aisdlc.safety.watchdog import EXIT_TIME_LIMIT, TimeLimitReached, Watchdog

OWNER = "executor-under-test"
SLEEPER = "import time; time.sleep(60)"


@pytest.fixture
def registry(state_dir) -> Registry:
    return Registry(state_dir)


@pytest.fixture
def runner(registry):
    started = []

    def factory(owner: str = OWNER, kind: str = "runner"):
        process = subprocess.Popen([sys.executable, "-c", SLEEPER], process_group=0)
        started.append(process)
        registry.add(kind=kind, pid=process.pid, pgid=process.pid,
                     start_time=process_start_time(process.pid), owner=owner)
        return process

    yield factory
    for process in started:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        process.wait(timeout=10)


class Events:
    def __init__(self) -> None:
        self.seen: list = []
        self.exited = threading.Event()

    def record(self) -> None:
        self.seen.append("record")

    def exit(self, status: int) -> None:
        self.seen.append(("exit", status))
        self.exited.set()


@pytest.fixture
def events() -> Events:
    return Events()


@pytest.fixture
def watchdog(registry, events):
    def factory(**options) -> Watchdog:
        options = {"time_limit": 0.2, "interval": 0.05, "grace": 30, "record_timeout": 30,
                   "exit": events.exit} | options
        return Watchdog(registry, OWNER, **options)

    return factory


def test_a_step_within_its_time_limit_is_left_alone(watchdog, runner, events):
    process = runner()
    with watchdog(time_limit=30).watch(events.record) as watch:
        with watch.call():
            time.sleep(0.2)
    assert not watch.expired
    assert process.poll() is None
    assert events.seen == []


def test_a_finished_watch_never_expires(watchdog, runner, events):
    with watchdog().watch(events.record) as watch:
        pass
    process = runner()
    time.sleep(0.5)
    assert not watch.expired and process.poll() is None and events.seen == []


def test_the_limit_ends_the_runner_and_leaves_a_returning_executor_running(
        watchdog, runner, events):
    process = runner()
    with watchdog().watch(events.record) as watch:
        # What the executor does here: it reads from the runner until the pipe closes.
        assert process.wait(timeout=10) == -signal.SIGKILL
    assert watch.expired
    assert events.seen == []  # the executor records the failure itself


def test_the_limit_ends_only_this_executors_runners(watchdog, runner, events):
    mine, theirs = runner(), runner(owner="another-executor")
    environment = runner(kind="environment")
    with watchdog().watch(events.record):
        mine.wait(timeout=10)
    assert theirs.poll() is None and environment.poll() is None


def test_an_executor_that_does_not_come_back_is_recorded_and_exited(watchdog, runner, events):
    process = runner()
    with watchdog(grace=0.3).watch(events.record):
        assert events.exited.wait(timeout=10)
    assert events.seen == ["record", ("exit", EXIT_TIME_LIMIT)]
    assert process.wait(timeout=10) == -signal.SIGKILL


def test_a_call_in_flight_is_recorded_then_the_executor_exits_without_delay(
        watchdog, runner, events):
    process = runner()
    with watchdog().watch(events.record) as watch:
        with watch.call():
            # The grace period is 30 s, so only the call in flight can explain this.
            assert events.exited.wait(timeout=5)
    assert events.seen == ["record", ("exit", EXIT_TIME_LIMIT)]
    assert process.wait(timeout=10) == -signal.SIGKILL


def test_no_call_starts_after_the_limit(watchdog, events):
    with watchdog().watch(events.record) as watch:
        while not watch.expired:
            time.sleep(0.01)
        with pytest.raises(TimeLimitReached):
            with watch.call():
                events.seen.append("called")
    assert events.seen == []


def test_a_call_that_returns_during_the_exit_goes_no_further(watchdog, events):
    recording = threading.Event()

    def slow_record():
        recording.set()
        time.sleep(0.5)

    with watchdog().watch(slow_record) as watch:
        with watch.call():
            assert recording.wait(timeout=5)  # the call now returns
        assert events.exited.is_set()  # the real exit would not have let us get here


def test_the_executor_exits_even_if_recording_fails(watchdog, events):
    def broken():
        raise RuntimeError("the database is down")

    with watchdog().watch(broken) as watch:
        with watch.call():
            assert events.exited.wait(timeout=5)
    assert events.seen == [("exit", EXIT_TIME_LIMIT)]


def test_the_executor_exits_even_if_recording_hangs(watchdog, events):
    release = threading.Event()
    with watchdog(record_timeout=0.3).watch(lambda: release.wait(30)) as watch:
        with watch.call():
            exited = events.exited.wait(timeout=5)
    release.set()
    assert exited


def test_the_executor_exits_even_if_the_runner_cannot_be_ended(watchdog, events,
                                                               monkeypatch):
    def broken(*_args, **_options):
        raise OSError("the process list cannot be read")

    monkeypatch.setattr(watchdog_module, "kill_group", broken)
    monkeypatch.setattr(Registry, "read", broken)
    with watchdog(grace=0.2).watch(events.record):
        assert events.exited.wait(timeout=5)
    assert events.seen == ["record", ("exit", EXIT_TIME_LIMIT)]
