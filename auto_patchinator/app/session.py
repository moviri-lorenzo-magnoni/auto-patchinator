"""One wave run, from "the plan is resolved" to "the report is written" - the same flow
whether the terminal or the GUI drives it, so the two cannot drift apart:

  1. LIVE only: the pretest (SSH reach, captain/election, KV store) - preflight.py
  2. the operator confirms the plan (Operator.confirm_proceed)
  3. an incomplete run of this same plan is offered for resume (Operator.choose_resume)
  4. only that run's state file is kept; the run log is opened
  5. the engine runs every remaining step (runner/engine.py)
  6. after a stop: keep the progress for a resume, or discard it (Operator.save_on_quit)
  7. the markdown report is written

Credentials are gathered by the front end before this starts (terminal prompts, GUI
settings); this module never asks for them.
"""
from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from auto_patchinator.app.wave import WavePrep
from auto_patchinator.config.inventory import Inventory
from auto_patchinator.executor.credentials import Credentials
from auto_patchinator.executor.ssh import DryRunConnection, SSHConnection
from auto_patchinator.logging_setup import setup_run_logging
from auto_patchinator.plan.wave_mapping import HOST_SHEET_NAME
from auto_patchinator.preflight import run_pretest
from auto_patchinator.reports.report import write_report
from auto_patchinator.runner.engine import ConnectionFactory, RunEngine
from auto_patchinator.runner.operator import Message, Operator, RunFinished, RunStarted
from auto_patchinator.state import store
from auto_patchinator.state.models import POST_GROUP_SCOPE, PRE_GROUP_SCOPE, ActionStatus, RunState

_log = logging.getLogger(__name__)


# The longest a dry-run action may hold (RunOptions.dry_run_seconds); the default pace
# of a dry run started from the terminal or the GUI.
MAX_DRY_RUN_SECONDS = 600
DEFAULT_DRY_RUN_SECONDS = 10


# A dry run keeps its progress here, under the state directory, apart from the LIVE runs':
# neither mode can find, resume or delete the other's saved run (a resumed LIVE run would
# skip every action a dry run had marked done).
DRY_RUN_STATE_SUBDIR = "dry-run"


def run_state_dir(state_dir: str, dry_run: bool) -> str:
    """Where a run of this mode keeps its progress."""
    return str(Path(state_dir) / DRY_RUN_STATE_SUBDIR) if dry_run else state_dir


@dataclass
class RunOptions:
    dry_run: bool
    max_parallel_hosts: int = 3
    state_dir: str = "state"
    reports_dir: str = "reports"
    logs_dir: str = "logs"
    # A dry run's pace: how long each action holds (0 = at once). Ignored in a LIVE run.
    dry_run_seconds: float = 0.0

    def __post_init__(self) -> None:
        if self.max_parallel_hosts < 1:
            raise ValueError(f"max_parallel_hosts must be at least 1, got {self.max_parallel_hosts}")
        if not 0 <= self.dry_run_seconds <= MAX_DRY_RUN_SECONDS:
            raise ValueError(f"dry_run_seconds must be 0 to {MAX_DRY_RUN_SECONDS}, got {self.dry_run_seconds}")


@dataclass
class SessionResult:
    outcome: str  # complete | stopped | aborted
    run_id: str | None = None
    report_path: str | None = None


def make_connection_factory(
    inventory: Inventory, credentials: Credentials | None, dry_run: bool
) -> ConnectionFactory:
    """SSH through the PAS gateway for a LIVE run; simulated connections for a dry run."""
    gateway_host, gateway_port = inventory.pas_gateway_address()

    def factory(hostname: str, identity, role):
        if dry_run:
            return DryRunConnection(hostname, identity, role)
        host = inventory.get(hostname)
        return SSHConnection(
            hostname, identity, role, credentials,
            pas_gateway=gateway_host,
            port=gateway_port,
            pas_domain_suffix=host.effective_pas_domain_suffix(inventory.pas_domain_suffix),
            pas_port=host.effective_pas_port(inventory.pas_port),
            splunk_su_command=host.splunk_su_command,
            pas_suffixes=inventory.pas_suffixes,
        )

    return factory


