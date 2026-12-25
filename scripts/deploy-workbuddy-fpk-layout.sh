#!/bin/bash
#
# WorkBuddy 5.11.8: deploy the fpk payload into the fnOS app layout WITHOUT the
# App Center (route 2 fallback when the unsigned fpk is refused or the App
# Center is unavailable).  Run as root:
#
#   sudo bash deploy-workbuddy-fpk-layout.sh --token '<32-char token>' [options]
#
# What it does (same layout as a real fnOS fpk install):
#   1) creates the package user/group `workbuddy` if missing
#   2) creates /vol2/@appcenter|@appdata|@apphome|@appconf|@appmeta|@apptemp/workbuddy
#      and the /var/apps/workbuddy/* symlinks (target/var/home/etc/meta/tmp)
#   3) extracts <fpk> -> cmd/config/wizard/manifest/icons into /var/apps/workbuddy
#      and app.tgz -> /vol2/@appcenter/workbuddy (runtime/adapter/ui)
#   4) runs cmd/install_callback with the same TRIM_* env fnOS provides
#      (creates data dirs, links app.asar.unpacked, writes etc/token)
#   5) optional start (--start).  By default the app is left stopped because
#      cmd/main intentionally refuses to start before migrate-workbuddy-data.sh
#      has copied the real profile (empty-DB guard).
#
# Options:
#   --fpk <file>        fpk path (default $WB_FPK or
#                       /vol2/@appdata/workbuddy/dist/workbuddy-5.11.8-x86.fpk)
#   --token <str>       access token, 8-64 chars [A-Za-z0-9_-] (required; do not use test tokens)
#   --start             start the app after install (only useful if data already migrated)
#   --skip-install-callback  do not run cmd/install_callback
#   --allow-autostart   do not refuse when old WorkBuddy autostart/cron hooks are found
#   --dry-run           print the plan, change nothing
#   -h | --help
#
# Integrity checks: set WB_FPK_SHA256 / WB_FPK_MANIFEST_CHECKSUM to pin the
# exact fpk you built; when unset the script only logs the observed values.
# WB_FPK is the default --fpk path.
#
# Refuses to overwrite an existing /var/apps/workbuddy or /vol2/@appcenter/workbuddy
# (uninstall the App Center app first if you really want to switch to route 2).
#
#
set -u

APP="workbuddy"
# Legacy desktop user/home (override for your own NAS account).
LEGACY_HOME="${WB_LEGACY_HOME:-/home/user}"
LEGACY_USER="${WB_LEGACY_USER:-$(basename "$LEGACY_HOME")}"
# 可选完整性校验：构建出包后把 sha256 / manifest checksum 写入下面两个环境变量，
# 未设置时只打印观测值、不做比对。
FPK="${WB_FPK:-/vol2/@appdata/workbuddy/dist/workbuddy-5.11.8-x86.fpk}"
EXPECTED_FPK_SHA256="${WB_FPK_SHA256:-}"
EXPECTED_MANIFEST_CHECKSUM="${WB_FPK_MANIFEST_CHECKSUM:-}"
TOKEN=""
DO_START=0
SKIP_CALLBACK=0
DRY=0
ALLOW_AUTOSTART=0

LOGDIR="${WB_DEPLOY_LOG_DIR:-/var/log/workbuddy-migration}"
TS="$(date +%Y%m%d-%H%M%S)"
LOG_FILE="${LOGDIR}/deploy-${TS}.log"

APPCENTER="/vol2/@appcenter/${APP}"
APPDATA="/vol2/@appdata/${APP}"
APPHOME="/vol2/@apphome/${APP}"
APPCONF="/vol2/@appconf/${APP}"
APPMETA="/vol2/@appmeta/${APP}"
APPTEMP="/vol2/@apptemp/${APP}"
VARAPP="/var/apps/${APP}"

while [ $# -gt 0 ]; do
    case "$1" in
        --fpk) shift; [ $# -gt 0 ] || { echo "--fpk needs a file" >&2; exit 2; }; FPK="$1" ;;
        --token) shift; [ $# -gt 0 ] || { echo "--token needs a value" >&2; exit 2; }; TOKEN="$1" ;;
        --start) DO_START=1 ;;
        --skip-install-callback) SKIP_CALLBACK=1 ;;
        --allow-autostart) ALLOW_AUTOSTART=1 ;;
        --dry-run) DRY=1 ;;
        -h|--help) sed -n '2,37p' "$0"; exit 0 ;;
        *) echo "unknown argument: $1" >&2; exit 2 ;;
    esac
    shift
