#!/bin/bash
# workbuddy-fnos-web 项目原创实现，以 MIT 许可发布。
#
# 在本地从官方 WorkBuddy Linux x64 安装包构建 fnOS 应用包（.fpk）。
# 仓库不包含任何 WorkBuddy / Electron / KasmVNC 二进制；构建时现场解包、打补丁并打包。
#
# 用法：
#   bash scripts/build-fpk.sh --deb /path/to/WorkBuddy-linux-x64-deb-<ver>.deb [选项]
#
# 选项：
#   --deb <file>         官方 WorkBuddy .deb 安装包（必填，除非用 --electron-root 或 DEB_URL）
#   --electron-root <dir> 离线开发用：直接使用已解包的 WorkBuddy Electron 目录
#                        （需含 workbuddy 与 resources/app.asar、resources/app.asar.unpacked）
#   --icon64 <file>      64x64 图标（--electron-root 时使用；--deb 时默认取自 deb）
#   --icon256 <file>     256x256 图标（同上）
#   --kasm-deb <file>    KasmVNC 1.5.2 .deb（默认从 deps.lock.json 的 URL 下载到缓存）
#   --kasm-url <url>     覆盖 KasmVNC 下载地址（仍需匹配锁文件 sha256；也可用 KASM_URL）
#   --kasm-sha256 <hex>  覆盖 KasmVNC 期望 sha256（仅测试/自定义源，不建议生产使用）
#   --cache-dir <dir>    下载缓存目录（默认 ${WB_CACHE_DIR:-$HOME/.cache/workbuddy-fnos-web}）
#   --no-desktop         只构建 Web 包（不下载/打包 KasmVNC 与 Electron 树）
#   --work <dir>         构建工作目录（默认 <仓库>/build）
#   --out <file>         输出 fpk 路径
#                        （默认 <仓库>/dist/workbuddy-<版本>-x86.fpk；
#                          --no-desktop 时默认 ...-x86-webonly.fpk）
#   --fnpack <bin>       fnpack 可执行文件（默认 $WB_FNPACK 或 /usr/local/bin/fnpack，其次 PATH）
#   --keep               保留工作目录中的中间产物（默认构建成功后清理）
#   -h | --help
#
# 环境变量：
#   DEB_URL + DEB_SHA256 未用 --deb 时成对提供，脚本下载并校验官方 deb（WB_CACHE_BUST=1 强制重下）
#   KASM_URL             覆盖 KasmVNC 下载地址（同 --kasm-url）
#   WB_CACHE_DIR         下载缓存目录
#
# 依赖：bash、ar、tar（支持 xz）、python3、sha256sum、curl（下载时）、fnpack。
# 构建流程：
#   1) 解包 WorkBuddy 安装包，取 /opt/WorkBuddy 的 Electron 树、resources 与 64/256 图标
#   2) python3 scripts/asar_extract.py 解包 app.asar 到 <work>/app/runtime，
#      再合并 app.asar.unpacked 的内容
#   3) python3 scripts/patch_runtime_server.py 打 OAuth 回调基址环境变量补丁
#   4) 复制 fpk/base 与 fpk/patched/app/{adapter,gateway}，生成图标
#   5) 双模式默认打包：Electron 树放进 app/electron（去除与 runtime 重复的
#      app.asar / app.asar.unpacked，保留 resources/runtime 与许可文件），
#      KasmVNC 1.5.2 解包进 app/vendor/kasmvnc（sha256 校验来自 deps.lock.json）
#   6) fnpack build --nosign 出包
#
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO="$(dirname "$SCRIPT_DIR")"

DEB=""
ELECTRON_ROOT=""
ICON64=""
ICON256=""
KASM_DEB=""
KASM_URL="${KASM_URL:-}"
KASM_SHA256="${KASM_SHA256:-}"
CACHE_DIR="${WB_CACHE_DIR:-${XDG_CACHE_HOME:-$HOME/.cache}/workbuddy-fnos-web}"
NO_DESKTOP=0
WORK="$REPO/build"
OUT=""
FNPACK="${WB_FNPACK:-}"
KEEP=0

