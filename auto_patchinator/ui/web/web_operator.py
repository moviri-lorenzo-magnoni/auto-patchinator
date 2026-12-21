"""The browser GUI as an Operator (see runner/operator.py).

Events go into an EventLog: a numbered, in-memory list that the page reads over SSE
(server.py's /api/events). Because every event keeps its number, a page that reloads
or reconnects asks for "everything after N" and rebuilds its view without losing
anything.

A question becomes a pending entry plus a `question` event; the engine thread that
asked blocks until the page answers it (POST /api/questions/{id}), which wakes it
and logs a `question_answered` event. Several hosts can wait on a question at the
same time: each is its own card in the page, unlike the terminal's single prompt.

A stop (the page's Stop button) answers every open run question with its safe
choice: quit for a manual step, a failure or the KV store question, "abort" for
proceed, "resume" for the resume question (the saved progress is kept). Questions the
engine asks after that get the same answer at once, except "save the progress?",
which is still asked. Closing the server answers that one too (save).
"""
from __future__ import annotations

import itertools
import threading
from dataclasses import dataclass, field
from datetime import datetime

from auto_patchinator.actions.sequences import ACTION_DESCRIPTIONS
from auto_patchinator.actions.types import Action, ActionKind
from auto_patchinator.runner.engine import action_label, scope_label
from auto_patchinator.runner.operator import (
    Event,
    FailureAnswer,
    KvstoreAnswer,
    ManualAnswer,
    Message,
    failure_details,
)
from auto_patchinator.state.models import ActionState

# Plenty for the longest wave (a heartbeat per running action every 30 s); the oldest
# events go first if a process ever gets there.
MAX_EVENTS = 100_000


class EventLog:
    """Thread-safe, numbered events. Numbers start at 1 and never repeat."""

    def __init__(self, max_events: int = MAX_EVENTS) -> None:
        self._lock = threading.Lock()
        self._events: list[tuple[int, dict]] = []
        self._next_id = 1
        self._max = max_events

    def append(self, payload: dict) -> int:
        with self._lock:
            event_id = self._next_id
            self._next_id += 1
            self._events.append((event_id, payload))
            if len(self._events) > self._max:
                del self._events[: len(self._events) - self._max]
            return event_id

    def since(self, after: int) -> list[tuple[int, dict]]:
        """Every kept event numbered above `after`, oldest first."""
        with self._lock:
            if not self._events:
                return []
            start = max(0, after + 1 - self._events[0][0])
            return self._events[start:]

    @property
    def last_id(self) -> int:
        with self._lock:
            return self._next_id - 1

    def clear(self) -> int:
        """Forget every event (a new activity starts); returns the next event's number."""
        with self._lock:
            self._events.clear()
            return self._next_id


@dataclass
class _Question:
    id: int
    kind: str
    choices: tuple[str, ...]
    safe_answer: str
    payload: dict
    answered: threading.Event = field(default_factory=threading.Event)
    answer: str | None = None
    auto: bool = False

    def to_dict(self) -> dict:
        return {"type": "question", "id": self.id, "kind": self.kind, "choices": list(self.choices), **self.payload}


# Questions a stop answers with their safe choice. save_on_quit is not among them:
# after a stop the operator still decides whether to keep the progress.
_STOP_ANSWERS = {"manual", "kvstore", "failure", "proceed", "resume"}


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


