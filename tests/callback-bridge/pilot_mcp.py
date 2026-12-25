#!/usr/bin/env python3
"""Pilot: start mock OAuth MCP + patched adapter in scratch dir, list MCP items,
and attempt beginAuthorization.  Prints raw responses for inspection."""
import json, os, pathlib, queue, signal, subprocess, sys, threading, time, urllib.request, http.client

BASE = pathlib.Path(os.environ.get('WB_TEST_BASE', '/tmp/wb-callback-bridge'))
REPO = BASE / 'repo'
OUT = BASE / 'test' / 'pilot-run'
MAIN = os.environ.get('PILOT_OUT', str(OUT))
if pathlib.Path(MAIN).exists():
    print('PILOT_OUT exists, refusing:', MAIN); sys.exit(3)
OUT = pathlib.Path(MAIN)
for d in ['data/.workbuddy', 'home', 'workspace']:
    (OUT / d).mkdir(parents=True, exist_ok=True)

MOCK_PORT = 28475
PORT = 28473
TOKEN = 'TestToken0123456789abcdef0123'
OAUTH_BASE = f'http://127.0.0.1:{PORT}/_wb'

(OUT / 'data/.workbuddy/mcp.json').write_text(json.dumps({
    "mcpServers": {
        "mock-oauth": {"type": "http", "url": f"http://127.0.0.1:{MOCK_PORT}/mcp"}
    }
}, indent=2))

at_rest_file = OUT / 'no-at-rest.json'
if os.environ.get('PILOT_FAKE_SESSION') == '1':
    mk = subprocess.run(['node', str(BASE / 'test/make_fake_session.mjs'), str(OUT)],
                        capture_output=True, text=True, timeout=60)
    print('MAKE_SESSION_RC', mk.returncode, mk.stdout.strip()[:400], mk.stderr.strip()[:400])
    at_rest_file = OUT / 'at-rest-logger.json'

mock_log = open(OUT / 'mock.log', 'w')
mock = subprocess.Popen([sys.executable, str(BASE / 'test/mock_oauth_mcp.py'), '--port', str(MOCK_PORT), '--log', str(OUT / 'mock-requests.jsonl')],
                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True)
print('MOCK_OUT', mock.stdout.readline().strip())

_KEEP = ('PATH', 'LANG', 'LC_ALL', 'LANGUAGE', 'TZ', 'TMPDIR', 'TERM', 'USER', 'LOGNAME')
env = {k: os.environ[k] for k in _KEEP if k in os.environ}
env.update({
    'WB_APP_DIR': str(REPO / 'app' / 'runtime'),
    'WB_RES_DIR': str(REPO / 'app' / 'runtime'),
    'WB_DATA_DIR': str(OUT / 'data'),
    'WB_HOME': str(OUT / 'home'),
    'WB_WORKSPACE': str(OUT / 'workspace'),
    'WB_PORT': str(PORT),
    'WB_TOKEN': TOKEN,
    'WB_AT_REST_LOGGER': str(at_rest_file),
    'WB_DEBUG': '0',
    'HOME': str(OUT / 'home'),
    'WB_OAUTH_REDIRECT_BASE': OAUTH_BASE,
})
adapter_log = open(OUT / 'adapter.out', 'wb')
adapter = subprocess.Popen(['node', str(REPO / 'app/adapter/server.mjs')], env=env,
                           stdout=adapter_log, stderr=subprocess.STDOUT, cwd=str(OUT / 'workspace'), start_new_session=True)

ws = None
try:
    ready = False
    deadline = time.time() + 45
    while time.time() < deadline:
        if adapter.poll() is not None:
            break
        try:
            with urllib.request.urlopen(f'http://127.0.0.1:{PORT}/_wb/health', timeout=2) as r:
                body = r.read().decode()
                if '"ready":true' in body:
                    ready = True
                    print('HEALTH', body)
                    break
        except Exception:
            pass
        time.sleep(0.5)
    if not ready:
        print('NOT READY rc=', adapter.poll())
        print((OUT / 'adapter.out').read_text(errors='replace')[-3000:])
        sys.exit(4)
    time.sleep(5)
    ws = subprocess.Popen(['node', str(BASE / 'test/ws_rpc.mjs'), str(PORT), TOKEN],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1)
    q = queue.Queue()
    def reader():
        for line in ws.stdout:
            q.put(line.rstrip('\n'))
    threading.Thread(target=reader, daemon=True).start()
    def call(key, channel, args, timeout=30):
        ws.stdin.write(json.dumps({"key": key, "channel": channel, "args": args}) + '\n')
        ws.stdin.flush()
        end = time.time() + timeout
        while time.time() < end:
            try:
                line = q.get(timeout=max(0.1, end - time.time()))
            except queue.Empty:
                break
            obj = json.loads(line)
            if obj.get('key') == key:
                return obj
            print('UNSOLICITED', line[:300])
        return {'error': 'timeout'}
    lst = call('list1', 'mcp:list', [])
    print('LIST_BEFORE', json.dumps(lst, ensure_ascii=False)[:2000])
    item = [x for x in lst.get('result', []) if x.get('id') == 'custom-mcp:mock-oauth'][0]
    appr = call('approve1', 'mcp:approve', [{"id": item['id'], "configHash": item['configHash']}])
    print('APPROVE', json.dumps(appr, ensure_ascii=False)[:800])
    print('LIST_AFTER', json.dumps(call('list2', 'mcp:list', []), ensure_ascii=False)[:1200])
    res = call('begin1', 'mcp:beginAuthorization', [{"id": "custom-mcp:mock-oauth"}], timeout=40)
    print('BEGIN1', json.dumps(res, ensure_ascii=False)[:1500])
finally:
    if ws is not None:
        try:
            ws.stdin.close()
            ws.wait(timeout=5)
        except Exception:
            ws.kill()
    for p in (adapter, mock):
        try:
            os.killpg(p.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            p.wait(timeout=8)
        except subprocess.TimeoutExpired:
            try: os.killpg(p.pid, signal.SIGKILL)
            except ProcessLookupError: pass
    adapter_log.close(); mock_log.close()
print('--- adapter.out tail ---')
print((OUT / 'adapter.out').read_text(errors='replace')[-4000:])
print('--- mock requests ---')
if (OUT / 'mock-requests.jsonl').exists():
    print((OUT / 'mock-requests.jsonl').read_text(errors='replace')[-3000:])
