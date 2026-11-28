"""FR-014, FR-015: appending to the audit chain and its outside anchor (T008)."""

from __future__ import annotations

import json
import threading

import pytest
from psycopg import errors

from aisdlc.audit.anchor import recover
from aisdlc.audit.chain import GENESIS, audited_transaction, entry_hash

pytestmark = pytest.mark.integration


class Boom(Exception):
    pass


def entries(conn):
    return conn.execute("SELECT * FROM aisdlc.audit_entry ORDER BY seq").fetchall()


def append(conn, anchor, clock, event="e", role="worker", **kwargs):
    with audited_transaction(conn, anchor, clock) as audit:
        return audit.append(role=role, event=event, **kwargs)


def assert_chain(rows):
    previous = GENESIS
    for number, row in enumerate(rows, start=1):
        assert row["seq"] == number
        assert row["prev_hash"] == previous
        assert row["hash"] == entry_hash(row)
        previous = row["hash"]


def test_entries_are_chained_and_recomputable_from_the_database(host, anchor, clock):
    append(host, anchor, clock, "first", run_id=7, input_fingerprints=["a", "b"],
           detail={"b": [1, None, True], "a": "ünïcode"})
    append(host, anchor, clock, "second")
    rows = entries(host)
    assert [r["event"] for r in rows] == ["first", "second"]
    assert_chain(rows)


def test_changing_any_field_changes_the_hash(host, anchor, clock):
    append(host, anchor, clock, detail={"a": 1})
    row = entries(host)[0]
    for key, value in [("event", "x"), ("role", "owner"), ("run_id", 9), ("seq", 2),
                       ("detail", {"a": 2}), ("input_fingerprints", ["z"]),
                       ("prev_hash", "f" * 64)]:
        assert entry_hash(row | {key: value}) != row["hash"]


@pytest.mark.parametrize("role", [None, ""])
def test_role_is_required(host, anchor, clock, role):
    with pytest.raises((ValueError, errors.IntegrityError)):
        append(host, anchor, clock, role=role)
    assert entries(host) == []


def test_floats_are_refused_because_they_may_not_survive_storage(host, anchor, clock):
    with pytest.raises(ValueError):
        append(host, anchor, clock, detail={"cost": 0.1})
    assert entries(host) == []


def test_sequence_has_no_gap_after_a_rollback(host, anchor, clock):
    append(host, anchor, clock)
    with pytest.raises(Boom), audited_transaction(host, anchor, clock) as audit:
        audit.append(role="worker", event="rolled back")
        raise Boom
    append(host, anchor, clock)
    assert_chain(entries(host))
    assert len(entries(host)) == 2


def test_several_entries_in_one_transaction(host, anchor, clock):
    with audited_transaction(host, anchor, clock) as audit:
        audit.append(role="worker", event="a")
        audit.append(role="worker", event="b")
    assert_chain(entries(host))
    state = anchor.read()
    assert [x.status for x in state] == ["confirmed", "confirmed"]


def test_concurrent_appends_stay_gapless(open_connection, anchor, clock):
    failures = []

    def work(conn):
        try:
            for _ in range(15):
                append(conn, anchor, clock)
        except Exception as error:  # surfaced below
            failures.append(error)

    threads = [threading.Thread(target=work, args=(open_connection("host"),)) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert failures == []
    rows = entries(open_connection("host"))
    assert len(rows) == 60
    assert_chain(rows)


def lines(anchor):
    return [json.loads(x) for x in anchor.path.read_text().splitlines()]


def test_intent_is_on_disk_before_commit_and_confirmed_after(host, anchor, clock):
    with audited_transaction(host, anchor, clock) as audit:
        written = audit.append(role="worker", event="e")
        assert [(x["t"], x["seq"], x["hash"]) for x in lines(anchor)] == [
            ("intent", 1, written.hash)]
    assert [x["t"] for x in lines(anchor)] == ["intent", "confirm"]


def test_if_the_anchor_cannot_be_written_nothing_is_committed(host, clock, tmp_path):
    from aisdlc.audit.anchor import Anchor

    broken = Anchor(tmp_path / "no-such-directory" / "anchor.jsonl")
    with pytest.raises(OSError):
        append(host, broken, clock)
    assert entries(host) == []


def test_recovery_confirms_a_committed_entry_and_aborts_a_missing_one(host, anchor, clock):
    append(host, anchor, clock)
    row = entries(host)[0]
    # Committed but never confirmed: remove the confirm line.
    anchor.path.write_text(anchor.path.read_text().splitlines()[0] + "\n")
    # Intended but never committed.
    anchor.intent(2, "c" * 64)
    recover(host, anchor)
    assert {(x.seq, x.hash, x.status) for x in anchor.read()} == {
        (1, row["hash"], "confirmed"), (2, "c" * 64, "aborted")}


def test_recovery_aborts_an_intent_whose_number_was_reused(host, anchor, clock):
    anchor.intent(1, "d" * 64)
    append(host, anchor, clock)
    recover(host, anchor)
    statuses = {x.hash: x.status for x in anchor.read()}
    assert statuses["d" * 64] == "aborted"
    assert statuses[entries(host)[0]["hash"]] == "confirmed"


def test_recovery_waits_for_a_write_in_progress(open_connection, anchor, clock):
    writer, recoverer = open_connection("host"), open_connection("host")
    finished = threading.Event()

    def run_recovery():
        recover(recoverer, anchor)
        finished.set()

    with audited_transaction(writer, anchor, clock) as audit:
        written = audit.append(role="worker", event="in progress")
        thread = threading.Thread(target=run_recovery)
        thread.start()
        assert not finished.wait(0.7), "recovery judged an uncommitted write"
    thread.join(timeout=10)
    assert finished.is_set()
    assert [(x.hash, x.status) for x in anchor.read()] == [(written.hash, "confirmed")]


def test_a_torn_last_line_is_ignored_and_does_not_corrupt_later_lines(host, anchor, clock):
    append(host, anchor, clock)
    with anchor.path.open("a") as handle:
        handle.write('{"t":"intent","seq":2,"ha')
    assert [x.seq for x in anchor.read()] == [1]
    anchor.intent(3, "e" * 64)
    assert [x.seq for x in anchor.read()] == [1, 3]