done

if [ "$(id -u)" != "0" ]; then
    echo "ERROR: 必须以 root 运行（sudo bash $0）" >&2
    exit 1
fi
mkdir -p "$LOGDIR"
: > "$LOG_FILE"
chmod 640 "$LOG_FILE" 2>/dev/null || true

log() { printf '%s %s\n' "$(date '+%F %T')" "$*" | tee -a "$LOG_FILE"; }
die() { log "ERROR: $*"; exit 1; }

# P2-13: old WorkBuddy autostart/cron/systemd hooks must be disabled before a
# deploy/migration, otherwise the old Electron app can restart behind our back
# and fight for the DB / ports.
autostart_check() {
    local hits
    hits="$(
        {
            crontab -l -u "$LEGACY_USER" 2>/dev/null | grep -Ei 'restart-workbuddy|workbuddy-web|workbuddy_web|workbuddy --no-sandbox|/opt/WorkBuddy/workbuddy' | grep -v '^[[:space:]]*#' || true
            grep -REn -I 'restart-workbuddy|workbuddy-web|workbuddy_web|workbuddy --no-sandbox|/opt/WorkBuddy/workbuddy' \
                /etc/cron.d /etc/crontab /var/spool/cron /etc/systemd/system /etc/systemd/user \
                ${LEGACY_HOME}/.config/systemd ${LEGACY_HOME}/.config/autostart /etc/rc.local \
                2>/dev/null | grep -v ':[0-9]*:[[:space:]]*#' || true
            for f in ${LEGACY_HOME}/.bashrc ${LEGACY_HOME}/.profile ${LEGACY_HOME}/.bash_profile; do
                [ -f "$f" ] && grep -HnE 'restart-workbuddy|workbuddy-web|workbuddy_web|workbuddy --no-sandbox|/opt/WorkBuddy/workbuddy' "$f" 2>/dev/null | grep -v ':[0-9]*:[[:space:]]*#' || true
            done
        } | head -n 20
    )"
    if [ -n "$hits" ]; then
        log "检测到旧版 WorkBuddy 自启动/计划任务引用（P2-13）："
        printf '%s\n' "$hits" | while IFS= read -r line; do log "  $line"; done
        if [ "$ALLOW_AUTOSTART" = "1" ]; then
            log "WARNING: --allow-autostart 已指定，继续（风险自负）"
        else
            die "请先禁用以上旧版 WorkBuddy 自启动/定时任务（或用 --allow-autostart 明确跳过该项检查）"
        fi
    else
        log "autostart check: no old WorkBuddy autostart/cron/systemd hooks found"
    fi
}

log "=== deploy-workbuddy-fpk-layout.sh start (dry-run=$DRY) ==="
[ -s "$FPK" ] || die "fpk 不存在：$FPK"
command -v sha256sum >/dev/null 2>&1 || die "缺少 sha256sum"
got_fpk_sha="$(sha256sum "$FPK" | awk '{print $1}')"
if [ -n "$EXPECTED_FPK_SHA256" ]; then
    [ "$got_fpk_sha" = "$EXPECTED_FPK_SHA256" ] || die "fpk sha256 不符（期望 ${EXPECTED_FPK_SHA256}，实际 ${got_fpk_sha}）：${FPK}（可用 WB_FPK_SHA256 指定期望值）"
    log "fpk sha256 OK: ${got_fpk_sha} (${FPK})"
else
    log "fpk sha256: ${got_fpk_sha} (${FPK})（未设置 WB_FPK_SHA256，跳过比对）"
fi
[ -n "$TOKEN" ] || die "必须用 --token 指定访问令牌（32 位随机串，A-Za-z0-9_-）"
printf '%s' "$TOKEN" | grep -Eq '^[A-Za-z0-9_-]{8,64}$' || die "令牌格式不合法：需满足 ^[A-Za-z0-9_-]{8,64}$"
case "$TOKEN" in testtoken*) die "拒绝使用测试令牌（testtoken*），请生成 32 位随机串" ;; esac
autostart_check

if [ -e "$VARAPP" ] || [ -e "$APPCENTER" ]; then
    die "检测到已有安装痕迹（$VARAPP 或 $APPCENTER 已存在）。本脚本拒绝覆盖；如已通过应用中心安装请勿再执行本脚本。"
