#!/bin/bash
#
# WorkBuddy 5.11.8 migration rollback.  Run as root:
#   sudo bash rollback-workbuddy.sh [--dry-run] [--no-start]
#   sudo bash rollback-workbuddy.sh --restore-rewrite-backup <backup-dir> [--dry-run]
#
# --migration:
#   delegate to scripts/migrate-workbuddy-engine.py --rollback (only for the
#   v2 generic migration state at <data>/migration/state.json); supports
#   --dry-run / --force-discard-writes / --force-forget-source and does not
#   require root when the current user can access the paths.
#
# Default mode restores the OLD desktop-streaming WorkBuddy profile:
#   * Case A (before the symlink switch): old paths are untouched -> just stop
#     the new app (if running) and start the old one.
#   * Case B (after symlinks, before path rewrite) and Case C (after path
#     rewrite / symlink removal, .pre-migration still present):
#       1) stop the new fpk service (cmd/main stop) and wait for 28471 to free
#       2) remove ONLY the 4 transitional symlinks (never real directories)
#       3) move <path>.pre-migration back to <path>
#       4) verify the 4 legacy directories are real dirs again
#       5) start the old WorkBuddy as the legacy user (WB_LEGACY_USER)
#   It never deletes .pre-migration or any real data directory; if anything
#   looks unexpected it stops before changing anything.
#   It ALSO reverses the in-place authorization of the restored data root done
#   by migrate-workbuddy-data.sh: chown -R <legacy-user>:Users
#   <restored-root>, removes the workbuddy
#   traversal ACL entries (u:workbuddy) on the ancestor chain (e.g. /vol2,
#   /vol2/@appdata, <backup-dir>), and restores chmod-fallback modes recorded
#   in restored-auth-*.state.  Idempotent; shown in --dry-run.
#
# --restore-rewrite-backup <dir>:  (keeps the NEW app)
#   stop new app -> copy workbuddy.db* + settings.json from <dir> back into
#   <data>/.workbuddy -> extract <dir>/json-files.tgz under / -> chown each
#   restored file (home JSON included) + <data>/.workbuddy to workbuddy:workbuddy
#   -> start the new app.  Used when a path rewrite must be undone.
#   NOTE: this mode keeps the new app, so it does NOT reverse the restored
#   root authorization (the new app still needs it).
#
set -u

D="${WB_DATA_DIR:-/vol2/@appdata/workbuddy}"
SRC_HOME="${WB_LEGACY_HOME:-/home/user}"
SRC_USER="${WB_LEGACY_USER:-$(basename "$SRC_HOME")}"
CMD_MAIN="${WB_CMD_MAIN:-/var/apps/workbuddy/cmd/main}"
LIVE_CMD="${SRC_HOME}/workbuddy/restart-workbuddy.sh"
LOG_DIR="${WB_ROLLBACK_LOG_DIR:-/var/log/workbuddy-migration}"
# Package user that owns the new data dir (override only for rehearsal runs).
SERVICE_USER="${WB_APP_USER:-workbuddy}"
# Restored data root that was authorized in place by migrate-workbuddy-data.sh
RESTORED_ROOT="${WB_RESTORED_ROOT:-/vol2/@appdata/workbuddy/backup/WorkBuddy-restored-2026-12-19}"
RESTORED_PARENT="${WB_RESTORED_PARENT:-/vol2/@appdata/workbuddy/backup}"
RESTORED_ORIG_OWNER="${WB_RESTORED_ORIG_OWNER:-${SRC_USER}:Users}"
TRAVERSAL_CHAIN=("/vol2" "/vol2/@appdata" "/vol2/@appdata/workbuddy" "$RESTORED_PARENT")
AUTH_STATE_DIR="${WB_AUTH_STATE_DIR:-/var/log/workbuddy-migration}"
TS="$(date +%Y%m%d-%H%M%S)"
LOG_FILE="${LOG_DIR}/rollback-${TS}.log"
PAIRS=(
    "${SRC_HOME}/.workbuddy|${D}/.workbuddy"
    "${SRC_HOME}/WorkBuddy|${D}/workspace/WorkBuddy"
    "${SRC_HOME}/.codebuddy|${D}/home/.codebuddy"
    "${SRC_HOME}/.config/WorkBuddy|${D}/home/.config/WorkBuddy"
)
DRY=0
NO_START=0
RESTORE_BACKUP=""
MIGRATION=0
ENGINE_ARGS=()

