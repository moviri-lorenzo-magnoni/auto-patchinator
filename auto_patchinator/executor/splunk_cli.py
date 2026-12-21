"""Pure text-parsing helpers for `splunk show <subcommand> --verbose` CLI output.
No I/O here - callers run the actual command (over SSH, via run_plain_with_secret)
and pass the raw output in. Shared by the pre-patch pretest's captain/kvstore checks
(preflight.py), CAPTAIN_TRANSFER/CAPTAIN_REVERT's verification poll
(runner/controller.py), and the read-only `health-check` subcommand
(healthcheck/checks.py).
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable

# What to run, as the splunk user ON the affected member, when it is out of sync with
# the captain or was never registered with it (user, 2026-11-23: it brought
# prdrmlbbspksh03 back after ~4 days outside the stretched SHC; restarts had not).
# Appended to the member's own splunk binary path, e.g. /opt/splunk/bin/splunk.
RESYNC_SUBCOMMAND = "resync shcluster-replicated-config"


def normalize_line_endings(output: str) -> str:
    """The raw PTY-captured SSH output uses \\r\\n throughout - normalize to bare \\n
    once, centrally, so every regex here can assume plain line endings. A regex
    expecting a line boundary right after some captured text silently fails to match
    if there's a stray \\r in between - found live, 2026-09-16, see TODO.md."""
    return output.replace("\r\n", "\n")


def parse_shcluster_members(output: str) -> dict[str, dict[str, str]]:
    """Parse the "Members:" section of `splunk show shcluster-status --verbose` -
    returns {member_fqdn: {field: value}} for every member, e.g. 'status', 'label',
    'out_of_sync_node', 'restart_required'. Each member's block is a right-aligned
    "key : value" table, same shape as the "Captain:"/"KV store members:" sections
    (see preflight.py) - confirmed live, 2026-09-16 (see TODO.md); this specific
    section is also live-verified via the `health-check` subcommand's
    cluster_membership check (2026-10-28) - the member-header line here is a bare
    hostname/FQDN with no ':port' suffix, unlike "KV store members:"'s
    'host:8191'."""
    output = normalize_line_endings(output)
    section = re.search(r"^ Members:\s*\n(.*?)\Z", output, re.DOTALL | re.MULTILINE)
    if not section:
        return {}

    # Each member is a tab-indented "hostname" line (no ':port', unlike KV store
    # members) followed by its own double-tab-indented key:value block.
    blocks = re.split(r"\n\t(\S+)\n", "\n" + section.group(1))
    members: dict[str, dict[str, str]] = {}
    for i in range(1, len(blocks) - 1, 2):
        member, block = blocks[i], blocks[i + 1]
        # Leading whitespace is tabs *and* spaces (right-aligned within the block) -
        # \s+ covers both, unlike the member-header split above which needs \t
        # specifically to avoid matching a field line by accident.
        fields = dict(re.findall(r"^\s+(\S+)\s*:\s*(.*)$", block, re.MULTILINE))
        members[member] = fields
    return members


def parse_captain(output: str) -> dict[str, str]:
    """Parse the "Captain:" section of `splunk show shcluster-status --verbose` -
    returns {field: value} for the whole section (e.g. 'label', 'dynamic_captain',
    'elected_captain', 'mgmt_uri'), same right-aligned "key : value" table shape as
    the "Members:"/"KV store members:" sections. Every member reports the same
    cluster-wide captain info (confirmed live, 2026-09-16, see TODO.md - same "ask
    any member, get the whole cluster's picture" pattern as the other sections).
    Empty dict if no "Captain:" section was found at all. Extracted from
    preflight.py's original private regex (same exact pattern, live-verified) so both
    the read-only pretest check and CAPTAIN_TRANSFER/CAPTAIN_REVERT's post-action
    verification share one implementation."""
    output = normalize_line_endings(output)
    section = re.search(r"Captain:\s*\n(.*?)(?:\n\s*\n|\nCluster Manager|\nMembers:|\Z)", output, re.DOTALL)
    if not section:
        return {}
    return dict(re.findall(r"^\s+(\S+)\s*:\s*(.*)$", section.group(1), re.MULTILINE))


def find_member(members: dict[str, dict[str, str]], hostname: str) -> dict[str, str] | None:
    """Members are keyed by FQDN ('prdrmlbbspksh01.sky.local'); `hostname` is
    typically the short inventory name ('prdrmlbbspksh01') - match either an exact
    key or a '<hostname>.<anything>' FQDN, never a looser substring (so
    'prdrmlbbspksh01' doesn't accidentally match a hypothetical 'prdrmlbbspksh010')."""
    if hostname in members:
        return members[hostname]
    pattern = re.compile(rf"^{re.escape(hostname)}\.")
    for member, fields in members.items():
        if pattern.match(member):
            return fields
    return None


