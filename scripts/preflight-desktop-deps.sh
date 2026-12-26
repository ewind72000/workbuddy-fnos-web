#!/bin/bash
# workbuddy-fnos-web 项目原创实现，以 MIT 许可发布。
#
# 桌面双模式（Electron + KasmVNC）目标机依赖预检（M0 收尾 / M4 加固）。
# 只做只读检查：不安装依赖、不启动服务、不修改任何数据。可在 fnOS 包用户下运行。
#
# 用法：
#   bash scripts/preflight-desktop-deps.sh [选项]
# 选项：
#   --kasm-root DIR      KasmVNC 1.5.2 解包根（默认 WB_KASM_ROOT / $TRIM_APPDEST/vendor/kasmvnc / /tmp/kasm152-extract / /）
#   --electron-root DIR  官方 Electron 树（默认 WB_DESKTOP_ELECTRON_ROOT / $TRIM_APPDEST/electron / /opt/WorkBuddy）
#   --runtime DIR        补丁后的 app runtime（默认 $TRIM_APPDEST/runtime）
#   --node BIN           Node.js v22 可执行文件（默认按 cmd/main 的候选顺序查找）
#   --desktop-port N     桌面 websocket 端口（默认 16080）
#   --cdp-port N         CDP 端口（默认 9222）
#   -h | --help
#
# 退出码：0 = 必需项全部通过；1 = 存在 FAIL（必需项缺失）。
# 说明：GUI 桌面需要 openbox（窗口管理）与 fcitx5（中文输入）才能完整使用，但二者缺失在 M0
# 阶段只记 WARN，由用户决定是否安装；无 fcitx5 时中文输入不可用，无 openbox 时窗口无法移动/缩放。

set -u

KASM_ROOT="${WB_KASM_ROOT:-}"
ELECTRON_ROOT="${WB_DESKTOP_ELECTRON_ROOT:-}"
RUNTIME_DIR=""
NODE_BIN="${WB_NODE:-}"
DESKTOP_PORT="${WB_DESKTOP_PORT:-16080}"
CDP_PORT="${WB_BROWSER_CDP_PORT:-9222}"
DISPLAY_NUM="${WB_DESKTOP_DISPLAY:-:30}"
APP_PACKAGE="${WB_APP_PACKAGE:-workbuddy}"

TRIM_APPDEST="${TRIM_APPDEST:-/var/apps/${APP_PACKAGE}/target}"

while [ $# -gt 0 ]; do
    case "$1" in
        --kasm-root) KASM_ROOT="${2:?}"; shift 2 ;;
        --electron-root) ELECTRON_ROOT="${2:?}"; shift 2 ;;
        --runtime) RUNTIME_DIR="${2:?}"; shift 2 ;;
        --node) NODE_BIN="${2:?}"; shift 2 ;;
        --desktop-port) DESKTOP_PORT="${2:?}"; shift 2 ;;
        --cdp-port) CDP_PORT="${2:?}"; shift 2 ;;
        -h|--help) sed -n '2,25p' "$0"; exit 0 ;;
        *) echo "未知参数：$1" >&2; exit 2 ;;
    esac
done

FAILS=0; WARNS=0
say() { printf '[%s] %-28s %s\n' "$1" "$2" "$3"; }
pass() { say PASS "$1" "${2:-}"; }
warn() { say WARN "$1" "${2:-}"; WARNS=$((WARNS + 1)); }
fail() { say FAIL "$1" "${2:-}"; FAILS=$((FAILS + 1)); }

echo "== 用户与环境 =="
if [ "$(id -u)" = 0 ]; then
    warn "run-as-root" "当前是 root；设计与 M0 验证均要求以 fnOS 应用包用户（非 root）运行"
else
    pass "run-as-user" "uid=$(id -u) user=$(id -un) groups=$(id -Gn)"
fi
pass "host" "$( . /etc/os-release 2>/dev/null; printf '%s %s' "${PRETTY_NAME:-unknown}" "${VERSION_ID:-}" )"
if [ -x /var/apps/nodejs_v22/target/bin/node ]; then
    pass "fnos-nodejs-app" "/var/apps/nodejs_v22/target/bin/node 存在"
