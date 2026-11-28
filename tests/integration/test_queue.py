"""FR-004, FR-005, FR-006, FR-013: claims, renewal, order and the review limit (T019)."""

from __future__ import annotations

import threading
import time
from dataclasses import replace

import pytest

from aisdlc.core.commit import CommitContext, CommitRefused, commit_step
from aisdlc.core.types import ActionSpec, RunSnapshot, StepResult
from aisdlc.queue.claim import claim_next, renew
from aisdlc.safety.switch import KILL_LOCK, LATCH_NAME

pytestmark = pytest.mark.integration


@pytest.fixture
def ctx(switch, anchor, clock):
    return CommitContext(switch=switch, anchor=anchor, clock=clock, role="worker")


@pytest.fixture
def limits(settings):
    return settings["host"].limits


@pytest.fixture
def claim(host, ctx, limits):
    def take(conn=None, worker="w1", chosen=None):
        return claim_next(conn or host, ctx.switch, chosen or limits, worker)

    return take


@pytest.fixture
def queued(host, make_run):
    """A run with a queued job. Returns the run id."""

    def factory(state="received", *, job_class=2, age=0, kind="normal", priority="normal",
                repository="lab/repo", **kwargs):
        run_id = make_run(state, **kwargs)
        host.execute("UPDATE aisdlc.run SET kind = %s, priority = %s, repository = %s"
                     " WHERE id = %s", (kind, priority, repository, run_id))
        host.execute(
            "INSERT INTO aisdlc.job (run_id, class, enqueued_at)"
            " VALUES (%s, %s, clock_timestamp() - make_interval(secs => %s))",
            (run_id, job_class, age))
        return run_id

    return factory


@pytest.fixture
def awaiting_review(host, make_run):
    """A run waiting for a decision, directly or while parked."""

    def factory(gate="plan", *, parked=False, repository="lab/repo"):
        state = f"awaiting_{gate}_approval"
        run_id = (make_run("parked", parked_from=state) if parked else make_run(state))
        host.execute("UPDATE aisdlc.run SET repository = %s WHERE id = %s",
                     (repository, run_id))
        host.execute("INSERT INTO aisdlc.approval (run_id, gate, fingerprint)"
                     " VALUES (%s, %s, 'f1')", (run_id, gate))
        return run_id

    return factory


def job_of(conn, run_id):
    return conn.execute(
        "SELECT * FROM aisdlc.job WHERE run_id = %s ORDER BY id DESC LIMIT 1",
        (run_id,)).fetchone()


def expire(conn, job_id):
    conn.execute("UPDATE aisdlc.job SET lease_expires_at ="
                 " clock_timestamp() - interval '1 second' WHERE id = %s", (job_id,))


# --- claiming and renewing -----------------------------------------------------------------

def test_a_claim_takes_the_job_and_sets_a_lease(host, claim, queued):
    run_id = queued()
    taken = claim()
    job = job_of(host, run_id)
    assert (taken.run_id, taken.job_id, taken.claim_token) == (
        run_id, job["id"], job["claim_token"])
    assert (job["status"], job["claimed_by"]) == ("claimed", "w1")
    seconds = host.execute(
        "SELECT extract(epoch FROM lease_expires_at - clock_timestamp()) AS s"
        " FROM aisdlc.job WHERE id = %s", (job["id"],)).fetchone()["s"]
    assert 50 < seconds <= 60


def test_nothing_to_claim_returns_nothing(claim):
    assert claim() is None


def test_a_claimed_job_is_not_given_to_a_second_worker(claim, queued, open_connection):
    queued()
    assert claim() is not None
    assert claim(open_connection("host"), "w2") is None


def test_a_job_locked_by_another_transaction_is_skipped_without_waiting(
        claim, queued, admin):
    first = queued(age=100)
    second = queued(age=1)
    with admin.transaction():
        admin.execute("SELECT 1 FROM aisdlc.job WHERE run_id = %s FOR UPDATE", (first,))
        assert claim().run_id == second


def test_two_workers_never_both_hold_a_job(host, claim, queued, open_connection):
    runs = {queued(priority="p0", job_class=0) for _ in range(30)}
    taken, failures = {"w1": [], "w2": []}, []

    def work(conn, name):
        try:
            while (got := claim(conn, name)) is not None:
                taken[name].append(got)
        except Exception as error:  # reported by the assertion below
            failures.append(error)

    threads = [threading.Thread(target=work, args=(open_connection("host"), n)) for n in taken]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    claimed = taken["w1"] + taken["w2"]
    assert failures == []
    assert sorted(c.run_id for c in claimed) == sorted(runs)
    assert len({c.claim_token for c in claimed}) == len(runs)


def test_renewal_extends_the_lease(host, claim, queued, limits):
    run_id = queued()
    taken = claim()
    host.execute("UPDATE aisdlc.job SET lease_expires_at ="
                 " clock_timestamp() + interval '5 seconds' WHERE id = %s", (taken.job_id,))
    assert renew(host, limits, taken) is True
    assert job_of(host, run_id)["lease_expires_at"] > host.execute(
        "SELECT clock_timestamp() + interval '50 seconds' AS t").fetchone()["t"]


def test_an_expired_lease_cannot_be_renewed_expired_claim(host, claim, queued, limits):
    queued()
    taken = claim()
    expire(host, taken.job_id)
    assert renew(host, limits, taken) is False


def test_a_lease_runs_out_on_the_database_clock_expired_claim(host, claim, queued, limits):
    queued()
    short = replace(limits, claim_expiry_seconds=1)
    first = claim(chosen=short)
    assert claim(worker="w2", chosen=short) is None
    time.sleep(1.2)
    second = claim(worker="w2", chosen=short)
    assert (second.job_id, second.claim_token > first.claim_token) == (first.job_id, True)


