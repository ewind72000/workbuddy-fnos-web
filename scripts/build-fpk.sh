#!/bin/bash
# workbuddy-fnos-web 项目原创实现，以 MIT 许可发布。
#
# 在本地从官方 WorkBuddy Linux x64 .deb 构建 fnOS 应用包（.fpk）。
# 仓库不包含任何 WorkBuddy 运行时；构建时现场解包、打补丁并打包。
#
# 用法：
#   bash scripts/build-fpk.sh --deb /path/to/WorkBuddy-linux-x64-deb-<ver>.deb [选项]
#
# 选项：
#   --deb <file>      官方 .deb 安装包（必填）
#   --work <dir>      构建工作目录（默认 <仓库>/build）
#   --out <file>      输出 fpk 路径（默认 <仓库>/dist/workbuddy-<版本>-x86.fpk）
#   --fnpack <bin>    fnpack 可执行文件（默认 $WB_FNPACK 或 /usr/local/bin/fnpack，其次 PATH）
#   --keep            保留工作目录中的中间产物（默认构建成功后清理）
#   -h | --help
#
# 依赖：bash、ar、tar（支持 xz）、python3、sha256sum、fnpack。
# 构建流程：
#   1) ar x + tar -xf 解出 deb 载荷，取 /opt/WorkBuddy/resources 与 64/256 图标
#   2) python3 scripts/asar_extract.py 解包 app.asar 到 <work>/app/runtime，
#      再合并 app.asar.unpacked 的内容，并重建 8 条相对符号链接
#   3) python3 scripts/patch_runtime_server.py 打 OAuth 回调基址环境变量补丁
#   4) 复制 fpk/base 与 fpk/patched/app/{adapter,gateway}，生成图标
#   5) fnpack build --nosign 出包
#
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO="$(dirname "$SCRIPT_DIR")"

DEB=""
WORK="$REPO/build"
OUT=""
FNPACK="${WB_FNPACK:-}"
KEEP=0

die() { echo "ERROR: $*" >&2; exit 1; }
log() { echo "[build-fpk] $*"; }

while [ $# -gt 0 ]; do
    case "$1" in
        --deb) shift; [ $# -gt 0 ] || die "--deb 需要一个文件路径"; DEB="$1" ;;
        --work) shift; [ $# -gt 0 ] || die "--work 需要一个目录路径"; WORK="$1" ;;
        --out) shift; [ $# -gt 0 ] || die "--out 需要一个文件路径"; OUT="$1" ;;
        --fnpack) shift; [ $# -gt 0 ] || die "--fnpack 需要一个可执行文件"; FNPACK="$1" ;;
        --keep) KEEP=1 ;;
        -h|--help) sed -n '2,27p' "$0"; exit 0 ;;
        *) die "未知参数：$1（--help 查看用法）" ;;
    esac
    shift
done

[ -n "$DEB" ] || die "必须用 --deb 指定官方 WorkBuddy .deb 安装包"
[ -f "$DEB" ] || die "deb 不存在：$DEB"
for tool in ar tar python3 sha256sum; do
    command -v "$tool" >/dev/null 2>&1 || die "缺少命令：$tool"
done
if [ -z "$FNPACK" ]; then
    if [ -x /usr/local/bin/fnpack ]; then
        FNPACK=/usr/local/bin/fnpack
    else
        FNPACK="$(command -v fnpack 2>/dev/null || true)"
    fi
fi
[ -n "$FNPACK" ] && [ -x "$FNPACK" ] || die "未找到 fnpack（用 --fnpack 或 WB_FNPACK 指定）"

VERSION="$(sed -n 's/^version[[:space:]]*=[[:space:]]*//p' "$REPO/fpk/base/manifest" | head -1 | tr -d ' \r')"
[ -n "$VERSION" ] || die "无法从 fpk/base/manifest 读取 version"

BUILD="$WORK"
DEB_DIR="$BUILD/.deb"
APP="$BUILD/app"
RUNTIME="$APP/runtime"
[ -n "$OUT" ] || OUT="$REPO/dist/workbuddy-${VERSION}-x86.fpk"

log "版本 ${VERSION}，工作目录 ${BUILD}"
mkdir -p "$BUILD"
rm -rf "$DEB_DIR" "$APP"
rm -f "$BUILD/cmd" "$BUILD/config" "$BUILD/manifest" "$BUILD/wizard" \
      "$BUILD/ICON.PNG" "$BUILD/ICON_256.PNG" "$BUILD/workbuddy.fpk"
rm -rf "$BUILD/cmd" "$BUILD/config" "$BUILD/wizard"

