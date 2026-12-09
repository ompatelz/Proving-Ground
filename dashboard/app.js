import { maskSecrets, pct, pts, usd, consistency, verdictInfo, checkVersion, paretoPoints, isActive, mdeSummary, designWarning } from "./lib.js";

const main = document.getElementById("main");
const banner = document.getElementById("banner");
let cfg = { api_base: "", fixtures: false, poll_seconds: 5, poll_max: 120 };
let timer = null;

// All page text goes through text nodes; links only ever point inside this page.
function h(tag, attrs = {}, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v == null || v === false) continue;
    if (k === "href" && !String(v).startsWith("#/")) continue;
    el.setAttribute(k, v === true ? "" : String(v));
  }
  for (const kid of kids.flat()) if (kid != null && kid !== false) el.append(kid.nodeType ? kid : String(kid));
  return el;
}
const svg = (tag, attrs = {}, ...kids) => {
  const el = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [k, v] of Object.entries(attrs)) el.setAttribute(k, String(v));
  for (const kid of kids) el.append(kid.nodeType ? kid : String(kid));
  return el;
};
const enc = encodeURIComponent;

async function api(path) {
  const url = cfg.fixtures ? `fixtures${path}.json` : `${cfg.api_base}${path}`;
  let res;
  try { res = await fetch(url, { headers: { Accept: "application/json" }, cache: "no-store" }); }
  catch { throw new Error("Could not reach the server. Check that it is running, then reload."); }
  if (res.status === 404) throw Object.assign(new Error("Nothing was found here."), { notFound: true });
  if (res.status === 401 || res.status === 403) throw new Error("You do not have access. Check your API token.");
  if (!res.ok) throw new Error(`The server returned an error (${res.status}). Try again in a moment.`);
  try { return checkVersion(await res.json()); }
  catch (e) { throw e.message.startsWith("The server") ? e : new Error("The server sent a response that is not valid data."); }
}

const stateBox = (cls, title, body) => h("div", { class: `state ${cls}`, role: cls === "error" ? "alert" : null }, h("strong", {}, title), body && h("p", {}, body));
const loading = () => main.replaceChildren(h("p", { class: "state" }, "Loading…"));
function show(...nodes) { main.replaceChildren(...nodes.flat().filter((n) => n)); }
function fail(e) {
  show(stateBox(e.notFound ? "empty" : "error", e.notFound ? "Not found" : "Something went wrong",
    e.message + (cfg.fixtures ? "" : " To preview the layout with labeled sample data, open this page with ?fixtures=1.")));
}
function setBanner(obj, partial = false) {
  const on = cfg.fixtures || obj?.synthetic;
  banner.className = on ? "synthetic" : "";
  banner.textContent = !on ? "" : partial
    ? "Some runs are synthetic harness runs. They check the platform and say nothing about agent ability."
    : cfg.fixtures ? "Sample data. These numbers are generated for layout testing and are not evaluation results."
    : "Synthetic harness data. It checks the platform and says nothing about agent ability.";
}

const link = (href, text) => h("a", { href }, text);
const num = (x) => (x == null ? "n/a" : String(x));
const rateCell = (s) => s?.rate == null ? "n/a" :
  `${pct(s.rate)} (${pct(s.rate_low)} to ${pct(s.rate_high)})`;
const th = (...t) => h("tr", {}, t.map((x) => h("th", { scope: "col" }, x)));
const table = (caption, head, rows) => h("div", { class: "scroll" }, h("table", {},
  h("caption", {}, caption), h("thead", {}, head), h("tbody", {}, rows)));

function statusPill(s) { return h("span", { class: `pill s-${s}` }, s.replace("_", " ")); }
function progress(p) {
  if (!p || !p.total) return "No trials yet";
  const done = p.completed + p.failed;
  return h("span", {}, h("progress", { max: p.total, value: done, "aria-label": "Finished trials" }),
    ` ${done} of ${p.total} finished` + (p.running ? `, ${p.running} running` : ""));
}

