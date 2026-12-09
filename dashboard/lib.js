// Pure helpers (no page access) so they can be tested in plain Node.

const SECRET = /\b(sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16}|Bearer\s+[A-Za-z0-9._~+/-]{16,})/g;

export function maskSecrets(text) {
  return String(text ?? "").replace(SECRET, "[masked]");
}

export const pct = (x, d = 1) => (x == null ? "n/a" : (x * 100).toFixed(d) + "%");
export const pts = (x, d = 1) => (x == null ? "n/a" : (x >= 0 ? "+" : "") + (x * 100).toFixed(d) + " points");
export const usd = (x) => (x == null ? "n/a" : "$" + Number(x).toFixed(x < 1 ? 3 : 2));

// Per-task consistency across seeds: counts only, no statistics.
export function consistency(trials) {
  const byTask = new Map();
  for (const t of trials) {
    if (t.status !== "scored") continue; // unfinished or infrastructure failures are not agent outcomes
    const e = byTask.get(t.task_id) ?? { task_id: t.task_id, solved: 0, n: 0, flaky: false };
    e.n += 1;
    e.solved += t.resolved ? 1 : 0;
    e.flaky = e.flaky || t.scorer_flaky === true;
    byTask.set(t.task_id, e);
  }
  return [...byTask.values()].map((e) => ({
    ...e,
    label: e.solved === e.n ? "always solved" : e.solved === 0 ? "never solved" : "sometimes solved",
  }));
}

// What a gate result means for a reader. Unknown verdicts are never shown as passing.
export function verdictInfo(v) {
  if (v === "pass") return { cls: "pass", text: "Pass", hint: "No regression beyond the policy thresholds." };
  if (v === "fail") return { cls: "fail", text: "Fail", hint: "The policy found a regression." };
  if (v === "inconclusive")
    return { cls: "unsure", text: "Inconclusive", hint: "The evidence is too weak to call a gain or a loss." };
  return { cls: "unsure", text: "Unknown", hint: "The server returned a verdict this page does not recognise." };
}

export function checkVersion(obj) {
  if (!obj || obj.schema_version !== 1)
    throw new Error("The server sent data in a format this page does not support (expected schema version 1).");
  return obj;
}

// Cost-quality points: runs with no resolved task have no cost per resolved task and are listed separately.
export function paretoPoints(runs) {
  const pts_ = [], skipped = [];
  for (const r of runs) {
    const s = r.summary;
    if (s && s.cost_per_resolved_usd != null && s.rate != null) pts_.push(r);
    else skipped.push(r);
  }
  return { points: pts_, skipped };
}

export const isActive = (run) => run.status === "queued" || run.status === "running";

const plain = (v) => (v == null ? "not stated" : typeof v === "object" ? JSON.stringify(v) : String(v));

// MDE sentence that never invents a number: the service may report it as unavailable.
export function mdeSummary(mde, diff) {
  if (!mde || mde.value == null)
    return { available: false, text: `Minimum detectable effect is not available${mde?.reason ? ` (${mde.reason})` : ""}. Do not treat a small difference as meaningful.` };
  const small = diff != null && Math.abs(diff) < mde.value;
  return {
    available: true,
    text: `With ${plain(mde.n)} tasks, this suite can reliably detect a difference of about ${(mde.value * 100).toFixed(0)} points `
      + `(${mde.power == null ? "?" : mde.power * 100}% power, ${mde.alpha == null ? "?" : mde.alpha * 100}% error rate, baseline ${pct(mde.baseline_rate, 0)}). `
      + (small ? "The observed change is smaller than that, so treat it as indistinguishable from noise. " : "")
      + `Assumptions: ${plain(mde.assumptions)}`,
  };
}

// Statistical design warning from the service; absent means nothing to warn about.
export function designWarning(ds) {
  if (!ds || ds.supported !== false) return null;
  return `This comparison design is not statistically validated: ${(ds.reasons ?? []).join("; ") || "no reason given"}. Treat the interval as indicative only.`;
}
