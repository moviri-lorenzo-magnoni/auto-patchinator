from auto_patchinator.plan.action_mapping import ActionVerb
from auto_patchinator.plan.run_plan import RunStepPlan
from auto_patchinator.reports.report import generate_markdown_report
from auto_patchinator.state.models import ActionState, ActionStatus, RunState, StepState

PLAN = [
    RunStepPlan(
        excel_step=1,
        verb=ActionVerb.STOP,
        label="Stop Group 1",
        groups=(1,),
        hostnames=("sh01",),
        external_dependencies=(),
        pre_group_actions=(),
        per_host_actions={},
        post_group_actions=(),
    )
]


def _state(action_state: ActionState) -> RunState:
    step = StepState(
        excel_step=1, verb="stop", label="Stop Group 1",
        pre_group=[], per_host={"sh01": [action_state]}, post_group=[],
    )
    return RunState(
        run_id="run-1", excel_path="plan.xlsx", host_source="hosts.yaml",
        step_order=[1], steps={1: step},
        created_at="2026-10-27T23:00:00+00:00", updated_at="2026-10-27T23:10:05+00:00",
    )


def test_header_includes_created_and_updated_timestamps():
    action_state = ActionState(name="stop_splunk", status=ActionStatus.SUCCESS, updated_at="2026-10-27T23:10:05+00:00")
    report = generate_markdown_report(_state(action_state), PLAN)
    assert "- Created: 2026-10-27T23:00:00+00:00" in report
    assert "- Updated: 2026-10-27T23:10:05+00:00" in report


def test_action_without_history_is_a_single_line_leading_with_its_timestamp():
    action_state = ActionState(name="stop_splunk", status=ActionStatus.SUCCESS, updated_at="2026-10-27T23:10:05+00:00")
    report = generate_markdown_report(_state(action_state), PLAN)
    assert "- 2026-10-27T23:10:05 [sh01] stop_splunk: success" in report
    assert "attempt" not in report


def test_timestamp_is_truncated_to_whole_seconds_dropping_micros_and_offset():
    """Only the per-action line is truncated - the header's Created/Updated
    (RunState-level, unrelated to this feature) keep their full timestamp."""
    action_state = ActionState(
        name="stop_splunk", status=ActionStatus.SUCCESS, updated_at="2026-10-27T23:10:05.123456+00:00",
    )
    report = generate_markdown_report(_state(action_state), PLAN)
    action_line = next(line for line in report.splitlines() if "stop_splunk" in line)
    assert action_line == "- 2026-10-27T23:10:05 [sh01] stop_splunk: success"


def test_action_with_failed_attempts_lists_each_attempt_then_the_final_outcome():
    action_state = ActionState(
        name="stop_splunk", status=ActionStatus.SUCCESS, updated_at="2026-10-27T23:10:05+00:00",
        history=[
            {"status": "failed", "output": None, "error": "exit code 1", "at": "2026-10-27T23:08:40+00:00"},
            {"status": "failed", "output": None, "error": "connection reset", "at": "2026-10-27T23:09:10+00:00"},
        ],
    )
    report = generate_markdown_report(_state(action_state), PLAN)
    assert "- [sh01] stop_splunk:" in report
    assert "2026-10-27T23:08:40 attempt 1: failed - exit code 1" in report
    assert "2026-10-27T23:09:10 attempt 2: failed - connection reset" in report
    assert "2026-10-27T23:10:05 final: success" in report


def test_stale_error_is_ignored_on_a_success_action():
    """A mark-done-after-failure override can leave action.error set to the
    superseded failure's error even though status is SUCCESS - the report must
    not render it, or the line reads as self-contradictory ("success - timed
    out..."). Found 2026-10-28 while backfilling a real run's history."""
    action_state = ActionState(
        name="stop_splunk", status=ActionStatus.SUCCESS, error="exit code 1",
        updated_at="2026-10-27T23:10:05+00:00",
        history=[{"status": "failed", "output": None, "error": "exit code 1", "at": "2026-10-27T23:08:40+00:00"}],
    )
    report = generate_markdown_report(_state(action_state), PLAN)
    assert "2026-10-27T23:10:05 final: success" in report
    assert "final: success - exit code 1" not in report


def test_final_error_still_rendered_when_the_last_attempt_also_failed():
    action_state = ActionState(
        name="stop_splunk", status=ActionStatus.FAILED, error="exit code 1",
        updated_at="2026-10-27T23:11:00+00:00",
        history=[{"status": "failed", "output": None, "error": "exit code 1", "at": "2026-10-27T23:08:40+00:00"}],
    )
    report = generate_markdown_report(_state(action_state), PLAN)
    assert "2026-10-27T23:11:00 final: failed - exit code 1" in report
