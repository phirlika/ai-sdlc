"""The constraints, grants and triggers in data-model.md (T007)."""

from __future__ import annotations

import pytest
from psycopg import errors

pytestmark = pytest.mark.integration

REFUSED = (errors.InsufficientPrivilege, errors.RaiseException)


def insert_run(conn, **overrides):
    values = {
        "tracker_item_id": "i1", "repository": "lab/repo", "kind": "normal",
        "priority": "normal", "state": "received", "parked_from": None, "reason": None,
        "is_final": False, "release_enabled": False, "retry_of": None, "risk_tier": None,
        "attempts": 0, "step_seq": 0, "format_version": 1, "script": "s",
    } | overrides
    columns = ", ".join(values)
    marks = ", ".join(["%s"] * len(values))
    return conn.execute(
        f"INSERT INTO aisdlc.run ({columns}) VALUES ({marks}) RETURNING id",
        list(values.values()),
    ).fetchone()["id"]


# --- run -------------------------------------------------------------------------------

@pytest.mark.parametrize("overrides", [
    {"kind": "other"}, {"priority": "p1"}, {"state": "nonsense"}, {"tracker_item_id": None},
    {"repository": None}, {"script": None}, {"attempts": -1}, {"step_seq": -1},
    {"format_version": 0}, {"risk_tier": "low"},
    {"state": "stopped", "is_final": True},                       # reason required
    {"state": "stopped", "is_final": True, "reason": ""},
    {"state": "coding", "parked_from": "planning"},               # only while parked
    {"is_final": True},                                           # received is not final
    {"state": "shadow_complete", "is_final": False},
    {"state": "merged", "release_enabled": False, "is_final": False},
    {"state": "merged", "release_enabled": True, "is_final": True},
])
def test_run_rejects_invalid_rows(host, overrides):
    with pytest.raises(errors.IntegrityError):
        insert_run(host, **overrides)


@pytest.mark.parametrize("overrides", [
    {"parked_from": None, "reason": "r"}, {"parked_from": "coding", "reason": None},
    {"parked_from": "parked", "reason": "r"}, {"parked_from": "stopped", "reason": "r"},
])
def test_parked_run_needs_reason_and_a_resumable_origin(host, overrides):
    with pytest.raises(errors.IntegrityError), host.transaction():
        run_id = insert_run(host, state="parked", **overrides)
        host.execute("INSERT INTO aisdlc.run_blocker (run_id, kind, ref, reason)"
                     " VALUES (%s, 'step', 'x', 'r')", (run_id,))


def test_one_run_from_triggers_per_item(host):
    insert_run(host, state="stopped", is_final=True, reason="r")
    with pytest.raises(errors.UniqueViolation):
        insert_run(host)


def test_one_unfinished_run_per_item(host, owner):
    first = insert_run(host)
    with pytest.raises(errors.UniqueViolation):
        insert_run(owner, retry_of=first)


def test_only_the_owner_can_set_retry_of(host, owner):
    first = insert_run(host, state="stopped", is_final=True, reason="r")
    with pytest.raises(REFUSED):
        insert_run(host, retry_of=first)
    second = insert_run(owner, retry_of=first)
    with pytest.raises(REFUSED):
        host.execute("UPDATE aisdlc.run SET retry_of = NULL WHERE id = %s", (second,))


def test_parked_exactly_when_it_has_an_open_blocker(host, make_run):
    run_id = make_run("coding")
    # A blocker without parking.
    with pytest.raises(errors.RaiseException):
        host.execute("INSERT INTO aisdlc.run_blocker (run_id, kind, ref, reason)"
                     " VALUES (%s, 'step', 'x', 'r')", (run_id,))
    # Parking without a blocker.
    with pytest.raises(errors.RaiseException):
        host.execute("UPDATE aisdlc.run SET state='parked', parked_from='coding', reason='r'"
                     " WHERE id = %s", (run_id,))
    # Clearing the last blocker without leaving parked.
    parked = make_run("parked", parked_from="coding")
    with pytest.raises(errors.RaiseException):
        host.execute("UPDATE aisdlc.run_blocker SET cleared_at = now() WHERE run_id = %s",
                     (parked,))


def test_a_final_run_may_keep_no_open_blocker_rule(host, make_run):
    done = make_run("shadow_complete")
    assert done


# --- job, blockers, attempts, results ----------------------------------------------------

