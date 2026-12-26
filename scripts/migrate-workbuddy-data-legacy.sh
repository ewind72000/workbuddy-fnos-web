#!/bin/bash
# LEGACY v1：旧版 root/rsync/软链迁移脚本，已不是统一入口；仅保留供旧迁移回滚与历史参考，请勿新用。
#
# WorkBuddy 5.11.8 migration: copy the old desktop-streaming profile into the
# fns fpk data directory, verify the copy, fix ownership, and (optionally,
# default on) switch the 4 legacy home paths to transitional symlinks.
# See README.md for the full migration flow.
#
# Run as root (sudo bash ...) in a quiet maintenance window, AFTER:
#   - the fpk is installed (app data dir exists) and the new app is stopped;
#   - old WorkBuddy autostart entries are temporarily disabled;
#   - no automation is running.
#
# Options:
#   --skip-stop-old              do not call restart-workbuddy.sh stop (already stopped)
#   --skip-symlink               only copy/verify/chown, do not switch symlinks
#   --skip-restored-auth         do not in-place chown/ACL the restored data root
#   --allow-running-automation   proceed even if automation_runtime_state has running=1
#   --allow-autostart            proceed even if old WorkBuddy autostart/cron hooks are found
#   --at-rest FILE               at-rest bootstrap material (default:
#                                ${WB_MIGRATION_LOG_DIR:-/var/log/workbuddy-migration}/secrets/at-rest-logger.json)
#   -h | --help
#
# Also:
#   * does NOT copy
#     ~/.workbuddy/workspace/sessions/ (per-session file-rollback snapshots:
#     1.38M tiny files / ~84 GiB on /vol2's 64K-cluster ext4). Old snapshots
#     stay untouched on the old disk inside .workbuddy.pre-migration; the new
#     profile simply has no historical file-rollback snapshots.
#     Enforced in BOTH sync_pair and check_pair via
#     --exclude=/workspace/sessions/, plus a post-check that the dir is absent.
#   * in-place authorizes the restored data root (still referenced by absolute
#     paths in sessions.cwd / workspaces.path / automations.cwds + prompt):
#     chown -R workbuddy:workbuddy <restored>, grants workbuddy traversal on the
#     ancestor chain (e.g. /vol2, /vol2/@appdata, <backup-dir>) via setfacl
#     u:workbuddy:--x (fallback chmod 711, original mode recorded), then
#     verifies read/write/git as workbuddy. It is NOT copied or moved.
#     State for rollback: <LOG_DIR>/restored-auth-<TS>.state
#   * deploys the at-rest credential bootstrap material to
#     <data>/etc/at-rest-logger.json (600, workbuddy) which cmd/main passes to
#     the adapter via WB_AT_REST_LOGGER; without it the copied profile's $wbEncrypted
#     credential fields cannot be decrypted.
#
set -u

D="${WB_DATA_DIR:-/vol2/@appdata/workbuddy}"
SRC_HOME="${WB_LEGACY_HOME:-/home/user}"
SRC_USER="${WB_LEGACY_USER:-$(basename "$SRC_HOME")}"
# Relative path under .workbuddy that is never copied into the new profile
# (old file-rollback snapshots stay on the old disk).
EXCLUDE_SESSIONS_REL="workspace/sessions"
TS="$(date +%Y%m%d-%H%M%S)"
LOG_DIR="${WB_MIGRATION_LOG_DIR:-/var/log/workbuddy-migration}"
LOG_FILE="${LOG_DIR}/migrate-${TS}.log"
AT_REST_SRC="${WB_AT_REST_SOURCE:-${LOG_DIR}/secrets/at-rest-logger.json}"
CMD_MAIN="/var/apps/workbuddy/cmd/main"
LIVE_CMD="${SRC_HOME}/workbuddy/restart-workbuddy.sh"
NODE_BIN="/vol2/@appcenter/nodejs_v22/bin/node"
[ -x "$NODE_BIN" ] || NODE_BIN="/var/apps/nodejs_v22/target/bin/node"

