"""RunSession: the one run flow the terminal and the GUI share (dry runs only - no SSH)."""
from pathlib import Path

import pytest

from auto_patchinator.app.session import RunOptions, RunSession, run_state_dir
from auto_patchinator.app.wave import prepare_wave
from auto_patchinator.runner.operator import ManualAnswer, Message, RunFinished
from auto_patchinator.state import store
from auto_patchinator.state.models import ActionStatus
from tests.conftest import FakeOperator


def _options(tmp_path: Path, **kwargs) -> RunOptions:
    return RunOptions(
        dry_run=True,
        state_dir=str(tmp_path / "state"),
        reports_dir=str(tmp_path / "reports"),
        logs_dir=str(tmp_path / "logs"),
        **kwargs,
    )


def _dry_dir(tmp_path: Path) -> Path:
    """Where the dry runs of these tests keep their progress."""
    return tmp_path / "state" / "dry-run"


def _prep(plan_xlsx, inventory):
    return prepare_wave(str(plan_xlsx), inventory, ["AOM Sky CSO"], streamsets_pipelines=())


def test_declining_the_plan_does_nothing(tmp_path, plan_xlsx, inventory):
    operator = FakeOperator(proceed=False)
    result = RunSession(_prep(plan_xlsx, inventory), _options(tmp_path), operator).run()

    assert result.outcome == "aborted"
    assert operator.asked == [("proceed", None)]  # dry run: no pretest, so None
    assert not (tmp_path / "state").exists() and not (tmp_path / "reports").exists()
    assert operator.of(RunFinished)[-1].outcome == "aborted"


def test_a_dry_run_completes_and_writes_the_report(tmp_path, plan_xlsx, inventory):
    operator = FakeOperator()
    result = RunSession(_prep(plan_xlsx, inventory), _options(tmp_path), operator).run()

    assert result.outcome == "complete"
    assert Path(result.report_path).is_file()
    state = store.load(store.run_state_path(_dry_dir(tmp_path), result.run_id))
    assert state.is_complete()
    assert any(m.text == "All steps complete." for m in operator.of(Message))
    finished = operator.of(RunFinished)[-1]
    assert (finished.outcome, finished.run_id) == ("complete", result.run_id)


def test_a_live_run_without_pas_credentials_is_refused(tmp_path, plan_xlsx, inventory):
    with pytest.raises(ValueError, match="PAS credentials"):
        RunSession(_prep(plan_xlsx, inventory), RunOptions(dry_run=False), FakeOperator())


def test_an_incomplete_run_of_the_same_plan_is_offered_and_resumed(tmp_path, plan_xlsx, inventory):
    prep = _prep(plan_xlsx, inventory)
    first = RunSession(prep, _options(tmp_path), FakeOperator(manual=[ManualAnswer.QUIT])).run()
    assert first.outcome == "stopped"

    operator = FakeOperator(resume=True)
    second = RunSession(prep, _options(tmp_path), operator).run()

    assert ("resume", first.run_id) in operator.asked
    assert second.run_id == first.run_id and second.outcome == "complete"


def test_a_saved_run_that_does_not_match_the_plan_is_never_offered(tmp_path, plan_xlsx, inventory):
    prep = _prep(plan_xlsx, inventory)
    stale = store.build_initial_state("old-wave", "old.xlsx", "s", prep.run_plan)
    stale.steps[stale.step_order[0]].post_group[0].name = "an_action_this_version_no_longer_has"
    store.save(stale, _dry_dir(tmp_path))

    operator = FakeOperator(resume=True)
    result = RunSession(prep, _options(tmp_path), operator).run()

    assert not any(q[0] == "resume" for q in operator.asked)
    assert any("does not match this plan" in m.text for m in operator.of(Message))
    assert result.run_id != "old-wave" and result.outcome == "complete"
    assert not store.run_state_path(_dry_dir(tmp_path), "old-wave").exists()


def test_stop_then_discard_deletes_the_state_but_still_writes_the_report(tmp_path, plan_xlsx, inventory):
    operator = FakeOperator(manual=[ManualAnswer.QUIT], save=False)
    result = RunSession(_prep(plan_xlsx, inventory), _options(tmp_path), operator).run()

    assert result.outcome == "stopped"
    assert ("save_on_quit", result.run_id) in operator.asked
    assert not store.run_state_path(_dry_dir(tmp_path), result.run_id).exists()
    assert Path(result.report_path).is_file()


