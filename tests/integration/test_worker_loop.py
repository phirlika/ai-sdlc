"""T040: the worker's executor (contracts/ports.md "Processes and supervision").

It claims a job, keeps the claim alive and advances the run until it waits, parks or ends.
Tests that need a slow or odd step stand in for the step runner. The rest use real runner
processes and the fake scripts.
"""

from __future__ import annotations

import io
import subprocess
import sys
import threading
import time

import psycopg
import pytest

from aisdlc.approvals import decisions
from aisdlc.core import owner_actions
from aisdlc.core.config import Limits, load_settings
from aisdlc.core.types import RunSnapshot, StepResult
from aisdlc.db.connection import connect
from aisdlc.fakes import steps
from aisdlc.graph import build
from aisdlc.queue.claim import claim_next
from aisdlc.queue.intake import submit
from aisdlc.runner.host import StepHost
from aisdlc.safety.registry import Registry, StartRefused, kill_group
from aisdlc.safety.supervisor import Supervisor
from aisdlc.safety.watchdog import Watchdog
from aisdlc.worker import loop
from tests.conftest import ROOT
from tests.integration.test_step_runner import CHILD, until

pytestmark = pytest.mark.integration

OWNER = "executor-under-test"
FAST_LEASE = Limits(claim_renew_seconds=0.2, claim_expiry_seconds=1)
FORWARD = StepResult(next_state="triaging")


def never_exit(status: int) -> None:
    raise AssertionError(f"the executor would have exited with {status}")


@pytest.fixture
def registry(state_dir) -> Registry:
    return Registry(state_dir)


@pytest.fixture
def connections(open_connection):
    """Every connection the worker asks for after its own, in order."""
    made = []

    def factory():
        conn = open_connection("host")
        made.append(conn)
        return conn

    factory.made = made
    return factory


@pytest.fixture
def make_worker(host, flows, registry, switch, open_connection, connections):
    def factory(run_step=None, *, limits=None, **replaced) -> loop.Worker:
        if run_step is None:
            run_step = StepHost(registry, owner=OWNER, check_switch=switch.file_state).run
        parts = {
            "limits": limits or Limits(), "name": OWNER, "run_step": run_step,
            "checkpointer": build.open_checkpointer(open_connection("host")),
            "watchdog": Watchdog(registry, OWNER, time_limit=60, interval=0.05, grace=30,
                                 exit=never_exit),
            "connect": connections,
        }
        return loop.Worker(host, flows.ctx("worker"), **(parts | replaced))

    return factory


def queue_run(host, flows, script="medium_plan", item="item-1") -> int:
    return submit(host, flows.ctx("intake"), item=item, delivery_id="d",
                  repository="lab/repo", script=script,
                  scripts=steps.release_declarations()).run_id


def job_statuses(flows, run_id) -> list[str]:
    return [j["status"] for j in flows.rows("job", run_id)]


def outcomes(flows, run_id) -> list[tuple]:
    return [(a["outcome"], a["reason"]) for a in flows.rows("step_attempt", run_id)]


def result_count(host, run_id) -> int:
    return host.execute("SELECT count(*) AS n FROM aisdlc.step_result WHERE run_id = %s",
                        (run_id,)).fetchone()["n"]


def walk_to_plan_review(ref, snapshot: RunSnapshot, handle) -> StepResult:
    return steps.medium_plan(snapshot, None)


class Recorder:
    """Stands in for the step runner."""

    def __init__(self, behaviour=walk_to_plan_review) -> None:
        self.behaviour = behaviour
        self.runs: list[int] = []

    def __call__(self, ref, snapshot, handle):
        self.runs.append(snapshot.run_id)
        return self.behaviour(ref, snapshot, handle)


def must_not_run(ref, snapshot, handle):
    raise AssertionError("no step may run")


# --- claiming and advancing ---------------------------------------------------------------

def test_with_nothing_queued_nothing_is_done(make_worker):
    assert make_worker(Recorder(must_not_run)).run_once() is False