# Package user that owns the new data dir and gets in-place access to the
# restored data root (override only for rehearsal runs).
SERVICE_USER="${WB_APP_USER:-workbuddy}"
RESTORED_ROOT="${WB_RESTORED_ROOT:-/vol2/@appdata/workbuddy/backup/WorkBuddy-restored-2026-12-19}"
RESTORED_PARENT="${WB_RESTORED_PARENT:-/vol2/@appdata/workbuddy/backup}"
RESTORED_ORIG_OWNER="${WB_RESTORED_ORIG_OWNER:-${SRC_USER}:Users}"
TRAVERSAL_CHAIN=("/vol2" "/vol2/@appdata" "/vol2/@appdata/workbuddy" "$RESTORED_PARENT")
AUTH_STATE="${LOG_DIR}/restored-auth-${TS}.state"

SKIP_STOP_OLD=0
SKIP_SYMLINK=0
SKIP_RESTORED_AUTH=0
ALLOW_RUNNING=0
ALLOW_AUTOSTART=0

while [ $# -gt 0 ]; do
    case "$1" in
        --skip-stop-old) SKIP_STOP_OLD=1 ;;
        --skip-symlink) SKIP_SYMLINK=1 ;;
        --skip-restored-auth) SKIP_RESTORED_AUTH=1 ;;
        --allow-running-automation) ALLOW_RUNNING=1 ;;
        --allow-autostart) ALLOW_AUTOSTART=1 ;;
        --at-rest) shift; [ $# -gt 0 ] || { echo "--at-rest needs a file" >&2; exit 2; }; AT_REST_SRC="$1" ;;
        -h|--help) sed -n '2,34p' "$0"; exit 0 ;;
        *) echo "unknown argument: $1" >&2; exit 2 ;;
    esac
    shift
done

if [ "$(id -u)" != "0" ]; then
    echo "ERROR: 必须以 root 运行（sudo bash $0）" >&2
    exit 1
fi
mkdir -p "$LOG_DIR"
: > "$LOG_FILE"
chmod 640 "$LOG_FILE" 2>/dev/null || true

log() {
    printf '%s %s\n' "$(date '+%F %T')" "$*" | tee -a "$LOG_FILE"
}
die() {
    log "ERROR: $*"
    exit 1
}

