"""Wave Excel -> resolved run plan, shared by the terminal and the GUI.

prepare_wave() runs the whole plan pipeline (plan sheet -> team rows -> dependency
order -> host groups from the 'List Host NO IT' sheet -> per-node action sequences) and
returns warnings instead of printing them. describe_plan() turns the result into plain
data (JSON-able) that each front end renders its own way.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from auto_patchinator.actions.sequences import ACTION_DESCRIPTIONS, NodeRole
from auto_patchinator.actions.types import ActionKind
from auto_patchinator.config.inventory import Inventory
from auto_patchinator.config.streamsets_pipelines import load_streamsets_pipelines
from auto_patchinator.errors import UserFacingError
from auto_patchinator.plan.action_mapping import map_team_steps
from auto_patchinator.plan.dependency import resolve_order
from auto_patchinator.plan.excel_parser import load_plan_sheet
from auto_patchinator.plan.run_plan import RunStepPlan, build_run_plan
from auto_patchinator.plan.wave_mapping import HOST_SHEET_NAME, load_wave_mapping_from_excel
from auto_patchinator.runner.engine import action_label, is_forced_manual
from auto_patchinator.state.models import POST_GROUP_SCOPE, PRE_GROUP_SCOPE

# The wave's author does not use one consistent Gruppo_referente label month to month.
DEFAULT_TEAM_FILTERS = ["AOM Sky CSO", "AOM Splunk Broadband", "Splunk Broadband"]

_FORMAT_HELP = (
    "The wave Excel must follow the expected format for this tool to understand it: a "
    "'Plan' sheet with the step rows, and a host->group sheet named 'List Host NO IT' "
    "(small naming variations, e.g. incidental whitespace or a 'NO IT' substring, are "
    "tolerated automatically - but an ambiguous or missing sheet is never guessed at). "
    "Fix the workbook and try again."
)


class WaveError(UserFacingError):
    """The wave Excel is missing or does not match the expected format."""


@dataclass
class WavePrep:
    excel: str
    inventory: Inventory
    team_filter: list[str]
    run_plan: list[RunStepPlan]
    warnings: list[str] = field(default_factory=list)


def prepare_wave(
    excel: str,
    inventory: Inventory,
    team_filter: list[str] | None = None,
    streamsets_pipelines: tuple[tuple[str, str], ...] | None = None,
) -> WavePrep:
    team_filter = list(team_filter or DEFAULT_TEAM_FILTERS)
    if not Path(excel).is_file():
        raise WaveError(f"Wave Excel not found: {excel}")
    try:
        raw_steps = load_plan_sheet(excel)
    except ValueError as exc:
        raise WaveError(f"{exc}\n\n{_FORMAT_HELP}") from None

    warnings: list[str] = []
    mapped, unmapped = map_team_steps(raw_steps, team_filter)
    if not mapped:
        labels = sorted({r.gruppo_referente for r in raw_steps if r.gruppo_referente})
        warnings.append(
            f"no rows matched team filter {team_filter} - the resolved plan will be empty. "
            f"Gruppo_referente values found in this sheet: {labels}"
        )
    if unmapped:
        rows = "\n".join(f"  step {row.step}: {row.nome!r}" for row in unmapped)
        warnings.append(
            f"{len(unmapped)} row(s) matched the team filter but could not be parsed into a "
            f"stop/start + group action - review manually:\n{rows}"
        )

    try:
        wave_mapping = load_wave_mapping_from_excel(excel, inventory)
    except ValueError as exc:
        raise WaveError(f"{exc}\n\n{_FORMAT_HELP}") from None
    if not wave_mapping:
        warnings.append(
            f"no hosts found in the '{HOST_SHEET_NAME}' sheet that match the inventory - check "
            "that the Excel host sheet and hosts.yaml are consistent."
        )

    pipelines = load_streamsets_pipelines() if streamsets_pipelines is None else streamsets_pipelines
    run_plan = build_run_plan(resolve_order(mapped), wave_mapping, inventory, pipelines)
    return WavePrep(excel=excel, inventory=inventory, team_filter=team_filter, run_plan=run_plan, warnings=warnings)


# Short names for a step's hosts in the GUI, e.g. "MI SHs (5)" or "RM DP".
_SITE_SHORT = {"milano": "MI", "roma": "RM"}
_ROLE_SHORT = {
    NodeRole.SEARCH_HEAD_STRETCHED: ("SH", "SHs"),
    NodeRole.SEARCH_HEAD_SIMPLE: ("MSO SH", "MSO SHs"),
    NodeRole.INDEXER: ("IX", "IXs"),
    NodeRole.DEPLOYER: ("DP", "DPs"),
    NodeRole.FORWARDER: ("FW", "FWs"),
}


def host_categories(hostnames, inventory: Inventory) -> list[str]:
    """The hosts as site + role categories, in order of first appearance: ["MI SHs (5)",
    "RM DP"]. A host missing from the inventory is listed by name."""
    counts: dict[str, list] = {}
    for hostname in hostnames:
        host = inventory.hosts.get(hostname)
        if host is None:
            counts.setdefault(hostname, [None, None, 1])
            continue
        site = _SITE_SHORT.get(host.site, host.site[:2].upper())
        singular, plural = _ROLE_SHORT.get(host.role, (host.role.value, host.role.value))
        key = f"{site} {singular}"
        entry = counts.setdefault(key, [site, plural, 0])
        entry[2] += 1
    out = []
    for key, (site, plural, n) in counts.items():
        out.append(key if site is None or n == 1 else f"{site} {plural} ({n})")
    return out


def _planned_commands(action) -> list[str]:
    """What a plain or interactive action will send, for the GUI before it runs. The
    other kinds build their commands at run time (they are reported as they run)."""
    if action.kind == ActionKind.PLAIN and action.command:
        return [action.command]
    if action.kind == ActionKind.INTERACTIVE and action.script:
        return [" ; ".join(step.send for step in action.script)]
    return []


def describe_plan(
    run_plan: list[RunStepPlan],
    inventory: Inventory,
    splunk_api_credentials=None,
    streamsets_api_credentials=None,
) -> list[dict]:
    """The resolved plan as plain data, in execution order. Every action carries its
    scope (a hostname, or the pre/post-group scope), its index within that scope (how
    the run's events refer to it), whether the operator will have to do it by hand,
    and a one-line description."""
    steps = []
    for step_plan in run_plan:
        scoped = [(PRE_GROUP_SCOPE, step_plan.pre_group_actions)]
        scoped += list(step_plan.per_host_actions.items())
        scoped.append((POST_GROUP_SCOPE, step_plan.post_group_actions))
        actions = []
        for scope, scope_actions in scoped:
            for index, action in enumerate(scope_actions):
                actions.append({
                    "scope": scope,
                    "index": index,
                    "name": action.name,
                    "kind": action.kind.value,
                    "identity": action.identity.value if action.identity else None,
                    "label": action_label(action),
                    "manual": action.kind == ActionKind.MANUAL,
                    "forced_manual": action.kind != ActionKind.MANUAL and is_forced_manual(
                        inventory, scope, action, splunk_api_credentials, streamsets_api_credentials
                    ),
                    "description": ACTION_DESCRIPTIONS.get(action.name) or action.note or "",
                    "planned_commands": _planned_commands(action),
                })
        steps.append({
            "step": step_plan.excel_step,
            "verb": step_plan.verb.value,
            "label": step_plan.label,
            "groups": list(step_plan.groups),
            "hosts": list(step_plan.hostnames),
            "host_categories": host_categories(step_plan.hostnames, inventory),
            "external_dependencies": list(step_plan.external_dependencies),
            "actions": actions,
        })
    return steps
