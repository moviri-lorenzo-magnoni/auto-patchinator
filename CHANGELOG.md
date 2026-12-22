# Changelog

## 0.2.0 (2026-12-21, branch `v0.2`)

### Running a wave
- Full-auto is the only run mode, and `--dry-run` simulates it. Task-by-task, the manual guide,
  back/jump and the per-step mode question are gone, and so are `--full-auto-mode` and `--verbose`.
  A run still pauses for the manual steps (other teams' dependencies, the mail, actions forced manual),
  for the KV store question (once per run) and for failures (retry / mark done / skip / stop).
- New `auto-patchinator gui`: a local web page that runs a wave, the health check and the connectivity
  check, and edits the `.env` logins. It is served on 127.0.0.1 only and the link it prints carries an
  access token. The terminal stays a full front end: `run`, `check-connectivity` and `health-check`
  work as before, and both front ends drive the same run session. The page has a light and a dark
  theme: it follows the system until **Settings > Appearance** picks one (remembered in that browser).
  In the run view the question cards sit below the steps, "waiting for you" is violet (amber is kept
  for warnings) and a line joins the dots of a lane's actions, which run one after the other.
  The step rail names a step's hosts by site and role ("RM SHs (5)", "MI MSO SHs (3)"). The health
  and connectivity tabs have a Stop button: no new host or check starts, the ones in flight finish
  (`POST /api/check/stop`; a stopped health-check report gets `-stopped` in its name).
  A polish pass keeps colour for states only (neutral Stop/Start labels, links, focus and
  selections; grey SKIP), uses hairline card edges, 3:1 input borders, and question cards with
  the state lamp before the title instead of a thick coloured stripe.
  Actions done by hand show a hand icon (lanes, plan preview, question card). Every action opens a
  detail panel on the right: timing (or "to be done" with its planned commands), attempts, and each
  command it sent with host, time, exit code and output, from the new `CommandRun` events.
  A **Branches** view (switch above the step, remembered in the browser) draws a step like a git
  history, left to right: a trunk at the centre fans out into a separate branch per host (a line of
  dots with a host label, in the host's state) and back in for the actions after the hosts; the
  lines fill in with each action's state as the step goes, and a running or waiting action (and its
  step's lamp) blinks.
  The step track runs across the top of the run page (both views), so the step below gets the full
  width. Once Proceed is answered, the pretest folds into one line with its counts and a lamp in its
  worst result's colour; a click opens it again.
- The end-of-wave captain revert is five separate actions (`captain_revert_actions`): election back
  on the other members, a 90 s settle (a plain wait), election back on the temporary captain, the
  bootstrap, and the poll that confirms a dynamic captain. Each has its own state, retry, skip and
  report line, so a failed bootstrap is retried without redoing the members. `captain_switch
  --action dynamic` runs them in order and stops at the first failure. A run saved before this
  change no longer matches the plan and is replaced by a fresh one.
- A complete wave hides its steps behind a *Wave finished* banner (steps, duration, actions run,
  confirmed by hand, skipped); **Show the steps** brings them back. A stopped run keeps its steps.
- The health-check and connectivity tabs list every row (host, identity, check) as soon as the
  check starts, then fill each in as its answer comes: *Checking* (blinking) for the hosts in
  flight, *Waiting* for the queued ones, *N of M checked* in the heading. New events `CheckPlan`
  and `CheckProgress`; `CheckLine` names its section. The health check reports each check as it
  ends instead of each group (the terminal prints a group's heading first, then its lines as
  they come), and after a stop lists the planned hosts it did not reach as not checked.
- Connectivity's host picker has one box per column (role) and one per site (*All of Milano*,
  *All of Roma*) that tick or clear all their hosts, e.g. every search head in one click.
- The report shown at the end of a run or a health check has **Copy** (its markdown to the clipboard)
  and **Download** (saved under its file name on disk) buttons; both use the text the page shows.
- Dry and LIVE runs keep their progress apart: a dry run saves it in `state/dry-run/`, a LIVE run in
  `state/`, and every saved run records its mode (`RunState.dry_run`). A run is offered for resume only
  in its own mode, so a LIVE run can never take over a dry run's progress (it would skip every action
  the dry run marked done), and a dry run never prunes or deletes a LIVE run's state. Files saved
  before this change carry no mode and stay where they are (`state/`, the LIVE side). The plan
  preview reports the stopped run of the selected mode (`/api/run/prepare` returns `resumable` for
  LIVE and `resumable_dry`).
- A dry run has a pace: each simulated action takes 10 s by default (`--dry-run-seconds S`, or
  **Seconds per action** in the GUI; 0 = at once, at most 600), so it looks like a real run. A stop
  cuts the hold short; the library default (`RunOptions`) stays 0, so the tests stay fast.
- A dry run shows every command a live run would send: the captain transfer, the captain revert,
  the SHC sync check, the scheduling wait and the StreamSets actions now send their commands to a
  `DryRunConnection` instead of returning at once, and only skip the waits and the checks. A dry
  run never uses the caller's connection factory. Fixed: the captain revert's commands on the
  other members were missing from the detail panel (their threads lacked the action context).
- The test environment is gone: `inventory/hosts.yaml` lists production only, `--environment` is
  removed, and an inventory that still has an `environments:` block or a host `environment:` key is
  refused instead of silently mixing test hosts into production.
- `check-connectivity --max-parallel-hosts N` (default 1).
- A saved run that does not match the plan (another wave, or saved by an older version) is no
  longer offered for resume: a fresh run replaces it, with a warning.

### Terminal output
- Pretest and health-check results share one line format: `host  [check]  STATUS  detail`.
- A manual step also shows a `why:` line with the action's plain-language description.

### Inside
- `runner/controller.py` became `runner/engine.py` (`RunEngine`), which never prints or reads
  input: every event and every question goes through an `Operator` (`runner/operator.py`), the
  terminal's (`ui/terminal.py`) or the browser's (`ui/web/web_operator.py`).
- `app/session.py` (`RunSession`) is the one run flow both front ends use: pretest, proceed, resume,
  engine, keep-or-discard the progress, report. `app/wave.py` resolves a plan, `app/checks.py` runs
  the two read-only checks.
- Public helpers for `SKY/tools`: `config.paths.resolve_inventory_path`,
  `Inventory.pas_gateway_address()`, `preflight.splunk_show` / `check_kvstore`,
  `RunEngine.execute_action`.