fi
command -v tar >/dev/null 2>&1 || die "缺少 tar"

if [ "$DRY" = "1" ]; then
    log "[dry-run] would create user/group ${APP} (if missing)"
    log "[dry-run] would create ${APPCENTER} ${APPDATA} ${APPHOME} ${APPCONF} ${APPMETA} ${APPTEMP} ${VARAPP}"
    log "[dry-run] would link ${VARAPP}/{etc,home,meta,tmp,var,target} -> ${APPCONF},${APPHOME},${APPMETA},${APPTEMP},${APPDATA},${APPCENTER}"
    log "[dry-run] would extract ${FPK}: cmd/config/wizard/manifest/icons -> ${VARAPP}, app.tgz -> ${APPCENTER}"
    log "[dry-run] would run ${VARAPP}/cmd/install_callback with TRIM_APPDEST=${APPCENTER} TRIM_PKGVAR=${APPDATA} wizard_path=<token>"
    [ "$DO_START" = "1" ] && log "[dry-run] would run bash ${VARAPP}/cmd/main start" || log "[dry-run] would leave app stopped (use --start to start)"
    log "dry-run complete; nothing changed"
    exit 0
fi

# 1) user / group -----------------------------------------------------------
if ! getent group "$APP" >/dev/null 2>&1; then
    groupadd -r "$APP" || die "groupadd ${APP} 失败"
    log "created group ${APP}"
fi
if ! id -u "$APP" >/dev/null 2>&1; then
    useradd -r -g "$APP" -s /usr/sbin/nologin -d "$APPHOME" -M "$APP" || die "useradd ${APP} 失败"
    log "created user ${APP}"
fi

# 2) directories & /var/apps symlinks --------------------------------------
mkdir -p "$APPCENTER" "$APPDATA" "$APPHOME" "$APPCONF" "$APPMETA" "$APPTEMP" "$VARAPP" || die "创建目录失败"
chmod 755 "$APPCENTER" "$APPDATA" "$APPHOME" "$APPCONF" "$APPMETA" "$APPTEMP" "$VARAPP" 2>/dev/null || true
for pair in "etc|$APPCONF" "home|$APPHOME" "meta|$APPMETA" "tmp|$APPTEMP" "var|$APPDATA" "target|$APPCENTER"; do
    name="${pair%%|*}"; target="${pair##*|}"
    ln -sfn "$target" "${VARAPP}/${name}" || die "创建符号链接失败：${VARAPP}/${name}"
done
log "layout created under /vol2/@* and ${VARAPP}"

# 3) extract fpk ------------------------------------------------------------
STAGE="$(mktemp -d /tmp/wb-fpk-deploy.XXXXXX)" || die "mktemp 失败"
cleanup_stage() { [ -n "${STAGE:-}" ] && [ -d "$STAGE" ] && rm -rf "$STAGE"; }
trap cleanup_stage EXIT

tar xzf "$FPK" -C "$STAGE" || die "解包 fpk 失败：$FPK"
for f in app.tgz cmd config manifest; do
    [ -e "${STAGE}/${f}" ] || die "fpk 缺少 ${f}"
done
got_mc="$(sed -n 's/^checksum[[:space:]]*=[[:space:]]*//p' "${STAGE}/manifest" | tail -n 1 | tr -d '\r[:space:]')"
if [ -n "$EXPECTED_MANIFEST_CHECKSUM" ]; then
    [ "$got_mc" = "$EXPECTED_MANIFEST_CHECKSUM" ] || die "manifest checksum 不符（期望 ${EXPECTED_MANIFEST_CHECKSUM}，实际 ${got_mc:-<空>}）（可用 WB_FPK_MANIFEST_CHECKSUM 指定期望值）"
    log "fpk manifest checksum OK: ${got_mc}"
else
    log "fpk manifest checksum: ${got_mc:-<空>}（未设置 WB_FPK_MANIFEST_CHECKSUM，跳过比对）"
fi

cp -a "${STAGE}/cmd" "${STAGE}/config" "${VARAPP}/" || die "复制 cmd/config 失败"
for f in manifest wizard ICON.PNG ICON_256.PNG; do
    [ -e "${STAGE}/${f}" ] && cp -a "${STAGE}/${f}" "${VARAPP}/" || true