def test_a_claimed_run_advances_to_a_waiting_state_in_real_runners(
        host, flows, make_worker, registry):
    run_id = queue_run(host, flows)
    assert make_worker().run_once() is True
    assert flows.run(run_id)["state"] == "awaiting_plan_approval"
    assert outcomes(flows, run_id) == [("succeeded", None)] * 3
    (job,) = flows.rows("job", run_id)
    assert (job["status"], job["claimed_by"]) == ("done", OWNER)
    assert registry.read().entries == ()


def test_after_the_decision_the_next_job_finishes_the_run(host, owner, flows, make_worker):
    run_id = queue_run(host, flows)
    worker = make_worker()
    worker.run_once()
    (waiting,) = flows.rows("approval", run_id)
    decisions.approve(owner, flows.ctx("owner"), run_id, gate="plan",
                      fingerprint=waiting["fingerprint"], approver="ada")
    assert worker.run_once() is True
    assert flows.run(run_id)["state"] == "shadow_complete"
    assert job_statuses(flows, run_id) == ["done", "done"]


def test_one_job_per_call_oldest_first(host, flows, make_worker):
    first, second = queue_run(host, flows, item="a"), queue_run(host, flows, item="b")
    steps_run = Recorder()
    worker = make_worker(steps_run)
    worker.run_once()
    assert set(steps_run.runs) == {first}
    assert flows.run(second)["state"] == "received"


def test_each_move_into_coding_counts_one_attempt(host, owner, flows, make_worker):
    run_id = queue_run(host, flows, script="rework")
    make_worker().run_once()
    assert flows.run(run_id)["state"] == "awaiting_change_approval"
    entries = [r for r in host.execute(
        "SELECT node FROM aisdlc.step_result WHERE run_id = %s ORDER BY step_seq",
        (run_id,)).fetchall() if r["node"] == "coding"]
    assert flows.run(run_id)["attempts"] == len(entries) > 1


def test_a_step_request_is_refused_until_there_is_a_gateway(host, flows, make_worker,
                                                            registry, switch):
    run_id = queue_run(host, flows)
    real = StepHost(registry, owner=OWNER, check_switch=switch.file_state,
                    command=[sys.executable, "-c", CHILD, str(ROOT)])
    make_worker(real.run, step_ref=lambda script, state: "tests.runner_steps:asks").run_once()
    assert outcomes(flows, run_id) == [("failed", "refused_request")] * 3
    assert flows.open_blockers(run_id) == ["step_failure"]


# --- the kill switch ----------------------------------------------------------------------

@pytest.mark.parametrize("latch", ["file", "database"])
def test_nothing_is_claimed_while_the_switch_is_active_and_work_resumes_after(
        host, owner, flows, make_worker, state_dir, latch):
    run_id = queue_run(host, flows)

    def set_latch(active: bool) -> None:
        if latch == "database":
            owner.execute("UPDATE aisdlc.kill_switch SET active = %s", (active,))
        elif active:
            (state_dir / "kill-switch").touch()
        else:
            (state_dir / "kill-switch").unlink()

    set_latch(True)
    worker = make_worker(Recorder())
    assert worker.run_once() is False
    assert job_statuses(flows, run_id) == ["queued"]
    assert flows.rows("step_attempt", run_id) == []
    set_latch(False)
    assert worker.run_once() is True
    assert flows.run(run_id)["state"] == "awaiting_plan_approval"


# --- the heartbeat ------------------------------------------------------------------------

def test_the_claim_outlives_its_expiry_while_a_step_runs(host, flows, make_worker, switch,
                                                         open_connection):
    run_id = queue_run(host, flows)
    other = open_connection("host")
    taken = []

    def slow(ref, snapshot, handle):
        if snapshot.state == "received":
            time.sleep(2.5)
            taken.append(claim_next(other, switch, FAST_LEASE, "another"))
        return walk_to_plan_review(ref, snapshot, handle)

    make_worker(slow, limits=FAST_LEASE).run_once()
    assert taken == [None]
    assert outcomes(flows, run_id) == [("succeeded", None)] * 3


def test_the_heartbeat_does_not_share_the_connection_that_does_the_work(
        host, flows, make_worker):
    run_id = queue_run(host, flows)

    def busy(ref, snapshot, handle):
        if snapshot.state == "received":
            host.execute("SELECT pg_sleep(2.5)")  # the worker's own connection
        return walk_to_plan_review(ref, snapshot, handle)

    make_worker(busy, limits=FAST_LEASE).run_once()
    assert outcomes(flows, run_id) == [("succeeded", None)] * 3