die() { echo "ERROR: $*" >&2; exit 1; }
log() { echo "[build-fpk] $*"; }

while [ $# -gt 0 ]; do
    case "$1" in
        --deb) shift; [ $# -gt 0 ] || die "--deb 需要一个文件路径"; DEB="$1" ;;
        --electron-root) shift; [ $# -gt 0 ] || die "--electron-root 需要一个目录"; ELECTRON_ROOT="$1" ;;
        --icon64) shift; [ $# -gt 0 ] || die "--icon64 需要一个文件路径"; ICON64="$1" ;;
        --icon256) shift; [ $# -gt 0 ] || die "--icon256 需要一个文件路径"; ICON256="$1" ;;
        --kasm-deb) shift; [ $# -gt 0 ] || die "--kasm-deb 需要一个文件路径"; KASM_DEB="$1" ;;
        --kasm-url) shift; [ $# -gt 0 ] || die "--kasm-url 需要一个 URL"; KASM_URL="$1" ;;
        --kasm-sha256) shift; [ $# -gt 0 ] || die "--kasm-sha256 需要一个 sha256"; KASM_SHA256="$1" ;;
        --cache-dir) shift; [ $# -gt 0 ] || die "--cache-dir 需要一个目录"; CACHE_DIR="$1" ;;
        --no-desktop) NO_DESKTOP=1 ;;
        --work) shift; [ $# -gt 0 ] || die "--work 需要一个目录路径"; WORK="$1" ;;
        --out) shift; [ $# -gt 0 ] || die "--out 需要一个文件路径"; OUT="$1" ;;
        --fnpack) shift; [ $# -gt 0 ] || die "--fnpack 需要一个可执行文件"; FNPACK="$1" ;;
        --keep) KEEP=1 ;;
        -h|--help) awk 'NR>=2 && /^#/ {print; next} NR>=2 {exit}' "$0"; exit 0 ;;
        *) die "未知参数：$1（--help 查看用法）" ;;
    esac
    shift
done

[ -z "$DEB" ] || [ -z "$ELECTRON_ROOT" ] || die "--deb 与 --electron-root 不能同时使用"
for tool in ar tar python3 sha256sum; do
    command -v "$tool" >/dev/null 2>&1 || die "缺少命令：$tool"
done

# 下载并校验（sha256 固定；缓存命中复用，WB_CACHE_BUST=1 强制重下）
download_verified() {
    local url="$1" sha="$2" dest="$3" label="$4" tmp got
    [ -n "$url" ] || die "$label 缺少下载地址"
    [ -n "$sha" ] || die "$label 缺少 sha256"
    if [ -f "$dest" ] && [ "${WB_CACHE_BUST:-0}" != "1" ]; then
        got="$(sha256sum "$dest" | awk '{print $1}')"
        if [ "$got" = "$sha" ]; then
            log "复用缓存：$dest"
            return 0
        fi
    fi
    command -v curl >/dev/null 2>&1 || die "下载 $label 需要 curl（也可用本地文件参数绕过下载）"
    mkdir -p "$(dirname "$dest")"
    tmp="${dest}.part.$$"
    log "下载 $label：$url"
    if ! curl -fL --retry 3 --connect-timeout 15 -o "$tmp" "$url"; then
        rm -f "$tmp"
        die "$label 下载失败：$url"
    fi
    got="$(sha256sum "$tmp" | awk '{print $1}')"
    if [ "$got" != "$sha" ]; then
        rm -f "$tmp"
        die "$label sha256 不匹配（期望 $sha，实际 $got）"
    fi
    mv -f "$tmp" "$dest"
    log "$label 已下载并校验：$dest"
}

verify_sha256() {
    local file="$1" expected="$2" label="$3" got
    [ -f "$file" ] || die "$label 不存在：$file"
    got="$(sha256sum "$file" | awk '{print $1}')"
    [ "$got" = "$expected" ] || die "$label sha256 不匹配（期望 $expected，实际 $got）：$file"
}

