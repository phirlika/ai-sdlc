"""T035: the LangGraph graph (research.md R1 to R3, contracts/ports.md "Step").

The graph picks each node from the run row. Its checkpoint is working memory only, so
nothing here may depend on where a checkpoint says the graph was.
"""

from __future__ import annotations

import os
import sys

import psycopg
import pytest
from langsmith.utils import tracing_is_enabled

from aisdlc.approvals import decisions
from aisdlc.core import failpoints, owner_actions
from aisdlc.core.commit import CommitRefused, commit_step
from aisdlc.core.types import ApprovalRequest, BlockerSpec, RunSnapshot, StepResult
from aisdlc.graph import build, versions
from aisdlc.runner.host import StepHost
from aisdlc.safety.registry import Registry
from tests.conftest import ROOT
from tests.integration.test_step_runner import CHILD, refuse_all

pytestmark = pytest.mark.integration

TO_PLAN = {
    "received": StepResult(next_state="triaging"),
    "triaging": StepResult(next_state="planning"),
    "planning": StepResult(next_state="awaiting_plan_approval",
                           approval_request=ApprovalRequest("plan", "f1")),
}
TO_CHANGE = TO_PLAN | {
    "planning": StepResult(next_state="test_authoring"),
    "test_authoring": StepResult(next_state="coding"),
    "coding": StepResult(next_state="push_check"),
    "push_check": StepResult(next_state="awaiting_change_approval",
                             approval_request=ApprovalRequest("change", "c1")),
}
RELEASE = {
    "merged": StepResult(next_state="releasing"),
    "releasing": StepResult(next_state="released"),
}


class Steps:
    """Stands in for the step runner. A state's entry is a result, or a list used in order."""

    def __init__(self, table: dict) -> None:
        self.table = {k: list(v) if isinstance(v, list) else v for k, v in table.items()}
        self.ran: list[str] = []
        self.before = lambda snapshot: None

    def __call__(self, ref: str, snapshot: RunSnapshot) -> StepResult:
        assert ref == f"script-s:{snapshot.state}"
        self.ran.append(snapshot.state)
        self.before(snapshot)
        found = self.table[snapshot.state]
        found = found.pop(0) if isinstance(found, list) else found
        if isinstance(found, Exception):
            raise found
        return found


def step_ref(script: str, state: str) -> str:
    return f"script-{script}:{state}"


def unrecorded(conn, flows, claim, run_step):
    """Runs and commits a step with no attempt rows: `StepAttempts` has its own tests."""
    def perform(ref, snapshot):
        commit_step(conn, flows.ctx("worker"), claim, snapshot, run_step(ref, snapshot),
                    node=snapshot.state)

    return perform


@pytest.fixture
def saver(open_connection):
    return build.open_checkpointer(open_connection("host"))


@pytest.fixture
def graph_parts(host, flows, saver):
    def parts(claim, steps, **replaced):
        return {"checkpointer": saver, "step_ref": step_ref,
                "perform_step": unrecorded(host, flows, claim, steps)} | replaced

    return parts


@pytest.fixture
def advance(host, flows, graph_parts):
    def go(claim, steps, **replaced):
        build.advance(host, flows.ctx("worker"), claim,
                      **graph_parts(claim, steps, **replaced))

    return go


@pytest.fixture
def decide(owner, flows):
    def go(run_id, gate, fingerprint, approve=True):
        extra = {} if approve else {"reason": "not yet"}
        (decisions.approve if approve else decisions.reject)(
            owner, flows.ctx("owner"), run_id, gate=gate, fingerprint=fingerprint,
            approver="ada", **extra)

    return go


def release_run(flows, host) -> int:
    run_id = flows.new_run()
    host.execute("UPDATE aisdlc.run SET release_enabled = true WHERE id = %s", (run_id,))
    return run_id


def nodes(host, run_id) -> list[str]:
    return [r["node"] for r in host.execute(
        "SELECT node FROM aisdlc.step_result WHERE run_id = %s ORDER BY step_seq", (run_id,))]


def checkpoints(saver, run_id) -> list:
    return list(saver.list({"configurable": {"thread_id": str(run_id)}}))


# --- routing from the run row -------------------------------------------------------------

