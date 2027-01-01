#!/usr/bin/env bash
# workbuddy-fnos-web 项目原创实现，以 MIT 许可发布。
#
# gateway 自测（无需 root/KasmVNC/Electron/真实浏览器）：
#   token/cookie/Origin 鉴权、Web/桌面路由、noVNC #path 注入、WebSocket 101、
#   切换中/损坏模式页、状态页（/_wb/panel）与 CSRF 保护的控制按钮（调用桩 main）。
#
# 用法：bash tests/gateway/selftest_gateway.sh
# 依赖：node（>=18）、curl；全部文件写入 mktemp 目录，随机回环端口，不触碰线上服务。

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
NODE="${NODE:-node}"
GATEWAY="${GATEWAY:-$ROOT/fpk/patched/app/gateway/server.mjs}"
TOKEN="selftest-gateway-token-0001"

TMP="$(mktemp -d "${TMPDIR:-/tmp}/wb-gateway-selftest.XXXXXX")"
GW_PID=""
MOCK_PID=""
RECOVER_PID=""

cleanup() {
    set +e
    [ -n "$GW_PID" ] && kill "$GW_PID" 2>/dev/null
    [ -n "$MOCK_PID" ] && kill "$MOCK_PID" 2>/dev/null
    [ -n "$RECOVER_PID" ] && kill "$RECOVER_PID" 2>/dev/null
    wait 2>/dev/null
    rm -rf "$TMP"
}
trap cleanup EXIT

fail() {
    echo "FAIL: $*" >&2
    echo "--- gateway.log ---" >&2
    tail -n 30 "$TMP/gateway.log" 2>/dev/null >&2 || true
    exit 1
}

# ---------- 端口与固定文件 ----------
free_port() {
    "$NODE" -e 'const net=require("net");const s=net.createServer();s.listen(0,"127.0.0.1",()=>{const p=s.address().port;s.close(()=>console.log(p));});'
}
GW="$(free_port)"
WEB="$(free_port)"
DESK="$(free_port)"
[ "$GW" != "$WEB" ] && [ "$GW" != "$DESK" ] && [ "$WEB" != "$DESK" ] || fail "无法取得互异端口"

TOKEN_FILE="$TMP/token"
MODE_FILE="$TMP/etc/mode"
STATE_FILE="$TMP/run/mode-state.json"
STUB_LOG="$TMP/stub-main.log"
STUB_FAIL="$TMP/stub.fail"
mkdir -p "$TMP/etc" "$TMP/run"
printf '%s' "$TOKEN" > "$TOKEN_FILE"
chmod 600 "$TOKEN_FILE"
printf 'web' > "$MODE_FILE"
printf '{"phase":"ready","mode":"web","reason":""}\n' > "$STATE_FILE"

# ---------- mock 上游（Web/桌面） ----------
cat > "$TMP/mock-upstreams.cjs" <<'JS'
const http = require('node:http');
const [webPort, deskPort] = process.argv.slice(2).map(Number);
function make(tag, port) {
    const s = http.createServer((req, res) => {
        const body = `<!doctype html><html><head><title>${tag}</title></head><body>${tag} ${req.url}</body></html>`;
        if (tag === 'DESKTOP') {
            // 模拟真实 KasmVNC 的混合大小写响应头
            res.writeHead(200, ['content-type', 'text/html; charset=utf-8', 'Content-length', String(Buffer.byteLength(body))]);
        } else {
            res.writeHead(200, { 'content-type': 'text/html; charset=utf-8' });
        }
        res.end(body);
    });
    s.on('upgrade', (req, sock) => {
        sock.write('HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n\r\n');
        sock.end();
    });
    s.listen(port, '127.0.0.1');
}
make('WEB', webPort);
make('DESKTOP', deskPort);
JS
"$NODE" "$TMP/mock-upstreams.cjs" "$WEB" "$DESK" > "$TMP/mock.log" 2>&1 &
MOCK_PID=$!

# ---------- 控制入口桩（模拟 cmd/main set-mode） ----------
cat > "$TMP/stub-main" <<'SH'
#!/usr/bin/env bash
set -u
printf '%s\n' "$*" >> "$STUB_LOG"
if [ -f "$STUB_FAIL" ]; then
    echo "stub refuse: $*" >&2
    exit 7
fi
[ "${1:-}" = "set-mode" ] || exit 2
case "${2:-}" in
    web|desktop) ;;
    *) echo "bad mode: ${2:-}" >&2; exit 2 ;;
