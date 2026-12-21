"""Per-role action sequence templates, with per-host overrides.

The Excel plan models "Stop application Group N" and "Start application Group N" as two
*separate* steps, often far apart in time and gated by their own (possibly cross-team)
dependencies - the OS patching itself happens between them, outside this tool. So each
role exposes a STOP half and a START half independently, rather than one bundled
stop->patch->start sequence:

  - stop_pre_group:    once per group, before any node's stop_per_node runs (e.g. cluster-
                       wide captain transfer to the other site).
  - stop_per_node:     per node, triggered by the Excel "Stop application Group N" step.
  - stop_post_group:   once per group, after every node's stop_per_node has finished.
  - start_pre_group / start_per_node / start_post_group: mirror image, triggered by the
                       Excel "Start application Group N" step.

A systemd override (drop-in) file now holds the customizations that used to be edited
directly into the unit, so `splunk enable boot-start -systemd-managed 1 ...` regenerating
the unit template no longer loses anything - no more backup/restore of the unit file
around it.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum

from auto_patchinator.actions.types import Action, ActionKind, ExpectStep, Identity
from auto_patchinator.executor.splunk_cli import RESYNC_SUBCOMMAND

SPLUNK_BIN = "/opt/splunk/bin/splunk"
SPLUNK_BIN_INDEXER = "/splunkdata/splunk/bin/splunk"

# Shared scratch directory present on every node - used to stash the crontab backup
# made during the stop half, restored during the start half.
APPLHOME_DIR = "/appl/home/splunk"
CRONTAB_BACKUP = f"{APPLHOME_DIR}/crontab.backup"


class NodeRole(str, Enum):
    DEPLOYER = "deployer"
    INDEXER = "indexer"
    FORWARDER = "forwarder"
    SEARCH_HEAD_SIMPLE = "search_head_simple"
    SEARCH_HEAD_STRETCHED = "search_head_stretched"


SPLUNK_BIN_BY_ROLE = {role: SPLUNK_BIN for role in NodeRole} | {NodeRole.INDEXER: SPLUNK_BIN_INDEXER}


@dataclass(frozen=True)
class RoleSequences:
    stop_pre_group: tuple[Action, ...] = field(default_factory=tuple)
    stop_per_node: tuple[Action, ...] = field(default_factory=tuple)
    stop_post_group: tuple[Action, ...] = field(default_factory=tuple)
    start_pre_group: tuple[Action, ...] = field(default_factory=tuple)
    start_per_node: tuple[Action, ...] = field(default_factory=tuple)
    start_post_group: tuple[Action, ...] = field(default_factory=tuple)


# ---------------------------------------------------------------------------
# Building blocks shared by every role
# ---------------------------------------------------------------------------

def stop_splunk(splunk_bin: str) -> Action:
    return Action(
        name="stop_splunk",
        kind=ActionKind.PLAIN,
        identity=Identity.SPLUNK,
        command=f"sudo {splunk_bin} stop",
        timeout_seconds=900,  # a busy node can take well over the 60s default to shut down
    )


def start_splunk(splunk_bin: str) -> Action:
    return Action(
        name="start_splunk",
        kind=ActionKind.PLAIN,
        identity=Identity.SPLUNK,
        command=f"sudo {splunk_bin} start",
        timeout_seconds=900,  # first start after patching can be slow (migrations, preflight)
    )


def disable_boot_start(splunk_bin: str) -> Action:
    return Action(
        name="disable_boot_start",
        kind=ActionKind.PLAIN,
        identity=Identity.SPLUNK,
        command=f"sudo {splunk_bin} disable boot-start",
        note="If this node's splunk user has no sudoers entry for this, rerun as root instead (no sudo).",
    )


def enable_boot_start(splunk_bin: str) -> Action:
    return Action(
        name="enable_boot_start",
        kind=ActionKind.PLAIN,
        identity=Identity.ROOT,
        command=f"{splunk_bin} enable boot-start -systemd-managed 1 -user splunk -group splunk",
        note="Regenerates the systemd unit file from a template - the systemd override drop-in survives this.",
    )


def daemon_reload() -> Action:
    return Action(
        name="daemon_reload",
        kind=ActionKind.PLAIN,
        identity=Identity.ROOT,
        command="systemctl daemon-reload",
    )


def clean_kvstore(splunk_bin: str) -> Action:
    return Action(
        name="clean_kvstore",
        kind=ActionKind.PLAIN,
        identity=Identity.SPLUNK,
        # --answer-yes: without it, splunk interactively confirms ("This action will
        # permanently drop app key/value-store database ... [y/n]?") and this being a
        # PLAIN (non-interactive) action means nothing ever answers it - the command
        # just hangs until the action's timeout, found live against a real
        # search_head_stretched host (2026-09-09; see TODO.md).
        command=f"{splunk_bin} clean kvstore --local --answer-yes",
        note="--answer-yes skips the interactive drop confirmation - a PLAIN action can't answer it.",
    )


# 10 min timeout / 5 min poll interval (operator-specified, 2026-10-22, after a real
# incident): a search head can look fine by basic shcluster membership/replication
# status within minutes of restarting, while the search scheduler's delegation pool
# is still not accepting jobs for it - that gap was observed to persist for hours in
# production (a real incident caught it: "Remote Scheduler is not ready to receive
# jobs... requisite pool members have not joined", _internal sourcetype=scheduler /
# splunkd.log, status=delegated_remote_error). A separate CLUSTER_WAIT action used to
# poll membership health first, then this one for scheduling - merged into just this
# one poll (2026-10-28, operator feedback: two separate per-node wait steps checking
# two different things was overdoing it) since a host that's actually receiving
# delegated scheduled searches is, by definition, already a healthy cluster member -
# scheduling resumed is the stronger signal and implies membership health, so there's
# no need to check the weaker one separately. This poll's own timeout is deliberately
# generous rather than tight; two poll attempts (at 5 min and 10 min) is enough to not
# flag a merely-mid-cycle host as broken.
_SCHEDULER_WAIT_POLL_INTERVAL_SECONDS = 300
_SCHEDULER_WAIT_TIMEOUT_SECONDS = 600


def wait_for_scheduling_resumed(splunk_bin: str) -> Action:
    """Poll this search head's own active_historical_search_count (via `splunk list
    shcluster-member-info -auth`) after it restarts, until it shows at least one
    active search or the timeout elapses - the sole post-restart health gate for
    search heads (see the module-level comment above for why a separate membership-
    only check was removed). Needs Splunk API credentials (SPLUNK_API_USER +
    SPLUNK_API_PASSWORD in .env); forced manual (verify by hand) if they aren't
    configured - see runner/engine.py's is_forced_manual."""
    return Action(
        name="wait_for_scheduling_resumed",
        kind=ActionKind.SCHEDULER_WAIT,
        identity=Identity.SPLUNK,
        poll_interval_seconds=_SCHEDULER_WAIT_POLL_INTERVAL_SECONDS,
        timeout_seconds=_SCHEDULER_WAIT_TIMEOUT_SECONDS,
        note=(
            "Confirm this host is actually receiving delegated scheduled searches "
            "again, not just reporting healthy shcluster membership - "
            f"   {splunk_bin} list shcluster-member-info -auth <user>:<password>\n"
            "Look for active_historical_search_count > 0. If it's still 0 after "
            "waiting: scheduling may just need a bit more time - wait a few more "
            "minutes and re-check by hand; if it's still not scheduling after that, "
            "a full restart of Splunk on this host has been observed to resolve it."
        ),
    )


def backup_crontab() -> Action:
    return Action(
        name="backup_crontab",
        kind=ActionKind.PLAIN,
        identity=Identity.SPLUNK,
        command=f"crontab -l > {CRONTAB_BACKUP}",
        note="Save the current crontab BEFORE deleting it - enable_crontab restores from this file.",
    )


def disable_crontab() -> Action:
    return Action(
        name="disable_crontab",
        kind=ActionKind.INTERACTIVE,
        identity=Identity.SPLUNK,
        script=(
            ExpectStep(send="crontab -r", expect="really delete"),
            ExpectStep(send="yes"),
        ),
        note="splunk user's crontab is aliased to 'crontab -i', deletion needs confirmation.",
    )


def enable_crontab() -> Action:
    return Action(
        name="enable_crontab",
        kind=ActionKind.PLAIN,
        identity=Identity.SPLUNK,
        command=f"crontab {CRONTAB_BACKUP}",
        note="Restore the crontab saved by backup_crontab.",
    )


def wait(seconds: int, reason: str) -> Action:
    return Action(name=f"wait_{seconds}s", kind=ActionKind.WAIT, wait_seconds=seconds, note=reason)


def manual_todo(name: str, note: str) -> Action:
    """Placeholder for steps whose exact command is not known yet (flagged in the plan)."""
    return Action(name=name, kind=ActionKind.MANUAL, note=f"TODO: {note}")


# ---------------------------------------------------------------------------
# Role sequences
# ---------------------------------------------------------------------------

def _default_stop(splunk_bin: str) -> tuple[Action, ...]:
    return (stop_splunk(splunk_bin), disable_boot_start(splunk_bin))


def _default_start(splunk_bin: str) -> tuple[Action, ...]:
    return (enable_boot_start(splunk_bin), daemon_reload(), start_splunk(splunk_bin))


def deployer_sequences() -> RoleSequences:
    return RoleSequences(stop_per_node=_default_stop(SPLUNK_BIN), start_per_node=_default_start(SPLUNK_BIN))


def indexer_sequences() -> RoleSequences:
    # S&R factor wait/check after restart is deferred to v2 - see project plan.
    return RoleSequences(
        stop_per_node=_default_stop(SPLUNK_BIN_INDEXER),
        start_per_node=_default_start(SPLUNK_BIN_INDEXER),
    )


def search_head_simple_sequences() -> RoleSequences:
    # No KVStore clean and no captain handling for the 3-node extra cluster - it does
    # have its own SHC captain/election (confirmed live, 2026-09-16 - see TODO.md),
    # just not one this tool coordinates a transfer/revert around, and whether that
    # captain is static or dynamic doesn't matter, so nothing here checks it.
    # No wait_for_scheduling_resumed either (operator, 2026-11-17): this cluster never
    # runs scheduled searches, so "scheduling resumed" would never become true and the
    # step would just burn its whole timeout on every host.
    return RoleSequences(
        stop_per_node=_default_stop(SPLUNK_BIN),
        start_per_node=_default_start(SPLUNK_BIN),
    )


# Zero live data yet on how long a real cluster-wide election/bootstrap takes to
# settle - starting with the same conservative values as wait_for_scheduling_resumed
# (a similar "cluster needs to converge" operation) and refining after a live
# rehearsal, same as
# STREAMSETS_PIPELINE's poll interval/timeout were tuned after seeing real timings.
_CAPTAIN_POLL_INTERVAL_SECONDS = 15
_CAPTAIN_TIMEOUT_SECONDS = 600
# Pause between the revert's step 1 (election true on every member except the captain)
# and step 2 (the captain itself, then the bootstrap). Operator, 2026-11-23: the revert
# seemed to fail in the last activity, so give the members time to settle first. Not
# verified live that this is what was failing - see TODO.md.
CAPTAIN_REVERT_SETTLE_SECONDS = 90


def captain_transfer_static(new_captain_host: str, cluster_hostnames: tuple[str, ...]) -> Action:
    """Injected once before the first stretched-SH stop in a wave (pre_group). Sets a
    static captain on new_captain_host - a concrete host on the site NOT being patched
    this wave (Inventory.captain_candidate) - before any per-host stop action runs, so
    it's never touched during this wave's whole stop/patch/start cycle. Then polls
    until the whole cluster (asked via new_captain_host itself) confirms the static
    captain is actually in effect. cluster_hostnames is every stretched SH hostname
    across both sites (Inventory.stretched_sh_hostnames()) - "every other member"
    needs to be pointed at the new captain too, run via splunk identity only (no
    admin API credentials needed - edit shcluster-config is a local config change,
    not a REST-auth'd operation, unlike revert's bootstrap step)."""
    return Action(
        name="transfer_captain_static",
        kind=ActionKind.CAPTAIN_TRANSFER,
        identity=Identity.SPLUNK,
        captain_host=new_captain_host,
        cluster_hostnames=cluster_hostnames,
        poll_interval_seconds=_CAPTAIN_POLL_INTERVAL_SECONDS,
        timeout_seconds=_CAPTAIN_TIMEOUT_SECONDS,
        note=f"Set a static captain on {new_captain_host} (on the site not being "
             "patched this wave) and confirm the whole cluster recognizes it before "
             "proceeding.",
    )


def captain_revert_actions(captain_host: str, cluster_hostnames: tuple[str, ...]) -> tuple[Action, ...]:
    """Injected once at the very end of the wave (post_group of the LAST step of the
    plan, after every other start - not right after the last stretched-SH start), as
    separate actions so each part has its own state, retry and skip (operator,
    2026-12-21): re-enable dynamic election on every member except captain_host (the
    host captain_transfer_static pinned), wait CAPTAIN_REVERT_SETTLE_SECONDS, re-enable
    it on captain_host itself, bootstrap from captain_host with the full cluster server
    list so a real election picks the ongoing captain, then poll until a dynamic
    captain is confirmed. Every command takes -auth (Splunk admin API credentials, sent
    via run_plain_with_secret - never a literal command); is_forced_manual routes each
    part to a manual confirmation if they aren't configured, and each note says what to
    do by hand."""
    others = [h for h in cluster_hostnames if h != captain_host]
    common = dict(
        kind=ActionKind.CAPTAIN_REVERT,
        identity=Identity.SPLUNK,
        captain_host=captain_host,
        cluster_hostnames=cluster_hostnames,
        poll_interval_seconds=_CAPTAIN_POLL_INTERVAL_SECONDS,
        timeout_seconds=_CAPTAIN_TIMEOUT_SECONDS,
    )
    actions = []
    if others:
        actions += [
            Action(
                name="revert_election_members", revert_phase="members",
                note=f"Re-enable dynamic election on the {len(others)} members other than {captain_host}: "
                     "as splunk on each, `splunk edit shcluster-config -election true "
                     "-mgmt_uri https://<that member>.sky.local:8089`.",
                **common,
            ),
            Action(
                name="wait_for_members_to_settle", kind=ActionKind.WAIT,
                wait_seconds=CAPTAIN_REVERT_SETTLE_SECONDS,
                note="the members settle before the captain",
            ),
        ]
    servers = ",".join(f"https://{h}.sky.local:8089" for h in sorted(cluster_hostnames))
    actions += [
        Action(
            name="revert_election_captain", revert_phase="captain",
            note=f"Re-enable dynamic election on {captain_host} itself: as splunk, `splunk edit "
                 f"shcluster-config -election true -mgmt_uri https://{captain_host}.sky.local:8089`.",
            **common,
        ),
        Action(
            name="bootstrap_captain", revert_phase="bootstrap",
            note=f"Bootstrap from {captain_host} so a real election picks the ongoing captain: as splunk, "
                 f'`splunk bootstrap shcluster-captain -servers_list "{servers}" -auth <admin>`.',
            **common,
        ),
        Action(
            name="confirm_dynamic_captain", revert_phase="confirm",
            note="Confirm the cluster has a dynamic captain again: `splunk show shcluster-status "
                 "--verbose` reports dynamic_captain : 1.",
            **common,
        ),
    ]
    return tuple(actions)


