"""The two read-only checks besides a run - SSH connectivity and the health checks -
shared by the terminal (check-connectivity / health-check subcommands) and the GUI's
tabs. Results are reported as CheckSection/CheckLine/Message events through `emit`.
Both only read: nothing on a node is changed."""
from __future__ import annotations

import threading
from datetime import datetime
from pathlib import Path
from typing import Callable

from auto_patchinator.actions.types import Identity
from auto_patchinator.config.inventory import Inventory
from auto_patchinator.errors import UserFacingError
from auto_patchinator.executor.connectivity import STATUS_FAIL, STATUS_OK, STATUS_SKIP, ConnectivityResult, check_connectivity
from auto_patchinator.executor.credentials import Credentials, SplunkApiCredentials
from auto_patchinator.healthcheck import checks as healthcheck
from auto_patchinator.healthcheck.report import write_report as write_healthcheck_report
from auto_patchinator.runner.operator import CheckLine, CheckPlan, CheckProgress, CheckSection, Event, Message

Emit = Callable[[Event], None]

IDENTITY_CHOICES = ("splunk", "root", "all")

# The health-check groups as the CLI and the GUI name them.
HEALTHCHECK_GROUPS = {
    "search-heads": healthcheck.GROUP_SEARCH_HEADS,
    "forwarders": healthcheck.GROUP_FORWARDERS,
    "indexers": healthcheck.GROUP_INDEXERS,
}
HEALTHCHECK_CHOICES = (*HEALTHCHECK_GROUPS, "full")


def run_connectivity_check(
    inventory: Inventory,
    credentials: Credentials,
    emit: Emit,
    identity: str = "splunk",
    hosts: list[str] | None = None,
    max_parallel_hosts: int = 1,
    stop: threading.Event | None = None,
) -> list[ConnectivityResult]:
    """SSH into each host (all of the inventory, or `hosts`) as the chosen identity
    and confirm the su step lands on the right user. Once `stop` is set no new host
    is tried; the ones in flight finish and the rest are reported as SKIP."""
    if identity not in IDENTITY_CHOICES:
        raise UserFacingError(f"identity must be one of {', '.join(IDENTITY_CHOICES)}, got {identity!r}")
    identities = [i for i in (Identity.SPLUNK, Identity.ROOT) if identity in (i.value, "all")]

    host_items = list(inventory.hosts.items())
    if hosts:
        unknown = sorted(set(hosts) - inventory.hosts.keys())
        if unknown:
            emit(Message(f"host(s) not in the inventory, skipped: {', '.join(unknown)}", "warning"))
        host_items = [(h, inventory.hosts[h]) for h in hosts if h in inventory.hosts]

    section = f"Connectivity: {len(host_items)} host(s), identity={identity}"
    emit(CheckPlan(section, tuple((h, i.value) for h, _ in host_items for i in identities)))
    emit(CheckSection(section, scope_width=max((len(h) for h, _ in host_items), default=20)))
    results = check_connectivity(
        host_items, identities, credentials, *inventory.pas_gateway_address(), inventory,
        on_result=lambda r: emit(CheckLine(r.hostname, r.status, r.detail, label=r.identity.value, section=section)),
        max_workers=max_parallel_hosts,
        should_stop=stop.is_set if stop is not None else None,
        on_start=lambda hostname: emit(CheckProgress(section, "running", scope=hostname)),
    )
    if stop is not None and stop.is_set():
        emit(Message("Stopped: the hosts not reached yet were not checked (SKIP)", "warning"))
    ok = sum(1 for r in results if r.status == STATUS_OK)
    fail = sum(1 for r in results if r.status == STATUS_FAIL)
    skip = sum(1 for r in results if r.status == STATUS_SKIP)
    emit(Message(f"{ok} OK  {fail} FAIL  {skip} SKIP", "error" if fail else "success"))
    if fail:
        failed = "\n".join(
            f"  {r.hostname}  [{r.identity.value}]  {r.detail}" for r in results if r.status == STATUS_FAIL
        )
        emit(Message(f"Failed hosts:\n{failed}", "error"))
    return results


def run_health_check(
    inventory: Inventory,
    credentials: Credentials,
    splunk_api_credentials: SplunkApiCredentials | None,
    emit: Emit,
    group: str = "full",
    reports_dir: str = "reports",
    max_parallel_hosts: int = 3,
    stop: threading.Event | None = None,
) -> tuple[list[healthcheck.CheckResult], Path]:
    """Run one group's checks (or all of them) and write the markdown report. Once
    `stop` is set no new check or host starts; the ones in flight finish, and the
    report, of what did run, gets "-stopped" in its name."""
    if group not in HEALTHCHECK_CHOICES:
        raise UserFacingError(f"group must be one of {', '.join(HEALTHCHECK_CHOICES)}, got {group!r}")
    selected = (
        healthcheck.GROUPS if group == "full"
        else [g for g in healthcheck.GROUPS if g[0] == HEALTHCHECK_GROUPS[group]]
    )
    gateway_host, gateway_port = inventory.pas_gateway_address()
    ctx = healthcheck.CheckContext(
        inventory=inventory,
        credentials=credentials,
        gateway_host=gateway_host,
        gateway_port=gateway_port,
        splunk_api_credentials=splunk_api_credentials,
        max_parallel_hosts=max_parallel_hosts,
        stop=stop,
    )

    # Every row each group is expected to report, before anything runs (the GUI lists them at once).
    plans = {
        key: [(scope, name) for name, _ in group_checks for scope in healthcheck.planned_scopes(ctx, key, name)[0]]
        for key, _, group_checks in selected
    }
    for key, display_name, group_checks in selected:
        if group_checks:
            emit(CheckPlan(display_name, tuple(plans[key])))

    all_results: list[healthcheck.CheckResult] = []
    for key, display_name, group_checks in selected:
        if not group_checks:
            emit(CheckSection(display_name))
            emit(Message("(no checks registered for this group yet)", "warning"))
            continue
        emit(CheckSection(
            display_name,
            scope_width=max((len(scope) for scope, _ in plans[key]), default=20),
            label_width=max((len(name) for name, _ in group_checks), default=6),
        ))

        def started(name: str, section: str = display_name) -> None:
            emit(CheckProgress(section, "running", label=name))

        def done(name: str, results: list[healthcheck.CheckResult], section: str = display_name) -> None:
            for r in results:
                status = {True: "OK", False: "FAIL", None: "SKIP"}[r.passed]
                emit(CheckLine(r.scope, status, r.detail, label=r.check, section=section))
            emit(CheckProgress(section, "done", label=name))

        all_results += healthcheck.run_group_checks(ctx, group_checks, key, on_start=started, on_done=done)

    stopped = ctx.stopped()
    if stopped:
        emit(Message("Stopped: the checks and hosts not started yet were not checked", "warning"))
    ok = sum(1 for r in all_results if r.passed is True)
    fail = sum(1 for r in all_results if r.passed is False)
    skip = sum(1 for r in all_results if r.passed is None)
    emit(Message(f"{ok} OK  {fail} FAIL  {skip} SKIP", "error" if fail else "success"))
    name = f"{group}-{datetime.now():%Y%m%dT%H%M%S}" + ("-stopped" if stopped else "")
    report_path = write_healthcheck_report(all_results, name, reports_dir)
    emit(Message(f"Report written to {report_path}"))
    return all_results, report_path
