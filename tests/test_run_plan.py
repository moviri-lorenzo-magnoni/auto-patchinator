from auto_patchinator.plan.action_mapping import map_team_steps
from auto_patchinator.plan.dependency import resolve_order
from auto_patchinator.plan.run_plan import build_run_plan
from tests.conftest import TEAM, make_raw


def _plan(rows, mapping, inventory):
    mapped, unmapped = map_team_steps(rows, TEAM)
    assert not unmapped
    return build_run_plan(resolve_order(mapped), mapping, inventory)


def test_external_dependency_becomes_first_manual_confirmation(inventory):
    rows = [make_raw(2, "Stop application Group 1", deps=(1,))]
    plans = _plan(rows, {1: ("dp01",)}, inventory)
    assert plans[0].pre_group_actions[0].name == "confirm_external_dependencies"
    assert "step(s) 1" in plans[0].pre_group_actions[0].note


def test_send_mail_is_last_post_group_action_of_every_step(inventory):
    rows = [
        make_raw(2, "Stop application Group 1", deps=()),
        make_raw(4, "Start application Group 1", deps=(2,)),
    ]
    plans = _plan(rows, {1: ("dp01",)}, inventory)
    for plan in plans:
        assert plan.post_group_actions[-1].name == "send_mail"


def test_captain_transfer_injected_once_before_first_stretched_stop(inventory):
    rows = [
        make_raw(2, "Stop application Group 1", deps=()),   # stretched shx01
        make_raw(4, "Start application Group 1", deps=(2,)),
        make_raw(5, "Stop application Group 2", deps=(4,)),  # stretched shx02
        make_raw(7, "Start application Group 2", deps=(5,)),
    ]
    mapping = {1: ("shx01",), 2: ("shx02",)}
    plans = _plan(rows, mapping, inventory)

    transfers = [
        (p.excel_step, a.name)
        for p in plans for a in p.pre_group_actions if a.name == "transfer_captain_static"
    ]
    reverts = [
        (p.excel_step, a.name)
        for p in plans for a in p.post_group_actions if a.name == "confirm_dynamic_captain"
    ]
    assert transfers == [(2, "transfer_captain_static")]   # only the FIRST stop
    assert reverts == [(7, "confirm_dynamic_captain")]     # once, on the last step of the plan
    # the new captain is on the other site (shx01 is milano -> roma's shx02)
    transfer_action = plans[0].pre_group_actions[0]
    assert transfer_action.captain_host == "shx02"
    assert transfer_action.cluster_hostnames == ("shx01", "shx02")


def test_captain_revert_waits_for_the_end_of_the_wave(inventory):
    """The revert goes on the LAST step of the plan, not right after the last
    stretched-SH start: later steps (here a forwarder and an indexer start) still run
    on the static captain, and the revert comes before that step's send_mail."""
    rows = [
        make_raw(2, "Stop application Group 1", deps=()),    # stretched shx01
        make_raw(3, "Stop application Group 2", deps=(2,)),  # forwarder fw01
        make_raw(4, "Start application Group 1", deps=(3,)),  # last stretched-SH start
        make_raw(5, "Start application Group 2", deps=(4,)),  # forwarder start, after it
        make_raw(6, "Start application Group 3", deps=(5,)),  # indexer start, the final step
    ]
    mapping = {1: ("shx01",), 2: ("fw01",), 3: ("ix01",)}
    plans = _plan(rows, mapping, inventory)

    where = [
        (p.excel_step, [a.name for a in p.post_group_actions])
        for p in plans if any(a.name == "confirm_dynamic_captain" for a in p.post_group_actions)
    ]
    assert len(where) == 1
    step, names = where[0]
    assert step == plans[-1].excel_step
    assert names[-6:] == ["revert_election_members", "wait_for_members_to_settle", "revert_election_captain", "bootstrap_captain", "confirm_dynamic_captain"] + ["send_mail"]
    # temporary captain unchanged: a host on the site not patched (shx01 is milano -> shx02)
    revert = next(a for a in plans[-1].post_group_actions if a.name == "bootstrap_captain")
    assert revert.captain_host == "shx02"
    assert revert.cluster_hostnames == ("shx01", "shx02")


def test_no_captain_revert_without_a_stretched_sh_start(inventory):
    rows = [
        make_raw(2, "Stop application Group 1", deps=()),   # stretched shx01
        make_raw(3, "Start application Group 2", deps=(2,)),  # forwarder only
    ]
    plans = _plan(rows, {1: ("shx01",), 2: ("fw01",)}, inventory)
    assert not [a for p in plans for a in p.post_group_actions if a.revert_phase]