# A member that just came back can be missing from the captain's list for a few minutes
# (registration took 40-130 s per member on 2026-11-23 and 2026-11-19, longer when all
# ten uploaded at once), so the check re-reads for a short while before it reports a
# problem. Each stretched-SH start already ended with wait_for_scheduling_resumed, so
# this is only a grace period, not a wait for a restart.
_SYNC_CHECK_POLL_INTERVAL_SECONDS = 30
_SYNC_CHECK_TIMEOUT_SECONDS = 180


def shc_sync_check(captain_host: str, cluster_hostnames: tuple[str, ...]) -> Action:
    """Injected once, as a post_group action of the LAST step that starts a stretched
    search head (so every stretched SH is up again), before the end-of-plan captain
    revert. Read-only: asks the cluster (captain_host first, the temporary captain on
    the untouched site; any other member if it does not answer) for
    `splunk show shcluster-status --verbose` and checks that every host in
    cluster_hostnames is listed with out_of_sync_node=0 and status Up. If one is not,
    it FAILS with the resync command to run on that member (operator, 2026-11-23: a
    member that never re-registered stayed outside the cluster for ~4 days and
    `splunk resync shcluster-replicated-config` fixed it) - the failure menu then
    lets the operator run it by hand and retry. The tool never runs the resync
    itself. Needs Splunk API credentials (-auth); forced manual without them, in which
    case this note is the instruction."""
    return Action(
        name="check_shc_sync",
        kind=ActionKind.SHC_SYNC_CHECK,
        identity=Identity.SPLUNK,
        captain_host=captain_host,
        cluster_hostnames=cluster_hostnames,
        poll_interval_seconds=_SYNC_CHECK_POLL_INTERVAL_SECONDS,
        timeout_seconds=_SYNC_CHECK_TIMEOUT_SECONDS,
        note=(
            "Every stretched search head is up again: check that none is out of sync "
            "with the captain, on any member:\n"
            f"   {SPLUNK_BIN} show shcluster-status --verbose -auth <user>:<password>\n"
            "Every member must be listed under Members with status : Up and "
            "out_of_sync_node : 0. A member that is missing from the list, or shows "
            "out_of_sync_node : 1, is outside the cluster (restarting it does not fix "
            "that). Run, as splunk on THAT member:\n"
            f"   {SPLUNK_BIN} {RESYNC_SUBCOMMAND}\n"
            "(add -auth <user>:<password> if it asks), then check again."
        ),
    )


