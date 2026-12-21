"""Pre-patch pretest, run by app/session.py before the operator is asked to confirm
a plan (LIVE runs only - --dry-run skips this, since dry-run's whole point is "no SSH
at all"; see DOCUMENTATION.md). Results are reported as CheckSection/CheckLine events
(runner/operator.py) through `emit`, so the terminal and the GUI show the same thing.
Three layers, each gated on the previous being available:

  1. SSH connectivity, splunk identity, scoped to exactly the hosts THIS plan
     touches - not the whole inventory (see plan_hostnames()). Runs up to
     max_parallel_hosts hosts concurrently (reuses --max-parallel-hosts, the same
     knob and PAS-gateway-tolerance caution as automatic-mode patching; default 1,
     sequential) - see executor/connectivity.py.
  2. Same, root identity. Root is provisioned per-request, not always-on (per the
     operator) - a FAIL here is routine on a day root wasn't requested, not
     necessarily a real problem; still worth showing so the operator remembers to
     request it before the actual patching window if root-identity actions are
     needed.
  2b. If this wave touches any search_head_stretched host, splunk-identity
      connectivity to the *rest* of that cluster (both sites) too - not just this
      wave's own site. Captain transfer/revert (still manual - see TODO.md) already
      touches every member cluster-wide, so this matters even before that step is
      automated. Only checks hosts not already covered by step 1; root isn't
      needed here.
  3. If Splunk API credentials are configured (load_splunk_api_credentials() -
     optional; this tool works without them, same as everywhere else that consumes
     them) - for every distinct search-head role present in the plan (stretched and
     search_head_simple are separate Splunk search head clusters, checked
     separately - see _SEARCH_HEAD_ROLES). Run as the splunk identity over the same
     SSH/PAS path as everything else - no root needed for these two, since the
     Splunk admin credentials (not the OS identity) are what authorizes them:
       a. `splunk show shcluster-status --verbose -auth "<user>:<password>"` - who
          the current SHC captain is, and whether election is dynamic or static.
          Static outside of an active wave's captain-transfer window is a red flag -
          most likely a prior wave's captain-transfer was never reverted
          (the end-of-wave revert). Stretched cluster only: the simple (MSO)
          cluster's captain is never touched by a wave, so it is not checked
          (_CAPTAIN_CHECKED_ROLES).
       b. `splunk show kvstore-status --verbose -auth "<user>:<password>"` - this
          search head's own local KV store status.
     `-auth`, not `-u` - confirmed live (2026-09-16, see TODO.md): `-u` silently
     doesn't work as CLI-level auth for `splunk show` and falls back to an
     interactive login prompt even with a correct user:password, regardless of a
     cached session file being present or not. `-auth` is also what
     `captain_revert_actions`' existing manual `bootstrap shcluster-captain`
     instructions already use (actions/sequences.py) - should have cross-checked
     that before guessing `-u`.
     The admin password is never sent as literal command text - see
     SSHConnection.run_plain_with_secret (executor/ssh.py), which sets it via a
     redacted shell-variable send first, so it never appears in logs/run-*.log.
     Requires SPLUNK_API_USER + SPLUNK_API_PASSWORD specifically (not a bare
     SPLUNK_API_TOKEN - the `splunk show` CLI commands above take `-auth user:pass`,
     not a token flag); skipped with a clear message if only a token is configured.

Never aborts the run itself - failures/warnings are reported clearly and the operator
still makes the call at the "Proceed with this plan?" question, consistent with this
tool's warn-don't-abort pattern elsewhere (e.g. the unmapped-rows warning in
app/wave.py).

splunk_show and check_kvstore are public: SKY/tools/captain_switch uses them too.
"""
from __future__ import annotations

import re
from typing import Callable

from auto_patchinator.actions.sequences import SPLUNK_BIN, NodeRole
from auto_patchinator.actions.types import Identity
from auto_patchinator.config.inventory import Inventory
from auto_patchinator.executor.connectivity import STATUS_FAIL, check_connectivity
from auto_patchinator.executor.credentials import Credentials, SplunkApiCredentials
from auto_patchinator.executor.splunk_cli import parse_captain
from auto_patchinator.executor.ssh import SSHConnection
from auto_patchinator.plan.run_plan import RunStepPlan
from auto_patchinator.runner.operator import CheckLine, CheckSection, Event, Message

