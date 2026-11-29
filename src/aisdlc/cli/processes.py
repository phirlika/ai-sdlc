"""The commands that stay running (contracts/cli.md "Processes").

`worker` and `dispatcher` are supervisors, each keeping one executor running until SIGTERM
or SIGINT, which also ends the executor and its runners. `fake-tracker serve` runs the
test service in this process and takes its flags.

[Simplify] Nothing supervises a supervisor. One that ends any other way, such as a force
kill or a closed terminal (SIGHUP), leaves its executor running.
"""

from __future__ import annotations

import logging
import signal
import sys
import threading
import time
from collections.abc import Callable

import psycopg

from aisdlc.cli.common import settings_for
from aisdlc.core.config import ConfigError, Settings
from aisdlc.db.connection import connect
from aisdlc.fakes import tracker_service
from aisdlc.safety.registry import Registry
from aisdlc.safety.supervisor import Supervisor
from aisdlc.safety.switch import SwitchReader, SwitchState

_STOP_SIGNALS = (signal.SIGTERM, signal.SIGINT)
_POLL_SECONDS = 0.1


def switch_check(settings: Settings) -> Callable[[], SwitchState]:
    """Both latches, as a supervisor reads them before it starts an executor."""
    switch = SwitchReader(settings.state_dir)

    def check() -> SwitchState:
        found = switch.file_state()
        if found.active:
            return found
        # A connection for each check: they are rare, and none can go stale.
        try:
            with connect(settings) as conn:
                return switch.database_state(conn)
        except psycopg.Error:
            return SwitchState(True, "the database latch cannot be read")

    return check


def _supervise(supervisor: Supervisor) -> None:
    """Run until a stop signal, then end the executor and its runners."""
    asked: list[int] = []
    failed: list[BaseException] = []
    stop = threading.Event()

    def run() -> None:
        try:
            supervisor.run(stop)
        except BaseException as error:
            failed.append(error)

    # The handler only notes the signal. Setting the event there could deadlock if it
    # interrupted a thread that holds the event's lock.
    previous = {number: signal.signal(number, lambda received, frame: asked.append(received))
                for number in _STOP_SIGNALS}
    try:
        thread = threading.Thread(target=run)
        thread.start()
        try:
            while not asked and thread.is_alive():
                time.sleep(_POLL_SECONDS)
        finally:
            stop.set()
            thread.join()
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)
    if failed:
        raise failed[0]


def _run_supervisor(name: str, module: str, settings: Settings):
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    _supervise(Supervisor(Registry(settings.state_dir), [sys.executable, "-m", module],
                          check_switch=switch_check(settings)))
    return 0, {}, f"{name} stopped"


def _worker(args):
    return _run_supervisor("worker", "aisdlc.worker.loop", settings_for("host"))


def _dispatcher(args):
    settings = settings_for("host")
    # Without it every executor would fail at its start, again and again.
    if not settings.tracker_url:
        raise ConfigError("the dispatcher needs AISDLC_TRACKER_URL")
    return _run_supervisor("dispatcher", "aisdlc.outbox.dispatcher", settings)


def _fake_tracker(args):
    return tracker_service.main(args.extra), {}, ""


def register(commands, common) -> None:
    for name, run, text in (
        ("worker", _worker, "claim and advance runs"),
        ("dispatcher", _dispatcher, "deliver actions and run the approval timers"),
    ):
        commands.add_parser(name, parents=[common], help=text).set_defaults(run=run)
    tracker = commands.add_parser("fake-tracker", help="the test tracker")
    actions = tracker.add_subparsers(required=True, metavar="ACTION")
    # No options of its own, not even --help: the service reads and checks them all.
    serve = actions.add_parser("serve", add_help=False, help="run the fake tracker")
    serve.set_defaults(run=_fake_tracker, passes_arguments=True, json=False)