def insert_job(conn, run_id, **overrides):
    values = {"run_id": run_id, "class": 2, "status": "queued", "claim_token": None,
              "lease_expires_at": None} | overrides
    columns = ", ".join(values)
    marks = ", ".join(["%s"] * len(values))
    return conn.execute(f"INSERT INTO aisdlc.job ({columns}) VALUES ({marks}) RETURNING id",
                        list(values.values())).fetchone()["id"]


@pytest.mark.parametrize("overrides", [
    {"class": 3}, {"status": "other"}, {"status": "claimed"},
])
def test_job_rejects_invalid_rows(host, make_run, overrides):
    with pytest.raises(errors.IntegrityError):
        insert_job(host, make_run(), **overrides)


def test_one_open_job_per_run(host, make_run):
    run_id = make_run()
    first = insert_job(host, run_id)
    with pytest.raises(errors.UniqueViolation):
        insert_job(host, run_id)
    host.execute("UPDATE aisdlc.job SET status = 'done' WHERE id = %s", (first,))
    insert_job(host, run_id)


def test_enqueued_at_is_always_set(host, make_run):
    job = insert_job(host, make_run())
    row = host.execute("SELECT enqueued_at FROM aisdlc.job WHERE id=%s", (job,)).fetchone()
    assert row["enqueued_at"] is not None


@pytest.mark.parametrize("kind", ["other", None])
def test_blocker_kind_is_limited(host, make_run, kind):
    run_id = make_run("parked", parked_from="coding")
    with pytest.raises(errors.IntegrityError):
        host.execute("INSERT INTO aisdlc.run_blocker (run_id, kind, ref, reason)"
                     " VALUES (%s, %s, 'y', 'r')", (run_id, kind))


def test_one_open_blocker_per_kind_and_ref(host, make_run):
    run_id = make_run("parked", parked_from="coding")
    with pytest.raises(errors.UniqueViolation):
        host.execute("INSERT INTO aisdlc.run_blocker (run_id, kind, ref, reason)"
                     " VALUES (%s, 'step', 'seed', 'r')", (run_id,))


def insert_attempt(conn, run_id, **overrides):
    values = {"run_id": run_id, "step_seq": 0, "claim_token": 1, "outcome": None,
              "reset_at": None} | overrides
    columns = ", ".join(values)
    marks = ", ".join(["%s"] * len(values))
    return conn.execute(
        f"INSERT INTO aisdlc.step_attempt ({columns}) VALUES ({marks}) RETURNING id",
        list(values.values())).fetchone()["id"]


def test_attempt_outcome_is_limited(host, make_run):
    run_id = make_run()
    for outcome in (None, "succeeded", "failed", "abandoned"):
        insert_attempt(host, run_id, outcome=outcome)
    with pytest.raises(errors.IntegrityError):
        insert_attempt(host, run_id, outcome="other")


def test_only_the_owner_can_reset_attempts(host, owner, make_run):
    run_id = make_run()
    attempt = insert_attempt(host, run_id, outcome="failed")
    with pytest.raises(REFUSED):
        host.execute("UPDATE aisdlc.step_attempt SET reset_at = now() WHERE id=%s", (attempt,))
    with pytest.raises(REFUSED):
        insert_attempt(host, run_id, reset_at="2026-01-01T00:00:00Z")
    owner.execute("UPDATE aisdlc.step_attempt SET reset_at = now() WHERE id=%s", (attempt,))
    with pytest.raises(REFUSED):
        host.execute("UPDATE aisdlc.step_attempt SET reset_at = NULL WHERE id=%s", (attempt,))


def test_one_result_per_step_and_results_are_immutable(host, make_run):
    run_id = make_run()
    sql = ("INSERT INTO aisdlc.step_result (run_id, step_seq, node, output, claim_token)"
           " VALUES (%s, 0, 'n', '{}', 1)")
    host.execute(sql, (run_id,))
    with pytest.raises(errors.UniqueViolation):
        host.execute(sql, (run_id,))
    with pytest.raises(errors.InsufficientPrivilege):
        host.execute("UPDATE aisdlc.step_result SET node = 'x'")


# --- intended actions ---------------------------------------------------------------------

def insert_action(conn, run_id, **overrides):
    values = {"run_id": run_id, "work_item_id": "main", "step": "plan/comment",
              "fingerprint": "f1", "kind": "comment", "target": "i1", "content": "{}",
              "status": "pending", "failures": 0} | overrides
    columns = ", ".join(values)
    marks = ", ".join(["%s"] * len(values))
    return conn.execute(
        f"INSERT INTO aisdlc.intended_action ({columns}) VALUES ({marks}) RETURNING id",
        list(values.values())).fetchone()["id"]


