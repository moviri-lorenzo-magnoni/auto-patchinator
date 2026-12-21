"""Engine run tests: per-host connection reuse, --max-parallel-hosts, the KV store
question, stopping, heartbeats.

No real SSH - a small fake Connection records connect()/close() calls (guarded by a
lock, since these tests deliberately run hosts concurrently) and returns scripted
results, so behavior is asserted precisely instead of just "the run finished".
"""
import threading
import time

from auto_patchinator.actions.types import Identity
from auto_patchinator.executor.ssh import CommandResult
from auto_patchinator.plan.action_mapping import map_team_steps
from auto_patchinator.plan.dependency import resolve_order
from auto_patchinator.plan.run_plan import build_run_plan
from auto_patchinator.runner.engine import RunEngine
from auto_patchinator.runner.operator import ActionFinished, ActionHeartbeat, KvstoreAnswer, ManualAnswer
from auto_patchinator.state import store
from auto_patchinator.state.models import ActionState, ActionStatus
from tests.conftest import TEAM, FakeOperator, make_raw
from auto_patchinator.ui.terminal import TerminalOperator


class FakeConnection:
    def __init__(self, hostname, identity, role, log, log_lock, run_plain_hook=None):
        self.hostname = hostname
        self.identity = identity
        self.role = role
        self._log = log
        self._lock = log_lock
        self._run_plain_hook = run_plain_hook

    def connect(self):
        with self._lock:
            self._log.append(("connect", self.hostname, self.identity))

    def close(self):
        with self._lock:
            self._log.append(("close", self.hostname, self.identity))

    def run_plain(self, command, timeout=60):
        with self._lock:
            self._log.append(("run", self.hostname, self.identity, command))
        if self._run_plain_hook:
            return self._run_plain_hook(self.hostname, command)
        return CommandResult(exit_code=0, output="ok")

    def run_interactive(self, script, timeout=60):
        return self.run_plain(script[0].send if script else "", timeout)


class RecordingConnectionFactory:
    """Records every connect()/close()/run_plain() call, thread-safely."""

    def __init__(self, run_plain_hook=None):
        self.log: list[tuple] = []
        self._lock = threading.Lock()
        self._run_plain_hook = run_plain_hook

    def __call__(self, hostname, identity, role):
        return FakeConnection(hostname, identity, role, self.log, self._lock, self._run_plain_hook)

    def calls(self, kind):
        with self._lock:
            return [entry for entry in self.log if entry[0] == kind]


def _start_step_plan(inventory, hosts_by_group):
    """A single 'Start application Group 1' step - exercises both identities
    (enable_boot_start/daemon_reload as root, start_splunk as splunk)."""
    mapped, _ = map_team_steps([make_raw(2, "Start application Group 1")], TEAM)
    return build_run_plan(resolve_order(mapped), hosts_by_group, inventory)


def _engine(tmp_path, plan, inventory, factory, operator=None, **kwargs):
    state = store.build_initial_state("t", "p.xlsx", "s", plan)
    return RunEngine(plan, state, str(tmp_path), factory, inventory, operator=operator or FakeOperator(), **kwargs)


def test_reuses_one_connection_per_host_per_identity(tmp_path, inventory):
    """dp01's start sequence is enable_boot_start[root] -> daemon_reload[root] ->
    start_splunk[splunk]: 3 actions, 2 identities. Exactly one connection per identity
    (2 total), not one per action (3)."""
    plan = _start_step_plan(inventory, {1: ("dp01",)})
    factory = RecordingConnectionFactory()
    operator = FakeOperator()
    engine = _engine(tmp_path, plan, inventory, factory, operator)

    assert engine.run() == "complete"

    assert engine.state.is_complete()
    connects = factory.calls("connect")
    assert len(connects) == 2, connects
    assert ("connect", "dp01", Identity.ROOT) in connects
    assert ("connect", "dp01", Identity.SPLUNK) in connects
    assert len(factory.calls("run")) == 3
    assert len(factory.calls("close")) == 2  # closed once each at end of dp01's block
    assert operator.asked == [("manual", "__post_group__", "send_mail")]


def test_clean_kvstore_declined_is_skipped_not_run(tmp_path, inventory):
    """clean_kvstore is only on search_head_stretched. Declining skips it (and never
    touches the connection) without blocking the rest of the host's sequence."""
    plan = _start_step_plan(inventory, {1: ("shx01",)})
    factory = RecordingConnectionFactory()
    operator = FakeOperator(kvstore=[KvstoreAnswer.KEEP])
    engine = _engine(tmp_path, plan, inventory, factory, operator)
    engine.run()

    assert engine.state.is_complete()
    action_states = {a.name: a for _, a in engine.state.steps[2].all_action_states()}
    assert action_states["clean_kvstore"].status == ActionStatus.SKIPPED
    assert action_states["start_splunk"].status == ActionStatus.SUCCESS
    ran_commands = [call[3] for call in factory.calls("run")]
    assert not any("clean kvstore" in cmd for cmd in ran_commands)
    declined = [e for e in operator.of(ActionFinished) if e.via == "declined"]
    assert [e.action for e in declined] == ["clean_kvstore"]


