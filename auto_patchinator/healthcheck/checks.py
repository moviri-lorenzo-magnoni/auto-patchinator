"""Read-only, structured health checks for the `health-check` subcommand - entirely
new, additive code. Deliberately does NOT import preflight.py's private helpers
(_splunk_show/_check_kvstore) even though captain_switch.py (SKY/tools/captain_switch, outside
this repo) already does - this module is committed, tested code, so it stays
self-contained instead of coupling to another module's internals. It only reuses the
stable, already-multiply-used PUBLIC parsing helpers in executor/splunk_cli.py
(parse_captain, parse_shcluster_members, member_health, find_member,
parse_member_info, scheduling_active - the exact same functions SCHEDULER_WAIT,
CAPTAIN_TRANSFER/REVERT and the pretest already use) and executor/connectivity.py's
check_connectivity, unmodified.

Each check function returns a list[CheckResult] - plain, formatting-agnostic data.
Two renderers (terminal, markdown - see report.py) consume the same results, so a new
check never needs to know anything about how it's displayed.

Adding a new check for an existing group is exactly one line: append to that group's
*_CHECKS tuple. Each entry is (name, fn) where fn(ctx) -> list[CheckResult].
"""
from __future__ import annotations

import re
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from auto_patchinator.actions.sequences import NodeRole, splunk_bin_for
from auto_patchinator.actions.types import Identity
from auto_patchinator.config.inventory import Inventory
from auto_patchinator.executor.connectivity import STATUS_OK, STOPPED_DETAIL, check_connectivity
from auto_patchinator.executor.credentials import Credentials, SplunkApiCredentials
from auto_patchinator.executor.splunk_cli import (
    find_member,
    member_health,
    normalize_line_endings,
    parse_captain,
    parse_member_info,
    parse_shcluster_members,
    scheduling_active,
)
from auto_patchinator.executor.ssh import SSHConnection

GROUP_SEARCH_HEADS = "search_heads"
GROUP_FORWARDERS = "forwarders"
GROUP_INDEXERS = "indexers"


@dataclass(frozen=True)
class CheckResult:
    group: str
    check: str
    scope: str  # a hostname, or a cluster-wide label like "stretched cluster (via sh01)"
    passed: bool | None  # None = couldn't determine (error reaching the host/command)
    detail: str


@dataclass(frozen=True)
class CheckContext:
    inventory: Inventory
    credentials: Credentials
    gateway_host: str | None
    gateway_port: int
    splunk_api_credentials: SplunkApiCredentials | None
    max_parallel_hosts: int = 3
    stop: threading.Event | None = None  # set by the GUI's Stop: no new check or host starts

    def stopped(self) -> bool:
        return self.stop is not None and self.stop.is_set()


def _run_splunk_command(ctx: CheckContext, hostname: str, command_suffix: str) -> str:
    """Runs `<splunk_bin> <command_suffix> -auth "<user>:<password>"` as the splunk
    identity on hostname, returns raw output with CRLF normalized. Self-contained -
    see module docstring for why this isn't reused from preflight.py."""
    host = ctx.inventory.get(hostname)
    conn = SSHConnection(
        hostname, Identity.SPLUNK, host.role, ctx.credentials,
        pas_gateway=ctx.gateway_host,
        port=ctx.gateway_port,
        pas_domain_suffix=host.effective_pas_domain_suffix(ctx.inventory.pas_domain_suffix),
        pas_port=host.effective_pas_port(ctx.inventory.pas_port),
        splunk_su_command=host.splunk_su_command,
        pas_suffixes=ctx.inventory.pas_suffixes,
    )
    conn.connect()
    try:
        creds = ctx.splunk_api_credentials
        splunk_bin = splunk_bin_for(host.role)
        command = f'{splunk_bin} {command_suffix} -auth "{creds.username}:$AP_SECRET"'
        result = conn.run_plain_with_secret(command, creds.password, timeout=30)
        return normalize_line_endings(result.output)
    finally:
        conn.close()


