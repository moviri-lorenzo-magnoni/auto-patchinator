// auto-patchinator GUI. Plain JS, no build step, no CDN.
//
// The page follows one activity at a time (a wave run, a health check, a
// connectivity check) through the server's numbered event stream. A reload replays
// the stream from the activity's first event, so the page rebuilds exactly what it
// showed. Every element is built with textContent: hostnames and command output come
// from the nodes and are never parsed as HTML.
"use strict";

(() => {
  const TOKEN = document.querySelector('meta[name="ap-token"]').content;
  if (location.search) history.replaceState(null, "", location.pathname); // drop ?t= from the address bar

  const $ = (id) => document.getElementById(id);

  function h(tag, props, ...kids) {
    const el = document.createElement(tag);
    if (props) {
      for (const [k, v] of Object.entries(props)) {
        if (v == null || v === false) continue;
        if (k === "class") el.className = v;
        else if (k === "text") el.textContent = v;
        else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
        else if (k === "dataset") Object.assign(el.dataset, v);
        else el.setAttribute(k, v === true ? "" : v);
      }
    }
    for (const kid of kids.flat(Infinity)) {
      if (kid != null && kid !== false) el.append(kid instanceof Node ? kid : String(kid));
    }
    return el;
  }

  // el.replaceChildren(), but skipping null/false like h(): the DOM method itself would
  // turn a null into the text "null".
  function fill(el, ...kids) {
    el.replaceChildren(...kids.flat(Infinity).filter((kid) => kid != null && kid !== false));
  }

  // Line icons drawn like lucide's (ISC licence): 24-unit box, round strokes in currentColor.
  // Built through the DOM like everything else (no innerHTML).
  const ICONS = {
    hand: [
      "M18 11V6a2 2 0 0 0-2-2a2 2 0 0 0-2 2",
      "M14 10V4a2 2 0 0 0-2-2a2 2 0 0 0-2 2v2",
      "M10 10.5V6a2 2 0 0 0-2-2a2 2 0 0 0-2 2v8",
      "M18 8a2 2 0 1 1 4 0v6a8 8 0 0 1-8 8h-2c-2.8 0-4.5-.86-5.99-2.34l-3.6-3.6a2 2 0 0 1 2.83-2.82L7 15",
    ],
    copy: [
      "M10 8h10a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2H10a2 2 0 0 1-2-2V10a2 2 0 0 1 2-2z",
      "M4 16c-1.1 0-2-.9-2-2V4c0-1.1.9-2 2-2h10c1.1 0 2 .9 2 2",
    ],
    download: [
      "M12 15V3",
      "M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4",
      "m7 10 5 5 5-5",
    ],
  };
  function icon(name) {
    const NS = "http://www.w3.org/2000/svg";
    const svg = document.createElementNS(NS, "svg");
    svg.setAttribute("viewBox", "0 0 24 24");
    svg.setAttribute("class", `icon icon-${name}`);
    svg.setAttribute("aria-hidden", "true");
    svg.setAttribute("focusable", "false");
    for (const d of ICONS[name]) {
      const path = document.createElementNS(NS, "path");
      path.setAttribute("d", d);
      svg.append(path);
    }
    return svg;
  }

  // ------------------------------------------------------------------ API --

  class ApiError extends Error {
    constructor(status, message) { super(message); this.status = status; }
  }

  async function api(method, path, body) {
    const opts = { method, headers: { "X-AP-Token": TOKEN } };
    if (body instanceof Blob) {
      opts.body = body;
      opts.headers["Content-Type"] = "application/octet-stream";
    } else if (body !== undefined) {
      opts.body = JSON.stringify(body);
      opts.headers["Content-Type"] = "application/json";
    }
    const res = await fetch(path, opts);
    const type = res.headers.get("content-type") || "";
    const data = type.includes("json") ? await res.json() : await res.text();
    if (!res.ok) throw new ApiError(res.status, errorText(data));
    return data;
  }

  function errorText(data) {
    if (typeof data === "string") return data || "The request failed.";
    const d = data && data.detail;
    if (Array.isArray(d)) return d.map((e) => `${(e.loc || []).slice(1).join(".")}: ${e.msg}`).join("; ");
    return d || "The request failed.";
  }

  function setStatus(el, text, kind) {
    el.textContent = text || "";
    el.className = "inline-status" + (kind ? " " + kind : "");
  }

  // ---------------------------------------------------------------- state --

  const GROUP_SCOPES = { __pre_group__: "Before the hosts", __post_group__: "After the hosts" };
  const isGroup = (scope) => scope in GROUP_SCOPES;
  const scopeName = (scope) => (isGroup(scope) ? "group" : scope);
  const actKey = (step, scope, index) => `${step}|${scope}|${index}`;

  // items: what the results area shows, in order (headings, plans, lines, messages); plans: the
  // CheckPlan items by section, whose rows the results fill in.
  const freshChecks = () => ({ items: [], plans: new Map(), result: null, error: null, done: false, report: null, reportPath: null });
  const freshRun = () => ({
    params: null, steps: [], actions: new Map(), current: null, view: null, follow: true,
    next: {}, questions: new Map(), log: [], pretest: freshChecks(), outcome: null, runId: null,
    resumed: false, finished: false, error: null, report: null, reportPath: null,
    startedAt: null, endedAt: null, showSteps: false, // a complete wave hides its steps behind a banner
  });

  const S = {
    tab: "run",
    status: null,
    activity: null,
    prep: null,
    setupVisible: true,
    run: freshRun(),
    checks: { "health-check": freshChecks(), connectivity: freshChecks() },
    connection: "ok",
    drawer: { key: null, sig: "", open: new Map() }, // the action shown in the detail panel
    layout: savedLayout(), // the step as boxes (one per host) or branches (a graph)
  };

  // Kept in this browser like the theme; a browser that refuses storage gets the boxes.
  function savedLayout() {
    try { return localStorage.getItem("ap-run-view") === "branches" ? "branches" : "boxes"; } catch { return "boxes"; }
  }

  const busy = () => !!(S.activity && S.activity.status === "running");
  const runActive = () => busy() && S.activity.kind === "run";

  // --------------------------------------------------------------- events --

  function onEvent(e) {
    if (e.type === "activity") onActivity(e);
    else if (S.activity && S.activity.kind === "run") onRunEvent(S.run, e);
    else if (S.activity && S.checks[S.activity.kind]) onCheckEvent(S.checks[S.activity.kind], e);
    schedule();
  }

  function onActivity(e) {
    if (e.state === "started") {
      const stopping = !!(S.activity && S.activity.id === e.activity && S.activity.stopping); // survives a replay
      S.activity = { id: e.activity, kind: e.kind, params: e.params, status: "running", started_at: e.ts, stopping };
      if (e.kind === "run") {
        S.run = freshRun();
        S.drawer.key = null;
        S.run.params = e.params;
        S.setupVisible = false;
        renderedQuestions = "";
      } else {
        S.checks[e.kind] = freshChecks();
      }
      return;
    }
    if (!S.activity || S.activity.id !== e.activity) S.activity = { id: e.activity, kind: e.kind };
    S.activity.status = e.state === "finished" ? "done" : "error";
    S.activity.result = e.result || {};
    S.activity.error = e.error || null;
    const target = e.kind === "run" ? S.run : S.checks[e.kind];
    if (!target) return;
    target.finished = target.done = true;
    target.error = e.error || null;
    target.result = e.result || null;
    const reportPath = e.result && e.result.report_path;
    if (reportPath) {
      target.reportPath = reportPath;
      api("GET", "/api/activity/report").then((text) => { target.report = text; schedule(); }).catch(() => {});
    }
  }

  // A check announces its rows first (check_plan): they are listed at once, as waiting, and
  // each result fills its own row. A result with no planned row (the indexers are the peers
  // the cluster manager reports) goes after its check's other rows; when a check is done its
  // rows still empty go.
  function onCheckEvent(c, e) {
    const plan = e.section ? c.plans.get(e.section) : null;
    switch (e.type) {
      case "check_plan": {
        const item = { type: "plan", section: e.section, rows: e.rows.map(([scope, label]) => ({ scope, label, state: "waiting", line: null })) };
        c.plans.set(e.section, item);
        c.items.push(item);
        break;
      }
      case "check_section":
        if (!c.plans.has(e.title)) c.items.push(e); // a plan draws its own heading
        break;
      case "check_line":
        if (!plan) { c.items.push(e); break; }
        {
          const row = plan.rows.find((r) => !r.line && r.scope === e.scope && r.label === e.label);
          if (row) Object.assign(row, { line: e, state: "done" });
          else {
            const last = plan.rows.map((r) => r.label).lastIndexOf(e.label);
            plan.rows.splice(last < 0 ? plan.rows.length : last + 1, 0, { scope: e.scope, label: e.label, state: "done", line: e });
          }
        }
        break;
      case "check_progress": {
        if (!plan) break;
        const hits = (r) => !r.line && (!e.scope || r.scope === e.scope) && (!e.label || r.label === e.label);
        if (e.state === "running") for (const r of plan.rows) { if (hits(r)) r.state = "running"; }
        else if (e.state === "done") plan.rows = plan.rows.filter((r) => !hits(r));
        break;
      }
      case "message":
        c.items.push(e);
        break;
    }
  }

  function onRunEvent(R, e) {
    switch (e.type) {
      case "run_plan": buildRun(R, e); break;
      case "message": R.log.push(e); break;
      case "check_section":
      case "check_line": R.pretest.items.push(e); break;
      case "run_started":
        R.startedAt = e.ts;
        R.runId = e.run_id;
        R.resumed = e.resumed;
        for (const [step, scope, index, status] of e.finished || []) {
          const a = R.actions.get(actKey(step, scope, index));
          if (a) Object.assign(a, { status, via: "earlier" });
        }
        if (e.resumed) R.log.push({ ts: e.ts, level: "info", text: `Resuming run ${e.run_id}` });
        break;
      case "step_started":
        R.current = e.step;
        R.next[e.step] = e.next_preview;
        if (R.follow) R.view = e.step;
        break;
      case "action_started": {
        const a = findAction(R, e.step, e.scope, e.index, e.action);
        if (a) update(R, e, { status: "running", started: e.ts, startedAt: e.ts, finishedAt: null, error: null, progress: [], attempts: a.attempts + 1 });
        break;
      }
      case "command": {
        const a = findAction(R, e.step, e.scope, e.index, e.action);
        if (a) {
          a.commands.set(e.seq, { ...(a.commands.get(e.seq) || {}), ...e });
          a.rev += 1;
        }
        break;
      }
      case "action_heartbeat":
        update(R, e, { heartbeat: e.elapsed });
        break;
      case "action_progress": {
        const a = findAction(R, e.step, e.scope, e.index, e.action);
        if (a) { a.progress.push({ text: e.message, ok: e.ok }); a.rev += 1; }
        R.log.push({ ts: e.ts, level: e.ok ? "info" : "error", text: `[${scopeName(e.scope)}] ${e.message}` });
        break;
      }
      case "action_finished":
        update(R, e, { status: e.status, via: e.via, elapsed: e.elapsed, error: e.error, started: null, dry: e.dry_run, finishedAt: e.ts, outputTail: e.output_tail || [] });
        if (e.status === "failed") {
          R.log.push({ ts: e.ts, level: "error", text: `[${scopeName(e.scope)}] ${e.label} failed: ${e.error || ""}` });
        }
        break;
      case "question":
        R.questions.set(e.id, e);
        setWaiting(R, e, true);
        break;
      case "question_answered": {
        const q = R.questions.get(e.id);
        R.questions.delete(e.id);
        if (q && q.kind === "proceed") R.pretest.answered = true; // the pretest folds away
        if (q) setWaiting(R, q, false);
        if (e.auto) R.log.push({ ts: e.ts, level: "warning", text: `Answered "${e.answer.replace("_", " ")}" automatically after the stop` });
        break;
      }
      case "run_finished":
        R.endedAt = e.ts;
        R.outcome = e.outcome;
        R.runId = e.run_id || R.runId;
        break;
    }
  }

  function buildRun(R, e) {
    R.steps = e.steps.map((st) => {
      const lanes = new Map();
      for (const a of st.actions) {
        const key = actKey(st.step, a.scope, a.index);
        R.actions.set(key, { ...a, step: st.step, key, status: "pending", progress: [], commands: new Map(), attempts: 0, rev: 0 });
        if (!lanes.has(a.scope)) lanes.set(a.scope, []);
        lanes.get(a.scope).push(key);
      }
      return { ...st, lanes };
    });
    R.warnings = e.warnings || [];
  }

  function findAction(R, step, scope, index, name) {
    if (index != null) {
      const a = R.actions.get(actKey(step, scope, index));
      if (a) return a;
    }
    const st = R.steps.find((s) => s.step === step);
    const keys = (st && st.lanes.get(scope)) || [];
    const matches = keys.map((k) => R.actions.get(k)).filter((a) => a.name === name);
    return matches.find((a) => a.status !== "success" && a.status !== "skipped") || matches[0] || null;
  }

  function update(R, e, fields) {
    const a = findAction(R, e.step, e.scope, e.index, e.action);
    if (a) { Object.assign(a, fields); a.rev += 1; }
  }

  function setWaiting(R, q, on) {
    let a = null;
    if (q.kind === "manual" || q.kind === "failure") a = findAction(R, q.step ?? R.current, q.scope, null, q.action);
    else if (q.kind === "kvstore") a = findAction(R, R.current, q.scope, null, "clean_kvstore");
    if (a) {
      a.waiting = on;
      if (on) { a.question = q; a.askedAt = q.ts; } // kept after the answer: its note and command
      a.rev += 1;
    }
  }

  function stepState(R, st) {
    const acts = st.actions.map((a) => R.actions.get(actKey(st.step, a.scope, a.index)));
    if (acts.some((a) => a.waiting)) return "waiting";
    if (acts.some((a) => a.status === "failed")) return "failed";
    if (acts.some((a) => a.status === "running")) return "running";
    if (acts.length && acts.every((a) => a.status === "success" || a.status === "skipped")) return "done";
    if (R.current === st.step) return R.finished ? "stopped" : "running";
    return "pending";
  }

  // ------------------------------------------------------------ rendering --

  let scheduled = false;
  function schedule() {
    if (scheduled) return;
    scheduled = true;
    requestAnimationFrame(() => { scheduled = false; render(); });
  }

  function render() {
    renderChrome();
    if (S.tab === "run") renderRunTab();
    else if (S.tab === "health") renderChecksTab("health-check", "hc");
    else if (S.tab === "connectivity") renderChecksTab("connectivity", "cc");
    renderDrawer(S.run);
  }

  const KIND_NAMES = { run: "patch wave", "health-check": "health check", connectivity: "connectivity check" };
  const KIND_TABS = { run: "run", "health-check": "health", connectivity: "connectivity" };

  function renderChrome() {
    const lamp = $("mode-lamp");
    let mode, text;
    const shownRun = runActive() || (S.tab === "run" && !S.setupVisible);
    const runParams = S.run.params || (S.activity && S.activity.kind === "run" && S.activity.params) || null;
    if (shownRun && runParams) {
      const dry = runParams.dry_run !== false;
      mode = dry ? "dry" : "live";
      const state = runActive() ? " in progress" : " finished";
      text = (dry ? "Dry run" : "LIVE run") + state;
    } else if (S.tab === "run") {
      mode = selectedMode();
      text = mode === "live" ? "LIVE" : "Dry run";
    } else if (S.tab === "settings") {
      mode = "neutral";
      text = "Settings";
    } else {
      mode = "neutral";
      text = "Read-only";
    }
    document.body.dataset.mode = mode;
    lamp.textContent = text;

    const waiting = S.run.questions.size;
    document.title = (waiting ? `(${waiting}) Waiting for you - ` : "") + "auto-patchinator";

    const strip = $("activity-strip");
    const parts = [];
    if (S.connection === "lost") {
      parts.push("Lost the connection to the GUI server. It reconnects by itself; if the server was restarted, open the new link it printed.");
    }
    if (busy() && KIND_TABS[S.activity.kind] !== S.tab) {
      const what = KIND_NAMES[S.activity.kind];
      const msg = S.activity.kind === "run" && waiting ? `The ${what} is waiting for you` : `A ${what} is running`;
      parts.push(msg);
    }
    strip.hidden = !parts.length;
    if (parts.length) {
      const showButton = busy() && KIND_TABS[S.activity.kind] !== S.tab
        ? h("button", { class: "link", onclick: () => selectTab(KIND_TABS[S.activity.kind]) }, "Show it")
        : null;
      fill(strip, parts.join(" "), showButton);
    }
  }

  // ---- the run tab

  function renderRunTab() {
    $("run-setup").hidden = !S.setupVisible;
    $("run-live").hidden = S.setupVisible;
    if (S.setupVisible) renderStartBox();
    else renderRunLive();
  }

  function renderRunLive() {
    const R = S.run;
    const p = R.params || {};
    $("run-title").textContent = `${p.dry_run ? "Dry run" : "LIVE run"} of ${p.plan || "the wave"}`;
    const stepWord = R.steps.length === 1 ? "step" : "steps";
    $("run-sub").textContent = [
      `${R.steps.length} ${stepWord}, up to ${p.max_parallel_hosts || 1} hosts at once`,
      p.dry_run && p.dry_run_seconds ? `${p.dry_run_seconds} s per action` : "",
      R.runId ? `run ${R.runId}${R.resumed ? " (resumed)" : ""}` : "",
    ].filter(Boolean).join(", ");

    const stop = $("stop");
    stop.hidden = R.finished;
    if (S.activity && S.activity.stopping) {
      stop.disabled = true;
      stop.classList.remove("armed");
      stop.textContent = "Stopping after the actions in flight";
    } else if (stop.disabled) {
      stop.disabled = false;
      stop.textContent = "Stop after the actions in flight";
    }
    $("new-run").hidden = !R.finished;

    renderOutcome(R);
    // A complete wave has nothing left to follow: the banner stands in for the steps.
    document.querySelector("#run-live .run-body").hidden = wholeWaveDone(R) && !R.showSteps;
    renderQuestions(R);
    fill($("pretest"), pretestDom(R));
    renderRail(R);
    renderStepView(R);
    renderLog(R);
    $("run-report").replaceChildren(reportDom(R));
  }

  const wholeWaveDone = (R) => R.outcome === "complete" && !R.error;

  // "85 actions run, 10 confirmed by hand, 2 skipped": what the run did, from the actions' states.
  function finishedSummary(R) {
    const n = { run: 0, hand: 0, skipped: 0, earlier: 0 };
    for (const a of R.actions.values()) {
      if (a.via === "earlier") n.earlier += 1;
      else if (a.status === "skipped") n.skipped += 1;
      else if (a.status === "success") n[a.via === "manual" || a.via === "operator" ? "hand" : "run"] += 1;
    }
    const plural = (count, one, many) => `${count} ${count === 1 ? one : many}`;
    const parts = [plural(n.run, "action run", "actions run")];
    if (n.hand) parts.push(`${n.hand} confirmed by hand`);
    if (n.skipped) parts.push(`${n.skipped} skipped`);
    if (n.earlier) parts.push(`${n.earlier} done before the resume`);
    return parts.join(", ");
  }

  function finishedBanner(R) {
    const dry = R.params && R.params.dry_run;
    const took = R.startedAt && R.endedAt ? secondsBetween(R.startedAt, R.endedAt) : null;
    const steps = `All ${R.steps.length} ${R.steps.length === 1 ? "step" : "steps"} done${took != null ? ` in ${fmtDuration(took)}` : ""}`;
    return h("section", { class: "finished-banner", "aria-labelledby": "finished-title" },
      h("span", { class: "lamp", "aria-hidden": "true" }),
      h("div", null,
        h("h2", { id: "finished-title", text: dry ? "Dry run finished" : "Wave finished" }),
        h("p", { text: `${steps}: ${finishedSummary(R)}.${dry ? " Simulated: nothing was sent to the nodes." : ""} The report is below.` })),
      h("button", { class: "button secondary small", type: "button", "aria-expanded": String(R.showSteps),
        onclick: () => { R.showSteps = !R.showSteps; schedule(); } },
        R.showSteps ? "Hide the steps" : "Show the steps"));
  }

  let renderedOutcome = "";
  function renderOutcome(R) {
    if (wholeWaveDone(R)) {
      // Redrawn only when it changes, so its button keeps the keyboard focus.
      const sig = `done|${R.showSteps}|${R.endedAt}|${R.actions.size}`;
      if (sig !== renderedOutcome) {
        const hadFocus = $("run-outcome").contains(document.activeElement);
        fill($("run-outcome"), finishedBanner(R));
        if (hadFocus) $("run-outcome").querySelector("button").focus();
        renderedOutcome = sig;
      }
      return;
    }
    renderedOutcome = "";
    let note = null;
    if (R.error) note = ["error", `The run ended with an error: ${R.error}`];
    else if (R.outcome === "stopped") note = ["warning", "The run stopped before the end of the wave. Start the same plan again to resume it, if you kept the progress."];
    else if (R.outcome === "aborted") note = ["info", "Nothing was done: the run was not started"];
    $("run-outcome").replaceChildren(note ? h("div", { class: `note ${note[0]}`, text: note[1] }) : "");
  }

  let renderedQuestions = "";
  function renderQuestions(R) {
    const ids = [...R.questions.keys()].join(",");
    if (ids === renderedQuestions) return; // keep focus on the buttons while nothing changed
    renderedQuestions = ids;
    $("questions").replaceChildren(...[...R.questions.values()].map(questionCard));
  }

  const ANSWER_LABELS = {
    manual: { done: "Done", skip: "Skip it", quit: "Stop the run" },
    kvstore: { clean: "Clean the KV store", keep: "Keep it as it is", quit: "Stop the run" },
    failure: { retry: "Retry", mark_done: "Mark as done (I did it by hand)", skip: "Skip it", quit: "Stop the run" },
    proceed: { proceed: "Proceed", abort: "Abort" },
    resume: { resume: "Resume it", fresh: "Start fresh" },
    save_on_quit: { save: "Keep the progress", discard: "Discard it" },
  };
  const SECONDARY = new Set(["skip", "keep", "fresh", "discard", "mark_done"]);
  const DANGER = new Set(["quit", "abort"]);

  function questionCard(q) {
    const body = [];
    let title;
    let where = null;
    if (q.kind === "manual") {
      title = `${q.label}: by hand`;
      where = `Step ${q.step}, ${isGroup(q.scope) ? "whole group" : q.scope_label}`;
      if (q.forced) {
        body.push(h("p", { text: "This action cannot run automatically here (no API login, or a CyberArk-only identity on this host). Do it yourself, then confirm." }));
        if (q.command) body.push(h("p", { text: `Run as ${q.identity || "-"}:` }), h("pre", { text: q.command }));
      }
      if (q.note) body.push(h("pre", { text: q.note }));
      if (q.why) body.push(h("p", { class: "why", text: q.why }));
    } else if (q.kind === "kvstore") {
      title = "Clean the KV store before starting the search heads?";
      where = `First search head: ${q.scope_label}`;
      body.push(h("p", { text: "Asked once: the answer applies to every search head started in this run. Keep it only when the downtime was short enough for the local copy to still be current." }));
    } else if (q.kind === "failure") {
      title = `${q.label} failed`;
      where = `Step ${q.step}, ${isGroup(q.scope) ? "whole group" : q.scope_label}`;
      body.push(h("p", { text: q.error }));
      if (q.output_tail && q.output_tail.length) body.push(h("pre", { text: q.output_tail.join("\n") }));
    } else if (q.kind === "proceed") {
      title = "Proceed with this plan?";
      body.push(h("p", { text: q.pretest_ok === false ? "One or more pretest checks need attention: review them above before you proceed." : "The pretest found nothing to worry about" }));
    } else if (q.kind === "resume") {
      title = "Resume the unfinished run?";
      body.push(h("p", { text: `Run ${q.run_id} of this plan stopped part-way (last saved ${fmtTime(q.updated_at)}). Resuming skips what it already finished.` }));
    } else if (q.kind === "save_on_quit") {
      title = "Keep the progress of this run?";
      body.push(h("p", { text: "Kept, starting the same plan again resumes from where it stopped. Discarded, the next start begins from the first step." }));
    }
    const labels = ANSWER_LABELS[q.kind] || {};
    const buttons = q.choices.map((choice) => {
      const cls = DANGER.has(choice) ? "button danger" : SECONDARY.has(choice) ? "button secondary" : "button";
      return h("button", { class: cls, onclick: (ev) => answer(q, choice, ev.currentTarget) }, labels[choice] || choice);
    });
    return h("article", { class: `question ${q.kind}`, "aria-label": title },
      q.kind === "manual" ? h("h3", { class: "with-icon" }, icon("hand"), title) : h("h3", { text: title }),
      where ? h("p", { class: "where", text: where }) : null,
      body,
      h("div", { class: "row" }, buttons, h("span", { class: "inline-status" })),
    );
  }

  async function answer(q, choice, button) {
    const card = button.closest(".question");
    card.querySelectorAll("button").forEach((b) => { b.disabled = true; });
    try {
      await api("POST", `/api/questions/${q.id}`, { answer: choice });
    } catch (err) {
      card.querySelectorAll("button").forEach((b) => { b.disabled = false; });
      setStatus(card.querySelector(".inline-status"), err.message, "error");
    }
  }

  const STATE_TEXT = { pending: "Not started", running: "In progress", waiting: "Waiting for you", done: "Done", failed: "Failed", stopped: "Stopped here" };

  function stationHead(st) {
    return [
      h("span", { class: "station-head" },
        h("span", { class: "station-num", text: st.step }),
        h("span", { class: `station-verb ${st.verb}`, text: st.verb === "stop" ? "Stop" : "Start" }),
        h("span", { class: "station-label", text: shortLabel(st) }),
      ),
    ];
  }

  function shortLabel(st) {
    const groups = st.groups && st.groups.length ? `Group ${st.groups.join(", ")}` : st.label;
    return groups;
  }

  function renderRail(R) {
    const focused = document.activeElement && document.activeElement.closest && document.activeElement.closest("#rail li");
    const focusedStep = focused ? focused.dataset.step : null;
    const done = R.steps.filter((st) => stepState(R, st) === "done").length;
    $("rail-count").textContent = `${done} of ${R.steps.length} steps done`;
    $("follow").hidden = R.follow;
    $("rail").replaceChildren(...R.steps.map((st) => {
      const state = stepState(R, st);
      const li = h("li", {
        class: "station", tabindex: "0", role: "button",
        dataset: { state, step: String(st.step) },
        "aria-current": st.step === R.view ? "step" : null,
        "aria-label": `Step ${st.step}, ${st.verb}, ${shortLabel(st)}: ${STATE_TEXT[state]}`,
        title: st.label,
        onclick: () => viewStep(st.step),
        onkeydown: (ev) => { if (ev.key === "Enter" || ev.key === " ") { ev.preventDefault(); viewStep(st.step); } },
      },
      inPhase(h("span", { class: "lamp", "aria-hidden": "true" })),
      stationHead(st),
      h("span", { class: "station-hosts", text: hostSummary(st), title: st.hosts.join("\n") || null }),
      );
      return li;
    }));
    if (focusedStep) {
      const again = $("rail").querySelector(`li[data-step="${focusedStep}"]`);
      if (again) again.focus();
    }
    // The track runs across the top and scrolls sideways: bring the step on view into
    // sight once, when it changes (scrolling only the track, never the page).
    if (S.railShown !== R.view) {
      S.railShown = R.view;
      const nav = $("rail").closest(".rail");
      const cur = $("rail").querySelector('li[aria-current="step"]');
      if (cur) nav.scrollLeft = Math.max(0, cur.offsetLeft - (nav.clientWidth - cur.offsetWidth) / 2);
    }
  }

  // "MI SHs (5), RM DP": the step's hosts by site and role; the names are in the tooltip.
  function hostSummary(st) {
    if (!st.hosts.length) return "no hosts";
    if (st.host_categories && st.host_categories.length) return st.host_categories.join(", ");
    return st.hosts.length <= 3 ? st.hosts.join(", ") : `${st.hosts.length} hosts`;
  }

  function viewStep(step) {
    const R = S.run;
    R.view = step;
    R.follow = step === R.current;
    schedule();
  }

  function renderStepView(R) {
    const view = $("step-view");
    const active = document.activeElement;
    const focusedKey = active && active.classList && active.classList.contains("act") ? active.dataset.key : null;
    const st = R.steps.find((s) => s.step === R.view) || R.steps.find((s) => s.step === R.current) || null;
    if (!st) {
      const waitingText = R.finished ? "" : R.params && !R.params.dry_run ? "Running the pretest" : "Starting";
      view.replaceChildren(h("p", { class: "lede", text: waitingText }));
      return;
    }
    const boxes = () => h("div", { class: "lanes" },
      [...st.lanes.keys()].sort((a, b) => laneRank(a) - laneRank(b)).map((scope) =>
        h("section", { class: `lane${isGroup(scope) ? " group" : ""}` },
          h("h3", { text: isGroup(scope) ? GROUP_SCOPES[scope] : scope }),
          h("ol", { class: "acts" }, st.lanes.get(scope).map((k) => actionRow(R.actions.get(k)))),
        )));
    fill(view,
      h("h2", { text: `Step ${st.step}: ${st.verb === "stop" ? "Stop" : "Start"} ${shortLabel(st).toLowerCase()}` }),
      st.hosts.length ? h("p", { class: "next", text: hostSummary(st), title: st.hosts.join("\n") }) : null,
      h("p", { class: "next", text: st.label }),
      st.external_dependencies.length
        ? h("p", { class: "next", text: `Waits for other teams' steps: ${st.external_dependencies.join(", ")}` })
        : null,
      R.next[st.step] ? h("p", { class: "next", text: R.next[st.step] }) : null,
      R.questions.size
        ? h("button", { type: "button", class: "jump", onclick: jumpToQuestions },
            R.questions.size === 1 ? "A question is waiting for you below" : `${R.questions.size} questions are waiting for you below`)
        : null,
      S.layout === "branches" ? graphView(R, st) : boxes(),
    );
    if (S.layout === "branches") drawLinks(view);
    if (focusedKey) {
      const again = view.querySelector(`li.act[data-key="${CSS.escape(focusedKey)}"]`);
      if (again) again.focus();
    }
  }

  // The question cards sit below the steps: this brings the first one into view.
  function jumpToQuestions() {
    const box = $("questions");
    box.scrollIntoView({ behavior: window.matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth", block: "start" });
    const first = box.querySelector(".question button:not([disabled])");
    (first || box).focus({ preventScroll: true });
  }

  // Branches: the step drawn like a git history, left to right. The trunk (the start
  // and the actions before the hosts) sits at the vertical centre of the hosts and fans
  // out into a separate branch per host, each a line of its actions with the host's
  // name on it; the branches fan back in for the actions after the hosts and the end.
  // A branch's line takes its host's state. The rows and lines are CSS; the curves and
  // the trunk's centring need the rows' positions, so drawLinks adds them after layout.
  function graphView(R, st) {
    const list = (scope) => {
      const keys = st.lanes.get(scope) || [];
      return keys.length ? h("ol", { class: "acts" }, keys.map((k) => actionRow(R.actions.get(k)))) : null;
    };
    const hosts = [...st.lanes.keys()].filter((scope) => !isGroup(scope));
    const state = stepState(R, st);
    return h("div", { class: "graph-scroll" },
      h("div", { class: "graph" },
        h("div", { class: "trunk pre gline" },
          graphNode("Start", state === "pending" ? "pending" : "started"),
          list("__pre_group__"),
        ),
        hosts.length ? [
          linkBand("fork"),
          h("div", { class: "branches" }, hosts.map((host) =>
            branchRow(R, host, st.lanes.get(host), list(host)))),
          linkBand("merge"),
        ] : null,
        h("div", { class: "trunk post gline" },
          list("__post_group__"),
          graphNode("End", state === "done" ? "done" : "pending"),
        ),
      ));
  }

  function graphNode(text, state) {
    return h("div", { class: "node", dataset: { state } },
      h("span", { class: "glyph", "aria-hidden": "true" }),
      h("span", { class: "name", text }),
    );
  }

  // A host's branch. Its line is drawn in pieces, each in how far the host got: the
  // head (from the fork, under the host's name) in its first action's tone, each action
  // its own two halves (see app.css), the tail (to the merge) green once it is done.
  function branchRow(R, host, keys, actions) {
    const state = branchState(R, keys);
    const first = keys.length ? R.actions.get(keys[0]) : null;
    return h("section", {
      class: "branch gline", "aria-label": `Branch of ${host}`,
      dataset: { state, head: first ? tone(first) : "pending", tail: state === "done" ? "done" : "pending" },
    },
      h("div", { class: "head" }, h("h3", { text: host })),
      actions,
      h("span", { class: "tail", "aria-hidden": "true" }),
    );
  }

  // An action's state as a line colour: done covers success and skipped.
  function tone(a) {
    if (a.waiting) return "waiting";
    return a.status === "success" || a.status === "skipped" ? "done" : a.status;
  }

  // One host's branch: its overall state (the label's edge).
  function branchState(R, keys) {
    const acts = keys.map((k) => R.actions.get(k));
    if (acts.some((a) => a.waiting)) return "waiting";
    if (acts.some((a) => a.status === "failed")) return "failed";
    if (acts.some((a) => a.status === "running")) return "running";
    if (acts.every((a) => a.status === "success" || a.status === "skipped")) return "done";
    if (acts.some((a) => a.status !== "pending")) return "running"; // between two actions
    return "pending";
  }

  const SVG_NS = "http://www.w3.org/2000/svg";
  const LINE_Y = 14;      // a row's line: the middle of its dots, from the row's top
  const LINK_WIDTH = 64;  // the narrowest fan between the trunk and the branches

  function linkBand(kind) {
    const svg = document.createElementNS(SVG_NS, "svg");
    svg.setAttribute("class", `links ${kind}`);
    svg.setAttribute("aria-hidden", "true");
    svg.setAttribute("focusable", "false");
    return svg;
  }

  // Moves the trunk to the middle of the first and the last branch, then draws a curve
  // from it to every branch (in the tone of the branch's head) and back (green once the
  // branch is done). The fan widens with its spread, so a curve never turns near
  // vertical. Grey curves go first, so a coloured one is never hidden where they meet.
  function drawLinks(view) {
    const graph = view.querySelector(".graph");
    if (!graph) return;
    const order = { pending: 0, done: 1, running: 2, failed: 3, waiting: 4 };
    const branches = [...graph.querySelectorAll(".branch")].map((b) => ({ ...b.dataset, y: b.offsetTop + LINE_Y }));
    const centre = branches.length ? (branches[0].y + branches[branches.length - 1].y) / 2 : LINE_Y;
    for (const trunk of graph.querySelectorAll(".trunk")) trunk.style.marginTop = `${centre - LINE_Y}px`;
    const spread = Math.max(0, ...branches.map((b) => Math.abs(b.y - centre)));
    const H = graph.offsetHeight, W = Math.round(Math.min(200, Math.max(LINK_WIDTH, spread * 0.45))), mid = W / 2;
    for (const band of graph.querySelectorAll("svg.links")) {
      const fork = band.classList.contains("fork");
      const toneOf = (b) => (fork ? b.head : b.tail);
      band.setAttribute("width", String(W));
      band.setAttribute("height", String(H));
      band.setAttribute("viewBox", `0 0 ${W} ${H}`);
      band.replaceChildren(...[...branches].sort((a, b) => order[toneOf(a)] - order[toneOf(b)]).map((b) => {
        const path = document.createElementNS(SVG_NS, "path");
        path.setAttribute("d", fork
          ? `M 0 ${centre} C ${mid} ${centre} ${mid} ${b.y} ${W} ${b.y}`
          : `M 0 ${b.y} C ${mid} ${b.y} ${mid} ${centre} ${W} ${centre}`);
        path.setAttribute("class", `curve ${toneOf(b)}`);
        return path;
      }));
    }
  }

  const BLINK_MS = 1200; // app.css @keyframes blink, animation duration
  function inPhase(el) {
    el.style.animationDelay = `-${Date.now() % BLINK_MS}ms`;
    return el;
  }

  const laneRank = (scope) => (scope === "__pre_group__" ? 0 : scope === "__post_group__" ? 2 : 1);

  function actionRow(a) {
    const status = a.waiting ? "waiting" : a.status;
    const meta = h("span", { class: "meta" });
    if (a.status === "running" && a.started) {
      meta.dataset.since = a.started;
      meta.textContent = fmtDuration(secondsSince(a.started));
    } else {
      meta.textContent = actionMeta(a);
    }
    const byHand = a.manual || a.forced_manual;
    const name = h("span", { class: "name" }, a.label);
    const open = () => openDrawer(a.key);
    return h("li", {
      class: byHand ? "act by-hand" : "act",
      dataset: { status, key: a.key },
      tabindex: "0",
      role: "button",
      title: a.description || null,
      "aria-label": `${a.label}${byHand ? ", done by hand" : ""}: ${STATUS_WORDS[status] || status}. Show the details`,
      "aria-current": S.drawer.key === a.key ? "true" : null,
      onclick: open,
      onkeydown: (ev) => { if (ev.key === "Enter" || ev.key === " ") { ev.preventDefault(); open(); } },
    },
      inPhase(byHand ? h("span", { class: "glyph hand", "aria-hidden": "true" }, icon("hand")) : h("span", { class: "glyph", "aria-hidden": "true" })),
      name,
      meta,
      a.progress && a.progress.length
        ? h("ul", { class: "progress" }, a.progress.slice(-6).map((p) => h("li", { class: p.ok ? null : "bad", text: p.text })))
        : null,
      a.status === "failed" && a.error ? h("span", { class: "err", text: a.error }) : null,
    );
  }

  // ------------------------------------------------------- detail panel --
  // One action's timing, the commands it sent and what each returned. Opened by a
  // click on an action; redrawn only when that action changes, so an output the
  // operator opened stays open and the panel keeps its scroll position.

  function openDrawer(key) {
    S.drawer.key = key;
    S.drawer.sig = "";
    render();
    const title = $("drawer-title");
    if (title) title.focus();
  }

  function closeDrawer() {
    const key = S.drawer.key;
    S.drawer.key = null;
    render();
    const row = key && document.querySelector(`li.act[data-key="${CSS.escape(key)}"]`);
    if (row) row.focus();
  }

  function renderDrawer(R) {
    const drawer = $("drawer");
    const a = S.drawer.key && S.tab === "run" && !S.setupVisible ? R.actions.get(S.drawer.key) : null;
    drawer.hidden = !a;
    document.body.classList.toggle("drawer-open", !!a);
    if (!a) { S.drawer.sig = ""; return; }
    const sig = `${a.key}|${a.rev}|${a.waiting ? 1 : 0}`;
    if (sig === S.drawer.sig) return;
    S.drawer.sig = sig;
    const byHand = a.manual || a.forced_manual;
    $("drawer-where").textContent = `Step ${a.step}, ${isGroup(a.scope) ? GROUP_SCOPES[a.scope].toLowerCase() : a.scope}`;
    $("drawer-title").replaceChildren(byHand ? icon("hand") : "", a.label);
    fill($("drawer-body"), drawerBody(a)); // drawerBody nests arrays (planned commands): fill flattens
  }

  function fmtClock(iso) {
    const t = Date.parse(iso);
    if (Number.isNaN(t)) return iso || "";
    return new Date(t).toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit", second: "2-digit" });
  }

  function secondsBetween(from, to) {
    const a = Date.parse(from), b = Date.parse(to);
    return Number.isNaN(a) || Number.isNaN(b) ? null : Math.max(0, Math.round((b - a) / 1000));
  }

  const VIA_WORDS = {
    manual: "confirmed by you", operator: "decided by you after a failure", declined: "not needed this run (KV store kept)",
    earlier: "in an earlier run of this plan",
  };

  function drawerBody(a) {
    const status = a.waiting ? "waiting" : a.status;
    const byHand = a.manual || a.forced_manual;
    const facts = [];
    const fact = (term, ...value) => facts.push(h("dt", { text: term }), h("dd", null, ...value));

    fact("Status", h("span", { class: "state-word", dataset: { status } }, STATUS_WORDS[status] || status),
      a.via && VIA_WORDS[a.via] ? `, ${VIA_WORDS[a.via]}` : "",
      a.dry && a.via === "executed" ? ", simulated (dry run)" : "");
    if (a.status === "pending" && !a.waiting) fact("Started", "To be done");
    else if (a.startedAt) fact("Started", fmtClock(a.startedAt));
    else if (a.askedAt) fact("Asked", fmtClock(a.askedAt));
    if (a.status === "running" && a.startedAt) fact("Running for", h("span", { class: "meta", dataset: { since: a.startedAt } }, fmtDuration(secondsSince(a.startedAt))));
    if (a.finishedAt && a.status !== "running") {
      const took = a.startedAt ? secondsBetween(a.startedAt, a.finishedAt) : null;
      fact(a.via === "manual" ? "Confirmed" : "Finished", fmtClock(a.finishedAt), took != null ? ` (${fmtDuration(took)})` : "");
    }
    if (a.attempts > 1) fact("Attempts", String(a.attempts));
    if (byHand) {
      fact("How", h("span", { class: "by-hand-word" }, icon("hand"),
        a.forced_manual ? "By hand on this host: no API login, or a CyberArk-only identity" : "By hand: you do it, then confirm"));
    }

    const body = [h("dl", { class: "facts" }, facts)];
    if (a.description) body.push(h("p", { class: "why", text: a.description }));
    if (a.status === "failed" && a.error) body.push(h("div", { class: "note error", text: a.error }));

    body.push(h("h3", { text: "Commands" }));
    const commands = [...a.commands.values()].sort((x, y) => x.seq - y.seq);
    const q = a.question;
    if (commands.length) {
      const attempts = [...new Set(commands.map((c) => c.attempt))];
      for (const n of attempts) {
        if (attempts.length > 1) body.push(h("h4", { text: `Attempt ${n}` }));
        body.push(h("ol", { class: "cmds" }, commands.filter((c) => c.attempt === n).map((c, i, list) => commandItem(a, c, i === list.length - 1))));
      }
    } else if (a.manual && !a.forced_manual) {
      body.push(h("p", { class: "muted", text: "The tool sends nothing for this step: you do it, then confirm it" }));
      if (q && q.note) body.push(h("pre", { class: "cmd-plan", text: q.note }));
    } else if (a.forced_manual) {
      if (q && q.command) body.push(h("p", { class: "muted", text: `To run by hand as ${q.identity || "-"}:` }), h("pre", { class: "cmd-plan", text: q.command }));
      else body.push(h("p", { class: "muted", text: "Done by hand: the tool sends nothing for it here" }));
    } else if (a.via === "earlier") {
      body.push(h("p", { class: "muted", text: "Done in an earlier run of this plan: its commands are in that run's log, under logs/" }));
    } else if (a.kind === "wait") {
      body.push(h("p", { class: "muted", text: "A pause: nothing is sent" }));
    } else if (a.status === "pending") {
      if (a.planned_commands && a.planned_commands.length) {
        body.push(h("p", { class: "muted", text: "To be done. It will run:" }), a.planned_commands.map((c) => h("pre", { class: "cmd-plan", text: `$ ${c}` })));
      } else {
        body.push(h("p", { class: "muted", text: "To be done. Its commands are worked out when it runs" }));
      }
    } else if (a.dry && a.status !== "running") {
      body.push(h("p", { class: "muted", text: "Simulated in the dry run: no command was sent" }));
    } else {
      body.push(h("p", { class: "muted", text: a.status === "running" ? "Waiting for the first command" : "No command was sent" }));
    }

    if (a.progress && a.progress.length) {
      body.push(h("h3", { text: "Progress" }), h("ul", { class: "progress-lines" }, a.progress.map((p) => h("li", { class: p.ok ? null : "bad", text: p.text.trim() }))));
    }
    return body;
  }

  function commandItem(a, c, last) {
    const state = c.state === "running" ? "running" : c.state === "error" ? "error" : c.exit_code === 0 ? "ok" : "failed";
    const result = state === "running" ? "running"
      : state === "error" ? "did not finish"
        : c.exit_code == null ? "no exit code" : `exit ${c.exit_code}`;
    const took = c.finished_at ? secondsBetween(c.started_at, c.finished_at) : null;
    const where = c.host === a.scope ? c.identity : `${c.host} as ${c.identity}`;
    const lines = c.output ? c.output.split("\n").length : 0;
    const openKey = `${a.key}#${c.seq}`;
    const isOpen = S.drawer.open.has(openKey) ? S.drawer.open.get(openKey) : (state === "failed" || state === "error" || last);
    const out = lines
      ? h("details", { class: "cmd-out", open: isOpen, ontoggle: (ev) => S.drawer.open.set(openKey, ev.currentTarget.open) },
        h("summary", { text: lines === 1 ? "Output, 1 line" : `Output, ${lines} lines` }),
        h("pre", { text: c.output }))
      : (state === "running" ? null : h("p", { class: "cmd-none", text: "No output" }));
    return h("li", { class: "cmd", dataset: { state } },
      h("div", { class: "cmd-head" },
        h("span", { class: "dot", "aria-hidden": "true" }),
        h("span", { text: `${fmtClock(c.started_at)}${took != null ? `, ${fmtDuration(took)}` : ""}` }),
        h("span", { class: "cmd-where", text: where }),
        h("span", { class: "result", text: result })),
      h("pre", { class: "cmd-line", text: `$ ${c.command}` }),
      c.error ? h("p", { class: "cmd-error", text: c.error }) : null,
      out,
    );
  }

  const STATUS_WORDS = {
    pending: "To be done", running: "Running", waiting: "Waiting for you", success: "Done",
    failed: "Failed", skipped: "Skipped",
  };

  function actionMeta(a) {
    if (a.waiting) return "waiting for you";
    switch (a.status) {
      case "success":
        if (a.via === "earlier") return "done earlier";
        if (a.via === "manual") return "confirmed";
        if (a.via === "operator") return "marked done";
        return a.dry ? "simulated" : `done in ${fmtDuration(Math.round(a.elapsed || 0))}`;
      case "skipped":
        if (a.via === "earlier") return "skipped earlier";
        if (a.via === "declined") return "not needed this run";
        return "skipped";
      case "failed":
        return `failed after ${fmtDuration(Math.round(a.elapsed || 0))}`;
      default:
        return "";
    }
  }

  let renderedLog = 0;
  let renderedLogRun = null;
  function renderLog(R) {
    const list = $("run-log");
    if (renderedLogRun !== R) { list.replaceChildren(); renderedLog = 0; renderedLogRun = R; }
    const nearBottom = list.scrollHeight - list.scrollTop - list.clientHeight < 40;
    for (const entry of R.log.slice(renderedLog)) {
      list.append(h("li", { class: entry.level || null },
        h("time", { text: entry.ts ? entry.ts.slice(11, 19) : "" }), entry.text));
    }
    renderedLog = R.log.length;
    if (nearBottom) list.scrollTop = list.scrollHeight;
  }

  // The pretest: open while it runs and until you answer Proceed, then folded into one
  // line with its counts (its lamp red if a check failed, amber for a warning); a click
  // opens it again. Only a click on its title changes that, so a redraw never does.
  function pretestDom(R) {
    const items = R.pretest.items;
    if (!items.length) return null;
    const lines = items.filter((it) => it.type === "check_line");
    const count = (status) => lines.filter((l) => l.status === status).length;
    const warn = count("WARN") + items.filter((it) => it.type === "message" && it.level === "warning").length;
    const fail = count("FAIL"), skip = count("SKIP");
    const parts = [`${count("OK")} OK`];
    if (fail) parts.push(`${fail} failed`);
    if (warn) parts.push(warn === 1 ? "1 warning" : `${warn} warnings`);
    if (skip) parts.push(`${skip} skipped`);
    const open = R.pretest.userOpen ?? !R.pretest.answered;
    const box = h("details", { class: `pretest${fail ? " has-fail" : warn ? " has-warn" : ""}`, open: open || null },
      h("summary", { onclick: () => { R.pretest.userOpen = !box.open; } }, `Pretest: ${parts.join(", ")}`),
      checksDom(items),
    );
    return box;
  }

  // ---- check results (pretest, health check, connectivity)

  const STATUS_TEXT = { OK: "OK", FAIL: "Failed", SKIP: "Skipped", WARN: "Warning" };

  const resultsTable = (body) => h("table", { class: "results" },
    h("thead", null, h("tr", null, ["Host", "Check", "Result", "Detail"].map((t) => h("th", { text: t })))),
    body);

  function lineCells(it) {
    return [
      h("td", { class: "scope", text: it.scope }),
      h("td", { text: it.label || "" }),
      h("td", null, h("span", { class: `status ${it.status}`, text: STATUS_TEXT[it.status] || it.status })),
      h("td", null, it.detail || "", it.raw ? h("pre", { text: it.raw }) : null),
    ];
  }

  // A planned row with no result yet: being checked now, still queued, or (the check is
  // over) never checked.
  function pendingCells(row, live) {
    const state = !live ? "unchecked" : row.state;
    const text = { running: "Checking", waiting: "Waiting", unchecked: "Not checked" }[state];
    const badge = h("span", { class: `status pending ${state}` }, text);
    if (state === "running") badge.prepend(inPhase(h("span", { class: "spin", "aria-hidden": "true" })));
    return [h("td", { class: "scope", text: row.scope }), h("td", { text: row.label }), h("td", null, badge), h("td")];
  }

  function planDom(plan, live) {
    const done = plan.rows.filter((r) => r.line).length;
    const running = plan.rows.filter((r) => !r.line && r.state === "running").length;
    const count = live
      ? `${done} of ${plan.rows.length} checked${running ? `, ${running} in progress` : ""}`
      : `${done} of ${plan.rows.length} checked`;
    return [
      h("h3", null, plan.section, h("span", { class: "meta plan-count", text: ` ${count}` })),
      resultsTable(h("tbody", null, plan.rows.map((r) =>
        h("tr", { dataset: { state: r.line ? "done" : r.state } }, r.line ? lineCells(r.line) : pendingCells(r, live))))),
    ];
  }

  function checksDom(items, live = false) {
    const root = h("div", { class: "checks" });
    let body = null;
    for (const it of items) {
      if (it.type === "plan") {
        root.append(...planDom(it, live));
        body = null;
      } else if (it.type === "check_section") {
        root.append(h(it.sub ? "h4" : "h3", { text: it.title }));
        if (it.note) root.append(h("p", { class: "section-note", text: it.note }));
        body = null;
      } else if (it.type === "check_line") {
        if (!body) {
          body = h("tbody");
          root.append(resultsTable(body));
        }
        body.append(h("tr", null, lineCells(it)));
      } else if (it.type === "message") {
        root.append(h("p", { class: `msg ${it.level || ""}`, text: it.text }));
        body = null;
      }
    }
    return root;
  }

  function renderChecksTab(kind, prefix) {
    const c = S.checks[kind];
    const mine = S.activity && S.activity.kind === kind;
    const running = mine && S.activity.status === "running";
    const start = $(`${prefix}-start`);
    start.disabled = busy();
    start.title = busy() && !running ? `A ${KIND_NAMES[S.activity.kind]} is running` : "";
    const stop = $(`${prefix}-stop`);
    const stopping = running && !!S.activity.stopping;
    stop.hidden = !running;
    stop.disabled = stopping;
    stop.textContent = stopping ? "Stopping after the checks in flight" : "Stop after the checks in flight";
    const status = $(`${prefix}-status`);
    if (stopping) setStatus(status, "Stopping: no new host is checked, the ones in flight finish first");
    else if (running) setStatus(status, "Running: each row fills in as its host answers");
    else if (mine && c.error) setStatus(status, c.error, "error");
    else if (mine && c.done && c.result) {
      const r = c.result;
      const head = r.stopped ? "Stopped before the end" : "Finished";
      setStatus(status, `${head}: ${r.ok} OK, ${r.fail} failed, ${r.skip} skipped`, r.fail ? "error" : r.stopped ? "warning" : "ok");
    } else if (!busy()) setStatus(status, "");
    $(`${prefix}-results`).replaceChildren(c.items.length ? checksDom(c.items, running) : "");
    if (prefix === "hc") $("hc-report").replaceChildren(reportDom(c));
  }

  // ---- reports

  function reportDom(target) {
    if (!target.report) return "";
    const copied = target.copyState;
    return h("section", { class: "report" },
      h("div", { class: "report-head" },
        h("h2", { text: "Report" }),
        h("div", { class: "report-actions" },
          h("span", { class: "path", text: target.reportPath || "" }),
          h("button", { class: "button secondary small", type: "button", onclick: () => copyReport(target) },
            icon("copy"), copied === "ok" ? "Copied" : copied === "failed" ? "Copy failed" : "Copy"),
          h("button", { class: "button secondary small", type: "button", onclick: () => downloadReport(target) },
            icon("download"), "Download"),
          h("span", { class: "sr-only", role: "status",
            text: copied === "ok" ? "Report copied to the clipboard" : copied === "failed" ? "The report could not be copied" : "" }))),
      markdownDom(target.report));
  }

  // The file name the report has on disk (reports/run-<id>.md), whichever separator the path uses.
  function reportFileName(target) {
    const name = (target.reportPath || "").split(/[\\/]/).pop();
    return name || "report.md";
  }

  // Both work on the text the page shows, so they always match it: the server only keeps the
  // current activity's report, which a later health check replaces.
  async function copyReport(target) {
    let ok = false;
    try {
      await navigator.clipboard.writeText(target.report);
      ok = true;
    } catch {
      // No clipboard API (or it was refused): the older copy command on a hidden textarea.
      const area = h("textarea", { class: "sr-only", readonly: true });
      area.value = target.report;
      document.body.append(area);
      area.select();
      try { ok = document.execCommand("copy"); } catch { ok = false; }
      area.remove();
    }
    target.copyState = ok ? "ok" : "failed";
    clearTimeout(target.copyTimer);
    target.copyTimer = setTimeout(() => { target.copyState = null; schedule(); }, 2000);
    schedule();
  }

  function downloadReport(target) {
    const url = URL.createObjectURL(new Blob([target.report], { type: "text/markdown;charset=utf-8" }));
    const link = h("a", { href: url, download: reportFileName(target), hidden: true });
    document.body.append(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }

  function markdownDom(text) {
    const root = h("div", { class: "report-body" });
    let list = null;
    let table = null;
    for (const raw of text.split("\n")) {
      const line = raw.trim();
      if (line.startsWith("|")) {
        const cells = line.replace(/^\||\|$/g, "").split("|").map((c) => c.trim());
        if (cells.every((c) => /^:?-{2,}:?$/.test(c))) continue;
        if (!table) { table = h("table"); root.append(table); table.dataset.head = "1"; }
        const cellTag = table.dataset.head === "1" ? "th" : "td";
        table.append(h("tr", null, cells.map((c) => h(cellTag, { text: c }))));
        table.dataset.head = "0";
        list = null;
        continue;
      }
      table = null;
      if (line.startsWith("- ")) {
        if (!list) { list = h("ul"); root.append(list); }
        list.append(h("li", { text: line.slice(2) }));
        continue;
      }
      list = null;
      const m = /^(#{1,4})\s+(.*)$/.exec(line);
      if (m) root.append(h(m[1].length === 1 ? "h2" : "h3", { text: m[2] }));
      else if (line) root.append(h("p", { text: line }));
    }
    return root;
  }

  // ------------------------------------------------------- run setup ------

  const selectedMode = () => (document.querySelector('input[name="mode"]:checked') || {}).value || "dry";
  const teamFilter = () => $("team-filter").value.split(",").map((s) => s.trim()).filter(Boolean);

  async function loadPlans(selectName) {
    const select = $("plan-select");
    const previous = select.value;
    let plans = [];
    try {
      plans = await api("GET", "/api/plans");
    } catch (err) {
      setStatus($("resolve-status"), err.message, "error");
    }
    select.replaceChildren(...plans.map((p) => h("option", { value: p.path, text: `${p.name} (${fmtTime(p.modified)})` })));
    if (!plans.length) select.append(h("option", { value: "", text: "No plans yet: upload one" }));
    const wanted = plans.find((p) => p.name === selectName) || plans.find((p) => p.path === previous);
    if (wanted) select.value = wanted.path;
  }

  async function resolvePlan() {
    const status = $("resolve-status");
    $("setup-error").replaceChildren();
    if (!$("plan-select").value) { setStatus(status, "Pick or upload a plan first", "error"); return; }
    setStatus(status, "Resolving the plan…");
    $("resolve").disabled = true;
    try {
      S.prep = await api("POST", "/api/run/prepare", { plan: $("plan-select").value, team_filter: teamFilter() });
      setStatus(status, "");
      renderPreview();
    } catch (err) {
      S.prep = null;
      $("preview").hidden = true;
      setStatus(status, "");
      $("setup-error").replaceChildren(h("div", { class: "note error", text: err.message }));
    } finally {
      $("resolve").disabled = false;
    }
  }

  function renderPreview() {
    const prep = S.prep;
    $("preview").hidden = !prep;
    if (!prep) return;
    const actions = prep.steps.reduce((n, st) => n + st.actions.length, 0);
    const byHand = prep.steps.reduce((n, st) => n + st.actions.filter((a) => a.manual || a.forced_manual).length, 0);
    $("preview-title").textContent =
      `${prep.steps.length} steps and ${actions} actions from ${prep.name}, ${byHand} of them done by hand`;
    renderPreviewNotes();
    $("preview-steps").replaceChildren(...prep.steps.map((st) => h("li", { class: "station", dataset: { state: "pending" } },
      h("span", { class: "lamp", "aria-hidden": "true" }),
      h("details", null,
        h("summary", null, stationHead(st), h("span", { class: "station-hosts", text: st.label })),
        h("p", { class: "station-hosts", text: st.hosts.length ? `${hostSummary(st)}: ${st.hosts.join(", ")}` : "No hosts" }),
        st.external_dependencies.length
          ? h("p", { class: "station-hosts", text: `Waits for other teams' steps: ${st.external_dependencies.join(", ")}` })
          : null,
        h("div", { class: "scopes" }, previewScopes(st)),
      ))));
    renderStartBox();
  }

  function previewScopes(st) {
    const lanes = new Map();
    for (const a of st.actions) {
      if (!lanes.has(a.scope)) lanes.set(a.scope, []);
      lanes.get(a.scope).push(a);
    }
    return [...lanes.keys()].sort((a, b) => laneRank(a) - laneRank(b)).map((scope) => h("div", { class: "scope" },
      h("h4", { text: isGroup(scope) ? GROUP_SCOPES[scope] : scope }),
      h("ol", null, lanes.get(scope).map((a) => h("li", { title: a.description || null },
        a.label,
        a.manual ? h("span", { class: "badge manual" }, icon("hand"), "by hand") : null,
        a.forced_manual ? h("span", { class: "badge manual" }, icon("hand"), "by hand on this host") : null,
      ))),
    ));
  }

  function renderPreviewNotes() {
    const prep = S.prep;
    if (!prep) return;
    const notes = [];
    for (const w of prep.warnings) notes.push(["warning", w]);
    const r = selectedMode() === "live" ? prep.resumable : prep.resumable_dry;
    if (r && r.matches) notes.push(["info", `${selectedMode() === "live" ? "LIVE run" : "Dry run"} ${r.run_id} of this plan stopped part-way (last saved ${fmtTime(r.updated_at)}). Starting asks whether to resume it.`]);
    if (r && !r.matches) notes.push(["warning", `A stopped ${selectedMode() === "live" ? "LIVE" : "dry"} run (${r.run_id}) of another plan is saved. Starting this plan removes it.`]);
    const c = prep.credentials;
    if (!c.splunk_api) notes.push(["warning", "The Splunk admin login is not set (Settings): the captain, scheduling and cluster-sync checks become steps you do by hand"]);
    if (!c.streamsets_api) notes.push(["warning", "The StreamSets login is not set (Settings): the pipeline stop and start become steps you do by hand"]);
    if (selectedMode() === "live" && !c.pas) notes.push(["error", "The PAS login is not set: fill it in under Settings before a LIVE run"]);
    if (selectedMode() === "live" && prep.gateway) notes.push(["info", `LIVE: every action runs on the production nodes, through the PAS gateway ${prep.gateway}. The pretest runs first.`]);
    $("preview-notes").replaceChildren(...notes.map(([kind, text]) => h("div", { class: `note ${kind}`, text })));
  }

  function renderStartBox() {
    const live = selectedMode() === "live";
    const start = $("start");
    start.textContent = live ? "Start LIVE run" : "Start dry run";
    start.classList.toggle("live", live);
    $("start-live-confirm").hidden = !live;
    $("dry-seconds-field").hidden = live;
    const confirmed = !live || $("live-confirm").value === "LIVE";
    const pasOk = !live || (S.prep && S.prep.credentials.pas);
    start.disabled = !S.prep || busy() || !confirmed || !pasOk;
    const status = $("start-status");
    if (busy()) setStatus(status, `A ${KIND_NAMES[S.activity.kind]} is running`);
    else if (live && !pasOk) setStatus(status, "Set the PAS login under Settings first", "error");
    else if (live && !confirmed) setStatus(status, "Type LIVE to enable the button");
    else if (!status.classList.contains("error")) setStatus(status, "");
  }

  async function startRun() {
    const live = selectedMode() === "live";
    const status = $("start-status");
    $("start").disabled = true;
    setStatus(status, "Starting…");
    try {
      await api("POST", "/api/run/start", {
        plan: $("plan-select").value,
        team_filter: teamFilter(),
        dry_run: !live,
        max_parallel_hosts: Number($("parallel").value) || 1,
        dry_run_seconds: live ? 0 : Math.max(0, Number($("dry-seconds").value) || 0),
        confirm: live ? $("live-confirm").value : null,
      });
      $("live-confirm").value = "";
      setStatus(status, "");
    } catch (err) {
      setStatus(status, err.message, "error");
      renderStartBox();
    }
  }

  async function uploadPlan(file) {
    const help = $("plan-help");
    if (!file.name.toLowerCase().endsWith(".xlsx")) {
      setStatus($("resolve-status"), "Only .xlsx plans can be uploaded", "error");
      return;
    }
    setStatus($("resolve-status"), `Uploading ${file.name}…`);
    const path = `/api/plans/${encodeURIComponent(file.name)}`;
    try {
      try {
        await api("PUT", path, file);
      } catch (err) {
        if (err.status !== 409 || !window.confirm(`${file.name} is already in plans/. Replace it?`)) throw err;
        await api("PUT", `${path}?overwrite=true`, file);
      }
      await loadPlans(file.name);
      S.prep = null;
      $("preview").hidden = true;
      setStatus($("resolve-status"), `Uploaded ${file.name}`, "ok");
      help.hidden = false;
    } catch (err) {
      setStatus($("resolve-status"), err.message, "error");
    }
  }

  async function stopRun() {
    const button = $("stop");
    if (!button.classList.contains("armed")) {
      button.classList.add("armed");
      button.textContent = "Click again to stop";
      setTimeout(() => {
        if (!button.disabled) { button.classList.remove("armed"); button.textContent = "Stop after the actions in flight"; }
      }, 4000);
      return;
    }
    S.activity.stopping = true;
    schedule();
    try {
      const res = await api("POST", "/api/run/stop");
      S.activity = { ...S.activity, ...res.activity };
    } catch (err) {
      S.activity.stopping = false;
      schedule();
      logRunError(`Stop failed: ${err.message}`);
    }
  }

  function logRunError(text) {
    const now = new Date();
    const ts = `T${[now.getHours(), now.getMinutes(), now.getSeconds()].map((n) => String(n).padStart(2, "0")).join(":")}`;
    S.run.log.push({ ts: ts.padStart(19, " "), level: "error", text }); // the log shows characters 11-19
    schedule();
  }

  // ---------------------------------------------------- health / connectivity --

  async function startHealthCheck() {
    const status = $("hc-status");
    setStatus(status, "Starting…");
    try {
      await api("POST", "/api/health-check", {
        group: $("hc-group").value,
        max_parallel_hosts: Number($("hc-parallel").value) || 1,
      });
    } catch (err) {
      setStatus(status, err.message, "error");
    }
  }

  // Read-only checks: one click stops them (nothing new starts, what is in flight finishes).
  async function stopCheck(prefix) {
    if (!S.activity || S.activity.status !== "running") return;
    S.activity.stopping = true;
    schedule();
    try {
      const res = await api("POST", "/api/check/stop");
      S.activity = { ...S.activity, ...res.activity };
    } catch (err) {
      S.activity.stopping = false;
      setStatus($(`${prefix}-status`), `Stop failed: ${err.message}`, "error");
    }
    schedule();
  }

  // The host picker's columns, in this order; a role the page does not know goes last, as is.
  const ROLE_COLUMNS = [
    ["search_head_stretched", "Search heads"],
    ["search_head_simple", "MSO search heads"],
    ["indexer", "Indexers"],
    ["forwarder", "Forwarders"],
    ["deployer", "Deployers"],
  ];
  const SITE_NAMES = { milano: "Milano", roma: "Roma" };
  const siteName = (site) => SITE_NAMES[site] || site;

  let hostsLoaded = false;
  async function loadHosts() {
    if (hostsLoaded) return;
    try {
      const hosts = await api("GET", "/api/hosts");
      const byRole = new Map(ROLE_COLUMNS.map(([role]) => [role, []]));
      const sites = new Map();
      for (const host of hosts) {
        if (!byRole.has(host.role)) byRole.set(host.role, []);
        byRole.get(host.role).push(host);
        sites.set(host.site, (sites.get(host.site) || 0) + 1);
      }
      const roleName = (role) => (ROLE_COLUMNS.find(([r]) => r === role) || [role, role.replace(/_/g, " ")])[1];
      // A group box ticks or clears every host it covers, and shows (ticked, empty or a dash)
      // how many of them are picked; it is not a filter.
      const groupBox = (label, count, data) => h("label", { class: "check group-check" },
        h("input", { type: "checkbox", dataset: data }), `${label} `, h("span", { class: "meta", text: `(${count})` }));
      fill($("cc-hosts"),
        h("div", { class: "site-picks", role: "group", "aria-label": "Pick every host of a site" },
          [...sites.entries()].map(([site, count]) => groupBox(`All of ${siteName(site)}`, count, { site }))),
        [...byRole.entries()].filter(([, list]) => list.length).map(([role, list]) =>
          h("div", { class: "host-col", role: "group", "aria-label": roleName(role) },
            groupBox(roleName(role), list.length, { role }),
            list.map((host) => h("label", { class: "check" },
              h("input", { type: "checkbox", value: host.hostname, dataset: { hostRole: host.role, hostSite: host.site } }),
              host.hostname, h("span", { class: "meta", text: ` ${siteName(host.site)}` }))))));
      hostsLoaded = true;
      syncHostGroups();
    } catch (err) {
      setStatus($("cc-status"), err.message, "error");
    }
  }

  const hostBoxes = () => [...$("cc-hosts").querySelectorAll("input[value]")];
  const coveredBy = (box) => hostBoxes().filter((host) =>
    box.dataset.role ? host.dataset.hostRole === box.dataset.role : host.dataset.hostSite === box.dataset.site);

  function syncHostGroups() {
    for (const box of $("cc-hosts").querySelectorAll("input[data-role], input[data-site]")) {
      const hosts = coveredBy(box);
      const picked = hosts.filter((host) => host.checked).length;
      box.checked = hosts.length > 0 && picked === hosts.length;
      box.indeterminate = picked > 0 && picked < hosts.length;
    }
  }

  function onHostPick(ev) {
    const box = ev.target;
    if (!(box instanceof HTMLInputElement)) return;
    if (box.dataset.role || box.dataset.site) for (const host of coveredBy(box)) host.checked = box.checked;
    syncHostGroups();
  }

  async function startConnectivity() {
    const status = $("cc-status");
    const all = $("cc-all").checked;
    const hosts = all ? null : hostBoxes().filter((i) => i.checked).map((i) => i.value);
    if (!all && !hosts.length) { setStatus(status, "Pick at least one host, or check every host", "error"); return; }
    setStatus(status, "Starting…");
    try {
      await api("POST", "/api/connectivity", {
        identity: (document.querySelector('input[name="identity"]:checked') || {}).value || "splunk",
        hosts,
        max_parallel_hosts: Number($("cc-parallel").value) || 1,
      });
    } catch (err) {
      setStatus(status, err.message, "error");
    }
  }

  // --------------------------------------------------------------- settings --

  const FIELD_LABELS = {
    AP_USERNAME: "PAS user",
    AP_PASSWORD: "PAS password",
    SPLUNK_API_USER: "Splunk admin user",
    SPLUNK_API_PASSWORD: "Splunk admin password",
    STREAMSETS_API_USER: "StreamSets user",
    STREAMSETS_API_PASSWORD: "StreamSets password",
  };

  async function loadSettings() {
    try {
      const s = await api("GET", "/api/settings");
      $("settings-fields").replaceChildren(...s.fields.map(settingRow));
      setStatus($("settings-status"), s.exists ? `File: ${s.env_file}` : `No .env yet: saving creates ${s.env_file}`);
    } catch (err) {
      setStatus($("settings-status"), err.message, "error");
    }
  }

  function settingRow(f) {
    const id = `env-${f.name}`;
    const input = h("input", {
      id, name: f.name, type: f.secret ? "password" : "text",
      autocomplete: f.secret ? "new-password" : "off", spellcheck: "false",
      placeholder: f.secret ? (f.set ? "saved: leave blank to keep it" : "not set") : (f.default ? `default: ${f.default}` : ""),
    });
    input.value = f.secret ? "" : (f.value || (f.set ? "" : f.default || ""));
    input.dataset.original = f.secret ? "" : (f.value || "");
    const toggle = f.secret
      ? h("button", {
        type: "button", class: "button secondary", "aria-controls": id, "aria-pressed": "false",
        onclick: (ev) => {
          const show = input.type === "password";
          input.type = show ? "text" : "password";
          ev.currentTarget.textContent = show ? "Hide" : "Show";
          ev.currentTarget.setAttribute("aria-pressed", String(show));
        },
      }, "Show")
      : null;
    return h("div", { class: "setting" },
      h("label", { for: id }, FIELD_LABELS[f.name] || f.name,
        h("span", { class: `state ${f.set ? "set" : "missing"}`, text: f.set ? "saved" : "missing" })),
      h("div", { class: "input-row" }, input, toggle),
      h("p", { class: "help" }, h("code", { text: f.name }), f.hint ? ` - ${f.hint}` : ""),
    );
  }

  async function saveSettings(ev) {
    ev.preventDefault();
    const values = {};
    for (const input of $("settings-fields").querySelectorAll("input")) {
      const value = input.value.trim();
      if (value && value !== input.dataset.original) values[input.name] = value;
    }
    const status = $("settings-status");
    if (!Object.keys(values).length) { setStatus(status, "Nothing to save: every field is blank or unchanged"); return; }
    try {
      const res = await api("PUT", "/api/settings", { values });
      $("settings-fields").replaceChildren(...res.fields.map(settingRow));
      setStatus(status, `Saved ${res.saved.map((n) => FIELD_LABELS[n] || n).join(", ")} to ${res.env_file}`, "ok");
      S.status = await api("GET", "/api/status");
      if (S.prep) { S.prep.credentials = S.status.credentials; renderPreviewNotes(); renderStartBox(); }
    } catch (err) {
      setStatus(status, err.message, "error");
    }
  }

  // ------------------------------------------------------------------ tabs --

  const TABS = ["run", "health", "connectivity", "settings"];

  function selectTab(name, focus) {
    for (const t of TABS) {
      const on = t === name;
      const tab = $(`tab-${t}`);
      tab.setAttribute("aria-selected", String(on));
      tab.tabIndex = on ? 0 : -1;
      $(`panel-${t}`).hidden = !on;
    }
    if (focus) $(`tab-${name}`).focus();
    S.tab = name;
    if (name === "settings") loadSettings();
    if (name === "connectivity") loadHosts();
    render();
  }

  // ----------------------------------------------------------------- helpers --

  function secondsSince(iso) {
    const t = Date.parse(iso);
    return Number.isNaN(t) ? 0 : Math.max(0, Math.round((Date.now() - t) / 1000));
  }

  function fmtDuration(seconds) {
    if (seconds < 60) return `${seconds} s`;
    const m = Math.floor(seconds / 60);
    if (m >= 60) return `${Math.floor(m / 60)} h ${String(m % 60).padStart(2, "0")} min`;
    return `${m} min ${String(seconds % 60).padStart(2, "0")} s`;
  }

  function fmtTime(iso) {
    const t = Date.parse(iso);
    if (Number.isNaN(t)) return iso || "";
    return new Date(t).toLocaleString(undefined, { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
  }

  // ----------------------------------------------------------------- wiring --

  function wire() {
    for (const t of TABS) $(`tab-${t}`).addEventListener("click", () => selectTab(t));
    document.querySelector(".tabs").addEventListener("keydown", (ev) => {
      const i = TABS.indexOf(S.tab);
      if (ev.key === "ArrowRight") selectTab(TABS[(i + 1) % TABS.length], true);
      else if (ev.key === "ArrowLeft") selectTab(TABS[(i + TABS.length - 1) % TABS.length], true);
      else return;
      ev.preventDefault();
    });

    $("resolve").addEventListener("click", resolvePlan);
    $("plan-select").addEventListener("change", () => { S.prep = null; $("preview").hidden = true; $("setup-error").replaceChildren(); });
    $("team-filter").addEventListener("change", () => { S.prep = null; $("preview").hidden = true; });
    $("plan-upload").addEventListener("change", (ev) => {
      const file = ev.target.files[0];
      ev.target.value = "";
      if (file) uploadPlan(file);
    });
    for (const radio of document.querySelectorAll('input[name="mode"]')) {
      radio.addEventListener("change", () => { $("live-confirm").value = ""; renderPreviewNotes(); renderStartBox(); renderChrome(); });
    }
    $("live-confirm").addEventListener("input", renderStartBox);
    $("start").addEventListener("click", startRun);
    $("stop").addEventListener("click", stopRun);
    $("new-run").addEventListener("click", () => {
      S.setupVisible = true;
      S.prep = null;
      $("preview").hidden = true;
      renderedQuestions = "";
      loadPlans();
      render();
    });
    $("follow").addEventListener("click", () => { S.run.follow = true; S.run.view = S.run.current; schedule(); });

    $("hc-start").addEventListener("click", startHealthCheck);
    $("cc-start").addEventListener("click", startConnectivity);
    $("hc-stop").addEventListener("click", () => stopCheck("hc"));
    $("cc-stop").addEventListener("click", () => stopCheck("cc"));
    $("cc-all").addEventListener("change", (ev) => { $("cc-hosts").hidden = ev.target.checked; });
    $("cc-hosts").addEventListener("change", onHostPick);
    $("settings-form").addEventListener("submit", saveSettings);

    // Drop an .xlsx anywhere to upload it.
    let depth = 0;
    const hasFiles = (ev) => ev.dataTransfer && [...ev.dataTransfer.types].includes("Files");
    document.addEventListener("dragenter", (ev) => { if (hasFiles(ev)) { depth += 1; $("drop-hint").hidden = false; } });
    document.addEventListener("dragleave", () => { depth = Math.max(0, depth - 1); if (!depth) $("drop-hint").hidden = true; });
    document.addEventListener("dragover", (ev) => { if (hasFiles(ev)) ev.preventDefault(); });
    document.addEventListener("drop", (ev) => {
      if (!hasFiles(ev)) return;
      ev.preventDefault();
      depth = 0;
      $("drop-hint").hidden = true;
      const file = ev.dataTransfer.files[0];
      if (file) {
        if (S.tab !== "run") selectTab("run");
        if (!S.setupVisible && !busy()) { S.setupVisible = true; render(); }
        uploadPlan(file);
      }
    });

    $("drawer-close").addEventListener("click", closeDrawer);
    document.addEventListener("keydown", (ev) => {
      if (ev.key === "Escape" && S.drawer.key) { ev.preventDefault(); closeDrawer(); }
    });

    // Elapsed time of the running actions, between server heartbeats.
    setInterval(() => {
      for (const el of document.querySelectorAll(".meta[data-since]")) el.textContent = fmtDuration(secondsSince(el.dataset.since));
    }, 1000);
  }

  function connect(after) {
    const source = new EventSource(`/api/events?after=${after}`);
    source.onmessage = (m) => {
      let event;
      try { event = JSON.parse(m.data); } catch { return; }
      onEvent(event);
    };
    source.onopen = () => { if (S.connection !== "ok") { S.connection = "ok"; schedule(); } };
    source.onerror = () => { S.connection = "lost"; schedule(); };
  }

  // -------------------------------------------------------------- theme --
  // Settings > Appearance: auto, light or dark. theme.js applies it and keeps it in this browser.
  function wireTheme() {
    const box = $("theme-choice");
    if (!box) return;
    if (!window.apTheme) { box.closest(".appearance").hidden = true; return; }
    const pref = window.apTheme.preference();
    for (const radio of box.querySelectorAll('input[name="theme"]')) {
      radio.checked = radio.value === pref;
      radio.addEventListener("change", () => { if (radio.checked) window.apTheme.set(radio.value); });
    }
  }

  function wireRunView() {
    for (const radio of document.querySelectorAll('input[name="run-view"]')) {
      radio.checked = radio.value === S.layout;
      radio.addEventListener("change", () => {
        if (!radio.checked) return;
        S.layout = radio.value;
        S.railShown = null;
        try { localStorage.setItem("ap-run-view", S.layout); } catch { /* kept for this page only */ }
        render();
      });
    }
  }

  async function init() {
    wireTheme();
    wireRunView();
    window.addEventListener("resize", () => { if (S.layout === "branches") drawLinks($("step-view")); });
    wire();
    try {
      S.status = await api("GET", "/api/status");
    } catch (err) {
      document.querySelector("main").replaceChildren(h("div", { class: "note error", text: err.message }));
      return;
    }
    $("team-filter").value = S.status.choices.team_filter.join(", ");
    await loadPlans();
    const st = await api("GET", "/api/state");
    let after = st.last_event_id;
    if (st.activity) {
      after = st.activity.first_event_id - 1;
      S.activity = { ...st.activity };
      if (st.activity.kind === "run") {
        S.setupVisible = false;
        S.run.params = st.activity.params;
      }
      selectTab(KIND_TABS[st.activity.kind]);
    } else {
      render();
    }
    connect(after);
  }

  init();
})();
