#!/bin/bash
#
# Path finalize: after the new service has passed acceptance and run stable for
# 48-72h, rewrite legacy absolute paths inside WorkBuddy's structured fields
# (DB + JSON) to the new /vol2/@appdata/workbuddy locations, verify, restart,
# and then remove the transitional symlinks.
#
# Run as root:
#   bash finalize-workbuddy-paths.sh              # backup + rewrite + verify + start (symlinks kept)
#   bash finalize-workbuddy-paths.sh --remove-symlinks   # same, and remove the 4 symlinks at the very end
#   bash finalize-workbuddy-paths.sh --remove-symlinks-only  # only remove symlinks (service already verified)
#
# Before rewriting it ALWAYS makes a full copy of workbuddy.db* + settings.json
# and a tar of every JSON file that the rewriter may touch:
#   <backup-base>/workbuddy-pathrewrite-<timestamp>/  (WB_BACKUP_DIR; default /vol2/@appdata/workbuddy/backup)
#
set -u

D="${WB_DATA_DIR:-/vol2/@appdata/workbuddy}"
RES_ROOT="${WB_RES_ROOT:-/vol2/@appcenter/workbuddy/runtime}"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PY="${SCRIPT_DIR}/rewrite-workbuddy-paths.py"
CMD_MAIN="/var/apps/workbuddy/cmd/main"
NODE_BIN="/vol2/@appcenter/nodejs_v22/bin/node"
[ -x "$NODE_BIN" ] || NODE_BIN="/var/apps/nodejs_v22/target/bin/node"
BACKUP_BASE="${WB_BACKUP_DIR:-/vol2/@appdata/workbuddy/backup}"
TS="$(date +%Y%m%d-%H%M%S)"
LOG_FILE="${SCRIPT_DIR}/finalize-${TS}.log"
LEGACY_HOME="${WB_LEGACY_HOME:-/home/user}"
LINKS=(
    "${LEGACY_HOME}/.workbuddy|${D}/.workbuddy"
    "${LEGACY_HOME}/WorkBuddy|${D}/workspace/WorkBuddy"
    "${LEGACY_HOME}/.codebuddy|${D}/home/.codebuddy"
    "${LEGACY_HOME}/.config/WorkBuddy|${D}/home/.config/WorkBuddy"
)
REMOVE_LINKS=0
REMOVE_LINKS_ONLY=0
for arg in "$@"; do
    case "$arg" in
        --remove-symlinks) REMOVE_LINKS=1 ;;
        --remove-symlinks-only) REMOVE_LINKS=1; REMOVE_LINKS_ONLY=1 ;;
        -h|--help) sed -n '2,16p' "$0"; exit 0 ;;
        *) echo "unknown argument: $arg" >&2; exit 2 ;;
    esac
done

[ "$(id -u)" = "0" ] || { echo "ERROR: must run as root" >&2; exit 1; }
[ -f "$PY" ] || { echo "ERROR: missing $PY" >&2; exit 1; }
[ -x "$NODE_BIN" ] || { echo "ERROR: missing node v22: $NODE_BIN" >&2; exit 1; }
[ -d "$D/.workbuddy" ] || { echo "ERROR: missing $D/.workbuddy" >&2; exit 1; }

log() { printf '%s %s\n' "$(date '+%F %T')" "$*" | tee -a "$LOG_FILE"; }
die() { log "ERROR: $*"; exit 1; }
: > "$LOG_FILE"

table_counts() {
    "$NODE_BIN" -e '
const {DatabaseSync}=require("node:sqlite");
const d=new DatabaseSync(process.argv[1],{readOnly:true});
const out={};
for (const t of ["sessions","workspaces","automations","spaces","space_folders","automation_runs"]) {
  try { out[t]=d.prepare("select count(*) c from "+t).get().c; } catch(e) { out[t]="ERR:"+e.message; }
}
console.log(JSON.stringify(out)); d.close();
' "${D}/.workbuddy/workbuddy.db" 2>/dev/null | tail -n 1
}

db_integrity() {
    "$NODE_BIN" -e '
const {DatabaseSync}=require("node:sqlite");
const d=new DatabaseSync(process.argv[1]);
console.log(JSON.stringify(d.prepare("PRAGMA integrity_check").all())); d.close();
' "${D}/.workbuddy/workbuddy.db" 2>/dev/null | tail -n 1
}