def _needs_splunk_api_credentials(ctx: CheckContext, group: str, check: str, scope: str) -> CheckResult | None:
    """Every check below needs Splunk admin API credentials (-auth). Returns a single
    explanatory CheckResult if they're not configured, None if they are - mirrors
    is_forced_manual's same gate elsewhere in this codebase, but as data instead of
    blocking the whole run."""
    creds = ctx.splunk_api_credentials
    if creds and creds.username and creds.password:
        return None
    return CheckResult(
        group, check, scope, None,
        "SPLUNK_API_USER/SPLUNK_API_PASSWORD not configured in .env - skipped",
    )


def _hostnames_by_role(ctx: CheckContext, role: NodeRole) -> list[str]:
    return sorted(h for h, host in ctx.inventory.hosts.items() if host.role == role)


def _run_per_host(ctx: CheckContext, hostnames: list[str], fn) -> list[CheckResult]:
    """Runs fn(hostname) -> CheckResult for each hostname, respecting
    ctx.max_parallel_hosts - same "sequential when there's nothing to gain, one
    thread per host otherwise, results returned in the original hostname order
    regardless of completion order" pattern as executor/connectivity.py's
    check_connectivity. A live `--group search-heads` run across the full fleet (13
    hosts) was fully sequential before this and took several minutes - found live,
    2026-10-28."""
    def run(hostname: str) -> CheckResult | None:
        return None if ctx.stopped() else fn(hostname)  # after a stop: host not checked, left out

    if ctx.max_parallel_hosts <= 1 or len(hostnames) <= 1:
        return [r for r in (run(hostname) for hostname in hostnames) if r is not None]
    ordered: list[CheckResult | None] = [None] * len(hostnames)
    with ThreadPoolExecutor(max_workers=ctx.max_parallel_hosts) as pool:
        futures = {pool.submit(run, hostname): index for index, hostname in enumerate(hostnames)}
        for future, index in futures.items():
            ordered[index] = future.result()
    return [r for r in ordered if r is not None]


# ---------------------------------------------------------------------------
# Search heads
# ---------------------------------------------------------------------------

def _shc_membership(ctx: CheckContext, hostnames: list[str]) -> list[CheckResult]:
    def check_one(hostname: str) -> CheckResult:
        guard = _needs_splunk_api_credentials(ctx, GROUP_SEARCH_HEADS, "cluster_membership", hostname)
        if guard:
            return guard
        try:
            output = _run_splunk_command(ctx, hostname, "show shcluster-status --verbose")
            fields = find_member(parse_shcluster_members(output), hostname)
            healthy, detail = member_health(fields)
            return CheckResult(GROUP_SEARCH_HEADS, "cluster_membership", hostname, healthy, detail)
        except Exception as exc:  # noqa: BLE001 - surfaced to the operator, not swallowed
            return CheckResult(
                GROUP_SEARCH_HEADS, "cluster_membership", hostname, None,
                str(exc).splitlines()[0] if str(exc) else type(exc).__name__,
            )
    return _run_per_host(ctx, hostnames, check_one)


def _shc_captain_and_election(ctx: CheckContext, cluster_label: str, hostnames: list[str]) -> list[CheckResult]:
    """Captain/election is cluster-wide info - same answer regardless of which member
    you ask (same pattern preflight.py's captain check and CAPTAIN_TRANSFER/REVERT's
    verification poll already rely on) - so this asks just one reachable member."""
    scope = f"{cluster_label} (asked via first reachable member)"
    guard = _needs_splunk_api_credentials(ctx, GROUP_SEARCH_HEADS, "captain_and_election", scope)
    if guard:
        return [guard]
    last_error = "no host in this cluster answered"
    for hostname in hostnames:
        try:
            output = _run_splunk_command(ctx, hostname, "show shcluster-status --verbose")
            fields = parse_captain(output)
            label = fields.get("label")
            dynamic_raw = fields.get("dynamic_captain")
            if not label or dynamic_raw is None:
                last_error = f"no 'Captain:' section found (via {hostname})"
                continue
            mode = "dynamic" if dynamic_raw.lower() in ("1", "true") else "STATIC"
            detail = f"captain={label}  election={mode}  (asked via {hostname})"
            # A static captain is reported as informational, not a failure - transfer/
            # revert deliberately leave the cluster on a static captain for a while
            # during a wave; only a cluster with NO readable captain is a real failure.
            return [CheckResult(GROUP_SEARCH_HEADS, "captain_and_election", f"{cluster_label}", True, detail)]
        except Exception as exc:  # noqa: BLE001
            last_error = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
    return [CheckResult(GROUP_SEARCH_HEADS, "captain_and_election", f"{cluster_label}", None, last_error)]


