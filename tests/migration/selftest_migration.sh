#!/bin/bash
# 迁移引擎离线自测：临时夹具 + 独立目标目录，不触碰线上 WorkBuddy 数据。
set -euo pipefail

ROOT="$(cd -- "$(dirname -- "$0")/../.." && pwd)"
ENGINE="$ROOT/scripts/migrate-workbuddy-engine.py"
TMP="${TMPDIR:-/tmp}/wb-migration-selftest-$$"
trap 'rm -rf "$TMP"' EXIT

HOME_SRC="$TMP/home"; TARGET="$TMP/data"; TARGET2="$TMP/data2"
RES="$TMP/res"; AT_REST="$TMP/at-rest-logger.json"
mkdir -p "$HOME_SRC" "$TARGET" "$TARGET2" "$RES"
SU="$(id -un):$(id -gn)"

python3 - "$HOME_SRC" "$AT_REST" <<'PY'
import json, os, sqlite3, sys
home, at_rest = sys.argv[1], sys.argv[2]
wb = os.path.join(home, ".workbuddy")
for d in (wb, os.path.join(wb, "workspace", "sessions", "s1"),
          os.path.join(wb, "skills", "foo"), os.path.join(wb, "agent-cli-prompt-vars"),
          os.path.join(home, "WorkBuddy", "Claw"),
          os.path.join(home, ".config", "WorkBuddy"), os.path.join(home, ".codebuddy"),
          os.path.join(home, ".local", "share", "CodeBuddyExtension")):
    os.makedirs(d, exist_ok=True)
settings = os.path.join(home, ".config", "WorkBuddy", "settings.json")
json.dump({"cwd": os.path.join(home, "WorkBuddy", "Claw"),
           "note": "用户正文保持原样"},
          open(settings, "w"), ensure_ascii=False, indent=2)
json.dump({"path": os.path.join(home, ".codebuddy", "x")},
          open(os.path.join(home, ".codebuddy", "config.json"), "w"))
json.dump({"filePath": os.path.join(wb, "skills", "foo", "SKILL.md"),
           "iconUrl": "local-file://local" + os.path.join(wb, "skills", "foo", "icon.png"),
           "scopeKey": "user"},
          open(os.path.join(home, ".config", "WorkBuddy", ".skill-list-cache"), "w"))
json.dump({"version": 1, "workspaces": {os.path.join(home, "WorkBuddy", "Claw"): {
    "id": os.path.join(home, "WorkBuddy", "Claw"), "path": os.path.join(home, "WorkBuddy", "Claw"),
    "displayName": "x", "updatedAt": 1}}}, open(os.path.join(wb, "workspace-display-names.json"), "w"))
json.dump({"variables": {"workDir": os.path.join(home, "WorkBuddy", "Claw"),
    "SoulPath": os.path.join(wb, "soul.md"),
    "WorkbuddyMemory_1": "read " + os.path.join(home, "WorkBuddy", "Claw") + "/memory.md"}},
    open(os.path.join(wb, "agent-cli-prompt-vars", "p1.prompt-vars.json"), "w"))
json.dump({"iconUrl": "local-file://" + os.path.join(wb, "skills", "foo", "icon.png"),
    "scopeKey": json.dumps([wb, os.path.join(wb, "skills")])},
    open(os.path.join(wb, ".skill-list-cache.json"), "w"))
os.makedirs(os.path.join(wb, "storage", "s"), exist_ok=True)
json.dump({"installed.v4:local:wb:{\"cwd\":\"" + os.path.join(wb, "a") + "\"}": {"data": []}},
    open(os.path.join(wb, "storage", "s", "skills-installed-store.json"), "w"))
