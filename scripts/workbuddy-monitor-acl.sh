#!/usr/bin/env bash
# 给 workbuddy-monitor 的会话文件兜底通道补只读 ACL（配合 monitor.mjs 新路径）。
# 只授予 DSH 用户对 projects 目录树的只读+穿越权限，不改属主、不改其它数据。
# 以 root 运行：sudo bash scripts/workbuddy-monitor-acl.sh
set -euo pipefail

USER_NAME="${MONITOR_USER:-fn-deepseek-harness}"
APP_DATA="${WB_DATA_DIR:-/vol2/@appdata/workbuddy}"
WORKBUDDY_DIR="$APP_DATA/.workbuddy"
PROJECTS_DIR="$WORKBUDDY_DIR/projects"

[ "$(id -u)" = 0 ] || { echo "请用 root 运行"; exit 1; }
id "$USER_NAME" >/dev/null 2>&1 || { echo "缺少用户: $USER_NAME"; exit 1; }
[ -d "$PROJECTS_DIR" ] || { echo "缺少目录: $PROJECTS_DIR"; exit 1; }

# 1) 父目录只需穿越（--x），不授予列目录能力
setfacl -m "u:$USER_NAME:--x" "$APP_DATA"
setfacl -m "u:$USER_NAME:--x" "$WORKBUDDY_DIR"

# 2) projects 目录树只读+穿越（rX：目录 r-x，文件 r--），并对已有/新建子项继承
setfacl -R -m "u:$USER_NAME:rX" "$PROJECTS_DIR"
find "$PROJECTS_DIR" -type d -exec setfacl -d -m "u:$USER_NAME:rX" {} +

echo "ACL 已写入，校验："
su -s /bin/sh "$USER_NAME" -c "test -r '$PROJECTS_DIR' && echo '  projects 可读'"
su -s /bin/sh "$USER_NAME" -c "ls '$PROJECTS_DIR' >/dev/null 2>&1 && echo '  readdir OK'"
echo "撤销：setfacl -R -x u:$USER_NAME '$PROJECTS_DIR' && setfacl -x u:$USER_NAME '$WORKBUDDY_DIR' '$APP_DATA'"
