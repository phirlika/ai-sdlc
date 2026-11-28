"""T025: contracts/ports.md "Processes and supervision". The process registry and the
supervisor (T033), then the step runner: environment, channel and results (T034).

Real processes stand in for executors and runners. None of these tests needs the database.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest

from aisdlc.core.types import ActionSpec, ApprovalRequest, BlockerSpec, RunSnapshot, StepResult
from aisdlc.runner.host import StepFailed, StepHost
from aisdlc.safety import registry as registry_module
from aisdlc.safety.registry import (
    ProcessTableError,
    Registry,
    StartRefused,
    kill_group,
    process_start_time,
    start_process,
)
from aisdlc.safety.supervisor import Supervisor
from aisdlc.safety.switch import SwitchReader, SwitchState


def script(body: str) -> str:
    return textwrap.dedent(body)


# Waits for the start signal, then leaves a mark: the stand-in for "doing work".
MARKER_CHILD = script("""
    import sys
    from pathlib import Path
    from aisdlc.safety.registry import wait_for_start
    entry_id = wait_for_start(sys.stdin.buffer)
    if entry_id is not None:
        Path(sys.argv[1]).write_text(entry_id)
""")

SLEEPER = "import time; time.sleep(60)"

# A stand-in executor. It reports whether earlier runners were still alive when it began,
# starts one runner through the same start path, reports it and waits to be killed.
EXECUTOR = script("""
    import json, os, sys, time
    from pathlib import Path
    from aisdlc.safety.registry import Registry, start_process, wait_for_start
    from aisdlc.safety.switch import SwitchReader

    state_dir, log = Path(sys.argv[1]), Path(sys.argv[2])
    me = wait_for_start(sys.stdin.buffer)
    if me is None:
        sys.exit(0)
    earlier = []
    if log.exists():
        earlier = [json.loads(line)["runner"] for line in log.read_text().splitlines()]
    alive = []
    for pid in earlier:
        try:
            os.kill(pid, 0)
            alive.append(pid)
        except ProcessLookupError:
            pass
    runner, _ = start_process(
        Registry(state_dir), [sys.executable, "-c", "import time; time.sleep(60)"],
        kind="runner", owner=me, check_switch=SwitchReader(state_dir).file_state)
    with log.open("a") as out:
        out.write(json.dumps({"executor": os.getpid(), "id": me, "runner": runner.pid,
                              "alive_at_start": alive}) + "\\n")
    time.sleep(60)
""")


def clear() -> SwitchState:
    return SwitchState(False)


def until(condition, timeout: float = 15.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        found = condition()
        if found:
            return found
        time.sleep(0.02)
    raise AssertionError("the condition was not met in time")


def gone(pid: int) -> bool:
    """No live process with this id. A zombie counts as gone."""
    done = subprocess.run(["/bin/ps", "-o", "stat=", "-p", str(pid)],
                          capture_output=True, text=True)
    return not done.stdout.strip() or done.stdout.strip().startswith("Z")


@pytest.fixture
def registry(state_dir) -> Registry:
    return Registry(state_dir)


@pytest.fixture
def processes():
    """Every process a test starts is killed afterwards, whatever happens."""
    started: list[subprocess.Popen] = []
    yield started
    for process in started:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        process.wait(timeout=10)


@pytest.fixture
def spawn(processes):
    def factory(code: str = SLEEPER, *args: str):
        process = subprocess.Popen([sys.executable, "-c", code, *args],
                                   stdin=subprocess.PIPE, process_group=0)
        processes.append(process)
        return process

    return factory


def add(registry, process, kind="runner", owner=None):
    return registry.add(kind=kind, pid=process.pid, pgid=process.pid,
                        start_time=process_start_time(process.pid), owner=owner)


# --- one file per entry -------------------------------------------------------------------

def test_registry_has_one_file_per_entry_with_its_facts(registry, spawn, state_dir):
    first, second = spawn(), spawn()
    executor = add(registry, first, kind="executor")
    runner = add(registry, second, owner=executor.id)
    files = sorted((state_dir / "registry").iterdir())
    assert len(files) == 2
    listing = registry.read()
    assert sorted(listing.entries, key=lambda e: e.pid) == sorted(
        [executor, runner], key=lambda e: e.pid)
    assert listing.unreadable == ()
    written = json.loads((state_dir / "registry" / f"{runner.id}.json").read_text())
    assert written == {"kind": "runner", "pid": second.pid, "pgid": second.pid,
                       "start_time": runner.start_time, "owner": executor.id}


def test_registry_entry_records_the_process_start_time(registry, spawn):
    process = spawn()
    entry = add(registry, process)
    assert entry.start_time
    assert entry.start_time == process_start_time(process.pid)


def test_registry_start_time_does_not_depend_on_the_time_zone(spawn, monkeypatch):
    process = spawn()
    monkeypatch.setenv("TZ", "Pacific/Auckland")
    first = process_start_time(process.pid)
    monkeypatch.setenv("TZ", "America/Chicago")
    assert process_start_time(process.pid) == first


def test_registry_entry_is_synced_before_it_is_renamed_into_place(registry, spawn, monkeypatch):
    process = spawn()
    start = process_start_time(process.pid)
    events = []
    real_fsync, real_replace = os.fsync, os.replace
    monkeypatch.setattr(os, "fsync", lambda fd: (events.append("fsync"), real_fsync(fd))[1])
    monkeypatch.setattr(os, "replace",
                        lambda a, b: (events.append("rename"), real_replace(a, b))[1])
    registry.add(kind="runner", pid=process.pid, pgid=process.pid, start_time=start)
    # The last sync is the directory's, so the rename itself survives a crash.
    assert events[-3:] == ["fsync", "rename", "fsync"]


WRITER = script("""
    import sys
    from pathlib import Path
    from aisdlc.safety.registry import Registry
    registry = Registry(Path(sys.argv[1]))
    base = int(sys.argv[2])
    sys.stdin.readline()
    for pid in range(base, base + 50):
        registry.add(kind="runner", pid=pid, pgid=pid, start_time="x" * 4000)
