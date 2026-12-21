"""WebOperator and EventLog (ui/web/web_operator.py): questions answered from another
thread, the safe answers of a stop and of a server shutdown, the numbered log."""
from __future__ import annotations

import threading
import time

import pytest

from auto_patchinator.actions.types import Action, ActionKind, Identity
from auto_patchinator.runner.operator import FailureAnswer, ManualAnswer, Message
from auto_patchinator.state.models import ActionState
from auto_patchinator.ui.web.web_operator import EventLog, WebOperator

MANUAL = Action(name="send_mail", kind=ActionKind.MANUAL, note="Mail the team.")


def _ask_in_thread(fn, *args):
    box = {}
    thread = threading.Thread(target=lambda: box.setdefault("answer", fn(*args)), daemon=True)
    thread.start()
    return thread, box


def _wait_pending(operator, count=1, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        pending = operator.pending()
        if len(pending) >= count:
            return pending
        time.sleep(0.005)
    raise AssertionError("no question became pending")


def test_event_log_numbers_and_replays():
    log = EventLog(max_events=3)
    for n in range(5):
        log.append({"n": n})
    assert log.last_id == 5
    assert [i for i, _ in log.since(0)] == [3, 4, 5]  # the oldest beyond max_events are gone
    assert [e["n"] for _, e in log.since(4)] == [4]
    assert log.clear() == 6 and log.since(0) == []
    assert log.append({"n": 5}) == 6


def test_a_question_waits_for_its_answer_and_is_logged_both_ways():
    log = EventLog()
    operator = WebOperator(log)
    thread, box = _ask_in_thread(operator.confirm_manual, 3, "__post_group__", MANUAL)
    question = _wait_pending(operator)[0]
    assert question["kind"] == "manual" and question["note"] == "Mail the team."
    assert question["scope_label"] == "group" and question["choices"] == ["done", "skip", "quit"]

    with pytest.raises(ValueError):
        operator.answer(question["id"], "retry")
    with pytest.raises(KeyError):
        operator.answer(999, "done")
    operator.answer(question["id"], "skip")
    thread.join(5)
    assert box["answer"] is ManualAnswer.SKIP
    assert operator.pending() == []
    types = [e["type"] for _, e in log.since(0)]
    assert types == ["question", "question_answered"]


def test_several_hosts_can_wait_at_once():
    operator = WebOperator(EventLog())
    state = ActionState(name="stop_splunk", error="boom", output="line 1\nline 2\n")
    action = Action(name="stop_splunk", kind=ActionKind.PLAIN, command="true", identity=Identity.SPLUNK)
    t1, b1 = _ask_in_thread(operator.on_failure, 2, "host1", action, state)
    t2, b2 = _ask_in_thread(operator.on_failure, 2, "host2", action, state)
    pending = _wait_pending(operator, 2)
    assert sorted(q["scope"] for q in pending) == ["host1", "host2"]
    assert pending[0]["output_tail"] == ["line 1", "line 2"]
    by_host = {q["scope"]: q["id"] for q in pending}
    operator.answer(by_host["host2"], "retry")
    operator.answer(by_host["host1"], "mark_done")
    t1.join(5), t2.join(5)
    assert b1["answer"] is FailureAnswer.MARK_DONE and b2["answer"] is FailureAnswer.RETRY


def test_stop_answers_run_questions_safely_but_still_asks_about_the_progress():
    log = EventLog()
    operator = WebOperator(log)
    thread, box = _ask_in_thread(operator.confirm_manual, 1, "__pre_group__", MANUAL)
    _wait_pending(operator)
    operator.stop()
    thread.join(5)
    assert box["answer"] is ManualAnswer.QUIT
    # asked after the stop: answered at once, without a card
    assert operator.confirm_kvstore_clean("sh01").value == "quit"
    assert operator.choose_resume("run-1", "now") is True  # keep the saved run, never discard it
    # but keeping the progress stays the operator's call
    thread, box = _ask_in_thread(operator.save_on_quit, "run-1")
    question = _wait_pending(operator)[0]
    assert question["kind"] == "save_on_quit"
    operator.answer(question["id"], "discard")
    thread.join(5)
    assert box["answer"] is False
    answered = [e for _, e in log.since(0) if e["type"] == "question_answered"]
    assert [e["auto"] for e in answered] == [True, True, True, False]


def test_close_answers_everything_and_keeps_the_progress():
    operator = WebOperator(EventLog())
    thread, box = _ask_in_thread(operator.save_on_quit, "run-1")
    _wait_pending(operator)
    operator.close()
    thread.join(5)
    assert box["answer"] is True
    assert operator.confirm_proceed(True) is False


def test_a_dry_run_is_confirmed_by_its_start_but_a_live_run_asks_after_the_pretest():
    log = EventLog()
    operator = WebOperator(log)
    assert operator.confirm_proceed(None) is True
    assert log.since(0)[0][1]["type"] == Message.type
    thread, box = _ask_in_thread(operator.confirm_proceed, False)
    question = _wait_pending(operator)[0]
    assert question["kind"] == "proceed" and question["pretest_ok"] is False
    operator.answer(question["id"], "proceed")
    thread.join(5)
    assert box["answer"] is True