def search_head_stretched_sequences() -> RoleSequences:
    # Captain transfer/revert are injected once per wave (before the first stop / at the end of the last step)
    # by build_run_plan, not repeated per group; so is the SHC sync check (after the last
    # stretched-SH start). clean_kvstore must run before
    # start_splunk, not after - the KV store is cleaned while splunk is still down.
    # It's only needed when the node was down long enough for its local copy to go
    # stale, so the engine asks the operator once per run, the first time it comes up
    # (runner/engine.py's _confirm_kvstore_clean) rather than always forcing it.
    return RoleSequences(
        stop_per_node=_default_stop(SPLUNK_BIN),
        start_per_node=(
            enable_boot_start(SPLUNK_BIN),
            daemon_reload(),
            clean_kvstore(SPLUNK_BIN),
            start_splunk(SPLUNK_BIN),
            wait_for_scheduling_resumed(SPLUNK_BIN),
        ),
    )


def forwarder_sequences() -> RoleSequences:
    return RoleSequences(
        stop_per_node=(backup_crontab(), disable_crontab(), *_default_stop(SPLUNK_BIN)),
        start_per_node=(*_default_start(SPLUNK_BIN), enable_crontab()),
    )


# ---------------------------------------------------------------------------
# Per-host overrides - keyed by hostname, take precedence over the role default.
# ---------------------------------------------------------------------------

