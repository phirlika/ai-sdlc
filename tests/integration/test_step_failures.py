"""T026: contracts/ports.md "Step failures" (FR-026). The rows that need the model gateway
are tested with it (T059).

Most tests stand in for the step runner. Those that say "real" use a runner process, and
those that kill or exit an executor run one in a process of its own.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import textwrap
import time

import psycopg
import pytest

from aisdlc.audit.anchor import Anchor
from aisdlc.core import owner_actions
from aisdlc.core.commit import CommitContext, CommitRefused
from aisdlc.core.config import Limits
from aisdlc.core.types import BlockerSpec, StepResult
from aisdlc.graph import build
from aisdlc.runner.host import StepFailed, StepHost
from aisdlc.safety.registry import Registry, StartRefused
from aisdlc.safety.watchdog import EXIT_TIME_LIMIT, Watchdog
from aisdlc.worker.attempts import StepAttempts
from tests.conftest import ROOT
from tests.integration.test_step_runner import CHILD, refuse_all

pytestmark = pytest.mark.integration

OWNER = "executor-under-test"


def never_exit(status: int) -> None:
    raise AssertionError(f"the executor would have exited with {status}")


@pytest.fixture
def registry(state_dir) -> Registry:
    return Registry(state_dir)


@pytest.fixture
def make_attempts(host, flows, registry, open_connection):
    def factory(claim, run_step, *, handle=refuse_all, time_limit=60, limits=None,
                ctx=None, conn=None) -> StepAttempts:
        watchdog = Watchdog(registry, OWNER, time_limit=time_limit, interval=0.05, grace=30,
                            exit=never_exit)
        return StepAttempts(
            conn or host, ctx or flows.ctx("worker"), claim, limits=limits or Limits(),
            run_step=run_step, handle=handle, watchdog=watchdog,
            connect=lambda: open_connection("host"))

    return factory


@pytest.fixture
def real_runner(registry, switch):
    return StepHost(registry, owner=OWNER, check_switch=switch.file_state,
                    command=[sys.executable, "-c", CHILD, str(ROOT)]).run


class Fake:
    """Stands in for the step runner: each call takes the next outcome."""

    def __init__(self, *outcomes) -> None:
        self.outcomes = list(outcomes)
        self.calls = 0
        self.during = lambda: None

    def __call__(self, ref, snapshot, handle):
        self.calls += 1
        self.during()
        found = self.outcomes.pop(0) if len(self.outcomes) > 1 else self.outcomes[0]
        if isinstance(found, BaseException):
            raise found
        return found


def crash() -> StepFailed:
    return StepFailed("crash", "the runner ended without a result")


FORWARD = StepResult(next_state="triaging")


def perform(attempts, flows, run_id, ref="tests.runner_steps:nothing") -> None:
    run = flows.run(run_id)
    attempts.perform(ref, build.RunSnapshot(run_id, run["state"], run["step_seq"]))


def rows(flows, run_id) -> list[tuple]:
    return [(a["step_seq"], a["outcome"], a["reason"])
            for a in flows.rows("step_attempt", run_id)]


def results(host, run_id) -> list[dict]:
    return host.execute(
        "SELECT * FROM aisdlc.step_result WHERE run_id = %s", (run_id,)).fetchall()


def notices(flows, run_id) -> list[dict]:
    return flows.rows("notice", run_id)


def started(flows):
    run_id = flows.new_run()
    return run_id, flows.claim(run_id)


def seed(host, claim, outcome, count, step_seq=0) -> None:
    for _ in range(count):
        host.execute(
            "INSERT INTO aisdlc.step_attempt (run_id, step_seq, claim_token, outcome)"
            " VALUES (%s, %s, %s, %s)", (claim.run_id, step_seq, claim.claim_token, outcome))


def expire_lease(host, claim) -> None:
    host.execute("UPDATE aisdlc.job SET lease_expires_at = clock_timestamp()"
                 " - interval '1 second' WHERE id = %s", (claim.job_id,))


# --- a committed result -------------------------------------------------------------------

def test_step_failure_none_marks_the_attempt_succeeded_with_the_commit(flows, make_attempts):
    run_id, claim = started(flows)
    perform(make_attempts(claim, Fake(FORWARD)), flows, run_id)
    assert rows(flows, run_id) == [(0, "succeeded", None)]
    assert flows.run(run_id)["state"] == "triaging"
    assert notices(flows, run_id) == []


def test_step_failure_attempt_is_written_before_the_runner_starts(flows, make_attempts):
    run_id, claim = started(flows)
    steps = Fake(FORWARD)
    seen = []
    steps.during = lambda: seen.extend(rows(flows, run_id))
    perform(make_attempts(claim, steps), flows, run_id)
    assert seen == [(0, None, None)]


# --- failed attempts ----------------------------------------------------------------------

def test_step_failure_is_retried_under_the_same_step_number(flows, make_attempts):
    run_id, claim = started(flows)
    steps = Fake(crash(), crash(), FORWARD)
    perform(make_attempts(claim, steps), flows, run_id)
    assert rows(flows, run_id) == [(0, "failed", "crash"), (0, "failed", "crash"),
                                   (0, "succeeded", None)]
    assert flows.run(run_id)["state"] == "triaging"
    assert notices(flows, run_id) == []


@pytest.mark.parametrize(("outcome", "recorded"), [
    (StepFailed("crash", "x"), "crash"),
    (StepFailed("invalid_message", "x"), "invalid_message"),
    (StepFailed("refused_request", "x"), "refused_request"),
    (StepFailed("invalid_result", "x"), "invalid_result"),
    (StepResult(next_state="merged"), "disallowed_move"),
    (StepResult(next_state="awaiting_plan_approval"), "invalid_result"),
], ids=["crash", "invalid_message", "refused_request", "invalid_result", "disallowed_move",
        "refused_by_commit"])
def test_step_failure_three_times_parks_and_the_next_run_proceeds(
        flows, make_attempts, outcome, recorded):
    run_id, claim = started(flows)
    next_run = flows.new_run()
    steps = Fake(outcome)
    perform(make_attempts(claim, steps), flows, run_id)
    assert steps.calls == 3
    assert rows(flows, run_id) == [(0, "failed", recorded)] * 3
    run = flows.run(run_id)
    assert (run["state"], run["parked_from"], run["step_seq"]) == ("parked", "received", 0)
    assert recorded in run["reason"]
    assert flows.open_blockers(run_id) == ["step_failure"]
    (notice,) = notices(flows, run_id)
    assert recorded in notice["message"]
    assert flows.open_jobs(run_id) == []
    assert flows.claim(next_run).run_id == next_run


def test_step_failure_text_from_a_runner_is_not_repeated(flows, make_attempts):
    run_id, claim = started(flows)
    perform(make_attempts(claim, Fake(StepFailed("crash", "SENT-BY-RUNNER"))), flows, run_id)
    (notice,) = notices(flows, run_id)
    assert "SENT-BY-RUNNER" not in notice["message"] + flows.run(run_id)["reason"]


def test_step_failure_limit_is_configurable(flows, make_attempts):
    run_id, claim = started(flows)
    steps = Fake(crash())
    perform(make_attempts(claim, steps, limits=Limits(step_failure_limit=2)), flows, run_id)
    assert steps.calls == 2 and flows.run(run_id)["state"] == "parked"


def test_step_failure_counts_each_step_on_its_own(host, flows, make_attempts):
    run_id, claim = started(flows)
    seed(host, claim, "failed", 2, step_seq=7)
    steps = Fake(crash(), crash(), FORWARD)
    perform(make_attempts(claim, steps), flows, run_id)
    assert flows.run(run_id)["state"] == "triaging"


def test_step_failure_resume_grants_new_attempts_and_a_new_notice(
        owner, flows, make_attempts):
    run_id, claim = started(flows)
    perform(make_attempts(claim, Fake(crash())), flows, run_id)
    owner_actions.resume(owner, flows.ctx("owner"), run_id)
    again = flows.claim(run_id)
    steps = Fake(crash())
    perform(make_attempts(again, steps), flows, run_id)
    assert steps.calls == 3
    assert flows.run(run_id)["state"] == "parked"
    assert len(notices(flows, run_id)) == 2
    owner_actions.resume(owner, flows.ctx("owner"), run_id)
    perform(make_attempts(flows.claim(run_id), Fake(FORWARD)), flows, run_id)
    assert flows.run(run_id)["state"] == "triaging"


# --- the second limit ---------------------------------------------------------------------

@pytest.mark.parametrize("outcome", [None, "abandoned"], ids=["empty", "abandoned"])
def test_step_failure_ten_starts_without_an_outcome_park_before_another(
        host, flows, make_attempts, outcome):
    run_id, claim = started(flows)
    seed(host, claim, outcome, 10)
    steps = Fake(FORWARD)
    perform(make_attempts(claim, steps), flows, run_id)
    assert steps.calls == 0
    assert len(flows.rows("step_attempt", run_id)) == 10
    assert flows.open_blockers(run_id) == ["step_failure"]
    assert len(notices(flows, run_id)) == 1 and flows.open_jobs(run_id) == []


def test_step_failure_nine_starts_without_an_outcome_add_no_failure(
        host, flows, make_attempts):
    run_id, claim = started(flows)
    seed(host, claim, None, 5)
    seed(host, claim, "abandoned", 4)
    seed(host, claim, "failed", 2)
    perform(make_attempts(claim, Fake(FORWARD)), flows, run_id)
    assert flows.run(run_id)["state"] == "triaging"


def test_step_failure_reset_rows_count_towards_neither_limit(
        host, owner, flows, make_attempts):
    run_id, claim = started(flows)
    seed(host, claim, None, 10)
    seed(host, claim, "failed", 3)
    owner.execute("UPDATE aisdlc.step_attempt SET reset_at = clock_timestamp()")
    perform(make_attempts(claim, Fake(FORWARD)), flows, run_id)
    assert flows.run(run_id)["state"] == "triaging"


# --- abandoned: nothing is committed from the step ----------------------------------------

def stop_run(owner, flows, run_id):
    owner_actions.stop(owner, flows.ctx("owner"), run_id, reason="enough")


@pytest.mark.parametrize("outcome", [FORWARD, crash()], ids=["result", "crash"])
@pytest.mark.parametrize(("change", "refusal"), [
    ("stopped", "bad_claim"), ("taken_over", "bad_claim"), ("expired", "lease_expired"),
    ("moved", "snapshot_changed"),
])
def test_step_failure_is_not_counted_when_the_executor_lost_the_step(
        host, owner, flows, make_attempts, outcome, change, refusal):
    run_id, claim = started(flows)
    steps = Fake(outcome)

    def during():
        if change == "stopped":
            stop_run(owner, flows, run_id)
        elif change == "taken_over":
            expire_lease(host, claim)
            flows.claim(run_id)
        elif change == "expired":
            expire_lease(host, claim)
        else:
            host.execute("UPDATE aisdlc.run SET step_seq = step_seq + 1 WHERE id = %s",
                         (run_id,))

    steps.during = during
    attempts = make_attempts(claim, steps)
    with pytest.raises(CommitRefused) as caught:
        attempts.perform("m:f", build.RunSnapshot(run_id, "received", 0))
    assert caught.value.reason == refusal
    assert steps.calls == 1
    assert rows(flows, run_id) == [(0, "abandoned", refusal)]
    assert results(host, run_id) == []
    assert notices(flows, run_id) == []


@pytest.mark.parametrize("outcome", [FORWARD, crash()], ids=["result", "crash"])
def test_step_failure_is_not_counted_when_the_run_is_parked_mid_step(
        flows, make_attempts, outcome):
    run_id, claim = started(flows)
    action_id = flows.add_action(claim)
    steps = Fake(outcome)
    steps.during = lambda: flows.set_aside(run_id, action_id)
    with pytest.raises(CommitRefused, match="bad_claim"):
        perform(make_attempts(claim, steps), flows, run_id)
    assert rows(flows, run_id) == [(1, "abandoned", "bad_claim")]
    assert flows.open_blockers(run_id) == ["set_aside_action"]


def test_step_failure_no_attempt_is_written_without_a_valid_claim(
        host, flows, make_attempts):
    run_id, claim = started(flows)
    expire_lease(host, claim)
    steps = Fake(FORWARD)
    with pytest.raises(CommitRefused, match="lease_expired"):
        perform(make_attempts(claim, steps), flows, run_id)
    assert steps.calls == 0 and flows.rows("step_attempt", run_id) == []


# --- left empty ---------------------------------------------------------------------------

def test_step_failure_no_attempt_is_written_while_the_switch_is_active(
        flows, make_attempts, state_dir):
    run_id, claim = started(flows)
    (state_dir / "kill-switch").touch()
    steps = Fake(FORWARD)
    with pytest.raises(CommitRefused, match="switch_active"):
        perform(make_attempts(claim, steps), flows, run_id)
    assert steps.calls == 0 and flows.rows("step_attempt", run_id) == []


@pytest.mark.parametrize("outcome", [FORWARD, crash()], ids=["result", "crash"])
def test_step_failure_is_not_counted_once_the_switch_is_active(
        flows, make_attempts, state_dir, outcome):
    # `kill on` ends runners itself, which the executor sees as a crash.
    run_id, claim = started(flows)
    steps = Fake(outcome)
    steps.during = (state_dir / "kill-switch").touch
    with pytest.raises(CommitRefused, match="switch_active"):
        perform(make_attempts(claim, steps), flows, run_id)
    assert steps.calls == 1
    assert rows(flows, run_id) == [(0, None, None)]
    assert flows.run(run_id)["state"] == "received"


@pytest.mark.parametrize("error", [StartRefused("the switch is on"), KeyError("handler")],
                         ids=["start_refused", "unexpected"])
def test_step_failure_is_not_counted_for_an_error_with_no_row_in_the_table(
        flows, make_attempts, error):
    run_id, claim = started(flows)
    steps = Fake(error)
    with pytest.raises(type(error)):
        perform(make_attempts(claim, steps), flows, run_id)
    assert steps.calls == 1 and rows(flows, run_id) == [(0, None, None)]


def test_step_failure_is_not_counted_when_the_audit_log_is_unavailable(
        flows, make_attempts, switch, clock, tmp_path):
    run_id, claim = started(flows)
    ctx = CommitContext(switch, Anchor(tmp_path), clock, role="worker")  # a directory
    steps = Fake(FORWARD)
    with pytest.raises(OSError):
        perform(make_attempts(claim, steps, ctx=ctx), flows, run_id)
    assert steps.calls == 1 and rows(flows, run_id) == [(0, None, None)]
    assert flows.run(run_id)["state"] == "received"


@pytest.mark.parametrize("outcome", [FORWARD, crash()], ids=["result", "crash"])
def test_step_failure_is_not_counted_when_the_database_is_unavailable(
        admin, host, flows, open_connection, make_attempts, outcome):
    run_id, claim = started(flows)
    lost = open_connection("host")  # the executor's own, so the test can still read
    steps = Fake(outcome)
    steps.during = lambda: admin.execute(
        "SELECT pg_terminate_backend(%s, 5000)", (lost.info.backend_pid,))
    with pytest.raises(psycopg.OperationalError):
        perform(make_attempts(claim, steps, conn=lost), flows, run_id)
    assert steps.calls == 1 and rows(flows, run_id) == [(0, None, None)]
    assert results(host, run_id) == [] and flows.run(run_id)["state"] == "received"
    # The job is reclaimed later, and the lost start is not a failure.
    perform(make_attempts(reclaim(host, flows, claim), Fake(FORWARD)), flows, run_id)
    assert rows(flows, run_id) == [(0, None, None), (0, "succeeded", None)]


# --- the time limit -----------------------------------------------------------------------

def test_step_failure_for_a_result_that_arrives_after_the_time_limit(flows, make_attempts):
    run_id, claim = started(flows)
    steps = Fake(FORWARD)
    steps.during = lambda: time.sleep(0.4)
    perform(make_attempts(claim, steps, time_limit=0.2), flows, run_id)
    assert rows(flows, run_id) == [(0, "failed", "time_limit")] * 3
    assert flows.run(run_id)["state"] == "parked"


def test_step_failure_when_no_call_may_start_after_the_time_limit(flows, make_attempts):
    run_id, claim = started(flows)
    made = []

    def slow_then_asks(ref, snapshot, handle):
        time.sleep(0.4)
        handle("artifact_read", {"ref": "a"})
        return FORWARD

    attempts = make_attempts(claim, slow_then_asks, time_limit=0.2,
                             handle=lambda *a: made.append(a))
    perform(attempts, flows, run_id)
    assert made == []
    assert rows(flows, run_id) == [(0, "failed", "time_limit")] * 3


def test_step_failure_replies_reach_the_step_within_the_time_limit(
        flows, make_attempts, real_runner):
    run_id, claim = started(flows)
    attempts = make_attempts(claim, real_runner, handle=lambda kind, payload: "content")
    perform(attempts, flows, run_id, "tests.runner_steps:reads_once")
    assert rows(flows, run_id) == [(0, "succeeded", None)]
    assert flows.run(run_id)["step_seq"] == 1


# --- real runners: crash, hang and invalid output -----------------------------------------

@pytest.mark.parametrize(("step", "time_limit", "recorded"), [
    ("exits", 60, "crash"),
    ("raises", 60, "crash"),
    ("sleeps", 1.5, "time_limit"),
    ("sets_notices", 60, "invalid_result"),
    ("jumps_to_merged", 60, "disallowed_move"),
])
def test_step_failure_real_runner_parks_after_three_and_the_next_run_proceeds(
        flows, make_attempts, real_runner, registry, step, time_limit, recorded):
    run_id, claim = started(flows)
    next_run = flows.new_run()
    attempts = make_attempts(claim, real_runner, time_limit=time_limit)
    perform(attempts, flows, run_id, f"tests.runner_steps:{step}")
    assert rows(flows, run_id) == [(0, "failed", recorded)] * 3
    assert flows.open_blockers(run_id) == ["step_failure"]
    assert registry.read().entries == ()
    assert flows.claim(next_run).run_id == next_run


# --- a step that asks to park -------------------------------------------------------------

def test_step_failure_is_not_a_step_that_asks_to_park(flows, make_attempts):
    run_id, claim = started(flows)
    asked = StepResult(next_state="parked", reason="SENT-BY-STEP",
                       blocker=BlockerSpec("step", "0", "SENT-BY-STEP"))
    perform(make_attempts(claim, Fake(asked)), flows, run_id)
    assert rows(flows, run_id) == [(0, "succeeded", None)]
    assert flows.run(run_id)["state"] == "parked"
    assert flows.run(run_id)["step_seq"] == 1
    # The host adds the notice. A notice comment is still sent for a stopped run, so it
    # must carry none of the step's text.
    (notice,) = notices(flows, run_id)
    assert "asked to park" in notice["message"]
    assert "SENT-BY-STEP" not in notice["message"]
    (comment,) = flows.rows("intended_action", run_id)
    assert comment["kind"] == "notice_comment"
    assert "SENT-BY-STEP" not in str(comment["content"])


def test_step_failure_each_park_a_step_asks_for_gets_its_own_notice(
        owner, flows, make_attempts):
    run_id, claim = started(flows)
    for seq in (0, 1):
        asked = StepResult(next_state="parked", reason="r",
                           blocker=BlockerSpec("step", str(seq), "r"))
        perform(make_attempts(claim, Fake(asked)), flows, run_id)
        owner_actions.resume(owner, flows.ctx("owner"), run_id)
        claim = flows.claim(run_id)
    assert len(notices(flows, run_id)) == 2


# --- through the graph --------------------------------------------------------------------

def test_step_failure_through_the_graph_records_each_step_and_ends_at_a_park(
        host, flows, make_attempts, open_connection):
    run_id, claim = started(flows)
    steps = Fake(StepResult(next_state="triaging"), StepResult(next_state="planning"),
                 crash())
    attempts = make_attempts(claim, steps)
    build.advance(host, flows.ctx("worker"), claim,
                  checkpointer=build.open_checkpointer(open_connection("host")),
                  step_ref=lambda script, state: "m:f", perform_step=attempts.perform)
    assert rows(flows, run_id) == [(0, "succeeded", None), (1, "succeeded", None)] + [
        (2, "failed", "crash")] * 3
    assert flows.run(run_id)["parked_from"] == "planning"


def test_step_failure_through_the_graph_leaves_no_attempt_for_a_decision(
        host, owner, flows, make_attempts, open_connection):
    from aisdlc.approvals import decisions

    run_id = flows.waiting("plan")
    decisions.approve(owner, flows.ctx("owner"), run_id, gate="plan", fingerprint="f1",
                      approver="ada")
    claim = flows.claim(run_id)
    steps = Fake(AssertionError("no step runs"))
    build.advance(host, flows.ctx("worker"), claim,
                  checkpointer=build.open_checkpointer(open_connection("host")),
                  step_ref=lambda script, state: "m:f",
                  perform_step=make_attempts(claim, steps).perform)
    assert flows.run(run_id)["state"] == "shadow_complete"
    assert flows.rows("step_attempt", run_id) == []


# --- executors that die -------------------------------------------------------------------

# One executor, in its own process: it performs the claimed run's current step.
EXECUTOR = textwrap.dedent("""
    import sys, time
    from pathlib import Path
    sys.path.insert(0, sys.argv[1])
    from aisdlc.audit.anchor import Anchor
    from aisdlc.core.clock import SystemClock
    from aisdlc.core.commit import CommitContext
    from aisdlc.core.config import load_settings
    from aisdlc.core.types import JobClaim, RunSnapshot
    from aisdlc.db.connection import connect
    from aisdlc.runner.host import StepHost
    from aisdlc.safety.registry import Registry
    from aisdlc.safety.switch import SwitchReader
    from aisdlc.safety.watchdog import Watchdog
    from aisdlc.worker.attempts import StepAttempts

    root, env_dir, job, run, token, step, time_limit = sys.argv[1:8]
    settings = load_settings("host", env_dir)
    conn = connect(settings)
    switch = SwitchReader(settings.state_dir)
    ctx = CommitContext(switch, Anchor(settings.state_dir / "audit-anchor.jsonl"),
                        SystemClock(), role="worker")
    registry = Registry(settings.state_dir)
    child = "import sys; sys.path.insert(0, sys.argv[1]);" \\
        " from aisdlc.runner.child import main; main()"
    steps = StepHost(registry, owner="executor-under-test", check_switch=switch.file_state,
                     command=[sys.executable, "-c", child, root])

    def handle(kind, payload):
        print("call in flight", flush=True)
        time.sleep(60)  # a call that does not return

    attempts = StepAttempts(
        conn, ctx, JobClaim(int(job), int(run), int(token)), limits=settings.limits,
        run_step=steps.run, handle=handle, connect=lambda: connect(settings),
        watchdog=Watchdog(registry, "executor-under-test", time_limit=float(time_limit),
                          interval=0.05, grace=30))
    row = conn.execute("SELECT state, step_seq FROM aisdlc.run WHERE id = %s",
                       (int(run),)).fetchone()
    attempts.perform("tests.runner_steps:" + step,
                     RunSnapshot(int(run), row["state"], row["step_seq"]))
    print("returned")
