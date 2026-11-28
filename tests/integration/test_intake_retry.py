"""FR-001: one run per tracker item from triggers, and the audited owner retry (T018)."""

from __future__ import annotations

import threading

import pytest

from aisdlc.core.commit import CommitContext, CommitRefused
from aisdlc.core.owner_actions import retry
from aisdlc.queue.intake import submit
from aisdlc.safety.switch import LATCH_NAME

pytestmark = pytest.mark.integration

SCRIPTS = {"plain": False, "releasing": True}  # script name -> declares release enabled


@pytest.fixture
def ctx(switch, anchor, clock):
    def factory(role):
        return CommitContext(switch=switch, anchor=anchor, clock=clock, role=role)

    return factory


@pytest.fixture
def intake(host, ctx):
    def send(item="item-1", delivery="d-1", **extra):
        arguments = {"repository": "lab/repo", "script": "plain", "scripts": SCRIPTS} | extra
        return submit(host, ctx("intake"), item=item, delivery_id=delivery, **arguments)

    return send


def all_runs(conn):
    return conn.execute("SELECT * FROM aisdlc.run ORDER BY id").fetchall()


def all_jobs(conn):
    return conn.execute("SELECT * FROM aisdlc.job ORDER BY id").fetchall()


def entries(conn, event):
    return conn.execute(
        "SELECT * FROM aisdlc.audit_entry WHERE event = %s ORDER BY seq", (event,)).fetchall()


def stop_run(conn, run_id):
    """Stop a run directly; the stop command is tested with the other owner actions."""
    with conn.transaction():
        conn.execute("UPDATE aisdlc.run SET state = 'stopped', reason = 'no', is_final = true"
                     " WHERE id = %s", (run_id,))
        conn.execute("UPDATE aisdlc.job SET status = 'done' WHERE run_id = %s", (run_id,))


# --- intake --------------------------------------------------------------------------------

def test_intake_creates_a_received_run_with_one_queued_job(host, intake):
    outcome = intake()
    run, job = all_runs(host)[0], all_jobs(host)[0]
    assert outcome.created is True
    assert (run["id"], run["state"], run["tracker_item_id"]) == (outcome.run_id, "received",
                                                                 "item-1")
    assert (run["repository"], run["script"], run["is_final"]) == ("lab/repo", "plain", False)
    assert (job["run_id"], job["status"], job["class"]) == (outcome.run_id, "queued", 2)


def test_a_p0_item_is_queued_in_the_urgent_class(host, intake):
    intake(priority="p0")
    assert all_jobs(host)[0]["class"] == 0


@pytest.mark.parametrize("script,declared", sorted(SCRIPTS.items()))
def test_release_enabled_comes_from_the_script(host, intake, script, declared):
    intake(script=script)
    assert all_runs(host)[0]["release_enabled"] is declared


def test_an_unknown_script_is_refused(host, intake):
    with pytest.raises(CommitRefused) as refusal:
        intake(script="missing")
    assert refusal.value.reason == "unknown_script"
    assert all_runs(host) == []


def test_five_redeliveries_and_an_edit_give_one_run(host, intake):
    first = intake(delivery="d-1")
    repeats = [intake(delivery="d-1") for _ in range(5)]
    edited = intake(delivery="d-2", priority="p0", script="releasing")
    assert {r.run_id for r in repeats + [edited]} == {first.run_id}
    assert not any(r.created for r in repeats + [edited])
    assert (len(all_runs(host)), len(all_jobs(host))) == (1, 1)
    assert (all_runs(host)[0]["priority"], all_runs(host)[0]["script"]) == ("normal", "plain")