def _shc_find_captain_label(ctx: CheckContext, hostnames: list[str]) -> str | None:
    """Determine this cluster's current captain label by asking whichever host
    answers first - same "ask any one reachable member" pattern as
    _shc_captain_and_election, kept separate (rather than reusing that check's own
    result) so _shc_scheduling can call it directly without string-parsing another
    check's detail text. Best-effort: a miss here just means no special-casing below,
    not a failure of its own."""
    for hostname in hostnames:
        try:
            output = _run_splunk_command(ctx, hostname, "show shcluster-status --verbose")
            label = parse_captain(output).get("label")
            if label:
                return label
        except Exception:  # noqa: BLE001
            continue
    return None


def _is_captain(hostname: str, captain_label: str | None) -> bool:
    """Same exact-or-'<hostname>.<domain>' matching rule as find_member, so a short
    inventory hostname ('shx01') correctly matches an FQDN captain label
    ('shx01.sky.local')."""
    if not captain_label:
        return False
    return hostname == captain_label or captain_label.startswith(f"{hostname}.")


def _shc_scheduling(ctx: CheckContext, hostnames: list[str]) -> list[CheckResult]:
    creds = ctx.splunk_api_credentials
    has_creds = bool(creds and creds.username and creds.password)
    # A cluster's captain never gets scheduled searches delegated to itself, so its
    # own active_historical_search_count=0 is expected, not a failure - confirmed
    # live 2026-10-28 (prdmilbbmsosh01, the simple cluster's static captain, showed
    # exactly this). One extra single-host query per cluster to learn who that is;
    # skipped entirely without credentials, same as every per-host query below.
    captain_label = _shc_find_captain_label(ctx, hostnames) if (has_creds and hostnames) else None

    def check_one(hostname: str) -> CheckResult:
        guard = _needs_splunk_api_credentials(ctx, GROUP_SEARCH_HEADS, "scheduling", hostname)
        if guard:
            return guard
        try:
            output = _run_splunk_command(ctx, hostname, "list shcluster-member-info")
            active, detail = scheduling_active(parse_member_info(output))
            if not active and _is_captain(hostname, captain_label):
                detail = f"{detail}  (this host is the current captain - captains don't get scheduled searches delegated to themselves, so 0 is expected)"
                return CheckResult(GROUP_SEARCH_HEADS, "scheduling", hostname, True, detail)
            return CheckResult(GROUP_SEARCH_HEADS, "scheduling", hostname, active, detail)
        except Exception as exc:  # noqa: BLE001
            return CheckResult(
                GROUP_SEARCH_HEADS, "scheduling", hostname, None,
                str(exc).splitlines()[0] if str(exc) else type(exc).__name__,
            )
    return _run_per_host(ctx, hostnames, check_one)


