"""Tests for SHC_SYNC_CHECK (check_shc_sync): after the last stretched search head is
back up, read the cluster's member list and, if a member is out of sync / not
registered, SUGGEST `splunk resync shcluster-replicated-config` (never runs it) through
the normal failure menu. Added 2026-11-23 after prdrmlbbspksh03 stayed outside the
cluster for ~4 days. No real SSH."""
import threading

from auto_patchinator.actions.sequences import shc_sync_check
from auto_patchinator.actions.types import ActionKind
from auto_patchinator.executor.credentials import SplunkApiCredentials
from auto_patchinator.executor.ssh import CommandResult
from auto_patchinator.runner.engine import RunEngine, is_forced_manual
from auto_patchinator.ui.terminal import TerminalOperator
from auto_patchinator.state import store
from auto_patchinator.state.models import ActionState, ActionStatus

CAPTAIN = "shx01"
CLUSTER = (CAPTAIN, "dp01", "fw01")  # dp01/fw01: stand-ins for the other members (see test_engine_captain.py)
CREDS = SplunkApiCredentials(username="admin", password="hunter2")


def _status_output(**members):
    """Raw `show shcluster-status --verbose` text with the real Members shape (CRLF,
    tab-indented header, right-aligned fields). members: hostname=(out_of_sync, status)."""
    lines = [" Captain:", "\t\t               dynamic_captain : 0", "", " Members: "]
    for hostname, (out_of_sync, status) in members.items():
        lines += [
            f"\t{hostname}.sky.local",
            f"\t\t                         label : {hostname}.sky.local",
            f"\t\t              out_of_sync_node : {out_of_sync}",
            "\t\t              restart_required : 0",
            f"\t\t                        status : {status}",
        ]
    return "\r\n".join(lines) + "\r\n"


ALL_OK = _status_output(shx01=("0", "Up"), dp01=("0", "Up"), fw01=("0", "Up"))
FW01_MISSING = _status_output(shx01=("0", "Up"), dp01=("0", "Up"))
FW01_OUT_OF_SYNC = _status_output(shx01=("0", "Up"), dp01=("0", "Up"), fw01=("1", "Up"))
FW01_DOWN = _status_output(shx01=("0", "Up"), dp01=("0", "Up"), fw01=("0", "Down"))


class _Calls:
    def __init__(self):
        self._lock = threading.Lock()
        self.entries: list[tuple] = []

    def add(self, *entry):
        with self._lock:
            self.entries.append(entry)

    def secret_commands(self):
        return [e[2] for e in self.entries if e[1] == "run_plain_with_secret"]

    def asked_hosts(self):
        return [e[0] for e in self.entries if e[1] == "run_plain_with_secret"]


def _factory(calls, outputs, *, unreachable=()):
    """outputs: iterator of raw status outputs, one per run_plain_with_secret call (an
    exhausted feed raises StopIteration and fails the test loudly). unreachable:
    hostnames whose connect() raises."""
    feed = iter(outputs)

    class Fake:
        def __init__(self, hostname, identity, role, **kw):
            self.hostname = hostname

        def connect(self):
            calls.add(self.hostname, "connect")
            if self.hostname in unreachable:
                raise OSError(f"{self.hostname}: simulated unreachable")

        def close(self):
            calls.add(self.hostname, "close")

        def run_plain(self, command, timeout=60):
            raise AssertionError("the sync check must only use run_plain_with_secret")

        def run_plain_with_secret(self, command, secret, timeout=60):
            calls.add(self.hostname, "run_plain_with_secret", command, secret)
            return CommandResult(exit_code=0, output=next(feed))

    return lambda **kw: Fake(**kw)


def _action(poll_interval=0, timeout=5):
    action = shc_sync_check(CAPTAIN, CLUSTER)
    object.__setattr__(action, "poll_interval_seconds", poll_interval)
    object.__setattr__(action, "timeout_seconds", timeout)
    return action


def _engine(inventory, factory, dry_run=False, operator=None):
    ctrl = RunEngine(
        [], store.build_initial_state("t", "p.xlsx", "s", []), "unused-state-dir",
        factory, inventory, operator=operator, splunk_api_credentials=CREDS, dry_run=dry_run,
    )
    ctrl._save = lambda: None
    return ctrl


def _run(inventory, factory, action=None, **kw):
    action = action or _action(**kw)
    action_state = ActionState(name=action.name)
    _engine(inventory, factory).execute_action("__post_group__", action, action_state)
    return action_state


# ---------------------------------------------------------------------------
# the action itself
# ---------------------------------------------------------------------------

def test_action_shape_and_manual_note_names_the_resync_command():
    action = shc_sync_check(CAPTAIN, CLUSTER)
    assert action.kind == ActionKind.SHC_SYNC_CHECK
    assert action.captain_host == CAPTAIN and action.cluster_hostnames == CLUSTER
    assert "resync shcluster-replicated-config" in action.note
    # lines indented 3+ spaces are the literal commands an operator copies by hand
    commands = [line.strip() for line in action.note.splitlines() if line.startswith("   ")]
    assert any("show shcluster-status --verbose" in c for c in commands)
    assert any(c.endswith("resync shcluster-replicated-config") for c in commands)


def test_is_forced_manual_without_splunk_api_credentials(inventory):
    assert is_forced_manual(inventory, "__post_group__", _action(), None) is True
    assert is_forced_manual(inventory, "__post_group__", _action(), SplunkApiCredentials(token="tok")) is True