// ---------- runs ----------
function paretoChart(runs) {
  const { points, skipped } = paretoPoints(runs);
  if (!points.length) return stateBox("empty", "No cost-quality plot yet", "A run needs at least one resolved task to appear here.");
  const W = 640, H = 320, m = { l: 56, r: 20, t: 16, b: 44 };
  const xmax = Math.max(...points.map((r) => r.summary.cost_per_resolved_usd)) * 1.15 || 1;
  const X = (v) => m.l + (v / xmax) * (W - m.l - m.r);
  const Y = (v) => H - m.b - v * (H - m.t - m.b);
  const g = svg("svg", { viewBox: `0 0 ${W} ${H}`, role: "img", class: "plot",
    "aria-label": "Resolve rate against cost per resolved task, one point per run, with 95% intervals. The table above lists the same values." });
  for (let v = 0; v <= 1; v += 0.25) {
    g.append(svg("line", { x1: m.l, x2: W - m.r, y1: Y(v), y2: Y(v), class: "grid" }),
      svg("text", { x: m.l - 8, y: Y(v) + 4, class: "tick", "text-anchor": "end" }, `${v * 100}%`));
  }
  for (let i = 0; i <= 4; i++) g.append(svg("text", { x: X((xmax * i) / 4), y: H - m.b + 18, class: "tick", "text-anchor": "middle" }, usd((xmax * i) / 4)));
  g.append(svg("text", { x: (W + m.l) / 2, y: H - 6, class: "axis", "text-anchor": "middle" }, "Cost per resolved task (lower is better)"),
    svg("text", { x: 14, y: H / 2, class: "axis", transform: `rotate(-90 14 ${H / 2})`, "text-anchor": "middle" }, "Resolve rate"));
  for (const r of points) {
    const s = r.summary, x = X(s.cost_per_resolved_usd);
    g.append(svg("line", { x1: x, x2: x, y1: Y(s.rate_low), y2: Y(s.rate_high), class: "whisker" }),
      svg("circle", { cx: x, cy: Y(s.rate), r: 5, class: r.status === "completed" ? "dot" : "dot live" }),
      svg("text", { x: x + 8, y: Y(s.rate) - 8, class: "tick" }, r.label));
  }
  const free = points.every((r) => r.summary.cost_per_resolved_usd === 0);
  return h("figure", {}, g, free && h("figcaption", {}, "No spend was recorded for these runs (for example replayed or mock agents), so they sit at zero cost."), skipped.length && h("figcaption", {}, `Not plotted (no resolved task): ${skipped.map((r) => r.label).join(", ")}.`));
}

async function viewRuns() {
  loading();
  const data = await api("/v1/runs");
  setBanner({ synthetic: data.synthetic || data.runs.some((r) => r.synthetic) }, !data.synthetic && data.runs.some((r) => r.synthetic));
  const runs = [...data.runs].sort((a, b) => (b.summary?.rate ?? -1) - (a.summary?.rate ?? -1));
  if (!runs.length) return show(h("h1", {}, "Runs"), stateBox("empty", "No runs yet", "Start a run from the command line or API, then reload."));
  const rows = runs.map((r) => h("tr", {},
    h("th", { scope: "row" }, link(`#/run/${enc(r.run_id)}`, r.label), r.synthetic && h("br"), r.synthetic && h("small", {}, "synthetic harness run")),
    h("td", {}, statusPill(r.status), " ", isActive(r) ? progress(r.progress) : ""),
    h("td", {}, `${r.agent.name} ${r.agent.version}`, h("br"), h("small", {}, r.agent.model)),
    h("td", {}, `${r.suite.suite_id} ${r.suite.version}`, h("br"), h("small", {}, `${r.suite.task_count} tasks, ${r.seeds.length} seeds`)),
    h("td", { class: "n" }, rateCell(r.summary), isActive(r) && h("br"), isActive(r) && h("small", {}, "partial")),
    h("td", { class: "n" }, usd(r.summary?.cost_per_resolved_usd)),
    h("td", { class: "n" }, num(r.summary?.infra_failures))));
  show(h("h1", {}, "Runs"),
    h("p", { class: "lede" }, "Resolve rate shows the 95% interval in brackets. Runs are only comparable on the same tasks and seeds."),
    table("Runs sorted by resolve rate", th("Run", "Status", "Agent", "Suite", "Resolve rate", "Cost per resolved task", "Infrastructure failures"), rows),
    h("h2", {}, "Cost and quality"), paretoChart(runs));
  if (runs.some(isActive)) poll(viewRunsQuiet);
}
async function viewRunsQuiet() { await viewRuns(); }

