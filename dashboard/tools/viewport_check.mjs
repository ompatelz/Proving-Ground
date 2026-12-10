// Real-viewport check of the dashboard through Chrome DevTools Protocol (Emulation.setDeviceMetricsOverride),
// because --window-size alone does not give a 390 px layout viewport. Reads the API with the READ token only to
// discover ids; the browser itself loads the dashboard server (which holds the token). Test tool, synthetic data.
//   node dashboard/tools/viewport_check.mjs DASHBOARD_URL OUT_DIR API_URL READ_TOKEN
// Needs Chrome (CHROME env var or a default install path), Node 22+ (global WebSocket), and a running stack.
// Per route and viewport (390x844@2 mobile, 1280x800@1): reports innerWidth/devicePixelRatio, horizontal
// overflow or clipped text, hostile-text execution and secret display, saves a PNG, and clicks through the nav.
import { mkdtempSync, mkdirSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { spawn } from "node:child_process";
import { writeFileSync, existsSync } from "node:fs";
const [,, base, outDir, apiBase, readToken] = process.argv;
if (!readToken) throw new Error("usage: viewport_check.mjs DASHBOARD_URL OUT_DIR API_URL READ_TOKEN");
const CH = process.env.CHROME || ["C:/Program Files/Google/Chrome/Application/chrome.exe", "/usr/bin/google-chrome", "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"].find((p) => existsSync(p));
if (!CH) throw new Error("set CHROME to a Chrome executable");
mkdirSync(outDir, { recursive: true });
const profile = mkdtempSync(join(tmpdir(), "pg-viewport-"));
const port = Number(process.env.CDP_PORT || 9333);
const chrome = spawn(CH, ["--headless=new","--disable-gpu",`--remote-debugging-port=${port}`,`--user-data-dir=${profile}`,"about:blank"], { stdio: "ignore" });
const sleep = ms => new Promise(r => setTimeout(r, ms));
let targets; for (let i = 0; i < 40; i++) { try { targets = await (await fetch(`http://127.0.0.1:${port}/json`)).json(); if (targets.length) break; } catch {} await sleep(250); }
const ws = new WebSocket(targets.find(t => t.type === "page").webSocketDebuggerUrl);
await new Promise(r => ws.onopen = r);
let id = 0; const pending = new Map();
ws.onmessage = e => { const m = JSON.parse(e.data); if (m.id && pending.has(m.id)) { pending.get(m.id)(m); pending.delete(m.id); } };
const send = (method, params = {}) => new Promise(res => { const i = ++id; pending.set(i, res); ws.send(JSON.stringify({ id: i, method, params })); });
const ev = async expr => { const r = await send("Runtime.evaluate", { expression: expr, awaitPromise: true, returnByValue: true }); return r.result?.result?.value ?? r.result?.exceptionDetails?.text; };
const api = async p => (await fetch(apiBase + p, { headers: { Authorization: "Bearer " + readToken } })).json();
const runs = (await api("/v1/runs")).runs;
const comps = (await api("/v1/comparisons")).comparisons;
const good = runs.find(r => r.label.startsWith("live-base"));
const probe = runs.find(r => r.label.startsWith("probe"));
const trial = (await api(`/v1/runs/${good.run_id}/trials`)).trials[0].trial_id;
const routes = { runs: "#/", run: `#/run/${good.run_id}`, probe: `#/run/${probe.run_id}`, trial: `#/trial/${trial}`, comps: "#/compare", compare: `#/compare/${comps[0].comparison_id}`, missing: "#/run/nonexistent" };
const profiles = { mobile390: { width: 390, height: 844, deviceScaleFactor: 2, mobile: true }, desktop1280: { width: 1280, height: 800, deviceScaleFactor: 1, mobile: false } };
const report = {};
await send("Page.enable"); await send("Runtime.enable");
for (const [pname, m] of Object.entries(profiles)) {
  await send("Emulation.setDeviceMetricsOverride", { ...m, screenWidth: m.width, screenHeight: m.height });
  if (m.mobile) await send("Emulation.setTouchEmulationEnabled", { enabled: true });
  report[pname] = {};
  for (const [rname, hash] of Object.entries(routes)) {
    await send("Page.navigate", { url: base + "/index.html" + hash }); await sleep(600);
    for (let i = 0; i < 30; i++) { const t = await ev("document.body.innerText"); if (t && !t.trim().endsWith("Loading…") && t.length > 40) break; await sleep(500); }
    const info = await ev(`(() => { const vw = innerWidth; const bad = [...document.querySelectorAll('body *')].filter(e => { const r = e.getBoundingClientRect(); const o = getComputedStyle(e).overflowX; const clipped = e.scrollWidth > e.clientWidth + 1 && o !== 'auto' && o !== 'scroll' && e.clientWidth > 0; return (r.width > 0 && r.right > vw + 1 && getComputedStyle(e).position !== 'fixed') || clipped; }).filter(e => { let p = e.parentElement; while (p && p !== document.body) { const o = getComputedStyle(p).overflowX; if (o === 'auto' || o === 'scroll') return false; p = p.parentElement; } return true; }).slice(0,5).map(e => e.tagName + '.' + (e.className||'') + '[' + e.scrollWidth + '>' + e.clientWidth + ']'); return JSON.stringify({ innerWidth: vw, dpr: devicePixelRatio, docScrollW: document.documentElement.scrollWidth, h1: (document.querySelector('h1')||{}).innerText||null, xssNotFired: window.__xss === undefined, secretShown: document.body.innerText.includes('sk-probeprobe'), unscrollableOverflow: bad }); })()`);
    const shot = await send("Page.captureScreenshot", { format: "png", captureBeyondViewport: false });
    writeFileSync(`${outDir}/${pname}-${rname}.png`, Buffer.from(shot.result.data, "base64"));
    report[pname][rname] = JSON.parse(info);
  }
  // interaction: open the first run link from the list, then use the nav link back
  await send("Page.navigate", { url: base + "/index.html#/" }); await sleep(1500);
  const click = await ev(`(async () => { const a = document.querySelector('a[href^="#/run/"]'); if (!a) return 'no-link'; a.click(); await new Promise(r => setTimeout(r, 2500)); const onRun = location.hash.startsWith('#/run/') && !!document.querySelector('h1'); const nav = [...document.querySelectorAll('a')].find(x => x.getAttribute('href') === '#/compare'); nav && nav.click(); await new Promise(r => setTimeout(r, 2500)); return JSON.stringify({ onRun, thenCompare: location.hash }); })()`);
  report[pname].interaction = click;
}
writeFileSync(`${outDir}/report.json`, JSON.stringify(report, null, 1));
ws.close(); chrome.kill();
console.log(JSON.stringify(report, null, 1));
const problems = Object.entries(report).flatMap(([vp, routes]) => Object.entries(routes).flatMap(([name, r]) => name === "interaction" ? (JSON.parse(r).onRun ? [] : [`${vp} interaction`]) : [
  ...(r.unscrollableOverflow.filter((x) => !x.startsWith("text.")).map((x) => `${vp} ${name} overflow ${x}`)),
  ...(r.xssNotFired && !r.secretShown ? [] : [`${vp} ${name} hostile text executed or secret shown`]),
  ...(vp === "mobile390" && r.innerWidth !== 390 ? [`${vp} viewport is ${r.innerWidth}`] : [])]));
if (problems.length) { console.error("PROBLEMS:", problems); process.exit(1); }
