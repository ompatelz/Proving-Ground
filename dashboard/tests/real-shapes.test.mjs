import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { checkVersion, consistency, designWarning, maskSecrets, mdeSummary, paretoPoints, verdictInfo } from "../lib.js";

const cap = (n) => JSON.parse(readFileSync(new URL(`./captured/${n}`, import.meta.url)));

test("real run list is readable and flagged synthetic", () => {
  const { runs } = checkVersion(cap("runs.json"));
  assert.ok(runs.every((r) => r.synthetic === true && r.summary && r.progress));
  const { points } = paretoPoints(runs);
  assert.equal(points.length, runs.length); // zero cost is still plotted, not dropped
});

test("real comparison: MDE unavailable and design warning are explicit, never invented", () => {
  const c = checkVersion(cap("comparison.json"));
  const m = mdeSummary(c.mde, c.estimate.diff);
  assert.equal(m.available, false);
  assert.match(m.text, /not available/);
  assert.doesNotMatch(m.text, /null|NaN|undefined/);
  assert.match(designWarning(c.design_support), /not statistically validated/);
  assert.equal(verdictInfo(c.gate.verdict).cls, "unsure");
  assert.equal(c.p_value, null);
});

test("real trials map statuses the page understands and compute consistency", () => {
  const { trials } = cap("trials.json");
  assert.ok(trials.every((t) => ["scored", "running", "infra_failed", "queued", "cancelled"].includes(t.status)));
  const cons = consistency(trials);
  assert.ok(cons.length > 0 && cons.every((c) => c.n <= 2));
});

test("real trial detail has only fields the page renders and nothing secret-shaped", () => {
  const d = checkVersion(cap("trial.json"));
  for (const s of d.trajectory) assert.equal(maskSecrets(s.summary), s.summary);
  assert.ok(Array.isArray(d.scorer.cases) && Array.isArray(d.artifacts));
});

test("mdeSummary reports a real value when the service supplies one", () => {
  const m = mdeSummary({ value: 0.12, n: 50, power: 0.8, alpha: 0.05, baseline_rate: 0.5, assumptions: { a: 1 } }, 0.02);
  assert.ok(m.available);
  assert.match(m.text, /about 12 points/);
  assert.match(m.text, /indistinguishable from noise/);
});