# poll interval: a real live stop settled to STOPPED in ~4.6s for an idle test
# pipeline (2026-09-22) - 5s keeps polling cheap without being right on top of that.
# timeout: operator-specified, generous margin over the observed settle time for a
# real pipeline under load.
_STREAMSETS_POLL_INTERVAL_SECONDS = 5
_STREAMSETS_TIMEOUT_SECONDS = 90


def stop_streamsets_pipeline(label: str, pipeline_id: str) -> Action:
    """Stop one StreamSets pipeline via the Data Collector REST API and poll until it
    actually reaches STOPPED (the stop call itself only signals the transition - see
    executor/streamsets_api.py). Runs as splunk - the API is reached over localhost,
    no elevated OS privilege needed, matching the rest of this host's sequence."""
    slug = label.lower().replace(" ", "_")
    return Action(
        name=f"stop_streamsets_pipeline_{slug}",
        kind=ActionKind.STREAMSETS_PIPELINE,
        identity=Identity.SPLUNK,
        pipeline_id=pipeline_id,
        pipeline_label=label,
        target_status="STOPPED",
        poll_interval_seconds=_STREAMSETS_POLL_INTERVAL_SECONDS,
        timeout_seconds=_STREAMSETS_TIMEOUT_SECONDS,
        note=f"Stop the {label} StreamSets pipeline via the Data Collector REST API "
             "and confirm it reaches STOPPED.",
    )