def test_concurrent_deliveries_give_one_run(host, open_connection, ctx):
    connections = [open_connection("host") for _ in range(4)]
    barrier, outcomes, failures = threading.Barrier(4), [], []

    def deliver(conn, number):
        barrier.wait()
        try:
            outcomes.append(submit(conn, ctx("intake"), item="same", delivery_id=f"d-{number}",
                                   repository="lab/repo", script="plain", scripts=SCRIPTS))
        except Exception as error:  # reported by the assertion below
            failures.append(error)

    threads = [threading.Thread(target=deliver, args=(c, n))
               for n, c in enumerate(connections)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert failures == []
    assert sorted(o.created for o in outcomes) == [False, False, False, True]
    assert (len(all_runs(host)), len(all_jobs(host))) == (1, 1)


def test_the_delivery_id_is_kept_in_the_intake_audit_entry(host, intake):
    outcome = intake(delivery="delivery-abc")
    (entry,) = entries(host, "run_received")
    assert (entry["run_id"], entry["role"]) == (outcome.run_id, "intake")
    assert entry["detail"]["delivery_id"] == "delivery-abc"
    assert entry["detail"]["tracker_item_id"] == "item-1"


def test_intake_writes_nothing_when_the_audit_cannot_be_written(host, ctx, tmp_path):
    from dataclasses import replace

    from aisdlc.audit.anchor import Anchor

    broken = replace(ctx("intake"), anchor=Anchor(tmp_path / "missing" / "anchor.jsonl"))
    with pytest.raises(OSError):
        submit(host, broken, item="item-1", delivery_id="d", repository="lab/repo",
               script="plain", scripts=SCRIPTS)
    assert (all_runs(host), all_jobs(host)) == ([], [])


def test_intake_is_accepted_while_the_switch_is_active(host, intake, state_dir):
    (state_dir / LATCH_NAME).touch()
    assert intake().created is True
    assert all_jobs(host)[0]["status"] == "queued"


# --- owner retry ---------------------------------------------------------------------------

def test_owner_retry_gives_one_linked_run_and_leaves_the_old_one_unchanged(
        host, owner, ctx, intake):
    old_id = intake(script="releasing", priority="p0").run_id
    stop_run(host, old_id)
    before = all_runs(host)[0]

    new_id = retry(owner, ctx("owner"), old_id)

    old, new = all_runs(host)
    assert old == before
    assert (new["id"], new["retry_of"], new["state"], new["step_seq"]) == (
        new_id, old_id, "received", 0)
    for column in ("tracker_item_id", "repository", "kind", "priority", "script",
                   "release_enabled"):
        assert new[column] == old[column], column
    (job,) = [j for j in all_jobs(host) if j["run_id"] == new_id]
    assert (job["status"], job["class"]) == ("queued", 0)
    (entry,) = entries(host, "run_retried")
    assert (entry["run_id"], entry["detail"]["new_run_id"]) == (old_id, new_id)


def test_a_second_retry_is_refused_while_the_first_is_unfinished(host, owner, ctx, intake):
    old_id = intake().run_id
    stop_run(host, old_id)
    retry(owner, ctx("owner"), old_id)
    with pytest.raises(CommitRefused) as refusal:
        retry(owner, ctx("owner"), old_id)
    assert refusal.value.reason == "item_has_unfinished_run"
    assert len(all_runs(host)) == 2


def test_redelivery_after_a_retry_reports_the_newest_run(host, owner, ctx, intake):
    old_id = intake().run_id
    stop_run(host, old_id)
    new_id = retry(owner, ctx("owner"), old_id)
    outcome = intake(delivery="d-9")
    assert (outcome.run_id, outcome.created) == (new_id, False)
    assert len(all_runs(host)) == 2


@pytest.mark.parametrize("state", ["received", "planning", "shadow_complete", "merged"])
def test_retry_of_a_run_that_is_not_stopped_is_refused(host, owner, ctx, make_run, state):
    run_id = make_run(state)
    with pytest.raises(CommitRefused) as refusal:
        retry(owner, ctx("owner"), run_id)
    assert refusal.value.reason == "not_stopped"
    assert len(all_runs(host)) == 1


def test_retry_by_the_host_role_is_refused(host, ctx, make_run):
    run_id = make_run("stopped")
    with pytest.raises(CommitRefused) as refusal:
        retry(host, ctx("owner"), run_id)
    assert refusal.value.reason == "not_owner"
    assert len(all_runs(host)) == 1


def test_retry_is_refused_while_the_switch_is_active(host, owner, ctx, make_run, state_dir):
    run_id = make_run("stopped")
    (state_dir / LATCH_NAME).touch()
    with pytest.raises(CommitRefused) as refusal:
        retry(owner, ctx("owner"), run_id)
    assert refusal.value.reason == "switch_active"
    assert (len(all_runs(host)), all_jobs(host)) == (1, [])