function poll(fn) {
  let n = 0;
  const tick = async () => {
    if (++n > cfg.poll_max) { banner.className = "synthetic"; banner.textContent = "Live updates paused. Reload to refresh."; return; }
    try { await fn(); } catch { /* keep the last good view; next tick retries */ }
  };
  clearTimeout(timer);
  timer = setTimeout(tick, cfg.poll_seconds * 1000);
}

// ---------- one run ----------
function provenance(p) {
  if (!p) return h("p", {}, "No provenance is recorded for this suite. Do not cite its results as a public benchmark.");
  return h("dl", { class: "facts" }, [["Source", p.source], ["Acquired", p.acquired_on], ["Terms review", p.terms_review],
    ["Exclusions", p.exclusion_rationale || "none recorded"]].map(([k, v]) => h("div", {}, h("dt", {}, k), h("dd", {}, maskSecrets(v ?? "not recorded")))));
}
async function viewRun(id) {
  loading();
  const [run, tr] = await Promise.all([api(`/v1/runs/${enc(id)}`), api(`/v1/runs/${enc(id)}/trials`)]);
  setBanner(run);
  const s = run.summary ?? {};
  const cons = consistency(tr.trials);
  const trialsByTask = new Map();
  for (const t of tr.trials) trialsByTask.set(t.task_id, [...(trialsByTask.get(t.task_id) ?? []), t]);
  const facts = [["Resolve rate", rateCell(s)], ["Scored trials", num(s.n_trials)],
    ["Cost per trial", usd(s.cost_per_trial_usd)], ["Cost per resolved task", usd(s.cost_per_resolved_usd)],
    ["Agent failures", num(s.agent_failures)], ["Infrastructure failures", num(s.infra_failures)], ["Retries", num(s.retries)]];
  const seedCell = (t) => h("a", { href: `#/trial/${enc(t.trial_id)}`, class: `seed ${t.status !== "scored" ? "o-" + t.status : t.resolved ? "o-yes" : "o-no"}`,
    "aria-label": `Seed ${t.seed}: ${t.status !== "scored" ? t.status.replace("_", " ") : t.resolved ? "solved" : "not solved"}` },
    t.status !== "scored" ? "–" : t.resolved ? "✓" : "✗");
  const order = { "never solved": 0, "sometimes solved": 1, "always solved": 2 };
  const rows = cons.sort((a, b) => order[a.label] - order[b.label] || a.task_id.localeCompare(b.task_id)).map((c) => h("tr", {},
    h("th", { scope: "row" }, c.task_id),
    h("td", {}, c.label, c.flaky && " (scorer flaky)"),
    h("td", { class: "n" }, `${c.solved} of ${c.n}`),
    h("td", { class: "seeds" }, (trialsByTask.get(c.task_id) ?? []).map(seedCell))));
  const unsolved = cons.filter((c) => c.label === "never solved").length, mixed = cons.filter((c) => c.label === "sometimes solved").length;
  show(h("p", { class: "crumb" }, link("#/", "Runs")), h("h1", {}, run.label, " ", statusPill(run.status)),
    h("p", { class: "lede" }, `${run.agent.name} ${run.agent.version} (${run.agent.model}) on ${run.suite.suite_id} ${run.suite.version}. Analysis ${run.analysis_version}.`),
    isActive(run) && h("p", {}, progress(run.progress)),
    h("dl", { class: "facts" }, facts.map(([k, v]) => h("div", {}, h("dt", {}, k), h("dd", {}, v)))),
    h("h2", {}, "Suite provenance"),
    provenance(run.suite.provenance),
    h("h2", {}, "Task consistency"),
    h("p", { class: "lede" }, `${unsolved} tasks were never solved and ${mixed} were solved on some seeds only. A task that flips between seeds is an unreliable measurement for small differences.`),
    cons.length ? table("Tasks, hardest first", th("Task", "Consistency", "Solved seeds", "Seeds (open a trial)"), rows)
      : stateBox("empty", "No scored trials yet", "Results appear here as trials finish."));
  if (isActive(run)) poll(() => viewRun(id));
}

