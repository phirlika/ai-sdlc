"""T046: `aisdlc worker`, `aisdlc dispatcher` and `aisdlc fake-tracker serve`
(contracts/cli.md "Processes", contracts/ports.md "Processes and supervision").

Each command runs as its own process. The supervisor itself is tested in
test_step_runner.py.
"""

from __future__ import annotations

import http.client
import os
import select
import signal
import subprocess
import sys

import pytest

from aisdlc.cli import processes
from aisdlc.cli.main import main
from aisdlc.core.config import load_settings
from aisdlc.db.connection import connect
from aisdlc.safety.registry import Registry
from aisdlc.safety.supervisor import Supervisor
from tests.integration.test_outbox import (
    action_row,
    queue,
    shown,
    tracker,  # noqa: F401  (a fixture)
    with_tracker,
)
from tests.integration.test_step_runner import gone, until
from tests.integration.test_worker_loop import queue_run

pytestmark = pytest.mark.integration

CLI = [sys.executable, "-m", "aisdlc.cli.main"]
STOP_SIGNALS = [signal.SIGTERM, signal.SIGINT]
MODULES = {"worker": "aisdlc.worker.loop", "dispatcher": "aisdlc.outbox.dispatcher"}


@pytest.fixture
def registry(state_dir) -> Registry:
    return Registry(state_dir)


@pytest.fixture
def start(env_dir, registry, clean_database, tmp_path):
    """Start one command. Everything it leaves behind is killed afterwards."""
    started: list[subprocess.Popen] = []

    def factory(*args: str):
        log = tmp_path / f"command-{len(started)}.log"
        with log.open("w") as out:
            process = subprocess.Popen(
                [*CLI, *args], env=os.environ | {"AISDLC_ENV_DIR": str(env_dir)},
                stdout=out, stderr=subprocess.STDOUT)
        started.append(process)
        process.log = log
        return process

    yield factory
    for process in started:
        process.kill()
        process.wait(timeout=10)
    for entry in registry.read().entries:  # a supervisor that failed to clean up
        try:
            os.killpg(entry.pgid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


def executor_of(registry) -> object:
    found = [e for e in registry.read().entries if e.kind == "executor"]
    return found[0] if found else None


def keep_only_host_settings(env_dir) -> None:
    (env_dir / ".env.admin").unlink()
    (env_dir / ".env.owner").unlink()


def command_line(pid: int) -> str:
    return subprocess.run(["/bin/ps", "-o", "command=", "-p", str(pid)],
                          capture_output=True, text=True, check=True).stdout.strip()


def stop(process, registry, how=signal.SIGTERM) -> None:
    """End a supervisor and check that it took its executor with it."""
    executor = until(lambda: executor_of(registry))
    process.send_signal(how)
    assert process.wait(timeout=20) == 0, process.log.read_text()
    assert gone(executor.pid)
    assert registry.read().entries == ()
    assert "Traceback" not in process.log.read_text()


@pytest.mark.parametrize("how", STOP_SIGNALS, ids=lambda s: s.name)
def test_worker_advances_a_run_and_stops_on_a_signal(start, env_dir, flows, host, registry,
                                                     how):
    keep_only_host_settings(env_dir)
    run_id = queue_run(host, flows)
    process = start("worker")
    until(lambda: flows.run(run_id)["state"] == "awaiting_plan_approval", timeout=30)
    assert command_line(executor_of(registry).pid).endswith(f"-m {MODULES['worker']}")
    stop(process, registry, how)


def test_dispatcher_delivers_and_stops_on_sigterm(start, env_dir, flows, host, registry,
                                                  tracker):  # noqa: F811
    keep_only_host_settings(env_dir)
    with_tracker(env_dir, tracker.url)
    run_id, claim = flows.planning()
    action_id = queue(flows, claim)
    process = start("dispatcher")
    until(lambda: action_row(host, action_id)["status"] == "delivered", timeout=30)
    assert shown(tracker, flows, run_id) == ["hello"]
    assert command_line(executor_of(registry).pid).endswith(f"-m {MODULES['dispatcher']}")
    stop(process, registry)


@pytest.mark.parametrize("name", MODULES)
def test_no_executor_starts_while_only_the_database_latch_is_set(start, env_dir, admin, flows,
                                                                 host, registry, tracker,  # noqa: F811
                                                                 name):
    with_tracker(env_dir, tracker.url)
    admin.execute("UPDATE aisdlc.kill_switch SET active = true")
    process = start(name)
    # The supervisor refuses it, not the executor: an executor that has started claims
    # nothing either way, so only the supervisor's own report tells them apart.
    until(lambda: "executor not started: the kill switch is active: the database latch is set"
          in process.log.read_text(), timeout=30)
    assert process.poll() is None
    admin.execute("UPDATE aisdlc.kill_switch SET active = false")
    until(lambda: executor_of(registry), timeout=30)  # continues without a manual restart
    stop(process, registry)


def test_the_check_is_clear_only_when_both_latches_are(env_dir, state_dir, admin):
    check = processes.switch_check(load_settings("host", env_dir))
    assert check().active is False
    admin.execute("UPDATE aisdlc.kill_switch SET active = true")
    assert check().reason == "the database latch is set"
    admin.execute("UPDATE aisdlc.kill_switch SET active = false")
    (state_dir / "kill-switch").touch()
    assert check().reason == "the file latch is set"
    (state_dir / "kill-switch").unlink()
    assert check().active is False  # each call reads again


def test_the_check_is_active_when_the_database_cannot_be_reached(env_dir, clean_database,
                                                                 monkeypatch):
    def refused(settings):
        raise processes.psycopg.OperationalError("connection refused")

    monkeypatch.setattr(processes, "connect", refused)
    found = processes.switch_check(load_settings("host", env_dir))()
    assert (found.active, found.reason) == (True, "the database latch cannot be read")


def test_the_check_leaves_no_connection_open(env_dir, clean_database, monkeypatch):
    opened = []

    def keeping(settings):
        opened.append(connect(settings))
        return opened[-1]

    monkeypatch.setattr(processes, "connect", keeping)
    processes.switch_check(load_settings("host", env_dir))()
    assert [conn.closed for conn in opened] == [True]


def test_the_dispatcher_command_needs_a_tracker_address(env_dir, clean_database, registry):
    with_tracker(env_dir, "")
    done = subprocess.run([*CLI, "dispatcher"],
                          env=os.environ | {"AISDLC_ENV_DIR": str(env_dir)},
                          capture_output=True, text=True, timeout=30)
    assert done.returncode == 1
    assert "AISDLC_TRACKER_URL" in done.stderr and "Traceback" not in done.stderr
    assert registry.read().entries == ()


@pytest.mark.parametrize("name", MODULES)
def test_a_process_command_needs_the_host_settings(tmp_path, monkeypatch, capsys, name):
    monkeypatch.setenv("AISDLC_ENV_DIR", str(tmp_path))
    assert main([name]) == 1
    assert ".env.host" in capsys.readouterr().err


@pytest.mark.parametrize("how", STOP_SIGNALS, ids=lambda s: s.name)
def test_the_signal_handlers_are_put_back(env_dir, clean_database, monkeypatch, how):
    monkeypatch.setenv("AISDLC_ENV_DIR", str(env_dir))
    monkeypatch.setattr(Supervisor, "run",
                        lambda self, stop: (os.kill(os.getpid(), how), stop.wait(10)))
    before = signal.getsignal(how)
    assert main(["worker"]) == 0
    assert signal.getsignal(how) is before


def give_up(number, frame):
    raise AssertionError("the command did not end")


def test_a_supervisor_that_fails_exits_1(env_dir, clean_database, monkeypatch, capsys):
    def fails(self, stop):
        raise OSError("the supervisor broke")

    monkeypatch.setenv("AISDLC_ENV_DIR", str(env_dir))
    monkeypatch.setattr(Supervisor, "run", fails)
    # Without this, a command that waits on for a dead supervisor would hang the tests.
    previous = signal.signal(signal.SIGALRM, give_up)
    signal.alarm(10)
    try:
        assert main(["worker"]) == 1
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)
    assert "the supervisor broke" in capsys.readouterr().err