def start_streamsets_pipeline(label: str, pipeline_id: str) -> Action:
    """Start one StreamSets pipeline via the Data Collector REST API and poll until it
    actually reaches RUNNING - mirrors stop_streamsets_pipeline (same async-transition
    reasoning: the start call itself only signals STARTING, it doesn't wait for it)."""
    slug = label.lower().replace(" ", "_")
    return Action(
        name=f"start_streamsets_pipeline_{slug}",
        kind=ActionKind.STREAMSETS_PIPELINE,
        identity=Identity.SPLUNK,
        pipeline_id=pipeline_id,
        pipeline_label=label,
        target_status="RUNNING",
        poll_interval_seconds=_STREAMSETS_POLL_INTERVAL_SECONDS,
        timeout_seconds=_STREAMSETS_TIMEOUT_SECONDS,
        note=f"Start the {label} StreamSets pipeline via the Data Collector REST API "
             "and confirm it reaches RUNNING.",
    )


def _prdmilbbspkfw02_sequences(streamsets_pipelines: tuple[tuple[str, str], ...] = ()) -> RoleSequences:
    """streamsets_pipelines: (label, pipeline_id) pairs - loaded from
    inventory/streamsets_pipelines.yaml by cli.py and threaded through
    build_run_plan/get_role_sequences, not hardcoded here. Defaults to empty only for
    callers (mostly tests) that don't care about this host's StreamSets actions at
    all; a real run always passes the real list."""
    return RoleSequences(
        stop_per_node=(
            backup_crontab(),
            disable_crontab(),
            wait(180, "Allow in-flight cron jobs to finish before touching StreamSets."),
            *(stop_streamsets_pipeline(label, pid) for label, pid in streamsets_pipelines),
            *_default_stop(SPLUNK_BIN),
        ),
        start_per_node=(
            *_default_start(SPLUNK_BIN),
            *(start_streamsets_pipeline(label, pid) for label, pid in streamsets_pipelines),
            enable_crontab(),
        ),
    )


