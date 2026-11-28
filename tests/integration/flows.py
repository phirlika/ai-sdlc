"""Drive runs through the real intake, claim and commit paths."""

from __future__ import annotations

from aisdlc.core.commit import CommitContext, commit_step, commit_system
from aisdlc.core.types import (
    ActionSpec,
    ApprovalRequest,
    BlockerSpec,
    Change,
    RunSnapshot,
    StepResult,
)
from aisdlc.queue.claim import claim_next
from aisdlc.queue.intake import submit

PATHS = {
    "plan": ("triaging", "planning", "awaiting_plan_approval"),
    "change": ("triaging", "planning", "test_authoring", "coding", "push_check",
               "awaiting_change_approval"),
}


class Flows:
    def __init__(self, host, switch, anchor, clock, limits) -> None:
        self.host, self.clock, self.limits = host, clock, limits
        self._parts = (switch, anchor, clock)
        self._items = 0

    def ctx(self, role: str) -> CommitContext:
        return CommitContext(*self._parts, role=role)

    def run(self, run_id: int) -> dict:
        return self.host.execute("SELECT * FROM aisdlc.run WHERE id = %s", (run_id,)).fetchone()

    def rows(self, table: str, run_id: int) -> list[dict]:
        return self.host.execute(
            f"SELECT * FROM aisdlc.{table} WHERE run_id = %s ORDER BY id", (run_id,)).fetchall()

    def open_jobs(self, run_id: int) -> list[dict]:
        return [j for j in self.rows("job", run_id) if j["status"] != "done"]

    def open_blockers(self, run_id: int) -> list[str]:
        return [b["kind"] for b in self.rows("run_blocker", run_id) if b["cleared_at"] is None]

    def new_run(self, *, priority: str = "normal") -> int:
        self._items += 1
        return submit(self.host, self.ctx("intake"), item=f"flow-{self._items}",
                      delivery_id="d", repository="lab/repo", script="s", scripts={"s": False},
                      priority=priority).run_id

    def claim(self, run_id: int):
        taken = claim_next(self.host, self._parts[0], self.limits, "w1")
        assert taken is not None and taken.run_id == run_id, taken
        return taken

    def commit(self, claim, result: StepResult):
        run = self.run(claim.run_id)
        snapshot = RunSnapshot(run["id"], run["state"], run["step_seq"])
        return commit_step(self.host, self.ctx("worker"), claim, snapshot, result, node="n")

    def walk(self, claim, *states: str, fingerprint: str = "f1") -> None:
        for state in states:
            gate = {"awaiting_plan_approval": "plan",
                    "awaiting_change_approval": "change"}.get(state)
            request = ApprovalRequest(gate, fingerprint) if gate else None
            self.commit(claim, StepResult(next_state=state, approval_request=request))

    def waiting(self, gate: str = "plan", *, fingerprint: str = "f1",
                priority: str = "normal") -> int:
        run_id = self.new_run(priority=priority)
        self.walk(self.claim(run_id), *PATHS[gate], fingerprint=fingerprint)
        return run_id

    def planning(self) -> tuple[int, object]:
        """A claimed run in `planning`."""
        run_id = self.new_run()
        claim = self.claim(run_id)
        self.walk(claim, "triaging", "planning")
        return run_id, claim

    def park(self, claim, kind: str, reason: str | None = None) -> None:
        """Park as the worker does: `step` consumes the step, the executor's parks do not."""
        blocker = BlockerSpec(kind, "", reason or f"{kind} reason")
        self.commit(claim, StepResult(next_state="parked", blocker=blocker,
                                      consumes_step=kind == "step"))

    def add_action(self, claim, kind: str = "tracker_comment", step: str = "plan/comment") -> int:
        self.commit(claim, StepResult(actions=(ActionSpec(
            kind=kind, target="item", content={"body": "b"}, work_item_id="main", step=step,
            fingerprint="a1"),)))
        return [a for a in self.rows("intended_action", claim.run_id)
                if a["step"] == step][0]["id"]

    def set_aside(self, run_id: int, action_id: int, reason: str = "tracker down") -> None:
        """What the dispatcher does after the last failed delivery."""
        def plan(conn, run):
            conn.execute("UPDATE aisdlc.intended_action SET status = 'set_aside', failures = 5"
                         " WHERE id = %s", (action_id,))
            return Change(event="action_set_aside", next_state="parked",
                          blocker=BlockerSpec("set_aside_action", str(action_id), reason))

        commit_system(self.host, self.ctx("dispatcher"), run_id, plan)