# P2-13: old WorkBuddy autostart/cron/systemd hooks must be disabled before a
# migration, otherwise the old Electron app can restart behind our back.
autostart_check() {
    local hits
    hits="$(
        {
            crontab -l -u "$SRC_USER" 2>/dev/null | grep -Ei 'restart-workbuddy|workbuddy-web|workbuddy_web|workbuddy --no-sandbox|/opt/WorkBuddy/workbuddy' | grep -v '^[[:space:]]*#' || true
            grep -REn -I 'restart-workbuddy|workbuddy-web|workbuddy_web|workbuddy --no-sandbox|/opt/WorkBuddy/workbuddy' \
                /etc/cron.d /etc/crontab /var/spool/cron /etc/systemd/system /etc/systemd/user \
                ${SRC_HOME}/.config/systemd ${SRC_HOME}/.config/autostart /etc/rc.local \
                2>/dev/null | grep -v ':[0-9]*:[[:space:]]*#' || true
            for f in ${SRC_HOME}/.bashrc ${SRC_HOME}/.profile ${SRC_HOME}/.bash_profile; do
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

# P1-?/本轮口径: restored data root stays in place and is authorized in place
# (the DB still points at it with absolute paths: sessions.cwd, workspaces.path,
# automations.cwds and automations.prompt). Never copied/moved into $D.
restored_authorize() {
    local t0 t1 dir cur_mode sample_sub repo f rc
    if [ "$SKIP_RESTORED_AUTH" = "1" ]; then
        log "skip-restored-auth requested; $RESTORED_ROOT left untouched (DB rows referencing it may be unreadable by ${SERVICE_USER})"
        return 0
    fi
    [ -d "$RESTORED_ROOT" ] || die "restored 数据根不存在：$RESTORED_ROOT（如确认无需就地授权请加 --skip-restored-auth）"
    log "restored in-place authorization: $RESTORED_ROOT (chown -R ${SERVICE_USER}:${SERVICE_USER}; not copied/moved)"

    : > "$AUTH_STATE" || die "无法写入状态文件：$AUTH_STATE"
    chmod 600 "$AUTH_STATE" 2>/dev/null || true
    {
        echo "RESTORED_ROOT=$RESTORED_ROOT"
        echo "RESTORED_ORIG_OWNER=$RESTORED_ORIG_OWNER"
        echo "TS=$TS"
    } >> "$AUTH_STATE"

    # a) recursive ownership (metadata only; 22G/245k files stay on /vol2)
    t0=$(date +%s)
    chown -R "${SERVICE_USER}:${SERVICE_USER}" "$RESTORED_ROOT" || die "chown -R ${SERVICE_USER}:${SERVICE_USER} $RESTORED_ROOT 失败"
    t1=$(date +%s)
    log "chown -R ${SERVICE_USER}:${SERVICE_USER} $RESTORED_ROOT took $((t1 - t0))s"

    # b) traversal for the package user on every ancestor of the restored root.
    #    Note: measured before migration, the storage ancestors (e.g. /vol2 with
    #    mode 0000 and the backup dir with mode 700) can block workbuddy, so all
    #    blocking ancestors get the minimal traverse entry.
    for dir in "${TRAVERSAL_CHAIN[@]}"; do
        [ -d "$dir" ] || { log "WARN: traversal ancestor missing: $dir"; continue; }
        if runuser -u "$SERVICE_USER" -- test -x "$dir" 2>/dev/null; then
            log "traverse OK (already): $dir (mode $(stat -c '%a' "$dir"))"
            continue
        fi
        cur_mode="$(stat -c '%a' "$dir")"
        log "traverse missing for ${SERVICE_USER}: $dir (mode $cur_mode); trying setfacl -m u:${SERVICE_USER}:--x"
        if command -v setfacl >/dev/null 2>&1 \
            && setfacl -m "u:${SERVICE_USER}:--x" "$dir" >>"$LOG_FILE" 2>&1 \
            && runuser -u "$SERVICE_USER" -- test -x "$dir" 2>/dev/null; then
            echo "ACL_DIR=$dir" >> "$AUTH_STATE"
            log "traverse granted via ACL: setfacl -m u:${SERVICE_USER}:--x $dir"
        else
            log "WARN: setfacl failed/unavailable on $dir; fallback chmod 711 (original mode $cur_mode recorded)"
            chmod 711 "$dir" || die "chmod 711 $dir 失败"
            echo "CHMOD_DIR=$dir $cur_mode" >> "$AUTH_STATE"
            runuser -u "$SERVICE_USER" -- test -x "$dir" 2>/dev/null || die "chmod 711 后 ${SERVICE_USER} 仍无法穿越 $dir"
            log "traverse granted via chmod 711: $dir (original mode $cur_mode)"
        fi
    done

    # c) verify as the package user: read, write (root + a subdir), git ownership
    if runuser -u "$SERVICE_USER" -- bash -c '
        set -e
        ls "$1" >/dev/null
        f=$(find "$1" -maxdepth 4 -type f -print -quit 2>/dev/null || true)
        [ -z "$f" ] || head -c 1 "$f" >/dev/null
    ' _ "$RESTORED_ROOT" >>"$LOG_FILE" 2>&1; then
        log "as-${SERVICE_USER} read check OK: $RESTORED_ROOT"
    else
        die "as-${SERVICE_USER} 无法读取 $RESTORED_ROOT（见日志 $LOG_FILE；检查路径链 ACL/权限）"
    fi

    sample_sub="$(find "$RESTORED_ROOT" -mindepth 1 -maxdepth 1 -type d -print -quit 2>/dev/null || true)"
    if runuser -u "$SERVICE_USER" -- bash -c '
        set -e
        root="$1"; sub="$2"
        f="$root/.wb-migrate-write-test.$$"
        echo ok > "$f"; cat "$f" >/dev/null; rm -f "$f"
        if [ -n "$sub" ]; then
            g="$sub/.wb-migrate-write-test.$$"
            echo ok > "$g"; rm -f "$g"
        fi
    ' _ "$RESTORED_ROOT" "$sample_sub" >>"$LOG_FILE" 2>&1; then
        log "as-${SERVICE_USER} write check OK: $RESTORED_ROOT${sample_sub:+ and $sample_sub}"
    else
        die "as-${SERVICE_USER} 无法写入 $RESTORED_ROOT（见日志 $LOG_FILE）"
    fi

    if command -v git >/dev/null 2>&1; then
        repo=""
        [ -d "$RESTORED_ROOT/F-ProgramTmp-WorkBuddy/claw/.git" ] && repo="$RESTORED_ROOT/F-ProgramTmp-WorkBuddy/claw"
        if [ -z "$repo" ]; then
            repo="$(find "$RESTORED_ROOT" -maxdepth 5 -type d -name .git -print -quit 2>/dev/null | sed 's#/\.git$##')"
        fi
        if [ -n "$repo" ] && [ -d "$repo/.git" ]; then
            if runuser -u "$SERVICE_USER" -- git -C "$repo" rev-parse --is-inside-work-tree >>"$LOG_FILE" 2>&1; then
                log "as-${SERVICE_USER} git check OK (no dubious ownership): $repo"
            else
                die "as-${SERVICE_USER} git -C $repo 失败（dubious ownership? 见日志 $LOG_FILE）"
            fi
        else
            # synthetic repo inside the restored root, owned by the package user
            repo="$RESTORED_ROOT/.wb-git-check-$$"
            if runuser -u "$SERVICE_USER" -- bash -c 'set -e; mkdir -p "$1"; git -C "$1" init -q; git -C "$1" status --porcelain' _ "$repo" >>"$LOG_FILE" 2>&1; then
                rm -rf -- "$repo" 2>/dev/null || true
                log "as-${SERVICE_USER} git check OK (synthetic repo under restored; no dubious ownership)"
            else
                rm -rf -- "$repo" 2>/dev/null || true
                die "as-${SERVICE_USER} git 自测失败（见日志 $LOG_FILE）"
            fi
        fi
    else
        log "WARN: git not found; skip git dubious-ownership check"
    fi

    echo "AUTH_DONE=1" >> "$AUTH_STATE"
    log "restored in-place authorization done; rollback state: $AUTH_STATE"
}

log "=== migrate-workbuddy-data.sh start (data dir: $D) ==="
[ -d "$D" ] || die "目标数据目录不存在：$D（请先安装 workbuddy-5.11.8-x86.fpk 或执行 deploy-workbuddy-fpk-layout.sh）"
[ -x "$NODE_BIN" ] || die "找不到 Node.js v22：$NODE_BIN"
autostart_check

# 1) new app must be stopped
if command -v bash >/dev/null 2>&1 && [ -f "$CMD_MAIN" ]; then
    if bash "$CMD_MAIN" status >/dev/null 2>&1; then
        die "新版 WorkBuddy 正在运行。请先停止：bash $CMD_MAIN stop"
    fi
fi

# 2) stop old desktop-streaming app
if [ "$SKIP_STOP_OLD" != "1" ]; then
    if [ -x "$LIVE_CMD" ]; then
        log "stopping old WorkBuddy via $LIVE_CMD stop"
        runuser -u "$SRC_USER" -- bash "$LIVE_CMD" stop >>"$LOG_FILE" 2>&1 || log "WARN: restart-workbuddy.sh stop returned non-zero"
    else
        log "WARN: $LIVE_CMD not found; trying pkill fallback"
        pkill -TERM -f "workbuddy --no-sandbox" 2>/dev/null || true
    fi
    sleep 3
    i=0
    while pgrep -f "workbuddy --no-sandbox" >/dev/null 2>&1 && [ "$i" -lt 15 ]; do
        sleep 1
        i=$((i + 1))
    done
    if pgrep -f "workbuddy --no-sandbox" >/dev/null 2>&1; then
        die "旧版 WorkBuddy 仍在运行（pkill -f 'workbuddy --no-sandbox' 或手工处理后重试）"
    fi
    log "old WorkBuddy stopped"
fi

for port in 9222 34302 5908; do
    if ss -ltn 2>/dev/null | awk 'NR>1{print $4}' | grep -Eq "[:.]${port}\$"; then
        log "WARN: port $port still listening (expected to be free after stopping old app; could be another service)"
    fi
done

# 3) no running automation in source DB
if [ -f "${SRC_HOME}/.workbuddy/workbuddy.db" ]; then
    RUNNING="$( "$NODE_BIN" -e '
const {DatabaseSync}=require("node:sqlite");
try {
  const d=new DatabaseSync(process.argv[1],{readOnly:true});
  const r=d.prepare("select count(*) c from automation_runtime_state where running=1").get();
  console.log(r && r.c || 0); d.close();
} catch(e) { console.log("ERR:"+e.message); }
' "${SRC_HOME}/.workbuddy/workbuddy.db" 2>/dev/null | tail -n 1 )"
    log "automation_runtime_state running=1 count: ${RUNNING:-unknown}"
    case "${RUNNING:-}" in
        ERR:*) log "WARN: could not query runtime state (${RUNNING})" ;;
        0) ;;
        *) if [ "$ALLOW_RUNNING" != "1" ]; then
               die "仍有自动化任务在运行（running=${RUNNING}）。请等它结束后重试，或加 --allow-running-automation 强制继续。"
           fi ;;
    esac