@pytest.mark.parametrize("overrides", [
    {"status": "other"}, {"failures": -1}, {"fingerprint": None}, {"work_item_id": None},
    {"step": None},
])
def test_action_rejects_invalid_rows(host, make_run, overrides):
    with pytest.raises(errors.IntegrityError):
        insert_action(host, make_run(), **overrides)


def test_action_key_is_unique(host, make_run):
    run_id = make_run()
    insert_action(host, run_id)
    with pytest.raises(errors.UniqueViolation):
        insert_action(host, run_id)
    insert_action(host, run_id, fingerprint="f2")
    insert_action(host, run_id, step="plan/label")
    insert_action(host, run_id, work_item_id="other")


ALLOWED_ACTION_MOVES = {
    ("pending", "delivered"), ("pending", "set_aside"), ("pending", "cancelled"),
    ("set_aside", "cancelled"), ("set_aside", "pending"),
}
ACTION_STATUSES = ("pending", "delivered", "set_aside", "cancelled")


@pytest.mark.parametrize("old,new", [
    (a, b) for a in ACTION_STATUSES for b in ACTION_STATUSES if a != b])
def test_action_status_moves(host, make_run, old, new):
    action = insert_action(host, make_run(), status=old)
    sql = "UPDATE aisdlc.intended_action SET status = %s WHERE id = %s"
    if (old, new) in ALLOWED_ACTION_MOVES:
        host.execute(sql, (new, action))
    else:
        with pytest.raises(errors.RaiseException):
            host.execute(sql, (new, action))


# --- approvals ----------------------------------------------------------------------------

def insert_approval(conn, run_id, **overrides):
    values = {"run_id": run_id, "gate": "plan", "fingerprint": "f1", "status": "waiting",
              "approver": None, "decided_at": None} | overrides
    columns = ", ".join(values)
    marks = ", ".join(["%s"] * len(values))
    return conn.execute(
        f"INSERT INTO aisdlc.approval ({columns}) VALUES ({marks}) RETURNING id",
        list(values.values())).fetchone()["id"]


DECIDE = ("UPDATE aisdlc.approval SET status = %s, approver = 'a human', decided_at = now()"
          " WHERE id = %s")


@pytest.mark.parametrize("overrides", [
    {"gate": "other"}, {"status": "other"}, {"fingerprint": None}, {"fingerprint": ""},
])
def test_approval_rejects_invalid_rows(host, make_run, overrides):
    with pytest.raises(errors.IntegrityError):
        insert_approval(host, make_run(), **overrides)


@pytest.mark.parametrize("approver,decided", [
    (None, "now()"), ("", "now()"), ("a human", None)])
def test_a_decision_needs_a_human_and_a_time(owner, make_run, approver, decided):
    approval = insert_approval(owner, make_run())
    with pytest.raises(errors.IntegrityError):
        owner.execute(
            "UPDATE aisdlc.approval SET status='approved', approver=%s, decided_at=%s"
            " WHERE id=%s",
            (approver, "2026-01-01T00:00:00Z" if decided else None, approval))


@pytest.mark.parametrize("status", ["approved", "rejected"])
def test_only_the_owner_can_decide(host, owner, make_run, status):
    approval = insert_approval(host, make_run())
    with pytest.raises(REFUSED):
        host.execute(DECIDE, (status, approval))
    with pytest.raises(REFUSED):
        insert_approval(host, make_run(), status=status, approver="a", decided_at="2026-01-01Z")
    owner.execute(DECIDE, (status, approval))


def test_a_decision_cannot_be_rewritten_only_voided(host, owner, make_run):
    approval = insert_approval(host, make_run())
    owner.execute(DECIDE, ("approved", approval))
    for statement in (
        "UPDATE aisdlc.approval SET approver = 'someone else' WHERE id = %s",
        "UPDATE aisdlc.approval SET decided_at = now() + interval '1 day' WHERE id = %s",
        "UPDATE aisdlc.approval SET status = 'waiting' WHERE id = %s",
    ):
        with pytest.raises(REFUSED):
            host.execute(statement, (approval,))
    host.execute("UPDATE aisdlc.approval SET status = 'void' WHERE id = %s", (approval,))
    with pytest.raises(REFUSED):
        owner.execute(DECIDE, ("approved", approval))


@pytest.mark.parametrize("column,value", [
    ("fingerprint", "f2"), ("gate", "change")])
def test_what_was_asked_for_cannot_change(host, make_run, column, value):
    approval = insert_approval(host, make_run())
    with pytest.raises(REFUSED):
        host.execute(f"UPDATE aisdlc.approval SET {column} = %s WHERE id = %s",
                     (value, approval))


