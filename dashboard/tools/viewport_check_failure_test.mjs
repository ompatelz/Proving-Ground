// Failure/cleanup check for viewport_check.mjs: against a dead, a hung and a hung-dashboard endpoint the tool must
// exit non-zero within a bound, and the Chrome it spawned (pid printed on stderr) and its profile must be gone.
//   node dashboard/tools/viewport_check_failure_test.mjs
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { existsSync, mkdtempSync } from "node:fs";
import http from "node:http";
import net from "node:net";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

const tool = fileURLToPath(new URL("./viewport_check.mjs", import.meta.url));
const alive = (pid) => { try { process.kill(pid, 0); return true; } catch { return false; } };

function hungServer() { // accepts connections and never answers
  const sockets = new Set();
  const server = net.createServer((s) => { sockets.add(s); s.on("error", () => {}); });
  return new Promise((resolve) => server.listen(0, "127.0.0.1", () =>
    resolve({ url: `http://127.0.0.1:${server.address().port}`, close: () => { sockets.forEach((s) => s.destroy()); server.close(); } })));
}

function fakeApi() { // just enough answers to get past id discovery
  const server = http.createServer((req, res) => {
    const body = req.url.endsWith("/trials") ? { trials: [{ trial_id: "t1" }] }
      : req.url.includes("/comparisons") ? { comparisons: [{ comparison_id: "c1" }] }
      : { runs: [{ run_id: "r1", label: "live-base" }, { run_id: "r2", label: "probe" }] };
    res.setHeader("content-type", "application/json");
    res.end(JSON.stringify(body));
  });
  return new Promise((resolve) => server.listen(0, "127.0.0.1", () => resolve({ url: `http://127.0.0.1:${server.address().port}`, close: () => server.close() })));
}

async function deadUrl() { // a port nobody listens on
  const s = net.createServer();
  await new Promise((r) => s.listen(0, "127.0.0.1", r));
  const url = `http://127.0.0.1:${s.address().port}`;
  await new Promise((r) => s.close(r));
  return url;
}

function runTool(dashboard, api, limitMs) {
  return new Promise((resolve) => {
    const started = Date.now();
    const child = spawn(process.execPath, [tool, dashboard, mkdtempSync(join(tmpdir(), "pg-vp-out-")), api],
      { env: { ...process.env, PG_READ_TOKEN: "test-token", PG_VIEWPORT_CALL_MS: "2000", PG_VIEWPORT_TOTAL_MS: "20000" } });
    let stderr = "";
    child.stderr.on("data", (d) => { stderr += d; });
    const guard = setTimeout(() => child.kill(), limitMs); // test guard only; the tool must finish before this
    child.on("exit", (code) => { clearTimeout(guard); resolve({ code, stderr, ms: Date.now() - started }); });
  });
}

const hung = await hungServer();
const api = await fakeApi();
const cases = [
  ["dead API", "http://127.0.0.1:9", await deadUrl()],
  ["hung API", "http://127.0.0.1:9", hung.url],
  ["hung dashboard", hung.url, api.url],
];
for (const [name, dashboard, api] of cases) {
  const { code, stderr, ms } = await runTool(dashboard, api, 40000);
  const pid = Number(/chrome pid=(\d+)/.exec(stderr)?.[1]);
  const profile = /profile=(\S+)/.exec(stderr)?.[1];
  assert.equal(code, 1, `${name}: expected exit 1, got ${code}\n${stderr}`);
  assert.match(stderr, /viewport_check failed: .*(timed out|unreachable)/, `${name}: unclear error\n${stderr}`);
  assert.ok(ms < 30000, `${name}: took ${ms} ms`);
  assert.ok(pid && !alive(pid), `${name}: spawned chrome ${pid} still running`);
  assert.ok(profile && !existsSync(profile), `${name}: profile ${profile} not removed`);
  console.log(`ok  ${name}: exit 1 in ${ms} ms, chrome ${pid} gone, profile removed`);
}
hung.close();
api.close();