def test_a_reclaimed_job_cannot_be_renewed_by_the_old_worker_expired_claim(
        host, claim, queued, limits):
    queued()
    first = claim()
    expire(host, first.job_id)
    second = claim(worker="w2")
    assert second.claim_token != first.claim_token
    assert renew(host, limits, first) is False
    assert renew(host, limits, second) is True


@pytest.mark.parametrize("reclaimed", [False, True])
def test_a_paused_workers_result_and_actions_are_rejected_expired_claim(
        host, ctx, claim, queued, reclaimed):
    run_id = queued("planning")
    stale = claim()
    expire(host, stale.job_id)
    if reclaimed:
        claim(worker="w2")
    action = ActionSpec(kind="comment", target="i", content={}, work_item_id="main",
                        step="plan/comment", fingerprint="f1")
    with pytest.raises(CommitRefused) as refusal:
        commit_step(host, ctx, stale, RunSnapshot(run_id, "planning", 0),
                    StepResult(next_state="test_authoring", actions=(action,)), node="plan")
    assert refusal.value.reason == ("bad_claim" if reclaimed else "lease_expired")
    run = host.execute("SELECT state, step_seq FROM aisdlc.run WHERE id = %s",
                       (run_id,)).fetchone()
    assert (run["state"], run["step_seq"]) == ("planning", 0)
    for table in ("step_result", "intended_action"):
        assert host.execute(f"SELECT count(*) AS n FROM aisdlc.{table}").fetchone()["n"] == 0


def test_a_finished_job_is_never_claimed(host, claim, queued):
    run_id = queued()
    host.execute("UPDATE aisdlc.job SET status = 'done' WHERE run_id = %s", (run_id,))
    assert claim() is None


# --- the switch ----------------------------------------------------------------------------

def test_nothing_is_claimed_while_the_switch_is_active(host, claim, queued, state_dir):
    run_id = queued()
    (state_dir / LATCH_NAME).touch()
    assert claim() is None
    assert job_of(host, run_id)["status"] == "queued"


def test_nothing_is_claimed_while_activation_holds_the_switch_lock(claim, queued, admin,
                                                                   open_connection, limits):
    queued()
    conn = open_connection("host")
    conn.execute("SET lock_timeout = '200ms'")
    with admin.transaction():
        admin.execute("SELECT pg_advisory_xact_lock(%s, %s)", KILL_LOCK)
        assert claim(conn) is None
    assert claim(conn) is not None


# --- order ---------------------------------------------------------------------------------

def test_jobs_are_claimed_by_class_then_age(claim, queued):
    new_old = queued(job_class=2, age=300)
    new_young = queued(job_class=2, age=10)
    rework_young = queued("coding", job_class=1, age=5)
    rework_old = queued("planning", job_class=1, age=100)
    urgent = queued(job_class=0, age=1, priority="p0")
    order = [claim().run_id for _ in range(5)]
    assert order == [urgent, rework_old, rework_young, new_old, new_young]


# --- review limit --------------------------------------------------------------------------

def test_review_limit_holds_the_next_new_item(claim, queued, awaiting_review):
    for gate in ("plan", "change", "plan"):
        awaiting_review(gate)
    queued()
    assert claim() is None


def test_review_limit_allows_a_new_item_below_the_limit(claim, queued, awaiting_review):
    awaiting_review()
    awaiting_review("change")
    run_id = queued()
    assert claim().run_id == run_id


def test_review_limit_counts_parked_reviews(claim, queued, awaiting_review):
    awaiting_review()
    awaiting_review()
    awaiting_review("change", parked=True)
    queued()
    assert claim() is None


@pytest.mark.parametrize("decision", ["approved", "rejected"])
def test_review_limit_frees_a_slot_on_a_decision(
        owner, claim, queued, awaiting_review, decision):
    first = awaiting_review()
    awaiting_review()
    awaiting_review(parked=True)
    run_id = queued()
    assert claim() is None
    owner.execute("UPDATE aisdlc.approval SET status = %s, approver = 'o',"
                  " decided_at = now() WHERE run_id = %s", (decision, first))
    assert claim().run_id == run_id


def test_review_limit_frees_a_slot_when_a_review_is_stopped(
        host, claim, queued, awaiting_review):
    first = awaiting_review()
    awaiting_review()
    awaiting_review()
    run_id = queued()
    host.execute("UPDATE aisdlc.run SET state = 'stopped', reason = 'no', is_final = true"
                 " WHERE id = %s", (first,))
    assert claim().run_id == run_id


@pytest.mark.parametrize("exempt", [
    {"priority": "p0", "job_class": 0},
    {"kind": "evaluation"},
    {"state": "planning", "job_class": 1},
])
def test_review_limit_does_not_hold_urgent_evaluation_or_rework(
        claim, queued, awaiting_review, exempt):
    for _ in range(3):
        awaiting_review()
    run_id = queued(**exempt)
    assert claim().run_id == run_id


def test_review_limit_is_per_repository(claim, queued, awaiting_review):
    for _ in range(3):
        awaiting_review()
    queued()
    other = queued(repository="lab/other")
    assert claim().run_id == other
    assert claim() is None


def test_review_limit_does_not_let_a_held_job_block_later_ones(
        claim, queued, awaiting_review):
    for _ in range(3):
        awaiting_review()
    queued(age=500)
    evaluation = queued(kind="evaluation", age=1)
    assert claim().run_id == evaluation


def test_review_limit_is_configurable(claim, queued, awaiting_review, limits):
    awaiting_review()
    queued()
    assert claim(chosen=replace(limits, review_limit=1)) is None