def test_a_job_runs_one_step_per_state_and_ends_at_a_waiting_state(host, flows, advance):
    run_id = flows.new_run()
    steps = Steps(TO_PLAN)
    advance(flows.claim(run_id), steps)
    assert steps.ran == ["received", "triaging", "planning"]
    assert nodes(host, run_id) == steps.ran
    assert flows.run(run_id)["state"] == "awaiting_plan_approval"
    assert flows.open_jobs(run_id) == []


def test_a_step_that_stays_in_its_state_runs_again_under_the_next_number(host, flows,
                                                                         advance):
    run_id = flows.new_run()
    steps = Steps(TO_PLAN | {"received": [StepResult(), StepResult(next_state="triaging")]})
    advance(flows.claim(run_id), steps)
    assert steps.ran == ["received", "received", "triaging", "planning"]
    assert flows.run(run_id)["step_seq"] == 4


def test_a_waiting_run_with_no_decision_runs_nothing(host, flows, advance):
    run_id = flows.waiting("plan")
    host.execute("INSERT INTO aisdlc.job (run_id, class) VALUES (%s, 1)", (run_id,))
    steps = Steps({})
    advance(flows.claim(run_id), steps)
    assert steps.ran == []
    assert flows.run(run_id)["state"] == "awaiting_plan_approval"


def test_an_approval_is_applied_by_the_next_job_without_a_step(host, flows, advance, decide):
    run_id = flows.new_run()
    advance(flows.claim(run_id), Steps(TO_PLAN))
    decide(run_id, "plan", "f1")
    steps = Steps({})
    advance(flows.claim(run_id), steps)
    assert steps.ran == []
    assert flows.run(run_id)["state"] == "shadow_complete"
    assert nodes(host, run_id)[-1] == "awaiting_plan_approval"
    assert flows.open_jobs(run_id) == []


def test_a_rejection_sends_the_run_back_and_work_continues(flows, advance, decide):
    run_id = flows.new_run()
    advance(flows.claim(run_id), Steps(TO_PLAN))
    decide(run_id, "plan", "f1", approve=False)
    steps = Steps(TO_PLAN)
    advance(flows.claim(run_id), steps)
    assert steps.ran == ["planning"]
    assert flows.run(run_id)["state"] == "awaiting_plan_approval"
    assert [a["status"] for a in flows.rows("approval", run_id)] == ["rejected", "waiting"]


def test_a_rejected_change_goes_back_to_coding(flows, advance, decide):
    run_id = flows.new_run()
    advance(flows.claim(run_id), Steps(TO_CHANGE))
    decide(run_id, "change", "c1", approve=False)
    steps = Steps(TO_CHANGE)
    advance(flows.claim(run_id), steps)
    assert steps.ran == ["coding", "push_check"]


def test_merged_goes_on_to_release_only_when_release_is_enabled(host, flows, advance, decide):
    released = release_run(flows, host)
    advance(flows.claim(released), Steps(TO_CHANGE))
    decide(released, "change", "c1")
    steps = Steps(RELEASE)
    advance(flows.claim(released), steps)
    assert steps.ran == ["merged", "releasing"]
    assert flows.run(released)["state"] == "released"

    merged = flows.new_run()
    advance(flows.claim(merged), Steps(TO_CHANGE))
    decide(merged, "change", "c1")
    steps = Steps({})
    advance(flows.claim(merged), steps)
    assert steps.ran == []
    assert (flows.run(merged)["state"], flows.run(merged)["is_final"]) == ("merged", True)


def test_a_decision_made_just_after_the_wait_starts_is_left_for_the_next_job(
        flows, advance, decide, monkeypatch):
    run_id = flows.new_run()
    real = commit_step  # `unrecorded` commits the steps

    def commit_then_approve(*args, **kwargs):
        after = real(*args, **kwargs)
        if after.state == "awaiting_plan_approval":
            decide(run_id, "plan", "f1")
        return after

    monkeypatch.setattr(sys.modules[__name__], "commit_step", commit_then_approve)
    advance(flows.claim(run_id), Steps(TO_PLAN))
    assert flows.run(run_id)["state"] == "awaiting_plan_approval"
    assert [j["status"] for j in flows.open_jobs(run_id)] == ["queued"]