Emit = Callable[[Event], None]

# search_head_stretched and search_head_simple are two SEPARATE Splunk search head
# clusters in this environment (see DOCUMENTATION.md) - captain status is checked
# once per role present in the plan, not just once overall.
_SEARCH_HEAD_ROLES = (NodeRole.SEARCH_HEAD_STRETCHED, NodeRole.SEARCH_HEAD_SIMPLE)

# Captain/election state is only checked for the stretched cluster: this tool
# transfers/reverts ITS captain during a wave, so a static captain there is a red flag.
# The simple (MSO) cluster's captain is never touched and whether it is static or
# dynamic doesn't matter (operator, 2026-11-17), so there is nothing to check; its KV
# store is still checked.
_CAPTAIN_CHECKED_ROLES = (NodeRole.SEARCH_HEAD_STRETCHED,)


def plan_hostnames(run_plan: list[RunStepPlan]) -> list[str]:
    """Every distinct hostname this plan actually touches, in first-seen order."""
    seen: dict[str, None] = {}
    for step in run_plan:
        for hostname in step.per_host_actions:
            seen.setdefault(hostname, None)
    return list(seen)


def run_pretest(
    run_plan: list[RunStepPlan],
    inventory: Inventory,
    credentials: Credentials,
    gateway_host: str | None,
    gateway_port: int,
    splunk_api_credentials: SplunkApiCredentials | None,
    emit: Emit,
    max_parallel_hosts: int = 1,
) -> bool:
    """Returns True if every check came back clean, False if anything needs the
    operator's attention - never raises, never aborts (see module docstring).

    max_parallel_hosts > 1 checks that many hosts' connectivity concurrently (the same
    knob and PAS-gateway-tolerance caution as the run itself). Only the connectivity
    checks are parallelized; the Splunk API checks query one host per search-head role."""
    hostnames = plan_hostnames(run_plan)
    host_items = [(h, inventory.get(h)) for h in hostnames]
    all_ok = True

    emit(CheckSection(f"Pretest: connectivity, splunk identity ({len(host_items)} host(s))",
                      scope_width=_width(hostnames)))
    all_ok &= _run_connectivity_block(
        host_items, [Identity.SPLUNK], credentials, gateway_host, gateway_port, inventory, emit, max_parallel_hosts
    )

    emit(CheckSection(f"Pretest: connectivity, root identity ({len(host_items)} host(s))",
                      scope_width=_width(hostnames)))
    all_ok &= _run_connectivity_block(
        host_items, [Identity.ROOT], credentials, gateway_host, gateway_port, inventory, emit, max_parallel_hosts
    )

    # Captain transfer/revert touch every member of the stretched cluster (both sites),
    # not just this wave's own site - so splunk-identity reach to the rest of that
    # cluster matters too. Root isn't needed for it. Only hosts the block above did not
    # already cover.
    if any(inventory.get(h).role == NodeRole.SEARCH_HEAD_STRETCHED for h in hostnames):
        extra_hosts = [h for h in inventory.stretched_sh_hostnames() if h not in hostnames]
        if extra_hosts:
            extra_items = [(h, inventory.get(h)) for h in extra_hosts]
            emit(CheckSection(
                f"Pretest: connectivity, splunk identity, rest of the stretched SH cluster "
                f"({len(extra_items)} host(s) not in this wave)",
                note="needed for captain transfer/revert, which touches the whole cluster - "
                     "both sites - not just this wave's own site",
                scope_width=_width(extra_hosts),
            ))
            all_ok &= _run_connectivity_block(
                extra_items, [Identity.SPLUNK], credentials, gateway_host, gateway_port,
                inventory, emit, max_parallel_hosts,
            )

    emit(CheckSection("Pretest: Splunk API checks (captain/election, KV store)"))
    if splunk_api_credentials is None:
        emit(Message(
            "SKIPPED - no Splunk API credentials configured (SPLUNK_API_USER + "
            "SPLUNK_API_PASSWORD in .env). These checks are optional.", "warning",
        ))
    elif not (splunk_api_credentials.username and splunk_api_credentials.password):
        emit(Message(
            "SKIPPED - these checks run `splunk show ... -auth user:password` over SSH, which "
            "needs SPLUNK_API_USER + SPLUNK_API_PASSWORD specifically; only a "
            "SPLUNK_API_TOKEN is configured.", "warning",
        ))
    else:
        by_role: dict[NodeRole, list[str]] = {}
        for hostname in hostnames:
            role = inventory.get(hostname).role
            if role in _SEARCH_HEAD_ROLES:
                by_role.setdefault(role, []).append(hostname)

        if not by_role:
            emit(Message("No search-head-role hosts in this plan - nothing to check."))
        else:
            for role, sh_hosts in by_role.items():
                emit(CheckSection(f"{role.value} ({len(sh_hosts)} host(s))", sub=True, label_width=7))
                if role in _CAPTAIN_CHECKED_ROLES:
                    all_ok &= check_captain(
                        sh_hosts[0], inventory, credentials, gateway_host, gateway_port, splunk_api_credentials, emit
                    )
                all_ok &= check_kvstore(
                    sh_hosts[0], inventory, credentials, gateway_host, gateway_port, splunk_api_credentials, emit
                )

    return all_ok


