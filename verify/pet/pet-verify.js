// Real-GPU/browser check of the Nova companion sprite over CDP (Microsoft Edge).
// Loads a COPY of <uiDir>, never edits it. Writes PNGs + result JSON into <outDir>.
// Usage: node pet-verify.js <uiDir> <outDir> [sprite|fallback]
//   sprite:   asset present -> expects html.sprite-ok, sprite visible, blob hidden; frames step over time.
//   fallback: asset removed from the COPY -> expects blob visible, sprite hidden, nothing blank.
'use strict';
const fs = require('fs'), path = require('path'), os = require('os');
const { spawn } = require('child_process');
const { pathToFileURL } = require('url');

const [uiDir, outDir, mode = 'sprite'] = process.argv.slice(2);
if (!uiDir || !outDir) { console.error('usage: pet-verify.js <uiDir> <outDir> [sprite|fallback]'); process.exit(2); }
const EDGE = process.env.EDGE_EXE || 'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe';
const PORT = Number(process.env.CDP_PORT || 9223);
const SIZE = 360;
const sleep = ms => new Promise(r => setTimeout(r, ms));

fs.mkdirSync(outDir, { recursive: true });
const work = path.join(outDir, 'page-' + mode);
fs.rmSync(work, { recursive: true, force: true });
fs.cpSync(uiDir, work, { recursive: true });
if (mode === 'fallback') fs.rmSync(path.join(work, 'assets', 'nova-sprite.webp'), { force: true });

const PETS = [
  { id: 'flin', name: 'Flin', form: 'flin', skin: 'spectral', primary: '#ff8f9c', secondary: '#ffc65c', size: 1, energy: .7, voice_reactivity: 1, task_reactivity: 1, behavior: 'perch', anchor: 'free', enabled: true },
  { id: 'wisp', name: 'Wisp', form: 'wisp', skin: 'lumen', primary: '#78d9ff', secondary: '#c8a7ff', size: 1, energy: .5, voice_reactivity: 1, task_reactivity: 1, behavior: 'perch', anchor: 'free', enabled: true },
];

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

// Read the first visible companion's sprite and blob state in one evaluate.
const readExpr = `(() => {
  const n = document.querySelector('.companion:not([hidden])');
  if (!n) return { none: true };
  const sp = n.querySelector('.pet-sprite'), body = n.querySelector('.pet-body');
  const cs = getComputedStyle(sp);
  return {
    spriteOk: document.documentElement.classList.contains('sprite-ok'),
    state: n.dataset.state, slow: n.hasAttribute('data-slow'), frozen: n.hasAttribute('data-frozen'),
    spriteDisplay: cs.display, bgPos: cs.backgroundPosition, bgSize: cs.backgroundSize, row: cs.getPropertyValue('--row').trim(),
    animDur: cs.animationDuration, bodyDisplay: getComputedStyle(body).display,
    visibleCount: [...document.querySelectorAll('.companion')].filter(x => !x.hidden).length,
    rect: (() => { const r = sp.getBoundingClientRect(); return [r.width, r.height].map(v => +v.toFixed(2)); })(),
  };
})()`;

const pump = (st) => `(() => {
  const o = window.metatronOrb;
  o.ingest({ topic: 'presence.state', payload: { state: 'idle' } });
  if (${JSON.stringify(st)} === 'listening') o.ingest({ topic: 'speech.user.started', payload: {} });
  if (${JSON.stringify(st)} === 'thinking') o.ingest({ topic: 'assistant.thinking.started', payload: {} });
  if (${JSON.stringify(st)} === 'speaking') o.ingest({ topic: 'tts.started', payload: {} });
  if (${JSON.stringify(st)} === 'error') o.ingest({ topic: 'presence.state', payload: { state: 'error' } });
  return '${st}';
})()`;

const custom = (reduce) => `(() => window.metatronOrb.ingest({ topic: 'presence.customization', payload: {
  enabled: true, mode: 'pet', desktop_pets: true, dashboard_pets: true, quality: 'balanced',
  accent: '#6366f1', gold: '#22d3ee', reduce_motion: ${reduce}, motion_style: 'balanced',
  companions: { enabled: true, performance_policy: 'adaptive', reaction_gain: 1, pointer_interaction: true, pets: ${JSON.stringify(PETS)} } } }))()`;

const STARTED = Date.now();
(async () => {
  const profile = fs.mkdtempSync(path.join(os.tmpdir(), 'pet-prof-'));
  const edge = spawn(EDGE, ['--headless=new', `--remote-debugging-port=${PORT}`, `--user-data-dir=${profile}`,
    '--no-first-run', '--no-default-browser-check', '--disable-extensions', '--ignore-gpu-blocklist',
    '--use-angle=d3d11', 'about:blank'], { stdio: 'ignore' });
  const result = { uiDir, mode, runs: [], frames: [] };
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
      if (await s.ev(`typeof window.metatronOrb === 'object' ? 1 : 0`).catch(() => 0)) break;
      await sleep(250);
    }
    await s.ev(`document.body.style.background = '#0b1120'`);
    await s.ev(custom(false));
    await sleep(1500); // sprite probe decode time

    const states = ['idle', 'listening', 'thinking', 'speaking', 'error'];
    for (const st of states) {
      await s.ev(pump(st));
      await sleep(400);
      const shot = await s.send('Page.captureScreenshot', { format: 'png', clip: { x: 0, y: 0, width: SIZE, height: SIZE, scale: 1 } });
      const file = path.join(outDir, `${mode}-${st}.png`);
      fs.writeFileSync(file, Buffer.from(shot.data, 'base64'));
      const r = await s.ev(readExpr);
      result.runs.push({ state: st, png: file, read: r });
      console.log(JSON.stringify({ state: st, ...r }));
    }

    // Frame stepping: sample background-position and capture PNGs at fixed wall-clock offsets (idle + speaking).
    for (const st of ['idle', 'speaking']) {
      await s.ev(pump(st));
      await sleep(200);
      for (let k = 0; k < 6; k++) {
        const r = await s.ev(readExpr);
        const shot = await s.send('Page.captureScreenshot', { format: 'png', clip: { x: 0, y: 0, width: SIZE, height: SIZE, scale: 1 } });
        const file = path.join(outDir, `${mode}-frames-${st}-${k}.png`);
        fs.writeFileSync(file, Buffer.from(shot.data, 'base64'));
        result.frames.push({ state: st, k, t: k * 180, bgPos: r.bgPos, png: file });
        await sleep(180);
      }
    }

    // Reduce motion: sprite must freeze (bgPos constant over 1.5 s).
    await s.ev(custom(true)); await s.ev(pump('idle')); await sleep(300);
    const fz = []; for (let k = 0; k < 5; k++) { fz.push((await s.ev(readExpr)).bgPos); await sleep(300); }
    result.reduceMotion = { samples: fz, frozen: fz.every(v => v === fz[0]), last: await s.ev(readExpr) };
    await s.ev(custom(false));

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