def test_the_heartbeat_reconnects_after_losing_its_connection(
        admin, host, flows, make_worker, connections):
    run_id = queue_run(host, flows)
    ended = []

    def cut_off(ref, snapshot, handle):
        if snapshot.state == "received":
            until(lambda: connections.made)
            backend = connections.made[0].info.backend_pid
            admin.execute("SELECT pg_terminate_backend(%s, 5000)", (backend,))
            ended.append(backend)
            time.sleep(2.5)
        return walk_to_plan_review(ref, snapshot, handle)

    make_worker(cut_off, limits=FAST_LEASE).run_once()
    assert ended and len(connections.made) > 1
    assert outcomes(flows, run_id) == [("succeeded", None)] * 3


def test_the_heartbeat_ends_with_its_job(host, flows, make_worker, connections):
    queue_run(host, flows)
    before = set(threading.enumerate())

    def slow(ref, snapshot, handle):
        time.sleep(0.2)
        return walk_to_plan_review(ref, snapshot, handle)

    make_worker(slow, limits=Limits(claim_renew_seconds=0.05)).run_once()
    assert set(threading.enumerate()) - before == set()
    assert connections.made and all(conn.closed for conn in connections.made)


def test_the_heartbeat_does_not_revive_a_claim_that_was_lost(host, flows, make_worker):
    run_id = queue_run(host, flows)

    def expires(ref, snapshot, handle):
        host.execute("UPDATE aisdlc.job SET lease_expires_at = clock_timestamp()"
                     " - interval '1 second' WHERE run_id = %s", (snapshot.run_id,))
        time.sleep(0.6)
        return walk_to_plan_review(ref, snapshot, handle)

    assert make_worker(expires, limits=FAST_LEASE).run_once() is True
    assert outcomes(flows, run_id) == [("abandoned", "lease_expired")]
    assert result_count(host, run_id) == 0


def test_an_abandoned_job_is_no_longer_renewed_so_it_can_be_claimed_again(
        host, flows, make_worker, switch):
    run_id = queue_run(host, flows)

    def refused(ref, snapshot, handle):
        raise StartRefused("the new process ended")

    make_worker(refused, limits=FAST_LEASE).run_once()
    time.sleep(1.5)  # past the expiry, with several renewal times in between
    again = claim_next(host, switch, FAST_LEASE, "another")
    assert again is not None and again.run_id == run_id


# --- a lost claim ends the runner ---------------------------------------------------------

def real_runner(registry, switch) -> StepHost:
    return StepHost(registry, owner=OWNER, check_switch=switch.file_state,
                    command=[sys.executable, "-c", CHILD, str(ROOT)])


def expire_claim(conn, run_id: int) -> None:
    conn.execute("UPDATE aisdlc.job SET lease_expires_at = clock_timestamp()"
                 " - interval '1 second' WHERE run_id = %s AND status = 'claimed'", (run_id,))


def lose_while_running(worker, registry, lose) -> None:
    """Run one job, call `lose` once its runner is up, and require a prompt return."""
    thread = threading.Thread(target=worker.run_once, daemon=True)
    thread.start()
    try:
        until(lambda: registry.read().entries)
        lose()
        thread.join(10)
        assert not thread.is_alive(), "the runner was not ended"
    finally:
        for entry in registry.read().entries:
            kill_group(registry, entry, timeout=5)
        thread.join(10)


@pytest.mark.parametrize("how,reason", [("stopped", "bad_claim"),
                                        ("expired", "lease_expired")])
def test_losing_the_claim_ends_the_runner(owner, flows, make_worker, registry, switch,
                                          open_connection, host, how, reason):
    run_id = queue_run(host, flows)
    watching = open_connection("host")  # the worker is using `host`
    worker = make_worker(real_runner(registry, switch).run, limits=FAST_LEASE,
                         step_ref=lambda script, state: "tests.runner_steps:sleeps")

    def lose():
        if how == "stopped":
            owner_actions.stop(owner, flows.ctx("owner"), run_id, reason="enough")
        else:
            expire_claim(watching, run_id)

    lose_while_running(worker, registry, lose)
    assert outcomes(flows, run_id) == [("abandoned", reason)]
    assert result_count(host, run_id) == 0
    assert registry.read().entries == ()