else
    die "源数据库不存在：${SRC_HOME}/.workbuddy/workbuddy.db"
fi

# 3b) restored data root (DB still references it by absolute path): in-place
#     authorization after the old app is stopped; never copied into $D
restored_authorize

# 4) symlink preconditions (checked before the long copy)
LINK_PAIRS=(
    "${SRC_HOME}/.workbuddy|${D}/.workbuddy"
    "${SRC_HOME}/WorkBuddy|${D}/workspace/WorkBuddy"
    "${SRC_HOME}/.codebuddy|${D}/home/.codebuddy"
    "${SRC_HOME}/.config/WorkBuddy|${D}/home/.config/WorkBuddy"
)
if [ "$SKIP_SYMLINK" != "1" ]; then
    for pair in "${LINK_PAIRS[@]}"; do
        src="${pair%%|*}"; dst="${pair##*|}"
        [ -e "$src" ] || die "源路径不存在：$src"
        [ -L "$src" ] && die "源路径已经是符号链接：$src -> $(readlink "$src")（是否已迁移？）"
        [ -e "${src}.pre-migration" ] && die "${src}.pre-migration 已存在，拒绝覆盖（可能已迁移，请先确认或用 rollback-workbuddy.sh）"
        [ -d "$dst" ] || log "WARN: 目标目录 $dst 尚不存在，将创建"
    done
