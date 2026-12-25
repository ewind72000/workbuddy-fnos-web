// Line-oriented WS RPC client for the adapter's /_wb/ws host transport.
// Tailscale-base variant: connects to WB_TEST_HOST:<port> instead of 127.0.0.1
// (WB_TEST_HOST defaults to 100.64.0.1; override with WB_TEST_HOST).
// Usage: node ws_rpc_tailscale.mjs <port> <token>
// stdin : one JSON object per line: {"key":"...","channel":"mcp:list","args":[]}
// stdout: one JSON object per line: {"key":"...","ok":true,"result":...} or {"key":...,"ok":false,"error":...}
import { createRequire } from 'node:module';
const BASE = process.env.WB_TEST_BASE || '/tmp/wb-callback-bridge';
const require = createRequire(process.env.WB_TEST_RUNTIME_PKG || `${BASE}/repo/app/runtime/package.json`);
const WebSocket = require('ws');
import readline from 'node:readline';

const [port, token] = process.argv.slice(2);
const HOST = process.env.WB_TEST_HOST || '100.64.0.1';
const ws = new WebSocket(`ws://${HOST}:${port}/_wb/ws?token=${encodeURIComponent(token)}&mode=host`);
const pending = new Map();
const preOpen = [];
let seq = 0;
let opened = false;
let finished = false;

function emit(obj) {
  process.stdout.write(JSON.stringify(obj) + '\n');
}

function finish(code) {
  if (finished) return;
  finished = true;
  for (const [, p] of pending) emit({ key: p.key, ok: false, error: { code: 'CLOSED', message: 'ws closed' } });
  pending.clear();
  try { ws.close(); } catch {}
  process.exit(code ?? 0);
}

const timeout = setTimeout(() => {
  for (const [, p] of pending) emit({ key: p.key, ok: false, error: { code: 'TIMEOUT', message: 'rpc timeout' } });
  pending.clear();
  finish(2);
}, 120000);

function sendRequest(req) {
  const id = `rpc-${++seq}`;
  pending.set(id, { key: req.key ?? id });
  try {
    ws.send(JSON.stringify({
      kind: 'message',
      json: { id, type: 'request', channel: req.channel, args: Array.isArray(req.args) ? req.args : [] },
    }));
  } catch (err) {
    pending.delete(id);
    emit({ key: req.key ?? id, ok: false, error: { code: 'SEND_FAILED', message: String(err && err.message || err) } });
  }
}

ws.on('open', () => {
  opened = true;
  emit({ key: '__ws__', ok: true, result: 'open' });
  for (const req of preOpen.splice(0)) sendRequest(req);
});

ws.on('message', (data) => {
  let msg;
  try { msg = JSON.parse(String(data)); } catch { return; }
  const frame = msg.json;
  if (!frame) return;
  const p = pending.get(frame.id);
  if (!p) return;
  pending.delete(frame.id);
  let out;
  if (frame.type === 'response') out = { key: p.key, ok: true, result: frame.result };
  else if (frame.type === 'error') out = { key: p.key, ok: false, error: frame.error };
  else out = { key: p.key, ok: false, error: frame };
  emit(out);
});

ws.on('error', (err) => {
  emit({ key: '__ws__', ok: false, error: { code: 'WS_ERROR', message: err.message } });
  finish(1);
});

ws.on('close', () => {
  if (pending.size > 0) {
    for (const [, p] of pending) emit({ key: p.key, ok: false, error: { code: 'CLOSED', message: 'ws closed before response' } });
    pending.clear();
  }
  finish(0);
});

const rl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });
rl.on('line', (line) => {
  const text = line.trim();
  if (!text) return;
  let req;
  try { req = JSON.parse(text); } catch (err) {
    emit({ key: '__parse__', ok: false, error: { code: 'BAD_JSON', message: String(err) } });
    return;
  }
  if (!opened) preOpen.push(req);
  else sendRequest(req);
});
rl.on('close', () => {
  if (pending.size === 0 && preOpen.length === 0) {
    clearTimeout(timeout);
    finish(0);
  } else {
    // Responses will finish via pending tracking; add a final close after all responses.
    const iv = setInterval(() => {
      if (pending.size === 0) { clearInterval(iv); clearTimeout(timeout); finish(0); }
    }, 100);
    iv.unref?.();
  }
});
