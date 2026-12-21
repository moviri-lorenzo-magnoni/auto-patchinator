# CLAUDE.md

Guidance for Claude Code in this repository. History is in `CHANGELOG.md`, open work in `TODO.md`, the full manual
(incidents and live findings included, §13) in `DOCUMENTATION.md`.

## What this is

A tool that runs the Splunk BB team's part of the monthly patch wave. It reads the wave's Excel plan, keeps the team's
steps (rows whose `Gruppo_referente` matches `--team-filter`: "AOM Sky CSO", "AOM Splunk Broadband" or "Splunk
Broadband", the author is not consistent), orders them, resolves each to per-node stop/disable/enable/start actions and
runs them over SSH through the PAS/CyberArk gateway. Full-auto only (since 0.2): it pauses for manual steps, the KV store
question (once per run) and failures. Two front ends drive the same run: the terminal and a local browser GUI.
Python 3.10+. Production only (0.2 dropped the test environment; an inventory with `environments:` or a host
`environment:` key is refused).

## Commands

```bash
source .venv/bin/activate && pip install -e ".[test]"
auto-patchinator run [--excel plan.xlsx] [--dry-run [--dry-run-seconds 10]] [--max-parallel-hosts N]  # LIVE unless --dry-run
auto-patchinator check-connectivity [--identity splunk|root|all] [--hosts H ...]  # read-only
auto-patchinator health-check [--group search-heads|forwarders|indexers|full]     # read-only, report in reports/
auto-patchinator gui [--port 8765] [--no-browser]                                # 127.0.0.1 only, token in the link
python -m pytest                       # whole suite; python -m pytest tests/test_run_plan.py -k captain
```
Run from the repository root: `inventory/hosts.yaml`, `plans/`, `state/`, `reports/`, `logs/` and `.env` are cwd-relative.
Without `--excel` the terminal offers `plans/*.xlsx`. No linter.

**Before every commit, the whole unit-test suite must pass (operator, 2026-11-18).** Run `.venv/bin/python -m pytest`
(the full suite) and commit only on a fully green run; if anything fails, fix it or report it. When the working tree
holds uncommitted work that is not part of the commit, run the tests on the staged tree instead
(`git checkout-index -a --prefix=<scratchpad>/staged_tree/`, then `python -m pytest` there).

## Architecture

**Plan pipeline** (`app/wave.py:prepare_wave` runs it; `describe_plan` turns the result into plain data for the UIs):
1. `plan/excel_parser.py` reads the "Plan" sheet into `RawStep`s (headers verbatim, "Dependancy" typo included).
2. `plan/action_mapping.py` keeps team rows and parses verb + group numbers from `Nome`; unparseable rows come back
   separately as warnings, never guessed.
3. `plan/dependency.py` orders steps (Kahn). Dependencies on other teams' steps become `external_dependencies`, shown as
   a manual "confirm the other team finished" action.
4. `plan/wave_mapping.py` reads group to host from the "List Host NO IT" sheet and keeps the hosts in `hosts.yaml`
   (`config/inventory.py`: role, site, PAS overrides, CyberArk-GUI-only identities). A workbook that does not match the
   expected sheets fails with an actionable `WaveError`.
5. `plan/run_plan.py` combines it with `actions/sequences.py` into `RunStepPlan`s: pre-group, per-host and post-group
   actions, and injects the captain transfer, the SHC sync check and the captain revert.

**Running** (`app/session.py:RunSession`, the one flow both front ends use): LIVE only, the pretest (`preflight.py`:
SSH reach of the plan's hosts and the stretched SHC, then captain/election and KV store status when Splunk API
credentials exist; never aborts) -> `Operator.confirm_proceed` ->
resume an incomplete run of the same plan and mode (`store.state_matches_plan`, `RunState.dry_run`; dry runs keep
their state in `state/dry-run/`, apart from LIVE; a mismatched one is replaced) -> only that run's
state file is kept -> `runner/engine.py:RunEngine` -> after a stop, keep or discard the progress -> markdown report.

**Engine and operators.** `RunEngine` never prints or reads input: it emits events and asks questions through an
`Operator` (`runner/operator.py`: event dataclasses, answer enums, `failure_details`). Every connection the
engine opens is wrapped (`_RecordingConnection`) so each command an action sends becomes a `CommandRun` event
(start and end, output cleaned, secrets masked): the GUI's action detail panel. Front ends:
- `ui/terminal.py:TerminalOperator`: the console (0.1's automatic-mode look, with a "still running (Ns)" line every
  30 s while several hosts run).
  One console lock serializes output and prompts: while a host waits on an answer the others keep working and only
  their output queues. Input is never masked (operator preference). The pre-run prompts (missing `.env` fields, PAS
  login, which plan) live there too.
- `ui/web/`: `server.py` (FastAPI; 127.0.0.1 only, session token: `?t=` then an HttpOnly SameSite=Strict cookie for
  reads, the `X-AP-Token` header for every change, Host header checked, strict CSP; one activity at a time, 409
  otherwise) and `web_operator.py` (`WebOperator`: questions become cards, several may be open at once; Stop answers
  the open run questions with their safe choice and still asks whether to keep the progress; server shutdown keeps it.
  `EventLog`: numbered events behind the SSE stream, replayable from `Last-Event-ID`). `static/`: one page, vanilla JS,
  no CDN; every element is built with textContent (host output is never parsed as HTML).
Inside a step: pre-group actions, then hosts (`--max-parallel-hosts`, default 3, via `ThreadPoolExecutor`; one host or
N=1 runs sequentially), then post-group actions, which are always sequential. One SSH connection per (host, identity)
is reused for a host's actions within a step (`_HostConnections`), never across steps (another team may reboot the host
in between). A stop (`request_stop` or a QUIT answer) starts no new action; actions in flight finish. State is saved
after every transition; `history` keeps every superseded failed attempt (the report prints them).