def _parse_kvstore_members(output: str) -> dict[str, dict[str, str]]:
    """Parse `splunk show kvstore-status --verbose`'s "KV store members:" section -
    same algorithm as preflight.py's _check_kvstore (reimplemented here rather than
    imported - see module docstring), returns {host:port: {field: value}}."""
    section = re.search(r"^ KV store members:\s*\n(.*?)\Z", output, re.DOTALL | re.MULTILINE)
    if not section:
        return {}
    blocks = re.split(r"\n\t(\S+:\d+)\n", "\n" + section.group(1))
    members: dict[str, dict[str, str]] = {}
    for i in range(1, len(blocks) - 1, 2):
        member_key, block = blocks[i], blocks[i + 1]
        fields = dict(re.findall(r"^\s+(\S+)\s*:\s*(.*)$", block, re.MULTILINE))
        members[member_key] = fields
    return members


def _shc_kvstore(ctx: CheckContext, cluster_label: str, hostnames: list[str]) -> list[CheckResult]:
    """KV store replica set is cluster-wide info too - ask any one reachable member,
    same pattern as the captain check above."""
    guard = _needs_splunk_api_credentials(ctx, GROUP_SEARCH_HEADS, "kvstore_sync", cluster_label)
    if guard:
        return [guard]
    last_error = "no host in this cluster answered"
    for hostname in hostnames:
        try:
            output = _run_splunk_command(ctx, hostname, "show kvstore-status --verbose")
            members = _parse_kvstore_members(output)
            if not members:
                last_error = f"no 'KV store members:' section found (via {hostname}) - unrecognized output format"
                continue
            unhealthy = []
            for member_key, fields in members.items():
                status = fields.get("replicationStatus", "?")
                # Both healthy values ("KV store captain", "Non-captain KV store
                # member") contain "captain" - anything else (e.g. "Down") doesn't -
                # same rule preflight.py's _check_kvstore already validated live.
                if "captain" not in status.lower():
                    unhealthy.append(f"{member_key}={status!r}")
            if unhealthy:
                detail = f"out of sync: {', '.join(unhealthy)}  (asked via {hostname})"
                return [CheckResult(GROUP_SEARCH_HEADS, "kvstore_sync", cluster_label, False, detail)]
            detail = f"{len(members)} member(s) all in sync  (asked via {hostname})"
            return [CheckResult(GROUP_SEARCH_HEADS, "kvstore_sync", cluster_label, True, detail)]
        except Exception as exc:  # noqa: BLE001
            last_error = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
    return [CheckResult(GROUP_SEARCH_HEADS, "kvstore_sync", cluster_label, None, last_error)]


def _shc_cluster_membership_check(ctx: CheckContext) -> list[CheckResult]:
    stretched = _hostnames_by_role(ctx, NodeRole.SEARCH_HEAD_STRETCHED)
    simple = _hostnames_by_role(ctx, NodeRole.SEARCH_HEAD_SIMPLE)
    return _shc_membership(ctx, stretched + simple)


def _shc_captain_and_election_check(ctx: CheckContext) -> list[CheckResult]:
    # Stretched cluster only: the simple (MSO) cluster's captain is never touched by a
    # wave and whether it is static or dynamic doesn't matter (operator, 2026-11-17),
    # so there is nothing to check there.
    stretched = _hostnames_by_role(ctx, NodeRole.SEARCH_HEAD_STRETCHED)
    return _shc_captain_and_election(ctx, "stretched cluster", stretched) if stretched else []


def _shc_scheduling_check(ctx: CheckContext) -> list[CheckResult]:
    # Stretched cluster only: the simple (MSO) cluster never runs scheduled searches
    # (operator, 2026-11-17), so a 0 / missing active_historical_search_count there is
    # normal and would only show up as a false FAIL. Same reason its post-start
    # scheduling wait was removed (actions/sequences.py).
    stretched = _hostnames_by_role(ctx, NodeRole.SEARCH_HEAD_STRETCHED)
    return _shc_scheduling(ctx, stretched) if stretched else []


def _shc_kvstore_check(ctx: CheckContext) -> list[CheckResult]:
    results: list[CheckResult] = []
    stretched = _hostnames_by_role(ctx, NodeRole.SEARCH_HEAD_STRETCHED)
    simple = _hostnames_by_role(ctx, NodeRole.SEARCH_HEAD_SIMPLE)
    if stretched:
        results += _shc_kvstore(ctx, "stretched cluster", stretched)
    if simple:
        results += _shc_kvstore(ctx, "simple cluster", simple)
    return results


