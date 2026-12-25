#!/bin/bash
#
# P1-4 rehearsal: exercise rewrite-workbuddy-paths.py and the rollback
# --restore-rewrite-backup flow on a SCRATCH COPY of the real profile.
# The real profile (<WB_LEGACY_HOME>/.workbuddy) and its DB are only READ
# (DB is snapshotted through SQLite's online backup API with a read-only URI).
#
# Usage:
#   bash rehearse-rewrite-db.sh [scratch-dir]
# Default scratch: ${TMPDIR:-/tmp}/db-rehearsal-<timestamp>
#
# Steps:
#   1) snapshot real workbuddy.db (sqlite backup API, read-only) + copy the
#      whitelisted JSON files + plugin registries into <scratch>/root
#   2) --check (expect residue) / --dry-run / backup (like finalize) / --apply
#   3) verify: row counts, integrity, content validation, every changed value,
#      ownership/mode preserved, --check == 0, write test
#   4) run rollback-workbuddy.sh --restore-rewrite-backup against the scratch
#      backup and verify every file is byte-identical to the pre-apply state
#      (when not root, root-only id/chown calls are shimmed and logged)
#
set -u

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PY="${SCRIPT_DIR}/rewrite-workbuddy-paths.py"
SRC_HOME="${WB_SRC_HOME:-${WB_LEGACY_HOME:-/home/user}}"
export WB_LEGACY_HOME="$SRC_HOME"
RES_ROOT="${WB_RES_ROOT:-/vol2/@appcenter/workbuddy/runtime}"
# restored data root: stays in place, referenced by absolute paths, NOT in the
# rewrite mapping -> rehearsal asserts these references survive untouched
RESTORED_PREFIX="${WB_RESTORED_PREFIX:-/vol2/@appdata/workbuddy/backup/WorkBuddy-restored-2026-12-19}"
TS="$(date +%Y%m%d-%H%M%S)"
SCRATCH="${1:-${TMPDIR:-/tmp}/db-rehearsal-${TS}}"

if [ -e "$SCRATCH" ]; then
    echo "ERROR: scratch dir already exists: $SCRATCH (choose a new path)" >&2
    exit 2
fi
mkdir -p "$SCRATCH" || exit 1
ROOT="$SCRATCH/root"
B="$SCRATCH/backup"
LOG="$SCRATCH/rehearsal.log"
: > "$LOG"

say() { printf '%s\n' "$*" | tee -a "$LOG"; }
section() { say ""; say "==================== $* ===================="; }

say "scratch: $SCRATCH"
say "source : $SRC_HOME/.workbuddy (read-only)"
say "resroot: $RES_ROOT"
say "runner : $(id -un) (uid $(id -u))"

section "1) prepare scratch copy (DB snapshot + whitelisted JSON + registries)"
WB_RES_ROOT="$RES_ROOT" python3 - "$SCRATCH" "$SRC_HOME" "$PY" <<'PYEOF' | tee -a "$LOG"
import os, sys, sqlite3, json, hashlib, importlib.util, shutil, time
scratch, src_home, py_path = sys.argv[1:4]
spec = importlib.util.spec_from_file_location("rw", py_path)
rw = importlib.util.module_from_spec(spec); spec.loader.exec_module(rw)
root = os.path.join(scratch, "root")
mapping = rw.build_map(root, os.environ.get("WB_RES_ROOT", "/vol2/@appcenter/workbuddy/runtime"))

def sha(s):
    if isinstance(s, str): s = s.encode("utf-8", "surrogatepass")
    return hashlib.sha256(s).hexdigest()