def test_a_runner_that_starts_after_the_claim_was_lost_is_ended_too(
        host, flows, make_worker, registry, switch):
    run_id = queue_run(host, flows)
    real = real_runner(registry, switch)

    def late(ref, snapshot, handle):
        expire_claim(host, snapshot.run_id)
        time.sleep(0.8)  # the heartbeat finds out while there is no runner
        return real.run("tests.runner_steps:sleeps", snapshot, handle)

    worker = make_worker(late, limits=FAST_LEASE)
    thread = threading.Thread(target=worker.run_once, daemon=True)
    thread.start()
    try:
        thread.join(10)
        assert not thread.is_alive(), "the runner was not ended"
    finally:
        for entry in registry.read().entries:
            kill_group(registry, entry, timeout=5)
        thread.join(10)
    assert outcomes(flows, run_id) == [("abandoned", "lease_expired")]


def test_a_runner_with_a_live_claim_is_left_alone(host, flows, make_worker, registry, switch):
    run_id = queue_run(host, flows)
    real = real_runner(registry, switch)

    def slow_then_forward(ref, snapshot, handle):
        if snapshot.state == "received":
            real.run("tests.runner_steps:naps", snapshot, handle)  # fails if ended
        return walk_to_plan_review(ref, snapshot, handle)

    make_worker(slow_then_forward, limits=FAST_LEASE).run_once()
    assert outcomes(flows, run_id) == [("succeeded", None)] * 3


# --- refusals: the job is abandoned and the worker goes on --------------------------------

def test_a_run_stopped_mid_step_is_abandoned_and_the_next_run_proceeds(
        host, owner, flows, make_worker):
    first, second = queue_run(host, flows, item="a"), queue_run(host, flows, item="b")

    def stops(ref, snapshot, handle):
        if snapshot.run_id == first:
            owner_actions.stop(owner, flows.ctx("owner"), first, reason="enough")
        return walk_to_plan_review(ref, snapshot, handle)

    worker = make_worker(stops)
    assert worker.run_once() is True
    assert flows.run(first)["state"] == "stopped" and result_count(host, first) == 0
    assert worker.run_once() is True
    assert flows.run(second)["state"] == "awaiting_plan_approval"


def test_a_switch_set_mid_step_is_abandoned_and_changes_nothing(
        host, flows, make_worker, state_dir):
    run_id = queue_run(host, flows)

    def activates(ref, snapshot, handle):
        (state_dir / "kill-switch").touch()
        return FORWARD

    worker = make_worker(activates)
    assert worker.run_once() is True
    assert flows.run(run_id)["state"] == "received"
    assert outcomes(flows, run_id) == [(None, None)]
    assert worker.run_once() is False  # and it waits, with no manual restart


def test_a_runner_that_may_not_start_leaves_the_job_for_later(host, flows, make_worker):
    run_id = queue_run(host, flows)

    def refused(ref, snapshot, handle):
        raise StartRefused("the new process ended")

    assert make_worker(refused).run_once() is True
    assert job_statuses(flows, run_id) == ["claimed"]
    assert outcomes(flows, run_id) == [(None, None)]


@pytest.mark.parametrize("error", [psycopg.OperationalError("gone"), KeyError("bug")],
                         ids=["database", "unexpected"])
def test_any_other_error_ends_the_executor_and_keeps_the_run(host, flows, make_worker,
                                                             connections, error):
    run_id = queue_run(host, flows)

    def breaks(ref, snapshot, handle):
        raise error

    with pytest.raises(type(error)):
        make_worker(breaks, limits=Limits(claim_renew_seconds=0.05)).run_once()
    assert flows.run(run_id)["state"] == "received"
    assert job_statuses(flows, run_id) == ["claimed"]
    assert all(conn.closed for conn in connections.made)  # the heartbeat has ended too


# --- parks the loop makes itself ----------------------------------------------------------

