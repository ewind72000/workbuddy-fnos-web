#!/bin/bash
#
# WorkBuddy 通用迁移统一入口（v2，薄包装）。
# 真正实现见 scripts/migrate-workbuddy-engine.py：
#   --preflight（默认，只读）/ --dry-run / --apply --yes /
#   --verify-only / --resume / --rollback
# 默认不修改任何数据、不停旧服务、不建软链、不就地授权旧恢复目录。
# 旧版参数 --skip-stop-old / --skip-symlink / --skip-restored-auth 仅按 no-op 兼容。
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "$0")" && pwd)"
ENGINE="${WB_MIGRATION_ENGINE:-$SCRIPT_DIR/migrate-workbuddy-engine.py}"
PY="${WB_MIGRATION_PYTHON:-python3}"

if [ ! -f "$ENGINE" ]; then
    echo "ERROR: 找不到迁移引擎: $ENGINE" >&2
    exit 1
fi

args=()
while [ $# -gt 0 ]; do
    case "$1" in
        --skip-stop-old|--skip-symlink|--skip-restored-auth)
            echo "WARN: $1 已废弃；新引擎默认不执行该旧行为，按 no-op 处理" >&2
            ;;
        *)
            args+=("$1")
            ;;
        esac
    shift
done

exec "$PY" "$ENGINE" "${args[@]}"
