"""Every command an action sends is reported as CommandRun events (the GUI's action
detail panel): when it starts and when it ends, tagged with the action and the
attempt, output cleaned, any secret masked. No real SSH."""
from auto_patchinator.executor.credentials import SplunkApiCredentials
from auto_patchinator.executor.ssh import EXIT_MARKER, PROMPT_MARKER, CommandResult
from auto_patchinator.runner.engine import RunEngine, display_output
from auto_patchinator.runner.operator import CommandRun, FailureAnswer
from auto_patchinator.state import store
from auto_patchinator.state.models import ActionState, ActionStatus
from tests.conftest import FakeOperator
from tests.test_engine_captain import CAPTAIN, CLUSTER, OTHER_MEMBERS, STATIC_OUTPUT, _CallLog, _make_factory, _transfer_action
from tests.test_engine_retry_history import FlakyConnection, _stop_step_plan


def _commands(operator) -> list[CommandRun]:
    return operator.of(CommandRun)


def test_a_command_is_reported_when_it_starts_and_when_it_ends(tmp_path, inventory):
    plan, state = _stop_step_plan(inventory)
    operator = FakeOperator(failure=[FailureAnswer.RETRY])
    counts: dict = {}
    factory = lambda hostname, identity, role: FlakyConnection(hostname, identity, role, counts)
    RunEngine(plan, state, str(tmp_path), factory, inventory, operator=operator).run()

    stops = [c for c in _commands(operator) if c.action == "stop_splunk"]
    # attempt 1 fails (exit 1), the retry is attempt 2 and succeeds
    assert [(c.attempt, c.state, c.exit_code) for c in stops] == [
        (1, "running", None), (1, "done", 1), (2, "running", None), (2, "done", 0),
    ]
    first_start, first_end = stops[0], stops[1]
    assert first_start.seq == first_end.seq != stops[2].seq
    assert first_end.output == "boom"
    assert first_end.host == first_end.scope == "dp01" and first_end.identity == "splunk"
    assert first_end.command.endswith(" stop") and first_end.step == 1 and first_end.index == 0
    assert first_end.started_at <= first_end.finished_at
    # the next action of the host is reported too, as its own action
    assert any(c.action == "disable_boot_start" and c.state == "done" for c in _commands(operator))


def test_outside_an_action_nothing_is_reported(inventory):
    """execute_action (SKY/tools/captain_switch) runs with no action context."""
    log = _CallLog()
    operator = FakeOperator()
    engine = RunEngine([], store.build_initial_state("t", "p.xlsx", "s", []), "unused", _make_factory(log, poll_outputs=[STATIC_OUTPUT]),
                       inventory, operator=operator, splunk_api_credentials=SplunkApiCredentials(username="admin", password="hunter2"))
    engine._save = lambda: None
    state = ActionState(name="captain_transfer_static")
    engine.execute_action("__pre_group__", _transfer_action(), state)
    assert state.status == ActionStatus.SUCCESS
    assert _commands(operator) == []


def test_the_captain_fan_out_reports_every_member_for_the_action(inventory):
    """The other members are configured from pool threads: the action context must
    travel with them, so each member's command is reported for the transfer."""
    log = _CallLog()
    operator = FakeOperator()
    creds = SplunkApiCredentials(username="admin", password="hunter2")
    engine = RunEngine([], store.build_initial_state("t", "p.xlsx", "s", []), "unused",
                       _make_factory(log, poll_outputs=[STATIC_OUTPUT]), inventory, operator=operator,
                       splunk_api_credentials=creds, max_parallel_hosts=3)
    engine._save = lambda: None
    action = _transfer_action()
    state = ActionState(name=action.name)
    assert engine._attempt_with_retry("__pre_group__", 0, action, state) == "continue"

    done = [c for c in _commands(operator) if c.state == "done"]
    assert {c.host for c in done} == set(CLUSTER)
    assert all(c.action == action.name and c.scope == "__pre_group__" and c.attempt == 1 for c in done)
    member = next(c for c in done if c.host == OTHER_MEMBERS[0])
    assert "mode member" in member.command
    # the password reaches the host as $AP_SECRET, never in the reported command
    assert [c.command for c in _commands(operator) if "hunter2" in c.command] == []
    assert any(c.host == CAPTAIN and "mode captain" in c.command for c in done)


def test_a_failed_login_is_reported_as_an_error(tmp_path, inventory):
    plan, state = _stop_step_plan(inventory)
    operator = FakeOperator(failure=[FailureAnswer.SKIP])

    class Refused:
        def __init__(self, *a, **kw):
            pass

        def connect(self):
            raise RuntimeError("Authentication failed.\nmore detail")

        def close(self):
            pass

    RunEngine(plan, state, str(tmp_path), lambda hostname, identity, role: Refused(), inventory, operator=operator).run()
    errors = [c for c in _commands(operator) if c.state == "error"]
    assert errors and errors[0].command == "(log in to dp01 as splunk)"
    assert errors[0].error == "Authentication failed." and errors[0].action == "stop_splunk"


def test_display_output_drops_the_shell_markers_and_masks_the_secret():
    raw = (f"splunk show x -auth admin:$AP_SECRET; echo {EXIT_MARKER}:$?\r\n"
           f"\r\nleaked hunter2 here\r\nline 2\r\n{EXIT_MARKER}:0\r\n[splunk@h ~]$ {PROMPT_MARKER}\r\n")
    assert display_output(raw, "hunter2") == "leaked ******** here\nline 2"
    assert display_output("\n".join(str(i) for i in range(200))).splitlines()[0] == "120"  # last 80 lines
    assert display_output(None) == ""


def test_a_secret_is_masked_in_the_reported_output(tmp_path, inventory):
    """run_plain_with_secret: whatever the host prints back, the secret is masked."""
    from auto_patchinator.runner.engine import _COMMAND_CONTEXT, _RecordingConnection

    class Echo:
        def run_plain_with_secret(self, command, secret, timeout=60):
            return CommandResult(exit_code=0, output=f"echoed {secret}")

    events = []
    conn = _RecordingConnection(Echo(), "h1", "splunk", events.append, iter(range(1, 9)).__next__)
    token = _COMMAND_CONTEXT.set((1, "h1", 0, "act", 1))
    try:
        conn.run_plain_with_secret("cmd $AP_SECRET", "s3cret")
    finally:
        _COMMAND_CONTEXT.reset(token)
    assert [e.state for e in events] == ["running", "done"]
    assert events[1].output == "echoed ********" and "s3cret" not in events[1].command