def test_clean_kvstore_confirmed_runs_it(tmp_path, inventory):
    plan = _start_step_plan(inventory, {1: ("shx01",)})
    factory = RecordingConnectionFactory()
    engine = _engine(tmp_path, plan, inventory, factory, FakeOperator(kvstore=[KvstoreAnswer.CLEAN]))
    engine.run()

    assert engine.state.is_complete()
    action_states = {a.name: a for _, a in engine.state.steps[2].all_action_states()}
    assert action_states["clean_kvstore"].status == ActionStatus.SUCCESS
    ran_commands = [call[3] for call in factory.calls("run")]
    assert any("clean kvstore" in cmd for cmd in ran_commands)


def _kvstore_twice(tmp_path, inventory, answer):
    """Calls _confirm_kvstore_clean for two hosts directly (shx02, the fixture's other
    stretched SH, is manual-identity-only and unsuitable for a full plan). Both share
    the one real host as scope; the hostname is only used for the question text."""
    plan = _start_step_plan(inventory, {1: ("shx01",)})
    factory = RecordingConnectionFactory()
    operator = FakeOperator(kvstore=[answer])
    engine = _engine(tmp_path, plan, inventory, factory, operator)
    engine._save = lambda: None
    action = next(a for a in plan[0].per_host_actions["shx01"] if a.name == "clean_kvstore")
    states = [ActionState(name="clean_kvstore"), ActionState(name="clean_kvstore")]
    outcomes = [
        engine._confirm_kvstore_clean(host, "shx01", 2, action, st, None, True)
        for host, st in zip(("host-a", "host-b"), states)
    ]
    return outcomes, states, operator, factory


def test_clean_kvstore_decline_is_asked_once_and_reused(tmp_path, inventory):
    outcomes, states, operator, _ = _kvstore_twice(tmp_path, inventory, KvstoreAnswer.KEEP)
    assert outcomes == ["continue", "continue"]
    assert [s.status for s in states] == [ActionStatus.SKIPPED, ActionStatus.SKIPPED]
    assert operator.asked == [("kvstore", "host-a")]  # one question, reused for host-b


def test_clean_kvstore_confirm_is_asked_once_and_reused(tmp_path, inventory):
    outcomes, states, operator, factory = _kvstore_twice(tmp_path, inventory, KvstoreAnswer.CLEAN)
    assert [s.status for s in states] == [ActionStatus.SUCCESS, ActionStatus.SUCCESS]
    assert operator.asked == [("kvstore", "host-a")]
    ran_commands = [call[3] for call in factory.calls("run")]
    assert sum("clean kvstore" in cmd for cmd in ran_commands) == 2


def test_clean_kvstore_quit_stops_the_run(tmp_path, inventory):
    plan = _start_step_plan(inventory, {1: ("shx01",)})
    engine = _engine(tmp_path, plan, inventory, RecordingConnectionFactory(), FakeOperator(kvstore=[KvstoreAnswer.QUIT]))
    assert engine.run() == "stopped"
    assert engine.stop_requested


def test_sequential_by_default_still_completes_all_hosts(tmp_path, inventory):
    """max_parallel_hosts defaults to 1 - dp01 and fw01 both run, one at a time, each
    host's own connections opened/closed independently."""
    plan = _start_step_plan(inventory, {1: ("dp01", "fw01")})
    factory = RecordingConnectionFactory()
    engine = _engine(tmp_path, plan, inventory, factory)
    engine.run()

    assert engine.state.is_complete()
    assert len([c for c in factory.calls("connect") if c[1] == "dp01"]) == 2   # root, splunk
    assert len([c for c in factory.calls("connect") if c[1] == "fw01"]) == 2   # root, splunk


def test_max_parallel_hosts_runs_hosts_concurrently(tmp_path, inventory):
    """With max_parallel_hosts=2, dp01 and fw01's first actions must genuinely overlap:
    both block on a 2-party barrier, which only releases if both threads reached it at
    the same time. Were it sequential, the first host would hit the barrier's timeout."""
    barrier = threading.Barrier(2, timeout=5)
    hit_barrier = {"dp01": False, "fw01": False}

    def hook(hostname, command):
        if not hit_barrier[hostname]:
            hit_barrier[hostname] = True
            barrier.wait()  # only returns once BOTH hosts have called run_plain
        return CommandResult(exit_code=0, output="ok")

    plan = _start_step_plan(inventory, {1: ("dp01", "fw01")})
    engine = _engine(tmp_path, plan, inventory, RecordingConnectionFactory(run_plain_hook=hook), max_parallel_hosts=2)
    engine.run()

    assert engine.state.is_complete()
    for _, action_state in engine.state.steps[2].all_action_states():
        assert action_state.status == ActionStatus.SUCCESS, action_state.error


