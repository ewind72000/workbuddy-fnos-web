#!/usr/bin/env bash
# P1 热修复：覆盖 Web adapter/server、shim 并给 agent-harness 打节点上限补丁。
# 以 root 运行；不改动业务数据，自动备份被替换文件后重启 App Center 应用。
set -euo pipefail

REPO="$(cd "$(dirname "$0")/.." && pwd)"
APP_CTR="${APP_CTR:-/vol2/@appcenter/workbuddy}"
ADAPTER_DIR="$APP_CTR/adapter"
BIN_MAIN="/var/apps/workbuddy/cmd/main"
RENDERER_DIR="$APP_CTR/runtime/renderer/assets"
RENDERER_SKELETON="$APP_CTR/runtime/renderer/skeleton/skeleton-bootstrap.js"
RUNTIME_AHS="$APP_CTR/runtime/node_modules/@genie/agent-harness/lib/server/agent-harness-server.js"
RUNTIME_MAIN="$APP_CTR/runtime/main"
CLI="${APPCENTER_CLI:-/usr/trim/bin/appcenter-cli}"
TS="$(date +%Y%m%d-%H%M%S)"
BACKUP="/root/workbuddy-p1-hotfix-$TS"

[ "$(id -u)" = 0 ] || { echo "请用 root 运行"; exit 1; }
for f in "$ADAPTER_DIR/server.mjs" "$ADAPTER_DIR/shim.js" "$RUNTIME_AHS" "$BIN_MAIN"; do
  [ -f "$f" ] || { echo "缺少文件: $f"; exit 1; }
done
[ -d "$RENDERER_DIR" ] || { echo "缺少目录: $RENDERER_DIR"; exit 1; }
id workbuddy >/dev/null 2>&1 || { echo "缺少 workbuddy 系统用户"; exit 1; }

mkdir -p "$BACKUP"
cp -a "$ADAPTER_DIR/server.mjs" "$BACKUP/server.mjs"
cp -a "$ADAPTER_DIR/shim.js" "$BACKUP/shim.js"
cp -a "$RUNTIME_AHS" "$BACKUP/agent-harness-server.js"
cp -a "$RUNTIME_MAIN/sidecar-manager.js" "$BACKUP/sidecar-manager.js"
cp -a "$RUNTIME_MAIN/server.js" "$BACKUP/server.js"
cp -a "$RUNTIME_MAIN/daemon-app-server-main.js" "$BACKUP/daemon-app-server-main.js"
cp -a "$RUNTIME_MAIN/daemon-bootstrap.js" "$BACKUP/daemon-bootstrap.js"
cp -a "$BIN_MAIN" "$BACKUP/cmd-main"
cp -a "$RENDERER_DIR"/renderer-*.js "$BACKUP/" 2>/dev/null || true
cp -a "$RENDERER_DIR"/lexiang-*.js "$BACKUP/" 2>/dev/null || true
cp -a "$RENDERER_DIR"/src-*.js "$BACKUP/" 2>/dev/null || true
cp -a "$RENDERER_DIR"/dist-*.js "$BACKUP/" 2>/dev/null || true
cp -a "$RENDERER_DIR"/auth-*.js "$BACKUP/" 2>/dev/null || true
cp -a "$RENDERER_DIR"/toast-manage-*.js "$BACKUP/" 2>/dev/null || true
cp -a "$RENDERER_DIR"/common-*.js "$BACKUP/" 2>/dev/null || true
cp -a "$RENDERER_SKELETON" "$BACKUP/" 2>/dev/null || true
echo "备份完成: $BACKUP"

install -m 0664 -o workbuddy -g workbuddy "$REPO/fpk/patched/app/adapter/server.mjs" "$ADAPTER_DIR/server.mjs"
install -m 0664 -o workbuddy -g workbuddy "$REPO/fpk/patched/app/adapter/shim.js" "$ADAPTER_DIR/shim.js"
install -m 0755 -o root -g root "$REPO/fpk/base/cmd/main" "$BIN_MAIN"
python3 "$REPO/scripts/patch_runtime_outbound.py" "$RUNTIME_AHS"
chown workbuddy:workbuddy "$RUNTIME_AHS" 2>/dev/null || true
python3 "$REPO/scripts/patch_runtime_sandbox_center.py" "$RUNTIME_MAIN"
chown workbuddy:workbuddy "$RUNTIME_MAIN/sidecar-manager.js" "$RUNTIME_MAIN/server.js" "$RUNTIME_MAIN/daemon-app-server-main.js" "$RUNTIME_MAIN/daemon-bootstrap.js" 2>/dev/null || true
python3 "$REPO/scripts/patch_runtime_renderer.py" "$RENDERER_DIR"
# 补丁脚本 root 运行时可能新建 root 属主的 JS（原子替换）；这会导致 workbuddy 服务
# 无法读取渲染资源。只回收渲染资源 JS 中属 root 的文件，不触碰其它文件。
find "$RENDERER_DIR" -maxdepth 1 -name '*.js' -user root -exec chown workbuddy:workbuddy {} + 2>/dev/null || true
find "$APP_CTR/runtime/renderer/skeleton" -maxdepth 1 -name '*.js' -user root -exec chown workbuddy:workbuddy {} + 2>/dev/null || true

echo "已更新 adapter/server.mjs、adapter/shim.js、agent-harness-server.js、runtime/main 补丁、cmd/main 与前端补丁，重启应用…"
"$CLI" stop workbuddy >/dev/null 2>&1 || true
sleep 2
"$CLI" start workbuddy
for i in $(seq 1 30); do
  if curl -fsS --max-time 2 http://127.0.0.1:28471/_wb/health 2>/dev/null | grep -q '"ok":true'; then
    echo "health OK"
    echo "前端诊断：复现后在日志中查看 grep frontend-diag /vol2/@appdata/workbuddy/logs/adapter.log"
    exit 0
  fi
  sleep 1
done
echo "启动后 30s 健康检查未通过"
"$CLI" status workbuddy 2>&1 || true
exit 1
