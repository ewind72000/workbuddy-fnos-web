#!/usr/bin/env bash
# P2 热修复（root）：补齐路径改写后遗留的会话历史项目目录（硬链接，不改源数据），
# 再执行 P1 热修复（adapter/shim/前端补丁 + 重启应用）。
# 用法：sudo bash scripts/p2-hotfix-deploy.sh [--ambiguous newest|oldest|largest|skip]
# 说明：先 --dry-run 查看计划：python3 scripts/fix-projects-legacy-links.py
set -euo pipefail

REPO="$(cd "$(dirname "$0")/.." && pwd)"
[ "$(id -u)" = 0 ] || { echo "请用 root 运行"; exit 1; }

echo "== 1/2 补齐会话历史项目目录（硬链接，仅新增，不改旧数据） =="
python3 "$REPO/scripts/fix-projects-legacy-links.py" --apply "$@"

echo "== 2/2 P1 热修复（adapter/shim/前端补丁 + 重启应用） =="
exec bash "$REPO/scripts/p1-hotfix-deploy.sh"
