// Real-viewport check of the dashboard through Chrome DevTools Protocol (Emulation.setDeviceMetricsOverride),
// because --window-size alone does not give a 390 px layout viewport. The API read token is only used to
// discover ids; the browser itself loads the dashboard server (which holds the token). Test tool, synthetic data.
//
//   PG_READ_TOKEN=... node dashboard/tools/viewport_check.mjs DASHBOARD_URL OUT_DIR API_URL
//   echo TOKEN | node dashboard/tools/viewport_check.mjs DASHBOARD_URL OUT_DIR API_URL     (token from stdin)
//
// Needs Chrome (CHROME env var or a default install path), Node 22+ (global WebSocket) and a running stack.
// Per route and viewport (390x844@2 mobile+touch, 1280x800@1 desktop, no touch) it reports innerWidth and
// devicePixelRatio, horizontal overflow or clipped text, hostile-text execution and secret display, saves a PNG,
// and clicks through the nav.
//
// Safety: every network/CDP wait has a deadline (PG_VIEWPORT_CALL_MS per call, default 15000; PG_VIEWPORT_TOTAL_MS
// for the whole run, default 300000). Chrome is started with an OS-allocated debugging port, and we only talk to
// the port found in DevToolsActivePort inside our own temporary profile, so we can never attach to someone else's
// browser. On any exit (success or failure) we close only that Chrome (by the handle we spawned) and delete only
// that profile directory.
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { spawn } from "node:child_process";

const CALL_MS = Number(process.env.PG_VIEWPORT_CALL_MS || 15000);
const TOTAL_MS = Number(process.env.PG_VIEWPORT_TOTAL_MS || 300000);
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

function withTimeout(promise, ms, what) {
  let timer;
  const timeout = new Promise((_, reject) => {
    timer = setTimeout(() => reject(new Error(`timed out after ${ms} ms: ${what}`)), ms);
  });
  return Promise.race([promise, timeout]).finally(() => clearTimeout(timer));
}

async function readStdin() {
  let text = "";
  for await (const chunk of process.stdin) text += chunk;
  return text.trim();
}

const [, , base, outDir, apiBase] = process.argv;
if (!base || !outDir || !apiBase) {
  console.error("usage: viewport_check.mjs DASHBOARD_URL OUT_DIR API_URL   (token in PG_READ_TOKEN or on stdin)");
  process.exit(2);
}
const chromePath = process.env.CHROME || [
  "C:/Program Files/Google/Chrome/Application/chrome.exe",
  "/usr/bin/google-chrome",
  "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
].find((p) => existsSync(p));
if (!chromePath) {
  console.error("set CHROME to a Chrome executable");
  process.exit(2);
}

const profileDir = mkdtempSync(join(tmpdir(), "pg-viewport-"));
let chrome = null;
let chromeExited = false;
let ws = null;
let nextId = 0;
const pending = new Map();

function startChrome() {
  // Port 0 = Chrome picks a free port and records it in <profile>/DevToolsActivePort.
  chrome = spawn(chromePath, [
    "--headless=new", "--disable-gpu", "--remote-debugging-port=0", `--user-data-dir=${profileDir}`, "about:blank",
  ], { stdio: "ignore" });
  chrome.once("exit", () => { chromeExited = true; });
  console.error(`viewport_check: spawned chrome pid=${chrome.pid} profile=${profileDir}`);
}

async function connect() {
  const portFile = join(profileDir, "DevToolsActivePort");
  const deadline = Date.now() + CALL_MS;
  while (!existsSync(portFile)) {
    if (chromeExited) throw new Error("chrome exited before opening its debugging port");
    if (Date.now() > deadline) throw new Error(`chrome did not write ${portFile} within ${CALL_MS} ms`);
    await sleep(100);
  }
  const port = Number(readFileSync(portFile, "utf8").split("\n")[0]);
  const targets = await fetchJson(`http://127.0.0.1:${port}/json`, {}, "chrome target list");
  const page = targets.find((t) => t.type === "page");
  if (!page) throw new Error("chrome has no page target");
  ws = new WebSocket(page.webSocketDebuggerUrl);
  ws.onmessage = (event) => {
    const msg = JSON.parse(event.data);
    if (msg.id && pending.has(msg.id)) { pending.get(msg.id)(msg); pending.delete(msg.id); }
  };
  await withTimeout(new Promise((resolve, reject) => { ws.onopen = resolve; ws.onerror = () => reject(new Error("websocket error")); }),
    CALL_MS, "CDP websocket open");
}