""")


def test_registry_is_safe_under_concurrent_writers(registry, spawn, state_dir):
    writers = [spawn(WRITER, str(state_dir), str(base)) for base in (1000, 2000, 3000, 4000)]
    for writer in writers:
        writer.stdin.write(b"go\n")
        writer.stdin.flush()
    while any(writer.poll() is None for writer in writers):
        assert registry.read().unreadable == ()  # never a half-written entry
    assert [writer.returncode for writer in writers] == [0, 0, 0, 0]
    listing = registry.read()
    assert len(listing.entries) == 200
    assert listing.unreadable == ()


# Stops itself with the entry written and synced but not yet renamed.
FROZEN_WRITER = script("""
    import os, signal, sys
    from pathlib import Path
    from aisdlc.safety.registry import Registry
    real = os.replace
    def freeze(source, target):
        os.kill(os.getpid(), signal.SIGSTOP)
        real(source, target)
    os.replace = freeze
    Registry(Path(sys.argv[1])).add(kind="runner", pid=999, pgid=999, start_time="s")
""")


def test_registry_frozen_writer_blocks_no_reader_or_writer(registry, spawn, state_dir):
    frozen = spawn(FROZEN_WRITER, str(state_dir))
    until(lambda: os.waitpid(frozen.pid, os.WUNTRACED | os.WNOHANG)[0] == frozen.pid)
    entry = add(registry, spawn())
    listing = registry.read()
    assert listing.entries == (entry,)
    assert listing.unreadable == ()  # the unfinished temporary file is not an entry


@pytest.mark.parametrize("content", [
    "", "not json", "[]", '{"kind": "runner"}',
    '{"kind": "other", "pid": 50, "pgid": 50, "start_time": "s", "owner": null}',
    '{"kind": "runner", "pid": "50", "pgid": "50", "start_time": "s", "owner": null}',
    # A group of 0 or 1 would signal our own group or every process.
    '{"kind": "runner", "pid": 0, "pgid": 0, "start_time": "s", "owner": null}',
    '{"kind": "runner", "pid": 1, "pgid": 1, "start_time": "s", "owner": null}',
    # The start time identifies the group only through its leader.
    '{"kind": "runner", "pid": 50, "pgid": 51, "start_time": "s", "owner": null}',
    '{"kind": "runner", "pid": 50, "pgid": 50, "start_time": "", "owner": null}',
])
def test_registry_unreadable_entry_is_reported_not_skipped(registry, state_dir, content):
    (state_dir / "registry").mkdir()
    path = state_dir / "registry" / "broken.json"
    path.write_text(content)
    listing = registry.read()
    assert listing.entries == ()
    assert listing.unreadable == (path,)


def test_registry_refuses_to_record_an_entry_it_could_not_read_back(registry):
    with pytest.raises(ValueError):
        registry.add(kind="runner", pid=50, pgid=50, start_time=None)
    assert registry.read().entries == ()


# --- killing a registered group -----------------------------------------------------------

def test_registry_kill_ends_the_whole_group_then_removes_the_entry(registry, spawn, tmp_path):
    child_file = tmp_path / "grandchild"
    leader = spawn(script("""
        import subprocess, sys, time
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        open(sys.argv[1], "w").write(str(child.pid))
        time.sleep(60)
    """), str(child_file))
    until(lambda: child_file.exists() and child_file.read_text())
    grandchild = int(child_file.read_text())
    entry = add(registry, leader)
    assert kill_group(registry, entry, timeout=10)
    assert gone(leader.pid) and gone(grandchild)
    assert registry.read().entries == ()


def test_registry_kill_ends_members_left_after_the_leader_exits(registry, spawn, tmp_path):
    child_file = tmp_path / "grandchild"
    leader = spawn(script("""
        import subprocess, sys
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        open(sys.argv[1], "w").write(str(child.pid))
        sys.stdin.readline()
    """), str(child_file))
    until(lambda: child_file.exists() and child_file.read_text())
    grandchild = int(child_file.read_text())
    entry = add(registry, leader)
    leader.stdin.close()
    leader.wait(timeout=10)
    assert not gone(grandchild)
    assert kill_group(registry, entry, timeout=10)
    assert gone(grandchild)


def test_registry_kill_spares_a_reused_process_id(registry, spawn):
    process = spawn()
    entry = registry.add(kind="runner", pid=process.pid, pgid=process.pid,
                         start_time="Thu Jan  1 00:00:00 1970")
    assert kill_group(registry, entry, timeout=1)  # the recorded group is gone
    assert process.poll() is None and not gone(process.pid)
    assert registry.read().entries == ()


def test_registry_kill_keeps_the_entry_until_the_group_is_gone(registry, spawn, monkeypatch):
    process = spawn()
    entry = add(registry, process)
    monkeypatch.setattr(os, "killpg", lambda *_: None)  # a kill that does not take effect
    assert not kill_group(registry, entry, timeout=0.3)
    assert registry.read().entries == (entry,)


def test_registry_kill_never_reads_a_failed_process_listing_as_gone(registry, spawn,
                                                                    monkeypatch):
    process = spawn()
    entry = add(registry, process)
    monkeypatch.setattr(registry_module, "PS", "/usr/bin/false")
    with pytest.raises(ProcessTableError):
        kill_group(registry, entry, timeout=1)
    assert registry.read().entries == (entry,)


def test_registry_kill_never_reads_an_incomplete_process_listing_as_gone(registry, spawn,
                                                                        monkeypatch):
    entry = add(registry, spawn())
    monkeypatch.setattr(registry_module, "PS", "/usr/bin/true")  # succeeds, lists nothing
    with pytest.raises(ProcessTableError):
        kill_group(registry, entry, timeout=1)
    assert registry.read().entries == (entry,)


def test_registry_kill_never_signals_the_callers_own_group(registry, monkeypatch):
    signalled = []
    # Never let a failing safeguard reach the real test process.
    monkeypatch.setattr(os, "killpg", lambda group, _: signalled.append(group))
    own = os.getpgrp()
    entry = registry.add(kind="runner", pid=own, pgid=own,
                         start_time=process_start_time(own) or "s")
    with pytest.raises(ValueError, match="own process group"):
        kill_group(registry, entry, timeout=0.3)
    assert signalled == []


# --- the start signal ---------------------------------------------------------------------

def marker_argv(marker: Path) -> list[str]:
    return [sys.executable, "-c", MARKER_CHILD, str(marker)]


def test_start_signal_follows_the_entry_and_the_switch_check(registry, processes, tmp_path):
    marker = tmp_path / "worked"
    seen = {}

    def check() -> SwitchState:
        time.sleep(0.5)  # long enough for a child that did not wait to have acted
        seen["entries"] = registry.read().entries
        seen["worked"] = marker.exists()
        return SwitchState(False)

    process, entry = start_process(registry, marker_argv(marker), kind="runner",
                                   check_switch=check, owner="someone")
    processes.append(process)
    assert seen == {"entries": (entry,), "worked": False}
    assert (entry.kind, entry.pid, entry.pgid, entry.owner) == (
        "runner", process.pid, process.pid, "someone")
    assert process.wait(timeout=10) == 0
    assert marker.read_text() == entry.id


def test_start_signal_is_withheld_while_the_switch_is_active(registry, tmp_path, state_dir):
    marker = tmp_path / "worked"
    (state_dir / "kill-switch").touch()
    with pytest.raises(StartRefused, match="file latch"):
        start_process(registry, marker_argv(marker), kind="runner",
                      check_switch=SwitchReader(state_dir).file_state)
    assert not marker.exists()
    assert registry.read().entries == ()


def test_start_signal_is_withheld_when_the_switch_check_fails(registry, tmp_path):
    marker = tmp_path / "worked"

    def check():
        raise RuntimeError("no answer")

    with pytest.raises(RuntimeError, match="no answer"):
        start_process(registry, marker_argv(marker), kind="runner", check_switch=check)
    assert not marker.exists()
    assert registry.read().entries == ()


def test_start_signal_is_withheld_when_the_entry_cannot_be_written(registry, tmp_path,
                                                                   state_dir):
    marker = tmp_path / "worked"
    (state_dir / "registry").write_text("in the way")
    checked = []
    with pytest.raises(OSError):
        start_process(registry, marker_argv(marker), kind="runner",
                      check_switch=lambda: checked.append(1) or SwitchState(False))
    assert checked == []
    assert not marker.exists()


PARENT = script("""
    import os, signal, sys
    from pathlib import Path
    from aisdlc.safety.registry import Registry, start_process
    def die():
        os.kill(os.getpid(), signal.SIGKILL)
    start_process(Registry(Path(sys.argv[1])), [sys.executable, "-c", sys.argv[2], sys.argv[3]],
                  kind="runner", check_switch=die)
