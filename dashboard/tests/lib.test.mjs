import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { maskSecrets, consistency, verdictInfo, checkVersion, paretoPoints, pts } from "../lib.js";

const fx = (p) => JSON.parse(readFileSync(new URL(`../fixtures/v1/${p}.json`, import.meta.url)));

test("secrets are masked", () => {
  assert.equal(maskSecrets("key sk-fixturefixturefixture1234567890 ok"), "key [masked] ok");
  assert.equal(maskSecrets("Authorization: Bearer abcdefghijklmnop12345"), "Authorization: [masked]");
  assert.equal(maskSecrets(undefined), "");
});

test("consistency ignores unfinished and infrastructure trials", () => {
  const t = (task, status, resolved) => ({ task_id: task, status, resolved });
  const out = consistency([t("a", "scored", true), t("a", "scored", false), t("b", "scored", false),
    t("c", "scored", true), t("c", "infra_failed", null), t("d", "running", null)]);
  const by = Object.fromEntries(out.map((e) => [e.task_id, e.label]));
  assert.deepEqual(by, { a: "sometimes solved", b: "never solved", c: "always solved" });
});

test("unknown verdicts never read as pass", () => {
  assert.equal(verdictInfo("pass").cls, "pass");
  assert.equal(verdictInfo("inconclusive").text, "Inconclusive");
  assert.notEqual(verdictInfo("PASS").cls, "pass");
  assert.notEqual(verdictInfo(undefined).cls, "pass");
});

test("unsupported schema versions are rejected", () => {
  assert.throws(() => checkVersion({ schema_version: 2 }));
  assert.throws(() => checkVersion(null));
  assert.ok(checkVersion({ schema_version: 1 }));
});

test("fixtures are labeled synthetic and readable by the page logic", () => {
  const runs = fx("runs");
  assert.equal(runs.synthetic, true);
  for (const r of runs.runs) checkVersion(r);
  const { points, skipped } = paretoPoints(runs.runs);
  assert.equal(points.length + skipped.length, runs.runs.length);
  const trials = fx("runs/run-base/trials").trials;
  assert.ok(consistency(trials).length > 0);
  const c = fx("comparisons/cmp-demo");
  assert.equal(c.synthetic, true);
  const t = c.table;
  assert.equal(t.both + t.only_base + t.only_candidate + t.neither, c.n_pairs);
  assert.match(pts(c.estimate.diff), /points$/);
});