async function fetchJson(url, headers, what) {
  let response;
  try {
    response = await fetch(url, { headers, signal: AbortSignal.timeout(CALL_MS) });
  } catch (err) {
    throw new Error(`${what}: ${url} unreachable or no answer within ${CALL_MS} ms (${err.name}: ${err.message})`);
  }
  if (!response.ok) throw new Error(`${what}: ${url} answered HTTP ${response.status}`);
  return response.json();
}

function send(method, params = {}) {
  const id = ++nextId;
  const reply = new Promise((resolve) => pending.set(id, resolve));
  ws.send(JSON.stringify({ id, method, params }));
  return withTimeout(reply, CALL_MS, `CDP ${method}`).finally(() => pending.delete(id));
}

async function evaluate(expression) {
  const reply = await send("Runtime.evaluate", { expression, awaitPromise: true, returnByValue: true });
  return reply.result?.result?.value ?? reply.result?.exceptionDetails?.text;
}

async function cleanup() {
  if (chrome && !chromeExited) {
    // Ask our Chrome to shut itself down (this also stops its helper processes); kill the spawned handle only if it does not.
    try { if (ws && ws.readyState === WebSocket.OPEN) await withTimeout(send("Browser.close"), 2000, "Browser.close"); } catch { /* fall through to kill */ }
    await waitForExit(3000);
    if (!chromeExited) { chrome.kill(); await waitForExit(5000); }
    if (!chromeExited) console.error(`viewport_check: chrome pid=${chrome.pid} did not exit`);
  }
  try { if (ws) ws.close(); } catch { /* already closed */ }
  try { rmSync(profileDir, { recursive: true, force: true, maxRetries: 20, retryDelay: 250 }); }
  catch (err) { console.error(`viewport_check: could not remove ${profileDir}: ${err.message}`); }
}

async function waitForExit(ms) {
  const deadline = Date.now() + ms;
  while (!chromeExited && Date.now() < deadline) await sleep(50);
}

const PAGE_PROBE = `(() => {
  const vw = innerWidth;
  const inScrollContainer = (e) => {
    for (let p = e.parentElement; p && p !== document.body; p = p.parentElement) {
      const o = getComputedStyle(p).overflowX;
      if (o === 'auto' || o === 'scroll') return true;
    }
    return false;
  };
  const bad = [...document.querySelectorAll('body *')].filter((e) => {
    const r = e.getBoundingClientRect();
    const style = getComputedStyle(e);
    const clipped = e.scrollWidth > e.clientWidth + 1 && style.overflowX !== 'auto' && style.overflowX !== 'scroll' && e.clientWidth > 0;
    const offscreen = r.width > 0 && r.right > vw + 1 && style.position !== 'fixed';
    return (offscreen || clipped) && !inScrollContainer(e);
  }).slice(0, 5).map((e) => e.tagName + '.' + (e.className || '') + '[' + e.scrollWidth + '>' + e.clientWidth + ']');
  return JSON.stringify({
    innerWidth: vw, dpr: devicePixelRatio, touchPoints: navigator.maxTouchPoints, docScrollW: document.documentElement.scrollWidth,
    h1: (document.querySelector('h1') || {}).innerText || null,
    xssNotFired: window.__xss === undefined,
    secretShown: document.body.innerText.includes('sk-probeprobe'),
    unscrollableOverflow: bad,
  });
})()`;

const CLICK_THROUGH = `(async () => {
  const wait = (ms) => new Promise((r) => setTimeout(r, ms));
  const a = document.querySelector('a[href^="#/run/"]');
  if (!a) return JSON.stringify({ onRun: false, thenCompare: 'no-link' });
  a.click(); await wait(2500);
  const onRun = location.hash.startsWith('#/run/') && !!document.querySelector('h1');
  const nav = [...document.querySelectorAll('a')].find((x) => x.getAttribute('href') === '#/compare');
  if (nav) nav.click();
  await wait(2500);
  return JSON.stringify({ onRun, thenCompare: location.hash });
})()`;