// ---------- one trial ----------
async function viewTrial(id) {
  loading();
  const t = await api(`/v1/trials/${enc(id)}`);
  setBanner(t);
  const steps = t.trajectory ?? [];
  // Only known visible fields are shown; anything else (e.g. reasoning) is ignored by design.
  const stepRows = steps.map((st) => h("li", { class: `step k-${st.kind}` },
    h("div", { class: "step-h" }, h("strong", {}, `${st.step}. ${maskSecrets(st.summary)}`),
      h("span", { class: "meta" }, `${st.kind.replace("_", " ")}${st.tool ? ` · ${st.tool}` : ""}`),
      h("span", { class: "meta n" }, st.cost_usd ? `+${usd(st.cost_usd)} (total ${usd(st.cumulative_cost_usd)})` : "")),
    st.content && st.content !== st.summary && h("pre", {}, maskSecrets(st.content)),
    st.redactions > 0 && h("p", { class: "meta" }, `${st.redactions} value(s) were redacted before storage.`)));
  const cases = t.scorer?.cases ?? [];
  show(h("p", { class: "crumb" }, link("#/", "Runs"), " / ", link(`#/run/${enc(t.run_id)}`, "Run"), " / Trial"),
    h("h1", {}, t.task_id, " seed ", t.seed, " ", statusPill(t.status)),
    h("p", { class: "lede" }, t.resolved == null ? "No scored outcome for this trial." : t.resolved ? "Resolved: every declared test passed." : "Not resolved."),
    h("h2", {}, "Scorer"),
    h("p", {}, `${t.scorer?.detail ?? "No scorer detail."} (scorer ${t.scorer?.version ?? "unknown"}, run in a fresh container)`),
    cases.length ? table("Test outcomes", th("Test", "Outcome"), cases.map((c) => h("tr", {}, h("th", { scope: "row" }, c.name), h("td", {}, c.outcome))))
      : stateBox("empty", "No per-test results", "The scorer did not report individual tests."),
    h("h2", {}, "Attempts"),
    h("ul", {}, (t.attempts ?? []).map((a) => h("li", {}, `Attempt ${a.n}: ${a.status.replace("_", " ")}. ${maskSecrets(a.detail)}`))),
    h("h2", {}, "Failure labels"),
    (t.failure_tags ?? []).length ? h("ul", {}, t.failure_tags.map((f) => h("li", {},
      `${f.tag.replace(/_/g, " ")}: ${f.source === "human" ? "human reviewed" : f.source === "judge" ? "automated judge" : "automated rule"}`,
      f.source !== "human" && `, classifier ${f.classifier_version}${f.calibrated ? "" : " (not yet checked against human labels)"}`)))
      : h("p", {}, "None."),
    h("h2", {}, "Trajectory"),
    h("p", { class: "lede" }, "Visible steps only. Hidden reasoning is never stored or shown, and known secret formats are masked."),
    stepRows.length ? h("ol", { class: "steps" }, stepRows) : stateBox("empty", "No trajectory", "This agent did not emit a trace."),
    h("h2", {}, "Patch"),
    t.patch?.files?.length ? h("ul", {}, t.patch.files.map((f) => h("li", {}, `${f.path}: +${f.added} −${f.removed}`))) : h("p", {}, "No patch captured."),
    t.patch?.diff && h("pre", {}, maskSecrets(t.patch.diff)),
    (t.artifacts ?? []).length > 0 && h("p", { class: "meta" }, `Stored artifacts (download through the API with access): ${t.artifacts.map((a) => `${a.kind} ${a.artifact_id}`).join(", ")}`));
}