def _fw_up_check(ctx: CheckContext) -> list[CheckResult]:
    hostnames = _hostnames_by_role(ctx, NodeRole.FORWARDER)
    host_items = [(h, ctx.inventory.get(h)) for h in hostnames]
    conn_results = check_connectivity(
        host_items, [Identity.SPLUNK], ctx.credentials, ctx.gateway_host, ctx.gateway_port,
        ctx.inventory, max_workers=ctx.max_parallel_hosts, should_stop=ctx.stopped,
    )
    return [
        CheckResult(GROUP_FORWARDERS, "up", r.hostname,
                    None if r.detail == STOPPED_DETAIL else r.status == STATUS_OK, r.detail)
        for r in conn_results
    ]


# ---------------------------------------------------------------------------
# Indexers
# ---------------------------------------------------------------------------

# Co-located with the Milano deployer role; confirmed live against real production
# 2026-10-28. This fleet runs exactly one multi-site indexer cluster (site1=milano,
# site2=roma per `show cluster-status --verbose`'s own peer listing - a single query
# to this one host reports on every indexer on both sites), unlike the two separate
# search-head clusters above - so there's one cluster manager to query, not one per
# role/site.
INDEXER_CLUSTER_MANAGER_HOSTNAME = "prdmilbbspkdp01"

_IX_ANSI_ESC = re.compile(r'\x1b(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~]|\][^\x07]*\x07)')
_IX_GUID = r'[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}'
_IX_PEER_HEADER = re.compile(rf'^\s*(\S+)\s+({_IX_GUID})\s+(\S+)\s*$')
_IX_PEER_FIELD = re.compile(r'^\s*(Searchable|Status)\s+(\S+)\s*$')
# Dotted "<label> .... YES|NO" lines in the leading "Pre-flight check" block - tolerant
# of the box-drawing prefix (e.g. "├──────") and the ANSI color wrapping the value.
_IX_PREFLIGHT_LINE = re.compile(r'^[^A-Za-z]*([A-Za-z].*?)\s*\.{2,}\s*(YES|NO)\s*$')


def _ix_query_cluster_status(ctx: CheckContext) -> str:
    """Runs `splunk show cluster-status --verbose -auth` once against the indexer
    cluster manager - there's only one, so unlike the SHC checks above there's no
    "ask whichever member answers first" fallback; a failure here just means this one
    host (recorded in the CheckResult's scope) couldn't be reached."""
    return _run_splunk_command(ctx, INDEXER_CLUSTER_MANAGER_HOSTNAME, "show cluster-status --verbose")


def _ix_parse_peers(output: str) -> dict[str, dict[str, str]]:
    """Parse `splunk show cluster-status --verbose`'s per-peer blocks (hostname, GUID,
    site, then indented Searchable/Status/Bucket Count/Splunk Version fields) -
    distinguished from the per-index bucket-count blocks further down the same output
    by the GUID on the header line, which only peer blocks have. Returns
    {hostname: {field: value}}."""
    clean = _IX_ANSI_ESC.sub("", normalize_line_endings(output))
    peers: dict[str, dict[str, str]] = {}
    for block in re.split(r'\n\s*\n', clean):
        lines = block.strip("\n").splitlines()
        if not lines:
            continue
        header = _IX_PEER_HEADER.match(lines[0])
        if not header:
            continue
        hostname, _guid, site = header.groups()
        fields = {"site": site}
        for line in lines[1:]:
            field = _IX_PEER_FIELD.match(line)
            if field:
                fields[field.group(1).lower()] = field.group(2)
        peers[hostname] = fields
    return peers