async function waitForRender(route) {
  for (let i = 0; i < 30; i++) {
    const text = await evaluate("document.body.innerText");
    if (text && !text.trim().endsWith("Loading…") && text.length > 40) return;
    await sleep(500);
  }
  throw new Error(`route ${route} did not finish rendering within 15 s`);
}

async function run() {
  const token = process.env.PG_READ_TOKEN || (process.stdin.isTTY ? "" : await readStdin());
  if (!token) throw new Error("no read token: set PG_READ_TOKEN or pipe it on stdin");
  mkdirSync(outDir, { recursive: true });
  startChrome();
  await connect();

  const api = (path) => fetchJson(apiBase + path, { Authorization: "Bearer " + token }, "API");
  const runs = (await api("/v1/runs")).runs;
  const comparisons = (await api("/v1/comparisons")).comparisons;
  const good = runs.find((r) => r.label.startsWith("live-base"));
  const probe = runs.find((r) => r.label.startsWith("probe"));
  if (!good || !probe || !comparisons.length) throw new Error("API has no live-base run, probe run or comparison to test");
  const trial = (await api(`/v1/runs/${good.run_id}/trials`)).trials[0].trial_id;

  const routes = {
    runs: "#/", run: `#/run/${good.run_id}`, probe: `#/run/${probe.run_id}`, trial: `#/trial/${trial}`,
    comps: "#/compare", compare: `#/compare/${comparisons[0].comparison_id}`, missing: "#/run/nonexistent",
  };
  const viewports = {
    mobile390: { width: 390, height: 844, deviceScaleFactor: 2, mobile: true },
    desktop1280: { width: 1280, height: 800, deviceScaleFactor: 1, mobile: false },
  };
  const report = {};
  await send("Page.enable");
  await send("Runtime.enable");
  for (const [vname, m] of Object.entries(viewports)) {
    await send("Emulation.setDeviceMetricsOverride", { ...m, screenWidth: m.width, screenHeight: m.height });
    await send("Emulation.setTouchEmulationEnabled", { enabled: m.mobile }); // explicitly off for desktop
    report[vname] = {};
    for (const [rname, hash] of Object.entries(routes)) {
      await send("Page.navigate", { url: `${base}/index.html${hash}` });
      await sleep(600);
      await waitForRender(`${vname}/${rname}`);
      report[vname][rname] = JSON.parse(await evaluate(PAGE_PROBE));
      const shot = await send("Page.captureScreenshot", { format: "png", captureBeyondViewport: false });
      writeFileSync(`${outDir}/${vname}-${rname}.png`, Buffer.from(shot.result.data, "base64"));
    }
    await send("Page.navigate", { url: `${base}/index.html#/` });
    await sleep(1500);
    report[vname].interaction = await evaluate(CLICK_THROUGH);
  }
  writeFileSync(`${outDir}/report.json`, JSON.stringify(report, null, 1));
  console.log(JSON.stringify(report, null, 1));

  const problems = [];
  for (const [vname, vroutes] of Object.entries(report)) {
    for (const [name, r] of Object.entries(vroutes)) {
      if (name === "interaction") {
        if (!JSON.parse(r).onRun) problems.push(`${vname} interaction`);
        continue;
      }
      for (const x of r.unscrollableOverflow.filter((x) => !x.startsWith("text."))) problems.push(`${vname} ${name} overflow ${x}`);
      if (!r.xssNotFired || r.secretShown) problems.push(`${vname} ${name} hostile text executed or secret shown`);
      if (vname === "mobile390" && r.innerWidth !== 390) problems.push(`${vname} viewport is ${r.innerWidth}`);
      if ((vname === "mobile390") !== (r.touchPoints > 0)) problems.push(`${vname} ${name} touch emulation wrong (${r.touchPoints})`);
    }
  }
  return problems;
}

let exitCode = 1;
let totalTimer;
try {
  const deadline = new Promise((_, reject) => {
    totalTimer = setTimeout(() => reject(new Error(`whole run exceeded ${TOTAL_MS} ms`)), TOTAL_MS);
  });
  const problems = await Promise.race([run(), deadline]);
  if (problems.length) console.error("PROBLEMS:", problems);
  else exitCode = 0;
} catch (err) {
  console.error(`viewport_check failed: ${err.message}`);
} finally {
  clearTimeout(totalTimer);
  await cleanup();
}
process.exit(exitCode);
