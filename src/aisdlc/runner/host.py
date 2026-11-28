"""The executor's side of a step runner (contracts/ports.md "Processes and supervision",
research.md R13).

One new process per step, in its own process group, with an allow-listed environment and an
empty directory. Its only channel is JSON lines on its pipes: requests, then one result.
Everything it sends is untrusted.

This keeps host credentials out of the process. It is not a sandbox: the runner runs as
the same operating system user (FR-025).
"""

from __future__ import annotations

import json
import logging
import math
import os
import subprocess
import sys
import tempfile
from collections.abc import Callable, Sequence

from aisdlc.core import transitions
from aisdlc.core.types import ActionSpec, ApprovalRequest, BlockerSpec, RunSnapshot, StepResult
from aisdlc.graph.step import REQUEST_KINDS
from aisdlc.notices.service import COMMENT_KIND
from aisdlc.safety.registry import Registry, kill_group, start_process
from aisdlc.safety.switch import SwitchState

log = logging.getLogger(__name__)

# `-I` ignores PYTHON* variables and the user's own packages.
DEFAULT_COMMAND = (sys.executable, "-I", "-m", "aisdlc.runner.child")
# Anything not listed is withheld. HOME and TMPDIR are set to the step's own directory.
_PASSED_VARIABLES = ("LANG", "LC_ALL", "LC_CTYPE", "TZ")
MAX_LINE_BYTES = 1 << 20

# A runner may not send `blocker`, `notices` or `consumes_step`: only the host sets them.
_RESULT_FIELDS = frozenset({"next_state", "actions", "approval_request", "reason", "output"})
_ACTION_FIELDS = ("kind", "target", "content", "work_item_id", "step", "fingerprint")
# Action steps that notices use for their own keys.
_NOTICE_STEPS = "notice/"


class StepFailed(Exception):
    """The attempt failed. `reason` is one of "crash", "invalid_message",
    "refused_request" and "invalid_result". The text never repeats what the runner sent."""

    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(f"{reason}: {detail}")
        self.reason = reason


# Answers one request. An exception ends the runner and reaches the caller: a refusal is
# never returned to the step.
Handler = Callable[[str, dict], object]


class StepHost:
    def __init__(
        self, registry: Registry, *, owner: str, check_switch: Callable[[], SwitchState],
        command: Sequence[str] = DEFAULT_COMMAND, kill_timeout: float = 5.0,
        max_line_bytes: int = MAX_LINE_BYTES,
    ) -> None:
        """`owner` is the executor's own registry entry id."""
        self.registry = registry
        self.owner = owner
        self.check_switch = check_switch
        self.command = list(command)
        self.kill_timeout = kill_timeout
        self.max_line_bytes = max_line_bytes

    def run(self, step_ref: str, snapshot: RunSnapshot, handle: Handler) -> StepResult:
        """Run the step named "module:function" in a new runner and return its checked
        result.

        Raises StepFailed, StartRefused or whatever `handle` raises. There is no time limit
        here: the caller's watchdog ends a slow runner, which then shows as a crash.
        """
        with tempfile.TemporaryDirectory(prefix="aisdlc-step-") as directory:
            environment = {k: os.environ[k] for k in _PASSED_VARIABLES if k in os.environ}
            environment.update(HOME=directory, TMPDIR=directory)
            process, entry = start_process(
                self.registry, self.command, kind="runner", owner=self.owner,
                check_switch=self.check_switch, kill_timeout=self.kill_timeout,
                stdout=subprocess.PIPE,
                # Not inherited: the executor's log must not be writable from a runner.
                stderr=subprocess.DEVNULL, env=environment, cwd=directory)
            try:
                _send(process, {"type": "step", "step": step_ref, "snapshot": {
                    "run_id": snapshot.run_id, "state": snapshot.state,
                    "step_seq": snapshot.step_seq}})
                return self._converse(process, snapshot, handle)
            finally:
                self._end(process, entry)

    def _converse(self, process: subprocess.Popen, snapshot: RunSnapshot,
                  handle: Handler) -> StepResult:
        while True:
            message = self._receive(process)
            kind = message.get("type")
            if kind == "result":
                _keys(message, {"type", "result"}, "a result message")
                # Nothing may follow. This ends when the runner closes its side.
                if process.stdout.read(1):
                    raise StepFailed("invalid_message", "something followed the result")
                return _result(message["result"], snapshot)
            if kind != "request":
                if isinstance(kind, str):
                    raise StepFailed("refused_request", "unknown message type")
                raise StepFailed("invalid_message", "a message needs a type")
            _keys(message, {"type", "kind", "payload"}, "a request")
            wanted = message["kind"]
            if not isinstance(wanted, str) or wanted not in REQUEST_KINDS:
                raise StepFailed("refused_request", "a step may not make this request")
            payload = _payload(wanted, message["payload"])
            _send(process, {"type": "reply", "value": handle(wanted, payload)})

    def _receive(self, process: subprocess.Popen) -> dict:
        line = process.stdout.readline(self.max_line_bytes + 1)
        if len(line) > self.max_line_bytes:
            raise StepFailed("invalid_message", "a message is too long")
        if not line:
            raise StepFailed("crash", "the runner ended without a result")
        if not line.endswith(b"\n"):
            raise StepFailed("invalid_message", "a message is incomplete")
        try:
            message = json.loads(
                line.decode(), object_pairs_hook=_object, parse_constant=_refuse_number,
                parse_float=_finite)
            _check_text(message)
        except (ValueError, RecursionError):
            raise StepFailed("invalid_message", "a message is not valid JSON") from None
        if not isinstance(message, dict):
            raise StepFailed("invalid_message", "a message must be an object")
        return message

    def _end(self, process: subprocess.Popen, entry) -> None:
        # The group first: until the runner is collected, its id cannot be reused.
        if not kill_group(self.registry, entry, timeout=self.kill_timeout):
            log.error("runner %s could not be ended; its entry stays", entry.id)
        try:
            process.wait(timeout=self.kill_timeout)
        except subprocess.TimeoutExpired:
            pass  # the entry stays for `kill on` to find
        for pipe in (process.stdin, process.stdout):
            try:
                pipe.close()
            except OSError:
                pass  # the runner closed its end with bytes still unsent