def test_group_actions_deduped_per_role_not_per_host(inventory):
    rows = [make_raw(2, "Stop application Group 1", deps=())]
    plans = _plan(rows, {1: ("ix01", "ix02")}, inventory)
    # two indexers -> per-host actions for both, but no duplicated group actions
    assert set(plans[0].per_host_actions) == {"ix01", "ix02"}
    names = [a.name for a in plans[0].pre_group_actions]
    assert len(names) == len(set(names))


def _names(plan):
    return [a.name for a in plan.post_group_actions]


def test_sync_check_runs_after_the_last_stretched_sh_start_and_before_the_revert(inventory):
    """When the last stretched-SH start is also the last step of the plan, the sync
    check lands right before the revert (the revert stays at the very end, and
    send_mail after both)."""
    rows = [
        make_raw(2, "Stop application Group 1", deps=()),    # stretched shx01
        make_raw(4, "Start application Group 1", deps=(2,)),  # last stretched-SH start, last step
    ]
    plans = _plan(rows, {1: ("shx01",)}, inventory)

    assert _names(plans[-1])[-7:] == ["check_shc_sync"] + ["revert_election_members", "wait_for_members_to_settle", "revert_election_captain", "bootstrap_captain", "confirm_dynamic_captain"] + ["send_mail"]
    check = next(a for a in plans[-1].post_group_actions if a.name == "check_shc_sync")
    assert check.captain_host == "shx02"                     # temporary captain: the untouched site
    assert check.cluster_hostnames == ("shx01", "shx02")     # the whole stretched cluster, both sites


def test_sync_check_is_on_the_last_stretched_sh_start_not_at_the_end_of_the_plan(inventory):
    """Later steps (forwarder, indexer starts) still run after the check; only the
    revert waits for the end of the plan (operator, 2026-11-18, unchanged)."""
    rows = [
        make_raw(2, "Stop application Group 1", deps=()),    # stretched shx01
        make_raw(3, "Stop application Group 2", deps=(2,)),  # forwarder fw01
        make_raw(4, "Start application Group 1", deps=(3,)),  # last stretched-SH start
        make_raw(5, "Start application Group 2", deps=(4,)),  # forwarder start, after it
        make_raw(6, "Start application Group 3", deps=(5,)),  # indexer start, the final step
    ]
    plans = _plan(rows, {1: ("shx01",), 2: ("fw01",), 3: ("ix01",)}, inventory)

    with_check = [p for p in plans if "check_shc_sync" in _names(p)]
    assert [p.excel_step for p in with_check] == [4]
    assert _names(with_check[0])[-2:] == ["check_shc_sync", "send_mail"]
    # the revert did not move
    with_revert = [p for p in plans if "bootstrap_captain" in _names(p)]
    assert [p.excel_step for p in with_revert] == [plans[-1].excel_step]
    assert _names(plans[-1])[-6:] == ["revert_election_members", "wait_for_members_to_settle", "revert_election_captain", "bootstrap_captain", "confirm_dynamic_captain"] + ["send_mail"]
    assert "check_shc_sync" not in _names(plans[-1])


def test_sync_check_once_even_with_two_stretched_sh_start_steps(inventory):
    rows = [
        make_raw(2, "Stop application Group 1", deps=()),    # stretched shx01
        make_raw(4, "Start application Group 1", deps=(2,)),
        make_raw(5, "Stop application Group 2", deps=(4,)),  # stretched shx02
        make_raw(7, "Start application Group 2", deps=(5,)),  # the LAST stretched-SH start
    ]
    plans = _plan(rows, {1: ("shx01",), 2: ("shx02",)}, inventory)
    checks = [(p.excel_step, a.name) for p in plans for a in p.post_group_actions if a.name == "check_shc_sync"]
    assert checks == [(7, "check_shc_sync")]


def test_no_sync_check_without_a_stretched_sh_start(inventory):
    rows = [
        make_raw(2, "Stop application Group 1", deps=()),   # stretched shx01
        make_raw(3, "Start application Group 2", deps=(2,)),  # forwarder only
    ]
    plans = _plan(rows, {1: ("shx01",), 2: ("fw01",)}, inventory)
    assert not [a for p in plans for a in p.post_group_actions if a.name == "check_shc_sync"]
