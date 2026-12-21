"""The terminal front end: TerminalOperator (the console as an Operator - see
runner/operator.py) plus the console prompts the CLI needs before a run starts
(missing .env fields, the PAS login, which wave Excel).

The look is automatic mode's from 0.1: one line per action ("[host] stopping splunk ...
DONE"), dots pulsing while a single host runs, a "still running (Ns)" line every 30 s
when several hosts run at once, a cleared screen per step, and a red failure block with
the retry menu.

One console lock serializes all output and every prompt: while one host waits for an
answer, the other hosts keep running and only their output queues - expected, not a hang.

Input is never masked (operator's explicit preference, 2026-09-24): easier to verify
what was typed or pasted, and .env is not visible to anyone without shell access anyway.
"""
from __future__ import annotations

import os
import sys
import threading

from auto_patchinator.actions.sequences import ACTION_DESCRIPTIONS
from auto_patchinator.actions.types import Action, ActionKind
from auto_patchinator.config.paths import PLANS_DIR, discover_plans
from auto_patchinator.errors import UserFacingError
from auto_patchinator.executor import credentials as creds
from auto_patchinator.executor.credentials import Credentials
from auto_patchinator.runner.engine import action_label, scope_label
from auto_patchinator.runner.operator import (
    ActionFinished,
    ActionHeartbeat,
    ActionProgress,
    ActionStarted,
    CheckLine,
    CheckSection,
    Event,
    FailureAnswer,
    KvstoreAnswer,
    ManualAnswer,
    Message,
    StepStarted,
    failure_details,
)
from auto_patchinator.state.models import POST_GROUP_SCOPE, PRE_GROUP_SCOPE, ActionState
from auto_patchinator.term import bold, clear_screen, green, progress_line, red, yellow

_LABEL_WIDTH = 50  # pad "[scope] label" so the DONE/FAILED column lines up

_LEVEL_COLOR = {"success": green, "warning": yellow, "error": red}
_STATUS_COLOR = {"OK": green, "FAIL": red, "SKIP": yellow, "WARN": yellow}


def _ask(prompt: str, default: str = "") -> str:
    """input() that treats a closed stdin as `default` instead of crashing."""
    try:
        return input(prompt).strip()
    except EOFError:
        return default


