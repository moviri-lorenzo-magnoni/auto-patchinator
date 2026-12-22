# auto-patchinator — Full Documentation

This is the in-depth reference for the tool: what it does, how every piece works, how to
configure and operate it, and what is known to be broken or incomplete. It describes
version **0.2.0**. For a quick command cheat-sheet see `README.md`; for guidance aimed at
Claude Code / AI assistants working in this repo see `CLAUDE.md`; for the open backlog see
`TODO.md`; for what changed in each version, and the full history of finished work and
live findings, see `CHANGELOG.md`.

## Table of contents

1. [Purpose and context](#1-purpose-and-context)
2. [Glossary](#2-glossary)
3. [Installation](#3-installation)
4. [Configuration](#4-configuration)
5. [CLI reference](#5-cli-reference)
6. [Architecture: the pipeline](#6-architecture-the-pipeline)
7. [Data model reference](#7-data-model-reference)
8. [Action sequences per role](#8-action-sequences-per-role)
9. [Running a wave (terminal and GUI)](#9-running-a-wave-terminal-and-gui)
10. [The SSH/PAS layer in depth](#10-the-sshpas-layer-in-depth)
11. [State, logging, and reports](#11-state-logging-and-reports)
12. [Testing and CI](#12-testing-and-ci)
13. [Known issues and operational findings](#13-known-issues-and-operational-findings)
14. [Troubleshooting](#14-troubleshooting)
15. [Repository map](#15-repository-map)
16. [Roadmap](#16-roadmap)

---

## 1. Purpose and context

Sky ITA's Broadband & Talk monitoring platform runs on Splunk. Every month, a
company-wide OS patching wave touches every server in the estate — including the
Splunk nodes owned by our team (referred to throughout the code and this doc as simply
"our team" or "the Splunk BB team"). The Excel's `Gruppo_referente` label for our rows
isn't consistent month to month — seen so far as "AOM Sky CSO", "AOM Splunk Broadband",
and "Splunk Broadband" — so `--team-filter` matches any of those (see [§5](#5-cli-reference)).

Each wave is described by a **Vulnerability Plan Excel file** produced by IT-SA (the
security/patching coordination team). It lists, in dependency order, every step of the
wave across *every* team involved — Splunk is just one of many rows. Our team's rows
say, in free text, things like "Stop application: ... Group 3" or "Start application: ...
Group 1" — these correspond to stopping/starting Splunk on a specific subset ("group")
of our nodes, timed around the OS patch reboot that IT-SA performs *outside* this tool.

Before this tool existed, an operator had to manually:
1. Read the Excel, find our rows, work out the order and which hosts are in which group.
2. SSH to each host (through a PAS/CyberArk gateway — direct SSH isn't allowed).
3. Run the right stop/start commands, in the right order, as the right user (`splunk`
   or `root`), remembering several host-specific quirks (different Splunk binary path
   on indexers, crontab handling on forwarders, systemd unit regeneration quirks, a
   StreamSets pipeline on one node, a stretched search-head cluster's captain election...).
4. Track progress by hand and improvise if something failed mid-wave.

`auto-patchinator` automates steps 1–3 (parsing, ordering, and — when live — executing)
and structures step 4 (progress tracking, resume-after-crash, reporting). It does **not**
replace the operator: a run goes through the whole plan by itself but stops for every
manual step (other teams' dependencies, the mail, anything it cannot do safely on a given
host), for the KV store decision and for every failure, and the cluster-wide captain
changes always keep a manual fallback (see [§9](#9-running-a-wave-terminal-and-gui)).

**Who this is for:** whoever is running the monthly Splunk BB patch wave, and whoever
maintains this tool between waves. Written assuming you know what Splunk and SSH are,
but not assuming familiarity with PAS/CyberArk or this specific Sky infrastructure.

---

## 2. Glossary

| Term | Meaning |
|---|---|
| **Wave** | One monthly patching cycle, described by one Vulnerability Plan Excel file. |
| **Group** | A named subset of our team's hosts within a wave (e.g. "Group 1"), stopped/started together. Group membership is read from the Excel's host sheet, not fixed month to month. |
| **Step** (Excel) | One row of the Plan sheet — could belong to any team, not just ours. Has a numeric `Step` id and zero or more `Dependancy` step ids it waits on. |
| **PAS / CyberArk** | The company's Privileged Access Security gateway. All SSH to the Splunk nodes is proxied through it; you never SSH directly to a node. See [§10](#10-the-sshpas-layer-in-depth). |
| **Identity** | Which user you become on the target host after logging in via PAS: `splunk` or `root`. Encoded directly in the PAS login username. |
| **su** | After the PAS login, the tool still runs `sudo su - splunk` (or `root`, or an indexer-specific variant) to actually become that user on the target host. |
| **shcluster / captain** | Splunk's search-head clustering feature. The stretched search-head cluster spans two physical sites (Milano and Roma) with one node acting as "captain" at a time. Captain transfer/revert around a wave is automated, with a manual fallback when Splunk API credentials aren't set — see [§8](#8-action-sequences-per-role). |
| **KV store** | Splunk's built-in key-value store, cleaned locally on stretched search heads while Splunk is still down (before it's started back up) so it resyncs cleanly from the cluster. |
| **boot-start** | Splunk's systemd integration (`splunk enable/disable boot-start`). Regenerates a systemd unit file from a template; a systemd override (drop-in) file holds each node's customizations so nothing is lost — see [§8](#8-action-sequences-per-role). |
| **Dry-run** | `--dry-run` (or "Dry run" in the GUI): simulates every action (no SSH at all) so you can sanity-check a resolved plan safely. |
| **Operator** | Whatever drives a run and answers its questions: the engine sends it every event and asks it every question (manual steps, failures, the KV store, proceed/resume/keep progress). Two implementations, the terminal's and the GUI's. See [§6.8](#68-runnerenginepy-and-runneroperatorpy). |
| **Run session** | One wave run end to end (pretest, confirm, resume, engine, keep or discard the progress, report): the same code path whether the terminal or the GUI drives it. See [§6.9](#69-app-wave-session-checks). |
| **GUI** | `auto-patchinator gui`: a local web page (127.0.0.1 only) that runs a wave, the health check and the connectivity check, and edits the `.env` logins. See [§9](#9-running-a-wave-terminal-and-gui). |
| **Role** | One of `deployer`, `indexer`, `forwarder`, `search_head_simple`, `search_head_stretched` — determines which action sequence a host gets. Configured per host in `inventory/hosts.yaml`. |

---

## 3. Installation

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e .          # installs the auto-patchinator console script
pip install -e ".[test]"   # also installs pytest and httpx, for running the test suite
```

Requires Python 3.10+. Runtime dependencies: `openpyxl` (Excel), `PyYAML` (inventory),
`paramiko` (SSH), `python-dotenv` (`.env` loading), `fastapi` + `uvicorn` (the local web
GUI, `auto-patchinator gui`). Minimum versions are declared in `pyproject.toml`. The test
extra adds `pytest` and `httpx` (FastAPI's `TestClient`, used by the GUI tests, needs it).

Works from any Linux host or WSL that has network access to the PAS gateway — no agent
needs to be installed on the target Splunk nodes themselves. The GUI needs nothing more
than a browser on the same machine: it is served on `127.0.0.1` only.

### Installing on native Windows (no WSL)

If you're on **WSL**, ignore this whole section — it's a real Linux userspace, so the
commands at the top of [§3](#3-installation) already work as written.

For native Windows (PowerShell) the tool works identically — it's pure Python with
cross-platform dependencies, no POSIX-only code anywhere in it (no `pty`/`fcntl`/
`termios`, no shelling out to Unix tools), and every SSH command it sends is a *string*
addressed to the remote Linux Splunk hosts (`/opt/splunk/bin/splunk stop`,
`sudo su - splunk`, etc.) — those paths live on the target servers, not on your
machine, so they don't care which OS is running the tool. Only the setup steps differ,
below.

**1. Install Python 3.10 or later.** Get it from
[python.org/downloads](https://www.python.org/downloads/) (or the Microsoft Store).
During setup, tick **"Add python.exe to PATH"** on the first install screen — if you
skip this, `python`/`pip` won't be recognized later and you'll need to re-run the
installer or fix PATH by hand. Verify it worked in a new PowerShell window:

```powershell
python --version
```

**2. Get the code.** Either clone it with Git:

```powershell
git clone https://github.com/moviri-lorenzo-magnoni/auto-patchinator.git
cd auto-patchinator
```

or, if Git isn't installed, download the repo as a ZIP from GitHub (**Code → Download
ZIP**), extract it, and open a PowerShell prompt in the extracted folder.

**3. Create and activate a virtual environment:**

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
```

If PowerShell blocks the activation script with an execution-policy error, either run
`Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass` first, or activate via
`.venv\Scripts\activate.bat` from `cmd.exe` instead. Your prompt should now start with
`(.venv)`.

**4. Install the tool:**

```powershell
pip install -e .
pip install -e ".[test]"   # optional - also installs pytest and httpx, for running the test suite
```

**5. Set up credentials.** You don't need to do this by hand — the first time you run
a live `auto-patchinator run`, it checks `.env` and interactively prompts for anything
missing (`AP_USERNAME`/`AP_PASSWORD` and, optionally, the Splunk/StreamSets API
fields), then saves your answers so you're not asked again. Or start
`auto-patchinator gui` and fill them in on its **Settings** tab (see
[§4.2](#42-credentials-env)). If you'd rather set it up up front:

```powershell
copy .env.example .env
notepad .env
```

`AP_USERNAME`/`AP_PASSWORD` are your own day-to-day Splunk/LDAP login. None of this
tool's terminal prompts mask what you type, on either OS (the GUI's Settings tab masks
password fields, with a Show button). Windows has no `chmod` — NTFS
permissions work differently — so there's no direct equivalent of `chmod 600`; at
minimum keep `.env` under your own user profile (not a shared/network drive) and rely
on the default per-user NTFS permissions there.

**6. Verify the setup** before touching anything live:

```powershell
auto-patchinator check-connectivity   # confirms SSH to every inventory host
auto-patchinator run --dry-run        # simulates a full wave, no SSH at all
```

**7. Run for real:** drop the month's wave Excel into a `plans\` folder (created next
to the project, if it doesn't exist yet) and run `auto-patchinator run` — it finds the
file automatically; see [§5](#5-cli-reference) for every flag. Or run
`auto-patchinator gui`: it opens the page in your default browser (on Windows too) and
lets you pick or upload the plan there; see [§9](#9-running-a-wave-terminal-and-gui).

---

### Notes specific to Windows

**Colors and the animated `...` progress indicator** both auto-disable when stdout
isn't a real terminal, same as on Linux. On a real terminal, **Windows Terminal** and
**PowerShell 7+** render everything correctly out of the box. The legacy `cmd.exe`
console on older Windows builds may not have virtual-terminal processing on by default,
which would show raw escape codes (e.g. `\x1b[32m`) instead of actual color — if that
happens, switch to Windows Terminal (free, Microsoft Store) or set the `NO_COLOR`
environment variable to fall back to plain text.

**WinSSH vs. this tool's own SSH — not the same thing:** when a step has to be done by
hand (a manual step, or an action forced manual on a host), the tool shows the command
to run on the host and the user to run it as, never an `ssh` command line, because the
team connects to hosts by hand via **WinSSH** (a GUI/PuTTY-style client), not a
terminal `ssh` invocation. That's separate from *this tool's* own connection: a live
(non-`--dry-run`) run uses `paramiko` (a pure-Python SSH library) internally to reach
the PAS gateway — it never shells out to `ssh.exe`, WinSSH, or PuTTY, so nothing extra
needs installing; `pip install -e .` is all either OS needs.

Everything else — `run`, `--dry-run`, `check-connectivity`, `health-check`, `gui`, the
state/log/report files, `pytest` — behaves identically on Windows. `gui` opens the page
in the default browser on Windows too (`--no-browser` to only print the link). The one
thing not yet verified there specifically is the CI workflow, which only runs on
`ubuntu-latest` today (see `TODO.md` if a Windows CI job ever becomes worth adding).

---

## 4. Configuration

Three things need to be in place before a run: the **inventory** (who your hosts are),
**credentials** (how you authenticate), and the **wave Excel** (what to do this month).

### 4.1 `inventory/hosts.yaml`

The static, team-maintained source of truth for every host. **Production only** since
0.2: the test environment (the `tst*` hosts) was dropped, so every host in the file is a
production node. This file does **not** change month to month; only the wave Excel
does. It's real data, not a template — this team's host estate is fixed, so unlike
`.env` there's nothing to "start from"; it's tracked in git (no sensitive personal data
in it) and already there from a clone. Its header comment documents every key.

`--inventory` defaults to `inventory/hosts.yaml` if you don't pass it explicitly (the
path is relative to the current directory, so run the tool from the repository root).

**Top-level fields:**

```yaml
stretched_sh_sites: [milano, roma]   # the two sites of the stretched SH cluster
pas_port: 10100                      # appended as #10100 to every PAS login username
pas_gateway: pas.sky.local           # "host" or "host:port" (port 22 if none) - no CLI override, this is the only source
pas_splunk_suffix: pas.prd.spk       # PAS account suffix for the splunk identity
pas_root_suffix: pas.prd.spk.root    # ...for the root identity
```

`pas_domain_suffix` can also be set globally, and `pas_domain_suffix`/`pas_port` can be
overridden per host (below). Without `pas_gateway` the tool warns and SSHes straight to
each node, which PAS-fronted nodes refuse.

**An inventory from before 0.2 is refused.** If the file still has an `environments:`
block, or any host still carries an `environment:` key, loading it fails with an
`InventoryError` that says what to change (the terminal prints it and exits, the GUI
shows it) instead of silently mixing old test hosts into a production host list. To fix
it: move `pas_splunk_suffix`/`pas_root_suffix` to the top level, delete the
`environments:` block, the test hosts and every `environment:` key.

**Per-host fields** (under `hosts:`, keyed by hostname):

| Field | Required | Meaning |
|---|---|---|
| `role` | yes | `deployer` \| `indexer` \| `forwarder` \| `search_head_simple` \| `search_head_stretched` |
| `site` | yes | `milano` \| `roma` — used for stretched-cluster captain transfer logic |
| `pas_domain_suffix` | no | FQDN suffix appended to the hostname in the PAS login username, e.g. `.sky.local`. Roma nodes currently need this; Milano nodes don't. Set to `""` explicitly to suppress a *global* suffix for one host. |
| `pas_port` | no | Overrides the global `pas_port` for this host only. |
| `splunk_su_command` | no | Overrides the default `su` command for the `splunk` identity on this host (the indexers use `sudo su - splunk`, differing from the tool's normal indexer default of `sudo /bin/su - splunk -s /bin/bash`). |
| `manual_identities` | no | List of `splunk`/`root` — identities that **cannot** be used over SSH on this host at all (CyberArk-GUI-only). The engine forces any action needing that identity to manual on that host. Currently empty for every host (see [§13](#13-known-issues-and-operational-findings) — two hosts used to be listed here but are now reachable via `pas_port: 10100`). |

### 4.2 Credentials (`.env`)

```bash
cp .env.example .env
chmod 600 .env
```

You don't strictly need to do this by hand: every live `run` starts by calling
`ui/terminal.py:prompt_missing_env_fields()`, before any Excel/plan work (not for
`--dry-run`, which needs no credentials, and silently not when stdin isn't a terminal,
e.g. CI). It checks `.env` for `AP_USERNAME`, `AP_PASSWORD`, `SPLUNK_API_USER`,
`SPLUNK_API_PASSWORD`, `STREAMSETS_API_USER`, and `STREAMSETS_API_PASSWORD`
(`credentials.ENV_CREDENTIAL_FIELDS` — deliberately excludes `SPLUNK_API_TOKEN`; nothing
in this codebase's actual command paths consumes a bare token, only the
`-auth user:password` form), interactively prompts for anything missing or blank, and
writes the answers back into `.env` (`credentials.save_env_values()`) — creating it from
`.env.example`'s structure (comments included) if it doesn't exist yet, and
`chmod 600`ing it afterwards. This is a one-time prompt per field: once a field is in
`.env`, later runs skip straight past it.

Two fields get extra guidance in the prompt itself: `AP_USERNAME` is hinted to use
*your own* Splunk login (the same one you use day to day) — there's no sensible
default for it. `SPLUNK_API_USER` is hinted to use the Splunk admin account and shows
`[admin]` as a default — press Enter to accept it, since that's virtually always the
right account for the pretest/cluster-health/captain-transfer API checks on this
estate. Every other field has neither a hint nor a default; blank input there just
skips it.

**None of this tool's terminal input is masked** — not this prompt, not the interactive
PAS-login prompt either (`ui/terminal.py:prompt_credentials()` uses plain `input()`, not
`getpass`) — an explicit operator preference: easier to verify what was typed/pasted
than a blind masked prompt, and `.env` itself already isn't visible to anyone without
shell access to this machine.

- `AP_USERNAME` / `AP_PASSWORD` — your own PAS login credentials. If both are set, a
  live run (and `check-connectivity`/`health-check`) skips the interactive prompt
  entirely. The GUI never prompts: a LIVE run, a health check or a connectivity check
  started from the GUI needs both saved in `.env` (its Settings tab says so).
- `SPLUNK_API_TOKEN` / `SPLUNK_API_USER` / `SPLUNK_API_PASSWORD` — consumed by the
  pre-patch pretest's captain/election/KV-store checks, `SCHEDULER_WAIT`'s post-restart
  scheduling poll, the `health-check` subcommand, `CAPTAIN_TRANSFER`/
  `CAPTAIN_REVERT`'s captain-status verification and the SHC sync check (the
  `-auth user:password` form specifically - `SPLUNK_API_USER` +
  `SPLUNK_API_PASSWORD`, not a bare token). Loadable via
  `credentials.load_splunk_api_credentials()`; every feature that needs them degrades
  to a manual step, or a SKIP line for a check (never a hard failure), if they aren't
  set.
- `STREAMSETS_API_USER` / `STREAMSETS_API_PASSWORD` — consumed only by the StreamSets
  pipeline stop/start on `prdmilbbspkfw02` (see [§8](#8-action-sequences-per-role));
  forced manual without them.

**From the GUI (Settings tab).** `auto-patchinator gui` edits the same six fields in a
form. It shows whether each one is saved, the current value of the non-secret ones
(the usernames) and the same hint and default as the terminal prompt (a missing
`SPLUNK_API_USER` starts as `admin`), but **never a saved password**: the server does
not send secrets back to the page, so a password field starts empty, and **leaving any
field blank keeps what is saved**. Saving writes only the fields you changed into
`.env`, in place, the same way as the terminal prompt (created from `.env.example` if
missing, then `chmod 600`), and the running GUI uses the new values straight away. A
value containing a line break is rejected (it would end the `KEY=value` line and slip
another line into `.env`), and so is any field name other than these six. Password
inputs are masked in the browser, with a Show button. The terminal's behaviour is
unchanged.

`.env` is gitignored. **Never commit real credentials, and never hardcode the Splunk
admin password used by `bootstrap shcluster-captain -auth admin:<password>` anywhere in
this repo** — that command is intentionally left as a manual step precisely so the
password only ever gets typed at the live terminal.

### 4.3 The wave Excel file

Gitignored (`*.xlsx`), because it contains real hostnames, phone numbers, and email
addresses. The tool reads two sheets automatically, tolerating naming/layout variation
across waves (see [§6.1](#61-excel_parserpy) and [§6.4](#64-wave_mappingpy) for the exact
alias rules):

- **Plan** (or `Plan`-like) — the full multi-team step list.
- **List Host NO IT** (or similar — matched by substring `"NO IT"`) — group→hostname
  mapping across every team; the tool cross-references this with `hosts.yaml` and keeps
  only the hostnames that are ours.

`--excel` is optional: drop each month's file into a `plans/` directory at the project
root (create it if missing — it's gitignored, same as any `.xlsx`). If `--excel` is
omitted, the tool lists `.xlsx` files there (most recent first) and lets you pick a
number or type a path; if `plans/` is empty, it falls back to the current directory, and
if that's empty too, it just prompts for a path directly (`ui/terminal.py:choose_excel`,
over `config/paths.py:discover_plans`).

The GUI lists the same files. It can also upload a plan into `plans/` (an **Upload
.xlsx** button, or drop the file anywhere on the page): `.xlsx` only, up to 25 MB, a
plain file name, and it asks before replacing a file of the same name. It only ever
runs a plan from that list, never an arbitrary path.

---

## 5. CLI reference

Four subcommands: `run`, `check-connectivity`, `health-check` and `gui`. Run them from
the repository root: `inventory/`, `plans/`, `state/`, `logs/`, `reports/` and `.env` are
all relative to the current directory. `auto-patchinator <command> --help` lists the
flags below.

### `auto-patchinator run`

Runs the wave full-auto (the only run mode since 0.2): every action runs back to back,
and the run pauses only for manual steps, the KV store question and failures (see
[§9](#9-running-a-wave-terminal-and-gui)).

| Flag | Default | Notes |
|---|---|---|
| `--excel PATH` | prompts interactively | See [§4.3](#43-the-wave-excel-file). |
| `--inventory PATH` | `inventory/hosts.yaml` | Errors clearly if the default doesn't exist and nothing was passed. |
| `--team-filter FILTER [FILTER ...]` | `AOM Sky CSO`, `AOM Splunk Broadband`, `Splunk Broadband` | `Gruppo_referente` values to match, case-insensitive. If a future wave uses yet another label and zero rows match, the tool warns and lists every label actually found in the sheet rather than silently resolving to an empty plan. |
| `--dry-run` | off (i.e. **live** by default) | Simulates every action, no SSH, no credentials prompt, no pretest. |
| `--max-parallel-hosts N` | `3` | Run up to `N` hosts' action lists concurrently within a step instead of one at a time (the pretest uses the same `N`). Pass `1` for fully sequential. See [§9](#9-running-a-wave-terminal-and-gui). |
| `--dry-run-seconds S` | `10` | With `--dry-run`: each simulated action takes `S` seconds (0 to 600), so the run looks like a real one; `0` runs them at once. A stop cuts the wait short. Ignored in a LIVE run. |
| `--state-dir DIR` | `state` | |
| `--reports-dir DIR` | `reports` | |
| `--logs-dir DIR` | `logs` | |

**Note the polarity:** a bare `auto-patchinator run` is a **live** run against
**production** (the only environment since 0.2). Add `--dry-run` to simulate.

**Sheet names aren't a CLI option.** The plan sheet must be named `Plan` and the host
sheet `List Host NO IT` - small naming variations are tolerated automatically (incidental
whitespace in `Plan`'s name; any substring match on `"NO IT"`/`"No IT"` for the host
sheet, deprioritizing anything that looks like a stale `_old` copy), but an ambiguous or
genuinely missing sheet raises a clear error telling you the workbook doesn't match the
expected format, rather than guessing which sheet is current.

### `auto-patchinator check-connectivity`

Logs in and runs `whoami` on every host (or a chosen subset), without touching Splunk at
all. The right first thing to run before any live wave, and after any credential
rotation. One line per host and identity (`host  [identity]  STATUS  detail`), then an
`OK / FAIL / SKIP` count. Logs to `logs/run-check-connectivity-<timestamp>.log`.

| Flag | Default | Notes |
|---|---|---|
| `--inventory PATH` | `inventory/hosts.yaml` | Same fallback as `run`. |
| `--identity {splunk,root,all}` | `splunk` | Root is granted per request, so a root FAIL on a day it wasn't requested is routine. |
| `--hosts HOSTNAME [HOSTNAME ...]` | every host in the inventory | Test a subset — useful to avoid hammering the whole fleet, see [§13](#13-known-issues-and-operational-findings). Names not in the inventory are skipped with a warning. |
| `--max-parallel-hosts N` | `1` | Check up to `N` hosts at once (new in 0.2; the default is one at a time). |
| `--logs-dir DIR` | `logs` | |

### `auto-patchinator health-check`

Read-only checks of the cluster state, printed as one line per result
(`scope  [check]  STATUS  detail`, the same format as the pretest) and written to a
markdown report, `reports/healthcheck-<group>-<timestamp>.md`. Nothing on a node is
changed; no wave plan or state file is involved. Asks for the PAS login like `run` (or
takes it from `.env`). The checks that need `-auth` show `SKIP` without Splunk API
credentials.

| Group | Checks |
|---|---|
| `search-heads` | `cluster_membership`; `captain_and_election` (stretched cluster only; a static captain is reported, not failed); `scheduling` (stretched cluster only, the MSO cluster never runs scheduled searches); `kvstore_sync` |
| `forwarders` | `up` |
| `indexers` | `cluster_membership`, `search_replication_factor` — asked once of `prdmilbbspkdp01`, the Milano deployer, which is also the one indexer cluster manager |
| `full` | all of the above |

| Flag | Default | Notes |
|---|---|---|
| `--group {search-heads,forwarders,indexers,full}` | asks interactively | |
| `--inventory PATH` | `inventory/hosts.yaml` | |
| `--logs-dir DIR` | `logs` | Logs to `logs/run-health-check-<timestamp>.log`. |
| `--reports-dir DIR` | `reports` | |
| `--max-parallel-hosts N` | `3` | Hosts checked at once. |

### `auto-patchinator gui`

Starts the local web GUI (FastAPI served by uvicorn) and opens it in the default
browser. The page has four tabs: **Patch wave** (the same run as `run`), **Health
check**, **Connectivity** and **Settings** (the `.env` logins). It prints a link like
`http://127.0.0.1:8765/?t=<token>`: the server listens on `127.0.0.1` only and every
request needs that session token (see [§6.10](#610-ui-terminal-and-web) for the access
rules). Keep the terminal window open while you use it; **Ctrl+C** stops the GUI — a
running wave first finishes the actions in flight and keeps its progress for a resume
(Ctrl+C again forces the exit). How a wave runs from the page: [§9](#9-running-a-wave-terminal-and-gui).

| Flag | Default | Notes |
|---|---|---|
| `--port N` | `8765` | Port on `127.0.0.1`. If 8765 is taken, a free port is picked (the printed link has it); any other port that is taken is an error. |
| `--no-browser` | off | Only print the link, do not open a browser. |
| `--inventory PATH` | `inventory/hosts.yaml` | A missing file fails before the server starts; a file that does not load (e.g. a pre-0.2 inventory) is reported on the page. |
| `--state-dir DIR` | `state` | |
| `--reports-dir DIR` | `reports` | |
| `--logs-dir DIR` | `logs` | |

The run options (dry run or LIVE, hosts at once, team filter) are chosen on the page,
not on the command line. So is the colour theme: **Settings > Appearance** offers
*Auto* (follow the system's light or dark setting), *Light* and *Dark*; the choice is
kept in that browser, not in `.env`.

---

## 6. Architecture: the pipeline

```
Excel (.xlsx)
  │
  ├─► plan/excel_parser.py   ──► list[RawStep]            (whole multi-team Plan sheet)
  │
  ├─► plan/action_mapping.py ──► list[TeamStep], unmapped  (filtered to our team, verb+group parsed)
  │
  ├─► plan/dependency.py     ──► list[OrderedStep]         (Kahn's-algorithm order + external deps flagged)
  │
  └─► plan/wave_mapping.py   ──► {group: (hostnames,)}     (host sheet ∩ inventory)

config/inventory.py          ──► Inventory                 (hosts.yaml, production only)
actions/sequences.py          ──► RoleSequences per host    (stop/start halves, per role)

plan/run_plan.py: build_run_plan(ordered_steps, wave_mapping, inventory)
  ──► list[RunStepPlan]   (pre_group_actions / per_host_actions / post_group_actions per Excel step,
                            captain transfer, SHC sync check and captain revert injected once,
                            send_mail appended to every step)

app/wave.py: prepare_wave()   ──► WavePrep (runs every stage above; warnings returned, not printed)
             describe_plan()  ──► the resolved plan as plain data, for either front end

app/session.py: RunSession.run()
  ──► LIVE only: pretest (preflight.py) → confirm_proceed → resume? → engine
      → keep/discard the progress after a stop → report

runner/engine.py: RunEngine.run()
  ──► walks RunStepPlans in order, full-auto (§9); never prints or reads input:
      events and questions go to an Operator (runner/operator.py):
        ui/terminal.py:          TerminalOperator   ← cli.py (run, check-connectivity, health-check)
        ui/web/web_operator.py:  WebOperator        ← cli.py gui → ui/web/server.py

executor/ssh.py: SSHConnection / DryRunConnection
  ──► one PTY session per (host, identity) through the PAS gateway (§10)

state/store.py    ──► JSON persistence + resume detection + pruning (§11)
reports/report.py ──► markdown report at the end of a run (§11)
```

The plan stages are run by `app/wave.py:prepare_wave`, and a run by
`app/session.py:RunSession`. The two front ends — `cli.py` with `ui/terminal.py`, and
`ui/web/` — are thin: they gather the inputs (which Excel, the credentials), call those
same two, and render the events. That is what keeps a run identical whichever front end
drives it. The read-only checks (`check-connectivity`, `health-check`) don't use the plan
pipeline: see [§6.9](#69-app-wave-session-checks). Each stage below is a separate module
with a narrow, testable responsibility.

### 6.1 `excel_parser.py`

Reads the Plan sheet into a flat `list[RawStep]`. Column names vary across waves
(English vs Italian, suffix-numbered variants like a second "Dependancy" column) —
handled by an alias table (`_COLUMN_ALIASES`) rather than hardcoding one header name.
Notably `Dependancy` is deliberately spelled that way (matches the sheet's own typo),
and also accepts `Dipendenza`/`Dipendenza2`. Rows whose `Step` cell isn't a plain
integer (section labels, "Pre task 1", blank spacer rows) are silently skipped — this is
deliberate, not a bug: those rows carry no step data.

### 6.2 `action_mapping.py`

Filters `RawStep`s down to rows whose `Gruppo_referente` matches the team filter
(case-insensitive), then regex-parses the **verb** (stop/shutdown → `STOP`;
start/restart → `START`) and the **group number(s)** out of the free-text `Nome` column
— because the dedicated `Tipo` column is empty for every Splunk row ever seen. A row
matching the team filter but where the verb or group can't be confidently parsed is
returned separately as "unmapped" and printed as a warning by the CLI — **never silently
guessed**. This is one of the tool's core safety properties: if it isn't sure, it says so
loudly instead of taking a guess that could be wrong.

### 6.3 `dependency.py`

Orders `TeamStep`s using Kahn's algorithm, releasing exactly **one** ready step at a
time (not a whole batch), in ascending step-number order among ties. This detail matters:
the Excel typically models a *rolling* wave — stop group 1 → (OS patch, another team's
step) → start group 1 → stop group 2 → ... — where each start step's only *internal*
(our-team) dependency is a **later** stop step, while its *immediate* real-world
predecessor is an *external* step (someone else's OS-patching row). If dependency
resolution released all "ready" steps in one batch, steps whose only prerequisite is
external would all float to the top together, destroying the intended one-group-at-a-time
rollout and producing a plan that stops/starts every group back to back instead of
rolling through them one at a time waiting on the patch each time. Releasing one step at
a time (lowest Excel step number first) preserves the sequential intent encoded in the
Excel numbering.

Dependencies pointing at steps outside our own team's set become `external_dependencies`
on the resulting `OrderedStep` — these surface later as a mandatory manual "confirm the
other team's step finished" action before the group's own work begins.

### 6.4 `wave_mapping.py`

Reads the group→hostname mapping **directly from the Excel's own host-listing sheet**,
not from a separately-maintained YAML — a design decision made because that sheet
already lists every host across every team for the wave, and duplicating it by hand
every month would just be another place for stale data to hide. Sheet/column naming
varies across waves, handled the same alias-table way as the Plan sheet:

- Sheet found by exact name (`List Host NO IT`) or, failing that, a case-insensitive
  substring match on `"NO IT"`/`"No IT"`.
- Row 0 is a `SUBTOTAL` count formula cell, not data — the real header is row 1.
- Group column: `Group` or `Groups`.
- Hostname: prefers a bare `Hostname` column; falls back to stripping the domain off a
  `Computer` (FQDN) column if `Hostname` isn't present.
- Any host in the sheet that **isn't** also in `hosts.yaml` is silently dropped — the
  sheet lists every team's hosts, and we only want ours.

### 6.5 `config/inventory.py` and `config/paths.py`

Loads `hosts.yaml` (every host in it; there is no environment filtering any more) and
resolves the global/per-host override chain for the PAS domain suffix and port described
in [§4.1](#41-inventoryhostsyaml). A file with an `environments:` block or a host
`environment:` key raises `InventoryError` (a `UserFacingError`, see
[§6.9](#69-app-wave-session-checks)). `Inventory.pas_gateway_address()` splits
`pas_gateway` into `(host, port)` — port 22 when none is given, `(None, 22)` when no
gateway is configured — and is what every SSH path uses (run, pretest, both checks).
`Inventory.other_site(site)` is what powers the stretched-cluster captain-transfer logic
— given the site being patched, it returns the *other* one; `captain_candidate(site)` and
`stretched_sh_hostnames()` pick the temporary captain and list the cluster's members.

`config/paths.py` says where inputs are looked up when no path is given:
`resolve_inventory_path()` (the `--inventory` default, `inventory/hosts.yaml`, with an
actionable error if it is missing) and `discover_plans()` (the `.xlsx` files in `plans/`,
else in the current directory, newest first), shared by the terminal and the GUI.
`resolve_inventory_path()` and `pas_gateway_address()` are public helpers that tools
outside this repo rely on: keep their signatures.

### 6.6 `run_plan.py`

The assembly stage: for every `OrderedStep`, resolves its hosts (`wave_mapping.py`),
looks up each host's role-appropriate action sequence (`sequences.py`), and combines
them into a `RunStepPlan`. Two cross-cutting behaviors are applied afterward across the
*whole* plan, not per step:

- **Captain transfer/revert injection** (`_inject_captain_actions`): if any stretched
  search-head host appears anywhere in the wave, a "transfer captain to the other
  site" action (automated, see [§8](#8-action-sequences-per-role)) is inserted before
  the **first** stretched-SH stop step in the
  whole wave, and a "revert captain to dynamic election" action is appended at the **end
  of the wave** — the post-group actions of the last step of the plan (whatever its
  role, ahead of that step's `send_mail`), not right after the last stretched-SH start,
  so the cluster stays on the static captain until the whole patching activity is done.
  Once per wave, not once per group, since the captain election is cluster-wide, not
  per-group. The same function also injects the read-only SHC sync check
  (`check_shc_sync`) after the last step that starts a stretched search head, ahead of
  the revert.
- **`send_mail` injection** (`_append_send_mail`): every single `RunStepPlan` gets a
  manual "send completion e-mail for this step" action appended as its very last
  post-group action.

Group-level pre/post actions are deduplicated **per role** (or per specifically
overridden host) using a `(kind, role_or_hostname)` key — not by deep-equality of the
generated action sequence, which could differ in incidental ways (e.g. wording) while
still representing "the same role-level thing," so equality-based dedup would
under-deduplicate.

### 6.7 `actions/sequences.py`

The domain-knowledge core — see [§8](#8-action-sequences-per-role) for the full
per-role breakdown. Key structural facts:

- Every role exposes **independent STOP and START halves** (`RoleSequences.stop_*` /
  `start_*`), each with `pre_group` / `per_node` / `post_group` phases. The Excel models
  "Stop Group N" and "Start Group N" as two separate steps, often hours apart, because
  the OS patch/reboot happens *between* them, outside this tool's control — so the code
  mirrors that: there is no single bundled "patch this host" function anywhere.
- `HOST_OVERRIDES` (keyed by hostname) replaces a role's sequence **entirely** for
  special-cased hosts — currently just `prdmilbbspkfw02`, which additionally runs
  StreamSets pipeline stop/start around the normal forwarder sequence.
- `MANUAL_ONLY_IDENTITIES` is a hook for hosts where a given identity can never be used
  over SSH at all (CyberArk-GUI-only) — currently **empty**; two hosts used to be listed
  here but turned out to just need `pas_port: 10100` in the inventory instead of being
  genuinely unreachable.

### 6.8 `runner/engine.py` and `runner/operator.py`

`RunEngine` (`runner/engine.py`, `runner/controller.py`'s `RunController` before 0.2)
runs a resolved plan **full-auto** — see [§9](#9-running-a-wave-terminal-and-gui) for
what the operator sees. It **never prints or reads input**: every event goes to an
`Operator`'s `event()`, and every question is a blocking call on the same `Operator`.
It owns:
- The step loop (`RunEngine.run`): from the saved `current_step` onwards, each step runs
  its pre-group actions (sequential), then the per-host blocks, then the post-group
  actions (sequential barriers). Already SUCCESS/SKIPPED actions are passed over, which
  is what resume relies on. Returns `complete`, or `stopped` after a stop.
- **Connection reuse:** a host's actions within a step share one SSH connection per
  (host, identity) (`_HostConnections`), never carried into another step (another
  team's OS patching may reboot the host between a "Stop" step and its "Start" step).
- **Concurrency:** with `--max-parallel-hosts N` > 1 and more than one host in the step,
  the hosts' blocks run on a `ThreadPoolExecutor` (one worker per host, up to `N`); each
  host's own actions stay in order. State saves are serialized by a lock.
- **Stop:** `request_stop()` (the GUI's Stop, a server shutdown) or a *quit* answer
  starts no new action; actions already in flight finish — nothing is killed mid-SSH.
- **Forced manual** (`is_forced_manual`, also used by `describe_plan` to flag actions in
  the plan preview): an action is done by hand if it is `MANUAL` kind; if it needs the
  Splunk API credentials and they aren't set (`SCHEDULER_WAIT`, `CAPTAIN_TRANSFER`/
  `CAPTAIN_REVERT`, `SHC_SYNC_CHECK`); if it is a StreamSets pipeline action without
  StreamSets credentials; if it is a captain transfer/revert and any cluster member has
  the splunk identity CyberArk-GUI-only (the sync check only when every member does);
  or if the target host lists the action's identity in `manual_identities`.
- **The KV store question:** asked once per run, the first time a `clean_kvstore` comes
  up, under a lock so concurrent hosts never ask twice (the first asks, the others wait
  and apply the same answer).
- **Failures:** a failed attempt is archived in the action's `history`, reported as an
  `ActionFinished` event with the error and the output tail, then `Operator.on_failure`
  decides: retry, mark done, skip or quit.
- **Heartbeat:** while any action is in flight, an `ActionHeartbeat` every 30 s
  (`HEARTBEAT_INTERVAL_SECONDS`); the terminal prints it as a `still running (Ns)` line
  when several hosts run at once, the GUI shows the elapsed time.
- **State:** saved after every status change (`_save_action_state` stamps the real time
  into `updated_at` first).
- **Execution** goes through whatever connection factory it was given (`SSHConnection`
  for live runs, `DryRunConnection` for a dry run) — the engine itself has no idea
  whether it's really touching a host or not. `execute_action()` runs one action on its
  own (no retry, no question) for tools outside a wave, e.g. a standalone captain
  transfer, and for the executor tests.

`runner/operator.py` is the contract between the engine and a front end:
- The **`Operator` protocol**: `event(event)` (must be quick, never blocks) and six
  questions — `confirm_manual` (a manual or forced-manual action: done / skip / quit),
  `confirm_kvstore_clean` (clean / keep / quit), `on_failure` (retry / mark done / skip /
  quit), `confirm_proceed(pretest_ok)`, `choose_resume(run_id, updated_at)` and
  `save_on_quit(run_id)`. The answers are enums: `ManualAnswer`, `KvstoreAnswer`,
  `FailureAnswer`.
- The **event dataclasses** (see the table in [§7](#7-data-model-reference)); each has a
  `type` and `to_dict()`, which is how the GUI streams them as JSON.
- `SilentOperator`: drops events and refuses questions — the engine's default for
  callers that only use `execute_action`.
- `failure_details()`: what an operator sees of a failure, shared by both front ends —
  the error cut at 300 characters and the last 8 non-blank output lines, terminal escape
  codes stripped.

Threading: the engine calls the operator from its worker threads. A question blocks only
the host that asked; other hosts keep running. Whether several questions can be open at
once is the front end's choice: the terminal serializes them behind one console lock,
the GUI shows one card each.

### 6.9 `app/` (wave, session, checks)

The services both front ends call:
- **`app/wave.py`** — `prepare_wave(excel, inventory, team_filter)` runs the whole plan
  pipeline (§6.1–§6.6) and returns a `WavePrep` (the plan plus warnings such as unmapped
  rows or no team rows matched, returned instead of printed). A missing workbook or one
  that doesn't match the expected sheets raises `WaveError`. `describe_plan()` turns the
  resolved plan into plain, JSON-able data (every action with its scope, index, kind,
  identity, whether it's manual or forced manual, and its one-line description from
  `ACTION_DESCRIPTIONS`): the terminal prints it as the plan summary, the GUI draws it as
  the plan preview and the step track.
- **`app/session.py`** — `RunSession.run()` is the one wave-run flow: (1) LIVE only, the
  pretest (`preflight.py`, logged to `logs/run-pretest-<timestamp>.log`); (2)
  `Operator.confirm_proceed`; (3) if an incomplete run of the same mode is saved
  (`run_state_dir`: `state/` for LIVE, `state/dry-run/` for dry runs): offered for resume
  when it matches this plan (`store.state_matches_plan`: same steps, same actions in every
  scope) and was saved in this mode (`RunState.dry_run`), otherwise replaced by a fresh run
  with a warning; (4) only that run's state
  file is kept and the run log is opened; (5) `RunEngine.run()`; (6) after a stop,
  `Operator.save_on_quit` keeps or deletes the state; (7) the markdown report. It
  emits `RunStarted` (with whatever a resumed run had already finished) and
  `RunFinished` (`complete`, `stopped` or `aborted`). It never asks for credentials:
  the front end gathers them first (terminal prompts, GUI settings) and a LIVE session
  without PAS credentials is refused. `request_stop()` cancels before the engine starts,
  or stops the engine after the actions in flight.
- **`app/checks.py`** — `run_connectivity_check()` (over `executor/connectivity.py`, the
  same code the pretest uses) and `run_health_check()` (over the `healthcheck/` registry:
  `healthcheck/checks.py:GROUPS` lists each group's checks, one line per check;
  `healthcheck/report.py` writes the report). Both report through `CheckSection`/
  `CheckLine`/`Message` events (plus `CheckPlan`/`CheckProgress` for the GUI's live table:
  every row listed up front, the health check reporting each check as it ends rather than
  each group), so `check-connectivity`, `health-check` and the GUI tabs
  show the same results. Both only read.

`errors.py` holds `UserFacingError`, the base for errors whose message is written for the
operator (`InventoryError`, `WaveError`, a missing inventory or Excel, a bad option):
library code raises it instead of exiting, the CLI prints the message and exits
non-zero, the GUI shows it on the page. Never a traceback.

### 6.10 `ui/` (terminal and web)

**`ui/terminal.py`** — `TerminalOperator`, the console as an `Operator`, plus the prompts
the CLI asks before a run starts (missing `.env` fields, the PAS login, which Excel, which
health-check group) and the plan summary. Its look is 0.1's automatic mode: a cleared
screen and a `=== Step ... ===` header per step, one line per action with pulsing dots
while a single host runs, start/result line pairs and a `still running (Ns)` line every
30 s when several hosts run at once, a `MANUAL STEP` block with a `why:` line, the red
failure block with the retry menu (see [§9](#9-running-a-wave-terminal-and-gui)). Pretest,
connectivity and health-check results all print as `host  [check]  STATUS  detail`. One
console lock serializes all output and every prompt: while one host waits for an answer,
the others keep working and only their output queues — expected, not a hang. Input is
never masked (see [§4.2](#42-credentials-env)).

**`ui/web/server.py`** — the GUI's FastAPI app, served by uvicorn:
- **Local only:** binds `127.0.0.1`; the port is 8765 unless taken (see [§5](#5-cli-reference)).
- **Session token:** a random token is generated at start and printed in the link
  (`?t=...`). The first page load with it sets an `HttpOnly`, `SameSite=Strict` cookie,
  which is enough for reads (GET). Every change (POST/PUT) needs the token in the
  `X-AP-Token` header itself — a cookie alone is refused, and so is a foreign `Origin` —
  so another web page open in the same browser cannot trigger anything. The `Host`
  header must be `127.0.0.1:<port>` or `localhost:<port>` (against DNS rebinding). Every
  response carries a strict Content-Security-Policy (`'self'` only, no inline script, no
  framing) plus `nosniff`, `no-referrer` and `no-store`. No API docs are served.
- **One activity at a time:** a wave run, a health check or a connectivity check runs
  in a background thread; starting a second one gets `409`. `POST /api/run/stop` stops a
  wave; `POST /api/check/stop` stops a check, through the `stop` event that
  `run_health_check()` and `run_connectivity_check()` take (`CheckContext.stop` and
  `check_connectivity(should_stop=...)` underneath): no new host or check starts.
  Ctrl+C on the server sets the same event.
- **Events:** every event goes into a numbered, in-memory `EventLog`; the page follows it
  over server-sent events (`GET /api/events`) and, after a reload or a dropped
  connection, asks for everything after the last number it saw (`Last-Event-ID`), so it
  rebuilds its view without losing anything. `GET /api/log` returns the same events as
  plain JSON.
- **Plans:** only the files `discover_plans()` lists can be run; uploads are checked
  (name, `.xlsx` signature, 25 MB).
- **Settings:** `GET/PUT /api/settings` — the server says which fields are set but never
  returns a secret; writes go through `credentials.save_env_values()` (see
  [§4.2](#42-credentials-env)).
- **LIVE guard:** `POST /api/run/start` refuses a LIVE run unless the request carries the
  typed confirmation `LIVE` and the PAS login is saved in `.env`.
- **Shutdown** (Ctrl+C): a running wave's open questions are answered safely, the engine
  stops after the actions in flight, the progress is kept for a resume, and the server
  waits for it (a second Ctrl+C forces the exit).

**`ui/web/web_operator.py`** — `WebOperator`, the browser as an `Operator`, and the
`EventLog`. A question becomes a `question` event plus a pending entry; the engine thread
that asked blocks until the page answers (`POST /api/questions/{id}`), and a
`question_answered` event records the answer. Several hosts can wait at once, each with
its own card. **Stop** answers every open run question with its safe choice (quit for a
manual step, a failure or the KV store question; abort for proceed; resume for the
resume question, so saved progress is never thrown away) and gives questions asked after
it the same answer at once — except "keep the progress?", which is still asked. A
**server shutdown** answers that one too, with *keep*. A dry run started from the page
needs no proceed card (starting it was the confirmation); a LIVE run still gets one,
after the pretest.

**`ui/web/static/`** — `index.html`, `app.js`, `app.css`, `theme.js`: one page, plain
JavaScript, no CDN or external resource. Every element is built with `textContent`, so
host output is never interpreted as HTML. Colours are CSS variables in `app.css`: the
light set on `:root`, the dark one on `:root[data-theme="dark"]`. `theme.js` is loaded
blocking in `<head>` (the CSP forbids inline script) and sets `data-theme` before the
first paint, from the choice saved in `localStorage` (`ap-theme`) or else the system's
`prefers-color-scheme`; **Settings > Appearance** sets or clears that choice. Colour is
kept for states (green done, violet your turn, amber a warning, red failed or LIVE, blue
a dry run or running); links, focus, selections and the Stop/Start labels are ink. Only the
server's whitelist of static files is served (`_STATIC` in `server.py`).

### 6.11 `executor/ssh.py`

See [§10](#10-the-sshpas-layer-in-depth) for the full write-up — this is the layer with
the most infrastructure-specific, hard-won detail in the codebase.

### 6.12 `state/store.py`

JSON persistence of a `RunState` (see [§7](#7-data-model-reference)), one file per run
under `state/` (LIVE runs) or `state/dry-run/` (dry runs). `find_incomplete_run` lets the run session detect an interrupted run,
and `state_matches_plan` decides whether it can be resumed with the current plan (state
is index-based, so resuming a run saved for another wave, or by a version that injects
other actions, would mark the wrong actions done). `prune_other_states` deletes every
state file except the currently-active one every time a run starts (see
[§11](#11-state-logging-and-reports)).

### 6.13 `logging_setup.py`

Attaches a DEBUG-level file handler to `logs/run-<id>.log`, capturing plan resolution,
every action attempt (with full command/output), every operator choice, and the *raw*
SSH send/receive traffic (with password sends redacted). **One file at a time:** setting
up a new log detaches the previous one (the pretest's before the run's, or the last
activity's in a long-lived GUI process). `prune_old_logs` keeps only the 3 most recently
modified log files, called automatically every time logging is set up.

### 6.14 `reports/report.py`

Renders a per-run markdown report (`reports/report-<id>.md`) from the same `RunState`
used for resume — a step-by-step record of what happened, with a DONE/FAILED/INCOMPLETE
status per step. Not pruned (unlike state/logs) — kept as a durable record. A run from
the GUI writes the same report, and the page shows it at the end.

### 6.15 `term.py`

ANSI color helpers (`green`/`red`/`yellow`/`bold`) and the animated "..." progress
indicator the terminal shows while a single host's action runs. Both auto-disable when
stdout isn't a real terminal (piped output, `NO_COLOR` env var set) — so logs and
captured output stay clean plain text.

---

## 7. Data model reference

| Dataclass | Module | Purpose |
|---|---|---|
| `RawStep` | `excel_parser.py` | One Plan-sheet row, verbatim. |
| `TeamStep` | `action_mapping.py` | A `RawStep` confirmed to be ours, with parsed `verb` (`ActionVerb.STOP`/`START`) and `groups`. |
| `OrderedStep` | `dependency.py` | A `TeamStep` plus its resolved `external_dependencies`. |
| `Host` | `config/inventory.py` | One inventory entry: role, site, PAS overrides (domain suffix, port), `splunk_su_command`, manual identities. |
| `Inventory` | `config/inventory.py` | The full host set plus global PAS/gateway config; `.get(hostname)`, `.other_site(site)`, `.pas_gateway_address()`, `.pas_suffixes`. |
| `Action` | `actions/types.py` | One idempotent unit of work: `kind` (`PLAIN`/`INTERACTIVE`/`MANUAL`/`WAIT`), `identity`, `command` or `script`, `timeout_seconds` (default 60s; splunk stop/start use 900s). |
| `ExpectStep` | `actions/types.py` | One send/expect pair inside an `INTERACTIVE` action's `script`. |
| `RoleSequences` | `actions/sequences.py` | The six action tuples (`stop_pre_group`/`stop_per_node`/`stop_post_group`/`start_*`) for one role. |
| `RunStepPlan` | `plan/run_plan.py` | One fully-resolved Excel step: verb, hosts, external deps, and the three actions tuples/dict ready to execute. |
| `WavePrep` | `app/wave.py` | `prepare_wave`'s result: Excel path, inventory, team filter, the `RunStepPlan` list and the warnings. |
| `RunOptions` | `app/session.py` | One run's options: `dry_run`, `max_parallel_hosts`, state/reports/logs directories. |
| `Credentials` | `executor/credentials.py` | PAS username/password, held in memory only. |
| `SplunkApiCredentials` | `executor/credentials.py` | Splunk admin user/password (`-auth`) for the pretest, `SCHEDULER_WAIT`, captain transfer/revert, the SHC sync check and `health-check`; the token field is reserved, unused. `repr` redacts them. |
| `StreamSetsApiCredentials` | `executor/credentials.py` | StreamSets Data Collector user/password for the pipeline actions on `prdmilbbspkfw02`. |
| `CommandResult` | `executor/ssh.py` | `exit_code` + raw `output` from one executed command; `.success` is `exit_code == 0`. |
| `ActionState` | `state/models.py` | Persisted status (`pending`/`in_progress`/`success`/`failed`/`skipped`) + output/error for one action, `updated_at` (the real time of the last change) and `history` (every failed attempt a retry or an override superseded). |
| `StepState` | `state/models.py` | The `ActionState`s for one Excel step, keyed by scope (`__pre_group__`, hostname, or `__post_group__`). |
| `RunState` | `state/models.py` | The whole run: `run_id`, `excel_path`, `host_source`, `dry_run` (true, false, or null for files saved before 0.2), step order, `current_step`, and every `StepState`. |

**Run events** (`runner/operator.py`, frozen dataclasses, each with a `type` string; the
engine, the session, the pretest and the checks emit them, the front ends render them):

| Event (`type`) | Sent when |
|---|---|
| `Message` (`message`) | A line of narration, with a level: info, success, warning, error. |
| `StepStarted` (`step_started`) | A step with pending actions begins: step number, verb, label, pending count, a preview of the next step. |
| `ActionStarted` (`action_started`) | An action starts; `animate` says whether a terminal may redraw its line in place (one host running, not a self-reporting action). |
| `ActionHeartbeat` (`action_heartbeat`) | Every 30 s while an action is still running, with the elapsed seconds. |
| `ActionProgress` (`action_progress`) | A progress line from inside a long multi-host action (captain transfer/revert). |
| `ActionFinished` (`action_finished`) | An action ends: `status` success / skipped / failed, `via` executed / manual / operator / declined, elapsed time, error and output tail on failure. |
| `CommandRun` (`command`) | One command an action sent, twice with the same `seq`: when it starts (`running`) and when it ends (`done` with the exit code and the cleaned last 80 lines of output, or `error` when it raised, a failed login included). Carries the attempt and the host it ran on (a captain transfer touches other hosts). The engine wraps every connection it opens (`_RecordingConnection`) and tags commands with the action through a context variable, copied into the captain fan-out's threads. A secret is never in `command` (`$AP_SECRET`) and is masked in the output. The terminal ignores it; the GUI's detail panel shows it. |
| `CheckSection` (`check_section`) | A block of check results starts (pretest, connectivity, health-check group). |
| `CheckLine` (`check_line`) | One check result: scope, status (OK / FAIL / SKIP / WARN), label, detail, and the `section` of the plan it fills in. |
| `CheckPlan` (`check_plan`) | Every row a block of checks will report, (scope, label) pairs, sent before anything runs: the GUI lists them at once. The health check's rows come from `healthcheck.planned_scopes` (the inventory); the indexer rows are a guess, replaced by the peers the cluster manager reports. The terminal prints nothing for it. |
| `CheckProgress` (`check_progress`) | A check (label) or one host (scope) of a block started (`running`: the GUI shows *Checking*) or a check ended (`done`: its rows still empty are dropped). |
| `RunStarted` (`run_started`) | The run's state is chosen: run id, resumed or fresh, dry run or not, and the actions a resumed run had already finished. |
| `RunFinished` (`run_finished`) | The session ends: `complete`, `stopped` or `aborted`, with the report path. |

The GUI adds its own entries to the same stream: `run_plan` (the resolved plan, at the
start of a run), `question` / `question_answered`, and `activity` (an activity started,
finished or failed).

---

## 8. Action sequences per role

Every role's **stop half** and **start half** are independent (see
[§6.7](#67-actionssequencespy)). All timeouts are 60s except `stop_splunk`/`start_splunk`
(900s — a busy node can take a while to shut down, and a first start after patching can
be slow).

### Common building blocks

| Action | Identity | Command | Notes |
|---|---|---|---|
| `stop_splunk` | splunk | `sudo <bin> stop` | |
| `disable_boot_start` | splunk | `sudo <bin> disable boot-start` | If splunk has no sudoers entry for this on a given node, rerun as root (no sudo) instead. |
| `enable_boot_start` | root | `<bin> enable boot-start -systemd-managed 1 -user splunk -group splunk` | **Regenerates** the unit file from a template — a systemd override (drop-in) file holds the node's customizations, so nothing is lost; no backup/restore step needed. |
| `daemon_reload` | root | `systemctl daemon-reload` | |
| `clean_kvstore` | splunk | `<bin> clean kvstore --local --answer-yes` | Stretched search heads only; runs **before** `start_splunk`, while Splunk is still down. `--answer-yes` skips the interactive drop confirmation splunk otherwise asks - without it this hangs until timeout, since a PLAIN action can't answer a y/n prompt (found live, 2026-09-09 - see [§13](#13-known-issues-and-operational-findings)). The operator is asked once per run, the first time it comes up, whether to actually clean it (the answer applies to every search head started in that run) - skip it when the downtime was too short for the local copy to have gone stale. |
| `start_splunk` | splunk | `sudo <bin> start` | |
| `backup_crontab` | splunk | `crontab -l > /appl/home/splunk/crontab.backup` | Forwarders only; must precede `disable_crontab`. |
| `disable_crontab` | splunk | interactive: `crontab -r` → expect `"really delete"` → send `yes` | The splunk user's `crontab` is aliased to `crontab -i`, which asks for confirmation before deleting. |
| `enable_crontab` | splunk | `crontab /appl/home/splunk/crontab.backup` | |

`<bin>` is `/opt/splunk/bin/splunk` for every role except indexers, which use
`/splunkdata/splunk/bin/splunk`.

### Per role

| Role | Stop sequence | Start sequence |
|---|---|---|
| `deployer` | stop → disable boot-start | enable boot-start → daemon-reload → start |
| `indexer` | same as deployer, indexer `<bin>` | same as deployer, indexer `<bin>` (S&R factor wait-and-check deferred to v2, see [§16](#16-roadmap)) |
| `forwarder` | **backup crontab** → disable crontab → stop → disable boot-start | enable boot-start → daemon-reload → start → **restore crontab** |
| `search_head_simple` | same as deployer | same as deployer (no KV-store clean, no captain handling — this is the separate 3-node cluster, not the stretched one) |
| `search_head_stretched` | same as deployer | enable boot-start → daemon-reload → **clean_kvstore** → start (KV store is cleaned while Splunk is still down, not after starting it; the operator is asked once per run whether to actually run it) |

`prdmilbbspkfw02` (host override, replaces the forwarder sequence entirely):
1. `backup_crontab`
2. `disable_crontab`
3. `wait(180s)` — "allow in-flight cron jobs to finish before touching StreamSets"
4. One `STREAMSETS_PIPELINE` stop action per pipeline listed in
   `inventory/streamsets_pipelines.yaml` (currently RDK, ODP, ODP PODS, RDKV, ATD -
   edit that file to add/remove/rename pipelines, no code change needed), each
   `POST .../stop?rev=0` then polling `.../status?rev=0` until `STOPPED` or a 90s
   timeout. Forced manual if `STREAMSETS_API_USER`/`STREAMSETS_API_PASSWORD` aren't
   set in `.env`.
5. stop → disable boot-start

Start half mirrors it: enable boot-start → daemon-reload → start, then the same
pipelines as `STREAMSETS_PIPELINE` **start** actions (`POST .../start?rev=0`, polled
until `RUNNING`), then `enable_crontab`.

### Captain transfer (stretched search-head cluster)

Injected **once per wave**, not per group (see [§6.6](#66-run_planpy)). Automated
(`ActionKind.CAPTAIN_TRANSFER`/`CAPTAIN_REVERT`, built 2026-09-22) when Splunk API
credentials are configured; otherwise forced manual with the exact command templates
shown, same as everywhere else automation needs credentials that might not be set.
`Inventory.captain_candidate(site)` picks the lowest-numbered stretched-SH hostname on
the site *not* being patched (e.g. `prdrmlbbspksh01`) as the temporary captain - the
same concrete host both directions use:

- **Before the first stretched-SH stop in the wave** — on the chosen new captain, runs
  `<bin> edit shcluster-config -mode captain -captain_uri https://<that-host>.sky.local:8089 -election false`;
  then on every *other* search head in the whole cluster (both sites), **concurrently**
  (`--max-parallel-hosts` workers), the member variant of the same command. Then polls
  `shcluster-status --verbose` until the whole cluster confirms the static captain, up
  to a 600s timeout (15s apart) - no live data yet on real settle time, so this starts
  conservative, same as `SCHEDULER_WAIT`.
- **At the end of the wave (last step of the plan, post-group)** — five separate actions
  (`captain_revert_actions`; since 2026-12-21, so each part has its own state, retry and skip
  and a failed bootstrap is retried without redoing the members): `revert_election_members`
  re-enables dynamic election on every member except the current captain (concurrently);
  `wait_for_members_to_settle` pauses 90 s (`CAPTAIN_REVERT_SETTLE_SECONDS`, added 2026-11-23
  on the operator's suggestion; a failed members part stops there with the failure menu);
  `revert_election_captain` does the captain itself; `bootstrap_captain` runs, from that host,
  `bootstrap shcluster-captain -servers_list "https://host1.sky.local:8089,..." -auth admin:<password>`
  — the server list is the actual full set of stretched-SH hostnames across both sites
  (`Inventory.stretched_sh_hostnames()`); `confirm_dynamic_captain` polls until a dynamic
  captain is confirmed. Without API credentials each part is a manual step whose note
  gives the command to run. **The admin password is never stored in this repo or sent as literal
  command text** — `SSHConnection.run_plain_with_secret` sets it via a redacted
  shell-variable send first, same as the Splunk API pretest checks.

These are cluster-wide, touch every search head (not just the ones in scope for the
current Excel step) - the pretest's connectivity check now covers the whole cluster for
exactly this reason (see [§13](#13-known-issues-and-operational-findings)). Forced
manual if any cluster host has the splunk identity marked CyberArk-GUI-only, or if
Splunk API credentials aren't configured (the verification poll needs `-auth` even
though `edit shcluster-config` itself doesn't).

#### SHC sync check (`ActionKind.SHC_SYNC_CHECK`, `check_shc_sync`, added 2026-11-23)

Injected **once**, as a post-group action of the **last step that starts a stretched
search head** (i.e. as soon as every stretched SH is up again), so it runs *before* the
end-of-plan revert above, which stays where it is. Read-only: it reads
`show shcluster-status --verbose -auth ...` (asking the temporary captain first, any
other reachable member if it does not answer) and requires every stretched-SH host to be
listed with `out_of_sync_node : 0` and `status : Up`. A member that has just come back
may need a few minutes to register, so it re-reads every 30 s for up to 3 minutes before
reporting.

If a member is **not listed** (never re-registered with the captain) or has
`out_of_sync_node` != 0, the action **fails** through the normal failure menu with a red
block naming the member(s) and the command to run, as splunk **on that member**:

```
/opt/splunk/bin/splunk resync shcluster-replicated-config
```

(add `-auth <user>:<password>` if it asks). The tool never runs it: the operator does,
then picks retry (`[r]` in the terminal) to re-check (the failed attempt stays in the report's history). A
member that is listed and in sync but not Up is reported too, without the resync
suggestion (it does not apply). Why this exists: on 2026-11-19 `prdrmlbbspksh03`
stayed outside the stretched SHC for ~4 days (the captain did not list it, member
registration kept timing out, restarts did not help) until the operator ran that
resync on 2026-11-23. Forced manual without Splunk API credentials, with the same two
commands as the instruction. Not verified live yet: the failure path ran only against
fakes, the parsing against the real `show shcluster-status` shape.

---

## 9. Running a wave (terminal and GUI)

Since 0.2 a wave runs one way only: **full-auto**. Every action runs back to back, and
the run pauses only where an operator is genuinely needed:
- **Manual steps** — `confirm_external_dependencies` (another team's step must be
  finished before this one starts) and `send_mail` (tell the wave coordinators a step
  is done).
- **Forced-manual actions** — an action the tool would normally run but can't on this
  host: no Splunk API credentials (scheduling wait, captain transfer/revert, SHC sync
  check), no StreamSets credentials (the pipelines on `prdmilbbspkfw02`), or an identity
  that is CyberArk-GUI-only on the host (`manual_identities`). The tool shows what to run
  and as which user; you do it by hand and confirm.
- **The KV store question** — asked once per run, the first time a stretched search
  head is about to be started: clean the KV store before starting, or keep it. The
  answer applies to every search head started in that run.
- **Failures** — retry / mark done / skip / stop (see [Failures](#failures) below).

The task-by-task mode, the manual guide, back/jump navigation, the per-step mode
question and the `--full-auto-mode`/`--verbose` flags are gone (`CHANGELOG.md`, 0.2.0).
A dry run goes through exactly the same flow with every action simulated. The engine
then ignores the connection factory it is given and sends every command to a
`DryRunConnection` (nothing reaches a node, whoever the caller is), so each action still
sends, and reports, exactly the commands a live run would: the captain transfer its
`-mode captain` on the new captain, `-mode member` on every other member and one status
read; the revert's parts their `-election true` on every member, the bootstrap and one status read;
the sync check and the scheduling wait one read; a StreamSets action its call and one
status read. Only the waits and the checks of the answers are skipped (no polling, no
90 s settle). Each action instead holds for the dry run's pace (`--dry-run-seconds`, or
**Seconds per action** in the GUI; default 10, 0 = at once), so the run looks like a
live one; a stop cuts the hold short.

The terminal (`auto-patchinator run`) and the GUI (`auto-patchinator gui`, **Patch
wave** tab) drive the very same run (`app/session.py`, see
[§6.9](#69-app-wave-session-checks)): same pretest, same questions, same state file, same
report. A run started in one can be resumed from the other (in the same mode: a dry run's
progress is never offered to a LIVE run, and the other way round).

**Before the first step** (both front ends):
1. **LIVE only, the pretest** (`preflight.py`): SSH reach of the hosts this plan
   touches, as splunk and then as root (root is granted per request, so a root FAIL on
   a day it wasn't requested is routine); if the plan touches the stretched search-head
   cluster, the rest of that cluster as splunk too (captain transfer/revert touch every
   member); then, with Splunk API credentials, the captain/election (stretched cluster)
   and KV store status per search-head cluster. One line per result,
   `host  [check]  STATUS  detail`. It never aborts: it reports, and you decide.
2. **Proceed?** — confirm the plan (in the terminal also for a dry run).
3. **Resume?** — if an incomplete run of the same plan is saved, resume it (what it
   already finished is skipped) or start fresh. A saved run that does not match this plan
   (another wave, or saved by an older version) is never offered: a fresh run replaces
   it, with a warning.

### In the terminal

At the start of every step, `term.clear_screen()` clears the terminal's **visible**
screen (`\033[H\033[2J` — deliberately not `\033[3J`, which would also wipe the
scrollback buffer) so the new step starts on a clean screen instead of scrolling past
the previous step's output; the operator can still scroll up normally to review earlier
steps. A no-op when stdout isn't a real terminal (piped output, tests). The step header
also previews the next step:

```
=== Step 5 - STOP - Stop application: Splunk Group 2 ===
Next: Step 7 - START - Start application: Splunk Group 2 (prdrmlbbspksh01, prdrmlbbspksh02, prdrmlbbspksh03)
```

Every action runs back to back, one line each, with an animated `...` while an SSH
command is in flight:

```
[prdrmlbbspksh01] stopping splunk              ... DONE  (12s)
[prdrmlbbspksh01] disabling boot-start         ... DONE
```

(`DONE (dry-run)` in a dry run.) The run pauses only for:
- **Manual steps and forced-manual actions** — shown with the instructions, the
  plain-language reason (`why:`, from `actions/sequences.py`'s `ACTION_DESCRIPTIONS`)
  and, for a forced-manual action, a `run as <user>: <command>` line:

  ```
  [group] send mail - MANUAL STEP
      TODO: Send completion e-mail for step 5 (Stop application: Splunk Group 2).
      why: Tell the wave coordinators this step is done.
      press ENTER to confirm it is done (s=skip, q=quit) ...
  ```

- **The KV store question**, once per run:

  ```
  [prdrmlbbspksh01] Also clean the KV store before starting? This applies to every search head started this run. [Y/n/q]
  ```

- **Failures** — a red block plus retry menu (see [Failures](#failures) below).

After a quit (`q` at any of these prompts) the tool asks
`Save progress for later resume? [Y/n]`, then writes the report either way.

**Connection reuse.** Within a step, the engine opens one SSH connection per
(host, identity) and reuses it across that host's whole action list, instead of a fresh
PAS-gateway login + `su` handshake for every action - a role with several actions
across both identities (e.g. `search_head_stretched`'s start sequence: `enable_boot_start`
+ `daemon_reload` as root, `clean_kvstore` + `start_splunk` as splunk) used to pay 4 full
logins per host; now it pays 2. Never carried into another step - the host may be
rebooted by another team's OS-patch action between a "Stop" step and its later "Start"
step, so nothing is assumed to survive past the step it was opened for. If running a
command raises (a dead session, a timeout), that identity's connection is dropped, so a
retry reconnects rather than reusing a session that might be dead.

**`--max-parallel-hosts N`** (default `3`; `1` = fully sequential) runs up to `N` hosts'
action lists concurrently within a step instead of one host at a time - a
`ThreadPoolExecutor`, one worker per host; pre-/post-group actions always stay
sequential barriers before/after, and a step with only one host never spins up a thread
pool regardless of `N`. Output changes shape slightly once more than one host might be
printing at once - each action gets two plain lines (start, then result) instead of the
single animated line, so concurrent hosts' output can never interleave mid-line, and an
action still running after 30 s prints a `still running` line every 30 s so a slow one
never looks like a hang:

```
[prdrmlbbspksh01] stopping splunk ...
[prdrmlbbspksh02] stopping splunk ...
[prdrmlbbspksh02] stopping splunk DONE  (13s)
[prdrmlbbspksh01] stopping splunk still running (30s)
[prdrmlbbspksh01] stopping splunk DONE  (41s)
```

A failure's red block and retry menu, and any manual confirmation, still show exactly
as before - just serialized so only one host's prompt is ever on screen (and reading
stdin) at a time; other hosts keep running in the background and their output queues
behind it briefly. Choosing quit from one host's prompt stops every other host before
its *next* action - an action already in flight always finishes, nothing is killed
mid-SSH.

Default is `3` - within the conservative starting range this section used to recommend
testing manually before the default was raised. The PAS/CyberArk gateway's tolerance for
concurrent sessions from one account still isn't formally established beyond that -
frequent `Error reading SSH protocol banner...Connection reset by peer` errors under
concurrent connects (2026-09-24, live) suggest the gateway resets some handshakes when
several land at once; `executor/ssh.py`'s connect retry (§10) was strengthened in
response (5 attempts, exponential backoff + jitter instead of 2 attempts at a flat
delay), and repeated connectivity testing has previously looked like it triggered an
account's failed-attempt lockout counter (see
[§13](#13-known-issues-and-operational-findings)). Pass `1` to fall back to fully
sequential, or watch for unexpected auth failures or slow gateway responses before
pushing `N` higher than 3 on a live wave.

### From the GUI

1. **Start it.** Run `auto-patchinator gui` from the repository root. It prints a link
   (`http://127.0.0.1:8765/?t=...`) and opens it in your default browser. Keep that
   terminal window open: it *is* the server. Only this machine can reach the page, and
   only with the link (it carries this session's access token).
2. **Settings, the first time.** On the **Settings** tab, save your PAS login (needed
   for a LIVE run and for both checks) and, if you have them, the Splunk admin and
   StreamSets logins. Saved passwords are never shown; leaving a field blank keeps what
   is saved (see [§4.2](#42-credentials-env)).
3. **Set up the run** on the **Patch wave** tab: pick the month's plan (the files in
   `plans/`; **Upload .xlsx** or drop a file on the page to add one), choose **Dry run**
   or **LIVE**, how many hosts at once (default 3), for a dry run the **seconds per
   action** (default 10, so it looks like a real run; 0 = at once), and, if ever needed,
   the team filter.
   The lamp in the page header always shows which mode is selected.
4. **Resolve plan** shows what the plan resolves to: every step with its hosts and
   actions, a *by hand* badge on what you will do yourself, and notes — warnings from
   the plan, an unfinished run of this plan (starting asks whether to resume it) or of
   another plan (starting removes it), and missing logins (without the Splunk admin or
   StreamSets login those steps become by-hand steps; without the PAS login a LIVE run
   cannot start).
5. **Start.** A **dry run** starts at once: clicking the button was the confirmation.
   A **LIVE** run needs `LIVE` typed in the box before **Start LIVE run** is enabled,
   and the PAS login saved. The pretest runs first and its results fill in at the top of
   the page, a table per group of checks (connectivity as splunk, as root, the rest of the
   stretched cluster, the Splunk API checks); then a **Proceed with this plan?** card asks
   you to proceed or abort. Once answered, the pretest folds into one line with its counts
   ("Pretest: 23 OK, 1 failed", its lamp red if a check failed, amber for a warning); click
   it to open the tables again. If an
   unfinished run of the plan is saved, a card asks whether to resume it or start fresh.
6. **Follow it.** The step track across the top shows every step and its state (it
   scrolls sideways to the step on view); click one
   to look at it, **Follow the current step** to come back. The step view shows a lane
   for the group actions before, one per host, and one for the group actions after, with
   each action's state and time (and the captain transfer/revert's progress lines); a
   line joins a lane's dots because its actions run one after the other. An action done
   by hand shows a hand instead of a dot. **View: Branches** (top right of the step,
   remembered in the browser) draws the same step like a git history instead, left to
   right: a trunk from *Start* through the actions before the hosts, at the vertical
   centre, fans out into a separate branch per host (a line of its actions as dots, the
   host's name on it) and fans back in for the actions after the hosts and *End* (green
   when the step is done). A branch's line takes its host's state (grey not started,
   blue running, green done, red failed, violet waiting for you), and the line fills in
   as the step goes: the way into an action takes its state once it is reached, the way
   out turns green once it is done. A running or waiting action blinks, and so does the
   lamp of the step in progress; a long step scrolls
   sideways. Progress lines and errors are in the detail panel there. Colours: green done, blue running, violet
   waiting for you (a question, or an action done by hand), red failed, amber only for
   warnings. The log underneath has every message.
   **Click an action** (or Enter on it) for its detail panel on the right: its status,
   when it started and finished (or *To be done*, with the commands it will send), the
   attempts, and every command it sent with where it ran, the time, the exit code and
   the last 80 lines of output (a failed command's output opens by itself). A step done
   by hand shows its note, or the command to run by hand. Esc or **Close** shuts it.
7. **Answer the questions.** Each question is a violet card below the steps (red for a
   failure); while one is open, the step view has a button that jumps to it. A manual
   step (**Done** / **Skip it** / **Stop the run**, with the instructions, the reason,
   and for a forced-manual action the command and the user to run it as), the KV store
   question (**Clean the KV store** / **Keep it as it is** / **Stop the run**), a failure
   (**Retry** / **Mark as done (I did it by hand)** / **Skip it** / **Stop the run**, with
   the error and the last output lines). When several hosts are waiting at once there is
   one card per host; answer them in any order, the other hosts keep working meanwhile.
   While a question is open the browser tab's title reads *(N) Waiting for you*.
8. **Stop** (**Stop after the actions in flight**, click twice). No new action starts; the
   ones in flight finish; every open question is answered safely (a manual step, a
   failure or the KV store question with *stop*, so nothing is marked done or skipped
   behind your back). Then a card asks whether to **keep the progress** (start the same
   plan again later to resume) or discard it.
9. **Reloading or closing the tab does not stop the run**: it runs in the server.
   Reopen the link (or reload) and the page replays the run's events, open questions
   included. **Closing the server** (Ctrl+C in its terminal) stops a running wave after
   the actions in flight and keeps the progress for a resume.
10. **At the end** the page says how the run ended (complete, stopped, or not started)
    and shows the report. A **complete** wave hides the steps behind a green *Wave finished*
    banner (*Dry run finished* for a dry run): how many steps, how long, how many actions ran,
    were confirmed by hand or skipped. **Show the steps** brings them back (with every action's
    detail). A stopped run keeps its steps on screen, since what is left matters there. The
    report is the same `reports/report-<id>.md` the terminal writes. **Copy**
    puts the report's markdown on the clipboard (to paste into a mail or a ticket);
    **Download** saves it under its file name on disk. Both take the text the page shows.

The **Health check** and **Connectivity** tabs run the same checks as `health-check` and
`check-connectivity` (choose the group, or the identity and the hosts) and show the
results as a table that lists every row as soon as the check starts (each host and
identity; each health check's hosts or clusters): a row being checked shows a blinking
*Checking*, a queued one *Waiting*, and each fills in as its answer comes; the heading counts
*N of M checked*. A row the check never reached (a stop) reads *Not checked*. The indexer
rows are the inventory's until the cluster manager answers with its own peer list. Then the
health-check report (with the same **Copy** and
**Download** buttons). Connectivity's host picker (untick *Every host in the inventory*)
has a column per role (search heads, MSO search heads, indexers, forwarders, deployers):
the box at the top of a column ticks or clears the whole column, and *All of Milano* /
*All of Roma* above the columns do the same for a site. They combine: *All of Roma* then
*Search heads* picks every Roma host plus every search head. A group box shows a dash when
only some of its hosts are picked. **Stop after the checks in flight**
(one click: the checks only read) starts no new host or check; the ones in flight finish,
since an SSH command is never cut off. A stopped connectivity check lists the hosts it
did not reach as SKIP (*not checked: stopped*). A stopped health check lists the checks
it did not start as *not run: stopped* and writes its report anyway, with `-stopped` in
the file name. Only one activity runs at a time: a wave, a health check or a
connectivity check; the others can't start until it has finished (their buttons are
disabled).

### Failures

In the terminal:

```
[prdmilbbspkfw01] stopping splunk              ... FAILED

✖ FAILED: prdmilbbspkfw01 / stop_splunk - exit code 1
│  Stopping splunkd...
│  some error: permission denied
Retry? [r] retry  [d] mark as done manually  [s] skip  [q] quit
```

In the GUI the same failure is a card with the error, the last output lines and the
four choices. The failed attempt is kept in the action's history either way, and the
report lists it.

Retrying re-attempts the exact same action. Before this menu is even shown, the
underlying `SSHConnection` retries a failed initial connect up to 5 times with
exponential backoff and jitter (handles PAS rate-limiting and resets, see
[§10](#10-the-sshpas-layer-in-depth)); a wrong password or a rejected host key fails at
once instead.

---

## 10. The SSH/PAS layer in depth

Nothing SSHes to a Splunk node directly — everything goes through the shared PAS
gateway, and the **target identity is encoded in the SSH username itself**:

```
<username>@<pas_suffix>@<hostname>[<pas_domain_suffix>][#<pas_port>]
```

Examples:
- `lmm992@pas.prd.spk@prdmilbbspksh01#10100` (splunk identity, prod)
- `lmm992@pas.prd.spk.root@prdrmlbbspkdp01.sky.local#10100` (root identity, prod, Roma
  host needing the `.sky.local` suffix)

After PAS lets you in, the tool still runs `sudo su - splunk` / `sudo su - root` (or the
indexer-specific `sudo /bin/su - splunk -s /bin/bash`, or a per-host
`splunk_su_command` override) to actually become that user on the box.

### Why one persistent PTY session, not one-shot commands

The `su` step — and some commands, like the splunk user's aliased `crontab -i` — can
prompt interactively. So every command for a given (host, identity) runs inside **one**
persistent PTY shell channel (`paramiko.SSHClient.invoke_shell()`), not a fresh
`exec_command` per command. A unique marker protocol detects when a command has
finished and recovers its exit code:

- `PROMPT_MARKER = "<<AP_READY>>"` — the tool sets `PS1='<<AP_READY>>'` right after
  login, so it can reliably detect "the shell is idle and ready for the next command"
  by scanning for this exact string, regardless of whatever the real prompt would have
  looked like.
- `EXIT_MARKER = "AP_EXIT_CODE"` — every command is sent as
  `<command>; echo AP_EXIT_CODE:$?`, and the exit code is parsed back out of the output
  with a regex.

### Connection lifecycle (`SSHConnection.connect()`)

1. Build the PAS login username as above.
2. Attempt the paramiko-level connection, retrying transient failures up to
   `_CONNECT_RETRIES = 5` times with exponential backoff + jitter (`_connect_retry_delay`:
   2s/4s/8s/16s, capped at 20s, ±30% jitter) — handles PAS-side rate limiting/connection
   resets under concurrent load (found live 2026-09-24: frequent `Error reading SSH
   protocol banner...Connection reset by peer`, likely from several handshakes landing on
   the gateway at once - `--max-parallel-hosts` defaults to 3, and `CAPTAIN_TRANSFER`/
   `CAPTAIN_REVERT` open several ad-hoc connections concurrently on top of that; jitter
   keeps hosts that failed together in the same burst from retrying in lockstep and
   hitting the gateway together again). Only transient errors are retried
   (`_is_transient_connect_error`: `paramiko.SSHException`/`OSError`/`EOFError`) - a
   wrong password or rejected host key (`AuthenticationException`/`BadHostKeyException`)
   fails on the first attempt instead of working through the whole backoff schedule
   first. `_paramiko_connect` tries password auth first, falls back to
   keyboard-interactive if the gateway demands it (answering every challenge with the
   same password).
3. Once authenticated, `invoke_shell()` and read until either a normal shell prompt
   (`[#$>]\s*$`) **or** a forced password-change banner appears (`PASSWORD_EXPIRED_PATTERN`
   — matches `"password has expired"` / `"changing password for"`). If the latter, raise
   `PasswordExpiredError` immediately with a clear message, instead of the 30s timeout
   that used to be the only outcome (fixed 2026-07-03, see [§13](#13-known-issues-and-operational-findings)).
4. Send the `su` command; if it prompts for a password (`PASSWORD_PROMPT_PATTERN`,
   matches anything ending `...assword...:`), send the same PAS password (logged as
   `<redacted>`, never the real text).
5. Set the `PS1` marker.
6. **Only now** is `self._client`/`self._session` actually assigned. If *anything* in
   steps 3–5 raises, the already-open paramiko client is explicitly closed before
   re-raising — this was a real leak until 2026-07-03 (see [§13](#13-known-issues-and-operational-findings)):
   previously, a failure at any of these steps left the underlying socket open until
   Python's garbage collector eventually got to it.

`DryRunConnection` implements the exact same interface (`connect`/`close`/`run_plain`/
`run_interactive`) but never touches paramiko at all — it just records what *would* have
run. This is what makes `--dry-run` safe to run anywhere, anytime, with no network
dependency (paramiko is imported lazily inside `connect()` specifically so dry-run mode
never even needs it installed).

---

## 11. State, logging, and reports

### State (`state/run-<id>.json`)

Every action's status is persisted after every single transition — so a crash, Ctrl-C,
or network drop loses at most the in-flight action. Once the plan is confirmed, the run
session (`app/session.py`) looks for an incomplete run (`store.find_incomplete_run`,
newest-modified-first) and offers to resume it if it matches the current plan
(`store.state_matches_plan`: same steps in the same order, same actions in every scope);
one that doesn't match (another wave, or saved by an older version of the tool) is not
offered and is replaced by a fresh run, with a warning. **Only one run's state file is
kept on disk at a time**: once a run starts (whether fresh or resumed),
`store.prune_other_states` deletes every other `run-*.json` in `state/`. Skipped actions
count as "complete" for resume/completion purposes, same as successful ones. The terminal
and the GUI share the same `state/` directory, so a run stopped in one can be resumed
from the other.

**Dry runs keep their progress apart**, in `state/dry-run/`, and every state file records
its mode (`"dry_run": true|false`; files saved before 0.2 have none and are read as LIVE
files from `state/`). The two modes never see each other's file: no resume, no pruning,
no delete. A state found in a mode's folder that records the other mode is replaced by a
fresh run, with a warning. Without this, a LIVE run could resume a dry run's progress and
skip every action the dry run had marked done. After a stop the operator chooses whether to keep the state file (for a
resume) or delete it.

### Logs (`logs/run-*.log`)

One file per activity, all under `logs/`:

| File | Written by |
|---|---|
| `run-pretest-<timestamp>.log` | the pretest of a LIVE run |
| `run-<run_id>.log` | the run itself (a resumed run appends to its own file) |
| `run-check-connectivity-<timestamp>.log` | `check-connectivity`, or the GUI's Connectivity tab |
| `run-health-check-<timestamp>.log` | `health-check`, or the GUI's Health check tab |

DEBUG-level: plan resolution, every action attempt (command, exit code, output),
every operator choice, and the *raw* SSH conversation (every line sent and every
buffer received) — invaluable for diagnosing PAS/CyberArk login-flow issues, since that
part of the stack is the least predictable (see [§13](#13-known-issues-and-operational-findings)).
Password sends are marked sensitive and logged as `<redacted>`. **The log writes to one
file at a time:** opening a new one detaches the previous, so the pretest's log no
longer also receives the run, and a long-lived GUI process does not pile up handlers
across activities. Only the **3** most recently modified log files survive; older ones
are deleted automatically every time logging is set up (`logging_setup.prune_old_logs`).

### Reports (`reports/report-<id>.md`)

A human-readable markdown summary written at the end of a run (or right after quitting),
generated from the same `RunState` used for resume: one section per Excel step, its
overall status (`DONE`/`FAILED`/`INCOMPLETE`), and every action's final status with its
timestamp (an action that failed before succeeding or being overridden gets one line per
attempt). **Not** pruned — kept as a durable record of what happened each wave. The
health check writes its own report, `reports/healthcheck-<group>-<timestamp>.md`. The
GUI shows the report of the activity it just ran.

---

## 12. Testing and CI

```bash
pip install -e ".[test]"                            # pytest + httpx (the GUI tests need it)
python -m pytest                                    # whole suite
python -m pytest tests/test_run_plan.py -k captain   # one file / one test
```

The suite (`tests/`, **346 tests** as of 0.2.0) covers every pure-logic module: Excel
parsing (column aliases, malformed rows), team-step mapping (verb/group parsing,
unmapped-row flagging), dependency ordering (**including** the rolling-wave
external-deps ordering case from [§6.3](#63-dependencypy)), host-sheet mapping, role
sequences (timeouts, crontab backup-before-delete invariant, systemd unit ordering),
inventory loading (including the refusal of a pre-0.2 inventory), PAS login-string
building, state persistence/resume/pruning, reports, the pretest and health-check
parsing, and the engine end to end through fake connections and a scripted operator
(`tests/test_engine_*.py`: automatic run, captain transfer/revert, retry history,
scheduler wait, StreamSets pipelines, SHC sync check). `tests/test_session.py` covers the
run session (decline, dry run to the report, resume only of a matching plan, stop then
keep or discard). The GUI has two files: `tests/test_web_gui.py` drives the FastAPI app
with FastAPI's `TestClient` (token, cookie and header rules, Host and Origin checks,
static files, settings never returning secrets and refusing line breaks, plan upload
checks, the LIVE confirmation, one activity at a time, Stop keeping the progress, the
event stream replaying from `Last-Event-ID`, server shutdown, and a full dry run answered
through the API), and `tests/test_web_operator.py` covers `WebOperator` and `EventLog`
(questions blocking until answered, several open at once, the safe answers after Stop or
a shutdown). Deliberately does **not** attempt to test the real SSH/PAS layer end to end
— that's what `--dry-run` and `check-connectivity` are for. (The `test_controller_*`
files of 0.1 are now `test_engine_*`; `test_controller_modes.py`, which tested the
removed modes, is gone.)

**CI** (`.github/workflows/ci.yml`) runs the whole suite plus two smoke tests on every
push and pull request:
- **Dry-run plan resolution:** `scripts/gen_ci_fixture.py` builds a small,
  fully-synthetic plan Excel referencing hosts already in the tracked
  `inventory/hosts.yaml` (real wave Excels are gitignored, so CI can't use one
  directly), then `auto-patchinator run --dry-run` is invoked against it and immediately
  aborted at the confirmation prompt — enough to exercise the whole pipeline
  (parsing → mapping → ordering → host cross-reference → plan building → summary
  printing) and catch import errors or plan-resolution regressions that a unit test
  importing internal functions directly might miss.
- **GUI:** a pytest run of `tests/test_web_gui.py -k dry_run` — the GUI test that starts
  a dry run through the real FastAPI app and answers every question through the API until
  the run completes.

`main` is branch-protected: a pull request and a passing `test` status check are both
required before a merge is allowed.

---

## 13. Known issues and operational findings

The first findings below are the state of the system as of **2026-07-03**, updated where
later work superseded them; for anything more recent check `CHANGELOG.md` (the history of
fixes and live findings) and `TODO.md` (open items), since this list will drift.

- **Root identity connectivity, prod: works, with one exception.** Verified both by
  `check-connectivity --identity root` against a 9-host sample (one per role × site,
  8/9 returned a confirmed `whoami='root'`) and independently by the operator manually
  testing the full prod fleet. **`prdrmlbbspkdp01` is the sole exception** — rejected
  outright at the PAS gateway (`Authentication failed`, before any shell is reached).
  Looks like an isolated CyberArk entitlement gap for this one host/identity pair, not
  a systemic prod issue. Needs following up with whoever manages the CyberArk safes.

- **`splunk` identity connectivity, prod:** used live in production since the wave 9
  run (2026-09-22) and by the captain transfer/revert live tests (2026-09-24/25); it
  shares the exact same `connect()`/`su` code path verified for root. What a given day
  looks like is what `check-connectivity` or the pretest reports.

- **StreamSets pipeline stop and start on `prdmilbbspkfw02`** are both automated
  (`STREAMSETS_PIPELINE` actions, both directions verified live against the 5 real
  production pipelines on 2026-09-22 — see `CHANGELOG.md`).

- **`send_mail`** is a manual placeholder appended to every single Excel step. Not yet
  automated (see [§16](#16-roadmap)).

- **Search-head captain transfer/revert** are automated (`CAPTAIN_TRANSFER`/
  `CAPTAIN_REVERT` actions, built 2026-09-22 - see [§8](#8-action-sequences-per-role)
  for the mechanics) and live-verified against production: transfer 2026-09-24, revert
  2026-09-25. Forced manual, with the exact command templates, whenever it can't be
  automated (no Splunk API credentials, or a manual-only-identity host in the cluster).

- **Indexer post-restart Search/Replication Factor check** is deferred to v2 — no
  automated wait-and-verify that the cluster is healthy again after an indexer restarts
  (`health-check --group indexers` reads it on demand).

- **The GUI has not driven anything LIVE yet** (0.2): it has run full dry runs of a real
  wave plan through its API (same session and engine as the terminal, identical report),
  but no LIVE run, health check or connectivity check has gone through it. Watch the
  first of each closely; the terminal stays the fallback (`TODO.md`).

- **The test environment is gone (0.2).** Its open findings (root identity broken on
  every test host, the never-completed end-to-end test wave, the environment missing
  from the report) are in `CHANGELOG.md`, "Obsolete with 0.2". The expired-password
  detection and the socket-leak fix described in [§10](#10-the-sshpas-layer-in-depth)
  came out of that testing (2026-07-03) and still apply.

### Incident notes (moved from CLAUDE.md in 0.2)

Dated findings and operator decisions that explain why the code is the way it is. Each
is told in full in `CHANGELOG.md`; the SSH banner resets under concurrent connects
(2026-09-24) are in [§10](#10-the-sshpas-layer-in-depth) and are not repeated here.

- **2026-09-22 — the Splunk admin password leaked through the PTY echo.**
  `run_plain_with_secret` redacted the *sent* line, but the PTY echoes typed input back,
  and the `read_until()` right after the send logged that echo in clear: the password
  showed up in that day's run and pretest logs. The read side now takes `sensitive=True`
  too (also on the `su` password read, defensively). Logs written before the fix had to
  be treated as sensitive and the credential rotated.
- **2026-09-22 — a silent 4m45s `stop_splunk`.** With several hosts running at once,
  the SHC captain's `stop_splunk` took ~4m45s (its peers ~30 s) and printed nothing
  between its `...` line and its result — indistinguishable from a hang, and it
  prompted a risky manual `splunk stop` on the real host. Since then a running action
  reports `still running (Ns)` every 30 s (the heartbeat, [§9](#9-running-a-wave-terminal-and-gui)).
- **2026-09-22 — KV store asked once per run (operator decision).** The clean-the-KV-store
  question used to come up for every search head started together; it is the same
  decision for the whole run, so it is asked once and the answer applies to every later
  `clean_kvstore`.
- **2026-09-24 — CI's dry-run smoke test broke on `input()` EOF.** The new `.env`
  completeness prompt ran before the `--dry-run` branch: CI (no `.env`, one `n` piped to
  stdin) fed that `n` to the first field, the next `input()` hit EOF and the job
  crashed. Fixed twice over: a dry run never prompts for credentials, and the prompt
  does nothing when stdin isn't a terminal.
- **2026-09-24 — captain transfer visibility.** After the first live transfer, a
  multi-minute, multi-host change shown as one line and a spinner wasn't enough. The
  captain transfer and revert now print their own progress: each phase, one
  `OK`/`FAILED` line per member as it completes, and every poll attempt with the
  elapsed time.
- **2026-10-22 — "Remote Scheduler is not ready to receive jobs".** After a Roma
  search-head patch that passed every membership-health poll, the captain's delegated
  scheduled searches to those hosts kept failing for hours ("...requisite pool members
  have not joined") until Splunk was restarted on them. Membership health doesn't show
  whether the scheduler's delegation pool took the member back, so the stretched SH
  start now ends with `wait_for_scheduling_resumed` (`active_historical_search_count > 0`).
  On a timeout it suggests waiting and re-checking by hand before considering a
  restart; it never restarts anything itself.
- **2026-10-28 — membership wait merged into the scheduling wait (operator decision).**
  Checking membership and then scheduling was overdoing it: a member receiving delegated
  scheduled searches is by definition a healthy member, so the separate membership wait
  (`CLUSTER_WAIT`) was removed and the scheduling wait is the only post-restart gate.
- **2026-10-28 — frozen `updated_at` timestamps.** `ActionState.updated_at` was set once
  when the state was built and never again, so every timestamp in a report was the
  run's start time; and a retry or override overwrote a failed attempt without a trace.
  Each status change now stamps the real time, superseded failures are kept in
  `history`, and the report prints every attempt.
- **2026-11-17 — no scheduling wait on the MSO cluster (operator decision).** The simple
  (MSO) search-head cluster never runs scheduled searches, so the wait could never
  succeed there and would burn its timeout on every host; only the stretched cluster
  has it (and only the stretched cluster's captain/election is checked).
- **2026-11-18 — the captain stays static until the end of the wave (operator
  decision).** The revert to dynamic election runs at the end of the last step of the
  plan, not right after the last stretched search head is back up.
- **2026-11-23 — 90 s settle before the captain's own revert (operator suggestion).**
  The revert re-enables election on the other members first, pauses 90 s
  (`CAPTAIN_REVERT_SETTLE_SECONDS`, skipped if a member failed), then the captain
  itself.
- **2026-12-21 — the revert is five actions (operator decision).** Members, the 90 s
  settle, the captain, the bootstrap and the confirmation are separate actions, each
  with its own state, retry and skip. `captain_switch --action dynamic` runs them in
  order and stops at the first that fails.

---

## 14. Troubleshooting

| Symptom | Likely cause | What to do |
|---|---|---|
| `WARNING: no PAS gateway configured` | `hosts.yaml`'s `pas_gateway` isn't set (no CLI override exists) | Fill in `pas_gateway` in `hosts.yaml` (it shouldn't change month to month) |
| `Authentication failed` at connect | Wrong/expired PAS password for that identity, or the identity isn't entitled on that specific host | Check `.env`'s `AP_PASSWORD`; if only one specific host fails, it's likely a CyberArk entitlement gap for that host (see [§13](#13-known-issues-and-operational-findings)) — not a code bug |
| `PasswordExpiredError` | The PAS/CyberArk password for that identity has expired on the target host, triggering a forced password-change prompt the tool won't perform for you | Rotate the credential via CyberArk, then retry — do **not** repeatedly retry, each failure typically increments a lockout counter |
| `TimeoutReadingShell` | Something appeared in the shell buffer the tool's regexes don't recognize (unexpected banner text, a prompt phrased differently than expected) — the login flow is now verified against the real prod gateway (see [§13](#13-known-issues-and-operational-findings)), but a new gateway/banner variant could still surface this | Check `logs/run-<id>.log` at DEBUG level for the raw buffer content the regex failed to match |
| Step re-asks the same question after a failure (didn't just move on) | This is by design — see [§9](#failures) | Use the retry menu: `[r]etry [d]one-manually [s]kip [q]uit` (in the GUI, the failure card) |
| `group N has no hosts in the wave mapping` | The Excel host sheet doesn't list any host for that group that also exists in `hosts.yaml` | Check the wave's host sheet and `hosts.yaml` are consistent — a new host may need adding to the inventory |
| `Could not find the host sheet` / `no sheet named 'Plan'` | The workbook doesn't match the expected format - no sheet named `Plan`, or the host-listing sheet name doesn't contain `"NO IT"` | Fix the wave Excel to use the expected sheet names (see §4.3) - there's no CLI override for either sheet name |
| Resumed run keeps re-showing steps you thought were done | Actions are only "done" once marked `SUCCESS` or `SKIPPED` — a step interrupted mid-action stays pending | Expected; the point of resume is exactly this — nothing is assumed done that wasn't recorded as such |
| Inventory file not found | `--inventory` omitted and `inventory/hosts.yaml` doesn't exist yet | It's tracked in git and should already be there — run from the repository root, or pass `--inventory` explicitly |
| `has an 'environments:' block` / `carry an 'environment:' key` | A pre-0.2 inventory (with the test environment) | Move `pas_splunk_suffix`/`pas_root_suffix` to the top level, delete the block, the test hosts and the `environment:` keys (see [§4.1](#41-inventoryhostsyaml)) |
| `An incomplete run (...) is saved, but it does not match this plan` | The saved state belongs to another wave, or was saved by an older version | Expected: it can't be resumed safely (state is index-based), so a fresh run replaces it |
| GUI: `Missing or wrong access token` / `Unexpected Host header` | The page was opened without the printed link, from an old link of a previous `gui` session, or via another host name | Open the exact link the `gui` command printed in this session (`http://127.0.0.1:<port>/?t=...`) |
| GUI: `Port N is already in use` | Another program (or another `gui`) holds that port | Pick another with `--port`, or omit it: the default port falls back to a free one |
| GUI: `A run is already running - wait for it to finish` (or a health check / connectivity check) | One activity at a time | Wait for it, or stop the run first |
| GUI: `The PAS login (AP_USERNAME / AP_PASSWORD) is not set` | The GUI never prompts for the PAS login | Save it on the Settings tab |

---

## 15. Repository map

```
auto_patchinator/
  __init__.py                version (0.2.0)
  __main__.py                `python -m auto_patchinator`
  cli.py                     entrypoint: `run`, `check-connectivity`, `health-check`, `gui` subcommands
  errors.py                  UserFacingError (printed by the CLI, shown by the GUI)
  preflight.py               the LIVE-run pretest (connectivity, captain/election, KV store)
  logging_setup.py           DEBUG log file, one at a time + rotation
  term.py                    ANSI colors + animated progress indicator
  plan/
    excel_parser.py          Plan sheet → RawStep
    action_mapping.py        RawStep → TeamStep (team filter, verb+group parsing)
    dependency.py            TeamStep → OrderedStep (Kahn's algorithm)
    wave_mapping.py          host sheet → {group: hostnames}, cross-ref with inventory
    run_plan.py              ties it all together → RunStepPlan (+ captain/sync-check/send_mail injection)
  actions/
    types.py                 Action / ActionKind / Identity / ExpectStep
    sequences.py             per-role stop/start sequences, host overrides, captain actions, ACTION_DESCRIPTIONS
  config/
    inventory.py             hosts.yaml loading (production only), PAS overrides, pas_gateway_address()
    paths.py                 default inventory path, plan discovery (plans/, then cwd)
    streamsets_pipelines.py  inventory/streamsets_pipelines.yaml loading
  app/
    wave.py                  prepare_wave (the plan pipeline) + describe_plan (plain data for the UIs)
    session.py               RunSession: pretest → proceed → resume → engine → keep/discard → report
    checks.py                run_connectivity_check, run_health_check
  runner/
    engine.py                RunEngine: full-auto step loop, concurrency, failures, every ActionKind's executor
    operator.py              Operator protocol, event dataclasses, answer enums, failure_details
  ui/
    terminal.py              TerminalOperator + the console prompts (.env fields, PAS login, Excel, group)
    web/
      server.py              FastAPI app: access rules, activities, API, SSE event stream, serve()
      web_operator.py        WebOperator (questions as cards) + EventLog
      static/
        index.html           the page (tabs: Patch wave, Health check, Connectivity, Settings)
        app.js               the page's logic (plain JS, no build step, no CDN)
        app.css              the page's styles
  executor/
    ssh.py                   PAS/PTY SSH layer + DryRunConnection
    connectivity.py          the connectivity check shared by the pretest and check-connectivity
    credentials.py           PAS + Splunk/StreamSets API creds, .env field status and writing
    splunk_cli.py            `splunk show/list ... -auth` output parsing helpers
    streamsets_api.py        StreamSets Data Collector REST calls
  healthcheck/
    checks.py                health-check registry (GROUPS) and the checks
    report.py                health-check markdown report
  state/
    models.py                RunState / StepState / ActionState
    store.py                 JSON persistence, resume detection and plan matching, pruning
  reports/
    report.py                markdown run report generation

inventory/
  hosts.yaml                 real inventory, production only (tracked in git — no sensitive personal data)
  streamsets_pipelines.yaml  the pipelines stopped/started on prdmilbbspkfw02

scripts/
  gen_ci_fixture.py          generates the synthetic Excel used by CI and the GUI tests

tests/                       pytest suite: one file per module, test_engine_* (the engine end to end),
                             test_session.py, test_web_gui.py + test_web_operator.py (the GUI)
.github/workflows/ci.yml     pytest + dry-run smoke test + GUI smoke test on every push/PR

plans/        (gitignored, create yourself)   monthly wave .xlsx files go here (the GUI can upload them)
state/        (gitignored)                    live run state, pruned to 1 file
logs/         (gitignored)                    DEBUG audit logs, pruned to 3 files
reports/      (gitignored)                    markdown run and health-check reports, not pruned
.env          (gitignored)                    real credentials — copy from .env.example, or use the GUI's Settings tab

README.md            quick-start / command cheat-sheet
CHANGELOG.md         what changed per version, plus the history of finished work
CLAUDE.md            guidance for AI assistants working in this repo
TODO.md              open backlog
DOCUMENTATION.md     this file
pyproject.toml       package metadata, dependencies, the `auto-patchinator` script
```

---

## 16. Roadmap

`TODO.md` is the authoritative, continuously-updated backlog — read it for anything more
recent than this document (what is done moves to `CHANGELOG.md`). In summary, the open
items are:

**Short term**
1. **First LIVE wave from the GUI** (0.2) — the GUI has only driven dry runs so far; watch
   its first LIVE run, health check and connectivity check closely, with the terminal as
   the fallback.
2. **Automate `send_mail`** — SMTP sending (server and credentials from `.env`,
   recipients per step or global), turning the manual action into an automated one.
3. **Indexer S&R factor check** — post-restart search/replication factor verification
   during a wave (the Splunk API credential dependency is resolved; deferred to v2).

**Nice to have / v2**
4. **Windows CI job** — CI runs on `ubuntu-latest` only; add `windows-latest` if it is
   ever worth the CI minutes.
5. **Containerize the app** — an interactive image with `inventory/`, `plans/`,
   `state/`, `logs/`, `reports/` and `.env` mounted, never baked in; credentials via
   `--env-file`; outbound SSH to the PAS gateway from wherever it runs; the GUI's port
   published to the host's loopback only.

**Dreams**
6. **Mail-triggered step progression** — parse other teams' confirmation e-mails to
   unblock external dependencies automatically.
7. **Automatic step-completion notifications** — the automated `send_mail` above, so
   downstream teams and the change record are updated without operator intervention.
