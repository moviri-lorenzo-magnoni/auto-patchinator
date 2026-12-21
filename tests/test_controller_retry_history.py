"""A failed attempt that's superseded by a retry or an operator override (mark
done/skip) must not be silently discarded - ActionState.history keeps it, and
ActionState.updated_at reflects the real time of each event (see report.py, which
renders both). No real SSH - a connection fails the first call to a given command,
then succeeds."""
from auto_patchinator.executor.ssh import CommandResult
from auto_patchinator.plan.action_mapping import map_team_steps
from auto_patchinator.plan.dependency import resolve_order
from auto_patchinator.plan.run_plan import build_run_plan
from auto_patchinator.runner.controller import RunController
from auto_patchinator.state import store
from auto_patchinator.state.models import ActionStatus
from tests.conftest import TEAM, make_raw


class FlakyConnection:
    def __init__(self, hostname, identity, role, counts):
        self._counts = counts

    def connect(self):
        pass

    def close(self):
        pass

    def run_plain(self, command, timeout=60):
        if command.endswith(" stop"):
            self._counts["stop_calls"] = self._counts.get("stop_calls", 0) + 1
            if self._counts["stop_calls"] == 1:
                return CommandResult(exit_code=1, output="boom")
        return CommandResult(exit_code=0, output="ok")

    def run_interactive(self, script, timeout=60):
        return self.run_plain(script[0].send if script else "", timeout)


def _stop_step_plan(inventory, hostname="dp01"):
    """Deployer's stop half is exactly stop_splunk -> disable_boot_start, no pre/
    post-group actions - nothing else for the operator to confirm in automatic mode."""
    mapped, _ = map_team_steps([make_raw(1, "Stop application Group 1")], TEAM)
    plan = build_run_plan(resolve_order(mapped), {1: (hostname,)}, inventory)
    state = store.build_initial_state("t", "p.xlsx", "s", plan)
    return plan, state


def test_retry_after_failure_archives_the_attempt_and_keeps_final_success(tmp_path, inventory, monkeypatch):
    plan, state = _stop_step_plan(inventory)
    counts: dict = {}
    factory = lambda hostname, identity, role: FlakyConnection(hostname, identity, role, counts)
    ctrl = RunController(plan, state, str(tmp_path), factory, inventory)

    # mode=automatic, "r" (retry) at the failure menu for stop_splunk, then ENTER
    # for the step's post-group "send mail" MANUAL confirmation.
    feed = iter(["a", "r", ""])
    monkeypatch.setattr("builtins.input", lambda *_: next(feed))
    ctrl.run()

    assert ctrl.state.is_complete()
    action = ctrl.state.steps[1].per_host["dp01"][0]
    assert action.name == "stop_splunk"
    assert action.status == ActionStatus.SUCCESS
    assert len(action.history) == 1
    assert action.history[0]["status"] == "failed"
    assert action.history[0]["error"] == "exit code 1"
    # the archived attempt's timestamp must not be clobbered by the later success
    assert action.history[0]["at"] != action.updated_at


def test_mark_done_after_failure_without_retrying_still_archives_the_attempt(tmp_path, inventory, monkeypatch):
    plan, state = _stop_step_plan(inventory)
    counts: dict = {}
    factory = lambda hostname, identity, role: FlakyConnection(hostname, identity, role, counts)
    ctrl = RunController(plan, state, str(tmp_path), factory, inventory)

    # mode=automatic, "d" (mark done manually) at the failure menu - never retries -
    # then ENTER for the step's post-group "send mail" MANUAL confirmation.
    feed = iter(["a", "d", ""])
    monkeypatch.setattr("builtins.input", lambda *_: next(feed))
    ctrl.run()

    assert ctrl.state.is_complete()
    action = ctrl.state.steps[1].per_host["dp01"][0]
    assert action.name == "stop_splunk"
    assert action.status == ActionStatus.SUCCESS
    assert action.output == "confirmed done manually by operator"
    assert len(action.history) == 1
    assert action.history[0]["status"] == "failed"
    # error must not linger on a SUCCESS action - it previously did, producing a
    # self-contradictory "success - exit code 1" report line (found while
    # reconstructing a real run's history from its log, 2026-10-28).
    assert action.error is None