VERSION="$(sed -n 's/^version[[:space:]]*=[[:space:]]*//p' "$REPO/fpk/base/manifest" | head -1 | tr -d ' \r')"
[ -n "$VERSION" ] || die "无法从 fpk/base/manifest 读取 version"

# WorkBuddy 来源：--deb / DEB_URL+DEB_SHA256 / --electron-root
if [ -z "$DEB" ] && [ -z "$ELECTRON_ROOT" ]; then
    if [ -n "${DEB_URL:-}" ]; then
        [ -n "${DEB_SHA256:-}" ] || die "设置了 DEB_URL 时必须同时设置 DEB_SHA256（拒绝未校验下载）"
        url_base="${DEB_URL%%\?*}"
        deb_name="$(basename "$url_base")"
        [ -n "$deb_name" ] && [ "$deb_name" != "/" ] || deb_name="workbuddy-${VERSION}-x86_64.deb"
        DEB="$CACHE_DIR/$deb_name"
        download_verified "$DEB_URL" "$DEB_SHA256" "$DEB" "WorkBuddy deb"
    else
        die "必须用 --deb 指定官方 WorkBuddy .deb 安装包，或同时设置 DEB_URL 与 DEB_SHA256（离线开发可用 --electron-root）"
    fi
elif [ -n "$DEB" ]; then
    [ -f "$DEB" ] || die "deb 不存在：$DEB"
    if [ -n "${DEB_SHA256:-}" ]; then
        verify_sha256 "$DEB" "$DEB_SHA256" "WorkBuddy deb"
    fi
else
    [ -d "$ELECTRON_ROOT" ] || die "--electron-root 目录不存在：$ELECTRON_ROOT"
fi

if [ -z "$FNPACK" ]; then
    if [ -x /usr/local/bin/fnpack ]; then
        FNPACK=/usr/local/bin/fnpack
    else
        FNPACK="$(command -v fnpack 2>/dev/null || true)"
    fi
fi
[ -n "$FNPACK" ] && [ -x "$FNPACK" ] || die "未找到 fnpack（用 --fnpack 或 WB_FNPACK 指定）"

