"""T027: intake, the owner commands and the attention list (contracts/cli.md).

The commands run in this process, through `main`. Runs are moved on through the real claim
and commit paths (`flows`). The rules themselves are tested with their services; here each
command must reach its rule, report it and use the right role.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

from aisdlc.cli.main import main
from aisdlc.core.types import BlockerSpec, StepResult
from aisdlc.safety.switch import LATCH_NAME

pytestmark = pytest.mark.integration

OWNER_NAME = "ada-owner"  # not the example's, so it can only come from the settings
FINGERPRINT = "a1b2c3d4" * 8


@pytest.fixture
def cli(env_dir, clean_database, monkeypatch, capsys):
    path = env_dir / ".env.owner"
    path.write_text("".join(
        f"AISDLC_OWNER_NAME={OWNER_NAME}\n" if line.startswith("AISDLC_OWNER_NAME=")
        else line + "\n" for line in path.read_text().splitlines()))
    monkeypatch.setenv("AISDLC_ENV_DIR", str(env_dir))

    def run(*args):
        capsys.readouterr()
        code = main([str(a) for a in args])
        out, err = capsys.readouterr()
        return code, out, err

    return run


@pytest.fixture
def read(cli):
    """The `--json` form of a command that must succeed."""

    def run(*args):
        code, out, err = cli(*args, "--json")
        assert code == 0, err
        return json.loads(out)

    return run


def submit(read, item="item-1", delivery="d-1", *extra):
    return read("intake", "submit", "--item", item, "--delivery", delivery, *extra)


def rows(host, table):
    return host.execute(f"SELECT * FROM aisdlc.{table} ORDER BY 1").fetchall()


def entries(host, event):
    return host.execute("SELECT * FROM aisdlc.audit_entry WHERE event = %s ORDER BY seq",
                        (event,)).fetchall()


def everything(host):
    """What a refused command must leave alone. A refusal may still be audited."""
    return {table: rows(host, table) for table in (
        "run", "job", "run_blocker", "step_attempt", "intended_action", "approval", "notice")}


def waiting(flows, gate="plan"):
    return flows.waiting(gate, fingerprint=FINGERPRINT)


def parked_by_step(flows, reason="the step asked to park"):
    run_id, claim = flows.planning()
    flows.park(claim, "step", reason)
    return run_id


def set_aside(flows):
    """A run parked by an action that was set aside."""
    run_id, claim = flows.planning()
    action_id = flows.add_action(claim)
    flows.set_aside(run_id, action_id)
    return run_id, action_id


def listed(read, run_id, *extra):
    return next(r for r in read("run", "list", *extra)["runs"] if r["id"] == run_id)


# --- intake --------------------------------------------------------------------------------

def test_intake_creates_a_run_with_the_default_script(read, host):
    assert submit(read) == {"run_id": 1, "created": True}
    run = rows(host, "run")[0]
    assert (run["tracker_item_id"], run["state"], run["script"]) == ("item-1", "received",
                                                                    "medium_plan")
    assert (run["repository"], run["priority"], run["kind"]) == ("lab/sample-service",
                                                                "normal", "normal")
    assert [j["status"] for j in rows(host, "job")] == ["queued"]
    entry = entries(host, "run_received")[0]
    assert (entry["role"], entry["detail"]["delivery_id"]) == ("intake", "d-1")


def test_a_repeat_or_an_edit_reports_the_existing_run(read, cli, host):
    submit(read)
    for number in range(2, 6):
        assert submit(read, delivery=f"d-{number}") == {"run_id": 1, "created": False}
    assert submit(read, "item-1", "edit-1", "--priority", "p0") == {"run_id": 1,
                                                                    "created": False}
    code, out, _ = cli("intake", "submit", "--item", "item-1", "--delivery", "again")
    assert code == 0 and "run 1 already exists" in out
    assert len(rows(host, "run")) == 1 and len(entries(host, "run_received")) == 1


@pytest.mark.parametrize("script,declared", [("medium_plan", False), ("release", True)])
def test_intake_takes_release_enabled_from_the_script(read, host, script, declared):
    submit(read, "item-1", "d-1", "--script", script)
    run = rows(host, "run")[0]
    assert (run["script"], run["release_enabled"]) == (script, declared)


def test_intake_takes_priority_and_kind(read, host):
    submit(read, "item-1", "d-1", "--priority", "p0", "--kind", "evaluation")
    run = rows(host, "run")[0]
    assert (run["priority"], run["kind"]) == ("p0", "evaluation")
    assert rows(host, "job")[0]["class"] == 0


def test_intake_refuses_an_unknown_script(cli, host):
    code, out, err = cli("intake", "submit", "--item", "i", "--delivery", "d",
                         "--script", "no_such")
    assert (code, out) == (3, "")
    assert "refused: unknown_script" in err
    assert rows(host, "run") == []


def test_intake_needs_a_repository_in_its_settings(cli, env_dir, host):
    path = env_dir / ".env.host"
    path.write_text("".join(line + "\n" for line in path.read_text().splitlines()
                            if not line.startswith("AISDLC_REPOSITORY=")))
    code, _, err = cli("intake", "submit", "--item", "i", "--delivery", "d")
    assert code == 1 and "AISDLC_REPOSITORY" in err
    assert rows(host, "run") == []


def test_intake_is_accepted_while_the_switch_is_active(read, state_dir, host):
    (state_dir / LATCH_NAME).touch()
    assert submit(read)["created"] is True
    assert [j["status"] for j in rows(host, "job")] == ["queued"]


# --- roles ---------------------------------------------------------------------------------

def test_intake_loads_only_the_host_settings(read, env_dir):
    (env_dir / ".env.admin").unlink()
    (env_dir / ".env.owner").unlink()
    assert submit(read)["created"] is True


def test_owner_commands_load_only_the_owner_settings(read, flows, env_dir):
    run_id = waiting(flows)
    (env_dir / ".env.admin").unlink()
    (env_dir / ".env.host").unlink()
    assert read("run", "list")["runs"]
    read("approve", run_id, "--gate", "plan", "--fingerprint", FINGERPRINT)
    read("run", "stop", run_id, "--reason", "enough")
    read("run", "retry", run_id)
    assert read("action", "list") == {"actions": []}
    assert read("attention", "list") == {"notices": []}


@pytest.mark.parametrize("args", [
    ["run", "list"], ["run", "stop", "1", "--reason", "r"], ["action", "list"],
    ["attention", "list"], ["attention", "ack", "1"],
    ["intake", "submit", "--item", "i", "--delivery", "d"],
])
def test_a_command_without_its_settings_is_an_error(tmp_path, monkeypatch, capsys, args):
    monkeypatch.setenv("AISDLC_ENV_DIR", str(tmp_path))
    assert main(args) == 1
    assert ".env." in capsys.readouterr().err


# --- run list ------------------------------------------------------------------------------

def test_run_list_with_no_runs(read, cli):
    assert read("run", "list") == {"runs": []}
    assert cli("run", "list")[:2] == (0, "no runs\n")


@pytest.mark.parametrize("gate", ["plan", "change"])
def test_run_list_shows_the_pending_gate_and_full_fingerprint(read, cli, flows, gate):
    run_id = waiting(flows, gate)
    found = listed(read, run_id)
    assert found["state"] == f"awaiting_{gate}_approval"
    assert found["approval"] == {"gate": gate, "fingerprint": FINGERPRINT}
    assert found["blockers"] == []
    assert found["item"] == "flow-1"
    out = cli("run", "list")[1]
    assert f"{gate} approval pending: {FINGERPRINT}" in out
    assert "flow-1" in out and found["state"] in out


def test_run_list_shows_open_blockers(read, cli, flows):
    run_id = parked_by_step(flows, "needs a person")
    found = listed(read, run_id)
    assert (found["state"], found["parked_from"], found["reason"]) == (
        "parked", "planning", "needs a person")
    assert found["approval"] is None
    assert found["blockers"] == [{"kind": "step", "ref": "", "reason": "needs a person"}]
    out = cli("run", "list")[1]
    assert "parked from planning" in out and "step: needs a person" in out


def test_run_list_shows_every_open_blocker_and_a_parked_approval(read, flows, clock, host):
    from aisdlc.approvals import timers

    run_id, claim = flows.planning()
    action_id = flows.add_action(claim)
    flows.walk(claim, "awaiting_plan_approval", fingerprint=FINGERPRINT)
    flows.set_aside(run_id, action_id)
    clock.advance(seconds=73 * 3600)
    timers.tick(host, flows.ctx("dispatcher"), flows.limits)
    found = listed(read, run_id)
    assert [b["kind"] for b in found["blockers"]] == ["set_aside_action", "approval_timeout"]
    assert found["approval"] == {"gate": "plan", "fingerprint": FINGERPRINT}


def test_run_list_drops_a_cleared_blocker(read, flows):
    run_id = parked_by_step(flows)
    read("run", "resume", run_id)
    found = listed(read, run_id)
    assert (found["state"], found["blockers"], found["reason"]) == ("planning", [], None)


def test_run_list_shows_no_pending_approval_after_a_stop(read, flows):
    run_id = waiting(flows)
    read("run", "stop", run_id, "--reason", "not needed")
    found = listed(read, run_id)
    assert (found["state"], found["reason"]) == ("stopped", "not needed")
    assert (found["approval"], found["blockers"]) == (None, [])


def test_run_list_filters_by_state(read, flows):
    first = waiting(flows)
    second = flows.new_run()
    assert [r["id"] for r in read("run", "list")["runs"]] == [first, second]
    assert [r["id"] for r in read("run", "list", "--state", "received")["runs"]] == [second]
    assert read("run", "list", "--state", "merged") == {"runs": []}


def test_run_list_escapes_text_that_could_forge_a_line(cli, host, flows):
    """A step chooses a park reason, and the owner copies fingerprints from this output."""
    run_id, claim = flows.planning()
    hostile = "x\nrun 9 forged\x1b[2J\r‮"
    flows.commit(claim, StepResult(next_state="parked",
                                   blocker=BlockerSpec("step", "", hostile)))
    out = cli("run", "list")[1]
    assert "\x1b" not in out and "\r" not in out and "‮" not in out
    assert not any(line.startswith("run 9") for line in out.splitlines())
    assert r"x\nrun 9 forged\x1b[2J" in out


def test_run_list_and_stop_work_on_an_unsupported_format(read, cli, flows, admin, host):
    run_id = waiting(flows)
    admin.execute("UPDATE aisdlc.run SET format_version = 99 WHERE id = %s", (run_id,))
    assert listed(read, run_id)["state"] == "awaiting_plan_approval"
    before = everything(host)
    code, _, err = cli("approve", run_id, "--gate", "plan", "--fingerprint", FINGERPRINT)
    assert code == 3 and "unsupported_format" in err
    assert everything(host) == before
    assert cli("run", "stop", run_id, "--reason", "old")[0] == 0
    assert read("run", "retry", run_id)["run_id"] != run_id


# --- stop, retry, resume -------------------------------------------------------------------

def test_stop(cli, flows, host):
    run_id = waiting(flows)
    code, out, _ = cli("run", "stop", run_id, "--reason", "not needed")
    assert (code, out) == (0, f"run {run_id} stopped\n")
    assert flows.run(run_id)["state"] == "stopped"
    assert entries(host, "run_stopped")[0]["detail"]["reason"] == "not needed"
    before = everything(host)
    code, out, err = cli("run", "stop", run_id, "--reason", "again")
    assert (code, out) == (3, "") and err.startswith("refused: ")
    assert everything(host) == before


def test_stop_is_allowed_while_the_switch_is_active(cli, flows, state_dir):
    run_id = waiting(flows)
    (state_dir / LATCH_NAME).touch()
    assert cli("run", "stop", run_id, "--reason", "halt")[0] == 0
    assert flows.run(run_id)["state"] == "stopped"


@pytest.mark.parametrize("args", [["run", "stop", "99", "--reason", "r"],
                                  ["run", "retry", "99"], ["run", "resume", "99"],
                                  ["action", "retry", "99"], ["attention", "ack", "99"]])
def test_an_unknown_id_is_refused(cli, host, args):
    code, _, err = cli(*args)
    assert code == 3 and "no_such_" in err


def test_stop_needs_a_reason_that_says_something(cli, flows, host):
    run_id = waiting(flows)
    code, _, err = cli("run", "stop", run_id, "--reason", "  ")
    assert code == 3 and "reason_required" in err
    assert flows.run(run_id)["state"] == "awaiting_plan_approval"


def test_retry_creates_one_linked_run(read, cli, flows, host):
    run_id = waiting(flows)
    code, _, err = cli("run", "retry", run_id)
    assert code == 3 and "not_stopped" in err
    cli("run", "stop", run_id, "--reason", "r")
    new_id = read("run", "retry", run_id)["run_id"]
    assert (flows.run(new_id)["retry_of"], flows.run(new_id)["state"]) == (run_id, "received")
    before = everything(host)
    code, _, err = cli("run", "retry", run_id)
    assert code == 3 and "item_has_unfinished_run" in err
    assert everything(host) == before


def test_resume(cli, flows, host):
    run_id = waiting(flows)
    code, _, err = cli("run", "resume", run_id)
    assert code == 3 and "nothing_to_resume" in err
    cli("run", "stop", run_id, "--reason", "r")
    parked = parked_by_step(flows)
    code, out, _ = cli("run", "resume", parked)
    assert (code, out) == (0, f"run {parked} resumed; it is now planning\n")
    assert flows.run(parked)["state"] == "planning"
    assert flows.open_blockers(parked) == []


def test_resume_says_when_the_run_stays_parked(read, flows):
    run_id, claim = flows.planning()
    action_id = flows.add_action(claim)
    flows.park(claim, "step")
    flows.set_aside(run_id, action_id)
    assert read("run", "resume", run_id) == {"run_id": run_id, "state": "parked"}
    assert flows.open_blockers(run_id) == ["set_aside_action"]


# --- approve and reject --------------------------------------------------------------------

def test_approve_records_the_configured_owner(cli, flows):
    run_id = waiting(flows)
    code, out, _ = cli("approve", run_id, "--gate", "plan", "--fingerprint", FINGERPRINT)
    assert (code, out) == (0, f"run {run_id}: plan approved\n")
    approval = flows.rows("approval", run_id)[0]
    assert (approval["status"], approval["approver"]) == ("approved", OWNER_NAME)
    assert approval["decided_at"] is not None
    assert len(flows.open_jobs(run_id)) == 1


def test_reject_returns_the_run_for_rework(read, flows, host):
    run_id = waiting(flows)
    read("reject", run_id, "--gate", "plan", "--fingerprint", FINGERPRINT,
         "--reason", "too wide")
    approval = flows.rows("approval", run_id)[0]
    assert (approval["status"], approval["approver"]) == ("rejected", OWNER_NAME)
    assert entries(host, "approval_rejected")[0]["detail"]["rejection_reason"] == "too wide"
    assert [j["class"] for j in flows.open_jobs(run_id)] == [1]


@pytest.mark.parametrize("command", [["approve"], ["reject", "--reason", "r"]],
                         ids=lambda c: c[0])
@pytest.mark.parametrize("gate,fingerprint,rule", [
    ("plan", FINGERPRINT[:12], "wrong_fingerprint"),  # a prefix is not the fingerprint
    ("plan", "0" * 64, "wrong_fingerprint"),
    ("change", FINGERPRINT, "not_waiting"),
])
def test_a_decision_on_something_else_is_refused(cli, flows, host, command, gate,
                                                 fingerprint, rule):
    run_id = waiting(flows)
    before = everything(host)
    code, _, err = cli(command[0], run_id, "--gate", gate, "--fingerprint", fingerprint,
                       *command[1:])
    assert code == 3 and rule in err
    assert everything(host) == before


@pytest.mark.parametrize("command", ["retry", "resume", "approve", "reject", "action"])
def test_other_changes_are_refused_while_the_switch_is_active(cli, flows, host, state_dir,
                                                              command):
    if command == "retry":
        run_id = waiting(flows)
        cli("run", "stop", run_id, "--reason", "r")
        args = ["run", "retry", run_id]
    elif command == "resume":
        args = ["run", "resume", parked_by_step(flows)]
    elif command == "action":
        args = ["action", "retry", set_aside(flows)[1]]
    else:
        args = [command, waiting(flows), "--gate", "plan", "--fingerprint", FINGERPRINT]
        args += ["--reason", "r"] if command == "reject" else []
    (state_dir / LATCH_NAME).touch()
    before = everything(host)
    code, _, err = cli(*args)
    assert code == 3 and "switch_active" in err
    assert everything(host) == before


# --- actions -------------------------------------------------------------------------------

def test_action_list(read, cli, flows):
    assert cli("action", "list")[:2] == (0, "no actions\n")
    run_id, action_id = set_aside(flows)
    other_run, claim = flows.planning()
    pending = flows.add_action(claim)
    every = read("action", "list")["actions"]
    assert [a["id"] for a in every] == [action_id, pending]
    only = read("action", "list", "--set-aside")["actions"]
    assert [(a["id"], a["run_id"], a["status"], a["failures"], a["kind"], a["step"])
            for a in only] == [(action_id, run_id, "set_aside", 5, "tracker_comment",
                                "plan/comment")]
    assert only[0]["fingerprint"] == "a1"
    out = cli("action", "list", "--set-aside")[1]
    assert "set_aside" in out and "tracker_comment" in out and "pending" not in out


def test_action_list_does_not_print_content(cli, flows):
    _, claim = flows.planning()
    flows.add_action(claim)
    for extra in ([], ["--json"]):
        assert '"body"' not in cli("action", "list", *extra)[1]


def test_action_retry(cli, flows, host):
    run_id, action_id = set_aside(flows)
    code, out, _ = cli("action", "retry", action_id)
    assert (code, out) == (0, f"action {action_id} will be sent again\n")
    action = flows.rows("intended_action", run_id)[0]
    assert (action["status"], action["failures"]) == ("pending", 0)
    assert flows.run(run_id)["state"] == "planning"
    before = everything(host)
    code, _, err = cli("action", "retry", action_id)
    assert code == 3 and "not_set_aside" in err
    assert everything(host) == before


# --- attention -----------------------------------------------------------------------------

def add_notice(flows, host, run_id, cause, message):
    from aisdlc.notices import service

    with host.transaction():
        service.add(host, flows.clock, run_id, cause, message)


def test_attention_list_and_ack(read, cli, flows, host):
    run_id = flows.new_run()
    add_notice(flows, host, run_id, "c1", "first thing")
    add_notice(flows, host, run_id, "c2", "second thing")
    found = read("attention", "list")["notices"]
    assert [(n["id"], n["run_id"], n["message"], n["comment_status"], n["acknowledged_at"])
            for n in found] == [(1, run_id, "first thing", "pending", None),
                                (2, run_id, "second thing", "pending", None)]
    assert found[0]["created_at"].startswith("2026-01-01T12:00:00")

    assert cli("attention", "ack", 1)[:2] == (0, "notice 1 acknowledged\n")
    assert [n["id"] for n in read("attention", "list")["notices"]] == [2]
    every = read("attention", "list", "--all")["notices"]
    assert [n["id"] for n in every] == [1, 2] and every[0]["acknowledged_at"]
    out = cli("attention", "list", "--all")[1]
    assert "first thing" in out and "acknowledged" in out

    entry = entries(host, "notice_acknowledged")[0]
    assert (entry["role"], entry["run_id"]) == ("owner", run_id)
    assert (entry["detail"]["actor"], entry["detail"]["notice_id"]) == (OWNER_NAME, 1)


def test_a_second_ack_is_refused_and_keeps_the_first_time(cli, flows, host):
    add_notice(flows, host, flows.new_run(), "c1", "m")
    cli("attention", "ack", 1)
    before = everything(host)
    code, _, err = cli("attention", "ack", 1)
    assert code == 3 and "already_acknowledged" in err
    assert everything(host) == before
    assert len(entries(host, "notice_acknowledged")) == 1


def test_ack_is_allowed_while_the_switch_is_active(cli, flows, host, state_dir):
    add_notice(flows, host, flows.new_run(), "c1", "m")
    (state_dir / LATCH_NAME).touch()
    assert cli("attention", "ack", 1)[0] == 0


def test_the_host_role_cannot_acknowledge(flows, host):
    from aisdlc.core.commit import CommitRefused
    from aisdlc.notices.acknowledge import acknowledge

    add_notice(flows, host, flows.new_run(), "c1", "m")
    with pytest.raises(CommitRefused) as refusal:
        acknowledge(host, flows.ctx("owner"), 1)
    assert refusal.value.reason == "not_owner"
    assert rows(host, "notice")[0]["acknowledged_at"] is None


def test_attention_list_with_nothing_and_with_hostile_text(cli, flows, host):
    assert cli("attention", "list")[:2] == (0, "nothing needs attention\n")
    add_notice(flows, host, flows.new_run(), "c1", "a\nnotice 7\x1b[2J")
    out = cli("attention", "list")[1]
    assert len(out.splitlines()) == 1 and "\x1b" not in out


# --- who did it ----------------------------------------------------------------------------

def test_every_owner_change_names_the_owner(cli, flows, host):
    first = waiting(flows)
    cli("approve", first, "--gate", "plan", "--fingerprint", FINGERPRINT)
    cli("run", "stop", first, "--reason", "r")
    cli("run", "retry", first)
    cli("run", "stop", first + 1, "--reason", "r")
    second = waiting(flows)
    cli("reject", second, "--gate", "plan", "--fingerprint", FINGERPRINT, "--reason", "r")
    cli("run", "stop", second, "--reason", "r")
    third = parked_by_step(flows)
    cli("run", "resume", third)
    cli("run", "stop", third, "--reason", "r")  # its queued job would be claimed next
    run_id, action_id = set_aside(flows)
    cli("action", "retry", action_id)
    cli("run", "retry", run_id)  # refused: refusals name the owner too
    for event in ("approval_approved", "approval_rejected", "run_stopped", "run_retried",
                  "run_resumed", "action_retried", "commit_rejected"):
        found = entries(host, event)
        assert found, event
        assert {(e["role"], e["detail"].get("actor")) for e in found} == {
            ("owner", OWNER_NAME)}, event
    assert all("actor" not in e["detail"] for e in entries(host, "step_committed"))


# --- the audit anchor ----------------------------------------------------------------------

@pytest.mark.parametrize("args", [
    ["intake", "submit", "--item", "i", "--delivery", "d", "--script", "no_such"],
    ["run", "stop", "99", "--reason", "r"], ["run", "retry", "99"],
    ["run", "resume", "99"], ["approve", "99", "--gate", "plan", "--fingerprint", "f"],
    ["reject", "99", "--gate", "plan", "--fingerprint", "f", "--reason", "r"],
    ["action", "retry", "99"], ["attention", "ack", "99"],
], ids=lambda a: " ".join(a[:2]))
def test_a_writing_command_first_settles_the_anchor(cli, anchor, args):
    anchor.intent(999, "left by a killed process")
    assert cli(*args)[0] == 3
    assert [e.status for e in anchor.read() if e.seq == 999] == ["aborted"]


# --- usage and the real command ------------------------------------------------------------

@pytest.mark.parametrize("args", [
    ["intake"], ["intake", "submit", "--delivery", "d"], ["intake", "submit", "--item", "i"],
    ["intake", "submit", "--item", "", "--delivery", "d"],
    ["intake", "submit", "--item", "i", "--delivery", " "],
    ["intake", "submit", "--item", "i", "--delivery", "d", "--priority", "p1"],
    ["intake", "submit", "--item", "i", "--delivery", "d", "--kind", "other"],
    ["run"], ["run", "list", "--state", "nonsense"], ["run", "stop", "1"],
    ["run", "stop", "one", "--reason", "r"], ["run", "retry"], ["run", "resume", "1", "2"],
    ["approve", "1", "--gate", "plan"], ["approve", "1", "--fingerprint", "f"],
    ["approve", "1", "--gate", "deploy", "--fingerprint", "f"],
    ["reject", "1", "--gate", "plan", "--fingerprint", "f"],
    ["action"], ["action", "retry", "x"], ["attention"], ["attention", "ack"],
], ids=" ".join)
def test_bad_usage_exits_2(tmp_path, monkeypatch, args):
    monkeypatch.setenv("AISDLC_ENV_DIR", str(tmp_path))
    with pytest.raises(SystemExit) as ended:
        main(args)
    assert ended.value.code == 2


def test_the_installed_command_reports_a_refusal(env_dir, clean_database):
    def command(*args):
        return subprocess.run([sys.executable, "-m", "aisdlc.cli.main", *args],
                              env=os.environ | {"AISDLC_ENV_DIR": str(env_dir)},
                              capture_output=True, text=True, timeout=60)

    done = command("intake", "submit", "--item", "1", "--delivery", "a")
    assert done.returncode == 0, done.stderr
    done = command("approve", "1", "--gate", "plan", "--fingerprint", "f")
    assert done.returncode == 3, done.stderr
    assert done.stderr.startswith("refused: ") and "Traceback" not in done.stderr
    done = command("attention", "list")
    assert (done.returncode, done.stdout) == (0, "nothing needs attention\n"), done.stderr