esac
printf '%s' "$2" > "$MODE_FILE"
printf '{"phase":"ready","mode":"%s","reason":""}\n' "$2" > "$STATE_FILE"
SH
chmod +x "$TMP/stub-main"
export MODE_FILE STATE_FILE STUB_LOG STUB_FAIL

# ---------- 请求辅助 ----------
start_gateway() {
    local extra="$1"
    # shellcheck disable=SC2086
    "$NODE" "$GATEWAY" --port "$GW" --bind 127.0.0.1 --mode web \
        --mode-file "$MODE_FILE" --state-file "$STATE_FILE" \
        --token-file "$TOKEN_FILE" \
        --web-target "127.0.0.1:$WEB" --desktop-target "127.0.0.1:$DESK" \
        --log-file "$TMP/gateway.log" $extra >/dev/null 2>&1 &
    GW_PID=$!
    local i=0
    while [ "$i" -lt 60 ]; do
        if curl -sS --max-time 2 "http://127.0.0.1:$GW/_wb/health" > "$TMP/health.json" 2>/dev/null; then
            grep -q '"service":"workbuddy-gateway"' "$TMP/health.json" && return 0
        fi
        sleep 0.1
        i=$((i + 1))
    done
    fail "gateway 未启动"
}

req() {
    # req METHOD PATH EXPECT [curl args...]
    local method="$1" path="$2" expect="$3"; shift 3
    local code
    code="$(curl -sS --max-time 8 -X "$method" -o "$TMP/resp.body" -D "$TMP/resp.headers" \
        -w '%{http_code}' "http://127.0.0.1:$GW$path" "$@")" || fail "curl $method $path 失败"
    if [ "$code" != "$expect" ]; then
        fail "$method $path 期望 $expect，实际 $code（body: $(head -c 240 "$TMP/resp.body")）"
    fi
}
body_has() { grep -qF -- "$1" "$TMP/resp.body" || fail "响应体缺少：$1（head: $(head -c 240 "$TMP/resp.body")）"; }
header_has() { grep -qiF -- "$1" "$TMP/resp.headers" || fail "响应头缺少：$1"; }
json_get() {
    "$NODE" -e 'const d=JSON.parse(require("fs").readFileSync(0,"utf8"));const v=process.argv[1].split(".").reduce((o,k)=>o==null?undefined:o[k],d);console.log(typeof v==="object"?JSON.stringify(v):String(v))' "$1" < "$TMP/resp.body"
}
panel_csrf() {
    grep -o 'name="csrf" value="[0-9a-f]*"' "$TMP/resp.body" | head -n 1 | sed 's/.*value="//;s/"//'
}
COOKIE="Cookie: workbuddy_token=$TOKEN"
ORIGIN="Origin: http://127.0.0.1:$GW"

# 等待 mock 上游端口就绪
i=0
while [ "$i" -lt 50 ]; do
    if curl -sS --max-time 1 "http://127.0.0.1:$WEB/ping" >/dev/null 2>&1 && curl -sS --max-time 1 "http://127.0.0.1:$DESK/ping" >/dev/null 2>&1; then break; fi
    sleep 0.1
    i=$((i + 1))
done
[ "$i" -lt 50 ] || fail "mock 上游未就绪"
start_gateway "--control-cmd $TMP/stub-main"

echo "[1] health / auth / routes"
req GET "/_wb/health" 200
[ "$(json_get mode)" = "web" ] || fail "health mode"
[ "$(json_get ready)" = "true" ] || fail "health ready"
req GET "/" 401
req GET "/$TOKEN/" 200
body_has "WEB /$TOKEN/"
req GET "/$TOKEN/" 403 -H "Origin: http://evil.example"
req GET "/$TOKEN/desktop/" 302
header_has "location: /$TOKEN/"
req GET "/$TOKEN/desktop" 302
header_has "location: /$TOKEN/"
req GET "/$TOKEN/desktop/foo?x=1" 302
header_has "location: /$TOKEN/"

echo "[2] status JSON / panel auth"
req GET "/_wb/status" 401
req GET "/_wb/status" 200 -H "$COOKIE"
[ "$(json_get mode)" = "web" ] || fail "status mode"
[ "$(json_get control.available)" = "true" ] || fail "status control.available"
[ "$(json_get control.running)" = "false" ] || fail "status control.running"
req GET "/_wb/panel" 401
req GET "/$TOKEN/_wb/panel" 200
header_has "set-cookie: workbuddy_token="
body_has "模式控制"
body_has "切换到桌面模式"
CSRF="$(panel_csrf)"
[ -n "$CSRF" ] || fail "未找到 panel csrf"

