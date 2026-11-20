// Real-GPU check of the Presence orb over CDP (Microsoft Edge, headless=new, ANGLE d3d11).
// Loads a COPY of <uiDir> via file://, never edits it. Writes PNG screenshots and result.json.
// Usage: node orb-gpu-verify.js <uiDir> <outDir> [bench]
//   default: per backing (dark/light) x state (idle/listening/thinking/speaking):
//            in-frame pixelProbe (lit pixels) + screenshot.
//   bench:   adds GPU draw timing at 259px (old 0.72 buffer) and 360px (1:1), per state.
'use strict';
const fs = require('fs'), path = require('path'), os = require('os');
const { spawn } = require('child_process');
const { pathToFileURL } = require('url');

const [uiDir, outDir, mode = 'shots'] = process.argv.slice(2);
if (!uiDir || !outDir) { console.error('usage: orb-gpu-verify.js <uiDir> <outDir> [bench]'); process.exit(2); }
const EDGE = process.env.EDGE_EXE || 'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe';
const PORT = Number(process.env.CDP_PORT || 9223);
const SIZE = 360;
const STATES = ['idle', 'listening', 'thinking', 'speaking'];
const BACKINGS = { dark: '#0b1120', light: '#ffffff' };
const sleep = ms => new Promise(r => setTimeout(r, ms));

fs.mkdirSync(outDir, { recursive: true });
const work = path.join(outDir, 'page');
fs.rmSync(work, { recursive: true, force: true });
fs.cpSync(uiDir, work, { recursive: true });
{
  // Copy-only edit: expose the GL handle so probes can read pixels synchronously. Source tree untouched.
  const f = path.join(work, 'orb-renderer.js');
  const src = fs.readFileSync(f, 'utf8');
  const anchor = '  gl.useProgram(program);';
  if (!src.includes(anchor)) throw new Error('inject anchor missing');
  fs.writeFileSync(f, src.replace(anchor, '  window.__gl=gl;window.__canvas=canvas;' + anchor));
}

// Synchronous re-draw with the last-frame uniforms, then readPixels before the compositor runs.
const measureExpr = `(() => {
  const g = window.__gl, c = window.__canvas, w = c.width, h = c.height;
  g.drawArrays(g.TRIANGLES, 0, 3);
  const px = new Uint8Array(w * h * 4); g.readPixels(0, 0, w, h, g.RGBA, g.UNSIGNED_BYTE, px);
  let lit = 0, core = 0, fog = 0, maxA = 0, cr = 0, cg = 0, cb = 0, n = 0;
  for (let i = 0; i < px.length; i += 4) {
    const a = px[i + 3]; if (a > maxA) maxA = a;
    if (a > 8 && (px[i] + px[i + 1] + px[i + 2]) > 24) lit++;
    if (a >= 200) { core++; cr += px[i]; cg += px[i + 1]; cb += px[i + 2]; n++; }
    if (a > 8 && a < 64) fog++;
  }
  // Transition band on the centre row: pixels with 16<alpha<240 (small = crisp edge, large = fog).
  let band = 0; const row = (h >> 1) * w;
  for (let x = 0; x < w; x++) { const a = px[(row + x) * 4 + 3]; if (a > 16 && a < 240) band++; }
  return { w, h, lit, core, fog, band, maxAlpha: maxA, coreMeanRgb: n ? [cr / n, cg / n, cb / n].map(v => Math.round(v)) : null, glError: g.getError() };
})()`;

function cdp(wsUrl) {
  const ws = new WebSocket(wsUrl);
  let id = 0; const pending = new Map();
  ws.onmessage = e => {
    const d = JSON.parse(e.data);
    if (d.id && pending.has(d.id)) {
      const p = pending.get(d.id); pending.delete(d.id);
      d.error ? p.rej(new Error(JSON.stringify(d.error))) : p.res(d.result);
    }
  };
  const ready = new Promise((res, rej) => { ws.onopen = res; ws.onerror = () => rej(new Error('ws error')); });
  const send = (method, params = {}) => new Promise((res, rej) => {
    const i = ++id; pending.set(i, { res, rej }); ws.send(JSON.stringify({ id: i, method, params }));
  });
  const ev = async expr => {
    const r = await send('Runtime.evaluate', { expression: expr, returnByValue: true, awaitPromise: true });
    if (r.exceptionDetails) throw new Error('eval: ' + JSON.stringify(r.exceptionDetails).slice(0, 400));
    return r.result.value;
  };
  return { ready, send, ev, close: () => ws.close() };
}