wait_healthy() {
    local i=0 tok code health
    tok="$(cat "${D}/etc/token" 2>/dev/null)"
    while [ "$i" -lt 60 ]; do
        health="$(curl -s --max-time 2 http://127.0.0.1:28471/_wb/health 2>/dev/null || true)"
        case "$health" in
            *'"ready":true'*)
                code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 3 "http://127.0.0.1:28471/${tok}/" 2>/dev/null || true)"
                if [ "$code" = "200" ]; then
                    log "service healthy: /_wb/health=$health  /<token>/ HTTP $code"
                    return 0
                fi ;;
        esac
        sleep 1
        i=$((i + 1))
    done
    log "service NOT healthy within 60s: health=${health:-<none>}"
    return 1
}

remove_symlinks() {
    local pair p
    for pair in "${LINKS[@]}"; do
        p="${pair%%|*}"
        if [ -L "$p" ]; then
            rm "$p" && log "removed symlink $p"
        else
            log "SKIP (not a symlink): $p"
        fi
    done
}

if [ "$REMOVE_LINKS_ONLY" = "1" ]; then
    log "=== remove-symlinks-only ==="
    if ! wait_healthy; then
        die "service is not healthy; refusing to remove symlinks"
    fi
    remove_symlinks
    wait_healthy || die "service unhealthy after removing symlinks (restore: see rollback-workbuddy.sh)"
    log "done"
    exit 0
fi

log "=== finalize-workbuddy-paths.sh start (root=$D) ==="
[ -f "${D}/.workbuddy/workbuddy.db" ] || die "missing DB"
command -v python3 >/dev/null 2>&1 || die "python3 not found"

BEFORE_COUNTS="$(table_counts)"
log "counts before: $BEFORE_COUNTS"

# 1) stop the new service (stop_process also stops the headless browser)
if [ -f "$CMD_MAIN" ]; then
    bash "$CMD_MAIN" stop >>"$LOG_FILE" 2>&1 || true
fi
sleep 1
if ss -ltn 2>/dev/null | awk 'NR>1{print $4}' | grep -Eq '[:.]28471$'; then
    die "port 28471 still listening after stop; refusing to touch DB while in use"
fi

# 2) full backup: DB (+wal/shm) + settings.json + all JSON files to be rewritten
B="${BACKUP_BASE}/workbuddy-pathrewrite-${TS}"
mkdir -p "$B"
cp -a "${D}/.workbuddy"/workbuddy.db* "$B"/ 2>/dev/null || true
[ -f "${D}/.workbuddy/settings.json" ] && cp -a "${D}/.workbuddy/settings.json" "$B"/
python3 "$PY" --root "$D" --res-root "$RES_ROOT" --dry-run --list-files > "${B}/rewrite-files.txt" 2>>"$LOG_FILE" || die "dry-run --list-files failed"
if [ -s "${B}/rewrite-files.txt" ]; then
    tar czf "${B}/json-files.tgz" -T "${B}/rewrite-files.txt" 2>>"$LOG_FILE" || log "WARN: tar json-files.tgz failed (JSON backup incomplete)"
else
    log "no JSON files to rewrite (DB only)"
fi
( cd "$B" && sha256sum workbuddy.db* 2>/dev/null > SHA256SUMS ) || true
log "backup written to $B"

# 3) dry-run summary for the log, then apply
python3 "$PY" --root "$D" --res-root "$RES_ROOT" --dry-run >>"$LOG_FILE" 2>&1 || die "dry-run failed"
CHANGED_LIST="${B}/changed-files.txt"
if ! python3 "$PY" --root "$D" --res-root "$RES_ROOT" --apply --changed-list "$CHANGED_LIST" >>"$LOG_FILE" 2>&1; then
    die "rewrite failed; DB rolled back by the script. Backup: $B"
fi
log "rewrite applied"

