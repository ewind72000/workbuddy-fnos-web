#!/usr/bin/env python3
"""Dry-run: start the copied adapter + real runtime daemon in a scratch data dir,
with ACC_PRODUCT_CONFIG_PATH pointing to a minimal overlay, and inspect logs for
McpManager OAuth redirect base.  Everything is isolated under the scratch dir;
process group is killed on exit.
"""
import json, os, signal, subprocess, sys, time, urllib.request, pathlib

BASE = pathlib.Path(os.environ.get('WB_TEST_BASE', '/tmp/wb-callback-bridge'))
REPO = BASE / 'repo'
TAG = sys.argv[1] if len(sys.argv) > 1 else 'overlay'
USE_OVERLAY = (len(sys.argv) <= 2 or sys.argv[2] != 'no-overlay')
OUT = BASE / 'test' / f'dryrun-env-{TAG}'
if OUT.exists():
    print('OUT_ALREADY_EXISTS', OUT, file=sys.stderr); sys.exit(3)
for d in ['data', 'home', 'workspace', 'logs']:
    (OUT / d).mkdir(parents=True, exist_ok=True)

overlay = OUT / 'overlay.json'
overlay.write_text(json.dumps({"config": {"mcpSchemaUrl": "http://127.0.0.1:28473/_wb"}}, ensure_ascii=False))
os.chmod(overlay, 0o600)

PORT = 28473
TOKEN = 'TestToken0123456789abcdef0123'
APP_DIR = os.environ.get('DRYRUN_APP_DIR', str(REPO / 'app' / 'runtime'))
# IMPORTANT: do NOT inherit the parent shell env: in this agent session the
# shell carries CODEBUDDY_HOST=workbuddy-desktop, ACC_PRODUCT_CONFIG_V3/PATH,
# WORKBUDDY_CONFIG_DIR etc. from the live WorkBuddy desktop, which poisons the
# scratch daemon (activates WorkbuddyEnvAgentsPatchProductProvider, points
# config dirs at the real profile, ...).  Use a clean whitelist instead.
_KEEP = ('PATH', 'LANG', 'LC_ALL', 'LANGUAGE', 'TZ', 'TMPDIR', 'TERM', 'USER', 'LOGNAME')
env = {k: os.environ[k] for k in _KEEP if k in os.environ}
env.update({
    'WB_APP_DIR': APP_DIR,
    'WB_RES_DIR': APP_DIR,
    'WB_DATA_DIR': str(OUT / 'data'),
    'WB_HOME': str(OUT / 'home'),
    'WB_WORKSPACE': str(OUT / 'workspace'),
    'WB_PORT': str(PORT),
    'WB_TOKEN': TOKEN,
    'WB_AT_REST_LOGGER': str(OUT / 'no-at-rest.json'),
    'WB_DEBUG': '0',
    'HOME': str(OUT / 'home'),
})
if USE_OVERLAY:
    env['ACC_PRODUCT_CONFIG_PATH'] = str(overlay)
if os.environ.get('DRYRUN_OAUTH_BASE'):
    env['WB_OAUTH_REDIRECT_BASE'] = os.environ['DRYRUN_OAUTH_BASE']

log = open(OUT / 'adapter.out', 'wb')
p = subprocess.Popen(['node', str(REPO / 'app' / 'adapter' / 'server.mjs')],
                     env=env, stdout=log, stderr=subprocess.STDOUT,
                     cwd=str(OUT / 'workspace'), start_new_session=True)
try:
    ready = False
    deadline = time.time() + 60
    while time.time() < deadline:
        if p.poll() is not None:
            break
        try:
            with urllib.request.urlopen(f'http://127.0.0.1:{PORT}/_wb/health', timeout=2) as r:
                body = r.read().decode()
                if '"ready":true' in body:
                    ready = True
                    print('HEALTH_READY', body)
                    break
        except Exception:
            pass
        time.sleep(1)
    if not ready:
        print('NOT_READY rc=', p.poll())
    # wait a little longer for config sync/log flush
    time.sleep(6)
    # Probe daemon's effective oauthRedirectBase via the existing RPC
    probe_paths = [
        'http://127.0.0.1:28473/_wb/mcp-test-id/oauth/callback?state=abc&code=SECRET_CODE_SHOULD_NOT_APPEAR',
        'http://127.0.0.1:28473/_wb/connector%3Atencent-docs-oa/oauth/callback?state=abc&code=SECRET_CODE_SHOULD_NOT_APPEAR',
        'https://evil.example/_wb/mcp-test-id/oauth/callback?state=abc&code=SECRET_CODE_SHOULD_NOT_APPEAR',
    ]
    probe = subprocess.run(['node', str(BASE / 'test' / 'ws_probe.mjs'), str(PORT), TOKEN, *probe_paths],
                           capture_output=True, text=True, timeout=30)
    print('PROBE_RC', probe.returncode)
    print('PROBE_OUT', probe.stdout.strip())
    if probe.stderr.strip():
        print('PROBE_ERR', probe.stderr.strip()[:500])
    # query a harmless unauth request to confirm 401 path works
    try:
        urllib.request.urlopen(f'http://127.0.0.1:{PORT}/_wb/health', timeout=2).read()
    except Exception as e:
        print('probe err', e)
finally:
    try:
        os.killpg(p.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    try:
        p.wait(timeout=10)
    except subprocess.TimeoutExpired:
        try: os.killpg(p.pid, signal.SIGKILL)
        except ProcessLookupError: pass
    log.close()
print('ADAPTER_EXIT', p.returncode)
print('--- scratch files ---')
for root, dirs, files in os.walk(OUT):
    dirs[:] = [d for d in dirs if d not in ('node_modules',)]
    for f in files:
        fp = pathlib.Path(root) / f
        if fp.stat().st_size > 20_000_000:
            continue
        print(fp.relative_to(OUT), fp.stat().st_size)