fi

# 4b) at-rest credential bootstrap material must be available BEFORE copying
#     (fail fast instead of ending with an unusable profile)
[ -s "$AT_REST_SRC" ] || die "缺少 at-rest 凭据材料：${AT_REST_SRC}（应包含 atRestSecretKey + atRestDeveloperPublicKey；可用 --at-rest <file> 指定，或从旧版的 probe-real.json 复制到该位置并 chmod 600）"
log "at-rest bootstrap material source: $AT_REST_SRC"

# 5) copy (rsync -aH; resumable)
mkdir -p "${D}/.workbuddy" "${D}/home/.config/WorkBuddy" "${D}/home/.codebuddy" "${D}/workspace/WorkBuddy" "${D}/etc"

sync_pair() {
    local src="$1" dst="$2" t0 t1
    local -a extra=()
    if [ "$dst" = "${D}/.workbuddy" ]; then
        # exclude the whole workspace/sessions subtree (anchored at src root)
        extra+=(--exclude="/${EXCLUDE_SESSIONS_REL}/")
        log "rsync: $src/ -> $dst/  [exclude: /${EXCLUDE_SESSIONS_REL}/]"
    else
        log "rsync: $src/ -> $dst/"
    fi
    t0=$(date +%s)
    if ! rsync -aH "${extra[@]}" "$src/" "$dst/" >>"$LOG_FILE" 2>&1; then
        die "rsync 失败：$src -> $dst（可修复后重跑本脚本续传）"
    fi
    t1=$(date +%s)
    log "rsync done in $((t1 - t0))s"
}

sync_pair "${SRC_HOME}/.workbuddy" "${D}/.workbuddy"
sync_pair "${SRC_HOME}/.config/WorkBuddy" "${D}/home/.config/WorkBuddy"
sync_pair "${SRC_HOME}/.codebuddy" "${D}/home/.codebuddy"
sync_pair "${SRC_HOME}/WorkBuddy" "${D}/workspace/WorkBuddy"