- `UserFacingError`: the CLI prints it and exits, the GUI shows it.
- The run log writes to one file at a time (the pretest's log no longer also receives the run).
- New dependencies: `fastapi`, `uvicorn` (and `httpx` for the tests).

## Before 0.2

The "done" history of `TODO.md`, moved here verbatim on 2026-12-21. It describes the tool as it was
at the time, including the run modes, flags and test environment that 0.2 removed.

### Recently done

- [x] **SHC sync check after the last stretched search head is back up** (2026-11-23, operator:
  "once all the search heads of the stretched SHC are up again check if any is out-of-sync and,
  if so, suggest the resync command; the revert to dynamic must remain at the end of the
  activity"). New `ActionKind.SHC_SYNC_CHECK` / `shc_sync_check()` (`check_shc_sync`), injected by
  `_inject_captain_actions` as a post-group action of the last step that starts a stretched SH,
  before the (unmoved) end-of-plan revert. `RunController._execute_shc_sync_check` reads
  `show shcluster-status --verbose -auth` (temporary captain first, other members as fallback,
  re-reads every 30 s for up to 180 s so a member still registering is not flagged) and
  `splunk_cli.sync_problems` classifies each host: not listed / `out_of_sync_node` != 0 ->
  FAILS with `splunk resync shcluster-replicated-config` to run as splunk on that member (the
  operator runs it, then picks retry; the tool never runs it); listed but not Up -> reported
  without the resync. Forced manual without Splunk API credentials. 24 new tests
  (`tests/test_controller_sync_check.py`, `test_splunk_cli.py`, `test_run_plan.py`); the two
  automatic-mode kvstore tests got one more scripted ENTER for the new forced-manual step. The
  dry-run of the Wave 11 plan puts it in step 44 (last stretched-SH start) and keeps the revert
  in step 88. **Not verified live:** the failure path ran only against fakes; the parsing
  matches the real `show shcluster-status` shape. A state file saved BEFORE this change must not
  be resumed (a post-group list gains one action; state is index-based): start a fresh run.
  Background: `prdrmlbbspksh03` stayed out of the cluster ~4 days (2026-11-19 -> 11-23) until
  that resync.

- [x] **Captain revert pauses 90 s between the other members and the captain** (2026-11-23,
  operator: the revert seemed to fail in the last patching activity, "maybe the procedure
  was too fast, a 90s sleep between step 1 and 2 would help"). `captain_revert_dynamic` now
  sets `Action.settle_seconds = CAPTAIN_REVERT_SETTLE_SECONDS` (90, `actions/sequences.py`);
  `_execute_captain_revert` sleeps that long after every other member re-enabled election
  and before touching the captain/bootstrap (skipped when a member failed, and in dry-run).
  Shared with `tools/captain_switch --action dynamic`. 3 new tests in
  `tests/test_controller_captain.py`. **Hypothesis, not verified live:** the local reports
  (11-16/17, 11-18) record `revert_captain_dynamic: success` every time and the post-wave
  health check (11-17 00:35) showed `election=dynamic`; the only failures there were
  `wait_for_scheduling_resumed` timeouts on prdmilbbmsosh02/03 (MSO, already removed
  2026-11-17). The failing run itself is not in `logs/`. If the revert still fails, get its
  error text first.

- [x] **Captain revert moved to the end of the wave** (2026-11-18, operator: "the captain
  revert to dynamic must be done at the end of the patching activity instead of
  immediately after turning up again the SH"). `_inject_captain_actions`
  (`plan/run_plan.py`) used to append `revert_captain_dynamic` to the post-group
  actions of the last stretched-SH *start* step; it now appends it to the post-group
  actions of the LAST step of the whole plan (so any later forwarder/indexer/deployer
  start still runs on the static captain), still before that step's `send_mail`. The
  temporary captain is computed as before (other site of the last stretched-SH start
  step); still no revert when the plan has no stretched-SH start. Tests:
  `tests/test_run_plan.py` (updated + 2 new). Not run live (dry-run/unit only). Note for
  the operator: if the run stops before its last step, the cluster is left on the static
  captain, and the next pretest flags it (`captain_and_election`).

- [x] **Run reports now show real event timestamps and every failed attempt, not
  just the final outcome** (2026-10-28, operator feedback on the run report: "the
  event timestamp could be really helpful, also it should be a little more verbose
  showing the failed attempts and not just the final success"). Two latent bugs
  made this impossible before: `ActionState.updated_at` was set once by its
  dataclass default factory at construction and never touched again, so every
  action's timestamp in a report was simply when the `RunState` object was built,
  not when the action actually ran; and a retry (or an operator "mark done
  manually"/"skip" override chosen after a failure, with or without retrying
  first) overwrote `status`/`output`/`error` in place, so a failed attempt left no
  trace anywhere outside the per-run DEBUG log once something superseded it. Fixed
  both: `RunController._save_action_state(action_state)` (new helper, wraps
  `self._save()`) stamps `action_state.updated_at = now_iso()` immediately before
  persisting, and replaces every `self._save()` call site in `runner/controller.py`
  that follows a terminal/in-progress status change (`_execute` and its
  `_execute_scheduler_wait`/`_execute_streamsets_pipeline`/`_execute_captain_transfer`/
  `_execute_captain_revert` helpers, the manual-guide confirm/skip paths, forced-manual
  auto-confirm, the kvstore-clean decline path, and both the automatic- and
  task-by-task-mode failure menus) - `self._save()` itself is now only used for the
  unrelated `current_step` bookkeeping save in `run()`. `ActionState.archive_if_failed()`
  (`state/models.py`, new method) appends a `{"status", "output", "error", "at"}`
  snapshot to a new `ActionState.history` list when the current status is `FAILED`,
  called right before every place that can overwrite a `FAILED` action with something
  else - `_attempt_with_retry`'s retry-loop continuation and its own d/s choices
  (archived once, right when the failure is first detected, so it isn't lost whichever
  way the operator responds), `_handle_action`'s direct d/s (task-by-task mode without
  ever choosing "run" again), manual-guide's single and batched confirm/skip, and
  `_confirm_kvstore_clean_auto`'s decline branch (reachable on a resumed run if
  `clean_kvstore` had previously failed). `history` defaults to `[]` and round-trips
  through `to_dict`/`from_dict` (old state files without the key load fine).
  `reports/report.py`'s `generate_markdown_report` renders every action line
  leading with its timestamp truncated to date+time-to-the-second (`_format_
  timestamp`, drops microseconds and the UTC offset - e.g. `2026-10-27T22:07:37`),
  positioned right before the host it ran on: `- <timestamp> [<host>] <action>:
  <status>`. An action with no `history` stays that one line (the common case);
  one with `history` expands into a `<timestamp> attempt N: <status> - <error>`
  line per archived attempt followed by a `<timestamp> final: ...` line (operator
  follow-up, 2026-10-28: originally the timestamp trailed each line as `(at
  <full-iso-timestamp>)` - moved to the front and truncated for readability). New
  tests: `tests/test_reports_report.py` (report rendering), `tests/test_controller_
  retry_history.py` (end-to-end through `RunController` - retry-then-succeed and
  mark-done-after-failure both archive the attempt), plus three new cases in
  `tests/test_state_store.py` (`archive_if_failed`'s own behavior, a save/load
  round trip, and old-state-file backward compatibility). 277 tests passing (266 +
  11 new). The latest real run's report (`reports/report-Vulnerability_Plan_
  Wave10_27on28_10_26_v5-20261027T230737.md`) was regenerated from its state
  file with these changes; since that run predates the `updated_at`-stamping fix
  (every one of its 104 actions' `updated_at` was frozen within ~1ms of each
  other at plan-build time, and `history` was empty everywhere - nothing had
  ever recorded a failed attempt), the operator asked whether the real
  per-action timestamps could be recovered just this once. They could: the
  run's own DEBUG audit log (`logs/run-<run_id>.log`) has a real wall-clock
  timestamp on every "executing"/"success"/"failed"/"error running"/"operator
  chose"/"operator answered" line, so a one-off script (not committed -
  `/tmp/.../scratchpad/backfill_timestamps.py` for this session) parsed it,
  converted local (Europe/Rome, UTC+1 for this run's whole span) to UTC, and
  patched `updated_at`/`history` directly in the saved state JSON (`store.save`
  was deliberately NOT used, since it also touches `RunState.updated_at` via
  `touch()` - would have overwritten the real run-completion time with today's
  date; a `.bak` copy of the original was kept alongside it in `state/`). All
  104 actions matched something in the log - none left unresolved. This surfaced
  the run's real retries: 3 search heads' `wait_for_shcluster_member_healthy`
  timed out once each at ~01:09 (the operator chose `q` to pause and resumed
  the run later - 2 of them then passed on retry; the third, `prdmilbbspksh04`,
  timed out a second time at 01:38 and was marked done manually), its
  `wait_for_scheduling_resumed` likewise timed out once and was marked done
  manually, and 3 indexers' `disable_boot_start` hit a 60s SSH timeout twice
  each (the splunk user had no sudoers entry for it on those hosts, so `sudo`
  sat waiting on a password prompt neither side could answer - see
  `TimeoutReadingShell` in the traceback) before succeeding on a third retry.
  Backfilling this also surfaced a real, independent bug: marking an action
  done after a failure (`choice == "d"`, in both of `_attempt_with_retry`'s and
  `_handle_action`'s failure-menu branches, plus the three manual-guide/forced-
  manual confirm-success paths) set `status = SUCCESS` without clearing the
  superseded failure's `error`, so the report rendered the self-contradictory
  `final: success - timed out after 600s...`. Fixed at both ends: every one of
  those branches now also sets `action_state.error = None`, and
  `reports/report.py`'s `_format_action_lines` additionally ignores `action.
  error` whenever `action.status == ActionStatus.SUCCESS` regardless of how it
  got there, so this can't resurface from a path that forgets to clear it
  (new test: `test_stale_error_is_ignored_on_a_success_action`). The header's
  `Updated:` line was never affected (`RunState.updated_at` was already touched
  correctly) and always showed the real completion time. Everything from the
  next real run onward gets accurate timestamps/history live, with no
  backfilling needed.
- [x] **Merged the search-head post-restart membership-health check into the
  scheduling-resumed check - one step per node instead of two** (2026-10-28, operator
  feedback after reviewing the new `health-check` subcommand's live output: checking
  cluster membership and scheduling separately was overdoing it). A search head that
  is actually receiving delegated scheduled searches is, by definition, already a
  healthy cluster member - scheduling resumed is the stronger signal and implies
  membership health, so the separate membership-only poll added no information the
  scheduling poll didn't already cover. Removed entirely rather than left dormant:
  `wait_for_shcluster_member_healthy()` (`actions/sequences.py`), the
  `ActionKind.CLUSTER_WAIT` kind and its validation (`actions/types.py`), and
  `RunController._execute_cluster_wait` + its dispatch branch/is_forced_manual entry
  (`runner/controller.py`) are all gone - `wait_for_scheduling_resumed`
  (`SCHEDULER_WAIT`) is now the sole post-restart health gate in both
  `search_head_stretched_sequences()` and `search_head_simple_sequences()`'s start
  halves. `parse_shcluster_members`/`member_health` (`executor/splunk_cli.py`) are
  unaffected and still used elsewhere (the `health-check` subcommand's
  `cluster_membership` check, `find_member` by `CAPTAIN_TRANSFER`'s verification
  poll) - only the one dedicated wait-action call site was removed.
  `tests/test_controller_cluster_wait.py` (7 tests) deleted; `tests/test_sequences.py`
  and `tests/test_controller_automatic.py` updated for the shorter sequence/one fewer
  forced-manual confirmation. 266 tests passing (273 - 7 deleted).
- [x] Unit test suite (`tests/`, 61 tests) covering excel parsing, action mapping,
  dependency ordering, wave/host mapping, role sequences, inventory, PAS login string
  building, and state persistence/resume. Run with `python -m pytest` (install with
  `pip install -e ".[test]"`).
- [x] Auto-detect PAS gateway from inventory — `pas_gateway` in `hosts.yaml` is the only
  source (2026-09-21: the `--pas-gateway` CLI override was removed entirely, along with
  `--plan-sheet`/`--host-sheet` — a workbook that doesn't have a `Plan` sheet and a
  `List Host NO IT`-ish host sheet now fails with a clear "must follow the expected
  format" error instead of offering a per-run override).
- [x] `run` defaults to LIVE execution; `--dry-run` is the opt-in simulate-only flag
  (previously the reverse).
- [x] Three per-step operator modes: automatic (`a`/`A`, or `--full-auto-mode`),
  task-by-task (`t`), and manual guide (`m` — prints each task's command/host/user/why
  one at a time, nothing executed, no ssh commands since the team connects via WinSSH).
- [x] Failures now show in red with a dedicated retry menu instead of silently
  re-prompting; automatic mode shows an animated "..." while an action runs.
- [x] Full DEBUG audit logging to `logs/run-<id>.log` (SSH send/receive, operator
  choices, passwords redacted).
- [x] **New `SCHEDULER_WAIT` action: confirm scheduling actually resumed after a
  search head restarts, not just basic cluster membership health** (2026-10-22, real
  incident). Last night's Roma search-head patch completed cleanly (every
  `wait_for_shcluster_member_healthy` poll passed), but the next morning scheduled
  searches delegated by the captain to those Roma hosts were failing with
  `status=delegated_remote_error, reason="Remote Scheduler is not ready to receive
  jobs. Most likely reason for this is that requisite pool members have not joined"`
  (`_internal` `sourcetype=scheduler`/`splunkd.log`) - restarting Splunk on just those
  nodes fixed it. Root cause: `wait_for_shcluster_member_healthy`'s `member_health`
  check (`status`/`out_of_sync_node`/`restart_required`) only confirms basic
  shcluster replication/membership health - it has no visibility into whether the
  search scheduler's delegation pool separately accepted the member back, and
  doesn't keep watching after its own poll succeeds, so a member that looked fine
  right after restart could silently sit in this broken state for hours before a
  real scheduled search exposed it. Not a captain-transfer/revert bug - that
  mechanism has run clean across all three live incidents so far (see "Captain
  transfer live state" project memory); this is a separate Splunk subsystem.
  - New action: `wait_for_scheduling_resumed` (`actions/sequences.py`), appended
    right after `wait_for_shcluster_member_healthy` in both
    `search_head_stretched_sequences()` and `search_head_simple_sequences()`'s start
    halves. Polls `splunk list shcluster-member-info -auth "<user>:<password>"` for
    `active_historical_search_count > 0` (the signal explored a few turns earlier in
    this same investigation - confirmed live against the real cluster first).
    10 min timeout / 5 min poll interval (operator-specified) - deliberately
    generous since the real gap was observed to persist for hours, and two poll
    attempts (5 min, 10 min) is enough to not flag a merely-mid-cycle host as broken.
  - New `ActionKind.SCHEDULER_WAIT` (`actions/types.py`) + `RunController.
    _execute_scheduler_wait` (`runner/controller.py`, mirrors `_execute_cluster_wait`
    exactly) + `executor/splunk_cli.py`'s `parse_member_info`/`scheduling_active`
    (new pure parsing helpers, same pattern as `parse_shcluster_members`/
    `member_health`). Same credentials/forced-manual gating as `CLUSTER_WAIT` -
    needs Splunk API credentials, forced manual otherwise.
  - On timeout, the failure message explicitly suggests the operator's own
    remediation guidance: wait a few more minutes and re-check by hand; if it's
    still not scheduling after that, a full restart of Splunk on that host has been
    observed to resolve it. Never an automatic restart - stays a suggestion in the
    failure text, same as every other failure in this tool (retry menu, operator
    decides).
  - Previewed the exact automatic-mode terminal output for both outcomes (driven
    through the real `_attempt_with_retry` wrapper, not just the inner function) -
    success: `[host] wait for scheduling resumed ... DONE`; failure: the standard
    red `FAILED` block with the remediation message, then the usual
    `[r]etry [d]one [s]kip [q]uit` menu.
  - Considered (and ruled out by the operator) a related ordering bug: transfer and
    revert each independently recompute their captain host via
    `captain_candidate(_other_site(p))` rather than sharing one value - this could
    diverge if a single wave patched stretched-SH hosts on both sites in separate
    groups. Operator confirmed that scenario never happens in this environment, so
    left as-is, not fixed.
  - 13 new tests (6 in `tests/test_splunk_cli.py`, 7 in new
    `tests/test_controller_scheduler_wait.py` mirroring
    `tests/test_controller_cluster_wait.py`'s structure) - 231 total suite.
- [x] **New `health-check` subcommand: read-only cluster health checks, printed to the
  terminal and written to a markdown report** (2026-10-28, operator request - we'd been
  doing a lot of ad-hoc live diagnosis this way already, via one-off scripts, and
  wanted it as a real, repeatable command). Entirely new, additive code
  (`auto_patchinator/healthcheck/`) - the "running in PROD, be careful touching
  already-tested code" constraint was explicit, so this module deliberately does NOT
  import `preflight.py`'s private helpers even though it reimplements some of the same
  parsing (e.g. KV store member parsing) - self-contained instead of coupling to
  another module's internals. Reuses the stable, already-multiply-used *public*
  helpers in `executor/splunk_cli.py` (`parse_captain`, `parse_shcluster_members`,
  `member_health`, `find_member`, `parse_member_info`, `scheduling_active`) and
  `executor/connectivity.py`'s `check_connectivity`, unmodified.
  - `auto-patchinator health-check --group {search-heads,forwarders,indexers,full}` -
    `--group` is optional; omitting it prompts interactively (same "skip the prompt by
    passing the flag" pattern as `--full-auto-mode` for `run`).
  - Declarative per-group check registry (`healthcheck/checks.py`): each group is a
    tuple of `(check_name, fn)` pairs, `fn(ctx) -> list[CheckResult]`; adding a new
    check to an existing group is exactly one line. `GROUPS` is the top-level registry
    the CLI, terminal printer, and markdown report all walk generically.
  - Search heads: `cluster_membership` (per-host, same `member_health` rule the
    search-head wait action used to use before it was merged away - see below),
    `captain_and_election` (cluster-wide - asks whichever member
    answers first, same pattern as the pretest's captain check; a *static* captain is
    reported informationally, not as a failure - transfer/revert deliberately leave a
    cluster on a static captain for a while during a wave), `scheduling` (per-host,
    reuses `scheduling_active` - see the `SCHEDULER_WAIT` entry above for why this is a
    separate signal from membership health), `kvstore_sync` (cluster-wide, reimplements
    `preflight.py`'s `_check_kvstore` regex algorithm independently rather than
    importing it - see module docstring).
  - Forwarders: `up` (thin wrapper around `check_connectivity`, unmodified).
  - Indexers: `cluster_membership` and `search_replication_factor`, added once
    `prdmilbbspkdp01` (the Milano deployer host, confirmed live by the operator to also
    be the one and only indexer cluster manager for this fleet's single multi-site
    cluster - `INDEXER_CLUSTER_MANAGER_HOSTNAME` in `checks.py`) came back from
    patching and its real `splunk show cluster-status --verbose` output could be
    captured and parsed against. One query to this one host reports on every indexer
    peer on both sites (unlike the two separate search-head clusters above), so there's
    one cluster manager to query, not one per role/site. Live-verified against real
    production the same day: correctly surfaced Milano's indexers as `Stopped`
    mid-patching and both site factors as not-yet-met, Roma's as healthy.
  - `healthcheck/report.py`'s `write_report`/`generate_markdown_report` mirror
    `reports/report.py`'s same `write_report(...) -> Path` pattern - grouped markdown
    tables, one per group/check, plus a summary line. Reports land in `reports/`
    (gitignored, not pruned, same as the wave-run report).
  - 36 new tests (`tests/test_healthcheck_checks.py`, `tests/test_healthcheck_report.py`)
    - monkeypatch the module's one seam (`_run_splunk_command`) and
    `check_connectivity`, same style as `test_preflight.py`'s `_splunk_show`
    monkeypatching. Full existing suite (231 tests) passes unchanged, confirming
    nothing pre-existing was touched.
  - Known gap, not yet fixed: the per-host SHC loops (`_shc_membership`,
    `_shc_scheduling`) are fully sequential - `ctx.max_parallel_hosts` is threaded
    through `CheckContext` but not actually used for concurrency there (only
    `_fw_up_check` uses it, via `check_connectivity`'s own `max_workers`). A
    `--group search-heads` run across the full fleet (13 hosts) took several minutes
    live. Terminal output is also batch-printed per group rather than streamed
    per-result. Worth revisiting if this command gets used often enough for the wait
    to matter.
- [x] **Verbose per-host progress for `CAPTAIN_TRANSFER`/`CAPTAIN_REVERT` in automatic
  mode** (2026-09-24, operator feedback after the live transfer test: the terse
  `"[group] transfer captain static ... DONE"` line every other automatic-mode action
  gets wasn't enough for a multi-minute, multi-host conf change - especially coming
  right after the earlier live-test confusion over what looked like a stalled/
  incomplete transfer). Both actions now print their own progress as they go:
  `_print_captain_progress` (new small helper, `_console_lock`-held) prints a line for
  each phase - setting the captain, re-enabling election, bootstrapping - and
  `_run_captain_config_command` (shared by both actions' "every other member" step)
  now prints a per-host `[hostname] OK`/`FAILED` line as each one completes, from
  inside its worker thread. The poll loop for both actions now prints every attempt
  (elapsed time + the raw `label`/`dynamic_captain` fields) instead of only logging it
  at DEBUG level - directly answers "is this actually still working or stuck?" without
  needing to tail the log file. `_handle_action_auto` forces `animate=False` for these
  two action kinds specifically, since the extra print lines would otherwise collide
  with the single-line dot-spinner's in-place `\r` redraw (same static-line/heartbeat
  path concurrent per-host actions already use). Verified via existing
  `tests/test_controller_captain.py` fixtures run with `pytest -s` (output capture
  off) to see the actual formatting - no test changes needed, output didn't affect any
  assertion.
- [x] **Fixed: CI's `--dry-run` smoke test crashed with `EOFError`** (2026-09-24, found
  from the actual CI failure notification for commit `54c8c42`). Root cause: the `.env`
  completeness check (`ensure_env_credentials_complete()`, added earlier the same day -
  see below) ran unconditionally at the very top of `cmd_run`, before the `--dry-run`
  branch even existed. CI's fresh checkout has no `.env` and pipes a single `n` to
  stdin for the "Proceed with this plan?" prompt; the credentials check consumed that
  `n` as its first field's answer, then called `input()` again for the next field with
  stdin already exhausted, raising an unhandled `EOFError`. Two fixes, both belt-and-
  suspenders: (1) `cli.py:cmd_run` now only calls `ensure_env_credentials_complete()`
  when `not args.dry_run` - matches every other credential-touching step
  (`prompt_credentials()`, the pretest), since `--dry-run`'s whole point is "no SSH at
  all" and it shouldn't need or prompt for credentials either; (2)
  `ensure_env_credentials_complete()` itself now checks `sys.stdin.isatty()` and skips
  silently (no prompt, no crash) whenever stdin isn't interactive, so *any* future
  non-interactive invocation degrades gracefully instead of hitting the same `EOFError`
  class of bug. Reproduced locally first (temporarily moving `.env` aside and clearing
  the credential env vars, then running the exact CI command) to confirm the crash,
  then again after the fix to confirm a clean exit. 1 new test in
  `tests/test_credentials.py` (20 total); `.github/workflows/ci.yml` itself needed no
  change.
- [x] **Dropped `inventory/hosts.example.yaml`** (2026-09-24, operator feedback: "host
  will always be the same there's no need for an hosts.example.yaml") — unlike `.env`,
  there's only ever one real inventory for this team's fixed estate, and `hosts.yaml`
  itself is already tracked in git (no sensitive personal data in it) and present from
  a clone, so a separate "template to copy from" was pure redundancy - and had already
  drifted stale (old `idx`→`ix` hostname rename, missing the `test` environment
  entries, missing the top-level `environments:` block). Removed the file and every
  reference to it: `cli.py`'s missing-inventory error message and its test
  (`tests/test_cli_defaults.py`), `scripts/gen_ci_fixture.py`'s docstring, and
  `.github/workflows/ci.yml`'s `--inventory` flag - **which was still pointing at the
  file being deleted**, so this would have silently broken CI if missed. `README.md`/
  `DOCUMENTATION.md` updated to match (inventory setup is now "already there, nothing
  to do" rather than a copy step).
- [x] **Windows installation instructions expanded into a full step-by-step walkthrough**
  (2026-09-24) — `DOCUMENTATION.md`'s §3 Windows subsection (renamed "Installing on
  native Windows") used to explain *why* the tool works identically on Windows without
  actually walking through getting it installed there (assumed Python/git already
  present, jumped straight to the venv commands). Now numbered end to end: installing
  Python 3.10+ (with the "Add to PATH" gotcha called out), getting the code
  (`git clone` or a GitHub ZIP download for operators without git), venv setup, install,
  credentials (now points at the new `.env` completeness prompt from the previous
  entry instead of a manual `copy`/edit step), inventory setup, and verifying with
  `check-connectivity`/`--dry-run` before a live run. `README.md`'s Windows quick-start
  trimmed to match and pointed at the full walkthrough.
- [x] **Stronger SSH connect retry: exponential backoff + jitter, fail-fast on auth
  errors** (2026-09-24) — found live: frequent `Error reading SSH protocol
  banner...[Errno 104] Connection reset by peer` errors, most likely the PAS gateway
  resetting some handshakes when several land at once (`--max-parallel-hosts` defaults
  to 3, and `CAPTAIN_TRANSFER`/`CAPTAIN_REVERT` open several ad-hoc connections
  concurrently on top of that). The existing retry in `SSHConnection.connect()`
  (`executor/ssh.py`) was only 2 attempts with a flat 3s delay - not enough headroom,
  and with no jitter, hosts that failed together in the same burst would retry in
  lockstep and could hit the gateway together again. Now: `_CONNECT_RETRIES` = 5,
  `_connect_retry_delay()` gives exponential backoff (2s/4s/8s/16s, capped at 20s)
  with ±30% jitter so concurrent hosts desynchronize on retry. Also narrower than
  before: `_is_transient_connect_error()` only retries connection-level flakiness
  (`paramiko.SSHException`/`OSError`/`EOFError`) - a wrong password or rejected host
  key (`AuthenticationException`/`BadHostKeyException`) fails on the first attempt
  instead of burning the whole backoff schedule before telling the operator their
  credentials are wrong. 6 new tests in `tests/test_ssh_helpers.py`.
- [x] **`.env` completeness check, run before any plan/Excel work** (2026-09-24) — found
  live: `.env` had gone missing from this machine entirely (not a code change - just
  discovered mid-session), and today's pretest log
  (`logs/run-pretest-20260924T150526.log`) had real `Authentication failed` errors for
  several search heads as a result, since credential gaps used to only surface lazily,
  wherever the first feature that needed them happened to hit the gap. `cli.py:cmd_run`
  now calls `executor/credentials.py:ensure_env_credentials_complete()` first thing,
  before `--excel`/`--inventory` resolution: checks `AP_USERNAME`/`AP_PASSWORD` plus the
  four Splunk-API/StreamSets-API fields (`ENV_CREDENTIAL_FIELDS` — deliberately excludes
  the alternative `SPLUNK_API_TOKEN`, since nothing in this codebase's real command
  paths consumes a bare token, only `-auth user:password`), prompts for whatever's
  missing (blank input skips a field - AP_USERNAME/AP_PASSWORD are the only ones this
  tool can't run without, still enforced downstream by the existing
  `prompt_credentials()`/`load_*_credentials()` fallbacks, not duplicated here), and
  writes answers back into `.env` (`_write_env_values` - updates an existing `KEY=...`
  line in place, appends one for a key not already present, leaves every other line
  untouched; builds a fresh `.env` from `.env.example`'s structure, comments and all, if
  `.env` doesn't exist yet at all; `chmod 600`s the file afterwards, best-effort). Same
  change also switched the password prompt in `prompt_credentials()` from
  `getpass.getpass()` to a plain `input()` — **terminal input is no longer masked
  anywhere in this tool**, operator's explicit preference (easier to verify what was
  typed/pasted than a blind prompt; `.env` itself already isn't visible to anyone
  without shell access to this machine). Two fields also get per-field guidance in the
  prompt itself (`_FIELD_HINTS`/`_FIELD_DEFAULTS`/`_prompt_text`): `AP_USERNAME` is
  hinted to use the operator's own day-to-day Splunk login (no sensible default);
  `SPLUNK_API_USER` is hinted to use the Splunk admin account and defaults to `"admin"`
  on blank input (shown as `[admin]` in the prompt - deliberately not an actually
  editable pre-filled field, which would need the `readline` module and break native
  Windows support). 10 new tests in `tests/test_credentials.py` (19 total).
- [x] **Fixed: `run_plain_with_secret` leaked the Splunk admin password into
  `logs/run-*.log` in cleartext** (found live, 2026-09-22, mid real wave-9 run — the
  password showed up ~194 times across the run log and both pretest logs from that
  session). Root cause: `send(..., sensitive=True)` redacted the *outbound* line, but a
  PTY locally echoes back whatever was just typed before the shell even processes it,
  and the `read_until()` immediately following that send logged that raw echoed buffer
  unconditionally - the redaction never covered the read side. Fixed by adding a
  `sensitive` flag to `read_until()` too, threaded through `run_plain_with_secret`'s
  read and (defensively, though not observed to actually leak - real password prompts
  suppress local echo) the `su`/`sudo` password read in `connect()`. Any log file
  written before this fix (this environment's `logs/run-Vulnerability_Plan_Wave9_*.log`
  and `logs/run-pretest-*.log` from 2026-09-21/22) still has the real password in
  cleartext on disk - rotate the Splunk admin credential and treat those specific files
  as sensitive until scrubbed/removed. Code fix only protects *future* runs - it can't
  retroactively fix a process already running with the old code loaded in memory.
- [x] **Fixed: a slow action in concurrent automatic mode (`--max-parallel-hosts` > 1)
  printed nothing at all between its `...` line and its result** (found live,
  2026-09-22, same session as above - a search-head-cluster captain's `stop_splunk`
  took ~4m45s vs ~30s for its non-captain peers, with total silence in between,
  indistinguishable from a hang; prompted a risky manual `splunk stop` on the real
  host from a separate session). The in-place animated-dots spinner only works
  single-threaded (it assumes it owns the terminal's last line), so it's deliberately
  off whenever more than one host may be printing at once - which left that path with
  no progress indication at all. `RunController._heartbeat` (a context manager
  wrapping that branch of `_attempt_with_retry`) now prints a new `still running (Ns)`
  line every 30s while a concurrent-mode action is still in flight.
- [x] **`clean_kvstore` confirmation asked once per run, not once per search head**
  (2026-09-22, operator feedback). Automatic mode used to ask "Also clean the KV
  store?" separately for every search head being started together (e.g. 3+ times for
  a 3-node group) - no reason for that, the answer is always the same decision for
  the whole run. `RunController._kvstore_clean_decision` (`None` until the first
  `clean_kvstore` action is reached, then locked in) is now checked before asking -
  the same `_console_lock`-held ask-if-needed pattern already used elsewhere also
  means concurrent hosts (`--max-parallel-hosts` > 1) can't race to ask twice.
- [x] Fixed: crontab was deleted with no backup taken first (see "Verify
  `backup_crontab`..." below for the remaining verification step).
- [x] **Default inventory path** — `--inventory` now defaults to `inventory/hosts.yaml`
  if omitted; a clear `SystemExit` error names the expected path if it's missing.
- [x] **Interactive Excel prompt** — if `--excel` is omitted, the tool looks for `.xlsx`
  files in a dedicated `plans/` directory first (most recent first), falls back to the
  current directory, and lets the operator pick a number or type a path; prompts for a
  path directly if none are found anywhere.
- [x] **`logs/` rotation** — `logging_setup.prune_old_logs` keeps only the 3 most
  recently modified `*.log` files, called automatically every time a run sets up
  logging.
- [x] **State pruning** — `store.prune_other_states` deletes every other `run-*.json`
  once the active run's state is saved, so `state/` only ever holds the current run.
- [x] **Splunk API credentials (scaffolding only)** — `SPLUNK_API_TOKEN` /
  `SPLUNK_API_USER` / `SPLUNK_API_PASSWORD` added to `.env.example` and loadable via
  `credentials.load_splunk_api_credentials()`. Nothing consumes them yet — see the
  StreamSets/captain-transfer/cluster-status items below, which now depend on this
  instead of needing their own credential plumbing.
- [x] **GitHub Actions CI** — `.github/workflows/ci.yml` runs `python -m pytest` plus a
  dry-run plan-resolution smoke test (`scripts/gen_ci_fixture.py` builds a synthetic,
  non-sensitive plan Excel referencing `inventory/hosts.yaml` hosts, since real wave
  Excels are gitignored) on every push and pull request. (2026-09-24: originally
  pointed at a separate `inventory/hosts.example.yaml` - removed, see "Dropped
  `inventory/hosts.example.yaml`" above - now points at the real inventory directly.)
- [x] **Branch protection on `main`** — PR + passing `test` status check now required
  before merge, configured in GitHub repo settings.
- [x] **Manual guide batches identical hosts** — patching a whole group (e.g. 5 search
  heads) used to show and confirm the same task list once per host. Hosts sharing an
  identical remaining task list + `su` hint are now shown once, with a "repeat on all
  N hosts" note, and confirmed together in one go; `i` falls back to per-host
  confirmation if one needs individual handling.
- [x] **Captain transfer/revert instructions readability** — the manual-guide text
  packed a numbered procedure and two long `shcluster-config` commands into one
  run-on paragraph. Restructured with explicit line breaks so each command sits on
  its own indented line, separate from the surrounding prose.
- [x] **Capital-letter "lock in" for task-by-task and manual guide too** — previously
  only `A` locked automatic mode for the rest of the run (`--full-auto-mode` did the
  same from the start). `T` and `M` now do the same for task-by-task and manual
  guide respectively (`RunController._locked_mode` generalizes the old `_full_auto`
  boolean to hold any of the three modes).
- [x] **Concrete captain-transfer hostnames instead of `<placeholder>`s** —
  `Inventory.captain_candidate(site)` picks the lowest-numbered stretched-SH host on
  the site not being patched (e.g. `prdrmlbbspksh01`), used consistently in both the
  transfer and revert manual instructions; the revert's `-servers_list` is now the
  actual full set of stretched-SH hostnames across both sites
  (`Inventory.stretched_sh_hostnames()`), not `<host1>,...`.
- [x] **Highlight literal commands in manual guide** — `su` hints, each task's `run:`
  line, and any 3+-space-indented line inside a `MANUAL` action's note (the captain
  transfer/revert commands) are now printed in bold cyan (`term.py`'s new `cyan`
  helper), so it's obvious at a glance what to type/paste vs. what's just explanation.
- [x] **Clear screen at the start of each step** — every step used to just keep
  scrolling past the previous one's output, making it hard to tell where the current
  step's output starts. `term.clear_screen()` clears the terminal's **visible** screen
  only (`\033[H\033[2J`, not `\033[3J`) at the start of every step - scrollback is
  untouched, so the operator can still scroll up to review earlier steps. No-op when
  stdout isn't a real terminal.
- [x] **Verified + documented native Windows support** — audited the codebase for
  POSIX-only calls (`pty`/`fcntl`/`termios`/`os.fork`/etc.) - none exist; every SSH
  command is a string addressed to the remote Linux hosts, irrelevant to the local OS.
  Added a "Running on native Windows" section to `DOCUMENTATION.md` (setup command
  differences, `.env` permissions without `chmod`, the `NO_COLOR` fallback for older
  `cmd.exe` consoles) — README just links to it now — plus a caution in CLAUDE.md to
  keep the codebase POSIX-call-free going forward.
- [x] **README trimmed to a lean quick-start** — Requirements/Files-you-maintain/full
  Commands+flags/Interactive-run-modes tables/Output-files/Architecture/Action
  sequences/Captain transfer/Known limitations were all duplicated (in more depth) in
  `DOCUMENTATION.md` already; README now just covers setup, a handful of example
  commands, and a pointer to `DOCUMENTATION.md` for everything else.
- [x] **Manual guide "why" line made optional** — `--verbose` or an interactive prompt,
  asked once right after manual guide mode is first chosen (never asked at all if it's
  never used that run), controls whether the reasoning behind each action is shown.
- [x] **Dropped unit-file backup/restore, reordered stretched-SH KV clean** (2026-07-23)
  — a systemd override (drop-in) file now holds each node's customizations, so
  `enable_boot_start` regenerating the unit from a template no longer loses anything;
  `backup_systemd_unit`/`restore_systemd_unit` are gone from every role's stop/start
  sequence. Search-head-stretched's start sequence now cleans the KV store *before*
  `start_splunk`, not after, since the store must be cleaned while Splunk is down.
- [x] **Fixed a real dry-run failure against this month's ("23on24") wave file**
  (2026-07-23) — three issues stacked: (1) the exact-name `"Plan"` sheet lookup crashed
  on this wave's incidental `"Plan "` (trailing space) naming — `excel_parser.py` now
  tolerates whitespace-only differences without matching another team's `"Plan IT
  ..."` sheet; (2) the host-sheet substring fallback in `wave_mapping.py` would have
  silently picked a leftover `"..._old"` sheet over the current one when both matched
  — it now deprioritizes `_old`-marked sheets and raises instead of guessing if still
  ambiguous; (3) this wave labels our rows `Gruppo_referente == "Splunk Broadband"`
  (no `"AOM"` prefix, confirmed to be a legitimate recurring label, not a typo) — added
  to `DEFAULT_TEAM_FILTERS`, and `_load_team_steps` now warns (listing every label
  actually found) instead of silently resolving to an empty plan if a future wave uses
  yet another label none of the filters match.

- [x] **Automatic mode was reconnecting per action; now reuses one connection per
  (host, identity) per step, plus optional `--max-parallel-hosts`** (2026-09-09) —
  raised by the operator as "the automatic version is too slow." Two findings/fixes,
  same area of code:
  - **Per-action reconnect** (found while investigating): `RunController._execute` was
    opening a brand-new SSH+PAS-gateway login and re-running the full `su` handshake for
    *every single action*, not once per host as CLAUDE.md's architecture notes already
    claimed - a role like `search_head_stretched`'s start sequence (4 actions, 2
    identities) paid 4 full PAS logins + 4 su handshakes per host. Fixed: automatic mode
    now opens one connection per (host, identity) and reuses it across that host's whole
    action list for the step (`_HostConnections`), closing it once that host's block
    finishes. Deliberately **not** carried across steps - the host may be rebooted by
    another team's OS-patch action between a "Stop" step and its later "Start" step, so
    nothing survives past the step it was opened for. A retry after a failed command
    drops and reopens that identity's connection rather than reusing a possibly-dead one.
    Task-by-task and manual guide are unaffected (still one-shot per action - see below).
  - **`--max-parallel-hosts N`** (the operator's actual ask): automatic mode can now run
    up to N hosts' action lists concurrently within a step (`ThreadPoolExecutor`,
    `_run_automatic`/`_run_host_block_auto`) instead of one host at a time. Pre-/post-
    group actions stay sequential barriers before/after, unaffected. Default is **1**
    (fully sequential, unchanged behavior) - opt-in, since the PAS/CyberArk gateway's
    tolerance for concurrent sessions isn't established (see the connectivity findings
    above: the gateway's own retry-delay comment already calls out rate-limiting
    sensitivity, and repeated test-environment failures are believed to have triggered
    an account-lockout counter). Console output and state saves are serialized so
    concurrent hosts' printed lines and failure/manual-confirm prompts never interleave;
    a quit chosen from one host's prompt stops the others from starting their *next*
    action (an in-flight command always finishes - never killed mid-SSH) via a shared
    `threading.Event`, checked before each action. Scoped to automatic mode only -
    task-by-task and manual guide are operator-paced already, not runtime-bound, and
    task-by-task's back/jump navigation doesn't fit the "contiguous per-host block"
    assumption this relies on.
  - Once the operator has run a live wave with `--max-parallel-hosts` > 1 without
    gateway-side issues (rate-limiting, unexpected auth failures), consider raising the
    default above 1.

- [x] **Fixed: `clean_kvstore` hung indefinitely - found live against real prod
  `prdrmlbbspksh01`** (2026-09-09) — a single-host live stop/start test of the full
  `search_head_stretched` sequence (operator-requested, explicit double-check done
  first: role/site confirmed, Splunk's actual running status verified read-only before
  and after, captain status acknowledged as unverifiable without Splunk admin creds and
  accepted as a 10-node-cluster self-heals-from-1-node risk). Stop half and
  `enable_boot_start`/`daemon_reload` all succeeded; `clean_kvstore` then hung and timed
  out - `splunk clean kvstore --local` interactively confirms ("This action will
  permanently drop app key/value-store database ... [y/n]?") and, being a `PLAIN`
  (non-interactive) action, nothing ever answered it. Nothing was actually dropped (no
  "y" was ever sent), but `start_splunk` was never reached, leaving Splunk down on a
  production search head until `start_splunk` was run directly to recover (confirmed
  back up immediately after, read-only). Fixed: `clean_kvstore`'s command now includes
  `--answer-yes`, splunk's documented flag for skipping exactly this confirmation.
  **This role/action combination has no test-environment equivalent** - every
  `search_head_stretched` host in the inventory is prod (test only has
  `search_head_simple`, which doesn't use `clean_kvstore` at all) - so this bug had
  never been exercised against a real host by anything, tool or operator, before now.
  Unit-tested (`--answer-yes` present in the command) and **re-verified live the same
  day**, same host, full `search_head_stretched` sequence repeated end to end: all 6
  actions OK, `clean_kvstore` auto-answered the confirmation cleanly ("Successfully
  removed contents of /opt/splunk/var/lib/splunk/kvstore.", exit 0) and `start_splunk`
  followed immediately - no manual fallback needed this time. Splunk confirmed running
  (fresh PID) immediately after.

- [x] **New: pre-patch "pretest" phase, run automatically before every LIVE `run`
  (skipped for `--dry-run`, which stays "no SSH at all")** (2026-09-16), per operator
  request. Three layers, each gated on the previous being available - see
  `preflight.py`'s module docstring:
  1. SSH connectivity, splunk identity, scoped to exactly the hosts *this plan*
     touches (not the whole inventory) - reuses a newly-extracted shared
     `executor/connectivity.py` (also now used by `check-connectivity` itself, so
     there's one implementation, not two).
  2. Same, root identity. **Root is provisioned per-request, not always-on** (per the
     operator) - a FAIL here is routine on a day root wasn't requested, not
     necessarily a real problem; still shown so the operator remembers to request it
     before the actual patching window if root-identity actions are needed. (Earlier
     in this same session, a FAIL here was momentarily mis-read as a new regression
     before this was clarified - corrected; see the removed entry that used to be
     here.)
  3. If Splunk API credentials are configured (`SPLUNK_API_USER`+`SPLUNK_API_PASSWORD`
     in `.env` - optional, gracefully skipped if absent, and skipped with a clear
     message if only a bare `SPLUNK_API_TOKEN` is set) - for every **distinct
     search-head role** present in the plan (`search_head_stretched` and
     `search_head_simple` are two separate Splunk search head clusters, checked
     separately): who the current SHC captain is and whether election is dynamic or
     static (static outside an active wave is a red flag - likely a prior wave's
     `revert_captain_dynamic` was never run), plus every search-head host's own local
     KV store status. Runs as the **splunk** identity (no root needed) - the Splunk
     admin credentials authorize it, not the OS identity.
  These run via `splunk show shcluster-status --verbose -auth "<user>:<password>"` and
  `splunk show kvstore-status --verbose -auth "<user>:<password>"` over the same SSH
  session used everywhere else (`SSHConnection.run_plain_with_secret`, new - sets the
  password via a redacted shell-variable send first, so it never appears in
  `logs/run-*.log`). New `preflight.py` (orchestration). Never aborts the run itself -
  failures/warnings print clearly and the operator still decides at the existing
  "Proceed with this plan?" prompt.
  **Splunk API credentials were added to `.env` for the first time this session** -
  `load_splunk_api_credentials()` was scaffolding-only before now (nothing consumed
  it). Getting this right took several live-tested iterations against real prod
  `prdrmlbbspksh01`:
  - First built as raw HTTPS REST API calls (`SplunkApiClient`, stdlib `urllib`) -
    guessed field/endpoint names from memory turned out wrong twice (`dynamic_captain`
    on the wrong endpoint, then found the right one - `/services/shcluster/config`).
  - **Operator redirected to the actual `splunk show shcluster-status`/`kvstore-status`
    CLI commands instead** - simpler, matches how the operator actually runs this by
    hand, and needs no root (unlike an OS-level check) since it's the Splunk admin
    credentials that authorize it. Rebuilt on SSH + `run_plain_with_secret`;
    `executor/splunk_api.py` removed (REST approach fully replaced, not kept as a
    second path).
  - First CLI attempt used `-u "user:$AP_SECRET"` (a guess) and got `Your session is
    invalid. Please login.` - NOT a shell/quoting bug (verified separately with a
    dummy value - substitution mechanism works correctly) and NOT a stale cached
    session token (also checked, and ruled out further when the operator hit the same
    error running the command manually on a *different*, completely fresh search
    head). **The actual fix: `-auth`, not `-u`** - confirmed by the operator directly,
    and consistent with `captain_revert_dynamic`'s existing manual `bootstrap
    shcluster-captain -auth admin:<password>` instructions already in
    `actions/sequences.py`, which should have been cross-checked before guessing `-u`
    in the first place.
  - With `-auth`, the real command succeeded and returned genuine cluster data:
    `splunk show shcluster-status --verbose` is a right-aligned `key : value` table
    using the same raw (lowercase, underscored) field names as the REST content dict -
    `dynamic_captain :`, `label :` - not human-prose labels; the parser's regexes were
    adjusted to match and re-verified live. **Real result: captain=
    `prdmilbbspksh04.sky.local`, election=dynamic, all 10 stretched-SH cluster members
    `Up`, all local KV stores `ready`** - a fully healthy cluster, no leftover
    static-election issue from any prior wave.
  Full unit coverage: `tests/test_connectivity.py`, `tests/test_preflight.py` (fixture
  now trimmed-but-verbatim from the real captured output), `tests/test_ssh_helpers.py`
  (`run_plain_with_secret` never sends the secret in a logged/non-sensitive send). Also
  fixed a pre-existing test-isolation bug surfaced by `.env` now having real
  `SPLUNK_API_*` values: `tests/test_credentials.py`'s env-clearing fixture didn't
  stop `_load_dotenv()` from re-populating "cleared" vars straight from the real
  `.env` file.

### Done, from the TODO section "Must-do before first production live run"

- [x] **Verify PAS su flow on prod nodes** — root identity connectivity confirmed
  working on 2026-07-03 (via `check-connectivity --identity root` against a 9-host
  sample, `whoami='root'` on 8/9) **and** by the operator manually testing root SSH
  against the full prod fleet: **the connection works for all the nodes except
  `prdrmlbbspkdp01`.** Confirms the PTY marker protocol and su flow in `executor/ssh.py`
  work correctly against the real `pas.prd.spk.root` gateway.

- [x] **`prdrmlbbspkdp01` root login rejected — fixed and re-verified** (2026-09-17) —
  `Authentication failed` at the PAS gateway itself, the one node out of the entire
  prod fleet where root didn't connect (isolated CyberArk entitlement gap for this
  specific host/identity pair, tracked since 2026-07-03, confirmed still broken as
  recently as 2026-09-16 - separate ticket/issue from the Roma-wide expired-password
  fix below). Re-checked via `check-connectivity --identity root --hosts
  prdrmlbbspkdp01` after the operator's fix landed - **OK, `whoami='root'`.** This was
  the last remaining root-connectivity gap in prod; every prod host's root identity
  now works.

- [x] **Full-fleet prod connectivity scan found 5 more Roma-site hosts with expired
  root passwords beyond `dp01` - now fixed and re-verified** (2026-09-09) — the
  2026-07-03 finding above was from a 9-host sample (1 per role × site) and only caught
  `prdrmlbbspkdp01`. A full 25-host × splunk+root sweep today found **splunk: 25/25 OK**
  (first full confirmation) but **root: 19/25 OK, 6 FAIL** - `prdrmlbbspkdp01` (known,
  outright auth-reject) plus 5 more, all on the **Roma site**, all expired-password (not
  auth-reject): `prdrmlbbspkfw01`, `prdrmlbbspksh02`, `prdrmlbbspksh05`,
  `prdrmlbbspkix02`, `prdrmlbbspkix03`. Milano root was 100% clean - this looks like a
  Roma-site-specific credential rotation gap, not scattered/random. Operator opened a
  CyberArk ticket for the expired-password issue same day; re-tested all 5 after the fix
  landed - **5/5 OK, `whoami='root'`.** `prdrmlbbspkdp01` re-tested separately and
  confirmed still failing (see above - unaffected by this fix, as expected given the
  different failure signature).

- [x] **Verified `backup_crontab` restores correctly on a real forwarder** (2026-09-11)
  — tested live against real prod `prdrmlbbspkfw01` (splunk identity only, Splunk itself
  never touched - these 3 actions don't need it stopped). Took an independent read-only
  `crontab -l` capture before touching anything (not just trusting the tool's own
  backup), then ran `backup_crontab` → `disable_crontab` → `enable_crontab` for real:
  backup file content matched the live crontab exactly (and is clean plain text, no
  terminal color codes - those only appear in the interactive `crontab -l` display, not
  the redirected file); `disable_crontab`'s "really delete...yes" confirmation handling
  worked correctly, `crontab -l` right after correctly showed `no crontab for splunk`
  (exit 1 - expected); final independent `crontab -l` capture was **byte-identical** to
  the original. All 3 actions OK.

### Done, from the TODO section "Short-term improvements"

- [x] **Automate StreamSets stop/start for `prdmilbbspkfw02`** (2026-09-22, both
  halves). New `ActionKind.STREAMSETS_PIPELINE` (`actions/types.py`) +
  `executor/streamsets_api.py` (command building, status extraction, HTTP-status
  check) + `RunController._execute_streamsets_pipeline` (`runner/controller.py`) -
  POST `.../{stop,start}?rev=0`, then poll `.../status?rev=0` until the pipeline
  actually reaches the target status (`STOPPED`/`RUNNING`) - the stop/start call
  itself only signals the transition, a real live test showed it stays
  `STOPPING`/`STARTING` for a few seconds first. Credentials via
  `STREAMSETS_API_USER`/`STREAMSETS_API_PASSWORD` in `.env`
  (`executor/credentials.py:load_streamsets_api_credentials`) - forced manual when
  unset, same pattern as SCHEDULER_WAIT. The 5 real pipeline (label, id) pairs (RDK,
  ODP, ODP PODS, RDKV, ATD) replace both the old `disable_streamsets_pipelines` and
  `enable_streamsets_pipelines` manual_todo placeholders in `_prdmilbbspkfw02_sequences()`.
  Both directions verified live end to end against all 5 real production pipelines
  (stop then restart all 5, via the actual wired-in `RunController` code path) - all
  10 actions succeeded; real pipelines settled slower than the idle test pipeline
  (14-25s to stop, ~9.5s to start) but well within the timeout. 90s timeout / 5s poll
  interval, per the operator.
  - **2026-09-22, follow-up (operator feedback)**: the pipeline list was originally
    hardcoded as `STREAMSETS_PIPELINES` in `actions/sequences.py` - moved to
    `inventory/streamsets_pipelines.yaml` (same directory/pattern as `hosts.yaml`),
    loaded by `config/streamsets_pipelines.py:load_streamsets_pipelines` and threaded
    explicitly through `cli.py` → `build_run_plan` → `get_role_sequences` →
    `_prdmilbbspkfw02_sequences(streamsets_pipelines)`, matching how credentials/
    inventory are already threaded elsewhere rather than loaded lazily inside
    `sequences.py` (which would also risk a circular import with
    `config/inventory.py`). Editing the list no longer needs a code change/PR.
  **Still open**: the "scale ODP Preprocessing pipeline worker threads 5→8 before
  restart, revert after" detail from the original sketch (never confirmed with the
  operator, not built).

- [x] **Automate SH captain transfer / revert - both halves live-verified**
  (2026-09-22, transfer live-tested 2026-09-24, revert live-tested 2026-09-25).
  `transfer_captain_static`/`revert_captain_dynamic`
  (`actions/sequences.py`) now build real `ActionKind.CAPTAIN_TRANSFER`/
  `CAPTAIN_REVERT` actions instead of `manual_todo` placeholders, executed by
  `RunController._execute_captain_transfer`/`_execute_captain_revert`
  (`runner/controller.py`):
  - **Transfer** (pre_group, before any per-host stop): `edit shcluster-config -mode
    captain` on the new captain (`Inventory.captain_candidate` on the site NOT being
    patched this wave - never touched during this wave's whole cycle, so the earlier
    "no live peer" concern below doesn't apply here), then `-mode member` on every
    other stretched-SH host across both sites **concurrently**
    (`--max-parallel-hosts` workers), then polls `shcluster-status --verbose` until
    the whole cluster confirms the static captain. No `-auth` needed for the
    `edit shcluster-config` calls themselves (confirmed from the original manual
    instructions), but the verification poll needs it, same as `SCHEDULER_WAIT`.
  - **Revert** (post_group, after the last per-host start): `edit shcluster-config
    -election true` on every other member concurrently, then on the captain itself,
    then `bootstrap shcluster-captain -servers_list "..." -auth` from the captain
    (password via `run_plain_with_secret`, never literal), then polls until a
    dynamic captain is confirmed.
  - Both forced manual (`is_forced_manual`) when Splunk API credentials aren't
    configured, or when any cluster host has the splunk identity marked
    CyberArk-GUI-only (can't automate "touch every member" otherwise) - same
    manual-fallback guarantee CLAUDE.md requires.
  - `executor/splunk_cli.py` gained `parse_captain()` (the "Captain:" section's
    `label`/`dynamic_captain`/etc. fields), extracted from `preflight.py`'s
    previously-private regex so the pretest's read-only check and this verification
    share one implementation.
  - Prerequisite (2026-09-22, done first): the pretest now checks splunk-identity
    connectivity to the *whole* stretched-SH cluster (both sites), not just this
    wave's own site - see `preflight.py`'s "rest of the stretched SH cluster" block.
  - The earlier "no live peer to hand off captaincy to" concern (stretched-SH groups
    stop concurrently) turned out not to apply: the temporary captain lives on the
    untouched site the whole time, so it's never part of the concurrent stop. That
    finding was really about the unrelated Milano `mso` cluster incident, which has
    no transfer mechanism at all and is out of scope here.
  - Dry-run verified against the real prod wave: resolves to the correct temporary
    captain and the correct 10-host cluster list.
  - **Transfer live-tested against real production 2026-09-24**: ran the actual
    `captain_transfer_static` action (through the real `RunController._execute` path,
    same code a real wave uses) against the live 10-host stretched-SH cluster.
    Reported `SUCCESS` - `prdmilbbspksh01` (Milano, untouched site) confirmed as
    static captain with `dynamic_captain=0`. Follow-up read-only checks (per-host
    `shcluster-status`, not just the captain's own poll) found every one of the 10
    hosts individually confirmed pointing at the new captain immediately - but the
    *captain's own aggregated `Members:` list* only showed 8/10, then 9/10 a couple
    minutes later, before reaching 10/10 - real heartbeat/check-in lag after a
    captain change, not a failure; worth remembering if a future transfer looks
    "incomplete" right after running; give it a minute and re-check by aggregated
    member count, not just the captain-confirmation poll's own success flag (which
    only checks the captain host's own view, not full membership). One host
    (`prdmilbbspksh05`) briefly showed `service_ready_flag=0` when the others showed
    `1` - not investigated further since it self-resolved, but worth watching for on
    a future run.
  - **Revert live-tested against real production 2026-09-25**: ran
    `captain_revert_dynamic` against the same 10-host cluster (still on the static
    captain from the day before). Reported `SUCCESS` in 53.8s - all 9 other members
    re-enabled dynamic election, `prdmilbbspksh01` re-enabled it on itself and
    bootstrapped, dynamic captain confirmed on the very first poll (1s) - much faster
    than transfer's multi-minute convergence, since revert doesn't need a fresh
    election to propagate the way transfer's static pointer does. Follow-up per-host
    check confirmed all 10 hosts agree: `dynamic_captain=1`, same captain label,
    no split-brain. Same `service_ready_flag=0` transient seen on most hosts right
    after completion (operator confirmed this is expected/self-resolving, consistent
    with the transfer test - not investigated further either time). `captain_revert_live.py`
    was updated first (`setup_run_logging` for a full DEBUG trace,
    `max_parallel_hosts=3` instead of the default 1) - the transfer test's "point
    every other member" step ran sequentially and was a real contributor to how slow
    that one looked; revert's equivalent step ran concurrently this time and was
    noticeably faster. Both scripts remain ad hoc (not checked into git).
  - **Revert live-tested again 2026-09-30, this time against an unplanned real
    static captain**: found the cluster on a static captain when checked - but
    `prdmilbbspksh05`, not the host either the in-flight wave's dry-run resolution
    (`captain_candidate("roma")` → `prdrmlbbspksh01`, a Milano-patching wave was
    around 2026-09-28/29) or the original 09-24 test (`prdmilbbspksh01`) would have
    predicted. No `state/`/`reports/` evidence of what set it that way. **Key
    takeaway: never assume which host is the current captain - `captain_candidate()`
    picks a *new* one for a transfer, it has no bearing on identifying an existing
    one.** Always verify live (per-host `shcluster-status --verbose`) immediately
    before reverting, and hardcode the script's `captain_host` from that live result,
    not from inventory resolution. Reverted successfully once the correct host was
    identified - same 53.8s, all 10 hosts confirmed `dynamic_captain=1` afterward. One
    host (`prdrmlbbspksh02`) transiently timed out on the status *command* itself
    (connection was fine, `whoami` was instant) during the pre-check sweep - cleared
    on immediate retry, not investigated further. The ad hoc scratchpad scripts don't
    persist across sessions - had to be rebuilt from scratch for this run.

- [x] **Cluster status validation via Splunk API - search head side done** (2026-09-16).
  Indexer cluster (poll `GET /services/cluster/master/peers`/S&R factor) is still open -
  out of scope for this pass, the operator asked for the search-head half specifically.
  - New `ActionKind.CLUSTER_WAIT` (`actions/types.py`, new `Action.poll_interval_seconds`
    field) and `wait_for_shcluster_member_healthy()` (`actions/sequences.py`), appended
    after `start_splunk` in **both** `search_head_stretched_sequences()` and
    `search_head_simple_sequences()`'s start halves - polls this host's own membership
    entry until healthy or `timeout_seconds` (600s) elapses, `poll_interval_seconds`
    (15s) apart.
  - Deliberately **not** the REST API this item originally sketched
    (`GET /services/shcluster/member/peers`) - built on the same `splunk show
    shcluster-status --verbose -auth "<user>:<password>"` CLI pattern the pretest
    already proved reliable (see the `-u` → `-auth` entry above), parsed by a new
    shared module, `executor/splunk_cli.py` (`parse_shcluster_members`, `find_member`,
    `member_health` - pure functions, no I/O). "Healthy" = `status: Up`,
    `out_of_sync_node: 0`, `restart_required: 0` all together - no single field
    observed so far reads as directly "artifact replication complete" (this item's
    original wording); `reported_preexisting_artifacts` looked like the closest
    candidate but its exact semantics aren't confirmed, so it's deliberately not
    relied on - revisit if a real poll run shows a member stuck healthy-looking-but-
    not, or vice versa.
  - Runs as the **splunk** identity, no root needed (Splunk admin credentials
    authorize it, not the OS identity) - reuses `SSHConnection.run_plain_with_secret`
    (the pretest's audit-log-safe password handling) and, in automatic mode, the same
    per-host connection cache as every other action on that host.
  - **Forced manual when Splunk API credentials aren't configured** (`is_forced_manual`
    extended, same pattern as `MANUAL_ONLY_IDENTITIES`) - the operator verifies cluster
    health by hand instead of the check being silently skipped.
  - `--dry-run` support (`DryRunConnection.run_plain_with_secret`, new) - simulates
    success immediately, no real polling, consistent with every other action kind.
  - New tests: `tests/test_splunk_cli.py` (member-section parsing against real
    captured, CRLF-included output - same CRLF bug class as the pretest's kvstore fix,
    guarded against directly), `tests/test_controller_cluster_wait.py` (healthy-
    immediately, unhealthy-then-healthy-after-N-polls, timeout, connection-error,
    dry-run, forced-manual-without-credentials). Live-verified (2026-09-16): the real
    parsing chain (fresh `shcluster-status --verbose` call → `parse_shcluster_members`
    → `find_member` → `member_health`) against `prdrmlbbspksh01` - correctly parsed
    all 10 real cluster members and evaluated the host healthy. **Not yet verified
    against a real restart** (i.e. actually watching the poll loop transition from
    unhealthy to healthy after a live `start_splunk`) - do that deliberately the next
    time a real search head restart happens, rather than assuming the poll-loop
    mechanics are right just because the parsing and the dry-run path are.

- [x] **`waves/` directory cleanup** — the leftover `waves/wave7.yaml` from the old
  manual group→host YAML approach is gone; confirmed nothing in code or docs references
  `waves/` anymore.

### Obsolete with 0.2 (the test environment was dropped)

These were still open when 0.2 removed the test environment.

- [ ] **BLOCKED: Root identity connectivity is broken in test** — ran
  `check-connectivity --identity root --environment test` (2026-07-03) against all 7
  test hosts: **0 OK, 7 FAIL.** Two distinct failure modes, both on the PAS/CyberArk
  side, not in this tool's code:
  - `tstmilbbspkdp01`, `fw01`, `spksh01-03` (5 hosts): PAS gateway login itself rejects
    the root identity outright (`Authentication failed.` before any shell is reached) —
    looks like the root PAS account isn't entitled/provisioned for these hosts, or uses
    a different password than the splunk identity (`.env` only has one AP_PASSWORD).
  - `tstmilbbspkix01`, `ix02` (the 2 indexers): gateway login succeeds, but the root
    account's password has **expired** on the target host, forcing an interactive
    `passwd`-style prompt (`Changing password for user pas.tst.spk.root. Current
    password:`). Also surfaced: `ix01`'s login banner showed "2 failed login attempts
    since the last successful login" — i.e. failed attempts are being counted, so
    repeated testing risks an account lockout.
  - Test's root credential looks broadly broken/unmaintained compared to prod's (which
    worked cleanly on 8/9 sampled hosts) — get it fixed/rotated via CyberArk, then retest.
  - Fixed regardless (2026-07-03): `ssh.py`'s `connect()` now detects the forced
    password-change prompt and raises a clear `PasswordExpiredError` instead of an
    opaque 30s timeout, and no longer leaks the socket when the shell/su setup fails
    after paramiko auth succeeds (`ssh.py` + `cli.py`'s `check-connectivity` loop).

- [ ] **Full end-to-end test on test environment** — run a complete live wave against
  the `tst*` nodes using `Vulnerability_Plan_TEST_Mockup.xlsx` (dry-run first, then
  live) to validate the full pipeline — Excel parsing, SSH sessions, action sequences,
  state persistence, resume, and report — before touching production. First live
  attempt this session surfaced a missing `pas_gateway` config and the crontab-backup
  bug below (both fixed); a full run still hasn't completed without operator
  intervention.

- [ ] **`--environment` in report** — the markdown report (`reports/report.py`) does
  not currently record which environment was targeted. Add it to the report header.
