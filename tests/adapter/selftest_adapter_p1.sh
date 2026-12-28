#!/usr/bin/env bash
# workbuddy-fnos-web 项目原创实现，以 MIT 许可发布。
#
# P1 适配层热修复自测（无需 WorkBuddy runtime/root/真实浏览器）：
#   - adapter/server.mjs 与 shim.js 语法检查
#   - LOCAL_REQUESTS 中桌面本地 RPC 默认应答存在
#   - shim 的 wb-cover:// 还原桥存在
#   - scripts/patch_runtime_outbound.py 的补丁、幂等与错误路径
#
# 用法：bash tests/adapter/selftest_adapter_p1.sh
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
NODE="${NODE:-node}"
ADAPTER="$ROOT/fpk/patched/app/adapter"
TMP="$(mktemp -d "${TMPDIR:-/tmp}/wb-adapter-p1-selftest.XXXXXX")"
trap 'rm -rf "$TMP"' EXIT

fail() { echo "FAIL: $*" >&2; exit 1; }

"$NODE" --check "$ADAPTER/server.mjs" || fail "server.mjs 语法错误"
"$NODE" --check "$ADAPTER/shim.js" || fail "shim.js 语法错误"
"$NODE" "$ROOT/tests/adapter/selftest_static_assets.mjs" || fail "静态资源 gzip/ETag 自测失败"
for needle in \
    "app:getAutoLaunchEnabled" \
    "app:setAutoLaunchEnabled" \
    "window:getBundledRuntimeConfig" \
    "window:saveBundledRuntimeConfig"; do
    grep -q "$needle" "$ADAPTER/server.mjs" || fail "LOCAL_REQUESTS 缺少 $needle"
done
grep -q "installCoverUrlBridge" "$ADAPTER/shim.js" || fail "shim 缺少 installCoverUrlBridge"
grep -Fq "window.__workbuddyDevtoolsTerminal = {" "$ADAPTER/shim.js" || fail "shim 缺少终端桥 stub"
grep -Fq "list: async () => []" "$ADAPTER/shim.js" || fail "shim 终端桥缺少 list"
grep -Fq "createWebWindowManager" "$ADAPTER/shim.js" || fail "shim 缺少 Web 窗口管理器"
grep -Fq "window.__wbHostMenuCommand = (commandId) => runMenuCommand(commandId);" "$ADAPTER/shim.js" || fail "shim 缺少菜单命令入口"
grep -Fq "wb:windows:opened" "$ADAPTER/shim.js" || fail "shim 缺少窗口事件桥"
grep -Fq "window.__workbuddyResourceMonitor = {" "$ADAPTER/shim.js" || fail "shim 缺少资源占用桥"
grep -Fq "installMobileLayoutFixes" "$ADAPTER/shim.js" || fail "shim 缺少手机端布局修复"
grep -Fq "wb-mobile-layout" "$ADAPTER/shim.js" || fail "shim 缺少移动布局类同步"
grep -Fq "installMobileImaPanel" "$ADAPTER/shim.js" || fail "shim 缺少手机端 ima 原生面板"
grep -Fq "wb-ima-m-host iframe.ima-library-view__iframe" "$ADAPTER/shim.js" || fail "shim 缺少 ima 原生面板隐藏 iframe 样式"
grep -Fq "installMobileLexiangHint" "$ADAPTER/shim.js" || fail "shim 缺少手机端乐享登录提示"
grep -Fq "wb-lexiang-m-hint" "$ADAPTER/shim.js" || fail "shim 缺少乐享提示条样式"
grep -Fq "const workbuddyUA = /workbuddy|learnbuddy/i.test(navigator.userAgent || '')" "$ADAPTER/shim.js" || fail "shim 缺少普通浏览器 UA 判定"
grep -Fq "新窗口打开授权页" "$ADAPTER/shim.js" || fail "shim 缺少乐享新窗口打开授权页按钮"
grep -Fq "window.__WB_LOG_DIR__" "$ADAPTER/server.mjs" || fail "server 未注入日志目录"
grep -q "tokenPrefix}/_wb/ext/" "$ADAPTER/server.mjs" || fail "扩展资源 URL 未带 token 路径"
grep -q "wb-cover://cover/?u=" "$ADAPTER/shim.js" || fail "shim 缺少 wb-cover 还原"
grep -Fq "url.pathname === '/_wb/diag'" "$ADAPTER/server.mjs" || fail "server 缺少前端诊断上报路由"
grep -q "window.__wbDiag = report" "$ADAPTER/shim.js" || fail "shim 缺少前端诊断上报钩子"
grep -Fq -- '--user-agent=${browser_ua}' "$ROOT/fpk/base/cmd/main" || fail "browser UA 启动参数缺失"
grep -Fq 'WorkBuddy/5.11.8' "$ROOT/fpk/base/cmd/main" || fail "browser UA 缺少 WorkBuddy 标识"
grep -Fq 'TMPDIR: WB_TMP_DIR' "$ADAPTER/server.mjs" || fail "daemon TMPDIR 隔离缺失"
grep -Fq "CODEBUDDY_SANDBOX_CENTER_START_MODE" "$ADAPTER/server.mjs" || fail "daemon 未注入 sandbox-center 启动模式"
grep -Fq "WORKBUDDY_WEB_SHARED_CENTER: '1'" "$ADAPTER/server.mjs" || fail "daemon 未注入共享沙箱中心开关"
grep -Fq "'spawn-if-missing'" "$ADAPTER/server.mjs" || fail "sandbox-center 启动模式默认值缺失"
grep -Fq "staticIfNoneMatch" "$ADAPTER/server.mjs" || fail "server 缺少 ETag/If-None-Match 304 支持"
grep -Fq "serveStaticAsset" "$ADAPTER/server.mjs" || fail "server 缺少静态资源 gzip/ETag 公共处理"

