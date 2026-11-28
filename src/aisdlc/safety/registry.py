"""The process registry and the start signal (contracts/ports.md "Processes and
supervision").

One file per executor, runner or environment, each written to a temporary name, synced and
renamed. No lock is shared, so a frozen process cannot block a reader. Nothing here needs
the database.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import BinaryIO

from aisdlc.safety.switch import SwitchState

DIRECTORY_NAME = "registry"
KINDS = ("executor", "runner", "environment")
_START = b"start "
PS = "/bin/ps"


class ProcessTableError(OSError):
    """The process list could not be read, so no process may be assumed gone."""


class StartRefused(Exception):
    """The new process was ended before it was told to start."""


@dataclass(frozen=True)
class Entry:
    id: str
    kind: str
    pid: int
    pgid: int
    start_time: str
    owner: str | None = None  # the entry id of the owning executor


@dataclass(frozen=True)
class Listing:
    entries: tuple[Entry, ...]
    # Callers must report these: each may stand for a live process.
    unreadable: tuple[Path, ...]


@dataclass(frozen=True)
class _Process:
    pid: int
    pgid: int
    exited: bool  # a zombie: it has ended and only waits to be collected
    start_time: str


def _processes() -> dict[int, _Process]:
    # `lstart` is text in the local time zone and language, so both are fixed.
    environment = {"TZ": "UTC", "LC_ALL": "C"}
    try:
        done = subprocess.run(
            [PS, "-A", "-o", "pid=,pgid=,stat=,lstart="], env=environment,
            capture_output=True, text=True, timeout=10, check=True)
    except (OSError, subprocess.SubprocessError) as error:
        raise ProcessTableError("the process list cannot be read") from error
    found = {}
    for line in done.stdout.splitlines():
        pid, pgid, state, started = line.split(maxsplit=3)
        found[int(pid)] = _Process(int(pid), int(pgid), state.startswith("Z"),
                                   " ".join(started.split()))
    if os.getpid() not in found:
        raise ProcessTableError("the process list is incomplete")
    return found


def process_start_time(pid: int) -> str | None:
    """To the second. None if there is no such process."""
    process = _processes().get(pid)
    return None if process is None else process.start_time


def _validate(entry: Entry) -> Entry:
    valid = (
        entry.kind in KINDS
        and type(entry.pid) is int and type(entry.pgid) is int
        # 0 and 1 would signal our own group or every process.
        and entry.pid > 1
        # The start time identifies a group only through its leader.
        and entry.pgid == entry.pid
        and isinstance(entry.start_time, str) and entry.start_time != ""
        and (entry.owner is None or isinstance(entry.owner, str))
    )
    if not valid:
        raise ValueError("not a valid registry entry")
    return entry


def new_entry_id(kind: str) -> str:
    return f"{kind}-{uuid.uuid4().hex}"


class Registry:
    def __init__(self, state_dir: Path) -> None:
        self.directory = Path(state_dir) / DIRECTORY_NAME

    def _path(self, entry_id: str) -> Path:
        return self.directory / f"{entry_id}.json"

    def add(self, *, kind: str, pid: int, pgid: int, start_time: str,
            owner: str | None = None, entry_id: str | None = None) -> Entry:
        entry = _validate(Entry(entry_id or new_entry_id(kind), kind, pid, pgid,
                                start_time, owner))
        record = asdict(entry)
        del record["id"]  # the file name is the id
        # The state directory itself must exist: a missing one is a fault to report.
        self.directory.mkdir(mode=0o700, exist_ok=True)
        temporary = self.directory / f".{entry.id}.tmp"
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w") as out:
            json.dump(record, out)
            out.flush()
            os.fsync(out.fileno())
        os.replace(temporary, self._path(entry.id))
        self._sync_directory()
        return entry

    def _sync_directory(self) -> None:
        descriptor = os.open(self.directory, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    def read(self) -> Listing:
        """Raises OSError if the directory exists but cannot be listed."""
        try:
            names = sorted(os.listdir(self.directory))
        except FileNotFoundError:
            return Listing((), ())  # nothing has been registered yet
        entries, unreadable = [], []
        for name in names:
            if name.startswith("."):
                continue  # still being written; its process has not been told to start
            path = self.directory / name
            try:
                record = json.loads(path.read_text())
                entries.append(_validate(Entry(id=path.stem, **record)))
            except FileNotFoundError:
                continue  # removed since the listing
            except (OSError, ValueError, TypeError):
                unreadable.append(path)
        return Listing(tuple(entries), tuple(unreadable))

    def remove(self, entry: Entry) -> None:
        """Call only once the entry's process group is confirmed gone."""
        self._path(entry.id).unlink(missing_ok=True)


def _live_members(entry: Entry) -> list[int]:
    processes = _processes()
    leader = processes.get(entry.pid)
    if leader is not None and not leader.exited and leader.start_time != entry.start_time:
        # The id was reused. An id is not reused while its group has members, so ours is gone.
        return []
    return [p.pid for p in processes.values() if p.pgid == entry.pgid and not p.exited]


def kill_group(registry: Registry, entry: Entry, *, timeout: float) -> bool:
    """Force-kill an entry's process group. True once it is gone and the entry removed;
    False if it outlives the time limit, and the entry then stays."""
    if entry.pgid == os.getpgrp():
        raise ValueError("refusing to kill our own process group")
    deadline = time.monotonic() + timeout
    while _live_members(entry):
        try:
            os.killpg(entry.pgid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass  # the listing, not the signal, decides whether the group is gone
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.02)
    registry.remove(entry)
    return True


def start_process(
    registry: Registry, argv: Sequence[str], *, kind: str,
    check_switch: Callable[[], SwitchState], owner: str | None = None,
    kill_timeout: float = 5.0, **popen: object,
) -> tuple[subprocess.Popen, Entry]:
    """Start a child in its own process group. In this order: write its entry, check the
    switch, send the start signal.

    The child must call `wait_for_start` before it does anything. Its stdin stays open for
    the caller; if the caller dies first, the closed pipe ends the child.
    """
    process = subprocess.Popen(list(argv), stdin=subprocess.PIPE, process_group=0, **popen)
    entry = None
    try:
        started = process_start_time(process.pid)
        if started is None:
            raise StartRefused("the new process ended before it was registered")
        entry = registry.add(kind=kind, pid=process.pid, pgid=process.pid,
                             start_time=started, owner=owner)
        state = check_switch()
        if state.active:
            raise StartRefused(f"the kill switch is active: {state.reason}")
        try:
            process.stdin.write(_START + entry.id.encode() + b"\n")
            process.stdin.flush()
        except OSError as error:
            raise StartRefused("the new process ended before the start signal") from error
    except BaseException:
        _abandon(registry, process, entry, kill_timeout)
        raise
    return process, entry


def _abandon(registry: Registry, process: subprocess.Popen, entry: Entry | None,
             timeout: float) -> None:
    # The child has not started, so it has no children of its own to look for.
    try:
        process.stdin.close()
    except OSError:
        pass
    process.kill()
    try:
        process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        return  # the entry stays for `kill on` to find
    if entry is not None:
        registry.remove(entry)


def wait_for_start(stream: BinaryIO) -> str | None:
    """Block until the parent says to start. Returns this process's entry id, or None if
    the pipe closed or sent anything else, and the process must then exit."""
    line = stream.readline()
    if not (line.startswith(_START) and line.endswith(b"\n")):
        return None
    return line[len(_START):-1].decode(errors="replace") or None