def _ix_parse_preflight_fields(output: str) -> dict[str, str]:
    """Parse the leading "Pre-flight check successful / ├── ... / └── ..." block into
    {lowercased label: 'YES'|'NO'}."""
    clean = _IX_ANSI_ESC.sub("", normalize_line_endings(output))
    fields = {}
    for line in clean.splitlines():
        m = _IX_PREFLIGHT_LINE.match(line)
        if m:
            fields[m.group(1).strip().lower()] = m.group(2)
    return fields


def _ix_cluster_membership_check(ctx: CheckContext) -> list[CheckResult]:
    guard = _needs_splunk_api_credentials(ctx, GROUP_INDEXERS, "cluster_membership", INDEXER_CLUSTER_MANAGER_HOSTNAME)
    if guard:
        return [guard]
    try:
        output = _ix_query_cluster_status(ctx)
    except Exception as exc:  # noqa: BLE001
        detail = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
        return [CheckResult(GROUP_INDEXERS, "cluster_membership", INDEXER_CLUSTER_MANAGER_HOSTNAME, None, detail)]
    peers = _ix_parse_peers(output)
    if not peers:
        return [CheckResult(
            GROUP_INDEXERS, "cluster_membership", INDEXER_CLUSTER_MANAGER_HOSTNAME, None,
            "no peer entries found in cluster-status output - unrecognized output format",
        )]
    results = []
    for hostname, fields in sorted(peers.items()):
        status = fields.get("status", "?")
        searchable = fields.get("searchable", "?")
        healthy = status.lower() == "up"
        detail = f"status={status!r}  searchable={searchable!r}  site={fields.get('site', '?')}"
        results.append(CheckResult(GROUP_INDEXERS, "cluster_membership", hostname, healthy, detail))
    return results


def _ix_factors_check(ctx: CheckContext) -> list[CheckResult]:
    guard = _needs_splunk_api_credentials(ctx, GROUP_INDEXERS, "search_replication_factor", INDEXER_CLUSTER_MANAGER_HOSTNAME)
    if guard:
        return [guard]
    try:
        output = _ix_query_cluster_status(ctx)
    except Exception as exc:  # noqa: BLE001
        detail = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
        return [CheckResult(GROUP_INDEXERS, "search_replication_factor", INDEXER_CLUSTER_MANAGER_HOSTNAME, None, detail)]
    fields = _ix_parse_preflight_fields(output)
    if not fields:
        return [CheckResult(
            GROUP_INDEXERS, "search_replication_factor", INDEXER_CLUSTER_MANAGER_HOSTNAME, None,
            "no pre-flight check fields found in cluster-status output - unrecognized output format",
        )]
    results = []
    # "site replication/search factor met" on a multi-site cluster (this fleet's
    # shape, confirmed live); matched by substring so a differently-worded
    # single-site "replication/search factor met" would still be picked up.
    for label, needle in (("replication factor", "replication factor met"), ("search factor", "search factor met")):
        match = next((v for k, v in fields.items() if needle in k), None)
        if match is None:
            results.append(CheckResult(
                GROUP_INDEXERS, "search_replication_factor", label, None, f"'{needle}' not found in output",
            ))
        else:
            results.append(CheckResult(
                GROUP_INDEXERS, "search_replication_factor", label, match == "YES", f"{needle}={match}",
            ))
    return results


# ---------------------------------------------------------------------------
# Registry - the one place a new check gets wired in. Each entry is
# (check_name, fn), fn(ctx) -> list[CheckResult]. Adding a check for an existing
# group is exactly one line: append a tuple to that group's list below - the CLI,
# the terminal renderer and the markdown report all walk this registry generically
# and need no changes. A brand new group (e.g. indexers, once ready) is the same:
# one new tuple in GROUPS, pointing at that group's own list of (name, fn) checks.
# ---------------------------------------------------------------------------

SEARCH_HEAD_CHECKS: tuple[tuple[str, object], ...] = (
    ("cluster_membership", _shc_cluster_membership_check),
    ("captain_and_election", _shc_captain_and_election_check),
    ("scheduling", _shc_scheduling_check),
    ("kvstore_sync", _shc_kvstore_check),
)

