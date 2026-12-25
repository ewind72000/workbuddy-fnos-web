#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""External OAuth probe — Tailscale deep-link base variant (2026-12-24).

Daemon-driven discovery + DCR + authorizeUrl generation for public MCP OAuth
servers with the final candidate's default redirect base:
    http://<WB_TEST_HOST>:28471/_wb  (WB_TEST_HOST defaults to 100.64.0.1)
(adapter itself listens on test port 28473; 28471 is only the configured base,
nothing binds 28471/28472 here).

When a provider rejects the http deep-link redirect_uri, the daemon falls back
to its loopback McpOAuthCallbackServer and redoes DCR with
http://127.0.0.1:<random port>/oauth/callback.  For every provider that did not
accept the deep link we additionally run an explicit direct DCR probe with both
redirect URIs (deep link + a fresh random loopback port) to record accept/reject
and the provider's error reason.

Writes evidence/external-oauth-probe.json (old v1 result is kept as
evidence/external-oauth-probe.v1.json before this run).  No third-party account
consent/login is performed.
"""
import json
import http.client
import os
import pathlib
import queue
import re
import secrets
import signal
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import urllib.error

BASE = pathlib.Path(os.environ.get('WB_TEST_BASE', '/tmp/wb-callback-bridge'))
REPO = BASE / 'repo'
OUT = BASE / 'evidence' / 'external-oauth-probe-tailscale-base'
PORT = 28473
TOKEN = 'TestToken0123456789abcdef0123'
OAUTH_BASE = 'http://%s:28471/_wb' % os.environ.get('WB_TEST_HOST', '100.64.0.1')
LOOPBACK_REDIRECT_RE = re.compile(r'^http://127\.0\.0\.1:(\d+)/oauth/callback(?:\?|$)')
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


# ---------------------------------------------------------------------------
# Explicit direct DCR probe (metadata discovery -> POST /register)
# ---------------------------------------------------------------------------
def _fetch_json(url, timeout=15):
    req = urllib.request.Request(url, headers={
        'Accept': 'application/json',
        'User-Agent': 'WorkBuddy-OAuth-Probe/1.0',
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode('utf-8', 'replace'))
    except urllib.error.HTTPError as e:
        return e.code, None
    except Exception:
        return 0, None


def _discover_registration(server_url):
    u = urllib.parse.urlsplit(server_url)
    origin = f'{u.scheme}://{u.netloc}'
    md = None
    for cand in (f'{origin}/.well-known/oauth-protected-resource{u.path}',
                 f'{origin}/.well-known/oauth-protected-resource'):
        st, j = _fetch_json(cand)
        if st == 200 and isinstance(j, dict) and j.get('authorization_servers'):
            md = j
            break
    if not md:
        return {'error': 'resource_metadata_unavailable'}
    issuer = md['authorization_servers'][0]
    iu = urllib.parse.urlsplit(issuer)
    iorigin = f'{iu.scheme}://{iu.netloc}'
    ipath = iu.path.rstrip('/')
    cands = [
        f'{iorigin}/.well-known/oauth-authorization-server{ipath}',
        f'{iorigin}/.well-known/openid-configuration{ipath}',
        f'{issuer.rstrip("/")}/.well-known/oauth-authorization-server',
        f'{issuer.rstrip("/")}/.well-known/openid-configuration',
    ]
    seen = set()
    for cand in cands:
        if cand in seen:
            continue
        seen.add(cand)
        st, j = _fetch_json(cand)
        if st == 200 and isinstance(j, dict) and j.get('registration_endpoint'):
            return {
                'issuer': issuer,
                'authorization_endpoint': j.get('authorization_endpoint'),
                'registration_endpoint': j.get('registration_endpoint'),
                'token_endpoint_auth_methods_supported': j.get('token_endpoint_auth_methods_supported'),
            }
    return {'error': 'authorization_server_metadata_unavailable', 'issuer': issuer}


def _dcr_post(reg_endpoint, redirect_uri):
    body = json.dumps({
        'client_name': 'WorkBuddy OAuth Probe',
        'redirect_uris': [redirect_uri],
        'grant_types': ['authorization_code', 'refresh_token'],
        'response_types': ['code'],
        'token_endpoint_auth_method': 'none',
    }).encode('utf-8')
    req = urllib.request.Request(reg_endpoint, data=body, method='POST', headers={
        'Content-Type': 'application/json',
        'Accept': 'application/json',
        'User-Agent': 'WorkBuddy-OAuth-Probe/1.0',
    })
    try:
        with urllib.request.urlopen(req, timeout=25) as r:
            j = json.loads(r.read().decode('utf-8', 'replace'))
            return {
                'status': r.status,
                'ok': True,
                'client_id_len': len(str(j.get('client_id') or '')),
                'redirect_uris_echo_matches': j.get('redirect_uris') == [redirect_uri],
            }
    except urllib.error.HTTPError as e:
        raw = e.read(1500).decode('utf-8', 'replace')
        err = errd = None
        try:
            jj = json.loads(raw)
            err = jj.get('error')
            errd = jj.get('error_description')
        except Exception:
            errd = raw[:300] if raw else None
        return {
            'status': e.code,
            'ok': False,
            'error': redact(err)[:160] if err else None,
            'error_description': redact(errd)[:400] if errd else None,
        }
    except Exception as exc:
        return {'status': 0, 'ok': False, 'error': type(exc).__name__,
                'error_description': str(exc)[:200]}


def direct_dcr(name, server_url):
    disc = _discover_registration(server_url)
    out = {'discovery': disc}
    if not disc.get('registration_endpoint'):
        return out
    deep_uri = f'{OAUTH_BASE}/custom-mcp%3A{name}/oauth/callback'
    loop_port = secrets.randbelow(30000) + 20000
    loop_uri = f'http://127.0.0.1:{loop_port}/oauth/callback'
    out['redirect_uris'] = {'deep_link': deep_uri, 'loopback': loop_uri}
    out['deep_link'] = _dcr_post(disc['registration_endpoint'], deep_uri)
    out['loopback'] = _dcr_post(disc['registration_endpoint'], loop_uri)
    out['deep_link_accepted'] = bool(out['deep_link'].get('ok'))
    out['loopback_accepted'] = bool(out['loopback'].get('ok'))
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
                           stdout=logf, stderr=subprocess.STDOUT, cwd=str(OUT / 'workspace'),
                           start_new_session=True)


class Rpc:
    def __init__(self):
        self.ws = subprocess.Popen(['node', str(BASE / 'test/ws_rpc.mjs'), str(PORT), TOKEN],
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, text=True, bufsize=1)
        self.q = queue.Queue()
        self.n = 0
        threading.Thread(target=self._reader, daemon=True).start()

    def _reader(self):
        for line in self.ws.stdout:
            self.q.put(line.rstrip('\n'))

    def call(self, channel, args, timeout=100):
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
            res = rpc.call('mcp:beginAuthorization', [{'id': sid}], timeout=100)
            entry['elapsed_s'] = round(time.time() - t0, 1)
            entry['deep_link_expected_redirect'] = f'{OAUTH_BASE}/custom-mcp%3A{name}/oauth/callback'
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
                entry['expected_redirect'] = entry['deep_link_expected_redirect']
                entry['redirect_uri_matches'] = entry['redirect_uri'] == entry['expected_redirect']
                entry['deep_link_accepted'] = entry['redirect_uri'].startswith(OAUTH_BASE + '/')
                m_loop = LOOPBACK_REDIRECT_RE.match(entry['redirect_uri'])
                entry['loopback_fallback_used'] = bool(m_loop)
                entry['loopback_fallback_port'] = int(m_loop.group(1)) if m_loop else None
                entry['state_len'] = len(st)
                entry['pkce'] = (q.get('code_challenge_method') or [''])[0]
                entry['client_id_len'] = len((q.get('client_id') or [''])[0])
                entry['result'] = 'authorizeUrl'
            else:
                entry['result'] = 'error'
                entry['error'] = redact(json.dumps(res, ensure_ascii=False))[:500]
                entry['deep_link_accepted'] = False
                entry['loopback_fallback_used'] = False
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
lines = log_text.splitlines()
REJECT_RE = re.compile(r'\[McpOAuth\] (\S+) 服务端拒绝深链 redirect_uri（(.*)），改用回环重做 DCR')
READY_RE = re.compile(r'\[McpOAuth\] redirect-ready id=(\S+) target=(\S+) elapsedMs=(\d+)')
STARTED_RE = re.compile(r'\[McpOAuth\] (\S+) 授权已发起 target=(\S+) totalMs=(\d+)')
FAIL_RE = re.compile(r'\[McpOAuth\] authorize-url-failed id=(\S+) totalMs=(\d+) error=(.*)$')

analysis = {}
for name, url in SERVERS.items():
    sid = f'custom-mcp:{name}'
    entry = report.get(sid) or {}
    rejects = []
    ready_targets = []
    started = []
    fails = []
    for ln in lines:
        if '[McpOAuth]' not in ln:
            continue
        m = REJECT_RE.search(ln)
        if m and m.group(1) == sid:
            rejects.append(redact(m.group(2))[:400])
        m = READY_RE.search(ln)
        if m and m.group(1) == sid:
            ready_targets.append(m.group(2))
        m = STARTED_RE.search(ln)
        if m and m.group(1) == sid:
            started.append(m.group(2))
        m = FAIL_RE.search(ln)
        if m and m.group(1) == sid:
            fails.append(redact(m.group(3))[:300])

    deep_ok = bool(entry.get('deep_link_accepted'))
    loop_used = bool(entry.get('loopback_fallback_used'))
    direct = None
    if not deep_ok:
        direct = direct_dcr(name, url)
        entry['direct_dcr'] = direct
    item = {
        'daemon_result': entry.get('result'),
        'daemon_final_redirect_uri': entry.get('redirect_uri'),
        'deep_link_accepted_by_daemon_dcr': deep_ok if entry.get('result') == 'authorizeUrl' else False,
        'daemon_log_reject_reasons': rejects,
        'daemon_log_redirect_ready_targets': ready_targets,
        'daemon_log_started_targets': started,
        'daemon_log_failed': fails,
        'loopback_fallback_used_by_daemon': loop_used,
    }
    if direct is not None:
        item['direct_dcr_deep_link_accepted'] = direct.get('deep_link_accepted')
        item['direct_dcr_loopback_accepted'] = direct.get('loopback_accepted')
        item['direct_dcr_deep_link_status'] = (direct.get('deep_link') or {}).get('status')
        item['direct_dcr_loopback_status'] = (direct.get('loopback') or {}).get('status')
        item['direct_dcr_deep_link_error'] = {
            'error': (direct.get('deep_link') or {}).get('error'),
            'error_description': (direct.get('deep_link') or {}).get('error_description'),
        }
        item['direct_dcr_loopback_error'] = {
            'error': (direct.get('loopback') or {}).get('error'),
            'error_description': (direct.get('loopback') or {}).get('error_description'),
        }
    if deep_ok:
        branch = 'B1'
        expect = f'B1: deep-link {OAUTH_BASE} callback accepted; automatic callback expected'
    elif loop_used:
        branch = 'B2'
        expect = 'B2: deep-link rejected; daemon falls back to loopback; manual paste of loopback callback URL expected'
    else:
        branch = 'B3_or_unverified'
        expect = 'B3 candidate (deep link rejected and no loopback fallback authorizeUrl); review error'
    item['observed_branch'] = branch
    item['expected_acceptance_24'] = expect
    analysis[sid] = item

report['_meta'] = {
    'time': time.strftime('%Y-%m-%d %H:%M:%S %Z', time.localtime()),
    'oauth_base': OAUTH_BASE,
    'adapter_port': PORT,
    'scratch': str(OUT),
    'note': 'Final-candidate source (repo == package sha); no consent/login; adapter stopped before DCR direct checks.',
}
report['_analysis'] = analysis

diag = [ln for ln in lines if any(k in ln for k in ('[McpOAuth]', '[MCP-AuthDiag]', 'MCP-OAuth', 'DCR', 'registration'))]
report['_adapter_log_excerpt'] = [redact(ln[:300]) for ln in diag[-80:]]
(EVID := BASE / 'evidence').mkdir(exist_ok=True)
(EVID / 'external-oauth-probe.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
print('WROTE', EVID / 'external-oauth-probe.json')