# 3b) P0-2: os.replace() and SQLite sidecars may leave root-owned files behind.
#     Explicitly chown everything the rewrite touched to the service user.
WB_USER="workbuddy"
WB_GROUP="workbuddy"
DB_DIR="${D}/.workbuddy"
for f in "${DB_DIR}/workbuddy.db" "${DB_DIR}/workbuddy.db-wal" "${DB_DIR}/workbuddy.db-shm" "${DB_DIR}/workbuddy.db-journal" "${DB_DIR}/settings.json"; do
    if [ -e "$f" ]; then
        chown "$WB_USER:$WB_GROUP" "$f" || die "chown $WB_USER:$WB_GROUP failed on $f"
    fi
done
CHOWN_LISTED=0
if [ -s "$CHANGED_LIST" ]; then
    while IFS= read -r f; do
        [ -n "$f" ] || continue
        if [ -e "$f" ]; then
            chown "$WB_USER:$WB_GROUP" "$f" || die "chown $WB_USER:$WB_GROUP failed on $f"
            CHOWN_LISTED=$((CHOWN_LISTED + 1))
        fi
        if [ -e "${f}.bak-pathrewrite" ]; then
            chown "$WB_USER:$WB_GROUP" "${f}.bak-pathrewrite" || true
        fi
    done < "$CHANGED_LIST"
fi
log "chown ${WB_USER}:${WB_GROUP}: db + sidecars + ${CHOWN_LISTED} changed JSON/registry files"

# 3c) P0-2: prove the service user can still write its own data dir + DB
write_test_workbuddy() {
    runuser -u "$WB_USER" -- bash -c '
set -e
d="$1"
test -r "$d/.workbuddy/workbuddy.db"
test -w "$d/.workbuddy/workbuddy.db"
test -w "$d/.workbuddy"
t="$d/.workbuddy/.finalize-write-test.$$"
: > "$t"
rm -f "$t"
' _ "$D" 2>>"$LOG_FILE"
}
if ! write_test_workbuddy; then
    die "$WB_USER cannot write ${D}/.workbuddy or workbuddy.db after rewrite (owner regression?); restore from $B with: bash ${SCRIPT_DIR}/rollback-workbuddy.sh --restore-rewrite-backup $B"
fi
log "write test as ${WB_USER}: OK"

# 4) verify
INTEG="$(db_integrity)"
log "PRAGMA integrity_check: ${INTEG:-<empty>}"
printf '%s' "$INTEG" | grep -q '"ok"' || die "integrity_check failed. Restore from $B (rollback-workbuddy.sh --restore-rewrite-backup $B)"
AFTER_COUNTS="$(table_counts)"
log "counts after:  $AFTER_COUNTS"
[ "$BEFORE_COUNTS" = "$AFTER_COUNTS" ] || die "table row counts changed! before=$BEFORE_COUNTS after=$AFTER_COUNTS (restore from $B)"
if ! python3 "$PY" --root "$D" --res-root "$RES_ROOT" --check >>"$LOG_FILE" 2>&1; then
    die "rewrite --check reports remaining legacy path residue or invalid JSON content (see $LOG_FILE). Restore from $B"
fi
log "rewrite --check: OK (no legacy path residue in structured fields)"

# 5) restart & health
bash "$CMD_MAIN" start >>"$LOG_FILE" 2>&1 || die "cmd/main start failed after rewrite (see ${D}/info.log)"
wait_healthy || die "service did not become healthy after rewrite (restore from $B if needed)"
log "service restarted: $(bash "$CMD_MAIN" status-all 2>&1 | tr '\n' '; ')"

# 6) optional: remove symlinks after successful verification
if [ "$REMOVE_LINKS" = "1" ]; then
    log "removing transitional symlinks"
    remove_symlinks
    wait_healthy || die "service unhealthy after removing symlinks"
fi

cat <<EOF
=== finalize done ===
backup: $B
log   : $LOG_FILE
counts: $AFTER_COUNTS

Manual spot checks still recommended:
  * open 3 historical sessions (normal / automation / restored path) in the UI;
  * send a new message in a workspace and confirm cwd is the new path;
  * monitor dry-run OK: WB_CDP_URL=http://127.0.0.1:9222 node <workbuddy-monitor>/monitor.mjs --dry-run
  * if symlinks are already removed: bash $0 --remove-symlinks-only (safe to re-run, or use the UI)
EOF
exit 0