def test_is_forced_manual_with_splunk_api_credentials(inventory):
    assert is_forced_manual(inventory, "__post_group__", _action(), CREDS) is False


def test_is_forced_manual_only_when_no_cluster_host_can_be_reached_by_ssh(inventory):
    """shx02 is manual-identity (SPLUNK) in the fixture. One reachable member is enough
    (any member reports the whole cluster) - unlike the captain actions."""
    reachable_somewhere = shc_sync_check("shx02", ("shx02", "shx01"))
    assert is_forced_manual(inventory, "__post_group__", reachable_somewhere, CREDS) is False
    nowhere = shc_sync_check("shx02", ("shx02",))
    assert is_forced_manual(inventory, "__post_group__", nowhere, CREDS) is True


# ---------------------------------------------------------------------------
# execution
# ---------------------------------------------------------------------------

def test_success_when_every_member_is_registered_up_and_in_sync(inventory):
    calls = _Calls()
    action_state = _run(inventory, _factory(calls, [ALL_OK]))

    assert action_state.status == ActionStatus.SUCCESS
    assert "all 3 stretched search heads" in action_state.output
    assert calls.asked_hosts() == [CAPTAIN]  # the temporary captain answered, nobody else was asked


def test_never_sends_the_password_as_command_text(inventory):
    calls = _Calls()
    _run(inventory, _factory(calls, [ALL_OK]))
    for command in calls.secret_commands():
        assert "hunter2" not in command
        assert '-auth "admin:$AP_SECRET"' in command
    assert {e[3] for e in calls.entries if e[1] == "run_plain_with_secret"} == {"hunter2"}


def test_asks_another_member_when_the_captain_host_does_not_answer(inventory):
    calls = _Calls()
    action_state = _run(inventory, _factory(calls, [ALL_OK], unreachable={CAPTAIN}))

    assert action_state.status == ActionStatus.SUCCESS
    assert calls.asked_hosts() == ["dp01"]
    assert ("shx01", "close") in calls.entries  # even the failed connection was closed


def test_a_member_that_is_still_registering_is_given_a_grace_period(inventory):
    calls = _Calls()
    action_state = _run(inventory, _factory(calls, [FW01_MISSING, FW01_MISSING, ALL_OK]))

    assert action_state.status == ActionStatus.SUCCESS
    assert len(calls.asked_hosts()) == 3


def test_missing_member_fails_and_suggests_the_resync(inventory):
    calls = _Calls()
    action_state = _run(inventory, _factory(calls, iter(lambda: FW01_MISSING, None)), timeout=0)

    assert action_state.status == ActionStatus.FAILED
    assert "fw01" in action_state.error
    assert "fw01 (not listed by the captain (not registered))" in action_state.output
    assert "run as splunk ON EACH of those members" in action_state.output
    assert "/opt/splunk/bin/splunk resync shcluster-replicated-config" in action_state.output


def test_out_of_sync_member_fails_and_suggests_the_resync(inventory):
    calls = _Calls()
    action_state = _run(inventory, _factory(calls, iter(lambda: FW01_OUT_OF_SYNC, None)), timeout=0)

    assert action_state.status == ActionStatus.FAILED
    assert "fw01 (out_of_sync_node='1')" in action_state.output
    assert "resync shcluster-replicated-config" in action_state.output


def test_down_member_fails_without_the_resync_suggestion(inventory):
    calls = _Calls()
    action_state = _run(inventory, _factory(calls, iter(lambda: FW01_DOWN, None)), timeout=0)

    assert action_state.status == ActionStatus.FAILED
    assert "fw01 (status='Down')" in action_state.output
    assert "resync" not in action_state.output.replace("the resync does not apply", "")


def test_fails_when_no_member_gives_a_readable_status(inventory):
    calls = _Calls()
    action_state = _run(inventory, _factory(calls, iter(lambda: "garbage", None)), timeout=0)

    assert action_state.status == ActionStatus.FAILED
    assert "could not read" in action_state.error
    assert "show shcluster-status --verbose" in action_state.output
    assert set(calls.asked_hosts()) == set(CLUSTER)  # every member was tried before giving up


def test_dry_run_touches_nothing(inventory):
    calls = _Calls()
    action = _action()
    action_state = ActionState(name=action.name)
    _engine(inventory, _factory(calls, []), dry_run=True).execute_action("__post_group__", action, action_state)

    assert action_state.status == ActionStatus.SUCCESS
    assert calls.entries == []


def test_failure_block_shows_the_command_and_retry_after_the_resync_passes(inventory, monkeypatch, capsys):
    """The suggestion reaches the operator through the standard failure menu: the red
    block names the member and the command, 'r' re-checks, and the retry succeeds once
    the cluster is back in sync. The failed attempt stays in the history."""
    calls = _Calls()
    action = _action(timeout=0)
    action_state = ActionState(name=action.name)
    ctrl = _engine(inventory, _factory(calls, [FW01_MISSING, ALL_OK]), operator=TerminalOperator())
    monkeypatch.setattr("builtins.input", lambda *_: "r")

    outcome = ctrl._attempt_with_retry("__post_group__", 0, action, action_state, animate=False)

    assert outcome == "continue"
    assert action_state.status == ActionStatus.SUCCESS
    assert len(action_state.history) == 1 and action_state.history[0]["status"] == "failed"
    shown = capsys.readouterr().out
    assert "FAILED" in shown and "fw01" in shown
    assert "resync shcluster-replicated-config" in shown