// ---------- comparisons ----------
function intervalGraphic(c) {
  const e = c.estimate, mde = c.mde?.value ?? 0;
  const lim = Math.max(Math.abs(e.low), Math.abs(e.high), mde, 0.05) * 1.2;
  const W = 640, H = 120, X = (v) => 20 + ((v + lim) / (2 * lim)) * (W - 40);
  const g = svg("svg", { viewBox: `0 0 ${W} ${H}`, role: "img", class: "plot",
    "aria-label": `Change in pass probability: estimate ${pts(e.diff)}, ${e.level * 100}% interval ${pts(e.low)} to ${pts(e.high)}. ${c.mde?.value == null ? "No minimum detectable effect is available." : `Smallest effect this suite can reliably detect: about ${pts(mde, 0).replace("+", "")}.`}` });
  if (mde > 0) g.append(svg("rect", { x: X(-mde), y: 30, width: X(mde) - X(-mde), height: 40, class: "mde" }),
    svg("text", { x: X(-mde) + 4, y: 26, class: "tick" }, "within the noise band"));
  g.append(
    svg("line", { x1: X(0), x2: X(0), y1: 20, y2: 80, class: "zero" }),
    svg("line", { x1: X(e.low), x2: X(e.high), y1: 50, y2: 50, class: "ci" }),
    svg("line", { x1: X(e.low), x2: X(e.low), y1: 40, y2: 60, class: "ci" }),
    svg("line", { x1: X(e.high), x2: X(e.high), y1: 40, y2: 60, class: "ci" }),
    svg("circle", { cx: X(e.diff), cy: 50, r: 6, class: "dot" }),
    svg("text", { x: X(0), y: 98, class: "tick", "text-anchor": "middle" }, "no change"),
    svg("text", { x: 20, y: 112, class: "tick" }, "candidate worse"),
    svg("text", { x: W - 20, y: 112, class: "tick", "text-anchor": "end" }, "candidate better"));
  return g;
}