while [ $# -gt 0 ]; do
    case "$1" in
        --dry-run) DRY=1 ;;
        --no-start) NO_START=1 ;;
        --migration) MIGRATION=1 ;;
        --force-discard-writes|--force-forget-source|--yes) ENGINE_ARGS+=("$1") ;;
        --restore-rewrite-backup)
            shift; [ $# -gt 0 ] || { echo "--restore-rewrite-backup needs a directory" >&2; exit 2; }
            RESTORE_BACKUP="$1" ;;
        -h|--help) sed -n '2,40p' "$0"; exit 0 ;;
        *) echo "unknown argument: $1" >&2; exit 2 ;;
    esac
    shift
done

if [ "$MIGRATION" = "1" ]; then
    if [ -n "$RESTORE_BACKUP" ]; then
        echo "ERROR: --migration 不能与 --restore-rewrite-backup 同用" >&2
        exit 2
    fi
    SCRIPT_DIR="$(cd -- "$(dirname -- "$0")" && pwd)"
    ENGINE="${WB_MIGRATION_ENGINE:-$SCRIPT_DIR/migrate-workbuddy-engine.py}"
    PY="${WB_MIGRATION_PYTHON:-python3}"
    [ -f "$ENGINE" ] || { echo "ERROR: 找不到迁移引擎: $ENGINE" >&2; exit 1; }
    MIG_ARGS=(--rollback)
    if [ -n "${WB_DATA_DIR:-}" ]; then
        MIG_ARGS+=(--target-data "$WB_DATA_DIR")
    fi
    [ "$DRY" = "1" ] && MIG_ARGS+=(--dry-run)
    exec "$PY" "$ENGINE" "${MIG_ARGS[@]}" "${ENGINE_ARGS[@]}"
fi

if [ "$(id -u)" != "0" ]; then
    echo "ERROR: 必须以 root 运行（sudo bash $0）" >&2
    exit 1
fi
mkdir -p "$LOG_DIR"
: > "$LOG_FILE"
chmod 640 "$LOG_FILE" 2>/dev/null || true

log() { printf '%s %s\n' "$(date '+%F %T')" "$*" | tee -a "$LOG_FILE"; }
die() { log "ERROR: $*"; exit 1; }

port_28471_listening() {
    ss -ltn 2>/dev/null | awk 'NR>1{print $4}' | grep -Eq '[:.]28471$'
}

stop_new_app() {
    if [ -f "$CMD_MAIN" ]; then
        if [ "$DRY" = "1" ]; then
            log "[dry-run] bash $CMD_MAIN stop"
        else
            log "stopping new WorkBuddy: bash $CMD_MAIN stop"
            bash "$CMD_MAIN" stop >>"$LOG_FILE" 2>&1 || log "WARN: cmd/main stop returned non-zero"
            local i=0
            while port_28471_listening && [ "$i" -lt 20 ]; do
                sleep 1; i=$((i + 1))
            done
            if port_28471_listening; then
                die "28471 仍在监听，拒绝在服务运行时改动路径（请人工确认后重试）"
            fi
            log "new WorkBuddy stopped (28471 free)"
        fi
    else
        log "WARN: ${CMD_MAIN} not found; assuming new WorkBuddy is not installed/running"
        if port_28471_listening && [ "$DRY" != "1" ]; then
            die "28471 正在监听但找不到 ${CMD_MAIN}；请先手工停止占用 28471 的进程"
        fi
    fi
}

start_old_app() {
    if [ "$NO_START" = "1" ]; then
        log "--no-start requested; old WorkBuddy not started"
        return 0
    fi
    if [ ! -x "$LIVE_CMD" ]; then
        log "WARN: ${LIVE_CMD} not found or not executable; start old WorkBuddy manually"
        return 0
    fi
    if [ "$DRY" = "1" ]; then
        log "[dry-run] runuser -u $SRC_USER -- bash $LIVE_CMD start"
        return 0
    fi
    log "starting old WorkBuddy via $LIVE_CMD start"
    if runuser -u "$SRC_USER" -- bash "$LIVE_CMD" start >>"$LOG_FILE" 2>&1; then
        log "old WorkBuddy start command returned 0"
    else
        log "WARN: old WorkBuddy start command returned non-zero (see log); check 9222/34302/5908"
    fi
}

