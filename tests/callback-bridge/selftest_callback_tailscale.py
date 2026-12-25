#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""End-to-end self-test — Tailscale-base variant (2026-12-24).

Same checks as test/selftest_callback.py (346), but the OAuth redirect base is
http://<WB_TEST_HOST>:28473/_wb (WB_TEST_HOST defaults to the CGNAT
documentation example 100.64.0.1; override with WB_TEST_HOST) and every
adapter HTTP request goes to <WB_TEST_HOST>:28473.  The mock OAuth provider stays on
127.0.0.1:28475.  Scratch profile: evidence/selftest-run-tailscale-base.

Runs entirely in a scratch profile under evidence/selftest-run-tailscale-base:
  - patched adapter (repo/app/adapter/server.mjs) + patched runtime (repo/app/runtime)
  - local mock OAuth 2.1 MCP server (test/mock_oauth_mcp.py)
  - fake signed-in session + self-contained at-rest key material (test/make_fake_session.mjs)
  - WebSocket RPC client (test/ws_rpc.mjs)

Writes evidence/selftest-report-tailscale-base.txt,
evidence/selftest-requests-tailscale-base.jsonl,
evidence/selftest-summary-tailscale-base.json and copies mock events to
evidence/selftest-mock-events-tailscale-base.jsonl (never touches the
127.0.0.1 run's evidence files).  Secrets (OAuth code/state, token) are
redacted from every evidence file.
"""
import hashlib
import http.client
import json
import os
import pathlib
import queue
import re
import secrets
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.parse

BASE = pathlib.Path(os.environ.get('WB_TEST_BASE', '/tmp/wb-callback-bridge'))
REPO = BASE / 'repo'
EVID = BASE / 'evidence'
OUT = EVID / 'selftest-run-tailscale-base'
MOCK_PORT = 28475
PORT = 28473
BASE_HOST = os.environ.get('WB_TEST_HOST', '100.64.0.1')
TOKEN = 'TestToken0123456789abcdef0123'
OAUTH_BASE = f'http://{BASE_HOST}:{PORT}/_wb'
SERVER_ID = 'custom-mcp:mock-oauth'
SERVER_RAW = 'custom-mcp%3Amock-oauth'
CALLBACK_PATH = f'/_wb/{SERVER_RAW}/oauth/callback'
EXPECTED_REDIRECT = f'http://{BASE_HOST}:{PORT}/_wb/{SERVER_RAW}/oauth/callback'

if OUT.exists():
    print('refusing to overwrite existing scratch dir:', OUT)
    sys.exit(3)
for d in ['data/.workbuddy', 'home', 'workspace', 'logs']:
    (OUT / d).mkdir(parents=True, exist_ok=True)

# ---------------------------------------------------------------------------
# Secret vault + redaction (every evidence line goes through redact())
# ---------------------------------------------------------------------------
SECRETS = {}


def add_secret(kind, value):
    if value and len(value) >= 8 and value not in SECRETS:
        SECRETS[value] = kind


add_secret('token', TOKEN)


def redact(text):
    out = str(text)
    for s in sorted(SECRETS, key=len, reverse=True):
        if s in out:
            out = out.replace(s, f'<{SECRETS[s]}:redacted>')
    out = re.sub(r'([?&](?:state|code|access_token|refresh_token|id_token)=)[^&\s\'"<>]+', r'\1<redacted>', out, flags=re.I)
    return out


# ---------------------------------------------------------------------------
# Result collectors
# ---------------------------------------------------------------------------
RESULTS = []   # (kind, name, ok, detail) kind: 'section' | 'check'
REQ_LOG = []


def section(title):
    RESULTS.append(('section', title, True, ''))
    print(f'\n== {title} ==')


def check(name, ok, detail=''):
    ok = bool(ok)
    detail = redact(detail) if detail else ''
    RESULTS.append(('check', name, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f' — {detail}' if detail else ''))
    return ok


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------
class Resp:
    def __init__(self, status, headers, body, ms, label):
        self.status = status
        self.h = headers
        self.body = body
        self.ms = ms
        self.label = label

    @property
    def text(self):
        return self.body.decode('utf-8', 'replace')


def http_req(method, path, headers=None, body=None, port=PORT, timeout=45, label=''):
    t0 = time.time()
    # Tailscale-base variant: adapter requests go to BASE_HOST:PORT; the mock
    # OAuth provider stays on 127.0.0.1:MOCK_PORT.
    host = BASE_HOST if port == PORT else '127.0.0.1'
    conn = http.client.HTTPConnection(host, port, timeout=timeout)
    h = {'Host': f'{host}:{port}'}
    if headers:
        h.update(headers)
    if isinstance(body, str):
        body = body.encode('utf-8')
    try:
        conn.request(method, path, body=body, headers=h)
        r = conn.getresponse()
        data = r.read()
        hd = {k.lower(): v for k, v in r.getheaders()}
        status = r.status
    finally:
        conn.close()
    ms = int((time.time() - t0) * 1000)
    keep = {}
    for k in ('content-type', 'cache-control', 'pragma', 'referrer-policy',
              'x-content-type-options', 'x-frame-options', 'content-security-policy',
              'allow'):
        if k in hd:
            keep[k] = hd[k]
    keep['has_location'] = 'location' in hd
    keep['has_set_cookie'] = 'set-cookie' in hd
    if port == PORT:
        REQ_LOG.append({
            'seq': len(REQ_LOG) + 1,
            'label': label,
            'method': method,
            'path': redact(path if len(path) <= 400 else path[:200] + f'...<len={len(path)}>'),
            'status': status,
            'ms': ms,
            'headers': keep,
            'body_len': len(data),
            'body_sha256_12': hashlib.sha256(data).hexdigest()[:12],
        })
    return Resp(status, hd, data, ms, label)


def raw_http(payload: bytes, timeout=6):
    s = socket.create_connection((BASE_HOST, PORT), timeout=timeout)
    try:
        s.sendall(payload)
        s.settimeout(3)
        data = b''
        while b'\r\n' not in data:
            chunk = s.recv(4096)
            if not chunk:
                break
            data += chunk
        return data.split(b'\r\n', 1)[0].decode('latin1', 'replace')
    finally:
        s.close()


# ---------------------------------------------------------------------------
# Assertion helpers
# ---------------------------------------------------------------------------
def check_page_headers(label, r, form_action='none', allow_set_cookie=False):
    h = r.h
    check(f'{label}: Content-Type text/html; charset=utf-8',
          h.get('content-type', '').lower() == 'text/html; charset=utf-8', h.get('content-type', ''))
    cc = h.get('cache-control', '')
    check(f'{label}: Cache-Control no-store/no-cache/must-revalidate/max-age=0',
          all(x in cc for x in ('no-store', 'no-cache', 'must-revalidate', 'max-age=0')), cc)
    check(f'{label}: Pragma no-cache', h.get('pragma', '') == 'no-cache', h.get('pragma', ''))
    check(f'{label}: Referrer-Policy no-referrer',
          h.get('referrer-policy', '') == 'no-referrer', h.get('referrer-policy', ''))
    check(f'{label}: X-Content-Type-Options nosniff',
          h.get('x-content-type-options', '') == 'nosniff', h.get('x-content-type-options', ''))
    check(f'{label}: X-Frame-Options DENY',
          h.get('x-frame-options', '') == 'DENY', h.get('x-frame-options', ''))
    csp = h.get('content-security-policy', '')
    ok_csp = ("default-src 'none'" in csp and "frame-ancestors 'none'" in csp
              and f"form-action '{form_action}'" in csp and "base-uri 'none'" in csp)
    check(f'{label}: CSP default-src none / base-uri none / form-action {form_action} / frame-ancestors none',
          ok_csp, csp)
    check(f'{label}: no Location header (no redirect)', 'location' not in h, redact(h.get('location', '<absent>')))
    if allow_set_cookie:
        sc = h.get('set-cookie', '')
        check(f'{label}: Set-Cookie workbuddy_token HttpOnly SameSite=Lax',
              'workbuddy_token=' in sc and 'HttpOnly' in sc and 'SameSite=Lax' in sc,
              'present' if sc else 'missing')
    else:
        check(f'{label}: no Set-Cookie header', 'set-cookie' not in h)


def check_no_leak(label, r, extra=()):
    text = r.text
    hits = []
    for s, kind in SECRETS.items():
        if s in text:
            hits.append(f'{kind}(len={len(s)})')
    for s in extra:
        if s and s in text:
            hits.append(f'extra(len={len(s)})')
    if 'mockcode-' in text:
        hits.append('mockcode-pattern')
    check(f'{label}: response body reflects no code/state/secret', not hits, ','.join(hits))


def check_no_echo(label, r, values):
    text = r.text
    hits = [v[:24] for v in values if v and v in text]
    check(f'{label}: response body does not echo input/secrets', not hits, f'hits={len(hits)}')


# ---------------------------------------------------------------------------
# RPC over WebSocket
# ---------------------------------------------------------------------------
class Rpc:
    def __init__(self):
        self.ws = subprocess.Popen(
            ['node', str(BASE / 'test/ws_rpc_tailscale.mjs'), str(PORT), TOKEN],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, bufsize=1)
        self.q = queue.Queue()
        self.unsolicited = []
        self.n = 0
        threading.Thread(target=self._reader, daemon=True).start()

    def _reader(self):
        for line in self.ws.stdout:
            self.q.put(line.rstrip('\n'))

    def call(self, channel, args, timeout=40):
        self.n += 1
        key = f'c{self.n}'
        self.ws.stdin.write(json.dumps({'key': key, 'channel': channel, 'args': args}) + '\n')
        self.ws.stdin.flush()
        end = time.time() + timeout
        while time.time() < end:
            try:
                line = self.q.get(timeout=max(0.1, end - time.time()))
            except queue.Empty:
                break
            try:
                obj = json.loads(line)
            except Exception:
                self.unsolicited.append(line[:300])
                continue
            if obj.get('key') == key:
                return obj
            self.unsolicited.append(line[:300])
        return {'key': key, 'ok': False, 'error': 'timeout'}

    def close(self):
        try:
            self.ws.stdin.close()
            self.ws.wait(timeout=5)
        except Exception:
            self.ws.kill()


# ---------------------------------------------------------------------------
# Mock OAuth helpers
# ---------------------------------------------------------------------------
def mock_events():
    p = OUT / 'mock-requests.jsonl'
    if not p.exists():
        return []
    out = []
    for line in p.read_text(encoding='utf-8', errors='replace').splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except Exception:
            pass
    return out


def count_events(kind, **cond):
    n = 0
    for e in mock_events():
        if e.get('kind') != kind:
            continue
        if all(e.get(k) == v for k, v in cond.items()):
            n += 1
    return n


def begin_flow(label):
    res = rpc.call('mcp:beginAuthorization', [{'id': SERVER_ID}], timeout=50)
    result = res.get('result') if isinstance(res, dict) else None
    if not res.get('ok') or not isinstance(result, dict) or not result.get('authorizeUrl'):
        raise RuntimeError(f'{label}: mcp:beginAuthorization failed: {redact(json.dumps(res, ensure_ascii=False))[:400]}')
    auth_url = result['authorizeUrl']
    u = urllib.parse.urlsplit(auth_url)
    q = urllib.parse.parse_qs(u.query)
    state = (q.get('state') or [''])[0]
    add_secret('state', state)
    redir = (q.get('redirect_uri') or [''])[0]
    check(f'{label}: authorizeUrl points to mock /authorize',
          f'{u.scheme}://{u.netloc}' == f'http://127.0.0.1:{MOCK_PORT}' and u.path == '/authorize',
          f'{u.scheme}://{u.netloc}{u.path}')
    check(f'{label}: PKCE S256 + state + client_id present',
          (q.get('code_challenge_method') or [''])[0] == 'S256'
          and len((q.get('code_challenge') or [''])[0]) >= 40
          and len(state) >= 32
          and bool((q.get('client_id') or [''])[0]),
          f'stateLen={len(state)} challengeLen={len((q.get("code_challenge") or [""])[0])}')
    check(f'{label}: redirect_uri = adapter callback URL',
          redir == EXPECTED_REDIRECT, redir)
    check(f'{label}: authorizationId returned', bool(result.get('authorizationId')),
          f'len={len(str(result.get("authorizationId") or ""))}')
    return auth_url, state, result.get('authorizationId')


def simulate_authorize(label, auth_url):
    u = urllib.parse.urlsplit(auth_url)
    r = http_req('GET', u.path + '?' + u.query, port=MOCK_PORT, label=label + ':mock-authorize')
    check(f'{label}: mock /authorize returns 302', r.status == 302, f'status={r.status}')
    loc = r.h.get('location', '')
    prefix = EXPECTED_REDIRECT + '?'
    check(f'{label}: 302 Location targets adapter callback',
          loc.startswith(prefix), redact(loc[:160]))
    lu = urllib.parse.urlsplit(loc)
    q = urllib.parse.parse_qs(lu.query)
    code = (q.get('code') or [''])[0]
    state = (q.get('state') or [''])[0]
    add_secret('code', code)
    check(f'{label}: Location carries mock code + state',
          code.startswith('mockcode-') and len(state) >= 32,
          f'codeLen={len(code)} stateLen={len(state)}')
    path_q = lu.path + '?' + lu.query
    return loc, path_q, code, state


def mcp_item():
    res = rpc.call('mcp:list', [])
    arr = res.get('result') if isinstance(res, dict) else None
    if not isinstance(arr, list):
        return None
    return next((x for x in arr if isinstance(x, dict) and x.get('id') == SERVER_ID), None)


def item_summary(item):
    if not isinstance(item, dict):
        return 'item=None'
    keys = ('id', 'authMode', 'trusted', 'enabled', 'blockedReason', 'state', 'hasCredentials', 'error')
    return redact(json.dumps({k: item.get(k) for k in keys if k in item}, ensure_ascii=False))


rpc = None


# ---------------------------------------------------------------------------
# Test body
# ---------------------------------------------------------------------------
def run_tests():
    global rpc

    section('A. token-free routing boundary (before any OAuth flow)')
    r = http_req('GET', '/_wb/health', label='health')
    check('A1 GET /_wb/health without token -> 200 ready', r.status == 200 and '"ready":true' in r.text, f'status={r.status} body={r.text[:80]}')
    r = http_req('GET', '/', label='root-no-token')
    check('A2 GET / without token -> 401', r.status == 401 and 'unauthorized' in r.text, f'status={r.status}')
    r = http_req('GET', '/_wb/shim.js', label='shim-no-token')
    check('A3 GET /_wb/shim.js without token -> 401', r.status == 401, f'status={r.status}')
    r = http_req('GET', '/_wb/mcp-callback', label='manual-get-no-token')
    check('A4 GET /_wb/mcp-callback without token -> 401', r.status == 401, f'status={r.status}')
    r = http_req('POST', '/_wb/mcp-callback', body='url=x',
                 headers={'Content-Type': 'application/x-www-form-urlencoded'}, label='manual-post-no-token')
    check('A5 POST /_wb/mcp-callback without token -> 401', r.status == 401, f'status={r.status}')
    r = http_req('GET', '/_wb/ws', label='ws-plain-no-token')
    check('A6 GET /_wb/ws without token -> 401', r.status == 401, f'status={r.status}')
    line = raw_http(
        f'GET /_wb/ws HTTP/1.1\r\nHost: {BASE_HOST}:{PORT}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n'
        f'Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\nSec-WebSocket-Version: 13\r\n\r\n'.encode())
    check('A7 WS upgrade /_wb/ws without token -> 401', line.startswith('HTTP/1.1 401'), line)

    r = http_req('GET', f'/?token={TOKEN}', label='root-token-query')
    check('A8 GET /?token=... -> 200 index with shim', r.status == 200 and '/_wb/shim.js' in r.text, f'status={r.status}')
    r = http_req('GET', '/', headers={'Cookie': f'workbuddy_token={TOKEN}'}, label='root-cookie')
    check('A9 GET / with cookie -> 200', r.status == 200, f'status={r.status}')
    r = http_req('GET', f'/_wb/shim.js?token={TOKEN}', label='shim-token')
    check('A10 GET /_wb/shim.js?token=... -> 200 javascript',
          r.status == 200 and 'javascript' in r.h.get('content-type', '').lower(),
          f'status={r.status} ct={r.h.get("content-type","")}')
    r = http_req('GET', '/?token=WrongToken_000000000000000000', label='root-wrong-token')
    check('A11 GET / with wrong token -> 401', r.status == 401, f'status={r.status}')

    section('B. MCP list / trust approve')
    res = rpc.call('mcp:list', [])
    items = res.get('result') if isinstance(res, dict) else None
    item = None
    if isinstance(items, list):
        item = next((x for x in items if isinstance(x, dict) and x.get('id') == SERVER_ID), None)
    check('B1 mcp:list shows custom-mcp:mock-oauth', item is not None,
          f'items={(len(items) if isinstance(items, list) else "n/a")}')
    if item is None:
        raise RuntimeError('mock-oauth server not listed by daemon')
    check('B2 initial: authMode=oauth, trusted=false, hasCredentials=false',
          item.get('authMode') == 'oauth' and item.get('trusted') is False and item.get('hasCredentials') is False,
          item_summary(item))
    res = rpc.call('mcp:approve', [{'id': item['id'], 'configHash': item.get('configHash')}])
    ok_approve = res.get('ok') is True and ((res.get('result') or {}).get('ok') is True if isinstance(res.get('result'), dict) else res.get('ok') is True)
    check('B3 mcp:approve -> ok', ok_approve, redact(json.dumps(res, ensure_ascii=False))[:200])
    item = mcp_item()
    check('B4 after approve: trusted=true', bool(item and item.get('trusted') is True), item_summary(item))

    section('C. success flow: begin -> authorize 302 -> callback 200 -> token stored -> Bearer used')
    auth1, state1, aid1 = begin_flow('C-flow1')
    loc1, pq1, code1, st1 = simulate_authorize('C-flow1', auth1)
    check('C1 state in redirect equals state from authorizeUrl', st1 == state1, f'stateLen={len(st1)}')
    r = http_req('GET', pq1, label='C-flow1-callback')
    check('C2 GET callback (no token/cookie) -> 200 success page',
          r.status == 200 and '授权成功' in r.text and 'class="card ok"' in r.text, f'status={r.status}')
    check_page_headers('C2-callback', r)
    check_no_leak('C2-callback', r, [code1, state1])
    check('C3 success page is static (no script / no redirect meta)',
          '<script' not in r.text and 'http-equiv="refresh"' not in r.text)

    item_after = None
    for _ in range(20):
        item_after = mcp_item()
        if item_after and item_after.get('hasCredentials') is True:
            break
        time.sleep(0.5)
    check('C4 mcp:list after callback: hasCredentials=true',
          bool(item_after and item_after.get('hasCredentials') is True), item_summary(item_after))
    tok_ok = count_events('token', result='ok')
    check('C5 mock /token exchange succeeded (authorization_code + PKCE)', tok_ok >= 1, f'token_ok={tok_ok}')

    # Give the daemon's onAuthorizationCompleted reconnect a chance; then force connect if needed.
    for _ in range(16):
        if count_events('mcp_authorized') >= 1:
            break
        time.sleep(0.5)
    if count_events('mcp_authorized') == 0:
        cr = rpc.call('mcp:connect', [{'id': SERVER_ID, 'interactive': False}], timeout=80)
        check('C6 mcp:connect call completed without error', cr.get('ok') is True,
              redact(json.dumps(cr, ensure_ascii=False))[:300])
        for _ in range(20):
            if count_events('mcp_authorized') >= 1:
                break
            time.sleep(0.5)
    else:
        check('C6 daemon auto-reconnected after OAuth completion (no explicit mcp:connect needed)', True,
              f'mcp_authorized={count_events("mcp_authorized")}')
    auth_events = count_events('mcp_authorized')
    check('C7 daemon called mock /mcp with stored Bearer token (mcp_authorized)', auth_events >= 1,
          f'mcp_authorized={auth_events}')
    check('C8 mock saw no bearer-less request after authorization for initialize',
          any(e.get('kind') == 'mcp_authorized' and e.get('rpcMethod') == 'initialize' for e in mock_events()),
          'initialize=' + str(sum(1 for e in mock_events() if e.get('kind') == 'mcp_authorized' and e.get('rpcMethod') == 'initialize')))

    section('D. replay of a consumed callback URL is rejected')
    r = http_req('GET', pq1, label='D-replay')
    check('D1 replay same callback URL -> 400 failure page (no second success)',
          r.status == 400 and '授权未完成' in r.text and '授权成功' not in r.text,
          f'status={r.status} bad_state={"授权状态校验失败" in r.text} no_pending={"没有找到进行中的授权" in r.text}')
    check_page_headers('D1-replay', r)
    check_no_leak('D1-replay', r, [code1, state1])

    section('E. state / error / code validation (all via token-free callback GET)')
    wrong_state = 'WRONGSTATE_' + secrets.token_hex(8)
    add_secret('state', wrong_state)
    dummy_code = 'dummycode_' + secrets.token_hex(8)
    add_secret('code', dummy_code)

    auth2, state2, _ = begin_flow('E-flow2')
    r = http_req('GET', f'{CALLBACK_PATH}?state={wrong_state}&code={dummy_code}', label='E-bad-state')
    check('E1 wrong state -> 400 bad_state page', r.status == 400 and '授权未完成' in r.text and '授权状态校验失败' in r.text,
          f'status={r.status}')
    check_page_headers('E1-bad-state', r)
    check_no_leak('E1-bad-state', r, [wrong_state, dummy_code])
    check_no_echo('E1-bad-state', r, [wrong_state, dummy_code])

    auth3, state3, _ = begin_flow('E-flow3')
    r = http_req('GET', f'{CALLBACK_PATH}?error=access_denied&state={state3}', label='E-denied')
    check('E2 error=access_denied -> 400 denied page', r.status == 400 and '授权已被取消或拒绝' in r.text,
          f'status={r.status}')
    check_page_headers('E2-denied', r)
    check_no_leak('E2-denied', r, [state3])

    auth4, state4, _ = begin_flow('E-flow4')
    r = http_req('GET', f'{CALLBACK_PATH}?state={state4}', label='E-missing-code')
    check('E3 missing code -> 400 missing_code page', r.status == 400 and '回调缺少授权码' in r.text,
          f'status={r.status}')
    check_page_headers('E3-missing-code', r)
    check_no_leak('E3-missing-code', r, [state4])

    r = http_req('GET', f'{CALLBACK_PATH}?code={dummy_code}', label='E-missing-state')
    check('E4 missing state -> 400 bad_state page', r.status == 400 and '授权状态校验失败' in r.text,
          f'status={r.status}')
    check_no_leak('E4-missing-state', r, [dummy_code])

    r = http_req('GET', f'/_wb/custom-mcp%3Anever-made-up/oauth/callback?state=stale12345&code={dummy_code}',
                 label='E-no-pending')
    check('E5 unknown custom server id -> 400 no_pending page',
          r.status == 400 and '授权未完成' in r.text and '没有找到进行中的授权' in r.text, f'status={r.status}')
    check_page_headers('E5-no-pending', r)
    check_no_leak('E5-no-pending', r, [dummy_code])

    r = http_req('GET', f'/_wb/connector:tencent-docs-oa/oauth/callback?state=stale12345&code={dummy_code}',
                 label='E-colon-raw-id')
    check('E6 raw-colon id (connector:tencent-docs-oa, vd rule) -> 400 failure page (no success)',
          r.status == 400 and '授权未完成' in r.text and '授权成功' not in r.text,
          f'status={r.status} no_pending={"没有找到进行中的授权" in r.text} bad_state={"授权状态校验失败" in r.text}')
    check_page_headers('E6-colon-raw-id', r)
    check_no_leak('E6-colon-raw-id', r, [dummy_code])

    section('F. path whitelist / traversal / method / size limits')
    path_cases = [
        ('F1 dot-segment traversal', '/_wb/../x/oauth/callback?state=a&code=b', {401}),
        ('F2 nested path', '/_wb/a/b/oauth/callback?state=a&code=b', {404}),
        ('F3 suffix after callback', f'{CALLBACK_PATH}/extra?state=a&code=b', {404}),
        ('F4 encoded slash id', '/_wb/%2f/oauth/callback?state=a&code=b', {404}),
        ('F5 slash inside id', '/_wb/a%2fb/oauth/callback?state=a&code=b', {404}),
        ('F6 backslash inside id', '/_wb/a%5cb/oauth/callback?state=a&code=b', {404}),
        ('F7 NUL inside id', '/_wb/a%00b/oauth/callback?state=a&code=b', {404}),
        ('F8 malformed percent-encoding', '/_wb/%E0%A4%A/oauth/callback?state=a&code=b', {404}),
        ('F9 overlong id (260 chars)', '/_wb/' + 'a' * 260 + '/oauth/callback?state=a&code=b', {404}),
        ('F10 no id segment', '/_wb/oauth/callback?state=a&code=b', {404}),
        ('F11 encoded dotdot in path', '/_wb/%2e%2e/oauth/callback?state=a&code=b', {401, 404}),
        ('F12 single dot id', '/_wb/%2e/oauth/callback?state=a&code=b', {401, 404}),
        ('F13 uppercase path', '/_wb/X/OAUTH/CALLBACK?state=a&code=b', {401}),
        ('F14 callback outside _wb prefix', '/oauth/callback?state=a&code=b', {401}),
        ('F15 other _wb path', '/_wb/foo', {401}),
        ('F16 _wb path containing callback substring but not shape', '/_wb/health/oauth/callback-extra?state=a&code=b', {404}),
    ]
    for name, path, allowed in path_cases:
        r = http_req('GET', path, label=name)
        ok = r.status in allowed and '授权成功' not in r.text
        check(f'{name}: status in {sorted(allowed)}, not a success page', ok, f'status={r.status}')
        if r.status == 404:
            check(f'{name}: 404 is safe HTML page', '回调地址无效' in r.text, f'len={len(r.text)}')

    r = http_req('POST', CALLBACK_PATH + '?state=a&code=b', body='x', label='F17-post-callback')
    check('F17 POST on callback path -> 405 with Allow: GET',
          r.status == 405 and r.h.get('allow') == 'GET' and '请求方法不允许' in r.text,
          f'status={r.status} allow={r.h.get("allow")}')
    check_page_headers('F17-post-callback', r)
    r = http_req('PUT', CALLBACK_PATH + '?state=a&code=b', body='x', label='F18-put-callback')
    check('F18 PUT on callback path -> 405 with Allow: GET', r.status == 405 and r.h.get('allow') == 'GET', f'status={r.status}')
    r = http_req('HEAD', CALLBACK_PATH + '?state=a&code=b', label='F19-head-callback')
    check('F19 HEAD on callback path -> 405 with Allow: GET', r.status == 405 and r.h.get('allow') == 'GET', f'status={r.status}')
    r = http_req('DELETE', CALLBACK_PATH + '?state=a&code=b', label='F20-delete-callback')
    check('F20 DELETE on callback path -> 405 with Allow: GET', r.status == 405 and r.h.get('allow') == 'GET', f'status={r.status}')

    long_path = f'{CALLBACK_PATH}?state=abc&pad=' + 'a' * 8300
    r = http_req('GET', long_path, label='F21-oversize-url')
    check('F21 oversized URL (>8192) -> 414 page', r.status == 414 and '回调地址过长' in r.text, f'status={r.status}')
    check_page_headers('F21-oversize-url', r)
    check_no_leak('F21-oversize-url', r)

    section('G. manual paste fallback page (/_wb/mcp-callback)')
    r = http_req('GET', f'/_wb/mcp-callback?token={TOKEN}', label='G-manual-get')
    check('G1 GET manual page with token -> 200 form',
          r.status == 200 and '<form method="post" action="/_wb/mcp-callback"' in r.text
          and 'name="url"' in r.text and '<textarea' in r.text,
          f'status={r.status}')
    check_page_headers('G1-manual-get', r, form_action='self', allow_set_cookie=True)
    check('G1b manual page is static (no script)', '<script' not in r.text)
    r = http_req('GET', '/_wb/mcp-callback', headers={'Cookie': f'workbuddy_token={TOKEN}'}, label='G-manual-get-cookie')
    check('G2 GET manual page with cookie -> 200', r.status == 200 and '<form' in r.text, f'status={r.status}')

    def manual_post(body, ctype='application/x-www-form-urlencoded', use_cookie=False, label='G-manual-post', timeout=45):
        headers = {'Content-Type': ctype}
        if use_cookie:
            headers['Cookie'] = f'workbuddy_token={TOKEN}'
            path = '/_wb/mcp-callback'
        else:
            path = f'/_wb/mcp-callback?token={TOKEN}'
        return http_req('POST', path, headers=headers, body=body, timeout=timeout, label=label)

    invalid_marker = 'not_a_url_MARKER_12345'
    r = manual_post('url=' + urllib.parse.quote_plus(invalid_marker), label='G3-invalid')
    check('G3 POST invalid URL -> 400 form page with error',
          r.status == 400 and '不是有效的 MCP 授权回调地址' in r.text, f'status={r.status}')
    check_page_headers('G3-invalid', r, form_action='self')
    check_no_echo('G3-invalid', r, [invalid_marker])

    for label, pasted, marker in [
        ('G4-js-scheme', 'javascript:alert(1)', 'javascript:alert(1)'),
        ('G5-file-scheme', 'file:///etc/passwd', 'file:///etc/passwd'),
        ('G6-credentials-url', f'http://user:pass@127.0.0.1:{PORT}/_wb/x/oauth/callback?state=a', 'user:pass'),
        ('G7-traversal-url', f'http://127.0.0.1:{PORT}/_wb/../x/oauth/callback?state=a&code=b', 'state=a'),
        ('G8-wrong-path-url', 'https://example.invalid/oauth/callback?state=a', 'example.invalid'),
    ]:
        r = manual_post('url=' + urllib.parse.quote_plus(pasted), label=label)
        check(f'{label}: invalid pasted URL -> 400 invalid-URL page, no echo',
              r.status == 400 and '不是有效的 MCP 授权回调地址' in r.text and marker not in r.text,
              f'status={r.status}')
        check_page_headers(label, r, form_action='self')

    # Loopback-fallback paste (provider rejected the http deep-link redirect_uri;
    # daemon redid DCR with http://127.0.0.1:<random>/oauth/callback). The manual
    # page must forward this exact URL shape to 127.0.0.1:<port> (no other host).
    import http.server as _hs
    loop_hits = []

    class _LoopbackCb(_hs.BaseHTTPRequestHandler):
        def do_GET(self):
            host_ok = self.headers.get('Host') == f'127.0.0.1:{loop_srv.server_port}'
            loop_hits.append((host_ok, self.path.startswith('/oauth/callback?')))
            ok = host_ok and self.path.startswith('/oauth/callback?') and 'state=okstate' in self.path
            self.send_response(200 if ok else 400)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.end_headers()
            self.wfile.write(('授权完成' if ok else '授权失败').encode('utf-8'))

        def log_message(self, *a):
            pass

    loop_srv = _hs.ThreadingHTTPServer(('127.0.0.1', 0), _LoopbackCb)
    threading.Thread(target=loop_srv.serve_forever, daemon=True).start()
    try:
        fake_code = 'LOOPBACK_DUMMY_CODE_98765'
        lb_ok = f'http://127.0.0.1:{loop_srv.server_port}/oauth/callback?state=okstate&code={fake_code}'
        r = manual_post('url=' + urllib.parse.quote_plus(lb_ok), label='G15-loopback-paste-ok')
        check('G15 loopback callback paste -> 200 success page (Host/path forwarded to 127.0.0.1)',
              r.status == 200 and '授权成功' in r.text and bool(loop_hits) and loop_hits[-1] == (True, True),
              f'status={r.status} hits={loop_hits[-1:]!r}')
        check_page_headers('G15-loopback-paste-ok', r)
        check_no_leak('G15-loopback-paste-ok', r, [fake_code, 'okstate'])
        check_no_echo('G15-loopback-paste-ok', r, [lb_ok])
        lb_bad = f'http://127.0.0.1:{loop_srv.server_port}/oauth/callback?state=badstate&code={fake_code}'
        r = manual_post('url=' + urllib.parse.quote_plus(lb_bad), label='G16-loopback-paste-bad')
        check('G16 loopback paste rejected by daemon (400) -> 400 failure page, no echo',
              r.status == 400 and '授权未完成' in r.text and fake_code not in r.text and lb_bad not in r.text,
              f'status={r.status}')
        check_page_headers('G16-loopback-paste-bad', r)
        r = manual_post('url=' + urllib.parse.quote_plus('http://10.9.8.7:5555/oauth/callback?state=okstate'), label='G17-loopback-nonlocal')
        check('G17 loopback shape on non-loopback host -> 400 invalid-URL page (no forwarding/SSRF)',
              r.status == 400 and '不是有效的 MCP 授权回调地址' in r.text and '10.9.8.7' not in r.text,
              f'status={r.status}')
    finally:
        loop_srv.shutdown()
        loop_srv.server_close()

    # Cross-host pasted callback URL: host must be ignored (rebuilt against local base), no SSRF/redirect.
    evil_url = 'https://evil.example/_wb/custom-mcp%3Anever-made-up/oauth/callback?state=abc12345&code=' + dummy_code
    r = manual_post('url=' + urllib.parse.quote_plus(evil_url), label='G9-evil-host')
    check('G9 pasted callback on foreign host -> 400 no_pending result (host ignored, no redirect)',
          r.status == 400 and '授权未完成' in r.text and '没有找到进行中的授权' in r.text
          and 'evil.example' not in r.text,
          f'status={r.status}')
    check_page_headers('G9-evil-host', r, form_action='none')
    check_no_leak('G9-evil-host', r, [dummy_code])

    r = manual_post('{bad json', ctype='application/json', label='G10-bad-json')
    check('G10 POST malformed JSON -> 400 invalid-URL page',
          r.status == 400 and '不是有效的 MCP 授权回调地址' in r.text, f'status={r.status}')

    # Manual success #1: form-urlencoded, token in query.
    auth5, state5, _ = begin_flow('G-flow5')
    loc5, pq5, code5, st5 = simulate_authorize('G-flow5', auth5)
    r = manual_post('url=' + urllib.parse.quote_plus(loc5), label='G11-manual-success-form')
    check('G11 manual POST form-urlencoded valid URL -> 200 success page',
          r.status == 200 and '授权成功' in r.text, f'status={r.status}')
    check_page_headers('G11-manual-success-form', r)
    check_no_leak('G11-manual-success-form', r, [code5, state5])
    check_no_echo('G11-manual-success-form', r, [loc5])

    # Manual success #2: JSON body, token in cookie.
    auth6, state6, _ = begin_flow('G-flow6')
    loc6, pq6, code6, st6 = simulate_authorize('G-flow6', auth6)
    r = manual_post(json.dumps({'url': loc6}), ctype='application/json', use_cookie=True,
                    label='G12-manual-success-json')
    check('G12 manual POST JSON (cookie token) valid URL -> 200 success page',
          r.status == 200 and '授权成功' in r.text, f'status={r.status}')
    check_page_headers('G12-manual-success-json', r)
    check_no_leak('G12-manual-success-json', r, [code6, state6])
    check_no_echo('G12-manual-success-json', r, [loc6])

    r = manual_post('url=' + 'a' * 30000, label='G13-oversize-body')
    check('G13 manual POST oversized body (>24576) -> 413 page',
          r.status == 413 and '提交的内容过大' in r.text, f'status={r.status}')
    check_page_headers('G13-oversize-body', r, form_action='self')

    r = http_req('PUT', f'/_wb/mcp-callback?token={TOKEN}', body='x', label='G14-put-manual')
    check('G14 PUT manual page -> 405 with Allow: GET, POST',
          r.status == 405 and r.h.get('allow') == 'GET, POST' and '请求方法不允许' in r.text,
          f'status={r.status} allow={r.h.get("allow")}')
    check_page_headers('G14-put-manual', r)

    section('H. final state + mock event summary')
    item_final = mcp_item()
    check('H1 final mcp:list still shows hasCredentials=true', bool(item_final and item_final.get('hasCredentials') is True),
          item_summary(item_final))
    tok_ok = count_events('token', result='ok')
    check('H2 3 successful token exchanges recorded by mock (flow1 + flow5 + flow6)', tok_ok >= 3, f'token_ok={tok_ok}')
    check('H3 mock DCR registered adapter redirect_uri only',
          any(e.get('kind') == 'register' and e.get('redirect_uris') == [EXPECTED_REDIRECT] for e in mock_events()),
          f'register={count_events("register")}')
    check('H4 no token was ever logged in mock events (mock logs lengths only)',
          'mockcode-' not in (OUT / 'mock-requests.jsonl').read_text(errors='replace'),
          f'mock_events={len(mock_events())}')


# ---------------------------------------------------------------------------
# Leak scan over scratch logs / profile files
# ---------------------------------------------------------------------------
def run_leak_scan():
    section('I. secret leak scan over logs and profile files')
    targets = []
    for rel in ['adapter.out', 'mock-requests.jsonl', 'mock.log']:
        p = OUT / rel
        if p.exists():
            targets.append(p)
    for sub in ['data', 'home', 'workspace']:
        base = OUT / sub
        if base.exists():
            for p in base.rglob('*'):
                try:
                    if p.is_file():
                        targets.append(p)
                except OSError:
                    pass
    hits = []
    scanned = 0
    scanned_bytes = 0
    for p in targets:
        try:
            raw = p.read_bytes()
        except Exception:
            continue
        scanned += 1
        scanned_bytes += len(raw)
        text = raw.decode('utf-8', 'ignore')
        rel = str(p.relative_to(OUT))
        for s, kind in SECRETS.items():
            if s in text:
                hits.append(f'{rel}: contains {kind} value (len={len(s)})')
        for m in re.finditer(r'mockcode-[0-9a-f]{6,}', text):
            hits.append(f'{rel}: contains mockcode pattern')
        for m in re.finditer(r'[?&](?:code|state)=[^&\s"\'<>]{4,}', text):
            hits.append(f'{rel}: contains query-string param {m.group(0)[:10]}…')
    check('I1 no OAuth code/state/secret in adapter+daemon logs, mock logs, profile files',
          not hits, f'files_scanned={scanned} bytes={scanned_bytes} hits={len(hits)}' + (' | ' + '; '.join(hits[:8]) if hits else ''))

    # Adapter's own log lines must not contain callback query strings either.
    ap = OUT / 'adapter.out'
    if ap.exists():
        atext = ap.read_text(errors='replace')
        our_lines = [ln for ln in atext.splitlines() if 'oauth callback' in ln or 'oauth manual callback' in ln]
        bad = [ln for ln in our_lines if re.search(r'code=|state=|mockcode-|https?://', ln)]
        check('I2 adapter callback log lines only carry id + outcome (no URL/query/code)',
              bool(our_lines) and not bad,
              f'lines={len(our_lines)} bad={len(bad)} sample={redact(our_lines[0][:140]) if our_lines else "none"}')
        secrets_in_adapter = [kind for s, kind in SECRETS.items() if s in atext]
        check('I3 adapter.out contains no secret values', not secrets_in_adapter,
              f'kinds={sorted(set(secrets_in_adapter))}')


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def stop_proc(p):
    if p is None:
        return
    try:
        os.killpg(p.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    except Exception:
        pass
    try:
        p.wait(timeout=8)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        try:
            p.wait(timeout=3)
        except Exception:
            pass


def write_reports(started, stopped_ok, startup_info):
    EVID.mkdir(parents=True, exist_ok=True)
    checks = [x for x in RESULTS if x[0] == 'check']
    passed = sum(1 for c in checks if c[2])
    failed = [c for c in checks if not c[2]]
    lines = []
    lines.append('WorkBuddy Web MCP OAuth callback bridge — self-test report')
    lines.append('=' * 72)
    lines.append(f'time: {time.strftime("%Y-%m-%d %H:%M:%S %Z", time.localtime(started))}  duration: {int(time.time() - started)}s')
    lines.append(f'scratch profile: {OUT}')
    lines.append(f'ports: adapter={PORT} (reached via {BASE_HOST}) mock_oauth={MOCK_PORT} (127.0.0.1)')
    lines.append(f'connect host: {BASE_HOST}:{PORT}')
    lines.append(f'test token: {redact(TOKEN)}')
    lines.append(f'oauth redirect base: {OAUTH_BASE}')
    lines.append(f'node: {startup_info.get("node", "?")}')
    lines.append(f'checks: total={len(checks)} pass={passed} fail={len(failed)}')
    lines.append(f'processes stopped cleanly: {stopped_ok}')
    lines.append('')
    for kind, name, ok, detail in RESULTS:
        if kind == 'section':
            lines.append('')
            lines.append(f'== {name} ==')
        else:
            lines.append(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f' — {detail}' if detail else ''))
    lines.append('')
    lines.append('mock event summary:')
    counts = {}
    for e in mock_events():
        k = e.get('kind', '?')
        counts[k] = counts.get(k, 0) + 1
    for k in sorted(counts):
        lines.append(f'  {k}: {counts[k]}')
    report_path = EVID / 'selftest-report-tailscale-base.txt'
    report_path.write_text('\n'.join(lines) + '\n', encoding='utf-8')

    req_path = EVID / 'selftest-requests-tailscale-base.jsonl'
    with req_path.open('w', encoding='utf-8') as f:
        for row in REQ_LOG:
            f.write(json.dumps(row, ensure_ascii=False) + '\n')

    mp = OUT / 'mock-requests.jsonl'
    if mp.exists():
        (EVID / 'selftest-mock-events-tailscale-base.jsonl').write_text(mp.read_text(encoding='utf-8', errors='replace'), encoding='utf-8')

    summary = {
        'time': time.strftime('%Y-%m-%d %H:%M:%S %Z', time.localtime(started)),
        'duration_s': int(time.time() - started),
        'checks_total': len(checks),
        'checks_pass': passed,
        'checks_fail': len(failed),
        'failed': [c[1] for c in failed],
        'mock_event_counts': counts,
        'processes_stopped_cleanly': stopped_ok,
        'artifacts': {
            'report': str(report_path),
            'requests_redacted': str(req_path),
            'mock_events': str(EVID / 'selftest-mock-events-tailscale-base.jsonl'),
            'adapter_log': str(OUT / 'adapter.out'),
        },
    }
    (EVID / 'selftest-summary-tailscale-base.json').write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding='utf-8')
    return summary


def main():
    started = time.time()
    # Minimal clean env for the adapter (do NOT inherit desktop WorkBuddy env).
    (OUT / 'data/.workbuddy/mcp.json').write_text(json.dumps({
        'mcpServers': {
            'mock-oauth': {'type': 'http', 'url': f'http://127.0.0.1:{MOCK_PORT}/mcp'}
        }
    }, indent=2), encoding='utf-8')

    mk = subprocess.run(['node', str(BASE / 'test/make_fake_session.mjs'), str(OUT)],
                        capture_output=True, text=True, timeout=90)
    print('MAKE_SESSION rc=', mk.returncode, mk.stdout.strip()[:300], mk.stderr.strip()[:300])
    if mk.returncode != 0:
        check('startup: fake session generated', False, mk.stderr.strip()[:300])
        summary = write_reports(started, True, {})
        print(json.dumps(summary, ensure_ascii=False))
        return 2

    mock = subprocess.Popen(
        [sys.executable, str(BASE / 'test/mock_oauth_mcp.py'), '--port', str(MOCK_PORT),
         '--log', str(OUT / 'mock-requests.jsonl')],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True)
    mock_line = mock.stdout.readline().strip() if mock.stdout else ''
    print('MOCK_OUT', mock_line)

    keep = ('PATH', 'LANG', 'LC_ALL', 'LANGUAGE', 'TZ', 'TMPDIR', 'TERM', 'USER', 'LOGNAME')
    env = {k: os.environ[k] for k in keep if k in os.environ}
    env.update({
        'WB_APP_DIR': str(REPO / 'app' / 'runtime'),
        'WB_RES_DIR': str(REPO / 'app' / 'runtime'),
        'WB_DATA_DIR': str(OUT / 'data'),
        'WB_HOME': str(OUT / 'home'),
        'WB_WORKSPACE': str(OUT / 'workspace'),
        'WB_PORT': str(PORT),
        'WB_TOKEN': TOKEN,
        'WB_AT_REST_LOGGER': str(OUT / 'at-rest-logger.json'),
        'WB_DEBUG': '0',
        'HOME': str(OUT / 'home'),
        'WB_OAUTH_REDIRECT_BASE': OAUTH_BASE,
    })
    adapter_log = open(OUT / 'adapter.out', 'wb')
    adapter = subprocess.Popen(['node', str(REPO / 'app/adapter/server.mjs')], env=env,
                               stdout=adapter_log, stderr=subprocess.STDOUT,
                               cwd=str(OUT / 'workspace'), start_new_session=True)
    rc = 0
    stopped_ok = True
    try:
        ready = False
        deadline = time.time() + 60
        while time.time() < deadline:
            if adapter.poll() is not None:
                break
            try:
                r = http_req('GET', '/_wb/health', port=PORT, timeout=2, label='health-poll')
                if r.status == 200 and '"ready":true' in r.text:
                    ready = True
                    break
            except Exception:
                pass
            time.sleep(0.5)
        if not ready:
            check('startup: adapter ready', False, f'rc={adapter.poll()}')
            print((OUT / 'adapter.out').read_text(errors='replace')[-2500:])
            rc = 4
        else:
            check(f'startup: adapter /_wb/health ready=true via {BASE_HOST}:{PORT} (Tailscale base host)', True, f'oauth_base={OAUTH_BASE}')
            # let daemon restore session + list MCP items
            time.sleep(6)
            global rpc
            rpc = Rpc()
            try:
                run_tests()
            except Exception as e:
                check('selftest: completed without unhandled exception', False, f'{type(e).__name__}: {e}')
                import traceback
                traceback.print_exc()
            finally:
                rpc.close()
                rpc = None
    finally:
        stop_proc(adapter)
        stop_proc(mock)
        try:
            adapter_log.close()
        except Exception:
            pass
        if adapter.poll() is None or mock.poll() is None:
            stopped_ok = False

    # Leak scan after processes stopped (all logs flushed).
    try:
        run_leak_scan()
    except Exception as e:
        check('I0 leak scan executed', False, f'{type(e).__name__}: {e}')

    node_ver = subprocess.run(['node', '--version'], capture_output=True, text=True).stdout.strip()
    summary = write_reports(started, stopped_ok, {'node': node_ver})
    print('\nSUMMARY', json.dumps(summary, ensure_ascii=False))
    if rc == 0 and summary['checks_fail'] > 0:
        rc = 1
    return rc


if __name__ == '__main__':
    sys.exit(main())
