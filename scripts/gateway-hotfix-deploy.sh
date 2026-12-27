#!/usr/bin/env bash
# 方案 A 热修复：更新部署中的 gateway/server.mjs，使非当前模式入口自动 302 跳转。
# 以 root 运行；不改动业务数据，自动备份被替换文件后重启 App Center 应用。
set -euo pipefail

REPO="$(cd "$(dirname "$0")/.." && pwd)"
APP_CTR="${APP_CTR:-/vol2/@appcenter/workbuddy}"
GATEWAY="$APP_CTR/gateway/server.mjs"
SRC="$REPO/fpk/patched/app/gateway/server.mjs"
CLI="${APPCENTER_CLI:-/usr/trim/bin/appcenter-cli}"
TS="$(date +%Y%m%d-%H%M%S)"
BACKUP="/root/workbuddy-gateway-hotfix-$TS"

[ "$(id -u)" = 0 ] || { echo "请用 root 运行"; exit 1; }
[ -f "$GATEWAY" ] || { echo "缺少文件: $GATEWAY"; exit 1; }
[ -f "$SRC" ] || { echo "缺少文件: $SRC"; exit 1; }
id workbuddy >/dev/null 2>&1 || { echo "缺少 workbuddy 系统用户"; exit 1; }

if command -v node >/dev/null 2>&1; then
  node --check "$SRC"
fi

mkdir -p "$BACKUP"
cp -a "$GATEWAY" "$BACKUP/server.mjs"
echo "备份完成: $BACKUP"

install -m 0775 -o workbuddy -g workbuddy "$SRC" "$GATEWAY"
echo "已更新 gateway/server.mjs，重启应用…"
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
echo "回滚：cp -a $BACKUP/server.mjs $GATEWAY && $CLI stop workbuddy && $CLI start workbuddy"
exit 1