HOST_OVERRIDES = {
    "prdmilbbspkfw02": _prdmilbbspkfw02_sequences,
}

# Hosts where the splunk-level identity cannot be used over SSH at all; every action that
# needs Identity.SPLUNK on these hosts is forced to MANUAL by the run engine.
# Previously prdrmlbbspksh01 and prdrmlbbspkdp01 were listed here, but those are now
# reachable via PAS port 10100 (set in inventory as pas_port: 10100) - not manual-only.
MANUAL_ONLY_IDENTITIES: dict[str, tuple[Identity, ...]] = {}


ROLE_SEQUENCES = {
    NodeRole.DEPLOYER: deployer_sequences,
    NodeRole.INDEXER: indexer_sequences,
    NodeRole.FORWARDER: forwarder_sequences,
    NodeRole.SEARCH_HEAD_SIMPLE: search_head_simple_sequences,
}


def splunk_bin_for(role: NodeRole) -> str:
    return SPLUNK_BIN_BY_ROLE[role]


def get_role_sequences(
    hostname: str, role: NodeRole, streamsets_pipelines: tuple[tuple[str, str], ...] = ()
) -> RoleSequences:
    if hostname in HOST_OVERRIDES:
        return HOST_OVERRIDES[hostname](streamsets_pipelines)
    if role == NodeRole.SEARCH_HEAD_STRETCHED:
        return search_head_stretched_sequences()
    return ROLE_SEQUENCES[role]()