def _send(process: subprocess.Popen, message: dict) -> None:
    line = json.dumps(message, allow_nan=False).encode() + b"\n"
    try:
        process.stdin.write(line)
        process.stdin.flush()
    except OSError:
        raise StepFailed("crash", "the runner stopped reading") from None


# --- reading what the runner sent ---------------------------------------------------------

def _object(pairs: list) -> dict:
    found = dict(pairs)
    if len(found) != len(pairs):
        raise ValueError("a key is repeated")
    return found


def _refuse_number(text: str) -> float:
    raise ValueError("not a JSON number")


def _finite(text: str) -> float:
    number = float(text)
    if not math.isfinite(number):
        raise ValueError("a number is too large")
    return number


def _check_text(value: object) -> None:
    """The database cannot store a null character or half of a surrogate pair."""
    if isinstance(value, str):
        if "\x00" in value:
            raise ValueError("text has a null character")
        value.encode()  # raises on a lone surrogate
    elif isinstance(value, dict):
        for key, item in value.items():
            _check_text(key)
            _check_text(item)
    elif isinstance(value, list):
        for item in value:
            _check_text(item)


def _keys(value: dict, expected: set, what: str, reason: str = "invalid_message") -> None:
    if set(value) != set(expected):
        raise StepFailed(reason, f"{what} has the wrong fields")


def _name(value: object) -> bool:
    return isinstance(value, str) and value != ""


_PAYLOADS: dict[str, dict[str, Callable[[object], bool]]] = {
    "model_call": {
        "prompt_version": _name,
        "messages": lambda v: isinstance(v, list) and bool(v)
        and all(isinstance(item, dict) for item in v),
        "max_output_tokens": lambda v: type(v) is int and v > 0,
    },
    "tool_call": {"name": _name, "arguments": lambda v: isinstance(v, dict)},
    "artifact_read": {"ref": _name},
}


def _payload(kind: str, payload: object) -> dict:
    checks = _PAYLOADS[kind]
    if not isinstance(payload, dict):
        raise StepFailed("invalid_message", f"the {kind} payload must be an object")
    _keys(payload, set(checks), f"the {kind} payload")
    if not all(valid(payload[key]) for key, valid in checks.items()):
        raise StepFailed("invalid_message", f"the {kind} payload has an invalid value")
    return payload


def _invalid(why: str) -> StepFailed:
    return StepFailed("invalid_result", why)


def _result(body: object, snapshot: RunSnapshot) -> StepResult:
    """The result `commit_step` will see. It still checks the move itself."""
    if not isinstance(body, dict):
        raise _invalid("the result must be an object")
    if set(body) - _RESULT_FIELDS:
        raise _invalid("the result has a field that a step may not send")
    target, reason = body.get("next_state"), body.get("reason")
    if target is not None and not (isinstance(target, str) and target in transitions.STATES):
        raise _invalid("next_state is not a run state")
    if reason is not None and not isinstance(reason, str):
        raise _invalid("reason must be text")
    if target in ("parked", "stopped") and not reason:
        raise _invalid("parking and stopping need a reason")
    actions = body.get("actions", [])
    if not isinstance(actions, list):
        raise _invalid("actions must be a list")
    blocker = None
    if target == "parked":
        blocker = BlockerSpec("step", str(snapshot.step_seq), reason)
    return StepResult(
        next_state=target, reason=reason, blocker=blocker, output=body.get("output"),
        actions=tuple(_action(item) for item in actions),
        approval_request=_approval(body.get("approval_request")))


def _action(item: object) -> ActionSpec:
    if not isinstance(item, dict):
        raise _invalid("an action must be an object")
    _keys(item, set(_ACTION_FIELDS), "an action", "invalid_result")
    if not isinstance(item["content"], dict):
        raise _invalid("action content must be an object")
    if not all(_name(item[key]) for key in _ACTION_FIELDS if key != "content"):
        raise _invalid("an action field must be non-empty text")
    # A stopped run still sends notice comments, so only the host may create them.
    if item["kind"] == COMMENT_KIND or item["step"].startswith(_NOTICE_STEPS):
        raise _invalid("only the host may create a notice comment")
    return ActionSpec(**item)


def _approval(item: object) -> ApprovalRequest | None:
    if item is None:
        return None
    if not isinstance(item, dict):
        raise _invalid("an approval request must be an object")
    _keys(item, {"gate", "fingerprint"}, "an approval request", "invalid_result")
    if item["gate"] not in tuple(transitions.WAITING.values()) or not _name(item["fingerprint"]):
        raise _invalid("the approval request is not valid")
    return ApprovalRequest(**item)