echo "[3] panel POST validation / control switch"
req POST "/$TOKEN/_wb/panel" 403 -H "$ORIGIN" --data-urlencode "mode=desktop" --data-urlencode "csrf=bad"
req POST "/$TOKEN/_wb/panel" 403 -H "Origin: http://evil.example" --data-urlencode "mode=desktop" --data-urlencode "csrf=$CSRF"
req POST "/$TOKEN/_wb/panel" 400 -H "$ORIGIN" --data-urlencode "mode=shell" --data-urlencode "csrf=$CSRF"
req POST "/$TOKEN/_wb/panel" 303 -H "$ORIGIN" --data-urlencode "mode=desktop" --data-urlencode "csrf=$CSRF"
header_has "location: /$TOKEN/_wb/panel?msg=started"
for _ in $(seq 1 60); do
    req GET "/_wb/status" 200 -H "$COOKIE"
    [ "$(json_get control.running)" = "false" ] && [ "$(json_get control.exitCode)" = "0" ] && [ "$(json_get mode)" = "desktop" ] && break
    sleep 0.1
done
[ "$(json_get mode)" = "desktop" ] || fail "控制按钮未切到 desktop"
grep -qx "set-mode desktop" "$STUB_LOG" || fail "stub 未收到 set-mode desktop"
[ "$(cat "$MODE_FILE")" = "desktop" ] || fail "mode 文件未更新"

echo "[4] desktop routing / noVNC path / redirect"
req GET "/$TOKEN/" 302
header_has "location: /$TOKEN/desktop/"
req GET "/$TOKEN" 302
header_has "location: /$TOKEN/desktop/"
req GET "/$TOKEN/foo?x=1" 302
header_has "location: /$TOKEN/desktop/"
req GET "/$TOKEN/desktop/" 200
header_has "set-cookie: workbuddy_token="
body_has "DESKTOP /"
body_has "desktop/websockify"
cl_count="$(grep -ci '^content-length:' "$TMP/resp.headers" || true)"
[ "$cl_count" = "1" ] || fail "desktop 响应 Content-Length 数量应为 1，实际 $cl_count"
cl_declared="$(grep -i '^content-length:' "$TMP/resp.headers" | head -n1 | tr -d '\r' | awk '{print $2}')"
cl_actual="$(wc -c < "$TMP/resp.body" | tr -d ' ')"
[ "$cl_declared" = "$cl_actual" ] || fail "desktop 响应 Content-Length($cl_declared) 与 body 长度($cl_actual) 不符"
req GET "/$TOKEN/desktop" 302
header_has "location: /$TOKEN/desktop/"
req GET "/$TOKEN/desktop/foo?x=1" 200
body_has "DESKTOP /foo?x=1"

echo "[5] control failure reported, mode unchanged"
: > "$TMP/stub.fail"
req POST "/$TOKEN/_wb/panel" 303 -H "$ORIGIN" --data-urlencode "mode=web" --data-urlencode "csrf=$CSRF"
for _ in $(seq 1 60); do
    req GET "/_wb/status" 200 -H "$COOKIE"
    [ "$(json_get control.running)" = "false" ] && [ "$(json_get control.exitCode)" = "7" ] && break
    sleep 0.1
done
[ "$(json_get control.exitCode)" = "7" ] || fail "失败退出码未记录"
[ "$(json_get mode)" = "desktop" ] || fail "失败后模式不应变化"
[ "$(json_get control.message)" != "" ] || fail "失败输出未记录"
rm -f "$TMP/stub.fail"

echo "[6] control back to web, WS 101"
req POST "/$TOKEN/_wb/panel" 303 -H "$ORIGIN" --data-urlencode "mode=web" --data-urlencode "csrf=$CSRF"
for _ in $(seq 1 60); do
    req GET "/_wb/health" 200
    [ "$(json_get mode)" = "web" ] && break
    sleep 0.1
done
[ "$(json_get mode)" = "web" ] || fail "未切回 web"
"$NODE" - "$GW" "$TOKEN" <<'NODE'
const net = require('node:net');
const [port, token] = process.argv.slice(2);
const s = net.connect(Number(port), '127.0.0.1', () => {
  s.write(`GET /_wb/ws HTTP/1.1\r\nHost: 127.0.0.1:${port}\r\nConnection: Upgrade\r\nUpgrade: websocket\r\nSec-WebSocket-Version: 13\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\nCookie: workbuddy_token=${token}\r\n\r\n`);
});
let buf = '';
s.on('data', (d) => {
  buf += d.toString('latin1');
  if (buf.includes('\r\n\r\n')) {
    if (!/^HTTP\/1\.1 101/.test(buf)) { console.error(buf.slice(0, 200)); process.exit(1); }
    process.exit(0);
  }
});
s.on('error', (e) => { console.error(e.message); process.exit(1); });
setTimeout(() => { console.error('ws timeout'); process.exit(1); }, 3000);
NODE