class WebOperator:
    def __init__(self, log: EventLog, ask_proceed_for_dry_run: bool = False) -> None:
        self._log = log
        self._lock = threading.Lock()
        self._ids = itertools.count(1)
        self._pending: dict[int, _Question] = {}
        self._stopped = False
        self._closing = False
        # The page shows the resolved plan and the operator clicks Start: for a dry run
        # that already is the confirmation. A LIVE run is still asked after its pretest.
        self._ask_proceed_for_dry_run = ask_proceed_for_dry_run

    # ------------------------------------------------------------------
    # Events
    # ------------------------------------------------------------------

    def event(self, event: Event) -> None:
        self._log.append({**event.to_dict(), "ts": _now()})

    # ------------------------------------------------------------------
    # Questions (called from engine threads; each blocks until answered)
    # ------------------------------------------------------------------

    def confirm_manual(self, step: int | None, scope: str, action: Action) -> ManualAnswer:
        forced = action.kind != ActionKind.MANUAL
        payload = {
            "step": step,
            "scope": scope,
            "scope_label": scope_label(scope),
            "action": action.name,
            "label": action_label(action),
            "forced": forced,
            "identity": action.identity.value if action.identity else None,
            "command": action.command if forced else None,
            "note": action.note or "",
            "why": ACTION_DESCRIPTIONS.get(action.name),
        }
        return ManualAnswer(self._ask("manual", payload, ("done", "skip", "quit"), "quit"))

    def confirm_kvstore_clean(self, hostname: str) -> KvstoreAnswer:
        payload = {"scope": hostname, "scope_label": hostname}
        return KvstoreAnswer(self._ask("kvstore", payload, ("clean", "keep", "quit"), "quit"))

    def on_failure(self, step: int | None, scope: str, action: Action, action_state: ActionState) -> FailureAnswer:
        error, tail = failure_details(action_state)
        payload = {
            "step": step,
            "scope": scope,
            "scope_label": scope_label(scope),
            "action": action.name,
            "label": action_label(action),
            "error": error,
            "output_tail": list(tail),
        }
        return FailureAnswer(self._ask("failure", payload, ("retry", "mark_done", "skip", "quit"), "quit"))

    def confirm_proceed(self, pretest_ok: bool | None) -> bool:
        if pretest_ok is None and not self._ask_proceed_for_dry_run:
            self.event(Message("Dry run: the plan was confirmed when the run was started."))
            return True
        return self._ask("proceed", {"pretest_ok": pretest_ok}, ("proceed", "abort"), "abort") == "proceed"

    def choose_resume(self, run_id: str, updated_at: str) -> bool:
        payload = {"run_id": run_id, "updated_at": updated_at}
        return self._ask("resume", payload, ("resume", "fresh"), "resume") == "resume"

    def save_on_quit(self, run_id: str) -> bool:
        return self._ask("save_on_quit", {"run_id": run_id}, ("save", "discard"), "save") == "save"

    # ------------------------------------------------------------------
    # The page's side
    # ------------------------------------------------------------------

    def answer(self, question_id: int, answer: str) -> None:
        """Raises KeyError for a question that is not open, ValueError for an answer
        that is not one of its choices."""
        with self._lock:
            question = self._pending.get(question_id)
            if question is None or question.answered.is_set():
                raise KeyError(question_id)
            if answer not in question.choices:
                raise ValueError(f"answer must be one of {', '.join(question.choices)}")
            question.answer = answer
            question.answered.set()

    def pending(self) -> list[dict]:
        with self._lock:
            return [q.to_dict() for q in self._pending.values() if not q.answered.is_set()]

    def stop(self) -> None:
        """The operator pressed Stop: answer the open run questions with their safe choice."""
        with self._lock:
            self._stopped = True
            self._answer_all_safely(_STOP_ANSWERS)

    def close(self) -> None:
        """The server is shutting down: answer everything, save_on_quit included (save)."""
        with self._lock:
            self._stopped = self._closing = True
            self._answer_all_safely(None)

    def _answer_all_safely(self, kinds: set[str] | None) -> None:
        for question in self._pending.values():
            if not question.answered.is_set() and (kinds is None or question.kind in kinds):
                question.answer, question.auto = question.safe_answer, True
                question.answered.set()

    def _ask(self, kind: str, payload: dict, choices: tuple[str, ...], safe_answer: str) -> str:
        with self._lock:
            question = _Question(next(self._ids), kind, choices, safe_answer, payload)
            if self._closing or (self._stopped and kind in _STOP_ANSWERS):
                question.answer, question.auto = safe_answer, True
                question.answered.set()
            else:
                # Logged before it is listed as pending: a page never sees an open
                # question (GET /api/state) that its event stream has not delivered.
                self._log.append({**question.to_dict(), "ts": _now()})
                self._pending[question.id] = question
        question.answered.wait()
        with self._lock:
            self._pending.pop(question.id, None)
        self._log.append({
            "type": "question_answered", "id": question.id, "kind": kind,
            "answer": question.answer, "auto": question.auto, "ts": _now(),
        })
        return question.answer