# Fields observed live (2026-09-16, see TODO.md) that together stand in for "Up and
# artifact replication complete" (the TODO item's own wording) - no single field
# observed so far is named anything more directly like "replication complete";
# 'reported_preexisting_artifacts' looked like the closest candidate but its exact
# semantics aren't confirmed, so it's deliberately NOT relied on here. Revisit if a
# real poll run shows a member stuck healthy-looking-but-actually-not by this
# definition, or vice versa.
_REQUIRED_HEALTHY_FIELDS = {
    "status": "Up",
    "out_of_sync_node": "0",
    "restart_required": "0",
}


def member_health(fields: dict[str, str] | None) -> tuple[bool, str]:
    """Returns (healthy, description) for a single member's field dict (from
    parse_shcluster_members/find_member). description is always safe to print as a
    progress line, healthy or not."""
    if fields is None:
        return False, "not found in shcluster-status output"
    unmet = {
        name: fields.get(name, "<missing>")
        for name, expected in _REQUIRED_HEALTHY_FIELDS.items()
        if fields.get(name) != expected
    }
    description = "  ".join(f"{name}={fields.get(name, '<missing>')!r}" for name in _REQUIRED_HEALTHY_FIELDS)
    return not unmet, description


@dataclass(frozen=True)
class SyncReport:
    """Result of sync_problems: (hostname, why) pairs. needs_resync is what
    `splunk resync shcluster-replicated-config` is for; not_up is a member that is
    registered and in sync but not Up (stopped/restarting) - a different problem the
    resync does not address."""

    needs_resync: tuple[tuple[str, str], ...] = ()
    not_up: tuple[tuple[str, str], ...] = ()

    @property
    def ok(self) -> bool:
        return not self.needs_resync and not self.not_up


def sync_problems(members: dict[str, dict[str, str]], hostnames: Iterable[str]) -> SyncReport:
    """Compare the captain's view of the cluster (parse_shcluster_members of `splunk
    show shcluster-status --verbose`) against the hostnames that SHOULD be members.
    A hostname lands in needs_resync when the cluster does not list it at all (never
    registered with the captain: the signature of prdrmlbbspksh03 on 2026-11-19,
    "not found in shcluster-status output") or lists it with out_of_sync_node != 0.
    A listed, in-sync member whose status is not Up lands in not_up. Deliberately does
    not look at restart_required: that is a pending restart, not a sync problem."""
    needs_resync: list[tuple[str, str]] = []
    not_up: list[tuple[str, str]] = []
    for hostname in hostnames:
        fields = find_member(members, hostname)
        if fields is None:
            needs_resync.append((hostname, "not listed by the captain (not registered)"))
            continue
        out_of_sync = fields.get("out_of_sync_node", "<missing>")
        if out_of_sync != "0":
            needs_resync.append((hostname, f"out_of_sync_node={out_of_sync!r}"))
            continue
        status = fields.get("status", "<missing>")
        if status != "Up":
            not_up.append((hostname, f"status={status!r}"))
    return SyncReport(needs_resync=tuple(needs_resync), not_up=tuple(not_up))


def parse_member_info(output: str) -> dict[str, str]:
    """Parse `splunk list shcluster-member-info` output - this is always the one
    running member's own info (not a multi-member report like shcluster-status), so
    no section-splitting needed, just a flat set of `field:value` lines, e.g.
    'active_historical_search_count', 'active_realtime_search_count'. Observed live
    (2026-10-22) as tight 'key:value' with no padding spaces, unlike
    shcluster-status's right-aligned 'key : value' tables - the regex tolerates
    either spacing so it isn't tied to that one observation."""
    output = normalize_line_endings(output)
    return {
        key: value.rstrip()
        for key, value in re.findall(r"^\s*(\w+)\s*:\s*(.*)$", output, re.MULTILINE)
    }


def scheduling_active(fields: dict[str, str]) -> tuple[bool, str]:
    """Returns (active, description) for whether this member shows any active
    historical search - from parse_member_info's output. This is a different signal
    than member_health: member_health only confirms basic shcluster replication/
    membership status, not whether the search scheduler's delegation pool has
    actually accepted this member back. A real incident (2026-10-22) showed a member
    pass member_health cleanly (status=Up, in sync, no restart required) while the
    captain's delegated scheduled-search jobs to it kept failing for hours with
    "Remote Scheduler is not ready to receive jobs... requisite pool members have not
    joined" - member_health has no visibility into that failure mode at all."""
    raw = fields.get("active_historical_search_count")
    if raw is None:
        return False, "active_historical_search_count missing from output"
    try:
        count = int(raw)
    except ValueError:
        return False, f"active_historical_search_count={raw!r} (not a number)"
    return count > 0, f"active_historical_search_count={count}"
