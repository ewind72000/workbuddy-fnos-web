#!/bin/bash
#
# M0 桌面 PoC 启动/检查/停止脚本。
#
# 这个脚本只用于验证「官方 Electron 桌面端 + KasmVNC 1.5.2」这条新路线，
# 不是安装脚本，也不是生产启动入口。它故意：
#   - 拒绝 root 运行；
#   - 只监听 127.0.0.1；
#   - 不传 --no-sandbox；
#   - 把官方 WorkBuddy 二进制复制到临时 desktop 树，
#     其余资源全部用符号链接复用，app / app.asar.unpacked 指向补丁后的 runtime；
#   - 所有运行文件都在 --data-dir 下，可按 PID 精确停止，不碰系统里旧版 WorkBuddy。
#
# 依赖：Xkasmvnc（1.5.2）、官方 /opt/WorkBuddy 树、补丁后的 runtime、
#       dbus-daemon、openbox、fcitx5（可用 --no-ime 跳过）、xdg-mime、curl、ss。
#
# 用法：
#   scripts/poc-desktop-m0.sh up --runtime /tmp/workbuddy-m0/runtime \
#       --electron-root /opt/WorkBuddy --kasm-root /tmp/kasm152-extract
#   scripts/poc-desktop-m0.sh status --data-dir /tmp/workbuddy-m0-data
#   scripts/poc-desktop-m0.sh stop --data-dir /tmp/workbuddy-m0-data
#
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

CMD="up"
DATA_DIR="${WB_M0_DATA_DIR:-/tmp/workbuddy-m0-data}"
RUNTIME_SRC="${WB_M0_RUNTIME:-}"
ELECTRON_ROOT="${WB_M0_ELECTRON_ROOT:-/opt/WorkBuddy}"
KASM_ROOT="${WB_M0_KASM_ROOT:-}"
WS_PORT="${WB_M0_WS_PORT:-16080}"
CDP_PORT="${WB_M0_CDP_PORT:-9222}"
DISPLAY_NUM="${WB_M0_DISPLAY:-:30}"
GEOMETRY="${WB_M0_GEOMETRY:-1366x768}"
LANG_VALUE="${WB_M0_LANG:-zh_CN.UTF-8}"
WITH_IME=1
WITH_URL_HANDLER=1
WAIT_SECONDS="${WB_M0_WAIT_SECONDS:-90}"

die() {
    echo "M0-FAIL: $*" >&2
    exit 1
}

usage() {
    sed -n '1,40p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
    cat >&2 <<'EOF'
选项：
  --data-dir DIR          运行数据根目录（默认 /tmp/workbuddy-m0-data）
  --runtime DIR           补丁后的 fpk runtime（含 main/renderer/package.json）
  --electron-root DIR     官方 Electron 树（默认 /opt/WorkBuddy）
  --kasm-root DIR         Xkasmvnc 所在根的 deb 解包目录（默认自动找 /tmp/kasm152-extract 或 /）
  --ws-port PORT          KasmVNC websocket/HTTP 端口（默认 16080）
  --cdp-port PORT         Electron 调试端口（默认 9222）
  --display :N            X display（默认 :30）
  --geometry WxH          初始分辨率（默认 1366x768）
  --lang LOCALE           默认 zh_CN.UTF-8
  --no-ime                不启动 fcitx5
  --no-url-handler        不注册 workbuddy:// xdg 回调
  --help                  显示帮助
命令：up（默认，启动并保持运行）、status、stop
EOF
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        up|start|run) CMD="up"; shift ;;
        status) CMD="status"; shift ;;
        stop) CMD="stop"; shift ;;
        --data-dir) DATA_DIR="${2:?}"; shift 2 ;;
        --runtime) RUNTIME_SRC="${2:?}"; shift 2 ;;
        --electron-root) ELECTRON_ROOT="${2:?}"; shift 2 ;;
        --kasm-root) KASM_ROOT="${2:?}"; shift 2 ;;
        --ws-port) WS_PORT="${2:?}"; shift 2 ;;
        --cdp-port) CDP_PORT="${2:?}"; shift 2 ;;
        --display) DISPLAY_NUM="${2:?}"; shift 2 ;;
        --geometry) GEOMETRY="${2:?}"; shift 2 ;;
        --lang) LANG_VALUE="${2:?}"; shift 2 ;;
        --no-ime) WITH_IME=0; shift ;;
        --no-url-handler) WITH_URL_HANDLER=0; shift ;;
        -h|--help) usage; exit 0 ;;
        *) die "未知参数: $1" ;;
    esac