""")


def test_start_signal_never_comes_if_the_parent_dies_first(registry, tmp_path, state_dir):
    marker = tmp_path / "worked"
    done = subprocess.run(
        [sys.executable, "-c", PARENT, str(state_dir), MARKER_CHILD, str(marker)], timeout=30)
    assert done.returncode == -signal.SIGKILL
    (entry,) = registry.read().entries  # left behind, so it can still be found
    until(lambda: gone(entry.pid))  # the closed pipe ended the child
    assert not marker.exists()


@pytest.mark.parametrize("line", [b"", b"start abc", b"go abc\n", b"start \n", b"\n"])
def test_start_signal_accepts_only_a_complete_start_line(line):
    from io import BytesIO

    assert registry_module.wait_for_start(BytesIO(line)) is None


# --- the supervisor -----------------------------------------------------------------------

class Running:
    def __init__(self, supervisor: Supervisor):
        self.stop = threading.Event()
        self.thread = threading.Thread(target=supervisor.run, args=(self.stop,), daemon=True)
        self.thread.start()

    def end(self):
        self.stop.set()
        self.thread.join(timeout=20)
        assert not self.thread.is_alive()


@pytest.fixture
def supervise(registry, state_dir, tmp_path):
    log = tmp_path / "executors.jsonl"
    running: list[Running] = []

    def starts() -> list[dict]:
        if not log.exists():
            return []
        return [json.loads(line) for line in log.read_text().splitlines()]

    def factory(check_switch=None, kill_timeout=5):
        supervisor = Supervisor(
            registry, [sys.executable, "-c", EXECUTOR, str(state_dir), str(log)],
            check_switch=check_switch or SwitchReader(state_dir).file_state,
            restart_delay=0.05, kill_timeout=kill_timeout)
        running.append(Running(supervisor))
        return running[-1]

    factory.starts = starts
    yield factory
    for item in running:
        item.stop.set()
        item.thread.join(timeout=20)
    for record in starts():  # in case the supervisor under test failed to clean up
        for pid in (record["executor"], record["runner"]):
            try:
                os.killpg(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass


def test_supervisor_registers_its_executor(supervise, registry):
    supervise()
    (first,) = until(supervise.starts)
    entries = {e.kind: e for e in registry.read().entries}
    assert (entries["executor"].id, entries["executor"].pid) == (first["id"], first["executor"])
    assert entries["executor"].owner is None
    assert (entries["runner"].pid, entries["runner"].owner) == (first["runner"], first["id"])


@pytest.mark.parametrize("hung", [False, True], ids=["leftover_runner", "hung_runner"])
def test_supervisor_kills_a_killed_executors_runners_then_restarts_it(supervise, registry,
                                                                      hung):
    supervise()
    (first,) = until(supervise.starts)
    if hung:
        os.kill(first["runner"], signal.SIGSTOP)  # it cannot notice or act on anything
    os.kill(first["executor"], signal.SIGKILL)
    second = until(lambda: supervise.starts()[1:])[0]
    assert second["executor"] != first["executor"]
    assert second["alive_at_start"] == []  # gone before the new executor began
    assert gone(first["runner"])
    assert sorted(e.pid for e in registry.read().entries) == sorted(
        [second["executor"], second["runner"]])


def test_supervisor_leaves_other_executors_runners_alone(supervise, registry, spawn):
    other = spawn()
    other_entry = add(registry, other, owner="another-executor")
    supervise()
    (first,) = until(supervise.starts)
    os.kill(first["executor"], signal.SIGKILL)
    until(lambda: supervise.starts()[1:])
    assert not gone(other.pid)
    assert other_entry in registry.read().entries


def test_supervisor_does_not_restart_while_a_runner_survives(supervise, registry, monkeypatch):
    supervise(kill_timeout=0.2)
    (first,) = until(supervise.starts)
    real = os.killpg
    blocked = threading.Event()
    blocked.set()

    def killpg(group, number):
        if not (blocked.is_set() and group == first["runner"]):
            real(group, number)

    monkeypatch.setattr(os, "killpg", killpg)
    os.kill(first["executor"], signal.SIGKILL)
    time.sleep(1.5)  # several kill attempts, each past its time limit
    assert len(supervise.starts()) == 1
    # The executor's entry stays too, so the attempt can be repeated.
    assert sorted(e.pid for e in registry.read().entries) == sorted(
        [first["executor"], first["runner"]])
    blocked.clear()
    until(lambda: supervise.starts()[1:])
    assert gone(first["runner"])


def test_supervisor_starts_nothing_while_the_switch_is_active(supervise, registry, state_dir):
    latch = state_dir / "kill-switch"
    latch.touch()
    supervise()
    time.sleep(1.0)
    assert supervise.starts() == []
    latch.unlink()
    until(supervise.starts)  # continues without a manual restart


def test_supervisor_survives_a_failing_switch_check(supervise, state_dir):
    failures = [RuntimeError("the database is down")]

    def check():
        if failures:
            raise failures.pop()
        return SwitchState(False)

    supervise(check)
    until(supervise.starts)


def test_supervisor_reports_an_unreadable_entry_and_still_restarts(supervise, state_dir,
                                                                   caplog):
    supervise()
    (first,) = until(supervise.starts)
    (state_dir / "registry" / "broken.json").write_text("not json")
    os.kill(first["executor"], signal.SIGKILL)
    until(lambda: supervise.starts()[1:])
    assert "broken.json" in caplog.text
    assert (state_dir / "registry" / "broken.json").exists()


def test_supervisor_stop_ends_its_executor_and_runners(supervise, registry):
    running = supervise()
    (first,) = until(supervise.starts)
    running.end()
    assert gone(first["executor"]) and gone(first["runner"])
    assert registry.read().entries == ()


# --- the step runner (T034) ---------------------------------------------------------------

ROOT = Path(__file__).resolve().parents[2]
SNAPSHOT = RunSnapshot(run_id=7, state="planning", step_seq=2)
OWNER = "executor-under-test"

# The real child, with the repository root added so that it can import the test steps.
CHILD = script("""
    import sys
    sys.path.insert(0, sys.argv[1])
    from aisdlc.runner.child import main
    main()
