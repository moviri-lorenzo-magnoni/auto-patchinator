# TODO

Open items, roughly in priority order. What is done is in `CHANGELOG.md`.

---

## Short-term improvements

- [ ] **First LIVE wave from the GUI** (0.2) — `auto-patchinator gui` has driven full dry runs of
  the Wave 11 plan through its API (same `RunSession`/`RunEngine` as the terminal; the report is
  identical to the terminal's), but no LIVE run, health check or connectivity check has gone
  through it yet. Watch the first of each closely; the terminal stays the fallback. The captain
  revert is five actions since 0.2 (members, 90 s settle, captain, bootstrap, confirm): not yet run
  live either.

- [ ] **Small review notes (0.2)** — skipping a failed `revert_election_members` goes straight on to
  the captain part (the failure card could warn); a LIVE `WAIT` uses `time.sleep`, so Stop waits for
  the 90 s settle to end; `tools/captain_switch` says "CyberArk-GUI-only" also when only the Splunk
  API logins are missing.

- [ ] **Automate `send_mail`** — every Excel step ends with a manual `send_mail` action.
  Implement SMTP sending (server / credentials from `.env`, recipients configurable per
  step or globally) and change the action kind from `MANUAL` to `PLAIN`.

- [ ] **Indexer S&R factor check** — basic post-restart search/replication factor
  verification, via `load_splunk_api_credentials()`. Deferred to v2 but the credential
  dependency is now resolved, not implementation complexity.

---

## Nice-to-have / v2

- [ ] **Windows CI job** — `.github/workflows/ci.yml` only runs on `ubuntu-latest`
  today. Windows support is code-reviewed and documented (see "Recently done" above)
  but not automatically tested; add a `windows-latest` entry to the job matrix if it's
  ever worth the extra CI minutes.

- [ ] **Containerize the app** — package the tool as a Docker image so it can run
  without a local Python/venv setup. Things to work out:
  - Base image with Python 3.10+ and the pinned deps (openpyxl, PyYAML, paramiko,
    python-dotenv) installed via `pip install .`.
  - The tool is *interactive* (prompts throughout a run) — needs `docker run -it` and
    a documented invocation, not a fire-and-forget entrypoint.
  - `inventory/`, `plans/`, `state/`, `logs/`, `reports/`, and `.env` all need to be
    bind-mounted volumes (or a single mounted project dir) so they persist across
    container runs and stay off the image — none of that sensitive data belongs baked
    into a layer.
  - Credentials (`AP_USERNAME`/`AP_PASSWORD`, future `SPLUNK_API_*`) should be passed
    via `--env-file .env` or `-e`, never `ARG`/`ENV` in the Dockerfile.
  - Decide whether `check-connectivity` and `run` need real outbound SSH from inside
    the container (they do) — confirm the corporate network/VPN path to the PAS
    gateway is reachable from wherever the container runs.
  - 0.2's GUI binds 127.0.0.1 only and checks the Host header; a container would need
    its port published to the host's loopback only (`-p 127.0.0.1:8765:8765`) and the
    server to accept that bind, never an open interface.

---

## Dreams

- [ ] **Mail-triggered step progression** — parse incoming confirmation emails (from
  other teams signalling their step is complete) to automatically unblock external
  dependencies, eliminating the manual "confirm the other team finished" prompt.

- [ ] **Automatic step-completion notifications** — send a structured email at the end
  of each step automatically (the `send_mail` action above), so downstream teams and
  the change record are updated without operator intervention.