FORWARDER_CHECKS: tuple[tuple[str, object], ...] = (
    ("up", _fw_up_check),
)

INDEXER_CHECKS: tuple[tuple[str, object], ...] = (
    ("cluster_membership", _ix_cluster_membership_check),
    ("search_replication_factor", _ix_factors_check),
)

GROUPS: tuple[tuple[str, str, tuple[tuple[str, object], ...]], ...] = (
    (GROUP_SEARCH_HEADS, "Search heads", SEARCH_HEAD_CHECKS),
    (GROUP_FORWARDERS, "Forwarders", FORWARDER_CHECKS),
    (GROUP_INDEXERS, "Indexers", INDEXER_CHECKS),
)


# The rows each check is expected to report, known before it runs (from the inventory),
# so the GUI can list them at once. (scopes, exact): exact means the check reports these
# very scopes, so after a stop the ones it did not reach are listed as not checked. The
# indexer rows are not exact: the peers come from the cluster manager's answer. A check
# missing here gets one row, "-".
def _stretched(ctx: CheckContext) -> list[str]:
    return _hostnames_by_role(ctx, NodeRole.SEARCH_HEAD_STRETCHED)


def _simple(ctx: CheckContext) -> list[str]:
    return _hostnames_by_role(ctx, NodeRole.SEARCH_HEAD_SIMPLE)


_PLANNED_SCOPES = {
    (GROUP_SEARCH_HEADS, "cluster_membership"): (lambda ctx: _stretched(ctx) + _simple(ctx), True),
    (GROUP_SEARCH_HEADS, "captain_and_election"): (lambda ctx: ["stretched cluster"] if _stretched(ctx) else [], True),
    (GROUP_SEARCH_HEADS, "scheduling"): (_stretched, True),
    (GROUP_SEARCH_HEADS, "kvstore_sync"): (
        lambda ctx: [label for label, hosts in (("stretched cluster", _stretched(ctx)), ("simple cluster", _simple(ctx)))
                     if hosts], True),
    (GROUP_FORWARDERS, "up"): (lambda ctx: _hostnames_by_role(ctx, NodeRole.FORWARDER), True),
    (GROUP_INDEXERS, "cluster_membership"): (lambda ctx: _hostnames_by_role(ctx, NodeRole.INDEXER), False),
    (GROUP_INDEXERS, "search_replication_factor"): (lambda ctx: ["replication factor", "search factor"], False),
}


def planned_scopes(ctx: CheckContext, group: str, check: str) -> tuple[list[str], bool]:
    """(the scopes the check is expected to report, whether exactly those)."""
    fn, exact = _PLANNED_SCOPES.get((group, check), (lambda ctx: ["-"], False))
    return fn(ctx), exact


def run_group_checks(
    ctx: CheckContext, group_checks: tuple[tuple[str, object], ...], group: str = "",
    on_start=None, on_done=None,
) -> list[CheckResult]:
    """Runs every (name, fn) in group_checks and flattens the results - the one
    generic driver every group/check goes through, so a new check never needs its
    own wiring beyond the registry entry above. After a stop (ctx.stopped()) the
    checks not started yet are listed as not run (passed=None), one row per planned
    scope, and the planned hosts a check in flight did not reach as not checked.
    on_start(name) and on_done(name, results), if given, bracket each check."""
    results: list[CheckResult] = []
    for name, fn in group_checks:
        planned, exact = planned_scopes(ctx, group, name)
        if ctx.stopped():
            check_results = [CheckResult(group, name, scope, None, "not run: stopped") for scope in planned or ["-"]]
        else:
            if on_start:
                on_start(name)
            check_results = list(fn(ctx))
            if ctx.stopped() and exact:
                seen = {r.scope for r in check_results}
                check_results += [CheckResult(group, name, scope, None, "not checked: stopped")
                                  for scope in planned if scope not in seen]
        if on_done:
            on_done(name, check_results)
        results += check_results
    return results