# --- the fake tracker ----------------------------------------------------------------------

@pytest.fixture
def serve(tmp_path):
    """`fake-tracker serve` in a directory with no settings files."""
    started: list[subprocess.Popen] = []

    def factory(*args: str) -> subprocess.Popen:
        started.append(subprocess.Popen(
            [*CLI, "fake-tracker", "serve", *args], cwd=tmp_path,
            env=os.environ | {"AISDLC_ENV_DIR": str(tmp_path / "no-settings")},
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True))
        return started[-1]

    yield factory
    for process in started:
        process.kill()
        process.communicate(timeout=10)


def test_fake_tracker_serve_passes_its_flags_to_the_service(serve, tmp_path):
    store = tmp_path / "chosen.json"
    process = serve("--port", "0", "--down", "--store", str(store))
    ready, _, _ = select.select([process.stdout], [], [], 20)
    line = process.stdout.readline() if ready else ""
    assert "listening on http://" in line, line
    connection = http.client.HTTPConnection("127.0.0.1", int(line.rsplit(":", 1)[1]),
                                            timeout=10)
    try:
        connection.request("GET", "/items/a/comments")
        assert connection.getresponse().status == 503  # --down reached the service
    finally:
        connection.close()
    process.send_signal(signal.SIGINT)
    output, errors = process.communicate(timeout=20)
    assert (process.returncode, output) == (0, ""), errors


def test_fake_tracker_serve_passes_on_the_services_exit_code(serve, tmp_path):
    (tmp_path / "bad.json").write_text("not a store")
    process = serve("--port", "0", "--store", "bad.json")
    output, errors = process.communicate(timeout=20)
    assert (process.returncode, output) == (1, "")
    assert "cannot use the store" in errors


@pytest.mark.parametrize("args", [["--bogus"], ["--slow", "soon"], ["--json"]])
def test_fake_tracker_serve_rejects_what_the_service_does_not_take(serve, args):
    process = serve(*args)
    _, errors = process.communicate(timeout=20)
    assert process.returncode == 2
    assert "fake-tracker: error" in errors


def test_fake_tracker_serve_help_is_the_services_help(serve):
    process = serve("--help")
    output, _ = process.communicate(timeout=20)
    assert process.returncode == 0 and "--drop-reply" in output


@pytest.mark.parametrize("args", [["worker", "--bogus"], ["dispatcher", "extra"],
                                  ["fake-tracker"], ["fake-tracker", "bogus"]])
def test_other_commands_still_refuse_unknown_arguments(tmp_path, monkeypatch, args):
    monkeypatch.setenv("AISDLC_ENV_DIR", str(tmp_path))
    with pytest.raises(SystemExit) as ended:
        main(args)
    assert ended.value.code == 2