""")

# A stand-in for a hostile runner: after the start signal and the job, it writes the given
# bytes, ignores everything else and stays alive unless told to close.
RAW_CHILD = script("""
    import os, sys, time
    sys.stdin.buffer.readline()
    sys.stdin.buffer.readline()
    try:
        os.write(1, bytes.fromhex(sys.argv[1]))
        if sys.argv[2] == "close":
            os._exit(0)
    except BrokenPipeError:
        pass
    time.sleep(60)
""")


def refuse_all(kind: str, payload: dict) -> object:
    raise AssertionError(f"no request expected, got {kind}")


def step(name: str) -> str:
    return f"tests.runner_steps:{name}"


@pytest.fixture
def step_host(registry, state_dir):
    def factory(command=None, **options):
        options.setdefault("check_switch", SwitchReader(state_dir).file_state)
        return StepHost(registry, owner=OWNER,
                        command=command or [sys.executable, "-c", CHILD, str(ROOT)], **options)

    return factory


def raw_command(sent: bytes, then: str = "close") -> list[str]:
    return [sys.executable, "-c", RAW_CHILD, sent.hex(), then]


def line(message: object) -> bytes:
    return json.dumps(message).encode() + b"\n"


def result_line(**fields) -> bytes:
    return line({"type": "result", "result": fields})


def failure(host: StepHost, registry, handle=refuse_all, ref="x:y") -> str:
    """The step must fail, and leave neither a registry entry nor a live runner."""
    seen = []
    check = host.check_switch

    def record():
        seen.extend(registry.read().entries)
        return check()

    host.check_switch = record
    with pytest.raises(StepFailed) as caught:
        host.run(ref, SNAPSHOT, handle)
    (entry,) = seen
    assert gone(entry.pid)
    assert registry.read().entries == ()
    return caught.value.reason


def test_runner_returns_the_step_result(step_host, registry):
    result = step_host().run(step("full_result"), SNAPSHOT, refuse_all)
    assert result == StepResult(
        next_state="awaiting_plan_approval",
        actions=(ActionSpec(kind="comment", target="item-1", content={"body": "hi"},
                            work_item_id="main", step="plan/comment", fingerprint="f1"),),
        approval_request=ApprovalRequest("plan", "f2"),
        output={"run": 7, "state": "planning", "seq": 2})
    assert registry.read().entries == ()


def test_runner_may_return_an_empty_result(step_host):
    assert step_host().run(step("nothing"), SNAPSHOT, refuse_all) == StepResult()


def test_runner_default_command_runs_the_installed_child(registry, state_dir):
    # The default child can import only installed code. This installed function takes two
    # arguments and returns a result with a blocker, which the host must refuse. Getting
    # that far shows the child started, imported the step, ran it and sent its result.
    host = StepHost(registry, owner=OWNER, check_switch=SwitchReader(state_dir).file_state)
    reason = failure(host, registry, ref="aisdlc.graph.versions:refusal_result")
    assert reason == "invalid_result"


def test_runner_builds_the_step_blocker_for_a_park(step_host):
    result = step_host().run(step("park"), SNAPSHOT, refuse_all)
    assert result == StepResult(next_state="parked", reason="needs a person",
                                blocker=BlockerSpec("step", "2", "needs a person"))


def test_runner_keeps_step_output_and_input_off_the_channel(step_host):
    result = step_host().run(step("prints"), SNAPSHOT, refuse_all)
    assert result.output == {"stdin": ""}


# --- environment and working directory ----------------------------------------------------

PLANTED = {
    "AISDLC_DB_PASSWORD": "planted-db", "AISDLC_HOST_DB_PASSWORD": "planted-host",
    "POSTGRES_PASSWORD": "planted-admin", "PGPASSWORD": "planted-pg",
    "PGSERVICEFILE": "planted-service", "AWS_SECRET_ACCESS_KEY": "planted-aws",
    "AWS_PROFILE": "planted-profile", "TRACKER_TOKEN": "planted-tracker",
    "PYTHONPATH": "/planted/path", "SOMETHING_NEW": "planted-unknown",
}


def test_runner_environment_and_directory_hold_no_credential_or_state_path(
        step_host, state_dir, monkeypatch):
    for key, value in PLANTED.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("AISDLC_STATE_DIR", str(state_dir))
    monkeypatch.setenv("LANG", "en_US.UTF-8")
    monkeypatch.chdir(state_dir)
    seen = step_host().run(step("surroundings"), SNAPSHOT, refuse_all).output
    # The last two are added by macOS and by Python's own locale handling.
    assert set(seen["env"]) <= {"LANG", "LC_ALL", "LC_CTYPE", "TZ", "HOME", "TMPDIR",
                                "__CF_USER_TEXT_ENCODING"}
    assert seen["env"]["LANG"] == "en_US.UTF-8"
    directory = Path(seen["cwd"])
    assert seen["files"] == []
    assert {Path(seen["env"]["HOME"]).resolve(), Path(seen["env"]["TMPDIR"]).resolve()} == {
        directory}
    everything = json.dumps([seen["env"], seen["cwd"], seen["argv"]])
    assert "planted" not in everything
    assert str(state_dir) not in everything and str(state_dir.resolve()) not in everything
    assert not directory.is_relative_to(state_dir.resolve())
    assert not directory.exists()  # removed with the runner


def test_runner_gets_a_new_directory_each_time(step_host):
    first = step_host().run(step("surroundings"), SNAPSHOT, refuse_all).output
    second = step_host().run(step("surroundings"), SNAPSHOT, refuse_all).output
    assert first["cwd"] != second["cwd"]
    assert first["pid"] != second["pid"]


def test_runner_has_its_own_process_group(step_host):
    seen = step_host().run(step("surroundings"), SNAPSHOT, refuse_all).output
    assert seen["pgrp"] == seen["pid"] != os.getpgrp()


def test_runner_cannot_write_to_the_executors_error_stream(step_host):
    assert step_host().run(step("surroundings"), SNAPSHOT, refuse_all).output[
        "stderr_discarded"]


# --- registration and the start signal ----------------------------------------------------

def test_runner_is_registered_to_its_executor_before_the_switch_check(step_host, registry,
                                                                      tmp_path):
    marker = tmp_path / "marker"
    seen = {}

    def check() -> SwitchState:
        time.sleep(0.5)
        seen["entries"] = registry.read().entries
        seen["worked"] = marker.exists()
        return SwitchState(False)

    def handle(kind, payload):
        seen["during"] = registry.read().entries
        return str(marker)

    step_host(check_switch=check).run(step("marks"), SNAPSHOT, handle)
    (entry,) = seen["entries"]
    assert (entry.kind, entry.owner, entry.pgid) == ("runner", OWNER, entry.pid)
    assert seen["during"] == (entry,)
    assert not seen["worked"] and marker.exists()


def test_runner_does_not_start_while_the_switch_is_active(step_host, registry, state_dir):
    (state_dir / "kill-switch").touch()
    asked = []
    with pytest.raises(StartRefused):
        step_host().run(step("marks"), SNAPSHOT, lambda *a: asked.append(a))
    assert asked == []
    assert registry.read().entries == ()


JOB = line({"type": "step", "step": step("nothing"),
            "snapshot": {"run_id": 7, "state": "planning", "step_seq": 2}})


@pytest.mark.parametrize("first", [b"go x\n", b""], ids=["wrong_line", "no_line"])
def test_runner_child_does_nothing_without_the_start_signal(first):
    done = subprocess.run([sys.executable, "-c", CHILD, str(ROOT)], input=first + JOB,
                          capture_output=True, timeout=30, process_group=0)
    assert (done.returncode, done.stdout) == (0, b"")


# Starts a child in its own group, which the child therefore does not lead, then closes
# the pipe. It survives only if the child leaves the group alone.
NOT_LEADER = script("""
    import subprocess, sys
    child = subprocess.Popen([sys.executable, "-c", sys.argv[1], sys.argv[2]],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    child.stdin.write(b"start x\\n")
    child.stdin.close()
    child.wait(timeout=20)
    print("survived")
""")


def test_runner_child_never_kills_a_group_it_does_not_lead():
    done = subprocess.run([sys.executable, "-c", NOT_LEADER, CHILD, str(ROOT)],
                          capture_output=True, text=True, timeout=30, process_group=0)
    assert done.stdout == "survived\n"


# --- requests -----------------------------------------------------------------------------

def test_runner_requests_reach_the_handler_and_replies_return(step_host):
    asked = []

    def handle(kind, payload):
        asked.append((kind, payload))
        return {"answer": len(asked)}

    result = step_host().run(step("asks"), SNAPSHOT, handle)
    assert result.output == [{"answer": 1}, {"answer": 2}, {"answer": 3}]
    assert asked == [
        ("model_call", {"prompt_version": "p1",
                        "messages": [{"role": "user", "content": "x"}],
                        "max_output_tokens": 10}),
        ("tool_call", {"name": "search", "arguments": {"query": "q"}}),
        ("artifact_read", {"ref": "plan/1"}),
    ]


class GatewayRefusal(Exception):
    pass


def test_runner_never_receives_a_refusal_from_the_handler(step_host, registry):
    def handle(kind, payload):
        raise GatewayRefusal("cap")

    with pytest.raises(GatewayRefusal):
        step_host().run(step("keeps_going_after_a_refusal"), SNAPSHOT, handle)
    assert registry.read().entries == ()


@pytest.mark.parametrize("message", [
    # Owner commands, writes and unknown requests (FR-001, FR-014, FR-017).
    {"type": "request", "kind": "approve", "payload": {"run_id": 7}},
    {"type": "request", "kind": "run_retry", "payload": {"run_id": 7}},
    {"type": "request", "kind": "kill_off", "payload": {}},
    {"type": "request", "kind": "audit_append", "payload": {"event": "x"}},
    {"type": "request", "kind": "db_write", "payload": {"sql": "x"}},
    {"type": "request", "kind": "commit_step", "payload": {}},
    {"type": "request", "kind": ["model_call"], "payload": {}},
    {"type": "owner_command", "command": "approve"},
    {"type": "audit", "entry": {}},
], ids=lambda m: f"{m['type']}-{m.get('kind', '')}")
def test_runner_unlisted_request_is_refused(step_host, registry, message):
    host = step_host(raw_command(line(message), "stay"))
    assert failure(host, registry) == "refused_request"


GOOD_MODEL_CALL = {"prompt_version": "p", "messages": [{"role": "user"}],
                   "max_output_tokens": 1}


def request(kind, payload):
    return line({"type": "request", "kind": kind, "payload": payload})


@pytest.mark.parametrize("sent", [
    b"not json\n",
    b"[]\n",
    b'"result"\n',
    b"\xff\xfe\n",
    b"{}\n",
    b'{"type": "result", "type": "result", "result": {}}\n',
    b'{"type": "result", "result": {"output": NaN}}\n',
    b'{"type": "result", "result": {"output": 1e999}}\n',
    b"[" * 100_000 + b"\n",
    result_line(output="a\x00b"),
    result_line(output={"a\x00": 1}),
    result_line(output="\ud800"),
    b'{"type": "result", "result": {}}',  # no newline: the message is not complete
    line({"type": "result"}),
    line({"type": "result", "result": {}, "role": "owner"}),
    line({"type": "request", "kind": "artifact_read"}),
    line({"type": "request", "kind": "artifact_read", "payload": {"ref": "a"},
          "role": "owner"}),
    request("artifact_read", []),
    request("artifact_read", ["ref"]),
    request("artifact_read", {}),
    request("artifact_read", {"ref": ""}),
    request("artifact_read", {"ref": 1}),
    request("artifact_read", {"ref": "a", "write": True}),
    request("tool_call", {"name": "n"}),
    request("tool_call", {"name": "", "arguments": {}}),
    request("tool_call", {"name": "n", "arguments": []}),
    request("model_call", GOOD_MODEL_CALL | {"role": "owner"}),
    request("model_call", GOOD_MODEL_CALL | {"prompt_version": ""}),
    request("model_call", GOOD_MODEL_CALL | {"messages": []}),
    request("model_call", GOOD_MODEL_CALL | {"messages": ["x"]}),
    request("model_call", GOOD_MODEL_CALL | {"messages": {"role": "user"}}),
    request("model_call", GOOD_MODEL_CALL | {"max_output_tokens": 0}),
    request("model_call", GOOD_MODEL_CALL | {"max_output_tokens": True}),
    request("model_call", GOOD_MODEL_CALL | {"max_output_tokens": 1.5}),
], ids=lambda sent: sent[:70].decode(errors="replace"))
def test_runner_malformed_message_is_refused(step_host, registry, sent):
    assert failure(step_host(raw_command(sent)), registry) == "invalid_message"


def test_runner_oversized_message_is_refused_without_waiting_for_its_end(step_host, registry):
    host = step_host(raw_command(b"x" * 5000, "stay"), max_line_bytes=1000)
    assert failure(host, registry) == "invalid_message"


@pytest.mark.parametrize("spare, accepted", [(0, True), (-1, False)],
                         ids=["at_the_limit", "one_byte_over"])
def test_runner_message_length_limit_counts_the_whole_line(step_host, spare, accepted):
    sent = result_line()
    host = step_host(raw_command(sent), max_line_bytes=len(sent) + spare)
    if accepted:
        assert host.run("x:y", SNAPSHOT, refuse_all) == StepResult()
    else:
        with pytest.raises(StepFailed, match="invalid_message"):
            host.run("x:y", SNAPSHOT, refuse_all)


@pytest.mark.parametrize("extra", [
    result_line(), request("artifact_read", {"ref": "a"}), b"x",
], ids=["second_result", "request", "stray_byte"])
def test_runner_sends_nothing_after_its_result(step_host, registry, extra):
    host = step_host(raw_command(result_line() + extra))
    assert failure(host, registry) == "invalid_message"


def test_runner_that_stops_reading_counts_as_a_crash(step_host, registry):
    # It closes after asking, so there is nowhere to send the reply.
    host = step_host(raw_command(request("artifact_read", {"ref": "a"})))

    def handle(kind, payload):
        (entry,) = registry.read().entries
        until(lambda: gone(entry.pid))
        return "x" * 1_000_000

    assert failure(host, registry, handle) == "crash"


# --- results ------------------------------------------------------------------------------

ACTION = {"kind": "comment", "target": "t", "content": {}, "work_item_id": "main",
          "step": "s", "fingerprint": "f"}
APPROVAL = {"gate": "plan", "fingerprint": "f"}


@pytest.mark.parametrize("fields", [
    # Only the executor may set these, whatever their value.
    {"blocker": {"kind": "step", "ref": "x", "reason": "r"}},
    {"blocker": None},
    {"notices": []},
    {"notices": [{"cause_key": "c", "message": "m"}]},
    {"consumes_step": True},
    {"consumes_step": False},
    {"run_id": 8},
    {"next_state": "owner"},
    {"next_state": ["planning"]},
    {"next_state": "parked"},
    {"next_state": "parked", "reason": ""},
    {"next_state": "stopped"},
    {"reason": 5},
    {"actions": {}},
    {"actions": ["x"]},
    {"actions": [list(ACTION)]},
    {"actions": [{k: v for k, v in ACTION.items() if k != "fingerprint"}]},
    {"actions": [ACTION | {"status": "delivered"}]},
    {"actions": [ACTION | {"fingerprint": ""}]},
    {"actions": [ACTION | {"target": 1}]},
    {"actions": [ACTION | {"content": "x"}]},
    # Stopping a run does not cancel notice comments, and a step must not take their keys.
    {"actions": [ACTION | {"kind": "notice_comment"}]},
    {"actions": [ACTION | {"step": "notice/notice_comment"}]},
    {"approval_request": "plan"},
    {"approval_request": list(APPROVAL)},
    {"approval_request": {"gate": "plan"}},
    {"approval_request": APPROVAL | {"status": "approved"}},
    {"approval_request": APPROVAL | {"fingerprint": ""}},
    {"approval_request": APPROVAL | {"gate": "release"}},
], ids=json.dumps)
def test_runner_invalid_result_is_rejected(step_host, registry, fields):
    host = step_host(raw_command(result_line(**fields)))
    assert failure(host, registry) == "invalid_result"


@pytest.mark.parametrize("body", [[], "x", None], ids=repr)
def test_runner_result_that_is_not_an_object_is_rejected(step_host, registry, body):
    host = step_host(raw_command(line({"type": "result", "result": body})))
    assert failure(host, registry) == "invalid_result"


@pytest.mark.parametrize("name", ["sets_blocker", "sets_notices", "sets_unconsumed"])
def test_runner_child_does_not_drop_executor_fields_silently(step_host, registry, name):
    assert failure(step_host(), registry, ref=step(name)) == "invalid_result"


def test_runner_refusal_does_not_repeat_what_the_runner_sent(step_host):
    host = step_host(raw_command(result_line(next_state="planted-text")))
    with pytest.raises(StepFailed) as caught:
        host.run("x:y", SNAPSHOT, refuse_all)
    assert "planted-text" not in str(caught.value)


# --- crashes and leftovers ----------------------------------------------------------------

@pytest.mark.parametrize("name", ["raises", "exits", "no_such_step"])
def test_runner_crash_is_a_step_failure(step_host, registry, name):
    assert failure(step_host(), registry, ref=step(name)) == "crash"


def test_runner_leftover_processes_are_ended_after_a_result(step_host):
    result = step_host().run(step("leaves_a_grandchild"), SNAPSHOT, refuse_all)
    until(lambda: gone(result.output["pid"]))


# An executor that runs one hanging step. The reply tells the step where to report.
HUNG_PARENT = script("""
    import sys
    from pathlib import Path
    from aisdlc.core.types import RunSnapshot
    from aisdlc.runner.host import StepHost
    from aisdlc.safety.registry import Registry
    from aisdlc.safety.switch import SwitchReader

    state_dir, root, pid_file, child = sys.argv[1:]
    StepHost(Registry(Path(state_dir)), owner="e",
             check_switch=SwitchReader(Path(state_dir)).file_state,
             command=[sys.executable, "-c", child, root]
             ).run("tests.runner_steps:hangs", RunSnapshot(1, "planning", 0),
                   lambda kind, payload: pid_file)
""")


def test_runner_exits_with_its_children_when_the_pipe_closes(spawn, state_dir, tmp_path):
    pid_file = tmp_path / "pids"
    parent = spawn(HUNG_PARENT, str(state_dir), str(ROOT), str(pid_file), CHILD)
    until(pid_file.exists)
    runner, grandchild = map(int, pid_file.read_text().split())
    try:
        parent.kill()  # the executor only, not its runner's group
        until(lambda: gone(runner) and gone(grandchild))
    finally:
        try:
            os.killpg(runner, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