open(os.path.join(wb, ".credentials.json"), "w").write("{\"k\":\"v\"}\n")
os.chmod(os.path.join(wb, ".credentials.json"), 0o600)
open(os.path.join(wb, "workspace", "sessions", "s1", "snapshot.json"), "w").write("{}\n")
open(os.path.join(home, "WorkBuddy", "Claw", "a.txt"), "w").write("hello\n")
open(os.path.join(home, ".local", "share", "CodeBuddyExtension", "x"), "w").write("x\n")
db = sqlite3.connect(os.path.join(wb, "workbuddy.db"))
db.executescript("""
CREATE TABLE sessions (cwd TEXT);
CREATE TABLE workspaces (path TEXT);
CREATE TABLE spaces (create_folder_path TEXT);
CREATE TABLE automation_runs (source_cwd TEXT, runs_json TEXT);
CREATE TABLE automation_delivery_outbox (payload_json TEXT);
CREATE TABLE automations (prompt TEXT, cwds TEXT);
CREATE TABLE local_skills (file_path TEXT, icon_url TEXT, meta_json TEXT);
CREATE TABLE migration_meta (key TEXT, value TEXT);
CREATE TABLE workspace_trust_decisions (workspace_key TEXT);
""")
claw = os.path.join(home, "WorkBuddy", "Claw")
db.execute("INSERT INTO sessions VALUES (?)", (claw,))
db.execute("INSERT INTO workspaces VALUES (?)", (claw,))
db.execute("INSERT INTO spaces VALUES (?)", (os.path.join(claw, "proj"),))
db.execute("INSERT INTO automation_runs VALUES (?,?)",
           (claw, json.dumps({"cwd": claw, "nested": {"cwd": claw}})))
db.execute("INSERT INTO automation_delivery_outbox VALUES (?)",
           (json.dumps({"runs": [{"cwd": claw}],
                        "summary": "用户正文文件 " + os.path.join(home, "WorkBuddy", "Claw", "a.txt")}),))
db.execute("INSERT INTO automations VALUES (?,?)",
           ("请处理 " + os.path.join(home, "WorkBuddy", "Claw", "a.txt"),
            json.dumps([claw])))
db.execute("INSERT INTO local_skills VALUES (?,?,?)",
           (os.path.join(wb, "skills", "foo", "SKILL.md"),
            "local-file://local" + os.path.join(wb, "skills", "foo", "icon.png"),
            json.dumps({"iconLocalPath": os.path.join(wb, "skills", "foo", "icon.png")})))
db.execute("INSERT INTO migration_meta VALUES (?,?)", ("migrated", json.dumps({
    "sourcePath": claw, "targetPath": os.path.join(home, ".workbuddy", "app", "x"),
    "sourceDir": os.path.join(wb, "workspace")})))
db.execute("INSERT INTO migration_meta VALUES (?,?)", ("counter", "42"))
db.execute("INSERT INTO workspace_trust_decisions VALUES (?)", (os.path.join(wb, "app"),))
db.commit(); db.close()
json.dump({"logger": {"path": "fixture"}}, open(at_rest, "w"))
PY

run_engine() { python3 "$ENGINE" --source-home "$HOME_SRC" --target-data "$TARGET" \
    --res-root "$RES" --service-user "$SU" --at-rest "$AT_REST" "$@"; }

echo "== 1) preflight =="
run_engine >"$TMP/preflight.json"
python3 - "$TMP/preflight.json" "$HOME_SRC" <<'PY'
import json, sys
r = json.load(open(sys.argv[1])); assert not r.get("errors"), r.get("errors")
assert r["include_workspace_sessions"] is False
PY