# --- DB snapshot via SQLite online backup API (read-only source) ---
src_db = os.path.join(src_home, ".workbuddy", "workbuddy.db")
dst_db = os.path.join(root, ".workbuddy", "workbuddy.db")
os.makedirs(os.path.dirname(dst_db), exist_ok=True)
t0 = time.time()
src = sqlite3.connect("file:%s?mode=ro" % src_db, uri=True, timeout=10)
dst = sqlite3.connect(dst_db)
src.backup(dst)
dst.commit()
src.close()
qc = dst.execute("PRAGMA quick_check").fetchone()
dst.close()
print("db snapshot: %.2f MB in %.2fs quick_check=%s" % (os.path.getsize(dst_db)/1048576, time.time()-t0, qc[0]))

# --- copy whitelisted JSON files (same filter as iter_json_files) ---
copied = []
for rel_base, dest_sub in [(".workbuddy", ".workbuddy"),
                           (".config/WorkBuddy", "home/.config/WorkBuddy"),
                           (".codebuddy", "home/.codebuddy")]:
    base = os.path.join(src_home, rel_base)
    if not os.path.isdir(base):
        continue
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = [d for d in dirnames if d not in rw.SKIP_JSON_DIRS
                       and not os.path.islink(os.path.join(dirpath, d))]
        for name in filenames:
            if not name.endswith(".json"):
                continue
            p = os.path.join(dirpath, name)
            try:
                st = os.stat(p)
                if (not os.path.isfile(p) or os.path.islink(p)
                        or st.st_size > rw.JSON_MAX_BYTES or st.st_size == 0):
                    continue
            except OSError:
                continue
            rel = os.path.relpath(p, base)
            dstp = os.path.join(root, dest_sub, rel)
            os.makedirs(os.path.dirname(dstp), exist_ok=True)
            shutil.copy2(p, dstp)
            copied.append(dstp)

for rel, kind in rw.PLUGIN_REGISTRY_FILES:
    p = os.path.join(src_home, ".workbuddy", rel)
    if os.path.isfile(p):
        dstp = os.path.join(root, ".workbuddy", rel)
        os.makedirs(os.path.dirname(dstp), exist_ok=True)
        shutil.copy2(p, dstp)
        copied.append(dstp)
print("copied files: %d JSON/registry files (%.2f MB)" % (
    len(copied), sum(os.path.getsize(p) for p in copied)/1048576))