PATCHER="$ROOT/scripts/patch_runtime_outbound.py"
cat > "$TMP/ahs.js" <<'EOF'
function validateOutboundMessage(n, e) { const s=Math.min(1e5,e); return s; }
EOF
python3 "$PATCHER" "$TMP/ahs.js" >/dev/null
grep -q 's=Math.min(1e6,e)' "$TMP/ahs.js" || fail "outbound 补丁未生效"
python3 "$PATCHER" "$TMP/ahs.js" >/dev/null || fail "outbound 补丁幂等重跑失败"

echo 'no anchor' > "$TMP/bad.js"
if python3 "$PATCHER" "$TMP/bad.js" >/dev/null 2>&1; then fail "缺少锚点应失败"; fi
echo 'const s=Math.min(1e5,e); const s=Math.min(1e5,e);' > "$TMP/dup.js"
if python3 "$PATCHER" "$TMP/dup.js" >/dev/null 2>&1; then fail "重复锚点应失败"; fi

# patch_runtime_sandbox_center.py：daemon 内置沙箱中心装配 + START_MODE 透传 + 旧注入清理 + 幂等 + 错误路径
SPATCH="$ROOT/scripts/patch_runtime_sandbox_center.py"
mkdir -p "$TMP/sandbox-main"
cat > "$TMP/sandbox-main/sidecar-manager.js" <<'EOF'
function g(a,s){copyProcessEnv(a,s,[...W,`SANDBOX_CENTER_IPC_ADDRESS`,`OTEL_LOG_RAW_API_BODIES`]);}
function g2(a,s){for(let e of[...W,`SANDBOX_CENTER_IPC_ADDRESS`]){let t=process.env[e];t&&(s[e]=t)}}
EOF
cat > "$TMP/sandbox-main/server.js" <<'EOF'
function h(n,i){for(let e of[...R._,`OTEL_LOG_RAW_API_BODIES`]){let t=n[e];t&&(i[e]=t)}}
EOF
cat > "$TMP/sandbox-main/daemon-app-server-main.js" <<'EOF'
function boot(){let I=he.t(Te,{database:F,getColorScheme:()=>C.window.getColorScheme()});initLocalModelRegistry();}
async function stop(){D.disposeMigrationRuntimeHandlers?.(),D.hostPowerEvents?.dispose(),D.productRouteSubscription?.dispose(),D.editorSdkSandboxPolicySubscription?.dispose(),await D.pacRpc?.close()}
EOF
cat > "$TMP/sandbox-main/daemon-bootstrap.js" <<'EOF'
function boot(){let Z=await y.t({celljs:e,resolveHarnessRuntimeAssetPath:createHarnessRuntimeAssetResolver(i.resourcesPath),serverFetch:q});}
EOF
python3 "$SPATCH" "$TMP/sandbox-main" >/dev/null || fail "sandbox-center 补丁失败"
grep -q 'SANDBOX_CENTER_IPC_ADDRESS`,`SANDBOX_CENTER_UID`,`CODEBUDDY_SANDBOX_CENTER_START_MODE`' "$TMP/sandbox-main/sidecar-manager.js" || fail "sidecar-manager sandbox 环境透传未生效"
grep -q 'SANDBOX_CENTER_IPC_ADDRESS`,`SANDBOX_CENTER_UID`,`CODEBUDDY_SANDBOX_CENTER_START_MODE`,`OTEL_LOG_RAW_API_BODIES`' "$TMP/sandbox-main/server.js" || fail "server sandbox 环境透传未生效"
grep -Fq 'assembleSandboxCenter:process.env.WORKBUDDY_WEB_SHARED_CENTER===`1`' "$TMP/sandbox-main/daemon-bootstrap.js" || fail "daemon 未启用内置 sandbox-center 装配"
python3 "$SPATCH" "$TMP/sandbox-main" >/dev/null || fail "sandbox-center 补丁幂等重跑失败"
mkdir -p "$TMP/sandbox-old"
cp "$TMP/sandbox-main/sidecar-manager.js" "$TMP/sandbox-old/sidecar-manager.js"
cp "$TMP/sandbox-main/server.js" "$TMP/sandbox-old/server.js"
cp "$TMP/sandbox-main/daemon-bootstrap.js" "$TMP/sandbox-old/daemon-bootstrap.js"
python3 - "$SPATCH" "$TMP/sandbox-old/daemon-app-server-main.js" <<'PYB'
import sys
ns = {"__name__": "patchsrc"}
exec(open(sys.argv[1], encoding="utf-8").read(), ns)
open(sys.argv[2], "w", encoding="utf-8").write(
    ns["DAEMON_ANCHOR"] + ns["DAEMON_INJECT"] + "\n"
    + "async function stop(){" + ns["DAEMON_DISPOSE_NEW"] + "D.productRouteSubscription?.dispose()}\n"
)
PYB
python3 "$SPATCH" "$TMP/sandbox-old" >/dev/null || fail "旧沙箱中心注入清理失败"
if grep -q 'wb-web sandbox-center' "$TMP/sandbox-old/daemon-app-server-main.js"; then fail "旧 daemon 注入未清理"; fi
if grep -q 'await Promise.resolve(D.sandboxCenter?.dispose?.())' "$TMP/sandbox-old/daemon-app-server-main.js"; then fail "旧 dispose 未还原"; fi
if ! grep -Fq 'D.hostPowerEvents?.dispose(),D.productRouteSubscription?.dispose(),' "$TMP/sandbox-old/daemon-app-server-main.js"; then fail "清理旧注入后原语句被破坏"; fi
python3 "$SPATCH" "$TMP/sandbox-old" >/dev/null || fail "清理旧注入幂等重跑失败"
mkdir -p "$TMP/sandbox-bad"
echo 'no anchor' > "$TMP/sandbox-bad/sidecar-manager.js"
echo 'no anchor' > "$TMP/sandbox-bad/server.js"
if python3 "$SPATCH" "$TMP/sandbox-bad" >/dev/null 2>&1; then fail "sandbox-center 缺锚点应失败"; fi
echo 'copyProcessEnv(a,s,[...W,`SANDBOX_CENTER_IPC_ADDRESS`,`OTEL_LOG_RAW_API_BODIES`]);copyProcessEnv(a,s,[...W,`SANDBOX_CENTER_IPC_ADDRESS`,`OTEL_LOG_RAW_API_BODIES`]);' > "$TMP/sandbox-bad/sidecar-manager.js"
echo 'for(let e of[...R._,`OTEL_LOG_RAW_API_BODIES`]){let t=n[e];t&&(i[e]=t)}' > "$TMP/sandbox-bad/server.js"
if python3 "$SPATCH" "$TMP/sandbox-bad" >/dev/null 2>&1; then fail "sandbox-center 重复锚点应失败"; fi
mkdir -p "$TMP/sandbox-bad-daemon"
echo 'copyProcessEnv(a,s,[...W,`SANDBOX_CENTER_IPC_ADDRESS`,`OTEL_LOG_RAW_API_BODIES`]);' > "$TMP/sandbox-bad-daemon/sidecar-manager.js"
echo 'for(let e of[...W,`SANDBOX_CENTER_IPC_ADDRESS`]){let t=process.env[e];t&&(s[e]=t)}' >> "$TMP/sandbox-bad-daemon/sidecar-manager.js"
echo 'for(let e of[...R._,`OTEL_LOG_RAW_API_BODIES`]){let t=n[e];t&&(i[e]=t)}' > "$TMP/sandbox-bad-daemon/server.js"
echo 'no anchor' > "$TMP/sandbox-bad-daemon/daemon-app-server-main.js"
if python3 "$SPATCH" "$TMP/sandbox-bad-daemon" >/dev/null 2>&1; then fail "daemon 入口缺锚点应失败"; fi

