"""Persists RunState to disk and detects an incomplete run to resume on startup."""
from __future__ import annotations

import json
from pathlib import Path

from auto_patchinator.plan.run_plan import RunStepPlan
from auto_patchinator.state.models import ActionState, RunState, StepState


def build_initial_state(
    run_id: str,
    excel_path: str | Path,
    host_source: str,
    run_plan: list[RunStepPlan],
    dry_run: bool | None = None,
) -> RunState:
    steps: dict[int, StepState] = {}
    order: list[int] = []
    for step_plan in run_plan:
        order.append(step_plan.excel_step)
        steps[step_plan.excel_step] = StepState(
            excel_step=step_plan.excel_step,
            verb=step_plan.verb.value,
            label=step_plan.label,
            pre_group=[ActionState(name=a.name) for a in step_plan.pre_group_actions],
            per_host={
                hostname: [ActionState(name=a.name) for a in actions]
                for hostname, actions in step_plan.per_host_actions.items()
            },
            post_group=[ActionState(name=a.name) for a in step_plan.post_group_actions],
        )
    return RunState(
        run_id=run_id,
        excel_path=str(excel_path),
        host_source=host_source,
        step_order=order,
        steps=steps,
        dry_run=dry_run,
    )


def run_state_path(directory: str | Path, run_id: str) -> Path:
    return Path(directory) / f"run-{run_id}.json"


def save(state: RunState, directory: str | Path) -> Path:
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    state.touch()
    path = run_state_path(directory, state.run_id)
    path.write_text(json.dumps(state.to_dict(), indent=2))
    return path


def load(path: str | Path) -> RunState:
    return RunState.from_dict(json.loads(Path(path).read_text()))


def delete_run(run_id: str, directory: str | Path) -> None:
    path = run_state_path(directory, run_id)
    path.unlink(missing_ok=True)


def prune_other_states(directory: str | Path, keep_run_id: str) -> list[Path]:
    """Delete every run-*.json in directory except keep_run_id's.

    Only one run's state is kept on disk at a time - stale state from prior completed
    or abandoned runs is removed once a run is active. Returns what was deleted.
    """
    directory = Path(directory)
    if not directory.exists():
        return []
    keep_path = run_state_path(directory, keep_run_id)
    deleted = []
    for path in directory.glob("run-*.json"):
        if path != keep_path:
            try:
                path.unlink()
                deleted.append(path)
            except OSError:
                pass
    return deleted


def find_incomplete_run(directory: str | Path) -> Path | None:
    directory = Path(directory)
    if not directory.exists():
        return None
    candidates = sorted(directory.glob("run-*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    for path in candidates:
        if not load(path).is_complete():
            return path
    return None


def state_matches_plan(state: RunState, run_plan: list[RunStepPlan]) -> bool:
    """Whether a saved run has exactly this plan's shape: same steps in the same order,
    and the same action names in every scope. State is index-based, so resuming a run
    saved for another wave - or by a tool version that injects a different set of
    actions - would mark the wrong actions done."""
    if state.step_order != [p.excel_step for p in run_plan]:
        return False
    for step_plan in run_plan:
        step_state = state.steps.get(step_plan.excel_step)
        if step_state is None:
            return False
        if [a.name for a in step_plan.pre_group_actions] != [a.name for a in step_state.pre_group]:
            return False
        if [a.name for a in step_plan.post_group_actions] != [a.name for a in step_state.post_group]:
            return False
        if set(step_plan.per_host_actions) != set(step_state.per_host):
            return False
        for hostname, actions in step_plan.per_host_actions.items():
            if [a.name for a in actions] != [a.name for a in step_state.per_host[hostname]]:
                return False
    return True
