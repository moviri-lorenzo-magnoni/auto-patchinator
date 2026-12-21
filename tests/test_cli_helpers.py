from pathlib import Path

import pytest

from auto_patchinator.actions.sequences import manual_todo
from auto_patchinator.actions.types import Identity
from auto_patchinator.app.wave import WaveError, describe_plan, host_categories, prepare_wave
from auto_patchinator.config.inventory import Inventory
from auto_patchinator.runner.engine import is_forced_manual
from tests.conftest import PLAN_HEADER, write_workbook


def _inv(gateway):
    return Inventory(hosts={}, pas_gateway=gateway)


def test_gateway_from_inventory_default_port_22():
    assert _inv("invgw").pas_gateway_address() == ("invgw", 22)


def test_gateway_from_inventory_explicit_port():
    assert _inv("invgw:10100").pas_gateway_address() == ("invgw", 10100)


def test_gateway_none_when_unset():
    assert _inv(None).pas_gateway_address() == (None, 22)


def test_manual_action_is_always_forced_manual(inventory):
    action = manual_todo("send_mail", "send it")
    assert is_forced_manual(inventory, "dp01", action)


def test_manual_only_identity_forces_manual(inventory):
    from auto_patchinator.actions.sequences import stop_splunk, SPLUNK_BIN

    action = stop_splunk(SPLUNK_BIN)
    assert action.identity == Identity.SPLUNK
    assert is_forced_manual(inventory, "shx02", action)      # splunk is CyberArk-GUI-only
    assert not is_forced_manual(inventory, "shx01", action)  # normal host


def test_prepare_wave_warns_when_no_row_matches_the_team_filter(tmp_path: Path, inventory):
    """A wave can relabel Gruppo_referente (e.g. 'Splunk Broadband' instead of 'AOM Sky
    CSO') without any row failing to parse - the plan would then silently be empty.
    This must be surfaced, not left to produce a silent empty plan."""
    path = write_workbook(tmp_path / "relabeled.xlsx", {
        "Plan": [
            PLAN_HEADER,
            [1, None, "App", "Stop application Group 1", "Some Other Team", None, None, None, None, None],
        ],
        "List Host NO IT": [["x"], ["Computer", "Hostname", "Groups", "Env"], ["dp01.sky.local", "dp01", 1, "NO PROD"]],
    })
    prep = prepare_wave(str(path), inventory, ["AOM Sky CSO"])
    assert prep.run_plan == []
    assert any("no rows matched team filter" in w and "Some Other Team" in w for w in prep.warnings)


def test_prepare_wave_missing_plan_sheet_gives_actionable_error(tmp_path: Path, inventory):
    """A workbook without a 'Plan' sheet (or an ambiguous one) must fail with guidance
    on the expected format, not a bare ValueError traceback."""
    path = write_workbook(tmp_path / "wrong.xlsx", {"NotThePlanSheet": [PLAN_HEADER]})
    with pytest.raises(WaveError, match="expected format"):
        prepare_wave(str(path), inventory, ["AOM Sky CSO"])


def test_prepare_wave_missing_file_gives_actionable_error(tmp_path: Path, inventory):
    with pytest.raises(WaveError, match="not found"):
        prepare_wave(str(tmp_path / "nope.xlsx"), inventory)


def test_describe_plan_lists_every_action_with_scope_index_and_manual_flags(plan_xlsx, inventory):
    prep = prepare_wave(str(plan_xlsx), inventory, ["AOM Sky CSO"])
    plan = describe_plan(prep.run_plan, inventory)
    assert [s["step"] for s in plan] == [2, 4]
    stop = plan[0]
    assert stop["verb"] == "stop" and stop["external_dependencies"] == [1]
    scopes = [(a["scope"], a["index"], a["name"]) for a in stop["actions"]]
    assert scopes[0] == ("__pre_group__", 0, "confirm_external_dependencies")
    assert scopes[-1] == ("__post_group__", 0, "send_mail")
    send_mail = stop["actions"][-1]
    assert send_mail["manual"] is True and send_mail["forced_manual"] is False
    assert all(a["description"] for a in stop["actions"])
    # what a plain action will send is known before it runs; a manual one sends nothing
    assert send_mail["planned_commands"] == []
    plain = [a for a in stop["actions"] if a["kind"] == "plain"]
    assert plain and all(len(a["planned_commands"]) == 1 for a in plain)


def test_host_categories_name_site_and_role_in_order_of_appearance():
    from auto_patchinator.actions.sequences import NodeRole
    from auto_patchinator.config.inventory import Host, Inventory

    hosts = [
        Host("prdmilbbspksh01", NodeRole.SEARCH_HEAD_STRETCHED, "milano"),
        Host("prdmilbbspksh02", NodeRole.SEARCH_HEAD_STRETCHED, "milano"),
        Host("prdrmlbbspkdp01", NodeRole.DEPLOYER, "roma"),
        Host("prdmilbbmsosh01", NodeRole.SEARCH_HEAD_SIMPLE, "milano"),
        Host("prdrmlbbspkix01", NodeRole.INDEXER, "roma"),
        Host("prdrmlbbspkix02", NodeRole.INDEXER, "roma"),
    ]
    inventory = Inventory(hosts={h.hostname: h for h in hosts})
    order = ["prdrmlbbspkdp01", "prdmilbbspksh01", "prdrmlbbspkix01", "prdmilbbspksh02",
             "prdmilbbmsosh01", "prdrmlbbspkix02", "unknownhost"]
    assert host_categories(order, inventory) == ["RM DP", "MI SHs (2)", "RM IXs (2)", "MI MSO SH", "unknownhost"]
    assert host_categories([], inventory) == []
