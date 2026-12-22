"""The contract between the run engine and whoever is driving it.

Two implementations: ui/terminal.py (TerminalOperator, the console) and
ui/web/web_operator.py (WebOperator, the browser GUI). The engine (runner/engine.py),
the run session (app/session.py) and the pretest (preflight.py) never print or read
input themselves: they report what happens as events and ask every question through
an Operator. That is what lets the same wave run identically from either front end.

Threading: the engine calls an Operator from its worker threads (one per host when
--max-parallel-hosts > 1). `event` must be quick and non-blocking. The question
methods block the calling thread until the operator answers; other hosts keep
running meanwhile. An implementation decides whether several questions may be open
at once (the web GUI shows one card each) or must be serialized (the terminal holds
a console lock for the whole prompt).
"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from enum import Enum
from typing import TYPE_CHECKING, ClassVar, Protocol

if TYPE_CHECKING:
    from auto_patchinator.actions.types import Action
    from auto_patchinator.state.models import ActionState


# ---------------------------------------------------------------------------
# Answers
# ---------------------------------------------------------------------------

class ManualAnswer(str, Enum):
    DONE = "done"
    SKIP = "skip"
    QUIT = "quit"


class FailureAnswer(str, Enum):
    RETRY = "retry"
    MARK_DONE = "mark_done"
    SKIP = "skip"
    QUIT = "quit"


class KvstoreAnswer(str, Enum):
    CLEAN = "clean"
    KEEP = "keep"
    QUIT = "quit"


# ---------------------------------------------------------------------------
# Events (non-blocking notifications)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Event:
    type: ClassVar[str] = "event"

    def to_dict(self) -> dict:
        return {"type": self.type, **asdict(self)}


@dataclass(frozen=True)
class Message(Event):
    """A line of narration. level: info | success | warning | error."""
    type: ClassVar[str] = "message"
    text: str
    level: str = "info"


@dataclass(frozen=True)
class StepStarted(Event):
    type: ClassVar[str] = "step_started"
    step: int
    verb: str
    label: str
    pending: int
    next_preview: str | None = None


@dataclass(frozen=True)
class ActionStarted(Event):
    """animate: True when this is the only action printing right now (one host at a
    time), so a terminal may redraw its line in place; False when several hosts run
    concurrently or the action reports its own progress lines (captain transfer/revert)."""
    type: ClassVar[str] = "action_started"
    step: int | None
    scope: str
    index: int | None
    action: str
    label: str
    animate: bool


@dataclass(frozen=True)
class ActionHeartbeat(Event):
    type: ClassVar[str] = "action_heartbeat"
    step: int | None
    scope: str
    index: int | None
    action: str
    label: str
    elapsed: int
    animate: bool


@dataclass(frozen=True)
class ActionProgress(Event):
    """A progress line from inside a long multi-host action (captain transfer/revert)."""
    type: ClassVar[str] = "action_progress"
    step: int | None
    scope: str
    action: str
    message: str
    ok: bool = True


@dataclass(frozen=True)
class ActionFinished(Event):
    """status: success | skipped | failed.
    via: executed  - the tool ran it (success or failed)
         manual    - the operator confirmed or skipped a manual step
         operator  - the operator overrode a failure (mark done / skip)
         declined  - the operator declined the KV store clean for this run"""
    type: ClassVar[str] = "action_finished"
    step: int | None
    scope: str
    index: int | None
    action: str
    label: str
    status: str
    via: str
    elapsed: float = 0.0
    error: str | None = None
    output_tail: tuple[str, ...] = ()
    dry_run: bool = False


@dataclass(frozen=True)
class CommandRun(Event):
    """One command an action sent to a host, for the GUI's action detail panel (the
    terminal ignores it; the run log has every command anyway). Emitted twice per
    command, with the same seq: when it starts (state "running") and when it ends
    ("done", with the exit code and the output's last lines, or "error" when it raised:
    a timeout, a dropped session, a failed connect). `host` is where it ran, which for
    a captain transfer/revert is not the action's scope. `command` never holds a
    secret: secrets reach the host as $AP_SECRET (run_plain_with_secret), and any
    occurrence in the output is masked."""
    type: ClassVar[str] = "command"
    step: int | None
    scope: str
    index: int | None
    action: str
    attempt: int
    seq: int
    host: str
    identity: str
    command: str
    state: str
    started_at: str
    finished_at: str | None = None
    exit_code: int | None = None
    output: str = ""
    error: str | None = None


@dataclass(frozen=True)
class CheckSection(Event):
    """Header of a block of check results (pretest, connectivity, health check).
    sub: a sub-heading inside the current block. The widths help a terminal line
    the columns up; a GUI may ignore them."""
    type: ClassVar[str] = "check_section"
    title: str
    note: str | None = None
    sub: bool = False
    scope_width: int = 20
    label_width: int = 6


@dataclass(frozen=True)
class CheckLine(Event):
    """One check result. status: OK | FAIL | SKIP | WARN. label: what was checked
    (an identity, a check name). raw: unrecognized command output worth showing."""
    type: ClassVar[str] = "check_line"
    scope: str
    status: str
    detail: str
    label: str = ""
    raw: str | None = None
    section: str = ""  # the CheckPlan this result fills in, if it had one


@dataclass(frozen=True)
class CheckPlan(Event):
    """The rows a block of checks will report, announced before anything runs, so a GUI
    can list them all at once and fill them in as the results come (a terminal prints
    nothing for it). rows: (scope, label) pairs. The results may differ from the plan
    (the indexers are the peers the cluster manager reports, not the inventory's): when a
    check is done (CheckProgress "done"), its results stand and its unfilled rows go."""
    type: ClassVar[str] = "check_plan"
    section: str
    rows: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class CheckProgress(Event):
    """A check, or one host of a check, started ("running") or finished ("done").
    label "": every check of that scope; scope "": every row of that check."""
    type: ClassVar[str] = "check_progress"
    section: str
    state: str
    label: str = ""
    scope: str = ""


@dataclass(frozen=True)
class RunStarted(Event):
    """The run's state is chosen: a fresh run, or a resumed one. finished: the actions a
    resumed run already has behind it, as (step, scope, index, status) - the engine
    skips them without events, so a GUI needs this to show them as done."""
    type: ClassVar[str] = "run_started"
    run_id: str
    resumed: bool
    dry_run: bool
    finished: tuple[tuple[int, str, int, str], ...] = ()


@dataclass(frozen=True)
class RunFinished(Event):
    """outcome: complete | stopped | aborted."""
    type: ClassVar[str] = "run_finished"
    outcome: str
    run_id: str | None = None
    report_path: str | None = None


# ---------------------------------------------------------------------------
# The interface
# ---------------------------------------------------------------------------

class Operator(Protocol):
    def event(self, event: Event) -> None: ...

    def confirm_manual(self, step: int | None, scope: str, action: Action) -> ManualAnswer:
        """A MANUAL action, or an automatable one forced manual (no API credentials,
        or a CyberArk-GUI-only identity on this host): the operator does it by hand."""

    def confirm_kvstore_clean(self, hostname: str) -> KvstoreAnswer:
        """Asked once per run, the first time clean_kvstore comes up; the answer
        applies to every search head started for the rest of the run."""

    def on_failure(self, step: int | None, scope: str, action: Action, action_state: ActionState) -> FailureAnswer: ...

    def confirm_proceed(self, pretest_ok: bool | None) -> bool:
        """pretest_ok: None for a dry run (no pretest), else whether every check was clean."""

    def choose_resume(self, run_id: str, updated_at: str) -> bool: ...

    def save_on_quit(self, run_id: str) -> bool:
        """After a stop: keep the progress for a later resume (True) or discard it."""


class SilentOperator:
    """Drops every event and refuses every question. The engine's default, for callers
    that only use RunEngine.execute_action (tests, SKY/tools/captain_switch) and never
    reach a question."""

    def event(self, event: Event) -> None:
        pass

    def _refuse(self, *_args, **_kwargs):
        raise RuntimeError("this run has no operator to ask - pass one to RunEngine")

    confirm_manual = confirm_kvstore_clean = on_failure = _refuse
    confirm_proceed = choose_resume = save_on_quit = _refuse


# ---------------------------------------------------------------------------
# Helpers shared by the front ends
# ---------------------------------------------------------------------------

_ANSI_ESC = re.compile(r'\x1b(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~]|\][^\x07]*\x07)')

FAILURE_ERROR_CHARS = 300
FAILURE_OUTPUT_LINES = 8


def failure_details(action_state: ActionState) -> tuple[str, tuple[str, ...]]:
    """(error, output_tail) as an operator should see a failure: the error cut at
    FAILURE_ERROR_CHARS, and the last FAILURE_OUTPUT_LINES non-blank lines of the
    command output, terminal escape codes stripped. A failure message that ends with
    the command to run (e.g. the SHC sync check's resync) relies on that tail."""
    error = action_state.error or "failed"
    if len(error) > FAILURE_ERROR_CHARS:
        error = error[:FAILURE_ERROR_CHARS] + "..."
    output = _ANSI_ESC.sub("", action_state.output or "").replace("\r", "")
    lines = [line for line in output.splitlines() if line.strip()]
    return error, tuple(lines[-FAILURE_OUTPUT_LINES:])