def test_stop_before_the_run_starts_cancels_it(tmp_path, plan_xlsx, inventory):
    operator = FakeOperator()
    session = RunSession(_prep(plan_xlsx, inventory), _options(tmp_path), operator)
    session.request_stop()
    assert session.run().outcome == "aborted"


def test_state_matches_plan(plan_xlsx, inventory):
    prep = _prep(plan_xlsx, inventory)
    state = store.build_initial_state("r", "p.xlsx", "s", prep.run_plan)
    assert store.state_matches_plan(state, prep.run_plan)
    assert not store.state_matches_plan(state, prep.run_plan[:1])
    state.steps[state.step_order[-1]].per_host.popitem()
    assert not store.state_matches_plan(state, prep.run_plan)


def test_skipped_and_done_count_as_complete_for_resume(tmp_path, plan_xlsx, inventory):
    """find_incomplete_run must not offer a run whose every action is done or skipped."""
    prep = _prep(plan_xlsx, inventory)
    state = store.build_initial_state("r", "p.xlsx", "s", prep.run_plan)
    for step in state.steps.values():
        for _, action_state in step.all_action_states():
            action_state.status = ActionStatus.SKIPPED
    store.save(state, tmp_path)
    assert store.find_incomplete_run(tmp_path) is None


def test_run_started_says_whether_the_run_resumed_and_what_it_already_did(tmp_path, plan_xlsx, inventory):
    from auto_patchinator.runner.operator import RunStarted

    options = _options(tmp_path)
    first = FakeOperator(manual=[ManualAnswer.QUIT])  # stop at the first manual step
    RunSession(_prep(plan_xlsx, inventory), options, first).run()
    fresh = first.of(RunStarted)[0]
    assert fresh.resumed is False and fresh.dry_run is True and fresh.finished == ()

    second = FakeOperator(resume=True)
    RunSession(_prep(plan_xlsx, inventory), options, second).run()
    resumed = second.of(RunStarted)[0]
    assert resumed.resumed is True and resumed.run_id == fresh.run_id


def test_a_dry_run_keeps_its_progress_apart_from_the_live_runs(tmp_path, plan_xlsx, inventory):
    assert run_state_dir("state", True) == str(Path("state") / "dry-run")
    assert run_state_dir("state", False) == "state"

    stopped = RunSession(_prep(plan_xlsx, inventory), _options(tmp_path), FakeOperator(manual=[ManualAnswer.QUIT])).run()

    saved = store.load(store.run_state_path(_dry_dir(tmp_path), stopped.run_id))
    assert saved.dry_run is True
    assert store.find_incomplete_run(tmp_path / "state") is None, "a LIVE start must not find a dry run's progress"


def test_a_run_saved_in_the_other_mode_is_never_resumed(tmp_path, plan_xlsx, inventory):
    """Resuming a dry run's progress as LIVE would skip every action the dry run marked done."""
    prep = _prep(plan_xlsx, inventory)
    live = store.build_initial_state("live-wave", "p.xlsx", "s", prep.run_plan, dry_run=False)
    store.save(live, _dry_dir(tmp_path))  # misplaced on purpose: the recorded mode is what decides

    operator = FakeOperator(resume=True)
    result = RunSession(prep, _options(tmp_path), operator).run()

    assert not any(q[0] == "resume" for q in operator.asked)
    assert any("was a LIVE run" in m.text for m in operator.of(Message))
    assert result.run_id != "live-wave" and result.outcome == "complete"
    assert not store.run_state_path(_dry_dir(tmp_path), "live-wave").exists()


def test_the_mode_survives_a_save_and_old_files_load_without_one(tmp_path, plan_xlsx, inventory):
    import json

    prep = _prep(plan_xlsx, inventory)
    state = store.build_initial_state("r", "p.xlsx", "s", prep.run_plan, dry_run=True)
    store.save(state, tmp_path)
    path = store.run_state_path(tmp_path, "r")
    assert store.load(path).dry_run is True

    data = json.loads(path.read_text())
    del data["dry_run"]  # a file saved by 0.1
    path.write_text(json.dumps(data))
    assert store.load(path).dry_run is None