done

[[ "$DATA_DIR" == /* ]] || die "--data-dir 必须是绝对路径"
[[ "$DATA_DIR" != *[[:space:]]* ]] || die "--data-dir 不能包含空白字符（xdg-open .desktop 的 Exec 不支持带引号路径）"
case "$DATA_DIR" in
    /|/tmp|/var|/home|/vol2|/vol3) die "拒绝使用过浅的 --data-dir: $DATA_DIR" ;;
esac
[[ "$DISPLAY_NUM" =~ ^:[0-9]+$ ]] || die "无效 --display: $DISPLAY_NUM"
[[ "$GEOMETRY" =~ ^[0-9]+x[0-9]+$ ]] || die "无效 --geometry: $GEOMETRY"
[[ "$WS_PORT" =~ ^[0-9]+$ ]] || die "无效 --ws-port: $WS_PORT"
[[ "$CDP_PORT" =~ ^[0-9]+$ ]] || die "无效 --cdp-port: $CDP_PORT"

CONFIG_DIR="${DATA_DIR}/.workbuddy"
HOME_DIR="${DATA_DIR}/home"
WORKSPACE="${DATA_DIR}/workspace"
LOG_DIR="${DATA_DIR}/logs"
RUN_DIR="${DATA_DIR}/run"
BIN_DIR="${DATA_DIR}/bin"
TARGET_DIR="${DATA_DIR}/target"
DESKTOP_DIR="${TARGET_DIR}/desktop"
RUNTIME_LINK="${TARGET_DIR}/runtime"
XDG_RUNTIME_DIR="${RUN_DIR}/xdg"

display_number="${DISPLAY_NUM#:}"

# status/stop 只依赖 --data-dir；up 才需要校验运行树与 KasmVNC。
if [[ "$CMD" == "up" ]]; then
    if [[ -z "$KASM_ROOT" ]]; then
        if [[ -x /tmp/kasm152-extract/usr/bin/Xkasmvnc ]]; then
            KASM_ROOT=/tmp/kasm152-extract
        elif [[ -x /usr/bin/Xkasmvnc ]]; then
            KASM_ROOT=/
        else
            die "找不到 Xkasmvnc；用 --kasm-root 指定 KasmVNC 解包根目录"
        fi
    fi
    if [[ "$KASM_ROOT" == "/" ]]; then
        KASM_BIN=/usr/bin/Xkasmvnc
        KASM_WWW=/usr/share/kasmvnc/www
    elif [[ -x "${KASM_ROOT}/usr/bin/Xkasmvnc" ]]; then
        KASM_BIN="${KASM_ROOT}/usr/bin/Xkasmvnc"
        KASM_WWW="${KASM_ROOT}/usr/share/kasmvnc/www"
    elif [[ -x "${KASM_ROOT}/bin/Xkasmvnc" ]]; then
        KASM_BIN="${KASM_ROOT}/bin/Xkasmvnc"
        KASM_WWW="${KASM_ROOT}/share/kasmvnc/www"
    else
        die "Xkasmvnc 不存在: ${KASM_ROOT}/usr/bin/Xkasmvnc 或 ${KASM_ROOT}/bin/Xkasmvnc"
    fi
    [[ -x "$KASM_BIN" ]] || die "Xkasmvnc 不可执行: $KASM_BIN"
    [[ -d "$KASM_WWW" ]] || die "KasmVNC www 目录不存在: $KASM_WWW"

    if [[ -z "$RUNTIME_SRC" ]]; then
        if [[ -d /var/apps/workbuddy/target/runtime ]]; then
            RUNTIME_SRC=/var/apps/workbuddy/target/runtime
        else
            die "缺少 --runtime（补丁后的 fpk runtime 目录）"
        fi
    fi
    RUNTIME_SRC="$(realpath "$RUNTIME_SRC")"
    [[ -d "$RUNTIME_SRC" ]] || die "runtime 目录不存在: $RUNTIME_SRC"
    [[ -d "$ELECTRON_ROOT" ]] || die "官方 Electron 树不存在: $ELECTRON_ROOT"
    [[ -x "$ELECTRON_ROOT/workbuddy" ]] || die "找不到官方 workbuddy 二进制: $ELECTRON_ROOT/workbuddy"
    [[ -d "$ELECTRON_ROOT/resources" ]] || die "找不到 resources: $ELECTRON_ROOT/resources"
    if [[ ! -f "$RUNTIME_SRC/app.asar.unpacked/cli/product.json" ]]; then
        echo "WARN: runtime 没有 app.asar.unpacked/cli/product.json（资源可能缺失，启动会失败）" >&2
    fi
fi

# ---------------------------------------------------------------------------
# 通用工具
# ---------------------------------------------------------------------------

port_listener() {
    local port="$1"
    ss -ltnH 2>/dev/null | awk -v p=":${port}" '
        $4 ~ (p "$") { print $4 }
    ' || true
}

port_in_use() {
    [[ -n "$(port_listener "$1")" ]]
}

pid_alive() {
    local file="$1"
    [[ -f "$file" ]] || return 1
    local pid
    pid="$(cat "$file" 2>/dev/null || true)"
    [[ "$pid" =~ ^[0-9]+$ ]] || return 1
    kill -0 "$pid" 2>/dev/null || return 1
    return 0
}

pid_starttime() {
    local pid="$1"
    [[ -r "/proc/${pid}/stat" ]] || return 1
    sed 's/^.*) //' "/proc/${pid}/stat" | awk '{print $20}'
}

is_our_pid() {
    local name="$1"
    local pidfile="${RUN_DIR}/${name}.pid"
    local startfile="${RUN_DIR}/${name}.start"
    [[ -f "$pidfile" && -f "$startfile" ]] || return 1
    local pid
    pid="$(cat "$pidfile" 2>/dev/null || true)"
    [[ "$pid" =~ ^[0-9]+$ ]] || return 1
    kill -0 "$pid" 2>/dev/null || return 1
    [[ "$(pid_starttime "$pid" 2>/dev/null || true)" == "$(cat "$startfile" 2>/dev/null || true)" ]]
}

save_pid() {
    local name="$1" pid="$2"
    mkdir -p "$RUN_DIR"
    printf '%s\n' "$pid" > "${RUN_DIR}/${name}.pid"
    pid_starttime "$pid" > "${RUN_DIR}/${name}.start" 2>/dev/null || true
}

kill_tree() {
    local pid="$1" sig="$2" child
    local children
    children="$(pgrep -P "$pid" 2>/dev/null || true)"
    for child in $children; do
        kill_tree "$child" "$sig" || true
    done
    kill "-${sig}" "$pid" 2>/dev/null || true
}

stop_one() {
    local name="$1"
    local pidfile="${RUN_DIR}/${name}.pid" pid
    if ! is_our_pid "$name"; then
        rm -f "${RUN_DIR}/${name}.pid" "${RUN_DIR}/${name}.start"
        return 0
    fi
    pid="$(cat "$pidfile")"
    kill_tree "$pid" TERM
    for _ in $(seq 1 20); do
        if ! kill -0 "$pid" 2>/dev/null; then
            break
        fi
        sleep 0.25
    done
    kill_tree "$pid" KILL
    rm -f "${RUN_DIR}/${name}.pid" "${RUN_DIR}/${name}.start"
}

stop_stack() {
    [[ -d "$RUN_DIR" ]] || return 0
    stop_one electron
    stop_one fcitx5
    stop_one openbox
    stop_one xkasmvnc
    stop_one dbus
}

show_status() {
    echo "data:       $DATA_DIR"
    echo "config:     $CONFIG_DIR"
    echo "home:       $HOME_DIR"
    echo "workspace:  $WORKSPACE"
    echo "display:    $DISPLAY_NUM"
    echo "ws port:    $WS_PORT"
    echo "cdp port:   $CDP_PORT"
    echo "runtime:    $RUNTIME_SRC"
    echo
    local name pid state
    for name in dbus xkasmvnc openbox fcitx5 electron; do
        if is_our_pid "$name"; then
            pid="$(cat "${RUN_DIR}/${name}.pid")"
            state="alive"
        else
            pid="-"
            state="stopped"
        fi
        printf '%-12s %-8s %s\n' "$name" "$state" "$pid"
    done
    echo
    echo "-- listeners --"
    local lines
    lines="$(ss -ltnpH 2>/dev/null | awk -v a=":${WS_PORT}" -v b=":${CDP_PORT}" '
        $4 ~ (a "$") || $4 ~ (b "$") { print }
    ' || true)"
    if [[ -n "$lines" ]]; then
        printf '%s\n' "$lines"
    else
        echo "(none on ws/cdp ports)"
    fi
    if is_our_pid xkasmvnc; then
        echo
        echo "-- xkasmvnc http --"
        local code
        code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 3 "http://127.0.0.1:${WS_PORT}/" 2>/dev/null || true)"
        echo "HTTP / => ${code:-000}"
    fi
    if is_our_pid electron; then
        echo
        echo "-- electron CDP targets --"
        curl -fsS --max-time 3 "http://127.0.0.1:${CDP_PORT}/json/list" 2>/dev/null \
            | python3 -c 'import json,sys; d=json.load(sys.stdin); [print(x.get("type"), x.get("title"), x.get("url","")[:80]) for x in d]' \
            2>/dev/null || echo "(cdp not ready)"
        echo
        echo "-- X11/desktop links --"
        ls -ld "${HOME_DIR}/.workbuddy" "${HOME_DIR}/WorkBuddy" 2>/dev/null || true
        echo
        echo "-- process snapshot --"
        ps -o pid,ppid,user,rss,%cpu,comm -p "$(cat "${RUN_DIR}/electron.pid" 2>/dev/null || echo 0)" 2>/dev/null || true
        echo "electron 进程树总 RSS(含重复计数，按数据目录过滤): $(ps -eo rss,args | awk -v d="$DATA_DIR" '$0 ~ /workbuddy/ && index($0, d) {s+=$1} END {print s+0}') KB"
    fi
}

# ---------------------------------------------------------------------------
# status / stop
# ---------------------------------------------------------------------------

if [[ "$CMD" == "status" && -f "${RUN_DIR}/start-info" ]]; then
    while IFS='=' read -r k v; do
        case "$k" in
            DISPLAY) DISPLAY_NUM="$v" ;;
            WS_PORT) WS_PORT="$v" ;;
            CDP_PORT) CDP_PORT="$v" ;;
            RUNTIME) RUNTIME_SRC="$v" ;;
        esac
    done < "${RUN_DIR}/start-info"
fi

if [[ "$CMD" == "status" ]]; then
    if [[ -d "$RUN_DIR" ]]; then
        show_status
    else
        echo "尚未启动：$DATA_DIR 下没有 run/ 目录"
    fi
    exit 0
fi

if [[ "$CMD" == "stop" ]]; then
    stop_stack
    echo "M0 栈已停止（仅处理 $RUN_DIR 下记录且 starttime 匹配的 PID）"
    exit 0
fi

# ---------------------------------------------------------------------------
# up
# ---------------------------------------------------------------------------

[[ "$(id -u)" -ne 0 ]] || die "M0 必须非 root 运行；不要用 root 跑 Electron/KasmVNC"

if [[ -d "$RUN_DIR" ]] && is_our_pid electron; then
    echo "已运行，不重复启动："
    show_status
    exit 0
fi

if [[ -e "/tmp/.X${display_number}-lock" || -e "/tmp/.X11-unix/X${display_number}" ]]; then
    die "display ${DISPLAY_NUM} 已被占用（lock/socket 存在）"
fi
port_in_use "$WS_PORT" && die "ws 端口 ${WS_PORT} 已被占用"
port_in_use "$CDP_PORT" && die "cdp 端口 ${CDP_PORT} 已被占用"

mkdir -p "$CONFIG_DIR" "$HOME_DIR" "$WORKSPACE/WorkBuddy" "$LOG_DIR" "$RUN_DIR" "$BIN_DIR" \
    "$XDG_RUNTIME_DIR" "$HOME_DIR/.config" "$HOME_DIR/.cache" "$HOME_DIR/.local/share" "$HOME_DIR/.local/state"
chmod 700 "$DATA_DIR" "$CONFIG_DIR" "$HOME_DIR" "$RUN_DIR" "$XDG_RUNTIME_DIR"
cat > "${RUN_DIR}/start-info" <<EOF
DISPLAY=${DISPLAY_NUM}
WS_PORT=${WS_PORT}
CDP_PORT=${CDP_PORT}
RUNTIME=${RUNTIME_SRC}
EOF

# 软件渲染/无桌面依赖；其余 XDG/CONFIG 环境全部隔离在 DATA_DIR 下。
export HOME="$HOME_DIR"
export XDG_CONFIG_HOME="${HOME_DIR}/.config"
export XDG_CACHE_HOME="${HOME_DIR}/.cache"
export XDG_DATA_HOME="${HOME_DIR}/.local/share"
export XDG_STATE_HOME="${HOME_DIR}/.local/state"
export XDG_RUNTIME_DIR
export DISPLAY="$DISPLAY_NUM"
export LANG="$LANG_VALUE"
export LC_ALL="$LANG_VALUE"
export GTK_IM_MODULE=fcitx
export QT_IM_MODULE=fcitx
export SDL_IM_MODULE=fcitx
export XMODIFIERS="@im=fcitx"
export WORKBUDDY_CONFIG_DIR="$CONFIG_DIR"
export WORKBUDDY_USER_DATA_DIR="${CONFIG_DIR}/app"
export WORKBUDDY_REMOTE_DEBUGGING_PORT="$CDP_PORT"
export ELECTRON_DISABLE_SECURITY_WARNINGS=1
unset WAYLAND_DISPLAY
unset ELECTRON_RUN_AS_NODE

if [[ -e "${HOME_DIR}/.workbuddy" && ! -L "${HOME_DIR}/.workbuddy" ]]; then
    die "${HOME_DIR}/.workbuddy 是真实目录，拒绝制造第二份配置；请先备份/清理"
fi
ln -sfn "$CONFIG_DIR" "${HOME_DIR}/.workbuddy"
if [[ -e "${HOME_DIR}/WorkBuddy" && ! -L "${HOME_DIR}/WorkBuddy" ]]; then
    if [[ -n "$(ls -A "${HOME_DIR}/WorkBuddy" 2>/dev/null || true)" ]]; then
        die "${HOME_DIR}/WorkBuddy 是已有非空真实目录，拒绝覆盖；请清理/迁移"
    fi
    rmdir "${HOME_DIR}/WorkBuddy"
fi
ln -sfn "${WORKSPACE}/WorkBuddy" "${HOME_DIR}/WorkBuddy"

# --- 构建临时 Desktop 树（只复制二进制；其余硬链接/软链接） ---
rm -rf "$DESKTOP_DIR"
mkdir -p "$DESKTOP_DIR/resources"
ln -sfn "$RUNTIME_SRC" "$RUNTIME_LINK"
cp -p "${ELECTRON_ROOT}/workbuddy" "${DESKTOP_DIR}/workbuddy"
chmod 755 "${DESKTOP_DIR}/workbuddy"

shopt -s dotglob nullglob
for entry in "${ELECTRON_ROOT}"/*; do
    base="$(basename "$entry")"
    case "$base" in
        resources|workbuddy) continue ;;
    esac
    ln -s "$entry" "${DESKTOP_DIR}/${base}"
done
for entry in "${ELECTRON_ROOT}/resources"/*; do
    base="$(basename "$entry")"
    case "$base" in
        app.asar|app.asar.unpacked) continue ;;
    esac
    ln -s "$entry" "${DESKTOP_DIR}/resources/${base}"
done
ln -s ../../runtime "${DESKTOP_DIR}/resources/app"
ln -s ../../runtime/app.asar.unpacked "${DESKTOP_DIR}/resources/app.asar.unpacked"

# --- DBus 会话总线 ---
if command -v dbus-daemon >/dev/null 2>&1; then
    mapfile -t dbus_lines < <(dbus-daemon --session --fork --print-address=1 --print-pid=1)
    [[ "${#dbus_lines[@]}" -ge 2 ]] || die "dbus-daemon 启动失败"
    export DBUS_SESSION_BUS_ADDRESS="${dbus_lines[0]}"
    save_pid dbus "${dbus_lines[1]}"
else
    echo "WARN: 没有 dbus-daemon，Electron 可能缺少会话总线" >&2
fi

# --- 可选的 workbuddy:// 回调包装（必须在 DBus 地址确定之后生成） ---
if [[ "$WITH_URL_HANDLER" -eq 1 ]] && command -v xdg-mime >/dev/null 2>&1; then
    cat > "${BIN_DIR}/workbuddy-url-handler" <<EOF
#!/bin/sh
export HOME="${HOME_DIR}"
export XDG_CONFIG_HOME="${XDG_CONFIG_HOME}"
export XDG_CACHE_HOME="${XDG_CACHE_HOME}"
export XDG_DATA_HOME="${XDG_DATA_HOME}"
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR}"
export DISPLAY="${DISPLAY_NUM}"
export DBUS_SESSION_BUS_ADDRESS="${DBUS_SESSION_BUS_ADDRESS:-}"
export LANG="${LANG_VALUE}"
export LC_ALL="${LANG_VALUE}"
export WORKBUDDY_CONFIG_DIR="${CONFIG_DIR}"
export WORKBUDDY_USER_DATA_DIR="${CONFIG_DIR}/app"
export WORKBUDDY_REMOTE_DEBUGGING_PORT="${CDP_PORT}"
exec "${DESKTOP_DIR}/workbuddy" "\$@"
EOF
    chmod 755 "${BIN_DIR}/workbuddy-url-handler"
    mkdir -p "${XDG_DATA_HOME}/applications"
    cat > "${XDG_DATA_HOME}/applications/workbuddy.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=WorkBuddy
Exec=${BIN_DIR}/workbuddy-url-handler %u
Terminal=false
NoDisplay=true
MimeType=x-scheme-handler/workbuddy;
EOF
fi

# --- Xkasmvnc（仅 loopback；实际只监听 websocketPort，rfbport 不对外） ---
echo "启动 Xkasmvnc ${DISPLAY_NUM} ws=127.0.0.1:${WS_PORT}"
(
    export HOME="$HOME_DIR"
    kasm_libdir="${KASM_ROOT}/usr/lib/x86_64-linux-gnu"
    if [[ -d "${KASM_ROOT}/usr/lib/aarch64-linux-gnu" ]]; then
        kasm_libdir="${KASM_ROOT}/usr/lib/aarch64-linux-gnu"
    fi
    kasm_ld_path="$kasm_libdir"
    if [[ -n "${LD_LIBRARY_PATH:-}" ]]; then
        kasm_ld_path="${kasm_ld_path}:${LD_LIBRARY_PATH}"
    fi
    nohup env HOME="$HOME_DIR" \
        LD_LIBRARY_PATH="${kasm_ld_path}" \
        "$KASM_BIN" "$DISPLAY_NUM" \
        -geometry "$GEOMETRY" -depth 24 \
        -interface 127.0.0.1 -publicIP 127.0.0.1 -udpPort 0 \
        -rfbport "$((WS_PORT + 1))" -websocketPort "$WS_PORT" \
        -httpd "$KASM_WWW" -xkbdir /usr/share/X11/xkb \
        -SecurityTypes None -DisableBasicAuth \
        >"${LOG_DIR}/xkasmvnc.log" 2>&1 </dev/null &
    echo $! > "${RUN_DIR}/xkasmvnc.pid"
)
xkasm_pid="$(cat "${RUN_DIR}/xkasmvnc.pid")"
pid_starttime "$xkasm_pid" > "${RUN_DIR}/xkasmvnc.start" 2>/dev/null || true

for _ in $(seq 1 60); do
    if curl -fsS --max-time 1 "http://127.0.0.1:${WS_PORT}/" >/dev/null 2>&1; then
        break
    fi
    kill -0 "$xkasm_pid" 2>/dev/null || break
    sleep 0.25
done
if ! kill -0 "$xkasm_pid" 2>/dev/null || ! curl -fsS --max-time 1 "http://127.0.0.1:${WS_PORT}/" >/dev/null 2>&1; then
    echo "--- xkasmvnc.log ---" >&2
    tail -n 30 "${LOG_DIR}/xkasmvnc.log" >&2 || true
    stop_stack
    die "Xkasmvnc 未就绪（端口 ${WS_PORT}）"
fi
listeners="$(port_listener "$WS_PORT")"
if [[ -n "$listeners" ]] && printf '%s\n' "$listeners" | grep -vqE '^127\.0\.0\.1:'; then
    echo "监听地址: $listeners" >&2
    stop_stack
    die "KasmVNC 监听了非 loopback 地址（要求 127.0.0.1）"
fi

# --- openbox ---
if command -v openbox >/dev/null 2>&1; then
    nohup env HOME="$HOME_DIR" DISPLAY="$DISPLAY_NUM" XDG_CONFIG_HOME="${HOME_DIR}/.config" \
        openbox --sm-disable >"${LOG_DIR}/openbox.log" 2>&1 </dev/null &
    save_pid openbox "$!"
else
    echo "WARN: 没有 openbox，桌面没有窗口管理器" >&2
fi

# --- fcitx5 ---
if [[ "$WITH_IME" -eq 1 ]] && command -v fcitx5 >/dev/null 2>&1; then
    nohup env HOME="$HOME_DIR" DISPLAY="$DISPLAY_NUM" DBUS_SESSION_BUS_ADDRESS="${DBUS_SESSION_BUS_ADDRESS:-}" \
        XDG_CONFIG_HOME="${HOME_DIR}/.config" XDG_CACHE_HOME="${HOME_DIR}/.cache" \
        XDG_DATA_HOME="${HOME_DIR}/.local/share" XDG_RUNTIME_DIR="$XDG_RUNTIME_DIR" \
        LANG="$LANG_VALUE" LC_ALL="$LANG_VALUE" \
        GTK_IM_MODULE=fcitx QT_IM_MODULE=fcitx SDL_IM_MODULE=fcitx XMODIFIERS="@im=fcitx" \
        fcitx5 --verbose '*=4' >"${LOG_DIR}/fcitx5.log" 2>&1 </dev/null &
    save_pid fcitx5 "$!"
fi

# --- Electron 桌面端 ---
echo "启动官方 WorkBuddy Electron（runtime=${RUNTIME_SRC}）"
nohup env HOME="$HOME_DIR" DISPLAY="$DISPLAY_NUM" \
    XDG_CONFIG_HOME="${HOME_DIR}/.config" XDG_CACHE_HOME="${HOME_DIR}/.cache" \
    XDG_DATA_HOME="${HOME_DIR}/.local/share" XDG_STATE_HOME="${HOME_DIR}/.local/state" \
    XDG_RUNTIME_DIR="$XDG_RUNTIME_DIR" DBUS_SESSION_BUS_ADDRESS="${DBUS_SESSION_BUS_ADDRESS:-}" \
    LANG="$LANG_VALUE" LC_ALL="$LANG_VALUE" \
    GTK_IM_MODULE=fcitx QT_IM_MODULE=fcitx SDL_IM_MODULE=fcitx XMODIFIERS="@im=fcitx" \
    WORKBUDDY_CONFIG_DIR="$CONFIG_DIR" WORKBUDDY_USER_DATA_DIR="${CONFIG_DIR}/app" \
    WORKBUDDY_REMOTE_DEBUGGING_PORT="$CDP_PORT" \
    "${DESKTOP_DIR}/workbuddy" \
    --disable-gpu --disable-dev-shm-usage \
    --user-data-dir="${CONFIG_DIR}/app" \
    >"${LOG_DIR}/electron.log" 2>&1 </dev/null &
save_pid electron "$!"

electron_pid="$(cat "${RUN_DIR}/electron.pid")"
cdp_ready=0
for _ in $(seq 1 "$WAIT_SECONDS"); do
    if curl -fsS --max-time 1 "http://127.0.0.1:${CDP_PORT}/json/list" 2>/dev/null \
        | grep -q '"type": "page"'; then
        cdp_ready=1
        break
    fi
    kill -0 "$electron_pid" 2>/dev/null || break
    sleep 0.5
done
if [[ "$cdp_ready" -ne 1 ]]; then
    echo "--- electron.log ---" >&2
    tail -n 40 "${LOG_DIR}/electron.log" >&2 || true
    stop_stack
    die "Electron CDP 未就绪（端口 ${CDP_PORT}）"
fi

# 注册 xdg 回调（在启动后注册，Electron 已完成 minimal setup；提前注册也没有坏处）
if [[ "$WITH_URL_HANDLER" -eq 1 ]] && command -v xdg-mime >/dev/null 2>&1; then
    xdg-mime default workbuddy.desktop x-scheme-handler/workbuddy 2>/dev/null || true
    echo "xdg handler: $(xdg-mime query default x-scheme-handler/workbuddy 2>/dev/null || echo unknown)"
fi

echo
echo "M0 栈已启动。访问："
echo "  KasmVNC 直连: http://127.0.0.1:${WS_PORT}/"
echo "  CDP:          http://127.0.0.1:${CDP_PORT}/json/list"
echo "  gateway 路径测试: /desktop/ + #path=desktop/websockify"
echo "  Electron 日志: ${LOG_DIR}/electron.log"
echo "  KasmVNC 日志:  ${LOG_DIR}/xkasmvnc.log"
echo "  数据目录:      ${CONFIG_DIR}"
echo "  工作空间:      ${HOME_DIR}/WorkBuddy -> ${WORKSPACE}/WorkBuddy"
echo
echo "停止: scripts/poc-desktop-m0.sh stop --data-dir ${DATA_DIR}"