def _width(hostnames) -> int:
    return max((len(h) for h in hostnames), default=20)


def _run_connectivity_block(
    host_items, identities, credentials, gateway_host, gateway_port, inventory, emit: Emit, max_parallel_hosts=1
) -> bool:
    ok = True

    def on_result(result) -> None:
        nonlocal ok
        emit(CheckLine(result.hostname, result.status, result.detail, label=result.identity.value))
        if result.status == STATUS_FAIL:
            ok = False

    check_connectivity(
        host_items, identities, credentials, gateway_host, gateway_port, inventory,
        on_result=on_result, max_workers=max_parallel_hosts,
    )
    return ok


def splunk_show(
    hostname: str,
    inventory: Inventory,
    credentials: Credentials,
    gateway_host: str | None,
    gateway_port: int,
    splunk_api_credentials: SplunkApiCredentials,
    subcommand: str,
) -> str:
    """Runs `splunk show <subcommand> --verbose -auth "<user>:<password>"` as the
    splunk identity on `hostname` and returns its raw output, with CRLF line endings
    normalized to bare \\n (the PTY-captured output uses \\r\\n throughout - confirmed
    live, 2026-09-16; a regex expecting a line boundary right after some captured text
    silently fails to match if there's a stray \\r in between, which is why this is
    normalized once here rather than patched into every regex downstream).
    The admin password is never sent as literal text - see run_plain_with_secret."""
    host = inventory.get(hostname)
    conn = SSHConnection(
        hostname, Identity.SPLUNK, host.role, credentials,
        pas_gateway=gateway_host,
        port=gateway_port,
        pas_domain_suffix=host.effective_pas_domain_suffix(inventory.pas_domain_suffix),
        pas_port=host.effective_pas_port(inventory.pas_port),
        splunk_su_command=host.splunk_su_command,
        pas_suffixes=inventory.pas_suffixes,
    )
    conn.connect()
    try:
        command = f'{SPLUNK_BIN} show {subcommand} --verbose -auth "{splunk_api_credentials.username}:$AP_SECRET"'
        result = conn.run_plain_with_secret(command, splunk_api_credentials.password, timeout=30)
        if not result.success:
            raise RuntimeError(f"{hostname}: `splunk show {subcommand}` exited {result.exit_code}")
        return result.output.replace("\r\n", "\n")
    finally:
        conn.close()


