// WS transport probe: call daemon RPC channel mcp:handleExternalOAuthCallback
// through the adapter's WebSocket bridge, to verify which OAuth redirect base
// the daemon actually uses.  Usage: node ws_probe.mjs <port> <token> <url...>
import { createRequire } from 'node:module';
const BASE = process.env.WB_TEST_BASE || '/tmp/wb-callback-bridge';
const require = createRequire(process.env.WB_TEST_RUNTIME_PKG || `${BASE}/repo/app/runtime/package.json`);
const WebSocket = require('ws');

const [port, token, ...urls] = process.argv.slice(2);
const ws = new WebSocket(`ws://127.0.0.1:${port}/_wb/ws?token=${encodeURIComponent(token)}&mode=host`);
let seq = 0;
const pending = new Map();
const timeout = setTimeout(() => { console.error('TIMEOUT'); process.exit(2); }, 20000);

ws.on('open', () => {
  for (const url of urls) {
    const id = `probe-${++seq}`;
    pending.set(id, url);
    ws.send(JSON.stringify({ kind: 'message', json: { id, type: 'request', channel: 'mcp:handleExternalOAuthCallback', args: [{ url }] } }));
  }
});
ws.on('message', (data) => {
  let msg;
  try { msg = JSON.parse(String(data)); } catch { return; }
  const j = msg.json || msg;
  if (!j || j.type === 'response' && false) return;
  if (msg.kind === 'message' || msg.kind === 'message') {
    const frame = msg.json;
    if (frame && pending.has(frame.id)) {
      const url = pending.get(frame.id);
      pending.delete(frame.id);
      console.log(JSON.stringify({ url, type: frame.type, result: frame.result, error: frame.error }));
      if (pending.size === 0) { clearTimeout(timeout); ws.close(); }
    }
  } else if (msg.kind === 'hostResult' && pending.has(msg.id)) {
    const url = pending.get(msg.id);
    pending.delete(msg.id);
    console.log(JSON.stringify({ url, ok: msg.ok, result: msg.result, error: msg.error }));
    if (pending.size === 0) { clearTimeout(timeout); ws.close(); }
  } else if (msg.kind === 'open' || msg.kind === 'ready') {
    // ignore
  } else if (!msg.kind || msg.sessionId) {
    console.error('OTHER', JSON.stringify(msg).slice(0, 200));
  }
});
ws.on('error', (err) => { console.error('WS_ERROR', err.message); process.exit(1); });
ws.on('close', () => { if (pending.size > 0) { console.error('CLOSED_PENDING', pending.size); process.exit(1); } });