**Read-only checks** (`app/checks.py`): `run_connectivity_check` (`executor/connectivity.py`) and `run_health_check`,
whose registry is `healthcheck/checks.py:GROUPS` (search heads: membership, captain/election on the stretched cluster,
scheduling on the stretched cluster, KV store sync; forwarders: up; indexers: membership, search/replication factor via
`prdmilbbspkdp01`, the indexer cluster manager).

**Public helpers used by `SKY/tools`** (btool, nodefs, captain_switch): `config.paths.resolve_inventory_path`,
`Inventory.pas_gateway_address()`, `preflight.splunk_show` / `check_kvstore`, `RunEngine.execute_action`,
`ui.terminal.TerminalOperator`. Keep their signatures, or update the tools and run their tests
(`python -m unittest discover -s tools/<name>/tests` from the SKY root with this venv).

## Action model (`actions/`)

- `types.py`: `Action` kinds `PLAIN`, `INTERACTIVE`, `MANUAL`, `WAIT`, `SCHEDULER_WAIT`, `STREAMSETS_PIPELINE`,
  `CAPTAIN_TRANSFER`, `CAPTAIN_REVERT`, `SHC_SYNC_CHECK`; identity `splunk` or `root`; validation in `__post_init__`.
- `sequences.py` is the domain core. Every role (deployer, indexer, forwarder, search_head_simple,
  search_head_stretched) has separate STOP and START halves (OS patching happens in between, outside the tool), each
  with pre-group / per-node / post-group phases. `ACTION_DESCRIPTIONS` holds the plain-language "why" per action.
- The stretched SH start ends with `wait_for_scheduling_resumed` (`SCHEDULER_WAIT`, 10 min timeout, 5 min poll,
  `active_historical_search_count > 0`), the only post-restart health gate. The MSO (simple) cluster has none: it never
  runs scheduled searches. On timeout it suggests re-checking by hand, never an automatic restart.
- `HOST_OVERRIDES` replaces a host's sequence: `prdmilbbspkfw02` stops/starts every StreamSets pipeline in
  `inventory/streamsets_pipelines.yaml` around Splunk (REST via `executor/streamsets_api.py`, polled to
  STOPPED/RUNNING). `MANUAL_ONLY_IDENTITIES`: CyberArk-GUI-only identities.
- Captain: `transfer_captain_static` before the first stretched-SH stop (static captain on the site not patched,
  `Inventory.captain_candidate`, every other member pointed at it, then polled); `check_shc_sync` after the last
  stretched-SH start (fails with the `splunk resync shcluster-replicated-config` command to run; never runs it itself);
  the captain revert at the very end of the plan, five separate actions (`captain_revert_actions`, each with its own
  state, retry and skip): `revert_election_members` (every member but the temporary captain), the 90 s
  `wait_for_members_to_settle`, `revert_election_captain`, `bootstrap_captain` (from the temporary captain),
  `confirm_dynamic_captain` (polled). Tests set the settle to 0 (`tests/conftest.py`).
- `is_forced_manual` (engine): an automatable action becomes manual without the API credentials it needs, or when an
  identity it needs is CyberArk-GUI-only on a host involved.

## SSH layer (`executor/ssh.py`)

One persistent PTY shell per (host, identity), not `exec_command`: `sudo su -` and some commands prompt. The PAS login
encodes the identity in the username (`<user>@pas.prd.spk[.root]@<host>`, optional `#PORT`), then `su`s with the same
password. Completion and exit codes use a `PS1` marker plus an `AP_EXIT_CODE` echo. `connect()` retries transient
handshake errors 5 times with exponential backoff and jitter; authentication and host-key errors fail at once.
`DryRunConnection` serves `--dry-run`: in a dry run the engine ignores the factory it is given and sends every
command there, so a dry run never reaches a node and still reports (`CommandRun`) every command a live run would send. Every run logs at DEBUG to `logs/run-<id>.log` (one file at a time, the newest
3 kept), passwords redacted on both the send and the read side.

## Invariants and cautions

- **Never hardcode or log a password.** The Splunk admin password (`-auth`, `bootstrap shcluster-captain`), the
  `SPLUNK_API_*` and `STREAMSETS_API_*` values live in `.env` only, are sent with `run_plain_with_secret` (shell variable,
  redacted in the audit log) and redacted in `__repr__`. The GUI never returns a secret to the page.
- `*.xlsx`, `state/`, `reports/`, `logs/` and `.env` are gitignored and sensitive: never commit or echo their contents.
- Start order: `enable boot-start` -> `daemon-reload` -> `start`; a systemd drop-in keeps the node customizations.
  Stretched SH: `clean_kvstore` runs before `start`, while Splunk is down, and only if the operator says so (asked once
  per run).
- Actions are idempotent; a resume re-runs whatever is not SUCCESS or SKIPPED.
- Windows-native: no POSIX-only stdlib (`pty`, `fcntl`, `termios`, `os.fork`), no local shell-outs. Every SSH command
  is a string for the remote Linux hosts.
- The GUI binds 127.0.0.1 only. Never add a non-loopback bind, a CORS allowance or a GET that changes state.
- A dry run needs no credentials and no tty (CI runs `echo n | auto-patchinator run --dry-run`).