const pumpExpr = st => `(() => {
  const o = window.metatronOrb, st = ${JSON.stringify(st)};
  if (window.__pump) { clearInterval(window.__pump); window.__pump = null; }
  o.ingest({ topic: 'presence.state', payload: { state: 'idle' } });
  if (st === 'idle') return 'idle';
  if (st === 'listening') o.ingest({ topic: 'speech.user.started', payload: {} });
  if (st === 'thinking') o.ingest({ topic: 'assistant.thinking.started', payload: {} });
  if (st === 'speaking') o.ingest({ topic: 'tts.started', payload: {} });
  let k = 0;
  window.__pump = setInterval(() => {
    k += .08;
    if (st === 'listening') o.ingest({ topic: 'speech.user.level', payload: { level: .35 + .3 * Math.abs(Math.sin(k * 4.2)) } });
    if (st === 'speaking') o.ingest({ topic: 'tts.level', payload: { level: .35 + .35 * Math.abs(Math.sin(k * 5.1)) * Math.abs(Math.sin(k * 1.7)) } });
  }, 60);
  return st;
})()`;

// Trivial program (outputs 0) to measure fixed per-draw overhead (sync + IPC), subtracted from the orb.
const benchExpr = `(async () => {
  const g = window.__gl, c = window.__canvas, orig = g.getParameter(g.CURRENT_PROGRAM);
  const mk = (ty, s) => { const h = g.createShader(ty); g.shaderSource(h, s); g.compileShader(h); return h; };
  const vs = mk(g.VERTEX_SHADER, '#version 300 es\\nvoid main(){vec2 p=vec2((gl_VertexID<<1)&2,gl_VertexID&2);gl_Position=vec4(p*2.0-1.0,0.0,1.0);}');
  const fs2 = mk(g.FRAGMENT_SHADER, '#version 300 es\\nprecision highp float;out vec4 o;void main(){o=vec4(0.0);}');
  const trivial = g.createProgram(); g.attachShader(trivial, vs); g.attachShader(trivial, fs2); g.linkProgram(trivial);
  // gl.finish() does not block in Chrome; a 1-pixel readPixels forces the GPU to complete the draw.
  const one = new Uint8Array(4), sync = () => g.readPixels(0, 0, 1, 1, g.RGBA, g.UNSIGNED_BYTE, one);
  const time = (n) => { const t = []; for (let i = 0; i < n; i++) { const t0 = performance.now(); g.drawArrays(g.TRIANGLES, 0, 3); sync(); t.push(performance.now() - t0); } t.sort((a, b) => a - b); return { median: +t[n >> 1].toFixed(3), p95: +t[Math.floor(n * .95)].toFixed(3) }; };
  const out = { renderer: null, sizes: {} };
  const dbg = g.getExtension('WEBGL_debug_renderer_info'); out.renderer = dbg ? g.getParameter(dbg.UNMASKED_RENDERER_WEBGL) : g.getParameter(g.RENDERER);
  for (const sz of [259, 360]) {
    c.width = sz; c.height = sz; g.viewport(0, 0, sz, sz);
    g.useProgram(trivial); time(20); out.sizes[sz] = { overhead: time(120) };
    g.useProgram(orig); time(20); out.sizes[sz].orb = time(120);
    out.sizes[sz].glError = g.getError();
  }
  return out;
})()`;