def assert_parked(flows, run_id, kind: str) -> None:
    run = flows.run(run_id)
    assert (run["state"], run["parked_from"]) == ("parked", "received")
    assert flows.open_blockers(run_id) == [kind]
    assert flows.open_jobs(run_id) == []
    assert len(flows.rows("notice", run_id)) == 1


def test_an_unsupported_run_format_parks_the_run_and_the_next_proceeds(
        host, flows, make_worker):
    first, second = queue_run(host, flows, item="a"), queue_run(host, flows, item="b")
    host.execute("UPDATE aisdlc.run SET format_version = 99 WHERE id = %s", (first,))
    steps_run = Recorder()
    worker = make_worker(steps_run)
    assert worker.run_once() is True
    assert_parked(flows, first, "format_version")
    assert steps_run.runs == [] and flows.run(first)["step_seq"] == 0
    worker.run_once()
    assert flows.run(second)["state"] == "awaiting_plan_approval"


def test_an_unsupported_checkpoint_parks_the_run(host, owner, admin, flows, make_worker):
    run_id = queue_run(host, flows)

    def parks(ref, snapshot, handle):
        raise StartRefused("leave a checkpoint and no step")

    make_worker(parks).run_once()
    changed = admin.execute(
        "UPDATE checkpoints SET checkpoint = jsonb_set(checkpoint,"
        " '{channel_values,format_version}', '99') WHERE thread_id = %s"
        " AND checkpoint->'channel_values' ? 'format_version'", (str(run_id),))
    assert changed.rowcount > 0
    host.execute("UPDATE aisdlc.job SET lease_expires_at = clock_timestamp()"
                 " - interval '1 second' WHERE run_id = %s", (run_id,))
    make_worker(Recorder(must_not_run)).run_once()
    assert_parked(flows, run_id, "format_version")


def test_a_format_park_refused_by_the_switch_is_abandoned(
        host, flows, make_worker, state_dir, monkeypatch):
    run_id = queue_run(host, flows)
    host.execute("UPDATE aisdlc.run SET format_version = 99 WHERE id = %s", (run_id,))
    real = build.advance

    def activates_then_advances(*args, **kwargs):
        (state_dir / "kill-switch").touch()
        real(*args, **kwargs)

    monkeypatch.setattr(build, "advance", activates_then_advances)
    assert make_worker(Recorder(must_not_run)).run_once() is True
    assert flows.run(run_id)["state"] == "received"
    assert flows.open_blockers(run_id) == []


def test_a_script_that_does_not_exist_parks_at_once(host, flows, make_worker):
    run_id = queue_run(host, flows)
    host.execute("UPDATE aisdlc.run SET script = 'missing' WHERE id = %s", (run_id,))
    make_worker(Recorder(must_not_run)).run_once()
    assert_parked(flows, run_id, "step_failure")
    assert flows.rows("step_attempt", run_id) == []


def test_a_resumed_run_that_cannot_run_gives_a_new_notice(host, owner, flows, make_worker):
    run_id = queue_run(host, flows)
    host.execute("UPDATE aisdlc.run SET script = 'missing' WHERE id = %s", (run_id,))
    worker = make_worker(Recorder(must_not_run))
    worker.run_once()
    owner_actions.resume(owner, flows.ctx("owner"), run_id)
    worker.run_once()
    assert len(flows.rows("notice", run_id)) == 2


def test_a_run_that_never_waits_or_ends_is_parked(host, flows, make_worker, monkeypatch):
    run_id = queue_run(host, flows)
    monkeypatch.setattr(build, "_RECURSION_LIMIT", 12)
    loops = {"received": "triaging", "triaging": "planning", "planning": "test_authoring",
             "test_authoring": "coding", "coding": "verifying", "verifying": "coding"}

    def circles(ref, snapshot, handle):
        return StepResult(next_state=loops[snapshot.state])

    assert make_worker(circles).run_once() is True
    assert flows.run(run_id)["state"] == "parked"
    assert flows.open_blockers(run_id) == ["step_failure"]
    assert flows.open_jobs(run_id) == []
    assert len(flows.rows("notice", run_id)) == 1


# --- running until told to stop -----------------------------------------------------------