""")


@pytest.fixture
def executor(env_dir):
    def go(claim, step, *, time_limit=60, failpoint=None):
        environment = dict(os.environ)
        if failpoint:
            environment |= {"AISDLC_TEST_MODE": "1", "AISDLC_FAILPOINT": failpoint}
        return subprocess.run(
            [sys.executable, "-c", EXECUTOR, str(ROOT), str(env_dir), str(claim.job_id),
             str(claim.run_id), str(claim.claim_token), step, str(time_limit)],
            env=environment, capture_output=True, text=True, timeout=45)

    return go


def reclaim(host, flows, claim):
    expire_lease(host, claim)
    return flows.claim(claim.run_id)


def test_step_failure_is_not_added_by_executor_deaths(host, flows, executor, make_attempts):
    run_id, claim = started(flows)
    for _ in range(3):
        done = executor(claim, "nothing", failpoint="after_attempt_start")
        assert done.returncode == -signal.SIGKILL, done.stderr
        claim = reclaim(host, flows, claim)
    assert rows(flows, run_id) == [(0, None, None)] * 3
    perform(make_attempts(claim, Fake(FORWARD)), flows, run_id)
    assert flows.run(run_id)["state"] == "triaging"


def test_step_failure_crash_before_parking_adds_no_attempt(
        host, flows, executor, make_attempts):
    run_id, claim = started(flows)
    seed(host, claim, "failed", 2)
    done = executor(claim, "exits", failpoint="after_step_failure")
    assert done.returncode == -signal.SIGKILL, done.stderr
    assert [r[1] for r in rows(flows, run_id)] == ["failed"] * 3
    assert flows.run(run_id)["state"] == "received"
    steps = Fake(FORWARD)
    perform(make_attempts(reclaim(host, flows, claim), steps), flows, run_id)
    assert steps.calls == 0 and len(flows.rows("step_attempt", run_id)) == 3
    assert flows.open_blockers(run_id) == ["step_failure"]
    assert len(notices(flows, run_id)) == 1


def test_step_failure_at_the_time_limit_with_a_call_in_flight_exits_the_executor(
        host, flows, executor, registry):
    run_id, claim = started(flows)
    began = time.monotonic()
    done = executor(claim, "reads_once", time_limit=2)
    assert done.returncode == EXIT_TIME_LIMIT, done.stderr
    assert time.monotonic() - began < 30  # the call would have lasted 60 s
    assert done.stdout == "call in flight\n"
    assert rows(flows, run_id) == [(0, "failed", "time_limit")]
    assert results(host, run_id) == []
    assert [e for e in registry.read().entries if e.kind == "runner"] == []