def test_one_waiting_approval_per_gate(host, make_run):
    run_id = make_run()
    insert_approval(host, run_id)
    with pytest.raises(errors.UniqueViolation):
        insert_approval(host, run_id, fingerprint="f2")


# --- notices, audit, kill switch, grants --------------------------------------------------

def test_notice_cause_is_unique_and_comment_status_limited(host):
    sql = ("INSERT INTO aisdlc.notice (cause_key, message, comment_status)"
           " VALUES (%s, 'm', %s)")
    host.execute(sql, ("c1", "pending"))
    with pytest.raises(errors.UniqueViolation):
        host.execute(sql, ("c1", "pending"))
    with pytest.raises(errors.IntegrityError):
        host.execute(sql, ("c2", "other"))


def insert_audit(conn, seq=1, role="worker", prev="p", digest="h"):
    conn.execute(
        "INSERT INTO aisdlc.audit_entry (seq, at, role, event, input_fingerprints, detail,"
        " prev_hash, hash) VALUES (%s, now(), %s, 'e', '[]', '{}', %s, %s)",
        (seq, role, prev, digest))


@pytest.mark.parametrize("kwargs", [
    {"role": None}, {"role": ""}, {"prev": None}, {"digest": None}, {"seq": 0}])
def test_audit_entry_rejects_invalid_rows(host, kwargs):
    with pytest.raises(errors.IntegrityError):
        insert_audit(host, **kwargs)


def test_audit_sequence_is_unique(host):
    insert_audit(host)
    with pytest.raises(errors.UniqueViolation):
        insert_audit(host, digest="h2")


@pytest.mark.parametrize("role", ["host", "owner", "admin"])
@pytest.mark.parametrize("statement", [
    "UPDATE aisdlc.audit_entry SET event = 'x'", "DELETE FROM aisdlc.audit_entry"])
def test_audit_is_insert_only(open_connection, host, role, statement):
    insert_audit(host)
    with pytest.raises(REFUSED):
        open_connection(role).execute(statement)


@pytest.mark.parametrize("role", ["host", "owner"])
def test_audit_cannot_be_truncated_or_protection_removed(open_connection, role):
    conn = open_connection(role)
    for statement in ("TRUNCATE aisdlc.audit_entry",
                      "ALTER TABLE aisdlc.audit_entry DISABLE TRIGGER ALL",
                      "DROP TABLE aisdlc.audit_entry"):
        with pytest.raises(errors.InsufficientPrivilege):
            conn.execute(statement)


def test_only_the_owner_can_change_the_kill_switch(host, owner):
    for statement in ("UPDATE aisdlc.kill_switch SET active = true",
                      "DELETE FROM aisdlc.kill_switch",
                      "INSERT INTO aisdlc.kill_switch (id) VALUES (true)"):
        with pytest.raises(errors.InsufficientPrivilege):
            host.execute(statement)
    owner.execute("UPDATE aisdlc.kill_switch SET active = true, activation_audited = false")
    row = host.execute("SELECT active, activation_audited FROM aisdlc.kill_switch").fetchone()
    assert row == {"active": True, "activation_audited": False}


def test_there_is_exactly_one_kill_switch_row(admin):
    with pytest.raises(errors.IntegrityError):
        admin.execute("INSERT INTO aisdlc.kill_switch (id) VALUES (true)")
    with pytest.raises(errors.IntegrityError):
        admin.execute("INSERT INTO aisdlc.kill_switch (id) VALUES (false)")


@pytest.mark.parametrize("role", ["host", "owner"])
def test_neither_role_can_delete_records_or_create_objects(open_connection, role):
    conn = open_connection(role)
    for table in ("run", "job", "run_blocker", "step_attempt", "step_result",
                  "intended_action", "approval", "notice"):
        with pytest.raises(errors.InsufficientPrivilege):
            conn.execute(f"DELETE FROM aisdlc.{table}")
    for statement in ("CREATE TABLE aisdlc.extra (x int)", "CREATE TABLE public.extra (x int)",
                      "CREATE ROLE sneaky"):
        with pytest.raises(errors.InsufficientPrivilege):
            conn.execute(statement)


@pytest.mark.parametrize("role", ["host", "owner"])
def test_roles_have_no_special_powers(admin, role):
    row = admin.execute(
        "SELECT rolsuper, rolcreaterole, rolcreatedb, rolbypassrls FROM pg_roles"
        " WHERE rolname = %s", (f"aisdlc_{role}",)).fetchone()
    assert not any(row.values())
