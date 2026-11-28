"""The graph that advances one run (research.md R1 to R3).

Our tables hold the truth. Each node is a run state, and the graph picks the next one from
the run row, never from where a checkpoint says it was. Every call starts at the beginning,
so a stale or lost checkpoint can waste work but cannot change a run. The graph ends at a
waiting, parked or final state; a decision gets a new job on the same thread, with no
`interrupt()`.

Anything a node raises reaches the caller: this module parks and retries nothing. A step's
attempts, retries and parks belong to `perform_step`.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from typing import TypedDict

# research.md R3. LangGraph reads this once, when first imported, so it is set before the
# imports below. Otherwise loading a tampered checkpoint can run code.
os.environ["LANGGRAPH_STRICT_MSGPACK"] = "true"

# ruff: noqa: E402
from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.errors import GraphRecursionError
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langsmith import tracing_context
from psycopg import Connection

from aisdlc.core import blockers, failpoints, transitions
from aisdlc.core.commit import CommitContext, commit_step
from aisdlc.core.types import JobClaim, RunSnapshot, StepResult
from aisdlc.graph import versions

# (script, state) -> the step to run, named "module:function".
StepRef = Callable[[str, str], str]
# Runs the named step for this snapshot and commits what comes of it
# (`StepAttempts.perform`).
PerformStep = Callable[[str, RunSnapshot], None]

# Where a recorded decision takes a waiting run. The model has no say in this.
_DECIDED = {(state, decision): target
            for (state, target), (_, decision) in transitions.REQUIRED_DECISION.items()}
# Every state a worker can move a run out of.
_NODES = tuple(s for s in transitions.STATES
               if s != "parked" and transitions.allowed_next(
                   s, release_enabled=True, parked_from=None))
# One graph move per step. It ends a script that never reaches a waiting or final state.
_RECURSION_LIMIT = 500
# What `advance` raises at that limit. Importing it from here keeps LangGraph's imports after
# the setting above.
RunawayGraph = GraphRecursionError


class _State(TypedDict):
    """All that is checkpointed: ids and a format version."""

    run_id: int
    format_version: int


def config_for(run_id: int) -> dict:
    return {"configurable": {"thread_id": str(run_id)}, "recursion_limit": _RECURSION_LIMIT}


def first_input(run_id: int) -> dict:
    return {"run_id": run_id, "format_version": versions.CURRENT_FORMAT_VERSION}


def open_checkpointer(conn: Connection) -> PostgresSaver:
    """`conn` must be in autocommit mode and return rows as dicts (`db.connection`)."""
    # None limits loading to LangGraph's safe types, whatever the environment says:
    # otherwise a tampered checkpoint can run code.
    return PostgresSaver(conn, serde=JsonPlusSerializer(allowed_msgpack_modules=None))


def check_checkpoint(checkpointer: PostgresSaver, run_id: int) -> None:
    """Raises `versions.FormatRefused` if the run's saved checkpoint must not be read."""
    saved = checkpointer.get_tuple(config_for(run_id))
    if saved is None:
        return
    values = saved.checkpoint["channel_values"]
    # Before the first node, the values are still under the input channel.
    versions.upgrade(values.get(START, values))


def _read_run(conn: Connection, run_id: int) -> dict:
    run = conn.execute("SELECT * FROM aisdlc.run WHERE id = %s", (run_id,)).fetchone()
    versions.check(run["format_version"])
    return run


def build_graph(conn: Connection, ctx: CommitContext, claim: JobClaim, *,
                checkpointer: PostgresSaver, step_ref: StepRef,
                perform_step: PerformStep) -> CompiledStateGraph:

    def choose(state: _State) -> str:
        run = _read_run(conn, state["run_id"])
        job = conn.execute("SELECT status FROM aisdlc.job WHERE id = %s",
                           (claim.job_id,)).fetchone()
        # A commit that reaches a waiting, parked or final state closes the job. A
        # decision made since then belongs to the next job.
        if job["status"] == "done" or run["state"] not in _NODES or run["is_final"]:
            return END
        gate = transitions.WAITING.get(run["state"])
        if gate and blockers.decision(conn, run["id"], gate) is None:
            return END
        return run["state"]

    def node_for(name: str) -> Callable[[_State], dict]:
        def node(state: _State) -> dict:
            run = _read_run(conn, state["run_id"])
            # LangGraph may run a node again. A committed step is reused, never repeated:
            # `commit_step` saves its result and advances the step number in one write, so
            # the number read here has no result yet. If the state has moved on, this
            # node has nothing left to do.
            if run["state"] != name:
                return {}
            snapshot = RunSnapshot(run["id"], name, run["step_seq"])
            gate = transitions.WAITING.get(name)
            if gate:
                made = blockers.decision(conn, run["id"], gate)
                # No step runs, so there is no attempt to record.
                commit_step(conn, ctx, claim, snapshot,
                            StepResult(next_state=_DECIDED[name, made]), node=name)
            else:
                perform_step(step_ref(run["script"], name), snapshot)
            failpoints.hit("after_step_commit")
            return {}

        return node

    graph = StateGraph(_State)
    for name in _NODES:
        graph.add_node(name, node_for(name))
    for source in (START, *_NODES):
        graph.add_conditional_edges(source, choose, [*_NODES, END])
    return graph.compile(checkpointer=checkpointer)


def advance(conn: Connection, ctx: CommitContext, claim: JobClaim, *,
            checkpointer: PostgresSaver, step_ref: StepRef,
            perform_step: PerformStep) -> None:
    """Run the claimed run's steps until it waits, parks or ends.

    Raises `versions.FormatRefused` before any step if saved state must not be read,
    `CommitRefused` if a commit is refused, `RunawayGraph` after too many moves, and
    whatever `perform_step` or `step_ref` raises.
    """
    graph = build_graph(conn, ctx, claim, checkpointer=checkpointer, step_ref=step_ref,
                        perform_step=perform_step)
    _read_run(conn, claim.run_id)
    check_checkpoint(checkpointer, claim.run_id)
    # LangSmith can be switched on from the environment, and it sends to another host.
    with tracing_context(enabled=False):
        graph.invoke(first_input(claim.run_id), config_for(claim.run_id), durability="sync")