class TerminalOperator:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._spinners: dict[tuple, object] = {}
        # (scope, action) -> whether its line was animated, kept between the failed
        # ActionFinished event and the on_failure question that follows it.
        self._failed: dict[tuple[str, str], bool] = {}
        self._section = CheckSection("")

    # ------------------------------------------------------------------
    # Events
    # ------------------------------------------------------------------

    def event(self, event: Event) -> None:
        handler = getattr(self, f"_on_{event.type}", None)
        if handler is not None:
            handler(event)

    def _on_message(self, e: Message) -> None:
        color = _LEVEL_COLOR.get(e.level)
        with self._lock:
            print(color(e.text) if color else e.text)

    def _on_step_started(self, e: StepStarted) -> None:
        with self._lock:
            clear_screen()
            print(bold(f"\n=== Step {e.step} - {e.verb.upper()} - {e.label} ==="))
            if e.next_preview:
                print(e.next_preview)

    @staticmethod
    def _prefix(scope: str, label: str) -> str:
        return f"[{scope_label(scope)}] {label}"

    def _on_action_started(self, e: ActionStarted) -> None:
        prefix = self._prefix(e.scope, e.label)
        if e.animate:
            spinner = progress_line(f"{prefix:<{_LABEL_WIDTH - 4}}")
            spinner.__enter__()
            self._spinners[(e.scope, e.index, e.action)] = spinner
        else:
            with self._lock:
                print(f"{prefix} ...")

    def _on_action_heartbeat(self, e: ActionHeartbeat) -> None:
        if e.animate:
            return  # the pulsing dots already show it is alive
        with self._lock:
            print(f"{self._prefix(e.scope, e.label)} still running ({e.elapsed}s)")

    def _on_action_progress(self, e: ActionProgress) -> None:
        with self._lock:
            print(f"    {e.message}" if e.ok else f"    {red(e.message)}")

    def _on_action_finished(self, e: ActionFinished) -> None:
        key = (e.scope, e.index, e.action)
        spinner = self._spinners.pop(key, None)
        if spinner is not None:
            spinner.__exit__(None, None, None)
        if e.via == "executed" and e.status == "failed":
            self._failed[(e.scope, e.action)] = spinner is not None  # on_failure prints the rest
            return
        if e.via == "executed":
            duration = f"  ({e.elapsed:.0f}s)" if e.elapsed >= 2 else ""
            done = green("DONE (dry-run)" if e.dry_run else "DONE")
            with self._lock:
                print(f"{done}{duration}" if spinner is not None else f"{self._prefix(e.scope, e.label)} {done}{duration}")
        elif e.via == "declined":
            with self._lock:
                print(yellow(f"{self._prefix(e.scope, e.label)} ... SKIPPED (declined for this run)"))

    def _on_check_section(self, e: CheckSection) -> None:
        self._section = e
        with self._lock:
            if e.sub:
                print(f"\n  -- {e.title} --")
            else:
                print(f"\n=== {e.title} ===")
            if e.note:
                print(f"  ({e.note})")

    def _on_check_line(self, e: CheckLine) -> None:
        width, label_width = self._section.scope_width, self._section.label_width
        color = _STATUS_COLOR.get(e.status, yellow)
        label = f"[{e.label:<{label_width}}]  " if e.label else ""
        with self._lock:
            print(f"  {e.scope:<{width}}  {label}{color(f'{e.status:<4}')}  {e.detail}")
            if e.raw:
                print(f"  --- raw output ---\n{e.raw}\n  --- end raw output ---")

    # ------------------------------------------------------------------
    # Questions
    # ------------------------------------------------------------------

    def confirm_manual(self, step: int | None, scope: str, action: Action) -> ManualAnswer:
        with self._lock:
            print(f"\n[{scope_label(scope)}] {action.name.replace('_', ' ')} - MANUAL STEP")
            if action.kind != ActionKind.MANUAL and action.command:
                # An automatable action forced manual on this host: what to run, as whom.
                ident = action.identity.value if action.identity else "-"
                print(f"    run as {ident}: {action.command}")
            for line in (action.note or "").splitlines():
                print(f"    {line}")
            why = ACTION_DESCRIPTIONS.get(action.name)
            if why:
                print(f"    why: {why}")
            answer = _ask(yellow("    press ENTER to confirm it is done (s=skip, q=quit) ... "), "q").lower()
            if answer == "q":
                return ManualAnswer.QUIT
            if answer == "s":
                print(yellow("    SKIPPED"))
                return ManualAnswer.SKIP
            print(green("    CONFIRMED"))
            return ManualAnswer.DONE

    def confirm_kvstore_clean(self, hostname: str) -> KvstoreAnswer:
        with self._lock:
            answer = _ask(yellow(
                f"\n[{hostname}] Also clean the KV store before starting? "
                "This applies to every search head started this run. [Y/n/q] "
            ), "q").lower()
        if answer == "q":
            return KvstoreAnswer.QUIT
        return KvstoreAnswer.KEEP if answer in ("n", "no") else KvstoreAnswer.CLEAN

    def on_failure(self, step: int | None, scope: str, action: Action, action_state: ActionState) -> FailureAnswer:
        animated = self._failed.pop((scope, action.name), False)
        error, tail = failure_details(action_state)
        choices = {"r": FailureAnswer.RETRY, "d": FailureAnswer.MARK_DONE, "s": FailureAnswer.SKIP, "q": FailureAnswer.QUIT}
        with self._lock:
            print(red("FAILED") if animated else f"{self._prefix(scope, action_label(action))} {red('FAILED')}")
            print(red(f"\n✖ FAILED: {scope} / {action.name} - {error}"))
            for line in tail:
                print(red(f"│  {line}"))
            while True:
                choice = _ask("Retry? [r] retry  [d] mark as done manually  [s] skip  [q] quit\n> ", "q").lower()
                if choice in choices:
                    return choices[choice]
                print("Please choose one of: r, d, s, q")

    def confirm_proceed(self, pretest_ok: bool | None) -> bool:
        with self._lock:
            if pretest_ok is False:
                print(red("\nOne or more pretest checks need attention - review the output above."))
            return _ask("\nProceed with this plan? [y/N] ").lower() == "y"

    def choose_resume(self, run_id: str, updated_at: str) -> bool:
        with self._lock:
            return _ask(f"Resume incomplete run {run_id} from {updated_at}? [y/N] ").lower() == "y"

    def save_on_quit(self, run_id: str) -> bool:
        with self._lock:
            return _ask("\nSave progress for later resume? [Y/n] ", "y").lower() not in ("n", "no")