echo "== 2) apply (default excludes workspace/sessions) =="
run_engine --apply --yes >"$TMP/apply.json"
python3 - "$TMP/apply.json" "$HOME_SRC" "$TARGET" <<'PY'
import json, os, sqlite3, sys
r, home, target = json.load(open(sys.argv[1])), sys.argv[2], sys.argv[3]
assert r["ok"], r
assert not os.path.exists(os.path.join(target, ".workbuddy/workspace/sessions"))
db = sqlite3.connect(os.path.join(target, ".workbuddy/workbuddy.db"))
assert db.execute("select cwd from sessions").fetchone()[0].startswith(target + "/")
assert db.execute("select path from workspaces").fetchone()[0].startswith(target + "/")
assert json.loads(db.execute("select runs_json from automation_runs").fetchone()[0])["cwd"].startswith(target + "/")
assert os.stat(os.path.join(target, ".workbuddy/.credentials.json")).st_mode & 0o777 == 0o600
assert db.execute("select value from migration_meta where key='counter'").fetchone()[0] == "42"
st = json.load(open(os.path.join(target, "home/.config/WorkBuddy/settings.json")))
assert st["cwd"].startswith(target + "/")
assert st["note"] == "用户正文保持原样"
cache = json.load(open(os.path.join(target, "home/.config/WorkBuddy/.skill-list-cache")))
assert cache["filePath"].startswith(target + "/")
assert cache["iconUrl"].startswith("local-file://local" + target + "/")
wd = json.load(open(os.path.join(target, ".workbuddy/workspace-display-names.json")))
wkey = list(wd["workspaces"])[0]
assert wkey.startswith(target + "/") and wd["workspaces"][wkey]["id"].startswith(target + "/")
pv = json.load(open(os.path.join(target, ".workbuddy/agent-cli-prompt-vars/p1.prompt-vars.json")))["variables"]
assert pv["workDir"].startswith(target + "/") and pv["SoulPath"].startswith(target + "/")
assert target in pv["WorkbuddyMemory_1"] and home not in pv["WorkbuddyMemory_1"]
c2 = json.load(open(os.path.join(target, ".workbuddy/.skill-list-cache.json")))
assert c2["iconUrl"].startswith("local-file://" + target + "/")
assert target in c2["scopeKey"] and home not in c2["scopeKey"]
sk = json.load(open(os.path.join(target, ".workbuddy/storage/s/skills-installed-store.json")))
k0 = list(sk)[0]
assert target in k0 and home not in k0 and "installed.v4:local:wb:" in k0
print("apply assertions OK")
PY

echo "== 3) verify-only =="
python3 "$ENGINE" --verify-only --target-data "$TARGET" >"$TMP/verify.json"
python3 - "$TMP/verify.json" <<'PY'
import json, sys
r = json.load(open(sys.argv[1])); assert r["ok"], r
PY

echo "== 4) rollback dry-run, refuses after new write, force restores =="
python3 "$ENGINE" --rollback --dry-run --target-data "$TARGET" >"$TMP/rbdry.json"
python3 - "$TMP/rbdry.json" "$TARGET" <<'PYX'
import json, os, sys
r, target = json.load(open(sys.argv[1])), sys.argv[2]
assert r["ok"] and r["mode"] == "rollback-dry-run"
assert os.path.isfile(os.path.join(target, ".workbuddy/workbuddy.db"))
PYX
printf 'user-new-data\n' > "$TARGET/.workbuddy/new-user-write.txt"
if python3 "$ENGINE" --rollback --target-data "$TARGET" >/dev/null 2>"$TMP/rb.err"; then
    echo "ERROR: rollback without force should fail" >&2; exit 1
fi
grep -q '拒绝' "$TMP/rb.err"
python3 "$ENGINE" --rollback --target-data "$TARGET" --force-discard-writes >"$TMP/rb.json"
python3 - "$TMP/rb.json" "$TARGET" <<'PY'
import json, os, sys
r, target = json.load(open(sys.argv[1])), sys.argv[2]
assert r["ok"] and r["mode"] == "rollback"
assert not os.path.exists(os.path.join(target, ".workbuddy"))
assert not os.path.exists(os.path.join(target, "home/.config/WorkBuddy"))
assert os.path.isfile(os.path.join(target, "migration/rollback-report.json"))
print("rollback assertions OK")
PY

echo "== 5) include sessions + rewrite prompts =="
python3 "$ENGINE" --source-home "$HOME_SRC" --target-data "$TARGET2" --res-root "$RES" \
    --service-user "$SU" --at-rest "$AT_REST" --include-workspace-sessions --rewrite-prompts \
    --apply --yes >"$TMP/apply2.json"