def check_captain(
    hostname: str, inventory, credentials, gateway_host, gateway_port, splunk_api_credentials, emit: Emit
) -> bool:
    try:
        output = splunk_show(
            hostname, inventory, credentials, gateway_host, gateway_port, splunk_api_credentials,
            "shcluster-status",
        )
    except Exception as exc:  # noqa: BLE001 - surfaced to the operator, not swallowed
        emit(CheckLine(hostname, "FAIL", str(exc), label="captain"))
        return False

    # Field names/format confirmed live (2026-09-16): a right-aligned "key : value"
    # table using the same raw field names as the REST content dict (lowercase,
    # underscored) - not human-prose labels like "Dynamic captain:".
    fields = parse_captain(output)
    captain_label = fields.get("label", "?")
    dynamic_raw = fields.get("dynamic_captain")
    if dynamic_raw is None:
        emit(CheckLine(
            hostname, "WARN",
            f"captain={captain_label}  could not find a 'dynamic_captain :' line in the output - verify "
            "shcluster-status's text format against this Splunk version (raw output below).",
            label="captain", raw=output,
        ))
        return True  # don't fail the pretest on an unrecognized-but-present response, just flag it

    if dynamic_raw.lower() in ("1", "true"):
        emit(CheckLine(hostname, "OK", f"captain={captain_label}  election=dynamic", label="captain"))
        return True
    emit(CheckLine(
        hostname, "FAIL",
        f"captain={captain_label}  election=STATIC - dynamic election is disabled. If no wave is "
        "currently mid-patch, this most likely means a prior wave's captain-transfer was never "
        "reverted (the end-of-wave captain revert) - investigate before proceeding.",
        label="captain",
    ))
    return False


def check_kvstore(
    hostname: str, inventory, credentials, gateway_host, gateway_port, splunk_api_credentials, emit: Emit
) -> bool:
    """One query against a single representative host - `kvstore-status --verbose`'s
    "KV store members:" section already reports every member's replicationStatus
    from that host's own view of the replica set, same "ask any member, get the
    whole cluster's picture" pattern as check_captain. Confirmed live (2026-09-16) -
    this is also how a real, live replication problem on a different member was
    first caught (a member reporting "Down" while every healthy member reports
    "Non-captain KV store member" or "KV store captain")."""
    try:
        output = splunk_show(
            hostname, inventory, credentials, gateway_host, gateway_port, splunk_api_credentials,
            "kvstore-status",
        )
    except Exception as exc:  # noqa: BLE001 - surfaced to the operator, not swallowed
        emit(CheckLine(hostname, "FAIL", str(exc), label="kvstore"))
        return False

    # Anchored to the exact line (not just the substring) - the output also has an
    # "Enabled KV store members:" section earlier, which contains "KV store members:"
    # as a substring but none of these hosts' replicationStatus (only backupInProgress/
    # guid/hostAndPort) - a plain \b-bounded search matches that one first and finds
    # nothing useful. Found live (2026-09-16).
    members_section = re.search(r"^ KV store members:\s*\n(.*?)\Z", output, re.DOTALL | re.MULTILINE)
    if not members_section:
        emit(CheckLine(
            hostname, "WARN",
            "could not find a 'KV store members:' section in the output - verify kvstore-status's "
            "text format against this Splunk version.",
            label="kvstore", raw=output,
        ))
        return True  # don't fail the pretest on an unrecognized-but-present response, just flag it

    # Each member is a tab-indented "host:port" line followed by its own indented
    # key:value block - split on that line pattern to get one block per member.
    blocks = re.split(r"\n\t(\S+:\d+)\n", "\n" + members_section.group(1))
    members = {blocks[i]: blocks[i + 1] for i in range(1, len(blocks) - 1, 2)}
    if not members:
        emit(CheckLine(
            hostname, "WARN",
            "'KV store members:' section was present but empty/unparseable - verify "
            "kvstore-status's text format against this Splunk version.",
            label="kvstore", raw=output,
        ))
        return True

    ok = True
    for member, block in members.items():
        status_match = re.search(r"replicationStatus\s*:\s*(.+)", block)
        status = status_match.group(1).strip() if status_match else "?"
        # Both observed-healthy values ("Non-captain KV store member", "KV store
        # captain") contain "captain" - anything else (e.g. "Down") doesn't.
        healthy = "captain" in status.lower()
        emit(CheckLine(member, "OK" if healthy else "FAIL", f"replicationStatus={status!r}", label="kvstore"))
        if not healthy:
            ok = False
    return ok