# 5b) small extra profile dir: CodeBuddyExtension (holds
#     $HOME/.local/share/CodeBuddyExtension/Data/Public/auth/workbuddy-desktop.info
#     and security/at-rest-failures-v1.json -> referenced by the runtime when
#     HOME is <data>/home)
EXT_SRC="${SRC_HOME}/.local/share/CodeBuddyExtension"
EXT_DST="${D}/home/.local/share/CodeBuddyExtension"
if [ -d "$EXT_SRC" ]; then
    mkdir -p "${D}/home/.local/share/CodeBuddyExtension"
    sync_pair "$EXT_SRC" "$EXT_DST"
else
    log "WARN: ${EXT_SRC} not found; skipping CodeBuddyExtension"
fi

# 5c) deploy at-rest bootstrap material (keep secret out of the fpk)
install -m 600 "$AT_REST_SRC" "${D}/etc/at-rest-logger.json" || die "安装 at-rest 材料失败"
log "installed ${D}/etc/at-rest-logger.json (mode 600; becomes workbuddy via chown)"

# 6) consistency checks
CHECK_FAIL=0
tree_count() {  # $1=dir  $2=1 -> skip <dir>/workspace/sessions
    if [ "${2:-0}" = "1" ]; then
        find "$1" -path "$1/${EXCLUDE_SESSIONS_REL}" -prune -o -type f -print 2>/dev/null | wc -l
    else
        find "$1" -type f 2>/dev/null | wc -l
    fi
}
tree_bytes() {  # $1=dir  $2=1 -> skip <dir>/workspace/sessions
    if [ "${2:-0}" = "1" ]; then
        find "$1" -path "$1/${EXCLUDE_SESSIONS_REL}" -prune -o -type f -printf '%s\n' 2>/dev/null | awk '{s+=$1} END{print s+0}'
    else
        du -sb "$1" 2>/dev/null | cut -f1
    fi
}
check_pair() {
    local src="$1" dst="$2" sf df sb db diffout excl=0
    local -a extra=()
    if [ "$dst" = "${D}/.workbuddy" ]; then
        excl=1
        extra+=(--exclude="/${EXCLUDE_SESSIONS_REL}/")
    fi
    sf=$(tree_count "$src" "$excl")
    df=$(tree_count "$dst" "$excl")
    sb=$(tree_bytes "$src" "$excl")
    db=$(tree_bytes "$dst" "$excl")
    diffout=$(rsync -aHn --checksum --itemize-changes "${extra[@]}" "$src/" "$dst/" 2>&1 | head -20)
    if [ -z "$diffout" ] && [ "$sf" = "$df" ]; then
        log "CHECK OK   $src  (files=$sf bytes=$sb excl_sessions=$excl)"
    else
        CHECK_FAIL=1
        log "CHECK DIFF $src -> $dst (files src=$sf dst=$df; bytes src=$sb dst=$db)"
        [ -n "$diffout" ] && printf '%s\n' "$diffout" | tee -a "$LOG_FILE"
    fi
}
check_pair "${SRC_HOME}/.workbuddy" "${D}/.workbuddy"
check_pair "${SRC_HOME}/.config/WorkBuddy" "${D}/home/.config/WorkBuddy"
check_pair "${SRC_HOME}/.codebuddy" "${D}/home/.codebuddy"
check_pair "${SRC_HOME}/WorkBuddy" "${D}/workspace/WorkBuddy"
if [ -d "$EXT_SRC" ]; then
    check_pair "$EXT_SRC" "$EXT_DST"
fi

[ "$CHECK_FAIL" = "0" ] || die "复制一致性校验未通过（见上方 DIFF）。请重跑本脚本续传；若仍不一致请停止并检查，不要切软链。"

# 6b) guard: the excluded snapshot subtree must NOT exist in the new profile
if [ -e "${D}/.workbuddy/${EXCLUDE_SESSIONS_REL}" ]; then
    die "校验失败：${D}/.workbuddy/${EXCLUDE_SESSIONS_REL} 存在（本不应复制；若旧版脚本曾复制过，请确认后仅清理该目录再重跑）"
fi
log "check: ${D}/.workbuddy/${EXCLUDE_SESSIONS_REL} absent (not migrated, by design)"