python3 - "$TMP/apply2.json" "$TARGET2" <<'PY'
import json, os, sqlite3, sys
r, target = json.load(open(sys.argv[1])), sys.argv[2]
assert r["ok"]
assert os.path.isfile(os.path.join(target, ".workbuddy/workspace/sessions/s1/snapshot.json"))
prompt = sqlite3.connect(os.path.join(target, ".workbuddy/workbuddy.db")).execute("select prompt from automations").fetchone()[0]
assert prompt.startswith("请处理 " + target + "/"), prompt
diff = r["rewrite"].get("prompt_diff")
assert diff and os.path.exists(diff) and (os.stat(diff).st_mode & 0o777) == 0o600
print("include/rewrite assertions OK")
PY
echo "== 6) process classification regression =="
python3 - "$ENGINE" <<'PYTEST'
import importlib.util, sys, os
spec = importlib.util.spec_from_file_location("wb_mig_engine", sys.argv[1])
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
src, tgt = "/home/ewind72000", "/vol2/@appdata/workbuddy"
# old positives
assert m.old_process_match(["/opt/WorkBuddy/workbuddy", "--type=zygote"], "/opt/WorkBuddy/workbuddy", src, 1000, 1000)
assert m.old_process_match(["/usr/bin/workbuddy", "--no-sandbox"], "/opt/WorkBuddy/workbuddy", src, 1000, 1000)
assert m.old_process_match([src + "/.workbuddy/binaries/node/versions/22/bin/node", "/opt/WorkBuddy/resources/x.cjs"], "/opt/WorkBuddy/resources/runtime/node/bin/node", src, 1000, 1000)
assert m.old_process_match(["bash", src + "/workbuddy/restart-workbuddy.sh", "restart"], "/bin/bash", src, 1000, 1000)
# old negatives (unrelated DSH / proxy / shell that merely mentions paths)
assert not m.old_process_match(["node", "/vol2/@appcenter/nodejs_v22/bin/dsh", "web", "--patch", src + "/.dsh-go/agents/dsh/hive.yml"], "/vol2/@appcenter/nodejs_v22/bin/node", src, 1000, 1000)
assert not m.old_process_match(["node", src + "/.dsh-go/host/run.mjs", "--port", "0"], "/vol2/@appcenter/nodejs_v22/bin/node", src, 1000, 1000)
assert not m.old_process_match([src + "/clashctl/bin/mihomo", "-d", src + "/clashctl/resources"], src + "/clashctl/bin/mihomo", src, 1000, 1000)
assert not m.old_process_match(["/usr/bin/python3", "/vol1/@appcenter/fndesk/gateway/multiplex-proxy.py"], "/usr/bin/python3", src, 1000, 1000)
assert not m.old_process_match(["bash", "-c", "grep /opt/WorkBuddy/workbuddy /tmp/x"], "/usr/bin/bash", src, 1000, 1000)
assert not m.old_process_match(["ssh", "-i", "key", "user@host"], "/usr/bin/ssh", src, 1000, 1000)
assert not m.old_process_match(["/opt/WorkBuddy/workbuddy", "--type=zygote"], "/opt/WorkBuddy/workbuddy", src, 1000, 1001)
# new positives / negatives
assert m.new_process_match(["bash", "/var/apps/workbuddy/cmd/main", "start"], "/usr/bin/bash", tgt)
assert m.new_process_match(["node", "/vol2/@appcenter/workbuddy/adapter/server.mjs"], "node", tgt)
assert m.new_process_match(["/usr/bin/chromium", "--user-data-dir=/var/apps/workbuddy/home/.chromium"], "/usr/bin/chromium", tgt)
assert not m.new_process_match(["grep", "/vol2/@appcenter/workbuddy/x"], "/usr/bin/grep", tgt)
assert not m.new_process_match(["cat", "/var/apps/workbuddy/cmd/main"], "/usr/bin/cat", tgt)
# home symlink alias -> copied external root mapping
import tempfile
with tempfile.TemporaryDirectory() as td:
    home = os.path.join(td, "home"); ext = os.path.join(td, "extroot", "sub")
    os.makedirs(home); os.makedirs(ext)
    os.symlink(os.path.join(td, "extroot"), os.path.join(home, "Restored-X"))
    cfg = {"layout": "home", "source_home": home, "maps": []}
    dstp = os.path.join(td, "target", "external", "sub-12345678")
    maps = m.build_extra_mappings(cfg, [], [{"src": ext, "dst": dstp}])
    assert (ext, dstp) in maps and (os.path.join(home, "Restored-X", "sub"), dstp) in maps, maps
assert m.is_ephemeral_runtime_ref("/tmp/workbuddy-sandbox-center-abc-123.sock")
assert not m.is_ephemeral_runtime_ref("/tmp/user-data.db")
assert not m.is_ephemeral_runtime_ref("/tmp/workbuddy-sandbox-center-x/other.sock")
print("process classification assertions OK")
PYTEST
echo "ALL MIGRATION SELFTEST PASSED"
