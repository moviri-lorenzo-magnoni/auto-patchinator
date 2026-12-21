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

  const freshChecks = () => ({ items: [], result: null, error: null, done: false, report: null, reportPath: null });
  const freshRun = () => ({
    params: null, steps: [], actions: new Map(), current: null, view: null, follow: true,
    next: {}, questions: new Map(), log: [], pretest: freshChecks(), outcome: null, runId: null,
    resumed: false, finished: false, error: null, report: null, reportPath: null,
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
  };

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

  function onCheckEvent(c, e) {
    if (e.type === "check_section" || e.type === "check_line" || e.type === "message") c.items.push(e);
  }

  function onRunEvent(R, e) {
    switch (e.type) {
      case "run_plan": buildRun(R, e); break;
      case "message": R.log.push(e); break;
      case "check_section":
      case "check_line": R.pretest.items.push(e); break;
      case "run_started":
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
      case "action_started":
        update(R, e, { status: "running", started: e.ts, error: null, progress: [] });
        break;
      case "action_heartbeat":
        update(R, e, { heartbeat: e.elapsed });
        break;
      case "action_progress": {
        const a = findAction(R, e.step, e.scope, e.index, e.action);
        if (a) a.progress.push({ text: e.message, ok: e.ok });
        R.log.push({ ts: e.ts, level: e.ok ? "info" : "error", text: `[${scopeName(e.scope)}] ${e.message}` });
        break;
      }
      case "action_finished":
        update(R, e, { status: e.status, via: e.via, elapsed: e.elapsed, error: e.error, started: null, dry: e.dry_run });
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
        if (q) setWaiting(R, q, false);
        if (e.auto) R.log.push({ ts: e.ts, level: "warning", text: `Answered "${e.answer.replace("_", " ")}" automatically after the stop` });
        break;
      }
      case "run_finished":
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
        R.actions.set(key, { ...a, step: st.step, key, status: "pending", progress: [] });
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
    if (a) Object.assign(a, fields);
  }

  function setWaiting(R, q, on) {
    let a = null;
    if (q.kind === "manual" || q.kind === "failure") a = findAction(R, q.step ?? R.current, q.scope, null, q.action);
    else if (q.kind === "kvstore") a = findAction(R, R.current, q.scope, null, "clean_kvstore");
    if (a) a.waiting = on;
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
      strip.replaceChildren(parts.join(" "), showButton);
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
      stop.textContent = "Stop after the current actions";
    }
    $("new-run").hidden = !R.finished;

    renderOutcome(R);
    renderQuestions(R);
    $("pretest").replaceChildren(
      R.pretest.items.length ? h("div", null, h("h2", { text: "Pretest" }), checksDom(R.pretest.items)) : ""
    );
    renderRail(R);
    renderStepView(R);
    renderLog(R);
    $("run-report").replaceChildren(reportDom(R));
  }

  function renderOutcome(R) {
    let note = null;
    if (R.error) note = ["error", `The run ended with an error: ${R.error}`];
    else if (R.outcome === "complete") note = ["success", "The wave is complete"];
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
      body.push(h("p", { text: q.pretest_ok === false ? "One or more pretest checks need attention: review them below before you proceed." : "The pretest found nothing to worry about" }));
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
      h("h3", { text: title }),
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
      h("span", { class: "lamp", "aria-hidden": "true" }),
      stationHead(st),
      h("span", { class: "station-hosts", text: hostSummary(st), title: st.hosts.join("\n") || null }),
      );
      return li;
    }));
    if (focusedStep) {
      const again = $("rail").querySelector(`li[data-step="${focusedStep}"]`);
      if (again) again.focus();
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
    const st = R.steps.find((s) => s.step === R.view) || R.steps.find((s) => s.step === R.current) || null;
    if (!st) {
      const waitingText = R.finished ? "" : R.params && !R.params.dry_run ? "Running the pretest" : "Starting";
      view.replaceChildren(h("p", { class: "lede", text: waitingText }));
      return;
    }
    const lanes = [];
    const order = [...st.lanes.keys()].sort((a, b) => laneRank(a) - laneRank(b));
    for (const scope of order) {
      const keys = st.lanes.get(scope);
      lanes.push(h("section", { class: `lane${isGroup(scope) ? " group" : ""}` },
        h("h3", { text: isGroup(scope) ? GROUP_SCOPES[scope] : scope }),
        h("ol", { class: "acts" }, keys.map((k) => actionRow(R.actions.get(k)))),
      ));
    }
    view.replaceChildren(
      h("h2", { text: `Step ${st.step}: ${st.verb === "stop" ? "stop" : "start"} ${shortLabel(st).toLowerCase()}` }),
      h("p", { class: "next", text: st.label }),
      st.external_dependencies.length
        ? h("p", { class: "next", text: `Waits for other teams' steps: ${st.external_dependencies.join(", ")}` })
        : null,
      R.next[st.step] ? h("p", { class: "next", text: R.next[st.step] }) : null,
      R.questions.size
        ? h("button", { type: "button", class: "jump", onclick: jumpToQuestions },
            R.questions.size === 1 ? "A question is waiting for you below" : `${R.questions.size} questions are waiting for you below`)
        : null,
      h("div", { class: "lanes" }, lanes),
    );
  }

  // The question cards sit below the steps: this brings the first one into view.
  function jumpToQuestions() {
    const box = $("questions");
    box.scrollIntoView({ behavior: window.matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth", block: "start" });
    const first = box.querySelector(".question button:not([disabled])");
    (first || box).focus({ preventScroll: true });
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
    const name = h("span", { class: "name", title: a.description || null },
      a.label,
      a.status === "pending" && (a.manual || a.forced_manual) ? h("span", { class: "badge manual", text: "by hand" }) : null,
    );
    return h("li", { class: "act", dataset: { status } },
      h("span", { class: "glyph", "aria-hidden": "true" }),
      name,
      meta,
      a.progress && a.progress.length
        ? h("ul", { class: "progress" }, a.progress.slice(-6).map((p) => h("li", { class: p.ok ? null : "bad", text: p.text })))
        : null,
      a.status === "failed" && a.error ? h("span", { class: "err", text: a.error }) : null,
    );
  }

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

  // ---- check results (pretest, health check, connectivity)

  const STATUS_TEXT = { OK: "OK", FAIL: "Failed", SKIP: "Skipped", WARN: "Warning" };

  function checksDom(items) {
    const root = h("div", { class: "checks" });
    let body = null;
    for (const it of items) {
      if (it.type === "check_section") {
        root.append(h(it.sub ? "h4" : "h3", { text: it.title }));
        if (it.note) root.append(h("p", { class: "section-note", text: it.note }));
        body = null;
      } else if (it.type === "check_line") {
        if (!body) {
          body = h("tbody");
          root.append(h("table", { class: "results" },
            h("thead", null, h("tr", null, ["Host", "Check", "Result", "Detail"].map((t) => h("th", { text: t })))),
            body));
        }
        body.append(h("tr", null,
          h("td", { class: "scope", text: it.scope }),
          h("td", { text: it.label || "" }),
          h("td", null, h("span", { class: `status ${it.status}`, text: STATUS_TEXT[it.status] || it.status })),
          h("td", null, it.detail || "", it.raw ? h("pre", { text: it.raw }) : null),
        ));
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
    else if (running) setStatus(status, "Running: results appear as each host answers");
    else if (mine && c.error) setStatus(status, c.error, "error");
    else if (mine && c.done && c.result) {
      const r = c.result;
      const head = r.stopped ? "Stopped before the end" : "Finished";
      setStatus(status, `${head}: ${r.ok} OK, ${r.fail} failed, ${r.skip} skipped`, r.fail ? "error" : r.stopped ? "warning" : "ok");
    } else if (!busy()) setStatus(status, "");
    $(`${prefix}-results`).replaceChildren(c.items.length ? checksDom(c.items) : "");
    if (prefix === "hc") $("hc-report").replaceChildren(reportDom(c));
  }

  // ---- reports

  function reportDom(target) {
    if (!target.report) return "";
    return h("section", { class: "report" },
      h("div", { class: "report-head" },
        h("h2", { text: "Report" }),
        h("span", { class: "path", text: target.reportPath || "" })),
      markdownDom(target.report));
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
    setStatus(status, "Resolving the plan...");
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
        a.manual ? h("span", { class: "badge manual", text: "by hand" }) : null,
        a.forced_manual ? h("span", { class: "badge manual", text: "by hand on this host" }) : null,
      ))),
    ));
  }

  function renderPreviewNotes() {
    const prep = S.prep;
    if (!prep) return;
    const notes = [];
    for (const w of prep.warnings) notes.push(["warning", w]);
    const r = prep.resumable;
    if (r && r.matches) notes.push(["info", `Run ${r.run_id} of this plan stopped part-way (last saved ${fmtTime(r.updated_at)}). Starting asks whether to resume it.`]);
    if (r && !r.matches) notes.push(["warning", `A stopped run (${r.run_id}) of another plan is saved. Starting this plan removes it.`]);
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
    setStatus(status, "Starting...");
    try {
      await api("POST", "/api/run/start", {
        plan: $("plan-select").value,
        team_filter: teamFilter(),
        dry_run: !live,
        max_parallel_hosts: Number($("parallel").value) || 1,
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
    setStatus($("resolve-status"), `Uploading ${file.name}...`);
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
        if (!button.disabled) { button.classList.remove("armed"); button.textContent = "Stop after the current actions"; }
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
    setStatus(status, "Starting...");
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

  let hostsLoaded = false;
  async function loadHosts() {
    if (hostsLoaded) return;
    try {
      const hosts = await api("GET", "/api/hosts");
      const byRole = new Map();
      for (const host of hosts) {
        if (!byRole.has(host.role)) byRole.set(host.role, []);
        byRole.get(host.role).push(host);
      }
      $("cc-hosts").replaceChildren(...[...byRole.entries()].map(([role, list]) => h("div", null,
        h("h4", { text: role.replace(/_/g, " ") }),
        list.map((host) => h("label", { class: "check" },
          h("input", { type: "checkbox", value: host.hostname }), `${host.hostname} (${host.site})`)),
      )));
      hostsLoaded = true;
    } catch (err) {
      setStatus($("cc-status"), err.message, "error");
    }
  }

  async function startConnectivity() {
    const status = $("cc-status");
    const all = $("cc-all").checked;
    const hosts = all ? null : [...$("cc-hosts").querySelectorAll("input:checked")].map((i) => i.value);
    if (!all && !hosts.length) { setStatus(status, "Pick at least one host, or check every host", "error"); return; }
    setStatus(status, "Starting...");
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
  // Cycles auto -> dark -> light; theme.js applies it and remembers it in this browser.
  const THEME_NEXT = { auto: "dark", dark: "light", light: "auto" };

  function renderThemeSwitch() {
    const btn = $("theme-switch");
    if (!btn || !window.apTheme) return;
    const pref = window.apTheme.preference();
    btn.textContent = "Theme: " + pref;
    btn.title = pref === "auto"
      ? "Colour theme follows the system. Click for dark"
      : "Colour theme: " + pref + ". Click for " + THEME_NEXT[pref];
  }

  function wireTheme() {
    const btn = $("theme-switch");
    if (!btn) return;
    if (!window.apTheme) { btn.hidden = true; return; }
    btn.addEventListener("click", () => {
      window.apTheme.set(THEME_NEXT[window.apTheme.preference()] || "auto");
      renderThemeSwitch();
    });
    renderThemeSwitch();
  }

  async function init() {
    wireTheme();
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