# 7) clean stale Electron lock files in destination only, DB integrity
rm -f "${D}/.workbuddy/app/SingletonLock" "${D}/.workbuddy/app/SingletonSocket" "${D}/.workbuddy/app/SingletonCookie"
INTEG="$( "$NODE_BIN" -e '
const {DatabaseSync}=require("node:sqlite");
const d=new DatabaseSync(process.argv[1]);
console.log(JSON.stringify(d.prepare("PRAGMA integrity_check").all()));
d.close();
' "${D}/.workbuddy/workbuddy.db" 2>/dev/null | tail -n 1 )"
log "PRAGMA integrity_check: ${INTEG:-<empty>}"
printf '%s' "$INTEG" | grep -q '"ok"' || die "SQLite integrity_check 未返回 ok：${INTEG}"

# 8) permissions: credentials 700, identifiers/token 600, .workbuddy stays 755
chmod 700 "${D}/.workbuddy/credentials" "${D}/.workbuddy/app/session" \
          "${D}/.workbuddy/app/users" "${D}/.workbuddy/app/connector-keys" 2>/dev/null || true
chmod 600 "${D}/.workbuddy/device-id" "${D}/.workbuddy/device-id.machine" \
          "${D}/.workbuddy/keyblob" "${D}/etc/token" "${D}/etc/at-rest-logger.json" 2>/dev/null || true
chmod 700 "${D}/browser-profile" 2>/dev/null || true

# 9) one-time recursive chown, timed
T0=$(date +%s)
if ! chown -R workbuddy:workbuddy "$D"; then
    die "chown -R workbuddy:workbuddy $D 失败"
fi
T1=$(date +%s)
log "chown -R workbuddy:workbuddy $D took $((T1 - T0))s (record this for the acceptance log)"
ls -ld "${D}/.workbuddy" "${D}/.workbuddy/credentials" "${D}/.workbuddy/app" "${D}/workspace/WorkBuddy" "${D}/etc/token" >>"$LOG_FILE" 2>&1 || true

# 10) transitional symlinks
if [ "$SKIP_SYMLINK" = "1" ]; then
    log "skip-symlink requested; legacy paths left untouched"
else
    for pair in "${LINK_PAIRS[@]}"; do
        src="${pair%%|*}"; dst="${pair##*|}"
        [ -e "$src" ] && [ ! -L "$src" ] || die "unexpected state for $src (missing or symlink)"
        mv "$src" "${src}.pre-migration" || die "mv failed: $src"
        ln -s "$dst" "$src" || die "ln failed: $src -> $dst"
        log "symlink: $src -> $dst (old moved to ${src}.pre-migration)"
    done
    if runuser -u workbuddy -- bash -c 'h="$1"; ls "$h/WorkBuddy" >/dev/null 2>&1 && ls "$h/.workbuddy/workbuddy.db" >/dev/null 2>&1 && touch "$h/WorkBuddy/.write-test" && rm "$h/WorkBuddy/.write-test" && echo WRITABLE_OK' _ "$SRC_HOME" >>"$LOG_FILE" 2>&1; then
        log "as-workbuddy readability/writability check: OK"
    else
        log "WARN: as-workbuddy write test failed — check permissions/traversal (see log). Do not start the app until fixed."
    fi
fi

log "=== migration done. log: $LOG_FILE ==="
cat <<'EOF'

Next steps:
  1) 启动新版并验收：
       bash /var/apps/workbuddy/cmd/main start
       bash /var/apps/workbuddy/cmd/main status-all
       curl -s http://127.0.0.1:28471/_wb/health
       curl -s http://127.0.0.1:9222/json/list | head -40
  2) 查看日志：/vol2/@appdata/workbuddy/info.log、logs/adapter.log、logs/browser.log
  3) 验收并稳定 48-72h 后，再执行 finalize-workbuddy-paths.sh 改写路径并撤软链
  4) restored 数据根已就地授权（chown -R workbuddy + 祖先目录穿越 ACL），状态记录在
     /var/log/workbuddy-migration/restored-auth-*.state；回滚时 rollback-workbuddy.sh
     会反向恢复属主与权限（默认模式 A/B/C 均执行）。
EOF
exit 0