function comparisonView(c) {
  const v = verdictInfo(c.gate?.verdict), e = c.estimate, T = c.table;
  const ci = e && Number.isFinite(e.low) && Number.isFinite(e.high), mde = mdeSummary(c.mde, e?.diff), warn = designWarning(c.design_support);
  const flipRows = (c.flips ?? []).map((f) => h("tr", {},
    h("th", { scope: "row" }, f.task_id),
    h("td", {}, f.direction === "fixed" ? "Fixed by candidate" : "Broken by candidate"),
    h("td", { class: "n" }, `${f.base_solved} of ${f.seeds}`), h("td", { class: "n" }, `${f.candidate_solved} of ${f.seeds}`),
    h("td", {}, link(`#/trial/${enc(f.base_trial_id)}`, "Base trial"), " ", link(`#/trial/${enc(f.candidate_trial_id)}`, "Candidate trial"))));
  return [
    h("p", { class: "crumb" }, link("#/compare", "Comparisons")),
    h("h1", {}, `${c.base.label} vs ${c.candidate.label}`),
    h("div", { class: `verdict ${v.cls}`, role: "group", "aria-label": "Gate verdict" },
      h("strong", {}, `Gate: ${v.text}`), h("p", {}, v.hint),
      h("ul", {}, (c.gate?.reasons ?? []).map((r) => h("li", {}, maskSecrets(r)))),
      h("p", { class: "meta" }, `Policy ${c.gate?.policy_id} v${c.gate?.policy_version}. Thresholds: ${JSON.stringify(c.gate?.thresholds ?? {})}`)),
    h("h2", {}, "Change in pass probability"),
    h("p", { class: "big" }, `${pts(e?.diff)}${ci ? ` (${e.level * 100}% interval ${pts(e.low)} to ${pts(e.high)})` : ""}`),
    ci ? intervalGraphic(c) : stateBox("empty", "No interval available", "The service could not estimate an interval for this comparison."),
    warn && h("div", { class: "state error", role: "note" }, h("strong", {}, "Low statistical support"), h("p", {}, maskSecrets(warn))),
    h("p", {}, maskSecrets(mde.text)),
    h("p", { class: "meta" }, `Method: ${c.method.name} (${c.method.version}).${c.p_value == null ? "" : ` Exact test p-value ${c.p_value}.`} Matched set ${c.matched_set_hash.slice(0, 12)}, ${c.n_pairs} task and seed pairs.`),
    h("h2", {}, "Paired outcomes"),
    table(`Each cell counts task and seed pairs. Rows: base. Columns: candidate.`, th("", "Candidate solved", "Candidate not solved"),
      [h("tr", {}, h("th", { scope: "row" }, "Base solved"), h("td", { class: "n" }, T.both), h("td", { class: "n broke" }, T.only_base)),
       h("tr", {}, h("th", { scope: "row" }, "Base not solved"), h("td", { class: "n fixed" }, T.only_candidate), h("td", { class: "n" }, T.neither))]),
    h("h2", {}, "Cost"),
    h("p", {}, `Cost per resolved task: base ${usd(c.base.summary?.cost_per_resolved_usd)}, candidate ${usd(c.candidate.summary?.cost_per_resolved_usd)} (change ${c.cost?.delta_per_resolved_usd == null ? "n/a" : usd(c.cost.delta_per_resolved_usd)}).`),
    h("h2", {}, "Tasks that flipped"),
    h("p", { class: "lede" }, c.flip_rule),
    flipRows.length ? table("Flipped tasks", th("Task", "Direction", "Base solved", "Candidate solved", "Trajectories"), flipRows)
      : stateBox("empty", "No tasks flipped", "No task changed by the flip rule."),
    (c.excluded ?? []).length > 0 && h("details", {}, h("summary", {}, `${c.excluded.length} tasks excluded`),
      h("ul", {}, c.excluded.map((x) => h("li", {}, `${x.task_id}: ${x.reason}`)))),
  ];
}

async function viewCompare(id) {
  loading();
  if (!id) {
    const d = await api("/v1/comparisons");
    setBanner(d);
    const rows = d.comparisons.map((c) => h("tr", {}, h("th", { scope: "row" }, link(`#/compare/${enc(c.comparison_id)}`, c.comparison_id)),
      h("td", {}, `${c.base_run_id} vs ${c.candidate_run_id}`), h("td", {}, verdictInfo(c.verdict).text), h("td", {}, c.created_at)));
    return show(h("h1", {}, "Comparisons"), rows.length ? table("Comparisons", th("Comparison", "Runs", "Gate", "Created"), rows)
      : stateBox("empty", "No comparisons yet", "Create one from two runs on the same suite and seeds."));
  }
  const c = await api(`/v1/comparisons/${enc(id)}`);
  setBanner(c);
  show(...comparisonView(c));
}

// ---------- router ----------
async function route() {
  clearTimeout(timer);
  const [, kind, id] = (location.hash || "#/").split("/").map(decodeURIComponent);
  try {
    if (kind === "run" && id) await viewRun(id);
    else if (kind === "trial" && id) await viewTrial(id);
    else if (kind === "compare") await viewCompare(id);
    else await viewRuns();
  } catch (e) { fail(e); }
  main.focus({ preventScroll: true });
}

(async () => {
  try { cfg = { ...cfg, ...(await (await fetch("config.json", { cache: "no-store" })).json()) }; } catch { /* defaults */ }
  if (new URLSearchParams(location.search).get("fixtures") === "1") cfg.fixtures = true;
  addEventListener("hashchange", route);
  route();
})();