# ---------------------------------------------------------------------------
# Reverse the in-place authorization of the restored data root done by
# migrate-workbuddy-data.sh (chown -> <legacy-user>:Users, ACL removal, chmod
# fallback restore).  Idempotent; dry-run aware.
# ---------------------------------------------------------------------------
restore_restored_auth() {
    local cur t0 t1 dir state line rest d m curmode
    if [ ! -d "$RESTORED_ROOT" ]; then
        log "restored reverse-auth: $RESTORED_ROOT not found; skip"
        return 0
    fi
    cur="$(stat -c '%U:%G' "$RESTORED_ROOT" 2>/dev/null || echo '?')"
    if [ "$cur" = "$RESTORED_ORIG_OWNER" ]; then
        log "restored reverse-auth: owner already ${cur}; chown skipped"
    elif [ "$DRY" = "1" ]; then
        log "[dry-run] chown -R ${RESTORED_ORIG_OWNER} ${RESTORED_ROOT} (current owner ${cur})"
    else
        t0=$(date +%s)
        chown -R "$RESTORED_ORIG_OWNER" "$RESTORED_ROOT" || die "chown -R ${RESTORED_ORIG_OWNER} $RESTORED_ROOT 失败"
        t1=$(date +%s)
        log "chown -R ${RESTORED_ORIG_OWNER} ${RESTORED_ROOT} took $((t1 - t0))s (owner now $(stat -c '%U:%G' "$RESTORED_ROOT" 2>/dev/null))"
    fi

    # ACL entries: remove only the named-user entry for the package user
    for dir in "${TRAVERSAL_CHAIN[@]}"; do
        [ -d "$dir" ] || continue
        if command -v getfacl >/dev/null 2>&1 && getfacl -p "$dir" 2>/dev/null | grep -q "^user:${SERVICE_USER}:"; then
            if [ "$DRY" = "1" ]; then
                log "[dry-run] setfacl -x u:${SERVICE_USER} $dir"
            elif command -v setfacl >/dev/null 2>&1; then
                setfacl -x "u:${SERVICE_USER}" "$dir" || die "setfacl -x u:${SERVICE_USER} $dir 失败"
                log "removed ACL u:${SERVICE_USER} from $dir"
            else
                die "发现 $dir 有 u:${SERVICE_USER} ACL 但 setfacl 不可用；请手工移除"
            fi
        fi
    done

    # chmod fallback restoration (only where migrate recorded it and mode is still 711)
    state="${WB_RESTORED_AUTH_STATE:-}"
    if [ -z "$state" ]; then
        state="$(ls -t "${AUTH_STATE_DIR}"/restored-auth-*.state 2>/dev/null | head -n 1 || true)"
    fi
    if [ -n "$state" ] && [ -f "$state" ]; then
        while IFS= read -r line; do
            case "$line" in
                CHMOD_DIR=*)
                    rest="${line#CHMOD_DIR=}"
                    d="${rest% *}"; m="${rest##* }"
                    curmode="$(stat -c '%a' "$d" 2>/dev/null || true)"
                    if [ -z "$curmode" ]; then
                        log "WARN: chmod-fallback dir missing: $d (state ${state##*/})"
                    elif [ "$curmode" = "711" ]; then
                        if [ "$DRY" = "1" ]; then
                            log "[dry-run] chmod $m $d (was chmod 711 fallback; state ${state##*/})"
                        else
                            chmod "$m" "$d" || die "chmod $m $d 失败"
                            log "restored original mode $m on $d (from ${state##*/})"
                        fi
                    else
                        log "WARN: $d mode is $curmode, expected 711 (chmod fallback); left as-is (original $m recorded in ${state##*/})"
                    fi
                    ;;
            esac
        done < "$state"
    else
        log "WARN: no restored-auth-*.state found in ${AUTH_STATE_DIR}; chmod-fallback modes (if any) must be checked manually"
    fi
    if [ "$DRY" = "1" ]; then
        log "[dry-run] restored reverse-auth planned (nothing changed)"
    else
        log "restored reverse-auth done (owner $(stat -c '%U:%G' "$RESTORED_ROOT" 2>/dev/null))"
    fi
}