# ---------------------------------------------------------------------------
# Before a run
# ---------------------------------------------------------------------------

def print_plan_summary(plan: list[dict]) -> None:
    """The resolved plan (app/wave.describe_plan), in execution order."""
    print(red("\n*** PRODUCTION ENVIRONMENT ***"))
    print("\nResolved plan (in execution order):\n")
    for step in plan:
        deps = step["external_dependencies"]
        deps_note = f"  [waits on external step(s) {', '.join(map(str, deps))}]" if deps else ""
        print(f"Step {step['step']} - {step['verb'].upper()} - {step['label']}{deps_note}")
        print(f"  groups: {step['groups']}  hosts: {step['hosts']}")
        for a in step["actions"]:
            if a["scope"] == PRE_GROUP_SCOPE:
                where = "group, before"
            elif a["scope"] == POST_GROUP_SCOPE:
                where = "group, after"
            else:
                where = f"{a['scope']}, {a['identity'] or '-'}"
            per_host = a["scope"] not in (PRE_GROUP_SCOPE, POST_GROUP_SCOPE)
            note = " [MANUAL ONLY on this host]" if per_host and a["forced_manual"] else ""
            print(f"    [{where}] {a['name']} ({a['kind']}){note}")
        print()


def prompt_text(name: str) -> str:
    hint = creds.FIELD_HINTS.get(name)
    default = creds.FIELD_DEFAULTS.get(name)
    suffix = f" [{default}]" if default else ""
    prefix = f" ({hint})" if hint else ""
    return f"  {name}{prefix}{suffix}: "


def prompt_missing_env_fields(env_path: str = ".env") -> None:
    """Asks once for every credential field missing from .env and saves the answers,
    so later runs don't ask again. Blank skips a field (or takes its default). Does
    nothing without a terminal to ask on (piped stdin, CI)."""
    missing = creds.missing_env_fields()
    if not missing or not sys.stdin.isatty():
        return
    print(f"\n.env is missing: {', '.join(missing)}")
    print("Enter them now - saved to .env so this isn't asked again (blank to skip one):")
    answers: dict[str, str] = {}
    for name in missing:
        value = _ask(prompt_text(name)) or creds.FIELD_DEFAULTS.get(name, "")
        if value:
            answers[name] = value
    if answers:
        creds.save_env_values(answers, env_path)
        print(f".env updated ({', '.join(answers)}).\n")


def prompt_credentials() -> Credentials:
    """The PAS login: from .env when both values are there, otherwise asked for."""
    from_env = creds.pas_credentials_from_env()
    if from_env is not None:
        print(f"Using credentials from environment (AP_USERNAME={from_env.username!r}).")
        return from_env
    username = os.environ.get("AP_USERNAME", "").strip() or _ask("Username: ")
    password = os.environ.get("AP_PASSWORD", "") or _ask("Password: ")
    return Credentials(username=username, password=password)


def choose_excel() -> str:
    """Pick the wave Excel when --excel was not given: a numbered list of what
    discover_plans() finds, or a typed path."""
    candidates = discover_plans()
    if not candidates:
        raw = _ask(
            f"No --excel given and no .xlsx files found in '{PLANS_DIR}/' or the current "
            "directory. Enter a path to the wave Excel: "
        )
        if not raw:
            raise UserFacingError("No Excel file provided.")
        return raw

    print(f"No --excel given. Found {len(candidates)} .xlsx file(s), most recent first:")
    for i, candidate in enumerate(candidates, start=1):
        print(f"  [{i}] {candidate}")
    raw = _ask("Pick a number, or type a path (blank to cancel): ")
    if not raw:
        raise UserFacingError("No Excel file selected.")
    if raw.isdigit() and 1 <= int(raw) <= len(candidates):
        return str(candidates[int(raw) - 1])
    return raw


def ask_healthcheck_group() -> str:
    print("\nWhich group do you want to check?")
    print("  [1] Search heads")
    print("  [2] Forwarders")
    print("  [3] Indexers")
    print("  [4] Full checkup (all groups)")
    choices = {"1": "search-heads", "2": "forwarders", "3": "indexers", "4": "full"}
    while True:
        raw = _ask("    > ", "4")
        if raw in choices:
            return choices[raw]
        print("Please choose 1, 2, 3, or 4.")