# patch_runtime_renderer.py：隐藏 keep-alive 的 Router 兼容补丁 + fallback grant 缓存修复 + lexiang iframe 守卫 + 窄屏运行记录抽屉补丁
RPATCH="$ROOT/scripts/patch_runtime_renderer.py"
mkdir -p "$TMP/assets"
echo 'export{useInRouterContext as C,MemoryRouter as a};' > "$TMP/assets/dist-test.js"
cat > "$TMP/assets/renderer-test.js" <<'EOF'
function createExtensionFederationHost(e){class ExtensionErrorBoundary extends e.Component{}return a(_.component,d??{})}
let d=g.get(e);if(d){if(d.until>o()){if(!methodsSupport(d.allowedMethods,e,t))throw new f(c.METHOD_UNKNOWN,`Extension Local RPC method is unavailable: ${e}/${t}`);return s?.(),checkDemand(),invokeHostFallback(e,t,r,d.fallbackToken,d.fallbackResultVersion,void 0,n(l?.diagnostics))}g.delete(e)}
EOF
cat > "$TMP/assets/lexiang-test.js" <<'EOF'
let t=(await r.getProductConfiguration?.())?.privateHost?.lexiangHost;!e&&t&&l(M(t))
EOF
cat > "$TMP/assets/auth-test.js" <<'EOF'
(0,g.useEffect)(()=>{let e=c.current;if(!e||!u||!s)return;let t=document.createElement(`webview`);return t.setAttribute(`src`,s),t.className=`lexiang-auth-webview`,e.appendChild(t),()=>{t.parentNode===e&&e.removeChild(t)}},[u,s])
EOF
cat > "$TMP/assets/toast-manage-test.js" <<'EOF'
export{toast as r};toast.error=(e,t={})=>toast({...t,message:e,type:`error`})
EOF
cat > "$TMP/assets/common-test.js" <<'EOF'
function openRun(){c.detail.open(S?{view:`custom`,conversationId:n,surfaceId:`automation-artifact`,ownerId:`automation-artifact:${r}`,data:{automationId:t,recordId:r,artifactId:S}}:{view:`custom`,conversationId:n,surfaceId:`automation-runs`,ownerId:`automation-runs:${t}`,data:{automationId:t,recordId:r},widthSlot:j0,restoreAfterArtifactsClosed:!0}),a(`/conversation/${encodeURIComponent(n)}${w}`)}
(0,Q.useEffect)(()=>{j&&o&&h&&g&&y&&w.current!==y&&(w.current=y,i.view.detail.open(S?{view:`custom`,conversationId:e,surfaceId:`automation-artifact`,ownerId:`automation-artifact:${g}`,data:{automationId:h,recordId:g,artifactId:S}}:{view:`custom`,conversationId:e,surfaceId:`automation-runs`,ownerId:`automation-runs:${h}`,data:{automationId:h,recordId:g},restoreAfterArtifactsClosed:!0,widthSlot:j0,instant:!0}))},[i,h,e,o,g,y,j,S])
EOF
cat > "$TMP/assets/src-test.js" <<'EOF'
St=(0,Q.useCallback)((e,n)=>{if(ut.current.has(e)){mt(r=>{let i=r[e]??3,a=nextVisibleCount(i,n,3);return i===a?r:{...r,[e]:a}});return}gt(r=>{
for(let n of e)ut.current.has(n)||r[n]===void 0||(delete r[n],persistGroupVisibleCount(n,5),i=!0)
EOF
mkdir -p "$TMP/skeleton"
echo 'let H=setTimeout(()=>{b||V()},25e3);' > "$TMP/skeleton/skeleton-bootstrap.js"
python3 "$RPATCH" "$TMP/assets" >/dev/null || fail "renderer 补丁失败"
grep -q '__wbEnsureExtensionRouter' "$TMP/assets/renderer-test.js" || fail "renderer 补丁未生效"
grep -q '__wbPatchUseInRouterContext' "$TMP/assets/renderer-test.js" || fail "renderer 补丁缺少路由检测"
grep -q 'fallback grant is (invalid|stale)' "$TMP/assets/renderer-test.js" || fail "renderer 补丁缺少 fallback grant 缓存清理"
grep -q '!window.__wbWebAdapter&&l(M(t))' "$TMP/assets/lexiang-test.js" || fail "lexiang iframe 守卫未生效"
grep -Fq 'createElement(window.__wbWebAdapter?`iframe`:`webview`)' "$TMP/assets/auth-test.js" || fail "乐享授权页 iframe 补丁未生效"
grep -q 'window.__wbDiag&&window.__wbDiag(`toast.error`' "$TMP/assets/toast-manage-test.js" || fail "toast 诊断补丁未生效"
grep -Fq 'if(!fn&&ut.current.has(e)){mt(r=>{let i=r[e]??3' "$TMP/assets/src-test.js" || fail "定时任务分组 show-more 补丁未生效"
grep -Fq 'for(let n of e)(!fn&&ut.current.has(n))||r[n]===void 0||(' "$TMP/assets/src-test.js" || fail "定时任务分组 collapse 补丁未生效"
grep -Fq 'window.innerWidth<=640&&!S?l.close():c.detail.open(' "$TMP/assets/common-test.js" || fail "窄屏运行记录抽屉关闭补丁未生效"
grep -Fq 'window.innerWidth>640&&(w.current=y,i.view.detail.open(S?' "$TMP/assets/common-test.js" || fail "窄屏运行记录路由自动打开守卫未生效"
grep -Fq 'window.__wbWebAdapter?12e4:25e3' "$TMP/skeleton/skeleton-bootstrap.js" || fail "骨架页 25s 超时放宽补丁未生效"
python3 "$RPATCH" "$TMP/assets" >/dev/null || fail "renderer 补丁幂等重跑失败"
mkdir -p "$TMP/bad-assets"
mkdir -p "$TMP/bad-assets/skeleton"
echo 'let H=setTimeout(()=>{b||V()},25e3);' > "$TMP/bad-assets/skeleton/skeleton-bootstrap.js"
echo 'export{useInRouterContext as C,MemoryRouter as a};' > "$TMP/bad-assets/dist-test.js"
cat > "$TMP/bad-assets/lexiang-test.js" <<'EOF'
let t=(await r.getProductConfiguration?.())?.privateHost?.lexiangHost;!e&&t&&l(M(t))
EOF
echo 'function createExtensionFederationHost(e){return 1}' > "$TMP/bad-assets/renderer-test.js"
if python3 "$RPATCH" "$TMP/bad-assets" >/dev/null 2>&1; then fail "renderer 缺少锚点应失败"; fi

echo "全部通过（adapter P1 自测）"