def test_single_host_step_runs_sequentially_even_with_max_parallel_hosts(tmp_path, inventory):
    plan = _start_step_plan(inventory, {1: ("dp01",)})
    factory = RecordingConnectionFactory()
    operator = FakeOperator()
    engine = _engine(tmp_path, plan, inventory, factory, operator, max_parallel_hosts=4)
    engine.run()
    assert engine.state.is_complete()
    assert len(factory.calls("connect")) == 2
    from auto_patchinator.runner.operator import ActionStarted
    assert all(e.animate for e in operator.of(ActionStarted))  # one host at a time -> may animate


def test_concurrent_hosts_are_reported_as_not_animated(tmp_path, inventory):
    plan = _start_step_plan(inventory, {1: ("dp01", "fw01")})
    operator = FakeOperator()
    _engine(tmp_path, plan, inventory, RecordingConnectionFactory(), operator, max_parallel_hosts=2).run()
    from auto_patchinator.runner.operator import ActionStarted
    per_host = [e for e in operator.of(ActionStarted) if e.scope in ("dp01", "fw01")]
    assert per_host and not any(e.animate for e in per_host)


def test_stop_lets_the_action_in_flight_finish_and_starts_nothing_new(tmp_path, inventory):
    """request_stop() while a host's first action runs: that action finishes and is
    recorded normally, the host's next actions stay PENDING, the run reports stopped."""
    plan = _start_step_plan(inventory, {1: ("fw01",)})
    action1_started = threading.Event()
    proceed = threading.Event()

    def hook(hostname, command):
        if not action1_started.is_set():
            action1_started.set()
            assert proceed.wait(timeout=5), "test setup bug: was never released"
        return CommandResult(exit_code=0, output="ok")

    engine = _engine(tmp_path, plan, inventory, RecordingConnectionFactory(run_plain_hook=hook))
    result = {}
    thread = threading.Thread(target=lambda: result.setdefault("outcome", engine.run()))
    thread.start()
    assert action1_started.wait(timeout=5)  # action 1 is in flight (past its pre-check)
    engine.request_stop()
    proceed.set()
    thread.join(timeout=5)

    assert result["outcome"] == "stopped"
    statuses = [a.status for a in engine.state.steps[2].per_host["fw01"]]
    assert statuses[0] == ActionStatus.SUCCESS   # in flight when the stop came - finished
    assert all(s == ActionStatus.PENDING for s in statuses[1:])  # never started


def test_quit_at_a_manual_step_stops_the_run(tmp_path, inventory):
    plan = _start_step_plan(inventory, {1: ("dp01",)})
    engine = _engine(tmp_path, plan, inventory, RecordingConnectionFactory(), FakeOperator(manual=[ManualAnswer.QUIT]))
    assert engine.run() == "stopped"
    send_mail = engine.state.steps[2].post_group[-1]
    assert send_mail.name == "send_mail" and send_mail.status == ActionStatus.PENDING


def test_resume_skips_what_is_already_done(tmp_path, inventory):
    plan = _start_step_plan(inventory, {1: ("dp01",)})
    factory = RecordingConnectionFactory()
    engine = _engine(tmp_path, plan, inventory, factory)
    engine.state.steps[2].per_host["dp01"][0].status = ActionStatus.SUCCESS  # enable_boot_start done before
    engine.run()
    commands = [call[3] for call in factory.calls("run")]
    assert len(commands) == 2 and not any("enable boot-start" in c for c in commands)


def test_heartbeat_reports_a_slow_action_still_running(tmp_path, inventory):
    """A slow action must not look like a hang (live 2026-09-22: a captain's stop_splunk
    took ~4m45s with zero output in between). Verified with a short interval."""
    plan = _start_step_plan(inventory, {1: ("dp01",)})
    operator = FakeOperator()
    engine = _engine(tmp_path, plan, inventory, RecordingConnectionFactory(), operator, heartbeat_interval=0.05)
    action = plan[0].per_host_actions["dp01"][0]

    with engine._heartbeat("dp01", 0, action, animate=False):
        time.sleep(0.17)  # long enough for 2-3 ticks at a 0.05 s interval

    beats = operator.of(ActionHeartbeat)
    assert len(beats) >= 2
    assert all(b.scope == "dp01" and b.action == action.name for b in beats)


def test_terminal_prints_heartbeats_only_for_non_animated_lines(capsys):
    term = TerminalOperator()
    term.event(ActionHeartbeat(2, "dp01", 0, "stop_splunk", "stopping splunk", 30, animate=False))
    term.event(ActionHeartbeat(2, "dp01", 0, "stop_splunk", "stopping splunk", 30, animate=True))
    lines = [line for line in capsys.readouterr().out.splitlines() if line]
    assert lines == ["[dp01] stopping splunk still running (30s)"]


def test_a_broken_operator_event_handler_never_breaks_the_run(tmp_path, inventory):
    class Broken(FakeOperator):
        def event(self, event):
            raise RuntimeError("front-end bug")

    plan = _start_step_plan(inventory, {1: ("dp01",)})
    engine = _engine(tmp_path, plan, inventory, RecordingConnectionFactory(), Broken())
    assert engine.run() == "complete"
    assert engine.state.is_complete()