else
    warn "fnos-nodejs-app" "未在 /var/apps/nodejs_v22/target/bin/node 找到 Node.js v22（以实际候选为准）"
fi

echo "== 基础命令 =="
for c in ss curl xkbcomp dbus-daemon; do
    if p=$(command -v "$c" 2>/dev/null); then pass "cmd:$c" "$p"; else fail "cmd:$c" "缺少命令 $c"; fi
done
for c in openbox fcitx5 xauth xdg-mime; do
    if p=$(command -v "$c" 2>/dev/null); then pass "cmd:$c" "$p"; else warn "cmd:$c" "缺少 $c（桌面可能无窗口管理/中文输入或回调注册受限）"; fi
done
if [ -x /usr/share/X11/xkb ] || [ -d /usr/share/X11/xkb ]; then pass "xkb-data" "/usr/share/X11/xkb"; else fail "xkb-data" "缺少 /usr/share/X11/xkb"; fi

echo "== Node.js v22 =="
if [ -z "$NODE_BIN" ]; then
    for cand in /var/apps/nodejs_v22/target/bin/node /var/apps/nodejs_v22/bin/node \
                /vol2/@appcenter/nodejs_v22/bin/node /vol1/@appcenter/nodejs_v22/bin/node; do
        [ -x "$cand" ] && { NODE_BIN="$cand"; break; }
    done
fi
if [ -n "$NODE_BIN" ] && [ -x "$NODE_BIN" ]; then
    nv="$("$NODE_BIN" -v 2>/dev/null || true)"
    case "$nv" in v22.*) pass "node" "$NODE_BIN ($nv)" ;; *) warn "node" "$NODE_BIN 版本 $nv 不是 v22（main 要求 Node 22 特性）" ;; esac
else
    fail "node" "未找到 Node.js v22（安装应用中心 Node.js v22，或用 --node 指定）"
fi

echo "== KasmVNC 1.5.2 =="
if [ -z "$KASM_ROOT" ]; then
    for cand in "${TRIM_APPDEST}/vendor/kasmvnc" /tmp/kasm152-extract; do
        [ -n "$cand" ] && [ -d "$cand" ] && KASM_ROOT="$cand" && break
    done
    [ -z "$KASM_ROOT" ] && [ -e /usr/bin/Xkasmvnc ] && KASM_ROOT="/"
fi
KBIN=""; KWWW=""
if [ -n "$KASM_ROOT" ]; then
    for cand in "${KASM_ROOT}/usr/bin/Xkasmvnc" "${KASM_ROOT}/bin/Xkasmvnc"; do
        [ -x "$cand" ] && { KBIN="$cand"; break; }
    done
    for cand in "${KASM_ROOT}/usr/share/kasmvnc/www" "${KASM_ROOT}/share/kasmvnc/www"; do
        [ -d "$cand" ] && { KWWW="$cand"; break; }
    done
fi
if [ -n "$KBIN" ] && [ -n "$KWWW" ]; then
    pass "kasm-tree" "$KBIN"
    missing="$(ldd "$KBIN" 2>/dev/null | grep 'not found' || true)"
    if [ -n "$missing" ]; then fail "kasm-ldd" "$(printf '%s' "$missing" | tr '\n' ' ')"; else pass "kasm-ldd" "动态库无缺失"; fi
else
    fail "kasm-tree" "未找到 KasmVNC 1.5.2（Xkasmvnc + www）；用 --kasm-root 指定（root/ 或 /tmp/kasm152-extract）"
fi