def test_a_park_ends_the_graph(flows, advance):
    run_id = flows.new_run()
    park = StepResult(next_state="parked", reason="needs a person",
                      blocker=BlockerSpec("step", "1", "needs a person"))
    steps = Steps(TO_PLAN | {"triaging": park})
    advance(flows.claim(run_id), steps)
    assert steps.ran == ["received", "triaging"]
    assert flows.run(run_id)["state"] == "parked"


def test_a_run_the_owner_stops_mid_step_gets_nothing_from_that_step(host, owner, flows,
                                                                    advance):
    run_id = flows.new_run()
    steps = Steps(TO_PLAN)
    steps.before = lambda snapshot: owner_actions.stop(
        owner, flows.ctx("owner"), run_id, reason="enough")
    with pytest.raises(CommitRefused):
        advance(flows.claim(run_id), steps)
    assert steps.ran == ["received"]
    assert nodes(host, run_id) == []


def test_a_failed_step_reaches_the_caller_and_the_next_call_starts_there(flows, advance):
    run_id = flows.new_run()
    claim = flows.claim(run_id)
    with pytest.raises(RuntimeError, match="boom"):
        advance(claim, Steps(TO_PLAN | {"planning": RuntimeError("boom")}))
    steps = Steps(TO_PLAN)
    advance(claim, steps)
    assert steps.ran == ["planning"]


def test_the_run_row_wins_over_a_checkpoint_that_is_behind(flows, advance):
    run_id = flows.new_run()
    claim = flows.claim(run_id)
    with pytest.raises(RuntimeError):
        advance(claim, Steps({"received": RuntimeError("stopped here")}))
    # The run moves on without the graph, so the checkpoint still points at `received`.
    flows.walk(claim, "triaging", "planning")
    steps = Steps(TO_PLAN)
    advance(claim, steps)
    assert steps.ran == ["planning"]


def test_deleting_the_checkpoints_changes_nothing(admin, flows, advance):
    run_id = flows.new_run()
    claim = flows.claim(run_id)
    with pytest.raises(RuntimeError):
        advance(claim, Steps(TO_PLAN | {"planning": RuntimeError("stopped here")}))
    admin.execute("TRUNCATE checkpoints, checkpoint_blobs, checkpoint_writes")
    steps = Steps(TO_PLAN)
    advance(claim, steps)
    assert steps.ran == ["planning"]
    assert flows.run(run_id)["state"] == "awaiting_plan_approval"


def test_a_replayed_node_reuses_the_committed_step(host, flows, graph_parts, monkeypatch):
    """A crash after the commit but before the checkpoint makes LangGraph run the node
    again. The step is committed, so it must not run a second time."""
    run_id = flows.new_run()
    claim = flows.claim(run_id)
    monkeypatch.setenv("AISDLC_TEST_MODE", "1")
    monkeypatch.setenv("AISDLC_FAILPOINT", "raise:after_step_commit")
    steps = Steps(TO_PLAN)
    graph = build.build_graph(host, flows.ctx("worker"), claim, **graph_parts(claim, steps))
    with pytest.raises(failpoints.FailpointHit):
        graph.invoke(build.first_input(run_id), build.config_for(run_id), durability="sync")
    assert (steps.ran, flows.run(run_id)["state"]) == (["received"], "triaging")
    monkeypatch.delenv("AISDLC_FAILPOINT")
    graph.invoke(None, build.config_for(run_id), durability="sync")
    assert steps.ran == ["received", "triaging", "planning"]
    assert nodes(host, run_id) == steps.ran


def test_a_replayed_node_does_not_rerun_a_step_that_stayed_in_its_state(host, flows,
                                                                        graph_parts,
                                                                        monkeypatch):
    run_id = flows.new_run()
    claim = flows.claim(run_id)
    monkeypatch.setenv("AISDLC_TEST_MODE", "1")
    monkeypatch.setenv("AISDLC_FAILPOINT", "raise:after_step_commit")
    steps = Steps(TO_PLAN | {"received": [StepResult(), StepResult(next_state="triaging")]})
    graph = build.build_graph(host, flows.ctx("worker"), claim, **graph_parts(claim, steps))
    with pytest.raises(failpoints.FailpointHit):
        graph.invoke(build.first_input(run_id), build.config_for(run_id), durability="sync")
    monkeypatch.delenv("AISDLC_FAILPOINT")
    graph.invoke(None, build.config_for(run_id), durability="sync")
    assert steps.ran == ["received", "received", "triaging", "planning"]


