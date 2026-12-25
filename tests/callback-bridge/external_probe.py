#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Partial external OAuth probe: configure public OAuth-protected MCP servers in a
scratch profile, approve them, and call mcp:beginAuthorization to observe
metadata discovery / DCR / authorizeUrl generation against real providers.
No third-party account login is available, so the consent step is not performed.
"""
import json
import http.client
import os
import pathlib
import queue
import re
import signal
import subprocess
import sys
import threading
import time
import urllib.parse

BASE = pathlib.Path(os.environ.get('WB_TEST_BASE', '/tmp/wb-callback-bridge'))
REPO = BASE / 'repo'
OUT = BASE / 'evidence' / 'external-oauth-probe'
PORT = 28473
TOKEN = 'TestToken0123456789abcdef0123'
OAUTH_BASE = f'http://127.0.0.1:{PORT}/_wb'
SERVERS = {
    'ext-linear': 'https://mcp.linear.app/mcp',
    'ext-notion': 'https://mcp.notion.com/mcp',
    'ext-sentry': 'https://mcp.sentry.dev/mcp',
}
SECRETS = set()


def redact(s):
    out = str(s)
    for sec in sorted(SECRETS, key=len, reverse=True):
        out = out.replace(sec, '<redacted>')
    out = re.sub(r'state=[A-Za-z0-9_\-%]{8,}', 'state=<redacted>', out)
    out = re.sub(r'code=[A-Za-z0-9_\-%]{8,}', 'code=<redacted>', out)
    out = out.replace(TOKEN, '<token>')
    return out


if OUT.exists():
    print('OUT exists, refusing:', OUT)
    sys.exit(3)
for d in ['data/.workbuddy', 'home', 'workspace']:
    (OUT / d).mkdir(parents=True, exist_ok=True)
(OUT / 'data/.workbuddy/mcp.json').write_text(json.dumps({
    'mcpServers': {k: {'type': 'http', 'url': v} for k, v in SERVERS.items()}
}, indent=2), encoding='utf-8')

mk = subprocess.run(['node', str(BASE / 'test/make_fake_session.mjs'), str(OUT)],
                    capture_output=True, text=True, timeout=90)
print('MAKE_SESSION rc=', mk.returncode)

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
logf = open(OUT / 'adapter.out', 'wb')
adapter = subprocess.Popen(['node', str(REPO / 'app' / 'adapter/server.mjs')], env=env,
                           stdout=logf, stderr=subprocess.STDOUT, cwd=str(OUT / 'workspace'), start_new_session=True)


class Rpc:
    def __init__(self):
        self.ws = subprocess.Popen(['node', str(BASE / 'test/ws_rpc.mjs'), str(PORT), TOKEN],
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   text=True, bufsize=1)
        self.q = queue.Queue()
        self.n = 0
        threading.Thread(target=self._reader, daemon=True).start()

    def _reader(self):
        for line in self.ws.stdout:
            self.q.put(line.rstrip('\n'))

    def call(self, channel, args, timeout=90):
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
                continue
            if obj.get('key') == key:
                return obj
        return {'key': key, 'ok': False, 'error': 'timeout'}

    def close(self):
        try:
            self.ws.stdin.close()
            self.ws.wait(timeout=5)
        except Exception:
            self.ws.kill()


report = {}
wk = None
try:
    ready = False
    deadline = time.time() + 60
    while time.time() < deadline:
        if adapter.poll() is not None:
            break
        try:
            c = http.client.HTTPConnection('127.0.0.1', PORT, timeout=2)
            c.request('GET', '/_wb/health')
            r = c.getresponse()
            body = r.read().decode()
            c.close()
            if r.status == 200 and '"ready":true' in body:
                ready = True
                break
        except Exception:
            pass
        time.sleep(0.5)
    print('READY', ready)
    if ready:
        time.sleep(6)
        rpc = Rpc()
        wk = rpc
        items = rpc.call('mcp:list', []).get('result') or []
        for name, url in SERVERS.items():
            sid = f'custom-mcp:{name}'
            item = next((x for x in items if x.get('id') == sid), None)
            entry = {'server': sid, 'url': url}
            if not item:
                entry['error'] = 'not listed'
                report[sid] = entry
                continue
            appr = rpc.call('mcp:approve', [{'id': item['id'], 'configHash': item.get('configHash')}])
            entry['approve'] = bool(appr.get('ok'))
            t0 = time.time()
            res = rpc.call('mcp:beginAuthorization', [{'id': sid}], timeout=75)
            entry['elapsed_s'] = round(time.time() - t0, 1)
            if res.get('ok') and isinstance(res.get('result'), dict) and res['result'].get('authorizeUrl'):
                au = res['result']['authorizeUrl']
                u = urllib.parse.urlsplit(au)
                q = urllib.parse.parse_qs(u.query)
                st = (q.get('state') or [''])[0]
                if len(st) >= 8:
                    SECRETS.add(st)
                entry['authorizeUrl_origin_path'] = f'{u.scheme}://{u.netloc}{u.path}'
                entry['authorize_query_keys'] = sorted(q.keys())
                entry['redirect_uri'] = (q.get('redirect_uri') or [''])[0]
                entry['expected_redirect'] = f'{OAUTH_BASE}/custom-mcp%3A{name}/oauth/callback'
                entry['redirect_uri_matches'] = entry['redirect_uri'] == entry['expected_redirect']
                entry['state_len'] = len(st)
                entry['pkce'] = (q.get('code_challenge_method') or [''])[0]
                entry['client_id_len'] = len((q.get('client_id') or [''])[0])
                entry['result'] = 'authorizeUrl'
            else:
                entry['result'] = 'error'
                entry['error'] = redact(json.dumps(res, ensure_ascii=False))[:500]
            report[sid] = entry
            print(json.dumps(entry, ensure_ascii=False))
        rpc.close()
        wk = None
finally:
    for p in (adapter,):
        try:
            os.killpg(p.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            p.wait(timeout=8)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
    logf.close()

log_text = (OUT / 'adapter.out').read_text(errors='replace')
diag = [ln for ln in log_text.splitlines() if any(k in ln for k in ('[McpOAuth]', '[MCP-AuthDiag]', 'MCP-OAuth', 'DCR', 'registration'))]
report['_adapter_log_excerpt'] = [redact(ln[:260]) for ln in diag[-40:]]
(EVID := BASE / 'evidence').mkdir(exist_ok=True)
(EVID / 'external-oauth-probe.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
print('WROTE', EVID / 'external-oauth-probe.json')