# ---------------------------------------------------------------------------
# Mode R: restore a path-rewrite backup, keep the NEW app
# ---------------------------------------------------------------------------
if [ -n "$RESTORE_BACKUP" ]; then
    B="$RESTORE_BACKUP"
    log "=== rollback-workbuddy.sh --restore-rewrite-backup $B ==="
    [ -d "$B" ] || die "备份目录不存在：$B"
    [ -s "${B}/workbuddy.db" ] || die "备份缺少 workbuddy.db：${B}/workbuddy.db"
    [ -d "${D}/.workbuddy" ] || die "缺少新数据目录：${D}/.workbuddy"
    stop_new_app
    if [ "$DRY" = "1" ]; then
        log "[dry-run] cp -a ${B}/workbuddy.db* ${D}/.workbuddy/ (current DB saved as .before-restore-${TS})"
        log "[dry-run] cp -a ${B}/settings.json ${D}/.workbuddy/ (if present)"
        [ -f "${B}/json-files.tgz" ] && log "[dry-run] tar xzf ${B}/json-files.tgz -C / && chown ${SERVICE_USER}:${SERVICE_USER} each extracted file"
        log "[dry-run] chown -R ${SERVICE_USER}:${SERVICE_USER} ${D}/.workbuddy && bash $CMD_MAIN start"
        log "dry-run complete; nothing changed"
        exit 0
    fi
    # keep the current DB as well (belt and braces)
    for f in "${D}/.workbuddy"/workbuddy.db*; do
        [ -e "$f" ] && cp -a "$f" "${f}.before-restore-${TS}" 2>/dev/null || true
    done
    copy_back() {
        local src="$1" dst="$2"
        if cp -a "$src" "$dst" 2>>"$LOG_FILE"; then return 0; fi
        # cp -a may fail on metadata-only errors (e.g. utimensat not permitted
        # on some mounts); fall back to a content copy and verify size.
        log "WARN: cp -a metadata failed for $src; retrying content copy"
        cp -f "$src" "$dst" 2>>"$LOG_FILE" || return 1
        [ "$(stat -c %s "$src")" = "$(stat -c %s "$dst")" ] || return 1
    }
    # Drop current WAL/SHM sidecars that are absent from the backup, so a
    # stale WAL can never be replayed against the restored main DB file.
    for sfx in -wal -shm -journal; do
        if [ ! -e "${B}/workbuddy.db${sfx}" ]; then
            rm -f "${D}/.workbuddy/workbuddy.db${sfx}" 2>/dev/null || true
        fi
    done
    for f in "${B}"/workbuddy.db*; do
        [ -e "$f" ] || continue
        copy_back "$f" "${D}/.workbuddy/$(basename "$f")" || die "复制 DB 备份失败：$f"
    done
    if [ -f "${B}/settings.json" ]; then
        copy_back "${B}/settings.json" "${D}/.workbuddy/settings.json" || die "复制 settings.json 备份失败"
    fi
    if [ -f "${B}/json-files.tgz" ]; then
        RESTORED_LIST="${B}/restored-files-${TS}.txt"
        tar tzf "${B}/json-files.tgz" > "$RESTORED_LIST" 2>>"$LOG_FILE" || die "读取 json-files.tgz 清单失败"
        # -m (--touch): do not restore mtimes; avoids metadata-only failures on
        # mounts that reject utimensat (content is what matters for restore).
        tar -xzmf "${B}/json-files.tgz" -C / >>"$LOG_FILE" 2>&1 || die "解包 json-files.tgz 失败"
        log "json-files.tgz extracted under /"
        # P1-5: extracted JSON files also live under /home/... (outside .workbuddy);
        # chown every restored file explicitly, not only ${D}/.workbuddy.
        RESTORED_CHOWN=0
        while IFS= read -r rel; do
            [ -n "$rel" ] || continue
            case "$rel" in
                /*) f="$rel" ;;
                *)  f="/$rel" ;;
            esac
            if [ -e "$f" ]; then
                chown "${SERVICE_USER}:${SERVICE_USER}" "$f" || die "chown 恢复文件失败：$f"
                RESTORED_CHOWN=$((RESTORED_CHOWN + 1))
            else
                log "WARN: restored file listed in tgz not found: $f"
            fi
        done < "$RESTORED_LIST"
        log "chown restored JSON files: ${RESTORED_CHOWN}"
    fi
    chown -R "${SERVICE_USER}:${SERVICE_USER}" "${D}/.workbuddy" || die "chown 恢复数据失败"
    log "restore from $B done; starting new WorkBuddy"
    bash "$CMD_MAIN" start >>"$LOG_FILE" 2>&1 || log "WARN: cmd/main start returned non-zero; check ${D}/info.log"
    log "=== restore-rewrite-backup done. log: $LOG_FILE ==="
    exit 0
fi

# ---------------------------------------------------------------------------
# Default mode: roll back to the OLD desktop-streaming WorkBuddy
# ---------------------------------------------------------------------------
log "=== rollback-workbuddy.sh start (data dir: $D, dry-run=$DRY) ==="

PLAN_ACTION=""
NEED_PATH_WORK=0
for pair in "${PAIRS[@]}"; do
    src="${pair%%|*}"; dst="${pair##*|}"; old="${src}.pre-migration"
    if [ -L "$src" ]; then
        link="$(readlink "$src")"
        if [ "$link" != "$dst" ]; then
            die "${src} 是符号链接但指向 ${link}（预期 ${dst}）；状态异常，请人工确认"
        fi
        [ -d "$old" ] && [ ! -L "$old" ] || die "${src} 是迁移软链，但缺少备份目录 ${old}；拒绝继续"
        log "PLAN restore : ${src} (symlink -> ${dst})  <=  ${old}"
        NEED_PATH_WORK=1
    elif [ -d "$src" ] && [ ! -L "$src" ]; then
        if [ -e "$old" ]; then
            die "${src} 已是普通目录，但 ${old} 也存在；状态异常，请人工确认后再动手"
        fi
        log "PLAN keep    : ${src} (real directory, looks like Case A / already restored)"
    else
        # src missing: may need to move .pre-migration back
        if [ -d "$old" ] && [ ! -L "$old" ]; then
            log "PLAN restore : ${src} (missing)  <=  ${old}"
            NEED_PATH_WORK=1
        else
            die "无法确定状态：${src} 不存在，且 ${old} 也不存在"
        fi
    fi
done

if [ "$NEED_PATH_WORK" = "1" ]; then
    PLAN_ACTION="B/C"
else
    PLAN_ACTION="A"
fi
log "detected rollback case: ${PLAN_ACTION}"

if [ "$DRY" = "1" ]; then
    log "[dry-run] bash $CMD_MAIN stop (if present)"
    if [ "$NEED_PATH_WORK" = "1" ]; then
        for pair in "${PAIRS[@]}"; do
            src="${pair%%|*}"; old="${src}.pre-migration"
            [ -L "$src" ] && log "[dry-run] rm symlink $src"
            [ -d "$old" ] && log "[dry-run] mv $old $src"
        done
    fi
    restore_restored_auth
    [ "$NO_START" = "1" ] || log "[dry-run] runuser -u $SRC_USER -- bash $LIVE_CMD start"
    log "dry-run complete; nothing changed"
    exit 0
fi

# 1) stop the new service first (never let both versions write)
stop_new_app

# 1b) reverse the in-place authorization of the restored data root
restore_restored_auth

# 2) remove transitional symlinks only (never touch real directories)
if [ "$NEED_PATH_WORK" = "1" ]; then
    for pair in "${PAIRS[@]}"; do
        src="${pair%%|*}"
        if [ -L "$src" ]; then
            rm "$src" || die "删除符号链接失败：$src"
            log "removed symlink $src"
        fi
    done
    # 3) move .pre-migration back
    for pair in "${PAIRS[@]}"; do
        src="${pair%%|*}"; old="${src}.pre-migration"
        if [ -d "$old" ] && [ ! -L "$old" ]; then
            if [ -e "$src" ] || [ -L "$src" ]; then
                die "无法恢复 ${src}：目标已存在（非软链），请人工确认"
            fi
            mv "$old" "$src" || die "mv 失败：$old -> $src"
            log "restored $old -> $src"
        fi
    done
fi

# 4) verify
FAIL=0
for pair in "${PAIRS[@]}"; do
    src="${pair%%|*}"
    if [ -d "$src" ] && [ ! -L "$src" ]; then
        log "VERIFY OK   $src"
    else
        FAIL=1
        log "VERIFY FAIL $src (missing or still a symlink)"
    fi
done
[ -f "${SRC_HOME}/.workbuddy/workbuddy.db" ] || { FAIL=1; log "VERIFY FAIL ${SRC_HOME}/.workbuddy/workbuddy.db missing"; }
[ "$FAIL" = "0" ] || die "旧版目录未全部恢复（见上）。未启动旧版。日志：$LOG_FILE"
log "legacy directories restored; old profile DB present"

# 5) start old app
start_old_app

cat <<EOF

=== rollback done (case ${PLAN_ACTION}) ===
log: ${LOG_FILE}

Notes:
  * The new app data in ${D} was NOT deleted; stop/keep it as you like.
  * Anything the new app wrote after the switch is NOT merged back into the old
    profile (two divergent copies is expected; do not run both at once).
  * .pre-migration directories were moved back (not deleted).
  * restored data root authorization reversed: owner ${RESTORED_ORIG_OWNER},
    workbuddy traversal ACLs removed, chmod fallback modes restored from
    restored-auth-*.state (see log above).
  * To undo the restart of the old app: runuser -u ${SRC_USER} -- bash ${LIVE_CMD} stop
EOF
exit 0