@pytest.mark.parametrize("state, parked_from", [("parked", "planning"), ("merged", None),
                                                ("stopped", None)])
def test_a_stray_job_for_a_parked_or_final_run_runs_nothing(host, flows, advance, make_run,
                                                            state, parked_from):
    run_id = make_run(state, parked_from=parked_from)
    host.execute("INSERT INTO aisdlc.job (run_id, class) VALUES (%s, 1)", (run_id,))
    steps = Steps({})
    advance(flows.claim(run_id), steps)
    assert steps.ran == []
    assert flows.run(run_id)["state"] == state


def test_a_checkpoint_altered_to_name_another_run_has_no_effect(admin, flows, advance):
    other = flows.new_run()
    flows.walk(flows.claim(other), "triaging")
    run_id = flows.new_run()
    claim = flows.claim(run_id)
    with pytest.raises(RuntimeError):
        advance(claim, Steps({"received": RuntimeError("stopped here")}))
    admin.execute(
        "UPDATE checkpoints SET checkpoint = jsonb_set(checkpoint, '{channel_values,run_id}',"
        " to_jsonb(%s::int)) WHERE thread_id = %s AND checkpoint->'channel_values' ? 'run_id'",
        (other, str(run_id)))
    advance(claim, Steps(TO_PLAN))
    assert flows.run(run_id)["state"] == "awaiting_plan_approval"
    assert flows.run(other)["state"] == "triaging"


# --- checkpoint settings ------------------------------------------------------------------

def test_the_checkpoint_holds_only_ids_and_a_format_version(flows, advance, saver):
    run_id = flows.new_run()
    advance(flows.claim(run_id), Steps(TO_PLAN))
    saved = checkpoints(saver, run_id)
    assert saved
    allowed = {"run_id", "format_version"}
    for item in saved:
        values = dict(item.checkpoint["channel_values"])
        values |= values.pop("__start__", {})
        assert {k for k in values if not k.startswith("branch:")} <= allowed
        assert all(type(values[k]) is int for k in allowed & set(values))


def test_each_checkpoint_is_saved_before_the_next_step_runs(flows, advance, open_connection):
    run_id = flows.new_run()
    reader = build.open_checkpointer(open_connection("host"))
    seen = []
    steps = Steps(TO_PLAN)
    steps.before = lambda snapshot: seen.append(
        reader.get_tuple(build.config_for(run_id)).metadata["step"])
    advance(flows.claim(run_id), steps)
    # One more graph move is saved before each step.
    assert seen == [0, 1, 2]


def test_checkpoints_are_read_with_a_strict_deserializer(saver):
    assert os.environ["LANGGRAPH_STRICT_MSGPACK"] == "true"
    # None allows only LangGraph's list of safe types; True would allow any callable.
    assert saver.serde._allowed_msgpack_modules is None


def test_nothing_is_traced_to_another_host(flows, advance, monkeypatch):
    from langsmith.utils import get_env_var

    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    get_env_var.cache_clear()
    try:
        assert tracing_is_enabled()
        seen = []
        steps = Steps(TO_PLAN)
        steps.before = lambda snapshot: seen.append(tracing_is_enabled())
        advance(flows.claim(flows.new_run()), steps)
        assert seen == [False, False, False]
    finally:
        get_env_var.cache_clear()


def test_the_host_can_save_checkpoints_but_not_delete_them(flows, advance, host, owner):
    advance(flows.claim(flows.new_run()), Steps(TO_PLAN))
    for table in ("checkpoints", "checkpoint_blobs", "checkpoint_writes"):
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            host.execute(f"DELETE FROM public.{table}")
        owner.execute(f"SELECT 1 FROM public.{table}")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            owner.execute(f"DELETE FROM public.{table}")


# --- format versions (FR-012) -------------------------------------------------------------

def save_checkpoint_version(admin, saver, flows, advance, version) -> tuple[int, object]:
    """A claimed run whose latest checkpoint carries `version`."""
    run_id = flows.new_run()
    claim = flows.claim(run_id)
    with pytest.raises(RuntimeError):
        advance(claim, Steps({"received": RuntimeError("stopped here")}))
    set_version(admin, run_id, version)
    return run_id, claim