# 1) 解包 deb ---------------------------------------------------------------
log "解包 deb：$DEB"
mkdir -p "$DEB_DIR"
( cd "$DEB_DIR" && ar x "$DEB" )
DATA_TAR="$(ls "$DEB_DIR"/data.tar* 2>/dev/null | head -1 || true)"
[ -n "$DATA_TAR" ] || die "deb 中缺少 data.tar.*"
mkdir -p "$DEB_DIR/root"
tar -xf "$DATA_TAR" -C "$DEB_DIR/root"
RES="$DEB_DIR/root/opt/WorkBuddy/resources"
[ -f "$RES/app.asar" ] || die "deb 中缺少 /opt/WorkBuddy/resources/app.asar"
[ -d "$RES/app.asar.unpacked" ] || die "deb 中缺少 /opt/WorkBuddy/resources/app.asar.unpacked"
ICON64="$DEB_DIR/root/usr/share/icons/hicolor/64x64/apps/workbuddy.png"
ICON256="$DEB_DIR/root/usr/share/icons/hicolor/256x256/apps/workbuddy.png"
[ -f "$ICON64" ] && [ -f "$ICON256" ] || die "deb 中缺少 64/256 图标"

# 2) 组装 fnOS 工程骨架 -----------------------------------------------------
log "组装应用骨架"
cp -a "$REPO/fpk/base/." "$BUILD/"
mkdir -p "$APP"
cp -a "$REPO/fpk/patched/app/adapter" "$APP/adapter"
cp -a "$REPO/fpk/patched/app/gateway" "$APP/gateway"
mkdir -p "$APP/ui/images"
cp -f "$ICON64" "$BUILD/ICON.PNG"
cp -f "$ICON256" "$BUILD/ICON_256.PNG"
cp -f "$ICON64" "$APP/ui/images/icon_64.png"
cp -f "$ICON256" "$APP/ui/images/icon_256.png"
chmod 755 "$APP/adapter/server.mjs" "$APP/adapter/daemon-entry.cjs" "$APP/gateway/server.mjs" 2>/dev/null || true
chmod 755 "$BUILD/cmd/"* 2>/dev/null || true

# 3) 解包 asar + 合并 unpacked ----------------------------------------------
log "解包 app.asar -> ${RUNTIME}"
python3 "$SCRIPT_DIR/asar_extract.py" "$RES/app.asar" "$RUNTIME"
cp -a "$RES/app.asar.unpacked/." "$RUNTIME/"
for rel in main/daemon-app-server-entry.js main/daemon-bootstrap.js \
           renderer/index.html package.json preload/index.js main/server.js; do
    [ -e "$RUNTIME/$rel" ] || die "runtime 不完整：缺少 ${rel}"
done
RUNTIME_VER="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["version"])' "$RUNTIME/package.json")"
[ "$RUNTIME_VER" = "$VERSION" ] || die "运行时版本 ${RUNTIME_VER} 与 fpk/base/manifest 的 ${VERSION} 不一致"

# 4) 运行时补丁 + 符号链接 ---------------------------------------------------
log "给 runtime/main/server.js 打 OAuth 回调基址补丁"
python3 "$SCRIPT_DIR/patch_runtime_server.py" "$RUNTIME/main/server.js"
mkdir -p "$RUNTIME/app.asar.unpacked"
for d in cli resources node_modules main preload renderer native tencent-docs; do
    ln -sfn "../$d" "$RUNTIME/app.asar.unpacked/$d"
done

# 5) fnpack 出包 ------------------------------------------------------------
log "fnpack build --nosign"
( cd "$BUILD" && "$FNPACK" build --nosign -d . )
[ -f "$BUILD/workbuddy.fpk" ] || die "fnpack 未生成 workbuddy.fpk"
mkdir -p "$(dirname "$OUT")"
mv -f "$BUILD/workbuddy.fpk" "$OUT"

FPK_SHA="$(sha256sum "$OUT" | awk '{print $1}')"
MC="$(tar -xzOf "$OUT" manifest 2>/dev/null | sed -n 's/^checksum[[:space:]]*=[[:space:]]*//p' | tr -d ' \r' || true)"
log "完成：$OUT"
log "大小：$(stat -c '%s' "$OUT") 字节"
log "sha256：${FPK_SHA}"
log "manifest checksum：${MC:-<空>}"

if [ "$KEEP" != 1 ]; then
    log "清理中间产物"
    rm -rf "$DEB_DIR" "$APP" "$BUILD/cmd" "$BUILD/config" "$BUILD/wizard"
    rm -f "$BUILD/manifest" "$BUILD/ICON.PNG" "$BUILD/ICON_256.PNG"
    rmdir "$BUILD" 2>/dev/null || true
fi