class RunSession:
    def __init__(
        self,
        prep: WavePrep,
        options: RunOptions,
        operator: Operator,
        credentials: Credentials | None = None,
        splunk_api_credentials=None,
        streamsets_api_credentials=None,
        connection_factory: ConnectionFactory | None = None,
    ) -> None:
        if not options.dry_run and credentials is None:
            raise ValueError("a LIVE run needs the PAS credentials (AP_USERNAME / AP_PASSWORD)")
        self._prep = prep
        self._options = options
        self._operator = operator
        self._credentials = credentials
        self._splunk_api_credentials = splunk_api_credentials
        self._streamsets_api_credentials = streamsets_api_credentials
        self._connection_factory = connection_factory or make_connection_factory(
            prep.inventory, credentials, options.dry_run
        )
        self._engine: RunEngine | None = None
        self._stop = threading.Event()
        self._lock = threading.Lock()

    def request_stop(self) -> None:
        """Stop after the actions in flight; before the run starts, cancel it."""
        with self._lock:
            self._stop.set()
            if self._engine is not None:
                self._engine.request_stop()

    def run(self) -> SessionResult:
        options, prep = self._options, self._prep
        gateway_host, gateway_port = prep.inventory.pas_gateway_address()

        pretest_ok = None
        if not options.dry_run:
            pretest_log = setup_run_logging(options.logs_dir, f"pretest-{datetime.now():%Y%m%dT%H%M%S}")
            self._say(f"Logging pretest to {pretest_log}")
            pretest_ok = run_pretest(
                prep.run_plan, prep.inventory, self._credentials, gateway_host, gateway_port,
                self._splunk_api_credentials, self._operator.event,
                max_parallel_hosts=options.max_parallel_hosts,
            )
        if self._stop.is_set() or not self._operator.confirm_proceed(pretest_ok):
            self._say("Aborted, nothing was done.")
            return self._finish(SessionResult("aborted"))

        state_dir = run_state_dir(options.state_dir, options.dry_run)
        state, resumed = self._choose_state(state_dir)
        store.save(state, state_dir)
        store.prune_other_states(state_dir, state.run_id)

        log_path = setup_run_logging(options.logs_dir, state.run_id)
        self._say(f"Logging to {log_path}")
        self._operator.event(RunStarted(state.run_id, resumed, options.dry_run, _finished_actions(state)))
        _log.info(
            "run %s | mode=%s | max_parallel_hosts=%s | excel=%s | host_sheet=%s | team_filter=%s | pas_gateway=%s:%s",
            state.run_id, "dry-run" if options.dry_run else "LIVE", options.max_parallel_hosts, prep.excel,
            HOST_SHEET_NAME, prep.team_filter, gateway_host, gateway_port,
        )
        for p in prep.run_plan:
            _log.info("plan: step %s %s groups=%s hosts=%s", p.excel_step, p.verb.value, list(p.groups), list(p.hostnames))

        with self._lock:
            self._engine = RunEngine(
                prep.run_plan, state, state_dir, self._connection_factory, prep.inventory,
                operator=self._operator,
                dry_run=options.dry_run,
                max_parallel_hosts=options.max_parallel_hosts,
                dry_run_seconds=options.dry_run_seconds if options.dry_run else 0.0,
                splunk_api_credentials=self._splunk_api_credentials,
                streamsets_api_credentials=self._streamsets_api_credentials,
            )
            if self._stop.is_set():
                self._engine.request_stop()
        outcome = self._engine.run()

        if outcome == "stopped":
            if self._operator.save_on_quit(state.run_id):
                _log.info("operator saved run state %s", state.run_id)
                self._say("Progress saved - start the same wave again to resume from here.")
            else:
                store.delete_run(state.run_id, state_dir)
                _log.info("operator discarded run state %s", state.run_id)
                self._say("Progress discarded.")

        report_path = write_report(state, prep.run_plan, options.reports_dir)
        self._say(f"Report written to {report_path}")
        return self._finish(SessionResult(outcome, state.run_id, str(report_path)))

    # ------------------------------------------------------------------

    def _say(self, text: str, level: str = "info") -> None:
        self._operator.event(Message(text, level))

    def _finish(self, result: SessionResult) -> SessionResult:
        self._operator.event(RunFinished(result.outcome, result.run_id, result.report_path))
        return result

    def _choose_state(self, state_dir: str) -> tuple[RunState, bool]:
        """(state, resumed). Only a run of this mode, from this mode's directory, and only
        if it matches the plan; anything else is replaced by a fresh run."""
        options, prep = self._options, self._prep
        resumable = store.find_incomplete_run(state_dir)
        if resumable is not None:
            existing = store.load(resumable)
            if existing.dry_run is not None and existing.dry_run != options.dry_run:
                self._say(
                    f"The incomplete run saved ({existing.run_id}) was a "
                    f"{'dry' if existing.dry_run else 'LIVE'} run: it cannot be resumed as a "
                    f"{'dry' if options.dry_run else 'LIVE'} run. Starting a fresh run; the old state is removed.",
                    "warning",
                )
            elif not store.state_matches_plan(existing, prep.run_plan):
                self._say(
                    f"An incomplete run ({existing.run_id}) is saved, but it does not match this plan "
                    "(another wave, or saved by an older version of the tool) - it cannot be resumed. "
                    "Starting a fresh run; the old state is removed.",
                    "warning",
                )
            elif self._operator.choose_resume(existing.run_id, existing.updated_at):
                return existing, True
        run_id = f"{Path(prep.excel).stem}-{datetime.now():%Y%m%dT%H%M%S}"
        return store.build_initial_state(run_id, prep.excel, HOST_SHEET_NAME, prep.run_plan, options.dry_run), False


def _finished_actions(state: RunState) -> tuple[tuple[int, str, int, str], ...]:
    """Every action already SUCCESS or SKIPPED in `state`, as (step, scope, index, status)."""
    done = []
    for excel_step, step_state in state.steps.items():
        scoped = [(PRE_GROUP_SCOPE, step_state.pre_group), *step_state.per_host.items(),
                  (POST_GROUP_SCOPE, step_state.post_group)]
        for scope, action_states in scoped:
            for index, action_state in enumerate(action_states):
                if action_state.status in (ActionStatus.SUCCESS, ActionStatus.SKIPPED):
                    done.append((int(excel_step), scope, index, action_state.status.value))
    return tuple(done)