def set_version(admin, run_id, version) -> None:
    # Whole numbers are stored inline in the checkpoint's JSON.
    change = ("checkpoint #- '{channel_values,format_version}'" if version is None else
              f"jsonb_set(checkpoint, '{{channel_values,format_version}}', '{version}')")
    admin.execute(f"UPDATE checkpoints SET checkpoint = {change} WHERE thread_id = %s",
                  (str(run_id),))


def test_an_unsupported_run_format_is_refused_before_any_step(host, flows, advance, saver):
    run_id = flows.new_run()
    claim = flows.claim(run_id)
    host.execute("UPDATE aisdlc.run SET format_version = 99 WHERE id = %s", (run_id,))
    steps = Steps({})
    with pytest.raises(versions.FormatRefused):
        advance(claim, steps)
    assert steps.ran == []
    assert checkpoints(saver, run_id) == []


def test_a_run_format_that_changes_between_steps_is_refused(host, flows, advance):
    run_id = flows.new_run()
    steps = Steps(TO_PLAN)
    steps.before = lambda snapshot: host.execute(
        "UPDATE aisdlc.run SET format_version = 99 WHERE id = %s", (run_id,))
    with pytest.raises(versions.FormatRefused):
        advance(flows.claim(run_id), steps)
    assert steps.ran == ["received"]


@pytest.mark.parametrize("version", [99, 0, None])
def test_an_unsupported_checkpoint_is_refused_before_any_step(admin, saver, flows, advance,
                                                              version):
    run_id, claim = save_checkpoint_version(admin, saver, flows, advance, version)
    steps = Steps({})
    with pytest.raises(versions.FormatRefused):
        advance(claim, steps)
    assert steps.ran == []


def test_a_crash_that_left_only_the_input_checkpoint_is_not_refused(admin, flows, advance,
                                                                    saver):
    run_id = flows.new_run()
    claim = flows.claim(run_id)
    with pytest.raises(RuntimeError):
        advance(claim, Steps({"received": RuntimeError("stopped here")}))
    admin.execute("DELETE FROM checkpoints WHERE thread_id = %s"
                  " AND (metadata->>'step')::int > -1", (str(run_id),))
    assert "__start__" in checkpoints(saver, run_id)[0].checkpoint["channel_values"]
    advance(claim, Steps(TO_PLAN))
    assert flows.run(run_id)["state"] == "awaiting_plan_approval"


def test_resume_is_refused_until_the_checkpoint_can_be_read(admin, owner, saver, flows,
                                                            advance):
    run_id, claim = save_checkpoint_version(admin, saver, flows, advance, 99)
    with pytest.raises(versions.FormatRefused) as refused:
        advance(claim, Steps({}))
    flows.commit(claim, versions.refusal_result(run_id, refused.value))
    with pytest.raises(CommitRefused) as still:
        owner_actions.resume(owner, flows.ctx("owner"), run_id)
    assert still.value.reason == "unsupported_format"
    assert flows.run(run_id)["state"] == "parked"
    set_version(admin, run_id, versions.CURRENT_FORMAT_VERSION)
    owner_actions.resume(owner, flows.ctx("owner"), run_id)
    assert flows.run(run_id)["state"] == "received"


# --- the real step runner -----------------------------------------------------------------

def test_the_graph_runs_each_step_in_a_real_step_runner(host, flows, advance, state_dir,
                                                        switch):
    step_host = StepHost(Registry(state_dir), owner="executor-test",
                         command=[sys.executable, "-c", CHILD, str(ROOT)],
                         check_switch=switch.file_state)
    run_id = flows.new_run()
    claim = flows.claim(run_id)
    advance(claim, None,
            step_ref=lambda script, state: "tests.runner_steps:walks_to_plan_review",
            perform_step=unrecorded(
                host, flows, claim,
                lambda ref, snapshot: step_host.run(ref, snapshot, refuse_all)))
    assert flows.run(run_id)["state"] == "awaiting_plan_approval"
    assert [a["fingerprint"] for a in flows.rows("approval", run_id)] == ["f1"]
