"""Human-readable per-run report, generated from the same RunState used for resume."""
from __future__ import annotations

from pathlib import Path

from auto_patchinator.plan.run_plan import RunStepPlan
from auto_patchinator.state.models import ActionStatus, RunState


def _step_status_label(step_state) -> str:
    if step_state.has_failure():
        return "FAILED"
    if step_state.is_complete():
        return "DONE"
    return "INCOMPLETE"


def _format_timestamp(value: str) -> str:
    """Truncate an ISO-8601 updated_at/history "at" value to date+time-to-the-
    second - drops microseconds and the UTC offset, e.g. "2026-10-27T22:07:37"."""
    return value[:19]


def _format_action_lines(scope: str, action) -> list[str]:
    """One line per action in the common case (no failed attempts); when a retry
    or an operator override (mark-done/skip) superseded one or more failed
    attempts, break out an 'attempt N' line per entry in action.history (each
    archived right before it would otherwise have been silently overwritten -
    see ActionState.archive_if_failed) plus a 'final' line, so the report shows
    the full struggle, not just the eventual outcome. Every line leads with the
    real wall-clock timestamp of that event (action.updated_at / each history
    entry's "at"), right before the host it ran on. action.error is ignored on
    a SUCCESS action - an operator override (mark-done-after-failure) can leave
    it set to the superseded failure's error even though the outcome is
    success, which read as self-contradictory ("success - timed out...")."""
    final_detail = f" - {action.error}" if action.error and action.status != ActionStatus.SUCCESS else ""
    final_timestamp = _format_timestamp(action.updated_at)
    final_line = f"- {final_timestamp} [{scope}] {action.name}: {action.status.value}{final_detail}"
    if not action.history:
        return [final_line]
    lines = [f"- [{scope}] {action.name}:"]
    for number, attempt in enumerate(action.history, start=1):
        attempt_error = f" - {attempt.get('error')}" if attempt.get("error") else ""
        attempt_timestamp = _format_timestamp(attempt.get("at", ""))
        lines.append(
            f"    {attempt_timestamp} attempt {number}: {attempt.get('status')}{attempt_error}"
        )
    lines.append(f"    {final_timestamp} final: {action.status.value}{final_detail}")
    return lines


def generate_markdown_report(state: RunState, run_plan: list[RunStepPlan]) -> str:
    plans = {p.excel_step: p for p in run_plan}
    lines = [
        f"# Run report: {state.run_id}",
        f"- Excel: {state.excel_path}",
        f"- Host source: {state.host_source}",
        f"- Created: {state.created_at}",
        f"- Updated: {state.updated_at}",
        "",
    ]
    for excel_step in state.step_order:
        step_state = state.steps[excel_step]
        plan = plans[excel_step]
        lines.append(
            f"## Step {excel_step} - {step_state.verb.upper()} - {step_state.label} "
            f"[{_step_status_label(step_state)}]"
        )
        lines.append(f"hosts: {', '.join(plan.hostnames) or '(none)'}")
        for scope, action in step_state.all_action_states():
            lines.extend(_format_action_lines(scope, action))
        lines.append("")
    return "\n".join(lines)


def write_report(state: RunState, run_plan: list[RunStepPlan], directory: str | Path) -> Path:
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"report-{state.run_id}.md"
    path.write_text(generate_markdown_report(state, run_plan))
    return path