done
chmod 644 "${VARAPP}/manifest" 2>/dev/null || true
chmod 755 "${VARAPP}/cmd/"* 2>/dev/null || true
if [ -d "${VARAPP}/wizard" ]; then
    chmod 755 "${VARAPP}/wizard" 2>/dev/null || true
    chmod 644 "${VARAPP}/wizard/"* 2>/dev/null || true
fi

tar xzf "${STAGE}/app.tgz" -C "$APPCENTER" || die "解包 app.tgz 失败"
[ -d "${APPCENTER}/runtime" ] || die "payload 不完整：缺少 ${APPCENTER}/runtime"
[ -f "${APPCENTER}/adapter/server.mjs" ] || die "payload 不完整：缺少 ${APPCENTER}/adapter/server.mjs"
[ -d "${APPCENTER}/ui" ] || die "payload 不完整：缺少 ${APPCENTER}/ui"
log "payload extracted: ${FPK} -> ${APPCENTER}"

# app files belong to the package user (runtime/plugins may materialise caches there)
chown -R "${APP}:${APP}" "$APPCENTER" 2>/dev/null || true
chmod 755 "${APPCENTER}/adapter/"* 2>/dev/null || true

# 4) install callback (same env as fnOS) ------------------------------------
if [ "$SKIP_CALLBACK" = "1" ]; then
    log "--skip-install-callback requested; install_callback NOT run (token/symlinks/data dirs must be prepared manually)"
else
    log "running cmd/install_callback"
    if ! TRIM_APPDEST="$APPCENTER" TRIM_PKGVAR="$APPDATA" TRIM_PKGHOME="$APPHOME" \
         TRIM_USERNAME="$APP" TRIM_GROUPNAME="$APP" TRIM_TEMP_LOGFILE="$LOG_FILE" \
         wizard_path="$TOKEN" bash "${VARAPP}/cmd/install_callback" >>"$LOG_FILE" 2>&1; then
        die "cmd/install_callback 失败（见 ${LOG_FILE}）"
    fi
    # install_callback writes etc/token (600) from wizard_path.  Never silently
    # ignore --token when a stale token file exists (P2-13).
    TOKEN_FILE="${APPDATA}/etc/token"
    if [ -s "$TOKEN_FILE" ]; then
        EXISTING="$(tr -d '[:space:]' < "$TOKEN_FILE" 2>/dev/null || true)"
        if [ "$EXISTING" != "$TOKEN" ]; then
            die "已存在 ${TOKEN_FILE} 且内容与 --token 不一致（APPDATA 残留旧令牌？）。请先备份/移走 ${TOKEN_FILE}，或改用与文件内容一致的 --token 后重试。"
        fi
    else
        mkdir -p "$(dirname "$TOKEN_FILE")"
        printf '%s' "$TOKEN" > "$TOKEN_FILE" || die "写入 token 失败：$TOKEN_FILE"
    fi
    chmod 600 "$TOKEN_FILE" 2>/dev/null || true
    chown "${APP}:${APP}" "$TOKEN_FILE" 2>/dev/null || true
    log "install_callback done (token file: ${TOKEN_FILE}, 600, matches --token)"
fi

# 5) optional start ---------------------------------------------------------
if [ "$DO_START" = "1" ]; then
    log "starting ${VARAPP}/cmd/main start"
    if TRIM_APPDEST="$APPCENTER" TRIM_PKGVAR="$APPDATA" TRIM_PKGHOME="$APPHOME" \
       TRIM_USERNAME="$APP" TRIM_GROUPNAME="$APP" bash "${VARAPP}/cmd/main" start >>"$LOG_FILE" 2>&1; then
        log "start returned 0"
    else
        log "WARN: start returned non-zero (expected if data not migrated yet: empty-DB guard). See ${APPDATA}/info.log"
    fi
else
    log "app left stopped (default)"
fi

cat <<EOF

=== deploy-workbuddy-fpk-layout.sh done ===
log : ${LOG_FILE}
app : ${APPCENTER}   data: ${APPDATA}   launcher: ${VARAPP}/cmd/main

Next steps:
  1) migrate the profile (root, maintenance window):
       sudo bash "$(dirname "$0")/migrate-workbuddy-data.sh"
  2) start the service:
       sudo bash ${VARAPP}/cmd/main start
       curl -s http://127.0.0.1:28471/_wb/health
  3) open http://<NAS_IP>:28471/<token>/
EOF
exit 0