# --- record pre-apply state ---
before = {"counts": {}, "plan_rows": {}, "files": {}}
conn = sqlite3.connect("file:%s?mode=ro" % dst_db, uri=True)
tables = [r[0] for r in conn.execute(
    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
for t in tables:
    try:
        before["counts"][t] = conn.execute("SELECT count(*) FROM %s" % t).fetchone()[0]
    except Exception as exc:
        before["counts"][t] = "ERR:%s" % exc

plan = [
    ("sessions", "cwd", "str"),
    ("workspaces", "path", "str"),
    ("spaces", "primary_folder_path", "str"),
    ("spaces", "create_folder_path", "str"),
    ("space_folders", "path", "str"),
    ("automations", "cwds", "json_arr"),
    ("automation_runs", "source_cwd", "str"),
    ("automation_runs", "runs_json", "json_cwd"),
]
samples = {}
for table, col, kind in plan:
    key = table + "." + col
    if table not in tables or col not in rw.db_columns(conn, table):
        continue
    rows = []
    for rowid, raw in conn.execute(
            "SELECT rowid, %s FROM %s WHERE %s IS NOT NULL" % (col, table, col)):
        new, ch = raw, False
        if isinstance(raw, str):
            if kind == "str":
                new, ch = rw.rewrite_str(raw, mapping)
            elif kind == "json_arr":
                try:
                    arr = json.loads(raw)
                    if isinstance(arr, list):
                        out = []
                        n = 0
                        for item in arr:
                            nv, c = rw.rewrite_str(item, mapping) if isinstance(item, str) else (item, False)
                            out.append(nv); n += int(c)
                        if n:
                            new = json.dumps(out, ensure_ascii=False, separators=(",", ":"))
                            ch = True
                except Exception:
                    pass
            elif kind == "json_cwd":
                txt, n, ok = rw.rewrite_json_text(raw, mapping)
                if ok and n:
                    new, ch = txt, True
        rows.append({"rowid": rowid, "old_len": len(raw), "old_sha": sha(raw),
                     "new_len": len(new), "change": bool(ch)})
        if ch and key not in samples:
            samples[key] = {"rowid": rowid,
                            "old": (raw[:140] + "...") if len(raw) > 140 else raw,
                            "new": (new[:140] + "...") if len(new) > 140 else new,
                            "old_len": len(raw), "new_len": len(new)}
    before["plan_rows"][key] = rows
conn.close()
before["samples"] = samples
# --- restored data-root references (absolute paths; not in rewrite mapping) ---
RESTORED_PREFIX = os.environ.get("WB_RESTORED_PREFIX", "/vol2/@appdata/workbuddy/backup/WorkBuddy-restored-2026-12-19")
before["restored"] = {"prefix": RESTORED_PREFIX, "counts": {}, "rows": {}}
conn = sqlite3.connect("file:%s?mode=ro" % dst_db, uri=True)
for table, col in [
    ("sessions", "cwd"), ("workspaces", "path"),
    ("spaces", "primary_folder_path"), ("spaces", "create_folder_path"),
    ("space_folders", "path"), ("automations", "cwds"),
    ("automations", "prompt"), ("automation_runs", "source_cwd"),
    ("automation_runs", "runs_json"),
]:
    key = table + "." + col
    if table not in tables or col not in rw.db_columns(conn, table):
        continue
    rows = {}
    for rowid, raw in conn.execute(
            "SELECT rowid, %s FROM %s WHERE %s IS NOT NULL AND instr(%s, ?) > 0"
            % (col, table, col, col), (RESTORED_PREFIX,)):
        if isinstance(raw, str):
            rows[str(rowid)] = {"count": raw.count(RESTORED_PREFIX), "sha": sha(raw)}
    before["restored"]["counts"][key] = len(rows)
    before["restored"]["rows"][key] = rows
conn.close()
smp = RESTORED_PREFIX + "/C-Users-legacyuser-WorkBuddy/automation-2026-08-07-15-38-03"
_, nmap, _ = rw.rewrite_json_text(json.dumps({"cwd": smp}), mapping)
print("mapping check: sample restored path rewrite hits=%d (expect 0)" % nmap)
if nmap:
    sys.exit("FAIL: restored path would be rewritten by mapping")
print("restored-prefix references in DB (must stay untouched):")
for k, v in before["restored"]["counts"].items():
    print("  %-34s rows=%d" % (k, v))
for p in copied:
    st = os.stat(p)
    with open(p, "rb") as fh:
        before["files"][p] = {"sha": hashlib.sha256(fh.read()).hexdigest(),
                              "size": st.st_size, "uid": st.st_uid,
                              "gid": st.st_gid, "mode": st.st_mode & 0o777}
with open(os.path.join(scratch, "before.json"), "w", encoding="utf-8") as fh:
    json.dump(before, fh, ensure_ascii=False)
print("before.json saved: tables=%d plan_columns=%d files=%d" % (
    len(before["counts"]), len(before["plan_rows"]), len(before["files"])))
for k, v in before["plan_rows"].items():
    print("  planned change %-34s rows=%-5d would_change=%d" % (
        k, len(v), sum(1 for r in v if r["change"])))
PYEOF

section "2) --check BEFORE (expect residue, exit 2)"
python3 "$PY" --root "$ROOT" --res-root "$RES_ROOT" --check 2>&1 | tee -a "$LOG"
rc=${PIPESTATUS[0]}
say "exit=$rc (expect 2)"
[ "$rc" = "2" ] || { say "FAIL: expected residue before rewrite"; exit 1; }

section "3) --dry-run"
python3 "$PY" --root "$ROOT" --res-root "$RES_ROOT" --dry-run 2>&1 | tee -a "$LOG"
[ "${PIPESTATUS[0]}" = "0" ] || { say "FAIL: dry-run failed"; exit 1; }

section "4) backup (same shape as finalize-workbuddy-paths.sh)"
mkdir -p "$B"
cp -a "$ROOT/.workbuddy"/workbuddy.db* "$B"/ 2>/dev/null || true
[ -f "$ROOT/.workbuddy/settings.json" ] && cp -a "$ROOT/.workbuddy/settings.json" "$B"/
python3 "$PY" --root "$ROOT" --res-root "$RES_ROOT" --dry-run --list-files > "$B/rewrite-files.txt" 2>>"$LOG"
say "rewrite-files.txt:"; sed 's/^/  /' "$B/rewrite-files.txt" | tee -a "$LOG"
tar czf "$B/json-files.tgz" -T "$B/rewrite-files.txt" 2>>"$LOG" || { say "FAIL: tar backup"; exit 1; }
( cd "$B" && sha256sum workbuddy.db* > SHA256SUMS )
say "backup dir: $B ($(du -sh "$B" | awk '{print $1}'))"

section "5) --apply"
python3 "$PY" --root "$ROOT" --res-root "$RES_ROOT" --apply --changed-list "$B/changed-files.txt" 2>&1 | tee -a "$LOG"
[ "${PIPESTATUS[0]}" = "0" ] || { say "FAIL: apply failed"; exit 1; }
say "changed-files.txt:"; sed 's/^/  /' "$B/changed-files.txt" | tee -a "$LOG"

section "6) verify DB + JSON content after apply"
WB_RES_ROOT="$RES_ROOT" python3 - "$SCRATCH" "$PY" <<'PYEOF' | tee -a "$LOG"
import os, sys, sqlite3, json, hashlib, importlib.util
scratch, py_path = sys.argv[1:3]
spec = importlib.util.spec_from_file_location("rw", py_path)
rw = importlib.util.module_from_spec(spec); spec.loader.exec_module(rw)
root = os.path.join(scratch, "root")
db = os.path.join(root, ".workbuddy", "workbuddy.db")
mapping = rw.build_map(root, os.environ.get("WB_RES_ROOT", "/vol2/@appcenter/workbuddy/runtime"))
before = json.load(open(os.path.join(scratch, "before.json"), encoding="utf-8"))
fails = []
def sha(s):
    if isinstance(s, str): s = s.encode("utf-8", "surrogatepass")
    return hashlib.sha256(s).hexdigest()

conn = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
qc = conn.execute("PRAGMA quick_check").fetchone()[0]
print("PRAGMA quick_check:", qc)
if qc != "ok": fails.append("quick_check=%s" % qc)
counts_after = {}
for t in before["counts"]:
    try: counts_after[t] = conn.execute("SELECT count(*) FROM %s" % t).fetchone()[0]
    except Exception as exc: counts_after[t] = "ERR:%s" % exc
if counts_after != before["counts"]:
    fails.append("table counts changed")
print("table counts: before=%d tables, all unchanged=%s" % (len(before["counts"]), counts_after == before["counts"]))
for t in sorted(before["counts"]):
    print("  %-22s %d" % (t, before["counts"][t]))

changed_rows = 0
for key, rows in before["plan_rows"].items():
    table, col = key.split(".")
    cur = dict(conn.execute("SELECT rowid, %s FROM %s WHERE %s IS NOT NULL" % (col, table, col)).fetchall())
    ch = 0
    for r in rows:
        v = cur.get(r["rowid"])
        if v is None:
            fails.append("%s rowid=%s missing after apply" % (key, r["rowid"])); continue
        if not r["change"]:
            if sha(v) != r["old_sha"]:
                fails.append("%s rowid=%s unexpectedly changed" % (key, r["rowid"]))
            continue
        ch += 1
        if sha(v) == r["old_sha"]:
            fails.append("%s rowid=%s unchanged but expected change" % (key, r["rowid"]))
        if len(v) != r["new_len"]:
            fails.append("%s rowid=%s length %d != expected %d" % (key, r["rowid"], len(v), r["new_len"]))
        if key.endswith(".runs_json"):
            try:
                json.loads(v)
            except Exception as exc:
                fails.append("%s rowid=%s unparsable: %s" % (key, r["rowid"], exc))
            if len(v) < r["old_len"]:
                fails.append("%s rowid=%s SHRANK %d -> %d" % (key, r["rowid"], r["old_len"], len(v)))
            _, n, ok = rw.rewrite_json_text(v, mapping)
            if n:
                fails.append("%s rowid=%s still has %d residue hit(s)" % (key, r["rowid"], n))
        elif key.endswith(".cwds"):
            try:
                arr = json.loads(v)
                if not isinstance(arr, list): fails.append("%s rowid=%s not list" % (key, r["rowid"]))
            except Exception as exc:
                fails.append("%s rowid=%s unparsable: %s" % (key, r["rowid"], exc))
            _, n, ok = rw.rewrite_json_text(v, mapping)
            if n: fails.append("%s rowid=%s still has residue" % (key, r["rowid"]))
        else:
            _, n = rw.rewrite_str(v, mapping)
            if n: fails.append("%s rowid=%s still matches old prefix: %s" % (key, r["rowid"], v[:120]))
    changed_rows += ch
    print("  verified %-34s rows=%-5d changed=%-5d" % (key, len(rows), ch))
print("changed DB rows:", changed_rows)

# restored data-root references: untouched absolute paths (not in mapping)
RESTORED_PREFIX = before.get("restored", {}).get("prefix", "")
restored_ok = True
for key, rows in before.get("restored", {}).get("rows", {}).items():
    table, col = key.split(".")
    cur = dict(conn.execute("SELECT rowid, %s FROM %s WHERE %s IS NOT NULL" % (col, table, col)).fetchall())
    bad = 0
    for rid_s, meta in rows.items():
        v = cur.get(int(rid_s))
        if not isinstance(v, str) or v.count(RESTORED_PREFIX) != meta["count"]:
            bad += 1
        elif before["plan_rows"].get(key) is None and sha(v) != meta["sha"]:
            bad += 1
    print("  restored-ref rows %-32s total=%-4d bad=%d" % (key, len(rows), bad))
    if bad:
        restored_ok = False
        fails.append("%s: %d restored-ref rows altered/missing" % (key, bad))
print("restored data-root refs preserved (absolute paths kept, not rewritten): %s" % restored_ok)
if not before.get("restored", {}).get("counts", {}):
    fails.append("no restored-prefix references found in DB snapshot (unexpected)")

vc = rw.validate_db_content(db)
print("validate_db_content: ok=%s runs_json=%d cwds=%d %s" % (
    vc["ok"], vc["runs_json_rows"], vc["cwds_rows"], vc["issues"][:2]))
if not vc["ok"]: fails.append("validate_db_content failed")
conn.close()

# JSON files / registries
changed_files = []
for p, meta in before["files"].items():
    st = os.stat(p)
    data = open(p, "rb").read()
    if hashlib.sha256(data).hexdigest() == meta["sha"]:
        continue
    changed_files.append(p)
    try:
        text = data.decode("utf-8"); json.loads(text)
    except Exception as exc:
        fails.append("%s unparsable after rewrite: %s" % (p, exc)); continue
    rel = os.path.relpath(p, root)
    if rel.endswith("known_marketplaces.json") or rel.endswith("installed_plugins.json"):
        pass  # verified via --check below
    else:
        _, n, ok = rw.rewrite_json_text(text, mapping)
        if n: fails.append("%s still has %d residue hit(s)" % (p, n))
    if (st.st_uid, st.st_gid, st.st_mode & 0o777) != (meta["uid"], meta["gid"], meta["mode"]):
        fails.append("%s owner/mode changed: %s -> %s" % (p, (meta["uid"], meta["gid"], oct(meta["mode"])), (st.st_uid, st.st_gid, oct(st.st_mode & 0o777))))
print("changed JSON/registry files: %d" % len(changed_files))
for p in changed_files:
    print("  ", os.path.relpath(p, root))
print("ownership/mode preserved for all %d files: %s" % (
    len(before["files"]),
    all((os.stat(p).st_uid, os.stat(p).st_gid, os.stat(p).st_mode & 0o777) == (m["uid"], m["gid"], m["mode"]) for p, m in before["files"].items())))

# samples of changed values
print("changed value samples (first row per column):")
for key, s in before.get("samples", {}).items():
    print("  [%s rowid=%s len %d->%d]" % (key, s["rowid"], s["old_len"], s["new_len"]))
    print("    old: %s" % s["old"].replace("\n", " "))
    print("    new: %s" % s["new"].replace("\n", " "))

# write test as current user
probe = os.path.join(root, ".workbuddy", ".rehearsal-write-test")
try:
    open(probe, "w").write("x"); os.remove(probe); wok = True
except Exception:
    wok = False
print("write test (.workbuddy dir): %s; db writable bit: %s" % (wok, os.access(db, os.W_OK)))
if not wok: fails.append("write test failed")

if fails:
    print("VERIFY_FAIL:")
    for f in fails[:30]: print("  -", f)
    sys.exit(1)
print("VERIFY_OK: DB rows=%d verified, runs_json all parseable and >= old length, "
      "counts unchanged, %d files rewritten, %d changed rows" % (changed_rows, len(changed_files), changed_rows))
PYEOF
[ "${PIPESTATUS[0]}" = "0" ] || { say "FAIL: verification failed"; exit 1; }

section "7) --check AFTER (expect 0 residue, exit 0)"
python3 "$PY" --root "$ROOT" --res-root "$RES_ROOT" --check 2>&1 | tee -a "$LOG"
rc=${PIPESTATUS[0]}
say "exit=$rc (expect 0)"
[ "$rc" = "0" ] || { say "FAIL: residue remains after apply"; exit 1; }

section "8) rollback --restore-rewrite-backup rehearsal"
FAKEBIN="$SCRATCH/fakebin"; mkdir -p "$FAKEBIN" "$SCRATCH/rollback-logs"
if [ "$(id -u)" != "0" ] || ! getent passwd workbuddy >/dev/null 2>&1; then
    say "(non-root or no workbuddy user: shimming id -u and chown; chown calls are logged)"
    cat > "$FAKEBIN/id" <<'SH'
#!/bin/bash
if [ "${1:-}" = "-u" ]; then echo 0; exit 0; fi
exec /usr/bin/id "$@"
SH
    cat > "$FAKEBIN/chown" <<SH
#!/bin/bash
echo "chown \$*" >> "$FAKEBIN/chown.log"
exit 0
SH
    chmod +x "$FAKEBIN/id" "$FAKEBIN/chown"
    PATH="$FAKEBIN:$PATH" \
    WB_DATA_DIR="$ROOT" WB_CMD_MAIN="$SCRATCH/no-such-cmd-main" \
    WB_ROLLBACK_LOG_DIR="$SCRATCH/rollback-logs" \
    bash "${SCRIPT_DIR}/rollback-workbuddy.sh" --restore-rewrite-backup "$B" 2>&1 | tee -a "$LOG"
    rc=${PIPESTATUS[0]}
else
    WB_DATA_DIR="$ROOT" WB_CMD_MAIN="$SCRATCH/no-such-cmd-main" \
    WB_ROLLBACK_LOG_DIR="$SCRATCH/rollback-logs" \
    bash "${SCRIPT_DIR}/rollback-workbuddy.sh" --restore-rewrite-backup "$B" 2>&1 | tee -a "$LOG"
    rc=${PIPESTATUS[0]}
fi
say "rollback exit=$rc"
[ "$rc" = "0" ] || { say "FAIL: rollback script failed"; exit 1; }

section "9) verify restored state == pre-apply state"
python3 - "$SCRATCH" <<'PYEOF' | tee -a "$LOG"
import os, sys, json, hashlib, subprocess, tarfile, sqlite3
scratch = sys.argv[1]
before = json.load(open(os.path.join(scratch, "before.json"), encoding="utf-8"))
fails = []
# DB byte-equal to backup
b = os.path.join(scratch, "backup")
h = lambda p: hashlib.sha256(open(p, "rb").read()).hexdigest()
if h(os.path.join(b, "workbuddy.db")) != h(os.path.join(scratch, "root/.workbuddy/workbuddy.db")):
    fails.append("restored workbuddy.db differs from backup snapshot")
else:
    print("workbuddy.db restored == backup snapshot (sha256 %s...)" % h(os.path.join(b, "workbuddy.db"))[:16])
# every file byte-equal to before
bad = 0
for p, meta in before["files"].items():
    if not os.path.exists(p) or h(p) != meta["sha"]:
        bad += 1
        if bad <= 5: fails.append("file not restored byte-identical: %s" % p)
print("restored files byte-identical: %d / %d" % (len(before["files"]) - bad, len(before["files"])))
# DB counts equal before
conn = sqlite3.connect("file:%s?mode=ro" % os.path.join(scratch, "root/.workbuddy/workbuddy.db"), uri=True)
okc = all(conn.execute("SELECT count(*) FROM %s" % t).fetchone()[0] == c
          for t, c in before["counts"].items() if isinstance(c, int))
conn.close()
print("restored DB table counts match before:", okc)
if not okc: fails.append("restored DB counts differ")
# chown log (fake chown) or real chown: verify every tgz entry was chowned when shimmed
chlog = os.path.join(scratch, "fakebin", "chown.log")
if os.path.exists(chlog):
    log = open(chlog, encoding="utf-8").read()
    with tarfile.open(os.path.join(b, "json-files.tgz")) as tf:
        members = [m.name for m in tf.getmembers() if m.isfile()]
    missing = [m for m in members if ("chown workbuddy:workbuddy /" + m.lstrip("/")) not in log]
    print("rollback chown check: tgz_files=%d chowned=%d missing=%d" % (
        len(members), len(members) - len(missing), len(missing)))
    print("rollback chown full-recursive call present:", "chown -R workbuddy:workbuddy" in log)
    if missing: fails.append("chown missing for %d restored files" % len(missing))
if fails:
    print("RESTORE_VERIFY_FAIL:")
    for f in fails: print("  -", f)
    sys.exit(1)
print("RESTORE_VERIFY_OK: DB + all %d files restored byte-identical, chown log covers every restored file" % len(before["files"]))
PYEOF
[ "${PIPESTATUS[0]}" = "0" ] || { say "FAIL: restore verification failed"; exit 1; }

section "10) --check after rollback (expect residue again, exit 2)"
python3 "$PY" --root "$ROOT" --res-root "$RES_ROOT" --check 2>&1 | tee -a "$LOG"
rc=${PIPESTATUS[0]}
say "exit=$rc (expect 2 = pre-rewrite content is back)"
[ "$rc" = "2" ] || { say "FAIL: rollback did not restore legacy paths"; exit 1; }

section "SUMMARY"
say "REHEARSAL_OK"
say "scratch: $SCRATCH"
say "log    : $LOG"
say "restored-prefix refs (absolute, not rewritten): $(python3 -c 'import json,sys; b=json.load(open(sys.argv[1])); print(b.get("restored",{}).get("counts",{}))' "$SCRATCH/before.json")"
say "source untouched: $SRC_HOME/.workbuddy was only opened read-only (sqlite mode=ro / read)."
exit 0
