"""Runs a resolved wave plan, full-auto: every action runs back to back, and the run
pauses only where an operator is genuinely needed - a MANUAL action (confirm another
team's step, send the mail), an automatable action forced manual on this host (no API
credentials, or a CyberArk-GUI-only identity), the KV store clean question (once per
run), and a failure (retry / mark done / skip / stop).

The engine never prints or reads input: everything goes through an Operator
(runner/operator.py) - the terminal (ui/terminal.py) or the web GUI (ui/web/). Progress
is persisted after every status change, so an interrupted run can be resumed.

Per step: pre-group actions (sequential) -> per-host actions -> post-group actions
(sequential). Within a step:
  - each host's actions reuse one SSH connection per (host, identity) instead of
    reconnecting for every action (_HostConnections). Never carried into the next step:
    another team's OS patching reboots the host between a "Stop" step and its "Start".
  - max_parallel_hosts > 1 runs that many hosts' action lists concurrently (one worker
    thread per host); each host's own actions always stay in order.
  - request_stop() (an operator's stop, or a QUIT answer) lets every in-flight command
    finish - nothing is killed mid-SSH - and starts nothing new.
"""
from __future__ import annotations

import contextlib
import contextvars
import itertools
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Callable, Protocol

from auto_patchinator.actions.sequences import splunk_bin_for
from auto_patchinator.actions.types import Action, ActionKind, Identity
from auto_patchinator.config.inventory import Inventory
from auto_patchinator.executor import streamsets_api
from auto_patchinator.executor.ssh import EXIT_MARKER, PROMPT_MARKER, DryRunConnection
from auto_patchinator.executor.splunk_cli import (
    RESYNC_SUBCOMMAND,
    find_member,
    parse_captain,
    parse_member_info,
    parse_shcluster_members,
    scheduling_active,
    sync_problems,
)
from auto_patchinator.plan.run_plan import RunStepPlan
from auto_patchinator.runner.operator import (
    ActionFinished,
    ActionHeartbeat,
    ActionProgress,
    ActionStarted,
    CommandRun,
    Event,
    FailureAnswer,
    KvstoreAnswer,
    ManualAnswer,
    Message,
    Operator,
    SilentOperator,
    StepStarted,
    failure_details,
)
from auto_patchinator.state import store
from auto_patchinator.state.models import (
    POST_GROUP_SCOPE,
    PRE_GROUP_SCOPE,
    ActionState,
    ActionStatus,
    RunState,
    now_iso,
)


class Connection(Protocol):
    def connect(self) -> None: ...
    def close(self) -> None: ...
    def run_plain(self, command: str, timeout: float = 60): ...
    def run_interactive(self, script, timeout: float = 60): ...
    def run_plain_with_secret(self, command: str, secret: str, timeout: float = 60): ...


ConnectionFactory = Callable[..., Connection]

_log = logging.getLogger(__name__)

# Progressive-tense labels, one line per action ("stopping splunk ... DONE").
_ACTION_LABELS = {
    "stop_splunk": "stopping splunk",
    "start_splunk": "starting splunk",
    "disable_boot_start": "disabling boot-start",
    "enable_boot_start": "enabling boot-start",
    "daemon_reload": "reloading systemd daemon",
    "clean_kvstore": "cleaning kvstore",
    "backup_crontab": "backing up crontab",
    "disable_crontab": "disabling crontab",
    "enable_crontab": "restoring crontab",
    "check_shc_sync": "checking every stretched search head is in sync",
    "transfer_captain_static": "pinning the captain (static)",
    "revert_election_members": "re-enabling election on the other members",
    "revert_election_captain": "re-enabling election on the temporary captain",
    "bootstrap_captain": "bootstrapping the captain election",
    "confirm_dynamic_captain": "confirming a dynamic captain",
}

# How often a still-running action reports "still running (Ns)".
HEARTBEAT_INTERVAL_SECONDS = 30.0

# Actions the operator is asked about before they run, instead of always running.
_CONFIRM_BEFORE_RUN = {"clean_kvstore"}

# These print their own per-host progress lines (ActionProgress), so the front end must
# not redraw their line in place.
_SELF_REPORTING_KINDS = (ActionKind.CAPTAIN_TRANSFER, ActionKind.CAPTAIN_REVERT)

_RUN_COMPLETE = "complete"
_RUN_STOPPED = "stopped"


def action_label(action: Action) -> str:
    if action.kind == ActionKind.WAIT:
        return f"waiting {action.wait_seconds}s ({action.note})"
    return _ACTION_LABELS.get(action.name, action.name.replace("_", " "))


def scope_label(scope: str) -> str:
    """'group' for the pre/post-group scopes, else the hostname."""
    return "group" if scope in (PRE_GROUP_SCOPE, POST_GROUP_SCOPE) else scope


class _HostConnections:
    """Caches one open connection per identity for a single host, reused across that
    host's actions within one step. Never used across steps - see the module
    docstring. Only ever touched by the one thread running that host's block, so it
    needs no locking of its own."""

    def __init__(self, factory: ConnectionFactory, hostname: str, role) -> None:
        self._factory = factory
        self._hostname = hostname
        self._role = role
        self._by_identity: dict[Identity, Connection] = {}

    def get(self, identity: Identity) -> Connection:
        conn = self._by_identity.get(identity)
        if conn is None:
            conn = self._factory(hostname=self._hostname, identity=identity, role=self._role)
            conn.connect()
            self._by_identity[identity] = conn
        return conn

    def drop(self, identity: Identity) -> None:
        """Discard a connection that turned out to be stale/dead, so the next attempt
        (e.g. an operator-chosen retry) opens a fresh one instead of reusing a broken
        session."""
        conn = self._by_identity.pop(identity, None)
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001 - already broken, closing is best-effort
                pass

    def close_all(self) -> None:
        for identity in list(self._by_identity):
            self.drop(identity)


# The action whose commands the current thread is sending: (step, scope, index, action
# name, attempt). Set around each attempt (_attempt_with_retry) and copied into the
# captain fan-out's pool threads, so _RecordingConnection knows what a command is for.
_COMMAND_CONTEXT: contextvars.ContextVar[tuple | None] = contextvars.ContextVar("ap_command_context", default=None)

_OUTPUT_TAIL_LINES = 80
_OUTPUT_TAIL_CHARS = 8000


def display_output(raw: str | None, secret: str | None = None) -> str:
    """A command's output as the GUI shows it: the shell's markers (the echoed command
    line carries the exit-code marker) dropped, a secret masked, the last lines only."""
    text = (raw or "").replace("\r\n", "\n").replace("\r", "\n")
    if secret:
        text = text.replace(secret, "********")
    lines = [line for line in text.split("\n") if PROMPT_MARKER not in line and EXIT_MARKER not in line]
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    tail = "\n".join(lines[-_OUTPUT_TAIL_LINES:])
    return tail[-_OUTPUT_TAIL_CHARS:]


