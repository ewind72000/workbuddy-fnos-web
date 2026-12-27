#!/usr/bin/env bash
# P1 热修复：覆盖 Web adapter/server、shim 并给 agent-harness 打节点上限补丁。
# 以 root 运行；不改动业务数据，自动备份被替换文件后重启 App Center 应用。
set -euo pipefail

REPO="$(cd "$(dirname "$0")/.." && pwd)"
APP_CTR="${APP_CTR:-/vol2/@appcenter/workbuddy}"
ADAPTER_DIR="$APP_CTR/adapter"
RENDERER_DIR="$APP_CTR/runtime/renderer/assets"
RUNTIME_AHS="$APP_CTR/runtime/node_modules/@genie/agent-harness/lib/server/agent-harness-server.js"
CLI="${APPCENTER_CLI:-/usr/trim/bin/appcenter-cli}"
TS="$(date +%Y%m%d-%H%M%S)"
BACKUP="/root/workbuddy-p1-hotfix-$TS"

[ "$(id -u)" = 0 ] || { echo "请用 root 运行"; exit 1; }
for f in "$ADAPTER_DIR/server.mjs" "$ADAPTER_DIR/shim.js" "$RUNTIME_AHS"; do
  [ -f "$f" ] || { echo "缺少文件: $f"; exit 1; }
done
[ -d "$RENDERER_DIR" ] || { echo "缺少目录: $RENDERER_DIR"; exit 1; }
id workbuddy >/dev/null 2>&1 || { echo "缺少 workbuddy 系统用户"; exit 1; }

mkdir -p "$BACKUP"
cp -a "$ADAPTER_DIR/server.mjs" "$BACKUP/server.mjs"
cp -a "$ADAPTER_DIR/shim.js" "$BACKUP/shim.js"
cp -a "$RUNTIME_AHS" "$BACKUP/agent-harness-server.js"
cp -a "$RENDERER_DIR"/renderer-*.js "$BACKUP/" 2>/dev/null || true
cp -a "$RENDERER_DIR"/lexiang-*.js "$BACKUP/" 2>/dev/null || true
echo "备份完成: $BACKUP"

install -m 0664 -o workbuddy -g workbuddy "$REPO/fpk/patched/app/adapter/server.mjs" "$ADAPTER_DIR/server.mjs"
install -m 0664 -o workbuddy -g workbuddy "$REPO/fpk/patched/app/adapter/shim.js" "$ADAPTER_DIR/shim.js"
python3 "$REPO/scripts/patch_runtime_outbound.py" "$RUNTIME_AHS"
chown workbuddy:workbuddy "$RUNTIME_AHS" 2>/dev/null || true
python3 "$REPO/scripts/patch_runtime_renderer.py" "$RENDERER_DIR"
chown workbuddy:workbuddy "$RENDERER_DIR"/renderer-*.js "$RENDERER_DIR"/lexiang-*.js 2>/dev/null || true

echo "已更新 adapter/server.mjs、adapter/shim.js、agent-harness-server.js，重启应用…"
"$CLI" stop workbuddy >/dev/null 2>&1 || true
sleep 2
"$CLI" start workbuddy
for i in $(seq 1 30); do
  if curl -fsS --max-time 2 http://127.0.0.1:28471/_wb/health 2>/dev/null | grep -q '"ok":true'; then
    echo "health OK"
    exit 0
  fi
  sleep 1
done
echo "启动后 30s 健康检查未通过"
"$CLI" status workbuddy 2>&1 || true
exit 1
