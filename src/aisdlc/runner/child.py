"""The step runner's own process: `python -m aisdlc.runner.child`.

It waits for the start signal, runs one step and sends one result. The host checks all it
sends, so nothing here is a security control. It exits, with its process group, as soon as
the pipe from the executor closes.
"""

from __future__ import annotations

import importlib
import json
import os
import queue
import signal
import threading
from dataclasses import asdict, fields
from typing import BinaryIO

from aisdlc.core.types import RunSnapshot, StepResult
from aisdlc.graph.step import StepContext
from aisdlc.safety.registry import wait_for_start

# Sent whenever the step changed them, so that the host can refuse the result.
_HOST_ONLY = ("blocker", "notices", "consumes_step")


def _take_channel() -> tuple[BinaryIO, BinaryIO]:
    """Keep the two pipes for ourselves. The step's own input and output go nowhere."""
    inbound = os.fdopen(os.dup(0), "rb")
    outbound = os.fdopen(os.dup(1), "wb")
    nowhere = os.open(os.devnull, os.O_RDWR)
    os.dup2(nowhere, 0)
    os.dup2(nowhere, 1)
    os.close(nowhere)
    return inbound, outbound


def _die() -> None:
    # Only when we lead the group: otherwise it belongs to whoever started us.
    if os.getpgrp() == os.getpid():
        os.killpg(0, signal.SIGKILL)
    os._exit(1)


def _read(inbound: BinaryIO, lines: queue.Queue) -> None:
    """A thread of its own, so a closed pipe is seen even while the step is busy."""
    try:
        for line in iter(inbound.readline, b""):
            lines.put(line)
    finally:
        _die()


def _encode(result: StepResult) -> dict:
    body: dict = {
        "next_state": result.next_state, "reason": result.reason, "output": result.output,
        "actions": [{f.name: getattr(a, f.name) for f in fields(a)}
                    | {"content": dict(a.content)} for a in result.actions],
        "approval_request": None if result.approval_request is None
        else asdict(result.approval_request),
    }
    defaults = StepResult()
    for name in _HOST_ONLY:
        value = getattr(result, name)
        if value != getattr(defaults, name):
            body[name] = asdict(value) if name == "blocker" else (
                [asdict(item) for item in value] if name == "notices" else value)
    return body


def main() -> None:
    inbound, outbound = _take_channel()
    if wait_for_start(inbound) is None:
        os._exit(0)
    lines: queue.Queue = queue.Queue()
    threading.Thread(target=_read, args=(inbound, lines), daemon=True).start()

    def send(message: dict) -> None:
        outbound.write(json.dumps(message).encode() + b"\n")
        outbound.flush()

    def request(kind: str, payload: dict) -> object:
        send({"type": "request", "kind": kind, "payload": payload})
        return json.loads(lines.get())["value"]

    status = 1
    try:
        job = json.loads(lines.get())
        module, _, name = job["step"].partition(":")
        step = getattr(importlib.import_module(module), name)
        result = step(RunSnapshot(**job["snapshot"]), StepContext(request))
        send({"type": "result", "result": _encode(result)})
        status = 0
    finally:
        # Not a normal exit: the reader thread is still blocked on the pipe.
        os._exit(status)


if __name__ == "__main__":
    main()