class _RecordingConnection:
    """A Connection that reports every command it runs as CommandRun events, for the
    action in progress on the calling thread (_COMMAND_CONTEXT); outside an action
    (execute_action from SKY/tools) it reports nothing. A failed connect is reported
    too: it is the one result an operator most needs to see."""

    def __init__(self, inner: Connection, hostname: str, identity, emit, next_seq) -> None:
        self._inner = inner
        self._hostname = hostname
        self._identity = identity.value if hasattr(identity, "value") else str(identity)
        self._emit = emit
        self._next_seq = next_seq

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def connect(self) -> None:
        try:
            self._inner.connect()
        except Exception as exc:
            ctx = _COMMAND_CONTEXT.get()
            if ctx is not None:
                started = now_iso()
                self._emit(CommandRun(*ctx, self._next_seq(), self._hostname, self._identity,
                                      f"(log in to {self._hostname} as {self._identity})", "error",
                                      started, finished_at=started, error=_first_line(exc)))
            raise

    def close(self) -> None:
        self._inner.close()

    def run_plain(self, command: str, timeout: float = 60):
        return self._run(command, None, lambda: self._inner.run_plain(command, timeout=timeout))

    def run_plain_with_secret(self, command: str, secret: str, timeout: float = 60):
        return self._run(command, secret, lambda: self._inner.run_plain_with_secret(command, secret, timeout=timeout))

    def run_interactive(self, script, timeout: float = 60):
        rendered = " ; ".join(step.send for step in script)
        return self._run(rendered, None, lambda: self._inner.run_interactive(script, timeout=timeout))

    def _run(self, command: str, secret: str | None, call):
        ctx = _COMMAND_CONTEXT.get()
        if ctx is None:
            return call()
        seq, started = self._next_seq(), now_iso()
        head = (*ctx, seq, self._hostname, self._identity, command)
        self._emit(CommandRun(*head, "running", started))
        try:
            result = call()
        except Exception as exc:
            self._emit(CommandRun(*head, "error", started, finished_at=now_iso(), error=_first_line(exc)))
            raise
        self._emit(CommandRun(*head, "done", started, finished_at=now_iso(), exit_code=result.exit_code,
                              output=display_output(result.output, secret)))
        return result


def _first_line(exc: Exception) -> str:
    text = str(exc).strip()
    return text.splitlines()[0] if text else type(exc).__name__


def _has_api_credentials(credentials) -> bool:
    return bool(credentials and credentials.username and credentials.password)


def is_forced_manual(
    inventory: Inventory, scope: str, action: Action, splunk_api_credentials=None,
    streamsets_api_credentials=None,
) -> bool:
    """Whether the operator has to do this action by hand instead of the tool."""
    if action.kind == ActionKind.MANUAL:
        return True
    if action.kind == ActionKind.SCHEDULER_WAIT:
        # Needs Splunk admin credentials (not an SSH identity) - without them the
        # operator verifies scheduling activity by hand.
        return not _has_api_credentials(splunk_api_credentials)
    if action.kind in (ActionKind.CAPTAIN_TRANSFER, ActionKind.CAPTAIN_REVERT):
        # Both need Splunk admin credentials (the revert's bootstrap takes -auth, and
        # both verification polls do). Also manual when any cluster host has the splunk
        # identity CyberArk-GUI-only: "touch every member" cannot be automated then.
        if not _has_api_credentials(splunk_api_credentials):
            return True
        return any(
            inventory.get(h).is_manual_only(Identity.SPLUNK) for h in (action.cluster_hostnames or ())
        )
    if action.kind == ActionKind.SHC_SYNC_CHECK:
        # Needs -auth like the other cluster-wide checks, but only has to reach ONE
        # member (any member reports the whole cluster).
        if not _has_api_credentials(splunk_api_credentials):
            return True
        return all(
            inventory.get(h).is_manual_only(Identity.SPLUNK) for h in (action.cluster_hostnames or ())
        )
    if action.kind == ActionKind.STREAMSETS_PIPELINE:
        # Needs StreamSets Data Collector API credentials, not an SSH identity.
        return not _has_api_credentials(streamsets_api_credentials)
    if scope in (PRE_GROUP_SCOPE, POST_GROUP_SCOPE) or action.identity is None:
        return False
    return inventory.get(scope).is_manual_only(action.identity)


