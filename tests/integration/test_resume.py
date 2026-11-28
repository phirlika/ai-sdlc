"""T020, format checks only: an unsupported saved format parks the run (FR-012).

The rest of T020 (kill and resume) needs the graph and the worker.
"""

from __future__ import annotations

import pytest

from aisdlc.core.commit import CommitRefused
from aisdlc.core.owner_actions import retry, stop
from aisdlc.graph.versions import CURRENT_FORMAT_VERSION, FormatRefused, check, refusal_result


def refuse(flows, host, claim, version: int = 99) -> FormatRefused:
    """What the worker does when the saved format of its claimed run is refused."""
    host.execute("UPDATE aisdlc.run SET format_version = %s WHERE id = %s",
                 (version, claim.run_id))
    with pytest.raises(FormatRefused) as refusal:
        check(flows.run(claim.run_id)["format_version"])
    flows.commit(claim, refusal_result(claim.run_id, refusal.value))
    return refusal.value


def test_format_version_unknown_parks_the_run_and_closes_its_job(flows, host):
    run_id, claim = flows.planning()
    before = flows.run(run_id)
    refusal = refuse(flows, host, claim)
    after = flows.run(run_id)
    assert (after["state"], after["parked_from"]) == ("parked", "planning")
    assert after["reason"] == str(refusal)
    assert flows.open_blockers(run_id) == ["format_version"]
    assert flows.open_jobs(run_id) == []
    assert after["step_seq"] == before["step_seq"]  # the step runs again after resume


def test_format_version_unknown_writes_one_notice_with_the_message(flows, host):
    run_id, claim = flows.planning()
    refusal = refuse(flows, host, claim)
    notices = flows.rows("notice", run_id)
    assert [n["message"] for n in notices] == [str(refusal)]


def test_format_version_unknown_does_not_block_the_next_run(flows, host):
    _, claim = flows.planning()
    waiting = flows.new_run()
    refuse(flows, host, claim)
    assert flows.claim(waiting).run_id == waiting


def test_format_version_unknown_run_can_be_stopped_then_retried(flows, host, owner):
    run_id, claim = flows.planning()
    refuse(flows, host, claim)
    owner_ctx = flows.ctx("owner")
    with pytest.raises(CommitRefused):
        retry(owner, owner_ctx, run_id)  # not stopped yet
    stop(owner, owner_ctx, run_id, reason="old format")
    new_id = retry(owner, owner_ctx, run_id)
    assert flows.run(new_id)["format_version"] == CURRENT_FORMAT_VERSION
    assert flows.run(run_id)["format_version"] == 99