def test_run_takes_new_work_while_idle_and_returns_when_told(host, flows, make_worker,
                                                             open_connection):
    worker = make_worker(Recorder(), idle_seconds=0.05)
    stop = threading.Event()
    thread = threading.Thread(target=worker.run, args=(stop,), daemon=True)
    thread.start()
    try:
        time.sleep(0.2)  # idle first
        watching = open_connection("host")
        run_id = submit(watching, flows.ctx("intake"), item="late", delivery_id="d",
                        repository="lab/repo", script="medium_plan",
                        scripts=steps.release_declarations()).run_id
        until(lambda: watching.execute(
            "SELECT state FROM aisdlc.run WHERE id = %s", (run_id,)
        ).fetchone()["state"] == "awaiting_plan_approval")
    finally:
        stop.set()
        thread.join(10)
    assert not thread.is_alive()


# --- the executor process -----------------------------------------------------------------

def test_the_executor_registers_runners_and_watches_them_under_its_own_id(
        settings, clean_database):
    with loop.open_worker(settings["host"], "executor-abc") as worker:
        assert worker.run_step.__self__.owner == "executor-abc"
        assert worker.watchdog.owner == "executor-abc"
        assert worker.watchdog.time_limit == settings["host"].limits.step_time_limit_seconds
        assert worker.name == "executor-abc"
        assert worker.ctx.role == "worker"
        opened = worker.conn
    assert opened.closed


def test_the_executor_starts_no_runner_while_the_database_latch_is_set(
        settings, owner, registry):
    owner.execute("UPDATE aisdlc.kill_switch SET active = true")
    with loop.open_worker(settings["host"], "executor-abc") as worker:
        with pytest.raises(StartRefused, match="database latch"):
            worker.run_step("aisdlc.fakes.steps:medium_plan",
                            RunSnapshot(1, "received", 0), lambda *a: None)
    assert registry.read().entries == ()


def test_the_executor_does_nothing_without_the_start_signal(monkeypatch):
    def opened(*args):
        raise AssertionError("settings were read before the start signal")

    monkeypatch.setattr(loop, "load_settings", opened)
    assert loop.main(io.BytesIO(b"")) == 0


def test_the_executor_settles_unconfirmed_audit_intents_when_it_starts(
        settings, clean_database, anchor):
    anchor.intent(999, "0" * 64)  # a commit that never happened
    with loop.open_worker(settings["host"], "executor-abc"):
        pass
    assert [(e.seq, e.status) for e in anchor.read()] == [(999, "aborted")]


def test_the_executor_loads_only_the_host_settings_file(env_dir, clean_database,
                                                        monkeypatch):
    asked = []

    def load(role, directory):
        asked.append((role, str(directory)))
        return load_settings(role, directory)

    monkeypatch.setenv("AISDLC_ENV_DIR", str(env_dir))
    monkeypatch.setattr(loop, "load_settings", load)
    monkeypatch.setattr(loop.Worker, "run", lambda self, stop: None)
    assert loop.main(io.BytesIO(b"start executor-abc\n")) == 0
    assert asked == [("host", str(env_dir))]


def test_a_supervised_executor_advances_a_run(
        env_dir, settings, flows, host, registry, switch, monkeypatch, open_connection):
    monkeypatch.setenv("AISDLC_ENV_DIR", str(env_dir))
    run_id = queue_run(host, flows)
    supervisor = Supervisor(registry, [sys.executable, "-m", "aisdlc.worker.loop"],
                            check_switch=switch.file_state, restart_delay=0.1)
    stop = threading.Event()
    thread = threading.Thread(target=supervisor.run, args=(stop,), daemon=True)
    thread.start()
    try:
        with connect(settings["host"]) as watching:
            until(lambda: watching.execute(
                "SELECT state FROM aisdlc.run WHERE id = %s", (run_id,)
            ).fetchone()["state"] == "awaiting_plan_approval", timeout=30)
    finally:
        stop.set()
        thread.join(20)
    (job,) = flows.rows("job", run_id)
    assert job["claimed_by"].startswith("executor-")
    assert registry.read().entries == ()


def test_the_executor_module_exits_cleanly_when_its_pipe_closes_before_the_start():
    done = subprocess.run([sys.executable, "-m", "aisdlc.worker.loop"],
                          stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
    assert done.returncode == 0, done.stderr