# Plain-language "why" per action name - shown as hover help in the GUI and on the
# terminal's manual-confirmation prompt. (Was the manual guide's _GUIDE_DESCRIPTIONS
# before 0.2 removed that mode.)
ACTION_DESCRIPTIONS: dict[str, str] = {
    "stop_splunk": "Stop the Splunk process cleanly before the OS is patched.",
    "start_splunk": "Start Splunk again now that the OS has been patched.",
    "disable_boot_start": (
        "Unregister Splunk from systemd boot so the patch reboot comes back up without Splunk."
    ),
    "enable_boot_start": (
        "Re-register Splunk with systemd. This regenerates the unit file from a template, but "
        "the systemd override drop-in holds the customizations so nothing is lost."
    ),
    "daemon_reload": "Make systemd re-read the regenerated unit file.",
    "clean_kvstore": (
        "Clear the local KV store so it resyncs cleanly from the cluster - done while Splunk "
        "is still down, before starting it back up."
    ),
    "backup_crontab": (
        f"Save the splunk user's crontab to {CRONTAB_BACKUP} BEFORE it gets "
        "deleted - it is restored from this file after patching."
    ),
    "disable_crontab": (
        "Delete the splunk user's crontab so no scheduled jobs fire mid-patching. The "
        "crontab command is aliased to 'crontab -i': answer 'yes' at the confirmation."
    ),
    "enable_crontab": f"Restore the crontab from the {CRONTAB_BACKUP} copy.",
    "wait_for_scheduling_resumed": (
        "Wait until this search head is running scheduled searches again - the proof that it "
        "rejoined the cluster and the captain delegates work to it."
    ),
    "transfer_captain_static": (
        "Pin the stretched cluster's captain to a member on the site that is NOT patched this "
        "wave, so the captaincy never moves while members restart."
    ),
    "revert_election_members": (
        "First half of giving the stretched cluster back its normal captain election once the whole "
        "activity is done: every member except the temporary captain takes part in elections again."
    ),
    "wait_for_members_to_settle": (
        "Give the members time to settle before the temporary captain changes too (the revert once "
        "seemed to fail in its last part without this pause)."
    ),
    "revert_election_captain": "The temporary captain takes part in elections again.",
    "bootstrap_captain": (
        "Start a real election from the temporary captain, so the cluster picks its ongoing captain."
    ),
    "confirm_dynamic_captain": (
        "Make sure the cluster really has a dynamically elected captain again before the activity is closed."
    ),
    "check_shc_sync": (
        "Catch a search head that came back outside the cluster (out of sync, or never "
        "re-registered with the captain) before the activity is closed - a restart does "
        "not fix that, a resync does."
    ),
    "confirm_external_dependencies": (
        "Another team's step must be finished before this one starts - confirm it is."
    ),
    "send_mail": "Tell the wave coordinators this step is done.",
}
