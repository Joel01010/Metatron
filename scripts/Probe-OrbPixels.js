// Read the orb's own painted-pixel count over CDP. A screen capture cannot tell
// a drawn core from whatever sits behind a transparent window; this can.
// Usage: node Probe-OrbPixels.js <port>   -> {"mode","lit","total"}
const port = process.argv[2] || '9222';
const BASE = 'http://127.0.0.1:' + port;

function evaluate(wsUrl, expression) {
  return new Promise((resolve, reject) => {
    const ws = new WebSocket(wsUrl);
    const timer = setTimeout(() => { try { ws.close(); } catch {} reject(new Error('cdp timeout')); }, 15000);
    ws.onopen = () => ws.send(JSON.stringify({
      id: 1, method: 'Runtime.evaluate',
      params: { expression, returnByValue: true, awaitPromise: true },
    }));
    ws.onmessage = (m) => {
      const d = JSON.parse(m.data);
      if (d.id === 1) { clearTimeout(timer); try { ws.close(); } catch {} resolve(d.result); }
    };
    ws.onerror = () => { clearTimeout(timer); reject(new Error('cdp socket error')); };
  });
}

const EXPR = `(() => {
  const api = window.metatronOrb;
  if (!api || typeof api.pixelProbe !== 'function') return { mode: 'none', lit: 0, total: 0, error: 'renderer did not initialise' };
  return api.pixelProbe();
})()`;

(async () => {
  try {
    const ts = await (await fetch(BASE + '/json/list')).json();
    const orb = ts.find(t => String(t.url).includes('orb.html'));
    if (!orb || !orb.webSocketDebuggerUrl) {
      console.log(JSON.stringify({ mode: 'none', lit: 0, total: 0, error: 'orb target not found' }));
      process.exit(3);
    }
    const r = await evaluate(orb.webSocketDebuggerUrl, EXPR);
    const v = (r && r.result && r.result.value) || { mode: 'none', lit: 0, total: 0, error: 'no result' };
    console.log(JSON.stringify(v));
    process.exit(v.lit > 0 ? 0 : 2);
  } catch (e) {
    console.log(JSON.stringify({ mode: 'none', lit: 0, total: 0, error: String(e && e.message || e) }));
    process.exit(3);
  }
})();