echo "== Electron 与 runtime =="
if [ -z "$RUNTIME_DIR" ]; then RUNTIME_DIR="${TRIM_APPDEST}/runtime"; fi
if [ -n "$ELECTRON_ROOT" ] || [ -d "${TRIM_APPDEST}/electron" ] || [ -d /opt/WorkBuddy ]; then
    [ -z "$ELECTRON_ROOT" ] && { for cand in "${TRIM_APPDEST}/electron" /opt/WorkBuddy; do [ -d "$cand" ] && ELECTRON_ROOT="$cand" && break; done; }
    EBIN=""
    for cand in "${ELECTRON_ROOT}/workbuddy" "${ELECTRON_ROOT}/electron"; do
        [ -x "$cand" ] && { EBIN="$cand"; break; }
    done
    if [ -n "$EBIN" ]; then
        pass "electron-tree" "$EBIN"
        missing="$(ldd "$EBIN" 2>/dev/null | grep 'not found' || true)"
        if [ -n "$missing" ]; then warn "electron-ldd" "$(printf '%s' "$missing" | tr '\n' ' ')"; else pass "electron-ldd" "动态库无缺失"; fi
        sb="${ELECTRON_ROOT}/chrome-sandbox"
        if [ -e "$sb" ]; then
            if [ -u "$sb" ]; then pass "electron-sandbox" "$sb 置 setuid（$(stat -c '%a %U' "$sb")）"
            else warn "electron-sandbox" "$sb 非 setuid；需要未命名用户命名空间可用，否则 Electron 可能无法启动"; fi
        else
            warn "electron-sandbox" "未找到 $sb"
        fi
    else
        fail "electron-tree" "$ELECTRON_ROOT 下未找到可执行 workbuddy/electron"
    fi
else
    fail "electron-tree" "未找到官方 Electron 树（用 --electron-root 指定）"
fi
if [ -d "$RUNTIME_DIR" ]; then
    pass "runtime" "$RUNTIME_DIR"
    for f in package.json main/daemon-app-server-entry.js; do
        [ -e "$RUNTIME_DIR/$f" ] || warn "runtime:$f" "缺少 $RUNTIME_DIR/$f"
    done
else
    fail "runtime" "缺少 $RUNTIME_DIR（补丁后的 app runtime）"
fi

echo "== Web 无头浏览器与桌面环境 =="
if p=$(command -v chromium 2>/dev/null) || [ -x /usr/bin/chromium ]; then pass "chromium" "${p:-/usr/bin/chromium}"; else warn "chromium" "无 chromium；Web 模式 CDP/浏览器任务不可用"; fi
if locale -a 2>/dev/null | grep -qi '^zh_CN\.utf-\?8$'; then pass "locale" "zh_CN.UTF-8 已生成"; else warn "locale" "未找到 zh_CN.UTF-8"; fi
if [ -d /dev/dri ] && ls /dev/dri/renderD* >/dev/null 2>&1; then pass "gpu" "/dev/dri 存在（桌面默认 --disable-gpu，GPU 降级属 M4）"; else warn "gpu" "无 /dev/dri；将纯软件渲染"; fi
cjk="$(fc-list :lang=zh 2>/dev/null | wc -l)"; if [ "$cjk" -gt 0 ]; then pass "cjk-fonts" "匹配到 $cjk 个中文字体"; else warn "cjk-fonts" "未发现中文字体，中文可能显示为方块"; fi

echo "== 端口与 display =="
port_busy() { ss -ltnH 2>/dev/null | awk '{print $4}' | grep -Eq "[:.]${1}$"; }
for pair in "desktop:${DESKTOP_PORT}" "cdp:${CDP_PORT}"; do
    name="${pair%%:*}"; port="${pair##*:}"
    if port_busy "$port"; then warn "port:${name}" "${port} 已被占用（部署前停掉旧服务/旧 WorkBuddy，或调整端口）"; else pass "port:${name}" "${port} 空闲"; fi
done
if [ -w /tmp/.X11-unix ]; then pass "x11-socket-dir" "/tmp/.X11-unix 可写"; else warn "x11-socket-dir" "/tmp/.X11-unix 不可写或不存在"; fi
num="${DISPLAY_NUM#:}"; num="${num%%.*}"
[ -n "$num" ] && [ -e "/tmp/.X${num}-lock" -o -S "/tmp/.X11-unix/X${num}" ] && warn "display ${DISPLAY_NUM}" "存在残留 /tmp/.X${num}-lock 或 /tmp/.X11-unix/X${num}" || pass "display ${DISPLAY_NUM}" "无残留锁/socket"

echo
echo "== 汇总 == FAIL=$FAILS WARN=$WARNS =="
[ "$FAILS" -eq 0 ]