echo "[7] switching page + corrupt mode"
printf '{"phase":"stopping-old","mode":"web","reason":"switching"}\n' > "$STATE_FILE"
# 切换途中进程仍存活：health 必须回 200（否则 App Center 判 APP_CRASH 并清图标），仅 ready=false
req GET "/_wb/health" 200
[ "$(json_get switching)" = "true" ] || fail "health switching"
[ "$(json_get ready)" = "false" ] || fail "health ready should be false while switching"
[ "$(json_get ok)" = "true" ] || fail "health ok should be true while switching"
req GET "/$TOKEN/" 503
body_has "模式切换中"
body_has "模式控制面板"
req GET "/$TOKEN/_wb/panel" 200
body_has "切换中"
printf 'garbage-mode' > "$MODE_FILE"
printf '{"phase":"ready","mode":"web","reason":""}\n' > "$STATE_FILE"
req GET "/_wb/health" 503
[ "$(json_get mode)" = "invalid" ] || fail "corrupt mode health"
req GET "/$TOKEN/" 503
body_has "模式文件不可用"
body_has "模式控制面板"
req GET "/$TOKEN/_wb/panel" 200
body_has "模式控制"

echo "[8] no control-cmd: panel stays usable, CLI hint"
kill "$GW_PID" 2>/dev/null; wait "$GW_PID" 2>/dev/null || true; GW_PID=""
printf 'web' > "$MODE_FILE"
start_gateway ""
req GET "/$TOKEN/_wb/panel" 200
body_has "未配置控制入口"
body_has "cmd/main set-mode"

echo "[9] backend watchdog: dead upstream triggers self-heal, health reports backend"
kill "$GW_PID" 2>/dev/null; wait "$GW_PID" 2>/dev/null || true; GW_PID=""
DOWN_PORT="$(free_port)"
: > "$STUB_LOG"
printf 'web' > "$MODE_FILE"
printf '{"phase":"ready","mode":"web","reason":""}\n' > "$STATE_FILE"
# 后端（--web-target）指向无人监听的端口：health 应显示 backend=down 并经 cmd/main set-mode 自愈
export WB_GATEWAY_WATCHDOG_INTERVAL_MS=150
export WB_GATEWAY_PROBE_TIMEOUT_MS=150
export WB_GATEWAY_HEAL_BASE_COOLDOWN_MS=200
start_gateway "--control-cmd $TMP/stub-main --web-target 127.0.0.1:$DOWN_PORT"
for _ in $(seq 1 50); do
    grep -qx "set-mode web" "$STUB_LOG" && break
    sleep 0.1
done
grep -qx "set-mode web" "$STUB_LOG" || fail "后端不可达时未调用 cmd/main set-mode web"
req GET "/_wb/health" 200
[ "$(json_get backend)" = "down" ] || fail "health backend 应为 down"
[ "$(json_get ready)" = "false" ] || fail "后端不可达时 health ready 应为 false"
[ "$(json_get ok)" = "true" ] || fail "后端不可达时 health 仍应 200/ok=true"
# 上游恢复后 backend=up、ready=true，且不再触发自愈
"$NODE" -e 'require("node:http").createServer((q,s)=>{s.writeHead(200);s.end("ok")}).listen(Number(process.argv[1]),"127.0.0.1")' "$DOWN_PORT" &
RECOVER_PID=$!
for _ in $(seq 1 50); do
    req GET "/_wb/health" 200
    [ "$(json_get backend)" = "up" ] && break
    sleep 0.1
done
[ "$(json_get backend)" = "up" ] || fail "上游恢复后 health backend 应为 up"
[ "$(json_get ready)" = "true" ] || fail "上游恢复后 health ready 应为 true"
before_count="$(grep -c "set-mode web" "$STUB_LOG" || true)"
sleep 0.5
req GET "/_wb/health" 200
after_count="$(grep -c "set-mode web" "$STUB_LOG" || true)"
[ "$before_count" = "$after_count" ] || fail "上游恢复后不应继续触发自愈（before=$before_count after=$after_count）"
unset WB_GATEWAY_WATCHDOG_INTERVAL_MS WB_GATEWAY_PROBE_TIMEOUT_MS WB_GATEWAY_HEAL_BASE_COOLDOWN_MS
kill "$RECOVER_PID" 2>/dev/null; wait "$RECOVER_PID" 2>/dev/null || true; RECOVER_PID=""

echo "全部通过（gateway mock 测试）"