const STARTED = Date.now();
(async () => {
  const profile = fs.mkdtempSync(path.join(os.tmpdir(), 'orb-prof-'));
  const edge = spawn(EDGE, ['--headless=new', `--remote-debugging-port=${PORT}`, `--user-data-dir=${profile}`,
    '--no-first-run', '--no-default-browser-check', '--disable-extensions', '--ignore-gpu-blocklist',
    '--use-angle=d3d11', ...(process.env.EXTRA_FLAGS ? process.env.EXTRA_FLAGS.split(' ') : []), 'about:blank'], { stdio: 'ignore' });
  const result = { uiDir, mode, edgePid: edge.pid, runs: [] };
  try {
    let targets = null;
    for (let i = 0; i < 60 && !targets; i++) {
      try { targets = (await (await fetch(`http://127.0.0.1:${PORT}/json/list`)).json()).filter(t => t.type === 'page'); } catch {}
      if (!targets) await sleep(500);
    }
    if (!targets || !targets.length) throw new Error('no CDP page target on port ' + PORT);
    const s = cdp(targets[0].webSocketDebuggerUrl); await s.ready;
    await s.send('Page.enable'); await s.send('Runtime.enable');
    await s.send('Emulation.setDeviceMetricsOverride', { width: SIZE, height: SIZE, deviceScaleFactor: 1, mobile: false });
    await s.send('Page.navigate', { url: pathToFileURL(path.join(work, 'orb.html')).href });
    for (let i = 0; i < 60; i++) {
      if (await s.ev(`typeof window.metatronOrb === 'object' && window.metatronOrb.pixelProbe ? 1 : 0`).catch(() => 0)) break;
      await sleep(250);
    }
    result.gl = await s.ev(`(() => { const c = document.getElementById('orb'); const g = c.getContext('webgl2');
      if (!g) return { webgl2: false };
      const d = g.getExtension('WEBGL_debug_renderer_info');
      return { webgl2: true, renderer: d ? g.getParameter(d.UNMASKED_RENDERER_WEBGL) : g.getParameter(g.RENDERER),
               buf: [c.width, c.height], cssPx: [innerWidth, innerHeight], dpr: devicePixelRatio, renderMode: window.metatronOrb.renderMode || '3d', glErrorAtStart: g.getError() }; })()`);
    if (mode === 'fallback') {
      // WebGL disabled: the 2D core must still paint (Presence must never be blank).
      await sleep(1500);
      result.fallback = await s.ev(`(() => { const p = window.metatronOrb.pixelProbe(); return { renderMode: window.metatronOrb.renderMode, probe: p, canvasHidden: document.getElementById('orb').hidden }; })()`);
      s.close(); return;
    }
    if (result.gl.renderMode !== '3d' && result.gl.renderMode !== undefined) throw new Error('fell back to 2D: ' + JSON.stringify(result.gl));

    if (mode === 'steady') {
      // Steady-state load for external GPU-counter sampling (PowerShell Get-Counter). No readbacks.
      await s.ev(pumpExpr(process.env.ORB_STATE || 'idle'));
      await sleep(Number(process.env.ORB_SECONDS || 25) * 1000);
      result.steady = { state: process.env.ORB_STATE || 'idle', seconds: Number(process.env.ORB_SECONDS || 25) };
    } else if (mode === 'bench') {
      result.bench = {};
      for (const st of STATES) {
        await s.ev(pumpExpr(st)); await sleep(2000);
        result.bench[st] = await s.ev(benchExpr);
      }
    } else if (mode !== 'fallback') {
      for (const [bname, bg] of Object.entries(BACKINGS)) {
        for (const st of STATES) {
          await s.ev(`document.body.style.background=${JSON.stringify(bg)}`);
          await s.ev(pumpExpr(st));
          await sleep(2200);
          const probe = await s.ev(`window.metatronOrb.pixelProbe()`);
          const m = await s.ev(measureExpr);
          const shot = await s.send('Page.captureScreenshot', { format: 'png', clip: { x: 0, y: 0, width: SIZE, height: SIZE, scale: 1 } });
          const file = path.join(outDir, `${bname}-${st}.png`);
          fs.writeFileSync(file, Buffer.from(shot.data, 'base64'));
          result.runs.push({ backing: bname, state: st, probe, measure: m, png: file });
          console.log(JSON.stringify({ backing: bname, state: st, probeLit: probe.lit, probeTotal: probe.total, probeErr: probe.error || null, ...m }));
        }
      }
    }
    s.close();
  } catch (e) {
    result.error = String(e && e.message || e);
    console.log('FAILED: ' + result.error);
  } finally {
    try { spawn('taskkill', ['/PID', String(edge.pid), '/T', '/F'], { stdio: 'ignore' }); } catch {}
    fs.writeFileSync(path.join(outDir, `result-${mode}.json`), JSON.stringify(result, null, 1));
    console.log(`done in ${((Date.now() - STARTED) / 1000).toFixed(1)}s -> ${outDir}`);
    setTimeout(() => process.exit(0), 300);
  }
})();