class RunEngine:
    def __init__(
        self,
        run_plan: list[RunStepPlan],
        state: RunState,
        state_dir: str,
        connection_factory: ConnectionFactory,
        inventory: Inventory,
        operator: Operator | None = None,
        dry_run: bool = False,
        max_parallel_hosts: int = 1,
        splunk_api_credentials=None,
        streamsets_api_credentials=None,
        heartbeat_interval: float = HEARTBEAT_INTERVAL_SECONDS,
        dry_run_seconds: float = 0.0,
    ) -> None:
        self._plans = {p.excel_step: p for p in run_plan}
        self._order = [p.excel_step for p in run_plan]
        self.state = state
        self._state_dir = state_dir
        self._command_seq = itertools.count(1)
        if dry_run:
            # A dry run never uses the caller's factory: every connection is a
            # DryRunConnection, so no caller can make a dry run touch a node. The
            # executors still send their commands (to it), so a dry run shows exactly
            # what a live run would send (CommandRun) and only skips waits and checks.
            connection_factory = DryRunConnection
        self._connection_factory = self._recording(connection_factory)
        self._inventory = inventory
        self._operator: Operator = operator or SilentOperator()
        self._dry_run = dry_run
        # Consumed by SCHEDULER_WAIT, CAPTAIN_TRANSFER/REVERT and SHC_SYNC_CHECK; None
        # means those are forced manual instead (see is_forced_manual).
        self._splunk_api_credentials = splunk_api_credentials
        # Only consumed by STREAMSETS_PIPELINE actions (prdmilbbspkfw02's pipelines).
        self._streamsets_api_credentials = streamsets_api_credentials
        self._max_parallel_hosts = max(1, max_parallel_hosts)
        self._heartbeat_interval = heartbeat_interval
        # A dry run's pace: each action holds this long (a stop cuts it short), so the
        # front ends show it running as they would in a live run. 0 = at once (tests).
        self._dry_run_seconds = max(0.0, dry_run_seconds)
        # None = not decided yet; asked once, the first time clean_kvstore comes up,
        # then applied to every later one this run (_confirm_kvstore_clean).
        self._kvstore_clean_decision: bool | None = None
        self._kvstore_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._stop = threading.Event()
        self._current_step: int | None = None

    # ------------------------------------------------------------------
    # Public
    # ------------------------------------------------------------------

    def run(self) -> str:
        """Runs every remaining step. Returns "complete", or "stopped" after a stop
        (request_stop() or an operator's QUIT answer); progress is saved either way."""
        for excel_step in self._order[self._start_index():]:
            if self._stop.is_set():
                return _RUN_STOPPED
            self.state.current_step = excel_step
            self._save()
            if self._run_step(excel_step) == "quit":
                return _RUN_STOPPED
        self._emit(Message("All steps complete.", "success"))
        return _RUN_COMPLETE

    def request_stop(self) -> None:
        """Start no new action; whatever is running finishes first."""
        self._stop.set()

    @property
    def stop_requested(self) -> bool:
        return self._stop.is_set()

    def execute_action(self, scope: str, action: Action, action_state: ActionState) -> None:
        """Run one action outside a wave - no retry, no question: the result is left in
        action_state. Used by SKY/tools/captain_switch for a standalone captain
        transfer/revert, and by the executor tests."""
        self._execute(scope, action, action_state)

    # ------------------------------------------------------------------
    # Plumbing
    # ------------------------------------------------------------------

    def _recording(self, factory: ConnectionFactory) -> ConnectionFactory:
        """Every connection the engine opens reports its commands (CommandRun)."""
        def make(hostname, identity, role, **kwargs):
            inner = factory(hostname=hostname, identity=identity, role=role, **kwargs)
            return _RecordingConnection(inner, hostname, identity, self._emit, lambda: next(self._command_seq))
        return make

    def _emit(self, event: Event) -> None:
        # A front-end bug must never break a run that is touching production nodes.
        try:
            self._operator.event(event)
        except Exception:  # noqa: BLE001
            _log.exception("operator failed to handle %s", type(event).__name__)

    def _start_index(self) -> int:
        if self.state.current_step is not None and self.state.current_step in self._order:
            return self._order.index(self.state.current_step)
        return 0

    def _save(self) -> None:
        # Locked: concurrent hosts must never interleave writes to the same state file.
        with self._state_lock:
            store.save(self.state, self._state_dir)

    def _save_action_state(self, action_state: ActionState) -> None:
        """Stamp the real wall-clock time of this status change, then persist."""
        action_state.updated_at = now_iso()
        self._save()

    def _is_forced_manual(self, scope: str, action: Action) -> bool:
        return is_forced_manual(
            self._inventory, scope, action, self._splunk_api_credentials, self._streamsets_api_credentials
        )

    def _finished(self, scope: str, index: int | None, action: Action, status: str, via: str, **extra) -> None:
        self._emit(ActionFinished(
            self._current_step, scope, index, action.name, action_label(action), status, via,
            dry_run=self._dry_run, **extra,
        ))

    # ------------------------------------------------------------------
    # Steps
    # ------------------------------------------------------------------

    def _next_step_preview(self, excel_step: int) -> str | None:
        index = self._order.index(excel_step)
        if index + 1 >= len(self._order):
            return None
        next_plan = self._plans[self._order[index + 1]]
        hosts = ", ".join(next_plan.hostnames) if next_plan.hostnames else "-"
        return f"Next: Step {next_plan.excel_step} - {next_plan.verb.value.upper()} - {next_plan.label} ({hosts})"

    def _run_step(self, excel_step: int) -> str:
        step_plan = self._plans[excel_step]
        step_state = self.state.steps[excel_step]

        scoped = [(PRE_GROUP_SCOPE, step_plan.pre_group_actions, step_state.pre_group)]
        for hostname, actions in step_plan.per_host_actions.items():
            scoped.append((hostname, actions, step_state.per_host[hostname]))
        scoped.append((POST_GROUP_SCOPE, step_plan.post_group_actions, step_state.post_group))

        pending = [
            (scope, index, action, action_state)
            for scope, actions, action_states in scoped
            for index, (action, action_state) in enumerate(zip(actions, action_states))
            if action_state.status not in (ActionStatus.SUCCESS, ActionStatus.SKIPPED)
        ]
        if not pending:
            return "next"

        self._current_step = excel_step
        self._emit(StepStarted(
            excel_step, step_plan.verb.value, step_plan.label, len(pending), self._next_step_preview(excel_step)
        ))
        _log.info("entering step %s (%s - %s)", excel_step, step_plan.verb.value, step_plan.label)

        pre_items = [item for item in pending if item[0] == PRE_GROUP_SCOPE]
        post_items = [item for item in pending if item[0] == POST_GROUP_SCOPE]
        host_blocks: dict[str, list] = {}
        for item in pending:
            if item[0] not in (PRE_GROUP_SCOPE, POST_GROUP_SCOPE):
                host_blocks.setdefault(item[0], []).append(item)

        for item in pre_items:
            if self._run_group_action(*item) == "quit":
                return "quit"

        hostnames = list(host_blocks)
        if len(hostnames) == 1 or self._max_parallel_hosts <= 1:
            for hostname in hostnames:
                if self._run_host_block(hostname, host_blocks[hostname], animate=True) == "quit":
                    return "quit"
        elif hostnames:
            with ThreadPoolExecutor(max_workers=self._max_parallel_hosts) as pool:
                futures = [
                    pool.submit(self._run_host_block, hostname, host_blocks[hostname], False)
                    for hostname in hostnames
                ]
                outcomes = [future.result() for future in as_completed(futures)]
            if "quit" in outcomes:
                return "quit"

        for item in post_items:
            if self._run_group_action(*item) == "quit":
                return "quit"
        return "next"

    def _run_group_action(self, scope: str, index: int, action: Action, action_state: ActionState) -> str:
        if action_state.status in (ActionStatus.SUCCESS, ActionStatus.SKIPPED):
            return "continue"
        if self._stop.is_set():
            return "quit"
        if self._is_forced_manual(scope, action):
            return self._confirm_manual(scope, index, action, action_state)
        animate = action.kind not in _SELF_REPORTING_KINDS
        return self._attempt_with_retry(scope, index, action, action_state, animate=animate)

    def _run_host_block(self, hostname: str, items: list, animate: bool) -> str:
        """One host's pending actions, in order, over one connection per identity
        (_HostConnections). Runs in a worker thread when hosts run concurrently - either
        way this is the only thread touching this host's connections and action states."""
        connections = _HostConnections(self._connection_factory, hostname, self._inventory.get(hostname).role)
        try:
            for scope, index, action, action_state in items:
                if action_state.status in (ActionStatus.SUCCESS, ActionStatus.SKIPPED):
                    continue
                if self._stop.is_set():
                    return "quit"
                if self._is_forced_manual(scope, action):
                    outcome = self._confirm_manual(scope, index, action, action_state)
                elif action.name in _CONFIRM_BEFORE_RUN:
                    outcome = self._confirm_kvstore_clean(
                        hostname, scope, index, action, action_state, connections, animate
                    )
                else:
                    outcome = self._attempt_with_retry(
                        scope, index, action, action_state, connections=connections, animate=animate
                    )
                if outcome == "quit":
                    return "quit"
            return "continue"
        finally:
            connections.close_all()

    # ------------------------------------------------------------------
    # Questions
    # ------------------------------------------------------------------

    def _confirm_manual(self, scope: str, index: int, action: Action, action_state: ActionState) -> str:
        answer = self._operator.confirm_manual(self._current_step, scope, action)
        _log.info("operator answered %s for manual %s / %s", answer.value, scope, action.name)
        if answer == ManualAnswer.QUIT:
            self._stop.set()
            return "quit"
        action_state.archive_if_failed()
        if answer == ManualAnswer.SKIP:
            action_state.status = ActionStatus.SKIPPED
            self._save_action_state(action_state)
            self._finished(scope, index, action, "skipped", "manual")
            return "continue"
        action_state.status = ActionStatus.SUCCESS
        action_state.output = "confirmed done manually by operator"
        action_state.error = None
        self._save_action_state(action_state)
        self._finished(scope, index, action, "success", "manual")
        return "continue"

    def _confirm_kvstore_clean(
        self,
        hostname: str,
        scope: str,
        index: int,
        action: Action,
        action_state: ActionState,
        connections: _HostConnections | None,
        animate: bool,
    ) -> str:
        """Whether to clean the KV store before this restart - safe to decline when the
        downtime was too short for the local copy to have gone stale. Asked once per
        run, under a lock, so concurrent hosts never ask twice: the first one asks,
        the others wait, then apply the same answer."""
        with self._kvstore_lock:
            if self._kvstore_clean_decision is None:
                answer = self._operator.confirm_kvstore_clean(hostname)
                _log.info("operator answered %s for clean_kvstore (applies for the rest of the run)", answer.value)
                if answer == KvstoreAnswer.QUIT:
                    self._stop.set()
                    return "quit"
                self._kvstore_clean_decision = answer == KvstoreAnswer.CLEAN
            clean = self._kvstore_clean_decision
        if not clean:
            action_state.archive_if_failed()
            action_state.status = ActionStatus.SKIPPED
            action_state.output = "operator declined KV store clean for this run"
            self._save_action_state(action_state)
            self._finished(scope, index, action, "skipped", "declined")
            return "continue"
        return self._attempt_with_retry(
            scope, index, action, action_state, connections=connections, animate=animate
        )

    # ------------------------------------------------------------------
    # Execution with the failure menu
    # ------------------------------------------------------------------

    @contextlib.contextmanager
    def _heartbeat(self, scope: str, index: int | None, action: Action, animate: bool):
        """Emits ActionHeartbeat every heartbeat_interval seconds while the wrapped
        block runs: a slow action (a captain's stop_splunk has taken ~5 min) must not
        look like a hang."""
        started = time.monotonic()
        stop = threading.Event()
        label = action_label(action)

        def _tick() -> None:
            while not stop.wait(self._heartbeat_interval):
                self._emit(ActionHeartbeat(
                    self._current_step, scope, index, action.name, label,
                    int(time.monotonic() - started), animate,
                ))

        thread = threading.Thread(target=_tick, daemon=True)
        thread.start()
        try:
            yield
        finally:
            stop.set()
            thread.join()

    def _attempt_with_retry(
        self,
        scope: str,
        index: int | None,
        action: Action,
        action_state: ActionState,
        connections: _HostConnections | None = None,
        animate: bool = True,
    ) -> str:
        while True:
            started = time.monotonic()
            self._emit(ActionStarted(self._current_step, scope, index, action.name, action_label(action), animate))
            attempt = len(action_state.history) + 1  # earlier failed attempts are archived there
            token = _COMMAND_CONTEXT.set((self._current_step, scope, index, action.name, attempt))
            try:
                with self._heartbeat(scope, index, action, animate):
                    self._execute(scope, action, action_state, connections=connections)
            finally:
                _COMMAND_CONTEXT.reset(token)
            elapsed = time.monotonic() - started
            if action_state.status == ActionStatus.SUCCESS:
                self._finished(scope, index, action, "success", "executed", elapsed=elapsed)
                return "continue"

            # Archive this failed attempt before a retry or an override can overwrite
            # it - the report shows every failed attempt, not just the final outcome.
            action_state.archive_if_failed()
            error, tail = failure_details(action_state)
            self._finished(scope, index, action, "failed", "executed", elapsed=elapsed, error=error, output_tail=tail)
            answer = self._operator.on_failure(self._current_step, scope, action, action_state)
            _log.info("operator chose %s after failure of %s / %s", answer.value, scope, action.name)
            if answer == FailureAnswer.RETRY:
                continue
            if answer == FailureAnswer.MARK_DONE:
                action_state.status = ActionStatus.SUCCESS
                action_state.output = "confirmed done manually by operator"
                action_state.error = None
                self._save_action_state(action_state)
                self._finished(scope, index, action, "success", "operator")
                return "continue"
            if answer == FailureAnswer.SKIP:
                action_state.status = ActionStatus.SKIPPED
                self._save_action_state(action_state)
                self._finished(scope, index, action, "skipped", "operator")
                return "continue"
            self._stop.set()
            return "quit"

    # ------------------------------------------------------------------
    # Executors - one per ActionKind
    # ------------------------------------------------------------------

    def _execute(
        self,
        scope: str,
        action: Action,
        action_state: ActionState,
        connections: "_HostConnections | None" = None,
    ) -> None:
        """Run one action. connections is None everywhere except the
        per-host path (_run_host_block), which passes a cache reused across that
        host's whole action list for the step instead of reconnecting every action -
        see _HostConnections and the module docstring."""
        action_state.status = ActionStatus.IN_PROGRESS
        action_state.error = None
        self._save_action_state(action_state)
        _log.info(
            "executing %s / %s (kind=%s, identity=%s, dry_run=%s) command=%r",
            scope, action.name, action.kind.value,
            action.identity.value if action.identity else "-",
            self._dry_run, action.command,
        )
        if self._dry_run and self._dry_run_seconds:
            self._stop.wait(self._dry_run_seconds)
        try:
            if action.kind == ActionKind.WAIT:
                if not self._dry_run:
                    time.sleep(action.wait_seconds)
                action_state.status = ActionStatus.SUCCESS
                action_state.output = f"waited {action.wait_seconds}s"
                _log.info("success %s / %s: %s", scope, action.name, action_state.output)
                self._save_action_state(action_state)
                return

            if action.kind == ActionKind.SCHEDULER_WAIT:
                self._execute_scheduler_wait(scope, action, action_state, connections)
                return

            if action.kind == ActionKind.STREAMSETS_PIPELINE:
                self._execute_streamsets_pipeline(scope, action, action_state, connections)
                return

            if action.kind == ActionKind.CAPTAIN_TRANSFER:
                self._execute_captain_transfer(scope, action, action_state)
                return

            if action.kind == ActionKind.CAPTAIN_REVERT:
                self._execute_captain_revert(scope, action, action_state)
                return

            if action.kind == ActionKind.SHC_SYNC_CHECK:
                self._execute_shc_sync_check(scope, action, action_state)
                return

            role = self._inventory.get(scope).role if scope not in (PRE_GROUP_SCOPE, POST_GROUP_SCOPE) else None
            if connections is not None:
                connection = connections.get(action.identity)
                try:
                    if action.kind == ActionKind.PLAIN:
                        result = connection.run_plain(action.command, timeout=action.timeout_seconds)
                    else:
                        result = connection.run_interactive(action.script, timeout=action.timeout_seconds)
                except Exception:
                    # The cached session itself is suspect (not just a failed command) -
                    # drop it so a retry reconnects instead of reusing a dead session.
                    connections.drop(action.identity)
                    raise
            else:
                connection = self._connection_factory(hostname=scope, identity=action.identity, role=role)
                connection.connect()
                try:
                    if action.kind == ActionKind.PLAIN:
                        result = connection.run_plain(action.command, timeout=action.timeout_seconds)
                    else:
                        result = connection.run_interactive(action.script, timeout=action.timeout_seconds)
                finally:
                    connection.close()

            action_state.output = result.output
            if result.success:
                action_state.status = ActionStatus.SUCCESS
                _log.info("success %s / %s (exit 0); output=%r", scope, action.name, result.output)
            else:
                action_state.status = ActionStatus.FAILED
                action_state.error = f"exit code {result.exit_code}"
                _log.error(
                    "failed %s / %s (exit %s); output=%r", scope, action.name, result.exit_code, result.output
                )
        except Exception as exc:  # noqa: BLE001 - surfaced to the operator, not swallowed
            action_state.status = ActionStatus.FAILED
            action_state.error = str(exc)
            _log.exception("error running %s / %s", scope, action.name)
        self._save_action_state(action_state)

    def _execute_scheduler_wait(
        self,
        scope: str,
        action: Action,
        action_state: ActionState,
        connections: "_HostConnections | None",
    ) -> None:
        """SCHEDULER_WAIT: poll `splunk list shcluster-member-info -auth ...` for
        `scope`'s own active_historical_search_count until it's non-zero or
        action.timeout_seconds elapses - the sole post-restart health gate for search
        heads (a separate membership-only CLUSTER_WAIT poll used to run first; merged
        away 2026-10-28 since scheduling resumed already implies healthy membership -
        see wait_for_scheduling_resumed's docstring in actions/sequences.py). Only
        reached when Splunk API credentials are configured - is_forced_manual routes
        this to a manual confirmation otherwise. No per-poll event - the heartbeat
        already shows it is alive; each poll is logged to the DEBUG audit log, and the
        final description is in action_state.output/.error."""
        role = self._inventory.get(scope).role
        owns_connection = connections is None
        if connections is not None:
            connection = connections.get(action.identity)
        else:
            connection = self._connection_factory(hostname=scope, identity=action.identity, role=role)
            connection.connect()

        creds = self._splunk_api_credentials
        command = f'{splunk_bin_for(role)} list shcluster-member-info -auth "{creds.username}:$AP_SECRET"'
        deadline = time.monotonic() + action.timeout_seconds
        description = "no poll attempt completed"
        try:
            while True:
                result = connection.run_plain_with_secret(command, creds.password, timeout=30)
                if self._dry_run:
                    action_state.status = ActionStatus.SUCCESS
                    action_state.output = "simulated (dry-run) - nothing sent, scheduling activity not checked"
                    break
                fields = parse_member_info(result.output)
                active, description = scheduling_active(fields)
                _log.debug("scheduler_wait poll %s / %s: active=%s %s", scope, action.name, active, description)
                if active:
                    action_state.status = ActionStatus.SUCCESS
                    action_state.output = f"scheduling active: {description}"
                    break
                if time.monotonic() >= deadline:
                    action_state.status = ActionStatus.FAILED
                    action_state.error = (
                        f"timed out after {action.timeout_seconds}s waiting for scheduling to "
                        f"resume (last: {description}). Scheduling may just need a bit more time "
                        "- wait a few more minutes and re-check by hand; if it's still not "
                        "scheduling after that, a full restart of Splunk on this host has been "
                        "observed to resolve it."
                    )
                    break
                time.sleep(action.poll_interval_seconds)
        except Exception as exc:  # noqa: BLE001 - surfaced to the operator, not swallowed
            if connections is not None:
                connections.drop(action.identity)
            action_state.status = ActionStatus.FAILED
            action_state.error = str(exc)
            _log.exception("error running %s / %s", scope, action.name)
        finally:
            if owns_connection:
                connection.close()

        if action_state.status == ActionStatus.SUCCESS:
            _log.info("success %s / %s: %s", scope, action.name, action_state.output)
        elif action_state.error:
            _log.error("failed %s / %s: %s", scope, action.name, action_state.error)
        self._save_action_state(action_state)

    def _execute_streamsets_pipeline(
        self,
        scope: str,
        action: Action,
        action_state: ActionState,
        connections: "_HostConnections | None",
    ) -> None:
        """STREAMSETS_PIPELINE: POST start/stop for action.pipeline_id via the
        StreamSets Data Collector REST API, then poll .../status until it reaches
        action.target_status or action.timeout_seconds elapses. The stop/start call
        itself only signals the transition (STARTING/STOPPING) - it doesn't wait for
        it, so a single check right after would be wrong (verified live against a real
        pipeline on prdmilbbspkfw02, 2026-09-22: STOPPED took ~4.6s to settle - see
        TODO.md). Only reached when StreamSets API credentials are configured -
        is_forced_manual routes this to a manual confirmation otherwise, so
        self._streamsets_api_credentials is never None here."""
        role = self._inventory.get(scope).role
        owns_connection = connections is None
        if connections is not None:
            connection = connections.get(action.identity)
        else:
            connection = self._connection_factory(hostname=scope, identity=action.identity, role=role)
            connection.connect()

        creds = self._streamsets_api_credentials
        verb = "start" if action.target_status == "RUNNING" else "stop"
        last_status = "no status observed"
        try:
            trigger_command = streamsets_api.build_command(verb, action.pipeline_id, creds.username)
            trigger_result = connection.run_plain_with_secret(trigger_command, creds.password, timeout=30)
            if not self._dry_run and not streamsets_api.http_status_ok(trigger_result.output):
                action_state.status = ActionStatus.FAILED
                action_state.error = f"{verb} call for {action.pipeline_label} did not return HTTP 200"
            else:
                status_command = streamsets_api.build_command("status", action.pipeline_id, creds.username)
                deadline = time.monotonic() + action.timeout_seconds
                while True:
                    status_result = connection.run_plain_with_secret(status_command, creds.password, timeout=30)
                    if self._dry_run:
                        action_state.status = ActionStatus.SUCCESS
                        action_state.output = (
                            f"simulated (dry-run) - nothing sent, {action.pipeline_label} pipeline not touched"
                        )
                        break
                    last_status = streamsets_api.extract_status(status_result.output) or "no status observed"
                    _log.debug(
                        "streamsets_pipeline poll %s / %s (%s): status=%s",
                        scope, action.name, action.pipeline_label, last_status,
                    )
                    if last_status == action.target_status:
                        action_state.status = ActionStatus.SUCCESS
                        action_state.output = f"{action.pipeline_label} pipeline reached {last_status}"
                        break
                    if time.monotonic() >= deadline:
                        action_state.status = ActionStatus.FAILED
                        action_state.error = (
                            f"timed out after {action.timeout_seconds}s waiting for "
                            f"{action.pipeline_label} to reach {action.target_status} "
                            f"(last observed: {last_status})"
                        )
                        break
                    time.sleep(action.poll_interval_seconds)
        except Exception as exc:  # noqa: BLE001 - surfaced to the operator, not swallowed
            if connections is not None:
                connections.drop(action.identity)
            action_state.status = ActionStatus.FAILED
            action_state.error = str(exc)
            _log.exception("error running %s / %s", scope, action.name)
        finally:
            if owns_connection:
                connection.close()

        if action_state.status == ActionStatus.SUCCESS:
            _log.info("success %s / %s: %s", scope, action.name, action_state.output)
        elif action_state.error:
            _log.error("failed %s / %s: %s", scope, action.name, action_state.error)
        self._save_action_state(action_state)

    def _run_captain_config_command(
        self, scope: str, action: Action, hostname: str, command: str, secret: str
    ) -> tuple[str, bool, str]:
        """Opens its own ad-hoc connection (splunk identity - captain transfer/revert
        never need root), runs one `edit shcluster-config` command (with -auth, via
        run_plain_with_secret so the password is never sent as literal command text),
        closes. Used for the "every other member" step of both CAPTAIN_TRANSFER and
        CAPTAIN_REVERT - one call per host, run concurrently via a ThreadPoolExecutor
        (max_workers=self._max_parallel_hosts, the same PAS-gateway-tolerance dial
        used everywhere else concurrency happens in this tool). Reports its own
        per-host OK/FAILED progress line as it completes - a single "DONE" alone was too
        little visibility into what a multi-host conf change is doing while in flight."""
        role = self._inventory.get(hostname).role
        connection = self._connection_factory(hostname=hostname, identity=Identity.SPLUNK, role=role)
        try:
            connection.connect()
            result = connection.run_plain_with_secret(command, secret, timeout=60)
            success, detail = result.success, ("ok" if result.success else result.output)
        except Exception as exc:  # noqa: BLE001 - surfaced to the operator, not swallowed
            success, detail = False, str(exc)
        finally:
            connection.close()
        if success:
            self._progress(scope, action, f"  [{hostname}] OK")
        else:
            self._progress(scope, action, f"  [{hostname}] FAILED: {detail}", ok=False)
        return hostname, success, detail

    def _run_captain_config_on_other_members(
        self, scope: str, action: Action, command_for: Callable[[str], str], secret: str
    ) -> list[str]:
        """Runs command_for(host) concurrently on every host in action.cluster_hostnames
        except action.captain_host (the transfer sends one command to all, the revert
        each member's own -mgmt_uri) - returns a list of "hostname: detail" strings for
        any that failed (empty list = every member succeeded)."""
        other_members = [h for h in action.cluster_hostnames if h != action.captain_host]
        if not other_members:
            return []
        failures = []
        with ThreadPoolExecutor(max_workers=self._max_parallel_hosts) as pool:
            # Each worker runs in a copy of this thread's context, so its commands are
            # reported for this action (_COMMAND_CONTEXT); one copy per task, since a
            # context cannot be entered by two threads at once.
            futures = {
                pool.submit(contextvars.copy_context().run,
                            self._run_captain_config_command, scope, action, h, command_for(h), secret): h
                for h in other_members
            }
            for future in as_completed(futures):
                hostname, success, detail = future.result()
                if not success:
                    failures.append(f"{hostname}: {detail}")
        return failures

    def _progress(self, scope: str, action: Action, message: str, ok: bool = True) -> None:
        """One progress line from inside CAPTAIN_TRANSFER/CAPTAIN_REVERT (setting the
        captain, each member pointed at it, each poll attempt) - a multi-host conf change
        that runs for minutes needs more than a final DONE."""
        self._emit(ActionProgress(self._current_step, scope, action.name, message, ok))

    def _execute_captain_transfer(
        self, scope: str, action: Action, action_state: ActionState
    ) -> None:
        """CAPTAIN_TRANSFER: sets a static captain on action.captain_host - a host on
        the site NOT being patched this wave (Inventory.captain_candidate), run before
        any per-host stop action, so it's never touched during this wave's whole
        stop/patch/start cycle - then points every other stretched-SH member (both
        sites) at it, then polls until the whole cluster confirms the static captain
        is actually in effect. Only reached when Splunk API credentials are
        configured - is_forced_manual routes this to a manual confirmation otherwise,
        so self._splunk_api_credentials is never None here. Every command sent
        (edit shcluster-config and the verification poll alike) includes -auth, sent
        via run_plain_with_secret so the password is never literal command text.
        Always opens its own connections (never passed a _HostConnections cache -
        this is a pre_group action, spanning multiple hosts, not one host's
        per-step action list)."""
        captain_host = action.captain_host
        role = self._inventory.get(captain_host).role
        splunk_bin = splunk_bin_for(role)
        connection = self._connection_factory(hostname=captain_host, identity=Identity.SPLUNK, role=role)
        creds = self._splunk_api_credentials
        other_member_count = len(action.cluster_hostnames or ()) - 1
        try:
            connection.connect()
            self._progress(scope, action, f"[{captain_host}] setting as static captain...")
            become_captain_cmd = (
                f"{splunk_bin} edit shcluster-config -mode captain "
                f'-captain_uri https://{captain_host}.sky.local:8089 -election false '
                f'-auth "{creds.username}:$AP_SECRET"'
            )
            result = connection.run_plain_with_secret(become_captain_cmd, creds.password, timeout=60)
            if not result.success:
                self._progress(scope, action, f"[{captain_host}] FAILED", ok=False)
                action_state.status = ActionStatus.FAILED
                action_state.error = f"setting {captain_host} as static captain failed: {result.output}"
            else:
                self._progress(scope, action, f"[{captain_host}] OK")
                self._progress(scope, action, f"pointing {other_member_count} other member(s) at the new captain...")
                become_member_cmd = (
                    f"{splunk_bin} edit shcluster-config -mode member "
                    f'-captain_uri https://{captain_host}.sky.local:8089 -election false '
                    f'-auth "{creds.username}:$AP_SECRET"'
                )
                failures = self._run_captain_config_on_other_members(
                    scope, action, lambda _host: become_member_cmd, creds.password
                )
                if failures:
                    action_state.status = ActionStatus.FAILED
                    action_state.error = (
                        f"{len(failures)} member(s) failed to point at the new captain: "
                        + "; ".join(failures)
                    )
                else:
                    self._progress(scope, action, "waiting for the cluster to confirm the static captain...")
                    status_command = (
                        f'{splunk_bin} show shcluster-status --verbose -auth "{creds.username}:$AP_SECRET"'
                    )
                    poll_start = time.monotonic()
                    deadline = poll_start + action.timeout_seconds
                    description = "no poll attempt completed"
                    while True:
                        result = connection.run_plain_with_secret(status_command, creds.password, timeout=30)
                        if self._dry_run:
                            action_state.status = ActionStatus.SUCCESS
                            action_state.output = (
                                f"simulated (dry-run) - nothing sent, captain not transferred to {captain_host}"
                            )
                            break
                        fields = parse_captain(result.output)
                        label = fields.get("label", "")
                        is_captain = find_member({label: fields}, captain_host) is not None
                        is_static = fields.get("dynamic_captain") == "0"
                        description = (
                            f"label={label!r}  dynamic_captain={fields.get('dynamic_captain', '<missing>')!r}"
                        )
                        elapsed = time.monotonic() - poll_start
                        self._progress(scope, action, f"poll ({elapsed:.0f}s): {description}")
                        _log.debug(
                            "captain_transfer poll %s: captain_confirmed=%s static=%s %s",
                            action.name, is_captain, is_static, description,
                        )
                        if is_captain and is_static:
                            action_state.status = ActionStatus.SUCCESS
                            action_state.output = f"static captain confirmed on {captain_host}: {description}"
                            break
                        if time.monotonic() >= deadline:
                            action_state.status = ActionStatus.FAILED
                            action_state.error = (
                                f"timed out after {action.timeout_seconds}s waiting for the cluster "
                                f"to confirm the static captain (last: {description})"
                            )
                            break
                        time.sleep(action.poll_interval_seconds)
        except Exception as exc:  # noqa: BLE001 - surfaced to the operator, not swallowed
            action_state.status = ActionStatus.FAILED
            action_state.error = str(exc)
            _log.exception("error running %s / %s", scope, action.name)
        finally:
            connection.close()

        if action_state.status == ActionStatus.SUCCESS:
            _log.info("success %s / %s: %s", scope, action.name, action_state.output)
        elif action_state.error:
            _log.error("failed %s / %s: %s", scope, action.name, action_state.error)
        self._save_action_state(action_state)

    def _execute_captain_revert(
        self, scope: str, action: Action, action_state: ActionState
    ) -> None:
        """CAPTAIN_REVERT: one part of the end-of-wave revert (action.revert_phase; the
        plan runs them in order, with a 90 s WAIT after the first - see
        captain_revert_actions):
          members    re-enable dynamic election on every stretched-SH member except
                     action.captain_host, concurrently (each with its own -mgmt_uri);
          captain    the same on captain_host itself;
          bootstrap  bootstrap shcluster-captain from captain_host with the full cluster
                     server list, so a real election picks the ongoing captain;
          confirm    poll until a dynamic captain is confirmed.
        Only reached when Splunk API credentials are configured - is_forced_manual
        routes each part to a manual confirmation otherwise, so
        self._splunk_api_credentials is never None here. Every command includes -auth,
        via run_plain_with_secret so the password is never literal command text."""
        phase = action.revert_phase
        captain_host = action.captain_host
        role = self._inventory.get(captain_host).role
        splunk_bin = splunk_bin_for(role)
        creds = self._splunk_api_credentials

        def election_true_cmd_for(host: str) -> str:
            return (
                f"{splunk_bin} edit shcluster-config -election true -mgmt_uri https://{host}.sky.local:8089 "
                f'-auth "{creds.username}:$AP_SECRET"'
            )

        try:
            if phase == "members":
                other_members = [h for h in action.cluster_hostnames if h != captain_host]
                self._progress(scope, action, f"re-enabling dynamic election on {len(other_members)} other member(s)...")
                failures = self._run_captain_config_on_other_members(
                    scope, action, election_true_cmd_for, creds.password
                )
                if failures:
                    action_state.status = ActionStatus.FAILED
                    action_state.error = (
                        f"{len(failures)} member(s) failed to re-enable dynamic election: " + "; ".join(failures)
                    )
                else:
                    action_state.status = ActionStatus.SUCCESS
                    action_state.output = f"dynamic election re-enabled on {len(other_members)} member(s)"
            else:
                connection = self._connection_factory(hostname=captain_host, identity=Identity.SPLUNK, role=role)
                try:
                    connection.connect()
                    if phase == "captain":
                        self._revert_captain_election(scope, action, action_state, connection, election_true_cmd_for)
                    elif phase == "bootstrap":
                        self._revert_bootstrap(scope, action, action_state, connection, splunk_bin)
                    else:
                        self._revert_confirm(scope, action, action_state, connection, splunk_bin)
                finally:
                    connection.close()
        except Exception as exc:  # noqa: BLE001 - surfaced to the operator, not swallowed
            action_state.status = ActionStatus.FAILED
            action_state.error = str(exc)
            _log.exception("error running %s / %s", scope, action.name)

        if self._dry_run and action_state.status == ActionStatus.SUCCESS:
            action_state.output = f"simulated (dry-run) - nothing sent ({action_state.output})"
        if action_state.status == ActionStatus.SUCCESS:
            _log.info("success %s / %s: %s", scope, action.name, action_state.output)
        elif action_state.error:
            _log.error("failed %s / %s: %s", scope, action.name, action_state.error)
        self._save_action_state(action_state)

    def _revert_captain_election(self, scope, action, action_state, connection, election_true_cmd_for) -> None:
        captain_host = action.captain_host
        creds = self._splunk_api_credentials
        self._progress(scope, action, f"[{captain_host}] re-enabling dynamic election on itself...")
        result = connection.run_plain_with_secret(election_true_cmd_for(captain_host), creds.password, timeout=60)
        if result.success:
            self._progress(scope, action, f"[{captain_host}] OK")
            action_state.status = ActionStatus.SUCCESS
            action_state.output = f"dynamic election re-enabled on {captain_host}"
        else:
            self._progress(scope, action, f"[{captain_host}] FAILED", ok=False)
            action_state.status = ActionStatus.FAILED
            action_state.error = f"re-enabling dynamic election on {captain_host} itself failed: {result.output}"

    def _revert_bootstrap(self, scope, action, action_state, connection, splunk_bin) -> None:
        captain_host = action.captain_host
        creds = self._splunk_api_credentials
        self._progress(scope, action, f"bootstrapping shcluster-captain from {captain_host}...")
        servers_list = ",".join(f"https://{h}.sky.local:8089" for h in sorted(action.cluster_hostnames))
        bootstrap_cmd = (
            f'{splunk_bin} bootstrap shcluster-captain -servers_list "{servers_list}" '
            f'-auth "{creds.username}:$AP_SECRET"'
        )
        result = connection.run_plain_with_secret(bootstrap_cmd, creds.password, timeout=60)
        if result.success:
            self._progress(scope, action, "bootstrap OK")
            action_state.status = ActionStatus.SUCCESS
            action_state.output = f"bootstrapped from {captain_host}"
        else:
            self._progress(scope, action, "bootstrap FAILED", ok=False)
            action_state.status = ActionStatus.FAILED
            action_state.error = f"bootstrap shcluster-captain from {captain_host} failed: {result.output}"

    def _revert_confirm(self, scope, action, action_state, connection, splunk_bin) -> None:
        creds = self._splunk_api_credentials
        self._progress(scope, action, "waiting for a dynamic captain to be confirmed...")
        status_command = f'{splunk_bin} show shcluster-status --verbose -auth "{creds.username}:$AP_SECRET"'
        poll_start = time.monotonic()
        deadline = poll_start + action.timeout_seconds
        while True:
            result = connection.run_plain_with_secret(status_command, creds.password, timeout=30)
            if self._dry_run:
                action_state.status = ActionStatus.SUCCESS
                action_state.output = "dynamic captain not checked"
                return
            fields = parse_captain(result.output)
            is_dynamic = fields.get("dynamic_captain") == "1"
            description = (
                f"label={fields.get('label', '<missing>')!r}  "
                f"dynamic_captain={fields.get('dynamic_captain', '<missing>')!r}"
            )
            self._progress(scope, action, f"poll ({time.monotonic() - poll_start:.0f}s): {description}")
            _log.debug("captain_revert poll %s: dynamic=%s %s", action.name, is_dynamic, description)
            if is_dynamic:
                action_state.status = ActionStatus.SUCCESS
                action_state.output = f"dynamic captain confirmed: {description}"
                return
            if time.monotonic() >= deadline:
                action_state.status = ActionStatus.FAILED
                action_state.error = (
                    f"timed out after {action.timeout_seconds}s waiting for a dynamic "
                    f"captain to be confirmed (last: {description})"
                )
                return
            time.sleep(action.poll_interval_seconds)

    def _read_shcluster_members(
        self, hostnames: list[str]
    ) -> "tuple[dict[str, dict[str, str]], str] | None":
        """Asks each host in turn (own ad-hoc splunk-identity connection, closed right
        after) for `show shcluster-status --verbose -auth ...` and returns the parsed
        Members section plus the host that answered; None if none of them gave a
        readable one. Any member reports the whole cluster, so the first answer wins -
        hostnames starts with the temporary captain (the most authoritative view)."""
        creds = self._splunk_api_credentials
        for hostname in hostnames:
            role = self._inventory.get(hostname).role
            command = f'{splunk_bin_for(role)} show shcluster-status --verbose -auth "{creds.username}:$AP_SECRET"'
            connection = self._connection_factory(hostname=hostname, identity=Identity.SPLUNK, role=role)
            try:
                connection.connect()
                result = connection.run_plain_with_secret(command, creds.password, timeout=30)
                if self._dry_run:
                    return None  # the command is shown; a dry run has nothing to read
                members = parse_shcluster_members(result.output)
                if members:
                    return members, hostname
                _log.warning("shc_sync_check: no Members section in shcluster-status from %s", hostname)
            except Exception:  # noqa: BLE001 - try the next member, the caller reports if none answered
                _log.exception("shc_sync_check: could not read shcluster-status from %s", hostname)
            finally:
                try:
                    connection.close()
                except Exception:  # noqa: BLE001 - closing is best-effort
                    pass
        return None

    def _execute_shc_sync_check(
        self, scope: str, action: Action, action_state: ActionState
    ) -> None:
        """SHC_SYNC_CHECK: read-only. Reads the cluster's member list (captain_host
        first, any other reachable member if it does not answer) and requires every
        host in action.cluster_hostnames to be listed, out_of_sync_node=0 and Up. A
        member that just came back may need a few minutes to register, so it re-reads
        every poll_interval_seconds until timeout_seconds before failing. On failure
        it SUGGESTS the resync (RESYNC_SUBCOMMAND, as splunk on the affected member) in
        the failure block and leaves it to the operator, who then picks retry - this
        tool never runs the resync itself. Only reached when Splunk API credentials
        are configured (is_forced_manual routes it to a manual confirmation otherwise),
        so self._splunk_api_credentials is never None here."""
        ask_order = [
            h for h in dict.fromkeys((action.captain_host, *action.cluster_hostnames))
            if not self._inventory.get(h).is_manual_only(Identity.SPLUNK)
        ]
        if self._dry_run:
            # The first member a live run asks: its read is the command a live run sends.
            self._read_shcluster_members(ask_order[:1])
            action_state.status = ActionStatus.SUCCESS
            action_state.output = "simulated (dry-run) - nothing sent, cluster sync not checked"
            _log.info("success %s / %s (dry-run, simulated)", scope, action.name)
            self._save_action_state(action_state)
            return
        deadline = time.monotonic() + action.timeout_seconds
        try:
            while True:
                found = self._read_shcluster_members(ask_order)
                report = None
                if found is not None:
                    members, asked_via = found
                    report = sync_problems(members, action.cluster_hostnames)
                    _log.debug(
                        "shc_sync_check poll via %s: needs_resync=%s not_up=%s",
                        asked_via, report.needs_resync, report.not_up,
                    )
                    if report.ok:
                        action_state.status = ActionStatus.SUCCESS
                        action_state.output = (
                            f"all {len(action.cluster_hostnames)} stretched search heads are registered, "
                            f"Up and in sync (asked via {asked_via})"
                        )
                        break
                if time.monotonic() >= deadline:
                    action_state.status = ActionStatus.FAILED
                    action_state.error, action_state.output = self._sync_check_failure(action, report)
                    break
                time.sleep(action.poll_interval_seconds)
        except Exception as exc:  # noqa: BLE001 - surfaced to the operator, not swallowed
            action_state.status = ActionStatus.FAILED
            action_state.error = str(exc)
            _log.exception("error running %s / %s", scope, action.name)

        if action_state.status == ActionStatus.SUCCESS:
            _log.info("success %s / %s: %s", scope, action.name, action_state.output)
        elif action_state.error:
            _log.error("failed %s / %s: %s | %s", scope, action.name, action_state.error, action_state.output)
        self._save_action_state(action_state)

    def _sync_check_failure(self, action: Action, report) -> tuple[str, str]:
        """(error, output) for a failed SHC_SYNC_CHECK. failure_details shows the error
        cut at 300 characters and only the last 8 lines of the output, so the error is
        one short sentence and the output is a handful of lines, with the command to
        run last."""
        if report is None:
            return (
                f"could not read `show shcluster-status` from any stretched search head within "
                f"{action.timeout_seconds}s",
                "check the cluster by hand: "
                f"{splunk_bin_for(self._inventory.get(action.captain_host).role)} "
                "show shcluster-status --verbose -auth <user>:<password>",
            )
        resync_cmd = f"{splunk_bin_for(self._inventory.get(action.captain_host).role)} {RESYNC_SUBCOMMAND}"
        lines: list[str] = []
        if report.needs_resync:
            lines.append(
                "out of sync / not registered with the captain: "
                + ", ".join(f"{h} ({why})" for h, why in report.needs_resync)
            )
            lines.append("suggested fix - run as splunk ON EACH of those members, then choose [r] to re-check:")
            lines.append(f"   {resync_cmd}")
            lines.append("(add -auth <user>:<password> if it asks; restarting the member does not fix this)")
        if report.not_up:
            lines.append(
                "not Up (the resync does not apply - find out why): "
                + ", ".join(f"{h} ({why})" for h, why in report.not_up)
            )
        names = [h for h, _ in report.needs_resync] + [h for h, _ in report.not_up]
        return "stretched SHC not fully in sync: " + ", ".join(names), "\n".join(lines)
