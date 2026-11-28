"""Steps that tests run inside a real step runner. Imported by the child process."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

from aisdlc.core.types import ActionSpec, ApprovalRequest, BlockerSpec, NoticeSpec, StepResult


def full_result(snapshot, context):
    return StepResult(
        next_state="awaiting_plan_approval",
        actions=(ActionSpec(kind="comment", target="item-1", content={"body": "hi"},
                            work_item_id="main", step="plan/comment", fingerprint="f1"),),
        approval_request=ApprovalRequest("plan", "f2"),
        output={"run": snapshot.run_id, "state": snapshot.state, "seq": snapshot.step_seq})


def park(snapshot, context):
    return StepResult(next_state="parked", reason="needs a person")


def nothing(snapshot, context):
    return StepResult()


def prints(snapshot, context):
    """Ordinary output and input must not touch the channel."""
    print("not a message", flush=True)
    os.write(1, b"nor this\n")
    return StepResult(output={"stdin": sys.stdin.read()})


def surroundings(snapshot, context):
    return StepResult(output={
        "env": dict(os.environ), "cwd": os.getcwd(), "files": os.listdir("."),
        "argv": sys.orig_argv, "pid": os.getpid(), "pgrp": os.getpgrp(),
        "stderr_discarded": os.fstat(2).st_rdev == os.stat(os.devnull).st_rdev})


def asks(snapshot, context):
    replies = [
        context.model_call(prompt_version="p1", messages=[{"role": "user", "content": "x"}],
                           max_output_tokens=10),
        context.tool_call("search", {"query": "q"}),
        context.read_artifact("plan/1"),
    ]
    return StepResult(output=replies)


def keeps_going_after_a_refusal(snapshot, context):
    try:
        context.read_artifact("secret")
    except BaseException:
        pass
    return StepResult(output="carried on")


def sets_blocker(snapshot, context):
    return StepResult(next_state="parked", reason="r",
                      blocker=BlockerSpec("rate_limit", "x", "r"))


def sets_notices(snapshot, context):
    return StepResult(notices=(NoticeSpec("c", "m"),))


def sets_unconsumed(snapshot, context):
    return StepResult(next_state="stopped", reason="r", consumes_step=False)


def raises(snapshot, context):
    raise RuntimeError("boom")


def exits(snapshot, context):
    os._exit(0)


def hangs(snapshot, context):
    """Writes its own and a grandchild's process id to the path in the artifact reply."""
    grandchild = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    path = Path(context.read_artifact("pid-file"))
    path.with_suffix(".tmp").write_text(f"{os.getpid()} {grandchild.pid}")
    path.with_suffix(".tmp").rename(path)
    time.sleep(60)


def leaves_a_grandchild(snapshot, context):
    grandchild = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                                  stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
    return StepResult(output={"pid": grandchild.pid})


def marks(snapshot, context):
    Path(context.read_artifact("marker")).write_text("worked")
    return StepResult()


def walks_to_plan_review(snapshot, context):
    target = {"received": "triaging", "triaging": "planning",
              "planning": "awaiting_plan_approval"}[snapshot.state]
    request = ApprovalRequest("plan", "f1") if target == "awaiting_plan_approval" else None
    return StepResult(next_state=target, approval_request=request)


def sleeps(snapshot, context):
    time.sleep(60)


def naps(snapshot, context):
    """Outlasts several claim renewals."""
    time.sleep(1.5)
    return StepResult()


def jumps_to_merged(snapshot, context):
    return StepResult(next_state="merged")


def reads_once(snapshot, context):
    return StepResult(output=context.read_artifact("slow"))
