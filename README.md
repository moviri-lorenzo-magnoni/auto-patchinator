# auto-patchinator

Runs the Sky Splunk Broadband team's part of the monthly OS patch wave. Reads the wave
Vulnerability Plan Excel, resolves our team's steps into per-node stop/start action
sequences, and runs them full-auto over SSH via the PAS/CyberArk gateway, pausing only
for manual steps, the KV store question and failures. Drive it from the terminal or from
a local browser GUI (`auto-patchinator gui`); both run the same wave the same way.
Version 0.2.0, production only.

**Full documentation:** see [`DOCUMENTATION.md`](DOCUMENTATION.md) for architecture,
configuration reference, every CLI flag, how a wave runs from the terminal and the GUI,
native Windows setup, troubleshooting, and known issues. [`TODO.md`](TODO.md) has the
open backlog, [`CHANGELOG.md`](CHANGELOG.md) what changed in each version.

---

## Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e .
```

Native Windows (no WSL, requires Python 3.10+ from [python.org](https://www.python.org/downloads/)) — PowerShell:

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -e .
```

This installs the GUI's web stack too (`fastapi`, `uvicorn`); nothing else is needed.

`.env` doesn't need setting up by hand on either OS — the first live `run` checks it and
interactively prompts for anything missing (`AP_USERNAME`/`AP_PASSWORD`, etc.), then
saves your answers; or fill it in on the GUI's **Settings** tab (saved passwords are
never shown there; a blank field keeps what is saved). See `DOCUMENTATION.md`'s
Installation section for a full step-by-step Windows walkthrough (cloning the repo, the
execution-policy fix if activation is blocked, and other Windows-specific notes like
colors and `.env` permissions).

`inventory/hosts.yaml` is the real, git-tracked inventory (production only) - already
there, nothing to copy. See `DOCUMENTATION.md` for the field reference if it ever needs
editing.

---

## Running

Run from the repository root.

```bash
auto-patchinator run                       # LIVE, production (the default)
auto-patchinator run --dry-run             # simulate only, no SSH - safe any time
auto-patchinator check-connectivity        # verify SSH to every host before a live run
auto-patchinator health-check              # read-only cluster checks + a report in reports/
auto-patchinator gui                       # the same, from a page in your browser
```

`--excel` and `--inventory` are both optional: drop each month's wave file in a
`plans/` directory and the tool will find it; the inventory defaults to
`inventory/hosts.yaml`. The PAS/CyberArk gateway always comes from `hosts.yaml`'s
`pas_gateway` - there's no CLI override.

A run is full-auto: every action runs back to back, one line each. It stops to ask only
for manual steps (another team's step finished? mail sent?), actions it can't do on a
host (done by hand, it shows the command), the KV store clean (once per run) and
failures (retry / mark done / skip / quit). An interrupted run can always be resumed by
rerunning the same plan.

`auto-patchinator gui` serves a page on `127.0.0.1` only and opens it in your default
browser (`--no-browser` to only print the link; the link carries the session's access
token). Tabs: **Patch wave** (pick or upload the plan, dry run or LIVE — a LIVE run needs
`LIVE` typed to start), **Health check**, **Connectivity**, **Settings**. Questions show
up as cards; **Stop** finishes the actions in flight and asks whether to keep the
progress. Keep the terminal open: Ctrl+C there stops the GUI (a running wave first
finishes the actions in flight and keeps its progress).

---

## Tests

```bash
pip install -e ".[test]"     # pytest + httpx
python -m pytest
```

`main` is branch-protected — a passing `test` CI check is required before merging.