BUILD="$WORK"
DEB_DIR="$BUILD/.deb"
KASM_DIR="$BUILD/.kasm"
APP="$BUILD/app"
RUNTIME="$APP/runtime"
TMP_REAL="$(realpath -m "${TMPDIR:-/tmp}")"
BUILD_REAL="$(realpath -m "$BUILD")"
case "$TMP_REAL" in
    "$BUILD_REAL"|"$BUILD_REAL"/*)
        die "TMPDIR 不能位于打包工作目录内（$TMP_REAL）：fnpack 会把 build 递归复制进 tmp，请把 TMPDIR 指向 build 之外的目录"
        ;;
esac
if [ -z "$OUT" ]; then
    if [ "$NO_DESKTOP" = 1 ]; then
        OUT="$REPO/dist/workbuddy-${VERSION}-x86-webonly.fpk"
    else
        OUT="$REPO/dist/workbuddy-${VERSION}-x86.fpk"
    fi
fi

log "版本 ${VERSION}，工作目录 ${BUILD}，模式 $( [ "$NO_DESKTOP" = 1 ] && echo web-only || echo dual-mode )"
mkdir -p "$BUILD"
rm -rf "$DEB_DIR" "$KASM_DIR" "$APP"
rm -f "$BUILD/manifest" "$BUILD/ICON.PNG" "$BUILD/ICON_256.PNG" "$BUILD/workbuddy.fpk"
rm -rf "$BUILD/cmd" "$BUILD/config" "$BUILD/wizard"

# 1) 解包 WorkBuddy ---------------------------------------------------------
if [ -n "$DEB" ]; then
    DEB_ABS="$(readlink -f "$DEB")"
    log "解包 deb：$DEB_ABS"
    mkdir -p "$DEB_DIR"
    ( cd "$DEB_DIR" && ar x "$DEB_ABS" )
    DATA_TAR="$(ls "$DEB_DIR"/data.tar* 2>/dev/null | head -1 || true)"
    [ -n "$DATA_TAR" ] || die "deb 中缺少 data.tar.*"
    mkdir -p "$DEB_DIR/root"
    tar -xf "$DATA_TAR" -C "$DEB_DIR/root"
    EROOT="$DEB_DIR/root/opt/WorkBuddy"
    [ -x "$EROOT/workbuddy" ] || die "deb 中缺少 /opt/WorkBuddy/workbuddy"
    [ -f "$DEB_DIR/root/usr/share/icons/hicolor/64x64/apps/workbuddy.png" ] && ICON64="${ICON64:-$DEB_DIR/root/usr/share/icons/hicolor/64x64/apps/workbuddy.png}"
    [ -f "$DEB_DIR/root/usr/share/icons/hicolor/256x256/apps/workbuddy.png" ] && ICON256="${ICON256:-$DEB_DIR/root/usr/share/icons/hicolor/256x256/apps/workbuddy.png}"
else
    EROOT="$(cd "$ELECTRON_ROOT" && pwd)"
    [ -x "$EROOT/workbuddy" ] || die "--electron-root 中缺少可执行文件 workbuddy：$EROOT"
    ICON64="${ICON64:-$EROOT/ICON.PNG}"
    ICON256="${ICON256:-$EROOT/ICON_256.PNG}"
    log "使用本地 Electron 树：$EROOT"
fi
RES="$EROOT/resources"
[ -f "$RES/app.asar" ] || die "WorkBuddy 中缺少 resources/app.asar：$RES"
[ -d "$RES/app.asar.unpacked" ] || die "WorkBuddy 中缺少 resources/app.asar.unpacked：$RES"
[ -f "$ICON64" ] || die "缺少 64x64 图标（--icon64 或安装包内 /usr/share/icons/.../workbuddy.png）"
[ -f "$ICON256" ] || die "缺少 256x256 图标（--icon256 或安装包内 /usr/share/icons/.../workbuddy.png）"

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
log "给 runtime/main 打 sandbox-center 启动模式透传补丁"
python3 "$SCRIPT_DIR/patch_runtime_sandbox_center.py" "$RUNTIME/main"
log "给 agent-harness-server.js 提高出站消息节点上限"
python3 "$SCRIPT_DIR/patch_runtime_outbound.py" \
  "$RUNTIME/node_modules/@genie/agent-harness/lib/server/agent-harness-server.js"
log "给 renderer 打隐藏 keep-alive 的 Router 兼容补丁"
python3 "$SCRIPT_DIR/patch_runtime_renderer.py" "$RUNTIME/renderer/assets"
mkdir -p "$RUNTIME/app.asar.unpacked"
for d in cli resources node_modules main preload renderer native tencent-docs; do
    ln -sfn "../$d" "$RUNTIME/app.asar.unpacked/$d"
done

# 5) 双模式附加组件（Electron 树 + KasmVNC 1.5.2） ---------------------------
if [ "$NO_DESKTOP" = 1 ]; then
    log "跳过桌面组件（--no-desktop）"
else
    # 5a) KasmVNC：校验 deb sha256 后解包到 app/vendor/kasmvnc
    LOCK="$REPO/deps.lock.json"
    [ -f "$LOCK" ] || die "缺少 deps.lock.json（需要 kasmvnc 版本/sha256 锁定）"
    mapfile -t KASM_LOCK < <(python3 - "$LOCK" <<'PY'
import json, sys
with open(sys.argv[1], encoding="utf-8") as fh:
    d = json.load(fh)
k = d.get("kasmvnc") or {}
for key in ("version", "filename", "url", "sha256"):
    print(k.get(key, ""))
PY
)
    KASM_VER="${KASM_LOCK[0]:-}"; KASM_FILE="${KASM_LOCK[1]:-}"; KASM_LOCK_URL="${KASM_LOCK[2]:-}"; KASM_LOCK_SHA="${KASM_LOCK[3]:-}"
    [ -n "$KASM_VER" ] && [ -n "$KASM_FILE" ] && [ -n "$KASM_LOCK_SHA" ] || die "deps.lock.json 的 kasmvnc 字段不完整"
    EXPECT_SHA="${KASM_SHA256:-$KASM_LOCK_SHA}"
    if [ -z "$KASM_DEB" ]; then
        KASM_DEB="$CACHE_DIR/$KASM_FILE"
        download_verified "${KASM_URL:-$KASM_LOCK_URL}" "$EXPECT_SHA" "$KASM_DEB" "KasmVNC ${KASM_VER} deb"
    else
        KASM_DEB="$(readlink -f "$KASM_DEB")"
        verify_sha256 "$KASM_DEB" "$EXPECT_SHA" "KasmVNC ${KASM_VER} deb"
    fi
    log "解包 KasmVNC ${KASM_VER}：$KASM_DEB"
    mkdir -p "$KASM_DIR/root"
    ( cd "$KASM_DIR" && ar x "$KASM_DEB" )
    KASM_TAR="$(ls "$KASM_DIR"/data.tar* 2>/dev/null | head -1 || true)"
    [ -n "$KASM_TAR" ] || die "KasmVNC deb 中缺少 data.tar.*"
    tar -xf "$KASM_TAR" -C "$KASM_DIR/root"
    if [ ! -x "$KASM_DIR/root/usr/bin/Xkasmvnc" ] && [ ! -x "$KASM_DIR/root/bin/Xkasmvnc" ]; then
        die "KasmVNC deb 中缺少 Xkasmvnc：$KASM_DEB"
    fi
    mkdir -p "$APP/vendor/kasmvnc"
    cp -a "$KASM_DIR/root/." "$APP/vendor/kasmvnc/"

    # 5b) Electron 树：保留顶层许可与运行时，去掉与 app/runtime 重复的 app.asar / app.asar.unpacked
    log "打包 Electron 树（去重 app.asar / app.asar.unpacked，保留 resources/runtime 与许可文件）"
    EOUT="$APP/electron"
    mkdir -p "$EOUT/resources"
    cp -p "$EROOT/workbuddy" "$EOUT/workbuddy" || die "复制 workbuddy 主程序失败"
    chmod 755 "$EOUT/workbuddy" 2>/dev/null || true
    for entry in "$EROOT"/*; do
        [ -e "$entry" ] || continue
        base="$(basename "$entry")"
        case "$base" in resources|workbuddy) continue ;; esac
        cp -a "$entry" "$EOUT/" || die "复制 Electron 顶层条目失败：$base"
    done
    for entry in "$RES"/*; do
        [ -e "$entry" ] || continue
        base="$(basename "$entry")"
        case "$base" in app.asar|app.asar.unpacked) continue ;; esac
        cp -a "$entry" "$EOUT/resources/" || die "复制 Electron resources 条目失败：$base"
    done
    [ ! -e "$EOUT/resources/app.asar" ] && [ ! -e "$EOUT/resources/app.asar.unpacked" ] || die "Electron 树去重失败：仍存在重复的 app.asar / app.asar.unpacked"
    [ -x "$EOUT/workbuddy" ] || die "打包后 Electron workbuddy 不可执行"
    [ -d "$EOUT/resources/runtime" ] || log "WARN: Electron resources/runtime 不存在（上游包可能变更，桌面运行时可能需要它）"
    [ -f "$EOUT/LICENSE.electron.txt" ] && [ -f "$EOUT/LICENSES.chromium.html" ] || log "WARN: Electron 许可文件缺失（上游包可能变更）"
    log "组件大小：runtime $(du -sh "$RUNTIME" | awk '{print $1}')，electron $(du -sh "$EOUT" | awk '{print $1}')，kasmvnc $(du -sh "$APP/vendor/kasmvnc" | awk '{print $1}')"
fi

# 6) fnpack 出包 ------------------------------------------------------------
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
    rm -rf "$DEB_DIR" "$KASM_DIR" "$APP" "$BUILD/cmd" "$BUILD/config" "$BUILD/wizard"
    rm -f "$BUILD/manifest" "$BUILD/ICON.PNG" "$BUILD/ICON_256.PNG"
    rmdir "$BUILD" 2>/dev/null || true
fi
