#!/usr/bin/env python3
"""WorkBuddy migration engine (v2, P0).

Implements the policy in docs/migration-plan.md: read-only preflight by
default, dry-run/apply/verify-only/resume/rollback, optional workspace/sessions
(default: excluded as decided on 2026-12-24), SQLite snapshot + validation,
allow-listed path rewriting, explicit ownership, disk/file gates, and a
stateful transactional apply with pre-migration backups.

Must run as root for a real migration; root is NOT required for fixture tests.
"""
from __future__ import annotations

import argparse
import grp
import hashlib
import importlib.util
import json
import os
import pwd
import re
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import time
import urllib.parse
from datetime import datetime
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
DB_REL = ".workbuddy/workbuddy.db"
AT_REST_REL = "etc/at-rest-logger.json"
TOKEN_REL = "etc/token"
AT_REST_SENTINEL = "__WB_MIGRATION_NO_AT_REST__"
DEFAULT_TARGETS = ("/var/apps/workbuddy/var", "/vol2/@appdata/workbuddy")
FORBIDDEN_TARGETS = {
    "/", "/home", "/root", "/tmp", "/var", "/vol2", "/vol3", "/opt", "/usr",
    "/etc", "/bin", "/sbin", "/lib", "/lib64", "/proc", "/sys", "/dev",
    "/run", "/mnt", "/media", "/boot", "/srv",
}
PAIR_HOME = [
    (".workbuddy", ".workbuddy"),
    (".config/WorkBuddy", "home/.config/WorkBuddy"),
    (".local/share/CodeBuddyExtension", "home/.local/share/CodeBuddyExtension"),
    (".codebuddy", "home/.codebuddy"),
    ("WorkBuddy", "workspace/WorkBuddy"),
]
PAIR_DATA = [
    (".workbuddy", ".workbuddy"),
    ("home/.config/WorkBuddy", "home/.config/WorkBuddy"),
    ("home/.local/share/CodeBuddyExtension", "home/.local/share/CodeBuddyExtension"),
    ("home/.codebuddy", "home/.codebuddy"),
    ("workspace/WorkBuddy", "workspace/WorkBuddy"),
]
DB_SKIP = {"workbuddy.db", "workbuddy.db-wal", "workbuddy.db-shm", "workbuddy.db-journal"}
DB_PLAN = [
    ("sessions", "cwd", "str"),
    ("local_skills", "file_path", "str"),
    ("local_skills", "description", "json"),
    ("local_skills", "meta_json", "json"),
    ("local_skills", "icon_url", "str"),
    ("workspaces", "path", "str"),
    ("workspace_trust_decisions", "workspace_key", "str"),
    ("spaces", "create_folder_path", "str"),
    ("migration_meta", "value", "json"),
    ("automations", "prompt", "embedded"),
    ("automations", "cwds", "json"),
    ("automation_runs", "source_cwd", "str"),
    ("automation_runs", "runs_json", "json"),
    ("automation_runs", "thread_title", "embedded"),
    ("automation_delivery_outbox", "payload_json", "json"),
    ("tasks", "description", "embedded"),
    ("artifacts", "local_path", "str"),
]


class MigrationError(Exception):
    pass


def log(msg):
    print(f"[wb-migrate] {msg}", file=sys.stderr, flush=True)


def now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def tsname():
    return datetime.now().strftime("%Y%m%d-%H%M%S")


def load_rewriter():
    spec = importlib.util.spec_from_file_location(
        "wb_pathrewrite", os.path.join(HERE, "rewrite-workbuddy-paths.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


RW = load_rewriter()


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------

def expand(path):
    return os.path.abspath(os.path.expanduser(str(path)))


def inside(child, parent):
    child = os.path.normpath(child)
    parent = os.path.normpath(parent)
    return child == parent or child.startswith(parent + os.sep)


def path_bits(st):
    return st.st_mode & 0o777


def _allow(mode, uid, gid, groups, st):
    if uid == 0:
        return True
    if st.st_uid == uid:
        return bool(mode & 0o400)
    if st.st_gid == gid or st.st_gid in groups:
        return bool(mode & 0o040)
    return bool(mode & 0o004)


def _legacy_mode_check(uid, gid, groups, path, directory=False):
    """Mode-bit simulation fallback (only used when identity cannot be assumed).

    fnOS volumes use custom ACL semantics (``trimacl``), so this simulation
    can both over-deny and over-allow; prefer ``readable_by``'s real access probe.
    """
    path = os.path.normpath(path)
    cur = path
    try:
        while cur != "/":
            st = os.stat(cur)
            mode = path_bits(st)
            need_r = (cur == path and directory)
            need_x = True
            if cur == path and not directory:
                need_r, need_x = True, False
            for bit, req in ((0o400, need_r), (0o100, need_x)):
                if req and not _allow(mode, uid, gid, groups, st):
                    return False
            cur = os.path.dirname(cur)
        return True
    except OSError:
        return False


def readable_by(uid, gid, groups, path, directory=False):
    """Probe real kernel access for a service identity (POSIX + ACLs).

    Do not emulate permission bits: fnOS mounts use ``trimacl``, where the
    effective access can differ from ``st_mode`` (e.g. mode-000 ``/vol2`` is
    still traversable).  When running as the target identity, call
    ``os.access`` directly; when root, drop credentials in a forked child and
    probe there.  If neither identity applies (e.g. unprivileged tests with a
    different configured service user), fall back to the mode-bit simulation.
    """
    if uid == 0:
        return True
    mode = (os.R_OK | os.X_OK) if directory else os.R_OK
    euid = os.geteuid()
    path = os.path.normpath(path)
    if euid == uid:
        if gid == os.getgid() or gid in set(os.getgroups()):
            try:
                return os.access(path, mode)
            except OSError:
                return False
    if euid != 0:
        return _legacy_mode_check(uid, gid, groups, path, directory)
    pid = os.fork()
    if pid == 0:
        try:
            os.setgroups(sorted(set(groups)))
            os.setgid(gid)
            os.setuid(uid)
            ok = os.access(path, mode)
        except Exception:
            ok = False
        os._exit(0 if ok else 1)
    while True:
        try:
            _, status = os.waitpid(pid, 0)
            break
        except InterruptedError:
            continue
    return os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0


def chown_tree(path, uid, gid, skip=None, errors=None):
    """Explicitly chown without following symlinks. skip(rel)->bool."""
    if not os.path.lexists(path):
        return
    try:
        os.lchown(path, uid, gid)
    except OSError as exc:
        if errors is not None:
            errors.append(f"chown {path}: {exc}")
    if os.path.islink(path) or not os.path.isdir(path):
        return
    for dirpath, dirnames, filenames in os.walk(path, followlinks=False):
        for name in list(dirnames) + list(filenames):
            child = os.path.join(dirpath, name)
            rel = os.path.relpath(child, path)
            if skip and skip(rel):
                continue
            try:
                os.lchown(child, uid, gid)
            except OSError as exc:
                if errors is not None:
                    errors.append(f"chown {child}: {exc}")
        # os.walk will still descend into dirs that are symlinks handled above
        dirnames[:] = [d for d in dirnames if not os.path.islink(os.path.join(dirpath, d))]


def walk_owned_errors(path, uid, gid):
    out = []
    if not os.path.lexists(path):
        return out
    for dirpath, dirnames, filenames in os.walk(path, followlinks=False):
        for name in list(dirnames) + list(filenames):
            child = os.path.join(dirpath, name)
            try:
                st = os.lstat(child)
                if st.st_uid != uid or st.st_gid != gid:
                    out.append(child)
                    if len(out) >= 20:
                        return out
            except OSError:
                pass
        dirnames[:] = [d for d in dirnames if not os.path.islink(os.path.join(dirpath, d))]
    return out


def parse_service_user(spec):
    if not spec:
        raise MigrationError("--service-user 不能为空")
    if ":" in spec:
        u, g = spec.split(":", 1)
    else:
        u, g = spec, None
    try:
        pw = pwd.getpwnam(u)
    except KeyError:
        raise MigrationError(f"服务用户不存在: {u}")
    if g is None:
        gid = pw.pw_gid
        gname = grp.getgrgid(gid).gr_name
    elif str(g).isdigit():
        gid = int(g)
        gname = grp.getgrgid(gid).gr_name
    else:
        try:
            gid = grp.getgrnam(str(g)).gr_gid
        except KeyError:
            raise MigrationError(f"服务组不存在: {g}")
        gname = str(g)
    try:
        groups = set(os.getgrouplist(pw.pw_name, gid))
    except OSError:
        groups = {gid}
    return pw.pw_uid, gid, pw.pw_name, gname, sorted(groups)


def run(cmd, check=True):
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          text=True)
    if check and proc.returncode != 0:
        raise MigrationError(
            f"命令失败 ({proc.returncode}): {' '.join(cmd)}\n{proc.stderr.strip()[:2000]}")
    return proc


def rsync_tree(src, dst, excludes=None, check=True):
    ex = list(excludes or [])
    os.makedirs(dst, exist_ok=True)
    cmd = ["rsync", "-aHAX", "--numeric-ids"]
    for rel in ex:
        cmd.append("--exclude=/" + rel.lstrip("/"))
    cmd += [src.rstrip("/") + "/", dst.rstrip("/") + "/"]
    return run(cmd, check=check)


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def json_ready_errors(errors):
    return list(errors)


def write_json_atomic(path, obj, mode=0o600):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.tmp-{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, ensure_ascii=False, indent=2, sort_keys=True)
        fh.write("\n")
    try:
        os.chmod(tmp, mode)
    except OSError:
        pass
    os.replace(tmp, path)


def disk_info(path):
    st = os.statvfs(path)
    return {
        "path": path,
        "total_bytes": st.f_frsize * st.f_blocks,
        "free_bytes": st.f_frsize * st.f_bavail,
        "free_inodes": st.f_favail,
        "total_inodes": st.f_files,
        "block_size": st.f_frsize,
    }


def api_quote(path):
    return urllib.parse.quote(path)


def sqlite_ro(path):
    return sqlite3.connect("file:" + api_quote(path) + "?mode=ro", uri=True)


def sqlite_counts(db):
    if not os.path.isfile(db):
        return {}
    conn = sqlite_ro(db)
    try:
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        out = {}
        for t in tables:
            if t.startswith("sqlite_"):
                continue
            q = '"' + t.replace('"', '""') + '"'
            out[t] = conn.execute(f"SELECT COUNT(*) FROM {q}").fetchone()[0]
        return out
    finally:
        conn.close()


def sqlite_quick_check(db):
    conn = sqlite_ro(db)
    try:
        row = conn.execute("PRAGMA quick_check").fetchone()
        return bool(row and row[0] == "ok"), (row[0] if row else "no result")
    except Exception as exc:
        return False, str(exc)
    finally:
        conn.close()


def sqlite_backup(src, dst):
    if not os.path.isfile(src):
        raise MigrationError(f"源 SQLite 数据库不存在: {src}")
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    for suffix in ("", "-wal", "-shm", "-journal"):
        p = dst + suffix
        if os.path.lexists(p):
            os.remove(p)
    sc = sqlite_ro(src)
    dc = sqlite3.connect(dst)
    try:
        sc.backup(dc)
        dc.commit()
    finally:
        dc.close()
        sc.close()
    for suffix in ("-wal", "-shm", "-journal"):
        p = dst + suffix
        if os.path.exists(p):
            try:
                os.remove(p)
            except OSError:
                pass
    try:
        os.chmod(dst, 0o600)
    except OSError:
        pass


def proc_cmdline(pid):
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as fh:
            return fh.read().replace(b"\0", b" ").decode("utf-8", "replace")
    except OSError:
        return ""


def proc_cwd(pid):
    try:
        return os.readlink(f"/proc/{pid}/cwd")
    except OSError:
        return ""


def ancestor_pids():
    out = set()
    pid = os.getpid()
    for _ in range(16):
        out.add(pid)
        try:
            with open(f"/proc/{pid}/stat", "r") as fh:
                parts = fh.read().split()
                ppid = int(parts[3])
        except Exception:
            break
        if ppid <= 1 or ppid == pid:
            break
        pid = ppid
    return out


def proc_argv(pid):
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as fh:
            parts = fh.read().split(b"\0")
        return [p.decode("utf-8", "replace") for p in parts if p]
    except OSError:
        return []


def old_process_match(argv, exe, src, src_owner, proc_uid):
    """True only for the old WorkBuddy app/runtime processes.

    Never match by "home path appears in cmdline/cwd": that used to catch
    unrelated shells, mihomo, fndesk, dbus, DSH and its Node children.  Match
    the executable / script entry point instead; /opt/WorkBuddy may belong to
    another user, so ownership must equal the source home owner.
    """
    if src_owner is not None and proc_uid is not None and proc_uid != src_owner:
        return False
    exe = exe or ""
    argv = argv or []
    a0 = argv[0] if argv else ""
    a1 = argv[1] if len(argv) > 1 else ""
    if exe.startswith("/opt/WorkBuddy/") or exe == "/usr/bin/workbuddy":
        return True
    if a0.startswith("/opt/WorkBuddy/") or a0 == "/usr/bin/workbuddy":
        return True
    if a1.startswith("/opt/WorkBuddy/"):
        return True
    # WorkBuddy bundled node under ~/.workbuddy/binaries running its own tree
    if exe.startswith(src + "/.workbuddy/binaries/") and any(
            a.startswith("/opt/WorkBuddy/") or a.startswith(src + "/.workbuddy/")
            for a in argv[1:]):
        return True
    # Old launcher/control scripts (only when run as a script, not embedded
    # in an arbitrary shell command line)
    if a1 in (src + "/workbuddy/restart-workbuddy.sh",
              src + "/workbuddy/workbuddy_browser_ctl.sh",
              src + "/workbuddy/workbuddy-web_1.sh"):
        return True
    return False


def new_process_match(argv, exe, target):
    """True only for processes belonging to the installed new app."""
    exe = exe or ""
    argv = argv or []
    prefixes = ["/var/apps/workbuddy/", "/vol2/@appcenter/workbuddy/"]
    if target:
        prefixes.append(target.rstrip("/") + "/")
    if any(exe.startswith(p) for p in prefixes):
        return True
    if argv and any(argv[0].startswith(p) for p in prefixes):
        return True
    # Script path in argv[1] only counts for interpreters, not for tools
    # that merely read/scan a path (grep/cat/ls/...).
    interp = os.path.basename(argv[0]) if argv else ""
    if interp in ("bash", "sh", "dash", "node", "nodejs", "python3", "python",
                  "runuser", "env"):
        if len(argv) > 1 and any(argv[1].startswith(p) for p in prefixes):
            return True
    for a in argv:
        for p in prefixes:
            if a.startswith("--user-data-dir=" + p) or a.startswith("--database=" + p):
                return True
    return False


def scan_processes(cfg):
    src = cfg["source_home"].rstrip("/")
    target = cfg["target_data"].rstrip("/")
    skip = ancestor_pids()
    old, new = [], []
    # /opt/WorkBuddy can belong to another user's still-running desktop app;
    # only the package/running user that matches this source home counts as
    # "the old WorkBuddy" for the selected source.
    try:
        src_owner = os.stat(src).st_uid if src else None
    except OSError:
        src_owner = None
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        pid = int(name)
        if pid in skip:
            continue
        argv = proc_argv(pid)
        cmd = " ".join(argv)
        try:
            exe = os.readlink(f"/proc/{pid}/exe")
        except OSError:
            exe = ""
        if not cmd and not exe:
            continue
        try:
            proc_uid = os.stat(f"/proc/{pid}").st_uid
        except OSError:
            proc_uid = None
        if old_process_match(argv, exe, src, src_owner, proc_uid):
            old.append({"pid": pid, "cmd": cmd[:500]})
            continue
        if new_process_match(argv, exe, target):
            new.append({"pid": pid, "cmd": cmd[:500]})
    return old, new


def listening_ports():
    ports = set()
    for fn in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            with open(fn, "r") as fh:
                next(fh, None)
                for line in fh:
                    parts = line.split()
                    if len(parts) < 4 or parts[3] != "0A":
                        continue
                    try:
                        ports.add(int(parts[1].rsplit(":", 1)[1], 16))
                    except (ValueError, IndexError):
                        pass
        except OSError:
            continue
    return sorted(ports)


def detect_source_home():
    cands = []
    if os.environ.get("SUDO_USER"):
        try:
            cands.append(pwd.getpwnam(os.environ["SUDO_USER"]).pw_dir)
        except KeyError:
            pass
    cands.append(os.path.expanduser("~"))
    homes = []
    try:
        with open("/etc/passwd", "r") as fh:
            for line in fh:
                parts = line.split(":")
                if len(parts) >= 6 and parts[5] not in ("/root", "/nonexistent"):
                    homes.append(parts[5])
    except OSError:
        pass
    try:
        for n in sorted(os.listdir("/home")):
            homes.append(os.path.join("/home", n))
    except OSError:
        pass
    cands += homes
    seen, found = set(), []
    for c in cands:
        c = os.path.abspath(os.path.expanduser(c))
        if c in seen:
            continue
        seen.add(c)
        if os.path.isfile(os.path.join(c, ".workbuddy", "workbuddy.db")):
            found.append(c)
    if len(found) == 1:
        return found[0]
    if not found:
        raise MigrationError("无法自动探测旧 WorkBuddy home；请显式传 --source-home")
    raise MigrationError("探测到多个旧 WorkBuddy home: " + ", ".join(found) + "；请传 --source-home")


def detect_target():
    if os.environ.get("WB_DATA_DIR"):
        return expand(os.environ["WB_DATA_DIR"])
    if os.environ.get("TRIM_PKGVAR"):
        return expand(os.environ["TRIM_PKGVAR"])
    for c in DEFAULT_TARGETS:
        if os.path.isdir(c):
            return c
    raise MigrationError("无法探测新 fpk 数据目录；请传 --target-data 或设置 WB_DATA_DIR")


def validate_target(target, source_home):
    target = expand(target)
    if not os.path.isdir(target):
        raise MigrationError(f"目标数据目录不存在: {target}")
    real = os.path.realpath(target)
    if real in FORBIDDEN_TARGETS or real.count("/") < 2:
        raise MigrationError(f"拒绝使用过短/系统目标目录: {real}")
    # Do not allow writing into the old source home or into /home /root.
    if real in ("/home", "/root") or real.startswith("/home/") and False:
        raise MigrationError(f"拒绝目标目录: {real}")
    src_real = os.path.realpath(source_home)
    if real == src_real or inside(real, src_real) or inside(src_real, real):
        raise MigrationError("目标目录不能与旧 home 相等或互为父子")
    if real.startswith("/home/") or real.startswith("/root/"):
        raise MigrationError(f"拒绝将 /home 用户目录作为迁移目标: {real}")
    return real


def detect_layout(source_home, source_type):
    hm = [".config/WorkBuddy", ".codebuddy", ".local/share/CodeBuddyExtension", "WorkBuddy"]
    dm = ["home/.config/WorkBuddy", "home/.codebuddy",
          "home/.local/share/CodeBuddyExtension", "workspace/WorkBuddy"]
    h = any(os.path.exists(os.path.join(source_home, x)) for x in hm)
    d = any(os.path.exists(os.path.join(source_home, x)) for x in dm)
    if source_type == "web-fpk":
        if h and not d:
            raise MigrationError("检测到 home 布局，但 --source 指定 web-fpk")
        return "data"
    if source_type == "deb":
        if d and not h:
            raise MigrationError("检测到 data 布局，但 --source 指定 deb")
        return "home"
    if h and d:
        raise MigrationError("源目录同时匹配 home/data 布局；请显式 --source deb|web-fpk")
    if h:
        return "home"
    if d:
        return "data"
    # last-resort: .workbuddy + home directory
    if os.path.isdir(os.path.join(source_home, "home")):
        return "data"
    raise MigrationError("无法判断旧数据布局（home/data）")


def build_pairs(source_home, layout):
    table = PAIR_HOME if layout == "home" else PAIR_DATA
    return [{"src": os.path.join(source_home, s), "rel": s, "dst": d}
            for s, d in table]


def detect_res_root(cfg):
    if cfg.get("res_root"):
        return expand(cfg["res_root"])
    if os.environ.get("WB_RES_ROOT"):
        return expand(os.environ["WB_RES_ROOT"])
    cands = []
    if os.environ.get("TRIM_APPDEST"):
        cands.append(os.path.join(os.environ["TRIM_APPDEST"], "runtime"))
    target = cfg["target_data"]
    if target.endswith("/var"):
        cands.append(os.path.join(os.path.dirname(target), "target", "runtime"))
    cands.append("/var/apps/workbuddy/target/runtime")
    cands.append("/vol2/@appcenter/workbuddy/runtime")
    for c in cands:
        if os.path.isdir(c):
            return c
    return cands[-1]


def source_type_name(cfg):
    return "deb" if cfg["layout"] == "home" else "web-fpk"


# --------------------------------------------------------------------------
# config / state
# --------------------------------------------------------------------------

CONFIG_KEYS = [
    "source_type", "include_workspace_sessions", "include_extras", "exclude_extra",
    "at_rest_arg", "allow_missing_at_rest", "copy_external", "authorize_external",
    "maps", "rewrite_prompts", "allow_running_automation", "stop_legacy",
    "disable_autostart", "allow_autostart", "merge_existing", "res_root",
    "source_home", "target_data", "layout", "service_user", "service_group",
    "service_uid", "service_gid", "service_groups", "pairs", "res_root",
]


def make_cfg(args):
    cfg = dict(vars(args))
    cfg["source_type"] = args.source
    src = args.source_home or os.environ.get("WB_LEGACY_HOME")
    if not src:
        src = detect_source_home()
    src = expand(src)
    tgt = args.target_data or detect_target()
    tgt = expand(tgt)
    cfg["source_home"] = src
    cfg["target_data"] = validate_target(tgt, src)
    cfg["pairs"] = build_pairs(src, "home")  # layout resolved below
    # parse service identity after layout-independent checks
    svc = args.service_user or os.environ.get("WB_SERVICE_USER") or "workbuddy:workbuddy"
    uid, gid, uname, gname, groups = parse_service_user(svc)
    cfg.update({"service_user": uname, "service_group": gname,
                "service_uid": uid, "service_gid": gid, "service_groups": groups,
                "service_spec": svc, "uid": os.geteuid()})
    if cfg["source_type"] == "docker":
        raise MigrationError("docker 源迁移属于 P1，尚未实现；本工具当前仅支持 deb(fpk home) 与 web-fpk(data)")
    # infer source type: if source_type auto -> detect, else use mapping
    st = "auto" if cfg["source_type"] == "auto" else cfg["source_type"]
    layout = detect_layout(src, st)
    cfg["layout"] = layout
    cfg["source_type"] = source_type_name(cfg)
    cfg["pairs"] = build_pairs(src, layout)
    cfg["res_root"] = detect_res_root(cfg)
    # normalized exclude extras
    cfg["exclude_extra"] = list(cfg.get("exclude_extra") or [])
    for k in ("copy_external", "authorize_external", "maps"):
        cfg[k] = [expand(x) if os.path.isabs(str(x)) else str(x)
                  for x in (cfg.get(k) or [])]
    return cfg


def cfg_from_state(state):
    c = state.get("config", {})
    cfg = {
        "mode": "resume",
        "source": c.get("source_type", "auto"),
        "source_home": state["source_home"],
        "target_data": state["target_data"],
        "layout": state["layout"],
        "pairs": state.get("pairs", []),
        "res_root": state.get("res_root", ""),
        "service_user": c.get("service_user", "workbuddy"),
        "service_group": c.get("service_group", "workbuddy"),
        "service_uid": c.get("service_uid"), "service_gid": c.get("service_gid"),
        "service_groups": c.get("service_groups", []),
        "service_spec": c.get("service_spec", "workbuddy:workbuddy"),
        "include_workspace_sessions": bool(c.get("include_workspace_sessions", False)),
        "include_extras": bool(c.get("include_extras", False)),
        "exclude_extra": list(c.get("exclude_extra", [])),
        "at_rest_arg": c.get("at_rest_arg"),
        "allow_missing_at_rest": bool(c.get("allow_missing_at_rest", False)),
        "copy_external": list(c.get("copy_external", [])),
        "authorize_external": list(c.get("authorize_external", [])),
        "maps": list(c.get("maps", [])),
        "rewrite_prompts": bool(c.get("rewrite_prompts", False)),
        "allow_running_automation": bool(c.get("allow_running_automation", False)),
        "stop_legacy": bool(c.get("stop_legacy", False)),
        "disable_autostart": bool(c.get("disable_autostart", False)),
        "allow_autostart": bool(c.get("allow_autostart", False)),
        "merge_existing": bool(c.get("merge_existing", False)),
        "yes": False, "manifest": None, "source_type": state.get("source_type", "deb"),
    }
    return cfg


def state_path(cfg):
    return os.path.join(cfg["target_data"], "migration", "state.json")


def load_state(cfg):
    p = state_path(cfg)
    try:
        with open(p, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        raise MigrationError(f"找不到迁移状态文件: {p}")
    except Exception as exc:
        raise MigrationError(f"读取状态文件失败: {p}: {exc}")


def find_state_for_mode(args):
    if args.target_data:
        tgt = expand(args.target_data)
    else:
        tgt = detect_target()
    tgt = os.path.realpath(tgt)
    cfg = {"target_data": tgt}
    st = load_state(cfg)
    return st


# --------------------------------------------------------------------------
# excludes / external / autostart / at-rest
# --------------------------------------------------------------------------

def pair_by_dst(pairs, dst):
    for p in pairs:
        if p["dst"] == dst:
            return p
    return None


def resolve_excludes(cfg, pairs):
    """Return (exclude_map[rel]->[rel], summary[list], extra_excludes)."""
    em = {}
    summary = []
    if not cfg.get("include_workspace_sessions", False):
        p = pair_by_dst(pairs, ".workbuddy")
        if p is not None and p.get("exists", os.path.isdir(p["src"])):
            em.setdefault(".workbuddy", []).append("workspace/sessions")
            summary.append(os.path.join(p["src"], "workspace/sessions"))
    extra_excludes = []
    src_home = cfg["source_home"]
    for spec in cfg.get("exclude_extra") or []:
        s = str(spec)
        cand = expand(s) if os.path.isabs(s) else None
        if cand is None:
            cands = [os.path.join(src_home, s)]
            wb = pair_by_dst(pairs, ".workbuddy")
            if wb:
                cands.append(os.path.join(wb["src"], s))
            cand = None
            for c in cands:
                if os.path.lexists(c):
                    cand = c
                    break
            if cand is None:
                cand = cands[0]
        cand = os.path.normpath(cand)
        if not os.path.lexists(cand):
            raise MigrationError(f"--exclude-extra 路径不存在: {spec}")
        placed = False
        for p in pairs:
            src_root = os.path.normpath(p["src"])
            if inside(cand, src_root):
                rel = os.path.relpath(cand, src_root)
                if rel in (".", ""):
                    raise MigrationError(f"不能排除整个迁移目录: {spec}")
                # forbid excluding the DB itself / its sidecars
                base = os.path.basename(rel)
                if p["dst"] == ".workbuddy" and rel.split("/")[0] in DB_SKIP:
                    raise MigrationError(f"不能排除数据库文件: {spec}")
                if os.path.basename(cand) == "workbuddy.db":
                    raise MigrationError(f"不能排除数据库文件: {spec}")
                # conflict: excluding sessions (or parent) while including them
                if cfg.get("include_workspace_sessions") and p["dst"] == ".workbuddy":
                    sess = "workspace/sessions"
                    if rel == sess or sess.startswith(rel.rstrip("/") + "/"):
                        raise MigrationError(
                            "--include-workspace-sessions 与 --exclude-extra 冲突（排除了 sessions 或父目录）")
                em.setdefault(p["dst"], []).append(rel)
                extra_excludes.append(cand)
                summary.append(cand)
                placed = True
                break
        if not placed:
            raise MigrationError(f"--exclude-extra 不在任何迁移目录内: {spec}")
    # dedupe each list
    for k in list(em):
        seen = []
        for r in em[k]:
            if r not in seen:
                seen.append(r)
        em[k] = seen
    return em, summary, extra_excludes


def pair_excludes(em, dst, include_db_skip=True):
    out = list(em.get(dst, []))
    if include_db_skip and dst == ".workbuddy":
        for name in sorted(DB_SKIP):
            if name not in out:
                out.append(name)
    return out


def extra_candidates(cfg, pairs):
    src = cfg["source_home"]
    out = []
    all_known = {os.path.normpath(p["src"]) for p in pairs}
    for rel in ("workbuddy", ".workbuddy-key-fallback", ".workbuddy.pre-migration",
                "WorkBuddy.bak"):
        c = os.path.join(src, rel)
        if os.path.lexists(c) and os.path.normpath(c) not in all_known:
            out.append(c)
    # temp backups: ~/*.backup* / *.bak at top level only (not walked)
    try:
        for n in sorted(os.listdir(src)):
            if any(x in n.lower() for x in ("backup", ".bak")) and n not in (
                    ".workbuddy", "WorkBuddy", ".codebuddy", "workbuddy"):
                c = os.path.join(src, n)
                if os.path.normpath(c) not in all_known and c not in out:
                    out.append(c)
    except OSError:
        pass
    return out


def copy_dest(cfg, src):
    base = re.sub(r"[^A-Za-z0-9._-]+", "_", os.path.basename(src.rstrip("/")) or "item")
    h = hashlib.sha1(os.path.abspath(src).encode("utf-8")).hexdigest()[:8]
    return os.path.join(cfg["target_data"], "external", f"{base}-{h}")


def home_symlink_aliases(src, source_home):
    """Return paths under source_home that resolve to *src* via top-level symlinks.

    The old home often contains symlinks (e.g. WorkBuddy-restored-2026-12-19)
    pointing at restored trees kept in another user's directory.  Data files
    reference both the real path and the symlinked path.  When copying the real
    tree, rewrite the symlinked prefix to the same copy as well.
    """
    out = []
    try:
        names = sorted(os.listdir(source_home))
    except OSError:
        return out
    real_src = os.path.realpath(src)
    for name in names:
        p = os.path.join(source_home, name)
        if not os.path.islink(p):
            continue
        rp = os.path.realpath(p)
        if not os.path.isdir(rp):
            continue
        if real_src == rp or inside(real_src, rp):
            rel = os.path.relpath(real_src, rp)
            out.append(p if rel == "." else os.path.join(p, rel))
    return out


def build_extra_mappings(cfg, pairs, copy_actions):
    maps = []
    if cfg["layout"] == "data":
        maps.append((cfg["source_home"], cfg["target_data"]))
    for m in cfg.get("maps") or []:
        if "=" not in m:
            raise MigrationError(f"--map 需要 OLD=NEW: {m}")
        old, new = m.split("=", 1)
        old, new = expand(old), expand(new)
        if old in ("/", "/home", "/root", "/tmp", "/var", "/vol2", "/vol3", "/opt"):
            raise MigrationError(f"--map 的 OLD 不允许是系统目录: {old}")
        if inside(old, cfg["source_home"]) or inside(cfg["source_home"], old):
            # mapping old home subpaths is allowed? internal mapping already handles;
            # external map that overlaps source home could be ambiguous.
            pass
        maps.append((old, new))
    for a in copy_actions or []:
        maps.append((a["src"], a["dst"]))
        for alias in home_symlink_aliases(a["src"], cfg["source_home"]):
            maps.append((alias, a["dst"]))
    return maps


# -- external reference collection (read-only) ------------------------------

def mapped_hit(val, mapping):
    for old, new in mapping:
        old = old.rstrip("/")
        if old and (val == old or val.startswith(old + "/")):
            return old, new
    return None


def looks_like_path(s):
    return isinstance(s, str) and s.startswith("/") and "\n" not in s and len(s) < 4096


def json_strings(obj):
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for v in obj.values():
            yield from json_strings(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from json_strings(v)


def source_json_files(cfg, pairs, em):
    """Yield JSON candidate files analogous to the rewriter's JSON_ROOTS."""
    layout = cfg["layout"]
    want = {
        ".workbuddy": [".workbuddy"],
        "home/.config/WorkBuddy": [".config/WorkBuddy"] if layout == "home" else ["home/.config/WorkBuddy"],
        "home/.codebuddy": [".codebuddy"] if layout == "home" else ["home/.codebuddy"],
        "home/.local/share/CodeBuddyExtension": (
            [".local/share/CodeBuddyExtension"] if layout == "home"
            else ["home/.local/share/CodeBuddyExtension"]),
    }
    for dst, rels in want.items():
        for rel in rels:
            base = os.path.join(cfg["source_home"], rel)
            if not os.path.isdir(base):
                continue
            ex = set(em.get(dst, []))
            for dirpath, dirnames, filenames in os.walk(base):
                rdir = os.path.relpath(dirpath, base)
                dirnames[:] = [d for d in dirnames
                               if d not in RW.SKIP_JSON_DIRS
                               and not os.path.islink(os.path.join(dirpath, d))
                               and not any((os.path.normpath(os.path.join(rdir, d)) == e or
                                            os.path.normpath(os.path.join(rdir, d)).startswith(e + "/"))
                                           for e in ex)]
                for name in filenames:
                    if not (name.endswith(".json") or name in RW.JSON_EXTRA_NAMES):
                        continue
                    path = os.path.join(dirpath, name)
                    try:
                        st = os.stat(path)
                    except OSError:
                        continue
                    if (os.path.islink(path) or not os.path.isfile(path) or
                            st.st_size == 0 or st.st_size > RW.JSON_MAX_BYTES):
                        continue
                    yield path


def maybe_collect_ext(val, sink, cfg, mapping):
    if not looks_like_path(val):
        return
    if val.startswith(("/dev/", "/proc/", "/sys/", "/run/")):
        return
    if val.startswith(cfg["target_data"].rstrip("/") + "/") or val == cfg["target_data"]:
        return
    if mapped_hit(val, mapping):
        sink.add(val)
        return
    if (val.startswith(cfg["source_home"]) or os.path.exists(val)):
        sink.add(val)


def collect_external_refs(cfg, pairs, em, mapping):
    refs = set()
    src = cfg["source_home"]
    db = os.path.join(src, ".workbuddy", "workbuddy.db")
    if os.path.isfile(db):
        try:
            conn = sqlite_ro(db)
            tables = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            for table, col, kind in DB_PLAN:
                if table not in tables:
                    continue
                cols = {r[1] for r in conn.execute(f'PRAGMA table_info("{table}")')}
                if col not in cols:
                    continue
                q = f'SELECT "{col}" FROM "{table}" WHERE "{col}" IS NOT NULL'
                for (raw,) in conn.execute(q):
                    if kind == "str":
                        maybe_collect_ext(raw, refs, cfg, mapping)
                    elif kind == "embedded":
                        for tok in re.findall(r"/[A-Za-z0-9_.@+\-]+(?:/[A-Za-z0-9_.@+\-]+)*", raw or ""):
                            maybe_collect_ext(tok, refs, cfg, mapping)
                    else:
                        try:
                            obj = json.loads(raw) if isinstance(raw, str) else raw
                        except Exception:
                            continue
                        for s in json_strings(obj):
                            maybe_collect_ext(s, refs, cfg, mapping)
            conn.close()
        except Exception:
            pass
    # JSON files (only path-ish strings; avoid prose)
    for path in source_json_files(cfg, pairs, em):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                obj = json.load(fh)
        except Exception:
            continue
        for s in json_strings(obj):
            maybe_collect_ext(s, refs, cfg, mapping)
    # plugin registries (skipped by generic JSON roots)
    for rel, kind in getattr(RW, "PLUGIN_REGISTRY_FILES", []):
        p = os.path.join(src, ".workbuddy", rel)
        if not os.path.isfile(p):
            continue
        try:
            with open(p, "r", encoding="utf-8") as fh:
                obj = json.load(fh)
        except Exception:
            continue
        for s in json_strings(obj):
            maybe_collect_ext(s, refs, cfg, mapping)
    return sorted(refs)


# Ephemeral Unix socket paths created by the old sandbox-center process.  Data
# and logs reference them, but they die with the old process and are not files
# the new service can copy or read.  Ignore them as external data references.
EPHEMERAL_SOCKET_RE = re.compile(r"^/(?:tmp|var/tmp)/workbuddy-sandbox-center-[^/]*\.sock$")


def is_ephemeral_runtime_ref(path):
    return bool(EPHEMERAL_SOCKET_RE.match(path or ""))


def analyze_external(cfg, pairs, em, mapping, copy_actions=None, existing_copies=None):
    copy_actions = copy_actions if copy_actions is not None else []
    existing_copies = existing_copies or []
    warnings, errors = [], []
    refs = collect_external_refs(cfg, pairs, em, mapping)
    uid, gid, groups = cfg["service_uid"], cfg["service_gid"], set(cfg["service_groups"])
    actions = []
    unresolved = []
    copy_maps = [(a["src"], a["dst"]) for a in copy_actions]
    for r in refs:
        # handled by a copy action?
        if any(r == a["src"] or r.startswith(a["src"].rstrip("/") + "/") for a in copy_actions):
            continue
        # mapping (internal or external) -- target check done separately
        if mapped_hit(r, mapping):
            continue
        if is_ephemeral_runtime_ref(r):
            warnings.append(f"跳过旧进程的临时运行时 socket 引用（停旧后失效）: {r}")
            continue
        # explicitly authorized external
        if any(r == a or r.startswith(a.rstrip("/") + "/") for a in cfg.get("authorize_external") or []):
            if not readable_by(uid, gid, groups, r, directory=os.path.isdir(r)):
                errors.append(f"--authorize-external 路径服务用户不可读: {r}")
            continue
        if readable_by(uid, gid, groups, r, directory=os.path.isdir(r)):
            warnings.append(f"旧数据引用的外部路径仍可读，按保留处理: {r}")
            continue
        # allow paths created by planned copies even though not yet present
        if any(r == a["src"] or r.startswith(a["src"].rstrip("/") + "/") for a in copy_actions):
            continue
        unresolved.append(r)
        errors.append(f"旧数据引用外部路径不可读，需 --copy-external/--map/--authorize-external: {r}")
    for a, dst in [(a, a["dst"]) for a in copy_actions]:
        if not os.path.lexists(a["src"]):
            errors.append(f"--copy-external 源不存在: {a['src']}")
            continue
        if not readable_by(os.getuid(), os.getgid(), set(os.getgroups()), a["src"],
                           directory=os.path.isdir(a["src"])):
            errors.append(f"--copy-external 源当前用户不可读: {a['src']}")
        if os.path.lexists(dst) and dst not in existing_copies:
            errors.append(f"--copy-external 目标已存在: {dst}")
        actions.append({"src": a["src"], "dst": dst, "action": "copy"})
    for m in cfg.get("maps") or []:
        if "=" not in m:
            errors.append(f"--map 需要 OLD=NEW: {m}")
            continue
        old, new = m.split("=", 1)
        old, new = expand(old), expand(new)
        if old in ("/", "/home", "/root", "/tmp", "/var", "/vol2", "/vol3", "/opt"):
            errors.append(f"--map OLD 不允许是系统目录: {old}")
        if not os.path.exists(new):
            errors.append(f"--map 目标不存在: {new}")
            continue
        if not readable_by(uid, gid, groups, new, directory=os.path.isdir(new)):
            errors.append(f"--map 目标服务用户不可读: {new}")
    # verify internal mapped targets that exist (home/data/res mapping)
    return {"refs_count": len(refs), "refs": refs[:200],
            "actions": actions, "copy_maps": copy_maps,
            "unresolved": unresolved, "warnings": warnings, "errors": errors}


def scan_autostart(cfg, pairs):
    hits = []
    src = cfg["source_home"]
    cands = []
    rscript = os.path.join(src, "workbuddy", "restart-workbuddy.sh")
    if os.path.isfile(rscript):
        cands.append((rscript, "file"))
    for d in (os.path.join(src, ".config", "autostart"),
              os.path.join(src, ".config", "systemd", "user"),
              os.path.join(src, ".config", "systemd")):
        if os.path.isdir(d):
            for n in sorted(os.listdir(d)):
                p = os.path.join(d, n)
                if os.path.isfile(p) and "workbuddy" in n.lower():
                    cands.append((p, "file"))
    # shell rc / system files: report lines matching (manual removal only)
    pat = re.compile(r"restart-workbuddy|workbuddy --no-sandbox|/opt/WorkBuddy/workbuddy|workbuddy-web")
    for p in (os.path.join(src, ".bashrc"), os.path.join(src, ".profile"),
              os.path.join(src, ".bash_profile"), "/etc/rec.local", "/etc/rc.local"):
        if os.path.isfile(p):
            try:
                with open(p, "r", errors="replace") as fh:
                    for i, line in enumerate(fh, 1):
                        if pat.search(line) and not line.lstrip().startswith("#"):
                            cands.append((f"{p}:{i}", "line"))
            except OSError:
                pass
    try:
        cr = f"/var/spool/cron/crontabs/{os.path.basename(src)}"
        if os.path.isfile(cr):
            with open(cr, "r", errors="replace") as fh:
                for i, line in enumerate(fh, 1):
                    if pat.search(line) and not line.lstrip().startswith("#"):
                        cands.append((f"{cr}:{i}", "line"))
    except OSError:
        pass
    for p, kind in cands:
        hits.append({"path": p, "kind": kind})
    return hits


def analyze_at_rest(cfg):
    D = cfg["target_data"]
    tgt = os.path.join(D, AT_REST_REL)
    arg = cfg.get("at_rest_arg")
    allow_missing = cfg.get("allow_missing_at_rest", False)
    errs, warns = [], []
    src = None
    explicit = False
    if arg == AT_REST_SENTINEL:
        explicit = True
        src = None
    elif arg:
        explicit = True
        src = expand(arg)
    elif os.environ.get("WB_AT_REST_SOURCE"):
        explicit = True
        src = expand(os.environ["WB_AT_REST_SOURCE"])
    action = "preserve"
    if explicit:
        if src is None or not os.path.isfile(src):
            if allow_missing:
                action = "missing"
                warns.append("显式指定不含 at-rest（allow_missing_at_rest）")
            else:
                errs.append(f"at-rest 源不存在: {src}")
                action = "error"
        else:
            action = "install"
    else:
        if os.path.isfile(tgt):
            action = "preserve"
        else:
            if allow_missing:
                action = "missing"
                warns.append("未提供 --at-rest，且允许缺失（--allow-missing-at-rest）")
            else:
                errs.append("缺少 at-rest-logger.json，且未提供 --at-rest/--allow-missing-at-rest")
                action = "error"
    target_exists = os.path.isfile(tgt)
    return {"action": action, "source": src, "target": tgt,
            "source_exists": bool(src and os.path.isfile(src)),
            "target_exists": target_exists, "explicit": explicit,
            "allow_missing": allow_missing, "errors": errs, "warnings": warns}


def age_seconds(ts):
    try:
        return max(0, time.time() - os.stat(ts).st_mtime)
    except OSError:
        return 0


# --------------------------------------------------------------------------
# manifests / tree state / analysis
# --------------------------------------------------------------------------

def _excluded_rel(rel, ex):
    for e in ex:
        e = e.strip("/")
        if rel == e or rel.startswith(e + "/"):
            return True
    return False


def tree_manifest(cfg, side, pairs, em, skip_keys=None):
    """Return {logical_key: {t,size,sha256|link}}. Logical key = dst_rel/rel."""
    skip_keys = set(skip_keys or set())
    entries = {}
    for p in pairs:
        if side == "source":
            if not p.get("exists", os.path.isdir(p["src"])):
                continue
            root = p["src"]
        else:
            root = os.path.join(cfg["target_data"], p["dst"])
        if not os.path.isdir(root):
            continue
        ex = pair_excludes(em, p["dst"], True)
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            rel_dir = os.path.relpath(dirpath, root)
            if rel_dir == ".":
                rel_dir = ""
            kept = []
            for d in dirnames:
                rel = os.path.join(rel_dir, d) if rel_dir else d
                if _excluded_rel(rel, ex):
                    continue
                if os.path.islink(os.path.join(dirpath, d)):
                    continue
                kept.append(d)
            dirnames[:] = kept
            for name in filenames:
                rel = os.path.join(rel_dir, name) if rel_dir else name
                if _excluded_rel(rel, ex):
                    continue
                logical = p["dst"].rstrip("/") + "/" + rel.replace(os.sep, "/")
                if logical in skip_keys:
                    continue
                path = os.path.join(dirpath, name)
                try:
                    st = os.lstat(path)
                except OSError:
                    continue
                if stat.S_ISLNK(st.st_mode):
                    try:
                        link = os.readlink(path)
                    except OSError:
                        link = ""
                    entries[logical] = {"t": "l", "link": link}
                elif stat.S_ISREG(st.st_mode):
                    try:
                        digest = sha256_file(path)
                    except OSError:
                        continue
                    entries[logical] = {"t": "f", "size": st.st_size,
                                        "sha256": digest}
                else:
                    entries[logical] = {"t": "o"}
    return entries


def manifest_digest(entries):
    h = hashlib.sha256()
    for k in sorted(entries):
        e = entries[k]
        h.update((k + "\t" + e.get("t", "") + "\t" +
                  str(e.get("size", "")) + "\t" +
                  (e.get("sha256") or e.get("link") or "") + "\n").encode("utf-8"))
    return h.hexdigest()


def write_manifest_file(path, entries):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp-" + str(os.getpid())
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(entries, fh, ensure_ascii=False, sort_keys=True)
    os.replace(tmp, path)


def read_manifest_file(path):
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def compare_manifest(src_entries, tgt_entries, skip_keys=None):
    skip_keys = set(skip_keys or set())
    keys = set(src_entries) | set(tgt_entries)
    mismatch = []
    for k in sorted(keys):
        if k in skip_keys:
            continue
        a, b = src_entries.get(k), tgt_entries.get(k)
        if a is None:
            continue  # extra target file (merge) is okay
        if b is None:
            mismatch.append({"key": k, "issue": "missing in target"})
        elif a.get("t") != b.get("t"):
            mismatch.append({"key": k, "issue": f"type {a.get('t')} != {b.get('t')}"})
        elif a.get("t") == "f":
            if a.get("size") != b.get("size"):
                mismatch.append({"key": k, "issue": "size differs"})
            elif a.get("sha256") != b.get("sha256"):
                mismatch.append({"key": k, "issue": "sha256 differs"})
        elif a.get("t") == "l" and a.get("link") != b.get("link"):
            mismatch.append({"key": k, "issue": "symlink target differs"})
    extras = [k for k in tgt_entries if k not in src_entries and k not in skip_keys]
    return {"source_count": len([k for k in src_entries if k not in skip_keys]),
            "target_count": len([k for k in tgt_entries if k not in skip_keys]),
            "mismatches": mismatch[:50], "mismatch_count": len(mismatch),
            "extra_count": len(extras), "extra_sample": extras[:20]}


def tree_stats(root, ex):
    files = dirs = links = 0
    size = 0
    if not os.path.isdir(root):
        return {"files": 0, "dirs": 0, "links": 0, "bytes": 0}
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        rel_dir = os.path.relpath(dirpath, root)
        if rel_dir == ".":
            rel_dir = ""
        kept = []
        for d in dirnames:
            rel = os.path.join(rel_dir, d) if rel_dir else d
            if _excluded_rel(rel, ex):
                continue
            if os.path.islink(os.path.join(dirpath, d)):
                links += 1
                continue
            dirs += 1
            kept.append(d)
        dirnames[:] = kept
        for name in filenames:
            rel = os.path.join(rel_dir, name) if rel_dir else name
            if _excluded_rel(rel, ex):
                continue
            p = os.path.join(dirpath, name)
            try:
                st = os.lstat(p)
            except OSError:
                continue
            if stat.S_ISLNK(st.st_mode):
                links += 1
            elif stat.S_ISREG(st.st_mode):
                files += 1
                size += st.st_size
    return {"files": files, "dirs": dirs, "links": links, "bytes": size}


def quick_tree_state(cfg, pairs, ext_copies=None, at_rest_path=None):
    """Metadata snapshot for detecting writes/new data before rollback."""
    out = {}
    for p in pairs:
        root = os.path.join(cfg["target_data"], p["dst"])
        if not os.path.isdir(root):
            continue
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            rel_dir = os.path.relpath(dirpath, root)
            if rel_dir == ".":
                rel_dir = ""
            for name in list(dirnames) + list(filenames):
                rel = os.path.join(rel_dir, name) if rel_dir else name
                path = os.path.join(dirpath, name)
                try:
                    st = os.lstat(path)
                except OSError:
                    continue
                key = "data:" + p["dst"] + "/" + rel.replace(os.sep, "/")
                if stat.S_ISLNK(st.st_mode):
                    out[key] = ["l", os.readlink(path)]
                elif stat.S_ISREG(st.st_mode):
                    out[key] = ["f", st.st_size, st.st_mtime_ns]
            dirnames[:] = [d for d in dirnames if not os.path.islink(os.path.join(dirpath, d))]
    for i, cp in enumerate(ext_copies or []):
        dst = cp["dst"]
        if os.path.isfile(dst):
            st = os.lstat(dst)
            out[f"ext:{i}"] = ["f", st.st_size, st.st_mtime_ns]
        elif os.path.isdir(dst):
            for dp, dn, fn in os.walk(dst, followlinks=False):
                rd = os.path.relpath(dp, dst)
                if rd == ".":
                    rd = ""
                for n in fn:
                    path = os.path.join(dp, n)
                    rel = os.path.join(rd, n) if rd else n
                    try:
                        st = os.lstat(path)
                    except OSError:
                        continue
                    key = f"ext:{i}/" + rel.replace(os.sep, "/")
                    if stat.S_ISLNK(st.st_mode):
                        out[key] = ["l", os.readlink(path)]
                    else:
                        out[key] = ["f", st.st_size, st.st_mtime_ns]
    if at_rest_path and os.path.isfile(at_rest_path):
        st = os.lstat(at_rest_path)
        out["at-rest"] = ["f", st.st_size, st.st_mtime_ns]
    return out


def count_target_files(cfg, pairs, em):
    n = 0
    for p in pairs:
        root = os.path.join(cfg["target_data"], p["dst"])
        if not os.path.isdir(root):
            continue
        for dp, dn, fn in os.walk(root, followlinks=False):
            rd = os.path.relpath(dp, root)
            if rd == ".":
                rd = ""
            ex = pair_excludes(em, p["dst"], True)
            dn[:] = [d for d in dn if not _excluded_rel(
                os.path.join(rd, d) if rd else d, ex)
                and not os.path.islink(os.path.join(dp, d))]
            for f in fn:
                rel = os.path.join(rd, f) if rd else f
                if _excluded_rel(rel, ex):
                    continue
                n += 1
    return n


def running_automation_state(source_db):
    if not os.path.isfile(source_db):
        return 0
    try:
        conn = sqlite_ro(source_db)
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        if "automation_runtime_state" not in tables:
            return 0
        cols = {r[1] for r in conn.execute(
            'PRAGMA table_info("automation_runtime_state")')}
        for name in ("running", "is_running"):
            if name in cols:
                row = conn.execute(
                    'SELECT COUNT(*) FROM "automation_runtime_state" WHERE "' +
                    name + '" != 0').fetchone()
                return int(row[0] or 0)
    except Exception:
        pass
    return 0


def analyze(cfg, resume_state=None):
    D = cfg["target_data"]
    S = cfg["source_home"]
    pairs = cfg["pairs"]
    errors, warnings = [], []
    for p in pairs:
        p["exists"] = os.path.isdir(p["src"])
    try:
        em, exclude_summary, _ = resolve_excludes(cfg, pairs)
    except MigrationError as exc:
        em, exclude_summary = {}, []
        errors.append(str(exc))
    extras = extra_candidates(cfg, pairs)
    source_db = os.path.join(S, ".workbuddy", "workbuddy.db")
    db_exists = os.path.isfile(source_db)
    db_counts, db_check = {}, {"ok": False, "detail": "missing"}
    if not db_exists:
        errors.append(f"源数据库不存在: {source_db}")
    else:
        try:
            db_counts = sqlite_counts(source_db)
            ok, detail = sqlite_quick_check(source_db)
            db_check = {"ok": ok, "detail": detail}
            if not ok:
                errors.append(f"源数据库 quick_check 失败: {detail}")
        except Exception as exc:
            errors.append(f"读取源数据库失败: {exc}")
    if not os.path.isdir(cfg.get("res_root", "")):
        errors.append(f"重写资源目录不存在: {cfg.get('res_root')}")
    elif not readable_by(cfg["service_uid"], cfg["service_gid"],
                         set(cfg["service_groups"]), cfg["res_root"], True):
        errors.append(f"重写资源目录服务用户不可读: {cfg['res_root']}")
    # external copies planned from CLI flags
    copy_actions = []
    for raw in cfg.get("copy_external") or []:
        srcp = expand(raw)
        dstp = copy_dest(cfg, srcp)
        if inside(srcp, S) or inside(S, srcp):
            errors.append(f"--copy-external 不应位于旧 home 内: {srcp}")
        if inside(srcp, D) or inside(D, srcp):
            errors.append(f"--copy-external 不应来自目标目录: {srcp}")
        if not os.path.lexists(srcp):
            errors.append(f"--copy-external 源不存在: {srcp}")
        copy_actions.append({"src": srcp, "dst": dstp})
    try:
        extra_maps = build_extra_mappings(cfg, pairs, copy_actions)
        mapping = RW.build_map(D, cfg.get("res_root", ""), home_prefix=S,
                               extra_mappings=extra_maps)
    except MigrationError as exc:
        errors.append(str(exc))
        mapping = []
    cfg["_mapping"] = mapping
    # target existing data
    target_existing = count_target_files(cfg, pairs, em)
    if target_existing and not cfg.get("merge_existing") and resume_state is None:
        errors.append(f"目标目录已有 {target_existing} 个文件；确认覆盖/合并需 --merge-existing")
    old_procs, new_procs = scan_processes(cfg)
    if old_procs and not cfg.get("stop_legacy"):
        errors.append(f"检测到旧 WorkBuddy 进程仍在运行 ({len(old_procs)})；需 --stop-legacy 或先手动停止")
    if new_procs:
        warnings.append(f"检测到新 WorkBuddy 相关进程 {len(new_procs)} 个（apply 将尝试用 cmd/main stop 停止）")
    autostart = scan_autostart(cfg, pairs)
    if autostart:
        if cfg.get("allow_autostart"):
            warnings.append(f"检测到旧自启动钩子 {len(autostart)} 个，按 --allow-autostart 保留")
        elif cfg.get("disable_autostart"):
            for h in autostart:
                if h["kind"] != "file":
                    errors.append(f"自启动条目无法自动禁用（需手动处理）: {h['path']}")
                elif not os.access(os.path.dirname(h["path"].split(":")[0]) or ".", os.W_OK):
                    errors.append(f"自启动文件不可写，无法禁用: {h['path']}")
        else:
            errors.append(f"检测到旧 WorkBuddy 自启动钩子 {len(autostart)} 个；需 --disable-autostart 或 --allow-autostart")
    try:
        running_auto = running_automation_state(source_db)
    except Exception:
        running_auto = 0
    if running_auto and not cfg.get("allow_running_automation") and resume_state is None:
        errors.append(f"检测到 {running_auto} 个 running 的自动化状态；需 --allow-running-automation")
    at_rest = analyze_at_rest(cfg)
    errors.extend(at_rest["errors"])
    warnings.extend(at_rest["warnings"])
    external = analyze_external(cfg, pairs, em, mapping, copy_actions,
                                existing_copies=(resume_state or {}).get("installed_external", []))
    errors.extend(external["errors"])
    warnings.extend(external["warnings"])
    # stats and dry rewrite counts
    pair_stats = []
    total_files = total_bytes = 0
    for p in pairs:
        if not p["exists"]:
            pair_stats.append({"dst": p["dst"], "exists": False, "files": 0, "bytes": 0})
            continue
        st = tree_stats(p["src"], pair_excludes(em, p["dst"], True))
        total_files += st["files"] + st["links"]
        total_bytes += st["bytes"]
        pair_stats.append({"dst": p["dst"], "exists": True, **st})
    # exclude sessions count check
    sessions_target = os.path.join(D, ".workbuddy", "workspace", "sessions")
    if not cfg.get("include_workspace_sessions") and os.path.exists(sessions_target) and resume_state is None:
        warnings.append("目标已存在 .workbuddy/workspace/sessions（默认不会迁移/清理）")
    db_dry = {"db_error": None, "changes": {}, "hits": 0, "prompt_hits": 0}
    if db_exists and mapping:
        try:
            r = RW.rewrite_db(source_db, mapping, False,
                              rewrite_prompts=bool(cfg.get("rewrite_prompts")))
            if r.get("error"):
                db_dry["db_error"] = r.get("error")
            db_dry["changes"] = r.get("changes", {}) or {}
            db_dry["hits"] = sum(int(x) for x in (r.get("changes") or {}).values())
            db_dry["prompt_hits"] = int(r.get("prompt_hits", 0) or 0)
        except Exception as exc:
            db_dry["db_error"] = str(exc)
    json_dry = {"files": 0, "hits": 0, "unhandled": 0}
    if mapping and db_exists:
        try:
            for jp in source_json_files(cfg, pairs, em):
                try:
                    with open(jp, "r", encoding="utf-8") as fh:
                        text = fh.read()
                except (OSError, UnicodeDecodeError):
                    continue
                json_dry["files"] += 1
                try:
                    new_text, count, ok = RW.rewrite_json_text(
                        text, mapping, embedded=True)
                except Exception:
                    continue
                json_dry["hits"] += count
                if count and RW.count_generic_prefix_hits(new_text, mapping):
                    json_dry["unhandled"] += 1
        except Exception as exc:
            warnings.append(f"dry-run JSON 扫描异常: {exc}")
    report = {
        "mode": cfg.get("mode", "preflight") + (" (resume)" if resume_state else ""),
        "timestamp": now(),
        "source_home": S, "target_data": D, "layout": cfg["layout"],
        "source_type": cfg.get("source_type"), "service_user":
            f"{cfg['service_user']}:{cfg['service_group']}",
        "res_root": cfg.get("res_root"),
        "include_workspace_sessions": bool(cfg.get("include_workspace_sessions")),
        "include_extras": bool(cfg.get("include_extras")),
        "pairs": [{"src": p["src"], "dst": p["dst"], "exists": p.get("exists", False)}
                  for p in pairs],
        "pair_stats": pair_stats,
        "source_files": total_files, "source_bytes": total_bytes,
        "source_db": {"path": source_db, "exists": db_exists,
                      "integrity_ok": db_check.get("ok"),
                      "quick_check": db_check.get("detail"),
                      "table_counts": db_counts,
                      "table_count": len(db_counts)},
        "excludes": exclude_summary,
        "extra_candidates": extras,
        "target_existing_files": target_existing,
        "merge_existing": bool(cfg.get("merge_existing")),
        "old_processes": old_procs, "new_processes": new_procs,
        "autostart": autostart,
        "running_automation": running_auto,
        "listening_ports": listening_ports(),
        "disk": {"target": disk_info(D), "source": disk_info(S)},
        "at_rest": {k: v for k, v in at_rest.items() if k not in ("errors", "warnings")},
        "external": {"refs_count": external["refs_count"],
                     "actions": external["actions"],
                     "unresolved": external["unresolved"],
                     "warnings": external["warnings"]},
        "rewrite_preflight": {"db": db_dry, "json": json_dry},
        "warnings": warnings, "errors": errors,
    }
    return {
        "cfg": cfg, "pairs": pairs, "excludes": em,
        "exclude_summary": exclude_summary, "extras": extras,
        "copy_actions": copy_actions, "external": external,
        "at_rest": at_rest, "mapping": mapping,
        "old_processes": old_procs, "new_processes": new_procs,
        "autostart": autostart, "report": report,
        "warnings": warnings, "errors": errors,
        "source_db": source_db, "db_counts": db_counts,
        "target_existing": target_existing,
    }


def emit_report(report, manifest_path=None, stdout=True):
    if manifest_path:
        path = expand(manifest_path)
        write_json_atomic(path, report, 0o600)
        log(f"manifest 写入: {path}")
    if stdout:
        print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))


# --------------------------------------------------------------------------
# apply: processes, backups, copy, rewrite, chown, at-rest
# --------------------------------------------------------------------------

CRED_RE = re.compile(
    r"(?i)(^|[._-])(credential(s)?|token(s)?|secret(s)?|oauth[._-]?[a-z0-9_-]*|"
    r"auth|login|cookie(s)?|api[_-]?key(s)?)([._-]|$)")
CRED_EXT = {"", ".json", ".txt", ".dat", ".pem", ".key", ".yaml", ".yml",
            ".toml", ".ini", ".cfg", ".conf"}


def append_log(cfg, msg):
    try:
        p = os.path.join(cfg["target_data"], "logs", "workbuddy-migrate.log")
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "a", encoding="utf-8") as fh:
            fh.write(f"[{now()}] {msg}\n")
    except OSError:
        pass


def save_state(cfg, state, stage=None):
    if stage:
        state["stage"] = stage
    state["updated_at"] = now()
    path = state_path(cfg)
    write_json_atomic(path, state, 0o600)


def migration_dir(cfg):
    return os.path.join(cfg["target_data"], "migration")


def _wait_gone(scanner, timeout):
    end = time.time() + timeout
    while time.time() < end:
        if not scanner():
            return True
        time.sleep(0.25)
    return not scanner()


def stop_legacy_processes(cfg):
    old, _ = scan_processes(cfg)
    if not old:
        return 0
    for p in old:
        try:
            os.kill(p["pid"], signal.SIGTERM)
        except OSError:
            pass
    def old_left():
        return scan_processes(cfg)[0]
    if not _wait_gone(old_left, 8):
        for p in old_left():
            try:
                os.kill(p["pid"], signal.SIGKILL)
            except OSError:
                pass
        _wait_gone(old_left, 3)
    left = old_left()
    if left:
        raise MigrationError(
            "无法停止旧 WorkBuddy 进程（请用 root 或手动停止）: " +
            ", ".join(str(p["pid"]) for p in left[:10]))
    return len(old)


def stop_new_app_processes(cfg):
    _, new = scan_processes(cfg)
    if not new:
        return 0
    main = os.path.join(cfg["target_data"], "cmd", "main")
    if os.path.isfile(main):
        try:
            subprocess.run([main, "stop"], stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=30, check=False)
        except Exception:
            pass
    def new_left():
        return scan_processes(cfg)[1]
    if not _wait_gone(new_left, 8):
        for p in new_left():
            try:
                os.kill(p["pid"], signal.SIGTERM)
            except OSError:
                pass
        if not _wait_gone(new_left, 5):
            for p in new_left():
                try:
                    os.kill(p["pid"], signal.SIGKILL)
                except OSError:
                    pass
            _wait_gone(new_left, 2)
    left = new_left()
    if left:
        raise MigrationError(
            "无法停止当前 WorkBuddy 相关进程（请先在应用中心停止）: " +
            ", ".join(str(p["pid"]) for p in left[:10]))
    return len(new)


def disable_autostart_entries(cfg, hits, state):
    if cfg.get("allow_autostart"):
        return []
    base = os.path.join(migration_dir(cfg), "disabled-autostart")
    for i, h in enumerate(hits):
        if h.get("kind") != "file":
            continue
        path = h["path"]
        if not os.path.lexists(path):
            continue
        entry = next((x for x in state.get("autostart_disabled", [])
                      if x["path"] == path), None)
        if entry:
            continue
        os.makedirs(base, exist_ok=True)
        stored = os.path.join(base, f"{len(state.get('autostart_disabled', [])):02d}-"
                              + os.path.basename(path))
        if os.path.lexists(stored):
            raise MigrationError(f"自启动备份目标已存在: {stored}")
        shutil.move(path, stored)
        state.setdefault("autostart_disabled", []).append(
            {"path": path, "stored": stored, "kind": "file"})
        save_state(cfg, state)
    return state.get("autostart_disabled", [])


def backup_pairs(cfg, pairs, state):
    D = cfg["target_data"]
    mig = migration_dir(cfg)
    backups = state.setdefault("backups", [])
    done = {b["dst"] for b in backups}
    for p in pairs:
        dst_rel = p["dst"]
        if dst_rel in done:
            continue
        tgt = os.path.join(D, dst_rel)
        if not os.path.lexists(tgt):
            continue
        bdir = os.path.join(mig, "backup", "pairs", dst_rel + ".bak")
        if os.path.lexists(bdir):
            if not os.path.lexists(tgt):
                # crash after move before state save: adopt the backup
                backups.append({"dst": dst_rel,
                                "path": os.path.relpath(bdir, D)})
                save_state(cfg, state)
                continue
            raise MigrationError(f"迁移备份已存在且目标仍存在: {bdir}")
        os.makedirs(os.path.dirname(bdir), exist_ok=True)
        if os.path.islink(tgt) or not os.path.isdir(tgt):
            raise MigrationError(f"目标数据路径类型异常: {tgt}")
        shutil.move(tgt, bdir)
        backups.append({"dst": dst_rel, "path": os.path.relpath(bdir, D)})
        save_state(cfg, state)
        done.add(dst_rel)
    return backups


def copy_pairs_data(cfg, an_or_state, state):
    """rsync every source pair (with excludes) then install DB snapshot."""
    D = cfg["target_data"]
    pairs = cfg["pairs"]
    em, _, _ = resolve_excludes(cfg, pairs)
    mig = migration_dir(cfg)
    os.makedirs(mig, exist_ok=True)
    source_db = os.path.join(cfg["source_home"], ".workbuddy", "workbuddy.db")
    snap = state.get("db_snapshot") or os.path.join(mig, "db-before.sqlite")
    if not os.path.isfile(source_db):
        raise MigrationError(f"源数据库不存在: {source_db}")
    if not os.path.isfile(snap):
        sqlite_backup(source_db, snap)
        state["db_snapshot"] = snap
        save_state(cfg, state)
    for p in pairs:
        tgt = os.path.join(D, p["dst"])
        if os.path.lexists(tgt):
            if os.path.islink(tgt) or not os.path.isdir(tgt):
                raise MigrationError(f"目标路径类型异常（无法清空重写）: {tgt}")
            shutil.rmtree(tgt)
        if p.get("exists", os.path.isdir(p["src"])):
            ex = pair_excludes(em, p["dst"], True)
            # JSON rewriter backups are regenerated, never copied from a prior run
            rsync_tree(p["src"], tgt, ex + ["*.bak-pathrewrite", "*.rewrite.tmp"])
    # Install a consistent snapshot of workbuddy.db (excluded from rsync).
    if pair_by_dst(pairs, ".workbuddy") is not None:
        target_db = os.path.join(D, ".workbuddy", "workbuddy.db")
        os.makedirs(os.path.dirname(target_db), exist_ok=True)
        shutil.copyfile(snap, target_db)
        os.chmod(target_db, 0o600)
        for suf in ("-wal", "-shm", "-journal"):
            sp = target_db + suf
            if os.path.lexists(sp):
                os.remove(sp)
        state["source_db_installed"] = True
        save_state(cfg, state)


def install_external_copies(cfg, copy_actions, state):
    installed = state.setdefault("installed_external", [])
    D = cfg["target_data"]
    for a in copy_actions:
        src, dst = a["src"], a["dst"]
        if dst in installed:
            continue
        if not inside(dst, D):
            raise MigrationError(f"外部路径复制目标不在迁移目录内: {dst}")
        if os.path.lexists(dst):
            # An unrecorded destination is from an interrupted copy or a collision;
            # never overwrite something that existed before the migration.
            if os.path.isdir(dst) and not os.path.islink(dst):
                shutil.rmtree(dst)
            else:
                os.unlink(dst)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        if os.path.isdir(src):
            rsync_tree(src, dst, [])
        elif os.path.isfile(src):
            shutil.copy2(src, dst)
        else:
            raise MigrationError(f"无法复制外部路径（类型不支持）: {src}")
        installed.append(dst)
        save_state(cfg, state)
    return installed


def install_at_rest(cfg, at_rest_state, state):
    D = cfg["target_data"]
    tgt = os.path.join(D, AT_REST_REL)
    action = at_rest_state.get("action")
    mig = migration_dir(cfg)
    if action == "install":
        src = at_rest_state.get("source")
        if not src or not os.path.isfile(src):
            raise MigrationError(f"at-rest 源不存在: {src}")
        os.makedirs(os.path.dirname(tgt), exist_ok=True)
        if os.path.lexists(tgt):
            bdir = os.path.join(mig, "backup", "at-rest-logger.bak")
            os.makedirs(os.path.dirname(bdir), exist_ok=True)
            if not os.path.lexists(bdir):
                shutil.copy2(tgt, bdir)
                state["at_rest_backup"] = bdir
                save_state(cfg, state)
        shutil.copy2(src, tgt)
    elif action == "preserve":
        if not os.path.isfile(tgt):
            raise MigrationError(f"待保留的 at-rest 文件不存在: {tgt}")
    elif action == "missing":
        pass
    else:
        raise MigrationError(f"at-rest 状态无法执行: {action}")
    if os.path.isfile(tgt):
        try:
            os.chmod(tgt, 0o600)
        except OSError as exc:
            raise MigrationError(f"设置 at-rest 权限失败: {exc}")
        state["at_rest_sha256"] = sha256_file(tgt)
        state["at_rest_path"] = tgt
        save_state(cfg, state)


def pair_files(cfg, pairs):
    for p in pairs:
        root = os.path.join(cfg["target_data"], p["dst"])
        if not os.path.isdir(root):
            continue
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            dirnames[:] = [d for d in dirnames
                           if not os.path.islink(os.path.join(dirpath, d))
                           and d != ".git"]
            for name in filenames:
                path = os.path.join(dirpath, name)
                yield path, name


def credential_candidates(cfg, pairs):
    out = []
    for path, name in pair_files(cfg, pairs):
        if name.endswith(".bak-pathrewrite") or name.endswith(".rewrite.tmp"):
            continue
        ext = os.path.splitext(name)[1].lower()
        if ext not in CRED_EXT:
            continue
        if not CRED_RE.search(name):
            continue
        try:
            st = os.lstat(path)
        except OSError:
            continue
        if stat.S_ISREG(st.st_mode):
            out.append(path)
    return out


def chown_and_secure(cfg, pairs, copy_actions, state):
    D = cfg["target_data"]
    uid, gid = cfg["service_uid"], cfg["service_gid"]
    groups = set(cfg["service_groups"])
    errors = []
    for p in pairs:
        root = os.path.join(D, p["dst"])
        if os.path.lexists(root):
            chown_tree(root, uid, gid, errors=errors)
    installed = state.get("installed_external", [])
    for dst in installed:
        if os.path.lexists(dst):
            chown_tree(dst, uid, gid, errors=errors)
    # Legacy snapshots can have owner-less modes (e.g. 000); normalize after chown.
    for p in pairs:
        root = os.path.join(D, p["dst"])
        if os.path.lexists(root):
            ensure_owner_access_tree(root, errors)
    for dst in installed:
        if os.path.lexists(dst):
            ensure_owner_access_tree(dst, errors)
    at_rest_path = os.path.join(D, AT_REST_REL)
    if os.path.lexists(at_rest_path):
        try:
            os.lchown(at_rest_path, uid, gid)
        except OSError as exc:
            errors.append(f"chown {at_rest_path}: {exc}")
    if errors:
        raise MigrationError("chown 失败: " + "; ".join(errors[:10]))
    for path in credential_candidates(cfg, pairs):
        try:
            os.chmod(path, 0o600)
        except OSError as exc:
            errors.append(f"chmod 600 {path}: {exc}")
    if errors:
        raise MigrationError("设置凭据权限失败: " + "; ".join(errors[:10]))
    if not readable_by(uid, gid, groups, D, True):
        raise MigrationError(f"目标数据目录对服务用户不可读/不可进入: {D}")
    return {"chowned": True, "credentials_600": True}


def ensure_owner_access_tree(root, errors=None):
    """Add owner read (files) / r-x (dirs) bits where legacy data had mode 000.

    Some old WorkBuddy snapshots (e.g. .workbuddy/file-history/*/@v2) are
    stored with mode 000 even though the app user owns them; after chown the
    service user still cannot read them.  Normalize only the owner bits and
    preserve every other mode bit.
    """
    fixed = 0
    if not os.path.lexists(root) or os.path.islink(root):
        return fixed
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = [d for d in dirnames
                       if not os.path.islink(os.path.join(dirpath, d))]
        for path in [dirpath] + [os.path.join(dirpath, n) for n in
                                 list(dirnames) + list(filenames)]:
            try:
                st = os.lstat(path)
            except OSError:
                continue
            if stat.S_ISLNK(st.st_mode):
                continue
            if stat.S_ISDIR(st.st_mode):
                need = 0o500
            elif stat.S_ISREG(st.st_mode):
                need = 0o400
            else:
                continue
            mode = stat.S_IMODE(st.st_mode)
            if (mode & need) != need:
                try:
                    os.chmod(path, mode | need)
                    fixed += 1
                except OSError as exc:
                    if errors is not None:
                        errors.append(f"chmod {path}: {exc}")
    return fixed


def tree_access_check(cfg, roots):
    """Return list of paths whose owner bits deny the service user."""
    uid, gid, groups = cfg["service_uid"], cfg["service_gid"], set(cfg["service_groups"])
    out = []
    for root in roots:
        if not os.path.lexists(root):
            continue
        if not readable_by(uid, gid, groups, root, True):
            out.append(root)
            continue
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            dirnames[:] = [d for d in dirnames if not os.path.islink(os.path.join(dirpath, d))]
            for name in list(dirnames) + list(filenames):
                p = os.path.join(dirpath, name)
                try:
                    st = os.lstat(p)
                except OSError:
                    continue
                if stat.S_ISLNK(st.st_mode):
                    continue
                if st.st_uid != uid or st.st_gid != gid:
                    out.append(p + " (owner)")
                    continue
                need = 0o500 if stat.S_ISDIR(st.st_mode) else 0o400
                if (st.st_mode & need) != need:
                    out.append(p + " (mode)")
                if len(out) >= 20:
                    return out
    return out


def verify_all(cfg, state, pairs=None, em=None):
    D = cfg["target_data"]
    S = cfg["source_home"]
    pairs = pairs or cfg["pairs"]
    errors, warnings = [], []
    if em is None:
        em, _, _ = resolve_excludes(cfg, pairs)
    mapping = RW.build_map(D, cfg.get("res_root", ""), home_prefix=S,
                           extra_mappings=build_extra_mappings(
                               cfg, pairs, state.get("copy_actions", [])))
    # ---- database ----
    src_db = os.path.join(S, ".workbuddy", "workbuddy.db")
    tgt_db = os.path.join(D, ".workbuddy", "workbuddy.db")
    src_counts = (state.get("report", {}).get("source_db", {})
                  .get("table_counts", {}))
    db_verify = {"quick_check": None, "counts_match": False,
                 "content_ok": False, "residual": None, "prompt_hits": None,
                 "issues": []}
    counts = {}
    if not os.path.isfile(tgt_db):
        errors.append(f"目标数据库不存在: {tgt_db}")
    else:
        try:
            qok, qdetail = sqlite_quick_check(tgt_db)
            db_verify["quick_check"] = qdetail
            if not qok:
                errors.append(f"目标数据库 quick_check 失败: {qdetail}")
            counts = sqlite_counts(tgt_db)
            db_verify["counts"] = counts
            if src_counts and counts != src_counts:
                diff = {k: (src_counts.get(k), counts.get(k))
                        for k in set(src_counts) | set(counts)
                        if src_counts.get(k) != counts.get(k)}
                db_verify["issues"].append(f"table counts differ: {diff}")
                errors.append("目标数据库表行数与源不一致: " + str(diff))
            else:
                db_verify["counts_match"] = bool(src_counts) or not src_counts
                if src_counts and counts == src_counts:
                    db_verify["counts_match"] = True
            dry = RW.rewrite_db(tgt_db, mapping, False, verbose=False,
                                rewrite_prompts=bool(cfg.get("rewrite_prompts")))
            if dry.get("error"):
                errors.append(f"目标数据库复查失败: {dry['error']}")
            else:
                residual = sum(int(v) for v in (dry.get("changes") or {}).values())
                db_verify["residual"] = residual
                db_verify["prompt_hits"] = int(dry.get("prompt_hits", 0) or 0)
                if residual:
                    db_verify["issues"].append(f"unresolved old-home values: {residual}")
                    errors.append(f"目标数据库仍有 {residual} 处旧路径未改写")
                if not cfg.get("rewrite_prompts") and db_verify["prompt_hits"]:
                    warnings.append(
                        f"automations.prompt 中仍有 {db_verify['prompt_hits']} 处旧路径"
                        "（默认不批量改历史提示词）")
            val = RW.validate_db_content(tgt_db)
            db_verify["content_ok"] = bool(val.get("ok"))
            db_verify["content_issues"] = val.get("issues", [])[:10]
            if not val.get("ok"):
                errors.append("目标数据库内容校验失败: " +
                              "; ".join(map(str, val.get("issues", [])[:5])))
        except Exception as exc:
            errors.append(f"目标数据库校验异常: {exc}")
    # ---- JSON / registries ----
    try:
        jres = RW.scan_json_files(D, mapping, False)
        json_verify = {"files": jres.get("files", []),
                       "hits": jres.get("hits", 0),
                       "unhandled": jres.get("unhandled", [])[:20]}
        if json_verify["hits"]:
            errors.append(f"JSON 仍有 {json_verify['hits']} 处旧路径")
        if json_verify["unhandled"]:
            errors.append(f"JSON 存在 {len(json_verify['unhandled'])} 个未处理前缀")
        pres = RW.scan_plugin_registries(D, mapping, False)
        plugin_verify = {"files": pres.get("files", []), "hits": pres.get("hits", 0)}
        if plugin_verify["hits"]:
            errors.append(f"插件注册表仍有 {plugin_verify['hits']} 处旧路径")
    except Exception as exc:
        errors.append(f"JSON/插件注册表校验异常: {exc}")
        json_verify = {"error": str(exc)}
        plugin_verify = {}
    # ---- manifest / file tree ----
    manifest_verify = {"source_count": 0, "target_count": 0,
                       "rewritten": 0, "missing": 0, "mismatch": 0,
                       "unexpected_extra": 0, "sample": []}
    try:
        sm = tree_manifest(cfg, "source", pairs, em)
        tm = tree_manifest(cfg, "target", pairs, em)
        rewritten = []
        missing, mismatch = [], []
        for k, se in sm.items():
            te = tm.get(k)
            if te is None:
                missing.append({"key": k, "issue": "missing in target"})
                continue
            if se == te:
                continue
            bkey = k + ".bak-pathrewrite"
            b = tm.get(bkey)
            if sc_ok(se, te, b):
                rewritten.append(k)
            else:
                mismatch.append({"key": k, "source": se.get("t"),
                                 "target": te.get("t"),
                                 "source_size": se.get("size"),
                                 "target_size": te.get("size")})
        backup_keys = {k + ".bak-pathrewrite" for k in rewritten}
        extras = [k for k in tm
                  if k not in sm and k not in backup_keys]
        manifest_verify.update({
            "source_count": len(sm), "target_count": len(tm),
            "rewritten": len(rewritten), "missing": len(missing),
            "mismatch": len(mismatch), "unexpected_extra": len(extras),
            "sample": (missing + mismatch)[:20],
        })
        if missing:
            errors.append(f"迁移文件缺失 {len(missing)} 个，例: {missing[:3]}")
        if mismatch:
            errors.append(f"迁移文件 SHA/类型不一致 {len(mismatch)} 个，例: {mismatch[:3]}")
        if extras:
            errors.append(f"目标存在非迁移文件 {len(extras)} 个，例: {extras[:5]}")
        # default exclusion must hold
        if not cfg.get("include_workspace_sessions"):
            sess = os.path.join(D, ".workbuddy", "workspace", "sessions")
            if os.path.isdir(sess):
                n = sum(len(fns) for _, _, fns in os.walk(sess, followlinks=False))
                if n:
                    errors.append(f"默认不应迁移 workspace/sessions，但目标有 {n} 个文件")
    except Exception as exc:
        errors.append(f"迁移文件清单校验异常: {exc}")
    # ---- at-rest ----
    at_rest_path = os.path.join(D, AT_REST_REL)
    at_rest_state = state.get("at_rest", {})
    at_rest_verify = {"path": at_rest_path, "exists": os.path.isfile(at_rest_path),
                      "sha256": None, "action": at_rest_state.get("action")}
    if at_rest_state.get("action") == "missing":
        if at_rest_verify["exists"]:
            warnings.append("允许缺失 at-rest，但目标文件存在（可能原本已有）")
    else:
        if not os.path.isfile(at_rest_path):
            errors.append(f"目标 at-rest 文件缺失: {at_rest_path}")
        else:
            at_rest_verify["sha256"] = sha256_file(at_rest_path)
            want = state.get("at_rest_sha256")
            if want and at_rest_verify["sha256"] != want:
                errors.append("at-rest 内容与迁移写入时不一致")
            try:
                mode = os.stat(at_rest_path).st_mode & 0o777
                at_rest_verify["mode"] = oct(mode)
                if mode & 0o077:
                    errors.append(f"at-rest 权限过宽: {oct(mode)}")
            except OSError:
                pass
    # ---- ownership / access / credentials ----
    roots = [os.path.join(D, p["dst"]) for p in pairs]
    roots += list(state.get("installed_external", []))
    if at_rest_verify["exists"]:
        roots.append(at_rest_path)
    owner_errors = []
    for r in roots:
        if not os.path.lexists(r):
            continue
        if os.path.islink(r):
            try:
                st = os.lstat(r)
                if st.st_uid != cfg["service_uid"] or st.st_gid != cfg["service_gid"]:
                    owner_errors.append(r)
            except OSError:
                pass
            continue
        owner_errors += walk_owned_errors(r, cfg["service_uid"], cfg["service_gid"])
        try:
            st = os.lstat(r)
            if st.st_uid != cfg["service_uid"] or st.st_gid != cfg["service_gid"]:
                owner_errors.append(r)
        except OSError:
            pass
        if len(owner_errors) >= 20:
            break
    if owner_errors:
        errors.append("目标存在非服务用户所有的文件: " + ", ".join(owner_errors[:5]))
    access_errors = tree_access_check(cfg, [os.path.join(D, p["dst"]) for p in pairs]
                                      + list(state.get("installed_external", [])))
    if access_errors:
        errors.append("服务用户不可读/不可进入: " + ", ".join(access_errors[:5]))
    cred_bad = []
    for path in credential_candidates(cfg, pairs):
        try:
            if os.stat(path).st_mode & 0o077:
                cred_bad.append(path)
        except OSError:
            pass
    if cred_bad:
        errors.append("凭据文件权限过宽: " + ", ".join(cred_bad[:5]))
    report = {
        "mode": "verify",
        "timestamp": now(),
        "source_home": S, "target_data": D,
        "service_user": f"{cfg['service_user']}:{cfg['service_group']}",
        "db": db_verify, "json": json_verify, "plugin_registry": plugin_verify,
        "files": manifest_verify, "at_rest": at_rest_verify,
        "ownership_errors": owner_errors[:20],
        "access_errors": access_errors[:20],
        "credential_mode_errors": cred_bad[:20],
        "warnings": warnings, "errors": errors,
        "ok": not errors,
    }
    return report


def sc_ok(se, te, bak):
    """True when target file changed only via allow-listed JSON rewrite."""
    if se.get("t") != "f" or te.get("t") != "f" or not bak:
        return False
    return (bak.get("t") == "f" and bak.get("sha256") == se.get("sha256"))


def disk_gate(cfg, pairs, em):
    """Estimate real block usage (64K-cluster aware) plus rewrite headroom."""
    D = cfg["target_data"]
    used = 0
    files = 0
    for p in pairs:
        src = p["src"]
        if not os.path.isdir(src):
            continue
        ex = pair_excludes(em, p["dst"], True)
        for dirpath, dirnames, filenames in os.walk(src, followlinks=False):
            rel_dir = os.path.relpath(dirpath, src)
            if rel_dir == ".":
                rel_dir = ""
            kept = []
            for d in dirnames:
                rel = os.path.join(rel_dir, d) if rel_dir else d
                if _excluded_rel(rel, ex):
                    continue
                if os.path.islink(os.path.join(dirpath, d)):
                    continue
                kept.append(d)
            dirnames[:] = kept
            for name in filenames:
                rel = os.path.join(rel_dir, name) if rel_dir else name
                if _excluded_rel(rel, ex):
                    continue
                path = os.path.join(dirpath, name)
                try:
                    st = os.lstat(path)
                except OSError:
                    continue
                if stat.S_ISLNK(st.st_mode):
                    continue
                if stat.S_ISREG(st.st_mode):
                    files += 1
                    used += st.st_blocks * 512
    snap = os.path.join(cfg["source_home"], ".workbuddy", "workbuddy.db")
    snap_size = os.path.getsize(snap) if os.path.isfile(snap) else 0
    need = int(used * 1.12) + max(64 << 20, files * 4096) + snap_size
    info = disk_info(D)
    free = int(info["free_bytes"])
    return {"ok": free >= need, "free_bytes": free, "needed_bytes": need,
            "source_alloc_bytes": used, "source_files": files,
            "block_size": info["block_size"], "snapshot_bytes": snap_size,
            "detail": f"free={free} need={need} files={files}"}


def rewrite_and_finalize(cfg, pairs, state):
    D = cfg["target_data"]
    S = cfg["source_home"]
    mig = migration_dir(cfg)
    tdb = os.path.join(D, ".workbuddy", "workbuddy.db")
    mapping = RW.build_map(D, cfg.get("res_root", ""), home_prefix=S,
                           extra_mappings=build_extra_mappings(
                               cfg, pairs, state.get("copy_actions", [])))
    prompt_diff = None
    if cfg.get("rewrite_prompts"):
        prompt_diff = os.path.join(mig, "prompt-diff-" + tsname() + ".txt")
    r = RW.rewrite_db(tdb, mapping, True,
                      rewrite_prompts=bool(cfg.get("rewrite_prompts")),
                      prompt_diff=prompt_diff)
    if r.get("error"):
        raise MigrationError(f"数据库写入失败（已回滚事务）: {r['error']}")
    if prompt_diff and os.path.isfile(prompt_diff):
        try:
            os.chmod(prompt_diff, 0o600)
        except OSError:
            pass
    j = RW.scan_json_files(D, mapping, True)
    if j.get("unhandled"):
        raise MigrationError(
            "JSON 文件仍有未处理旧路径前缀: " +
            "; ".join(str(x.get("path")) for x in j["unhandled"][:5]))
    pr = RW.scan_plugin_registries(D, mapping, True)
    install_at_rest(cfg, state.get("at_rest", {}), state)
    chown_res = chown_and_secure(cfg, pairs, state.get("copy_actions", []), state)
    state["rewrite"] = {
        "db_changes": r.get("changes", {}),
        "db_rows_changed": r.get("rows_changed", 0),
        "db_verified_rows": r.get("verified_rows", 0),
        "db_prompt_hits": r.get("prompt_hits", 0),
        "db_prompt_changed": r.get("prompt_changed", 0),
        "json_files": j.get("files", []),
        "json_hits": j.get("hits", 0),
        "plugin_files": pr.get("files", []),
        "plugin_hits": pr.get("hits", 0),
        "prompt_diff": prompt_diff,
        "chown": chown_res,
    }
    state["post_tree"] = quick_tree_state(
        cfg, pairs, state.get("copy_actions", []),
        at_rest_path=os.path.join(D, AT_REST_REL))
    save_state(cfg, state)


def _final_report(cfg, state, ver, mode):
    return {
        "ok": True, "mode": mode, "completed": True, "stage": "verified",
        "timestamp": now(),
        "source_home": cfg["source_home"], "target_data": cfg["target_data"],
        "source_type": state.get("source_type"),
        "include_workspace_sessions": bool(cfg.get("include_workspace_sessions")),
        "include_extras": bool(cfg.get("include_extras")),
        "excludes": state.get("exclude_summary", []),
        "rewrite": state.get("rewrite", {}),
        "db": ver.get("db", {}),
        "files": ver.get("files", {}),
        "json": ver.get("json", {}),
        "plugin_registry": ver.get("plugin_registry", {}),
        "at_rest": ver.get("at_rest", {}),
        "warnings": (state.get("report", {}).get("warnings") or []) +
                    (ver.get("warnings") or []),
        "state_path": os.path.join(cfg["target_data"], "migration", "state.json"),
        "report_path": os.path.join(cfg["target_data"], "migration", "report.json"),
        "completed_at": state.get("completed_at"),
    }


def do_apply(cfg, args, resume_state=None):
    fresh = resume_state is None
    if fresh:
        cfg["mode"] = "apply"
        an = analyze(cfg)
        if an["errors"]:
            if cfg.get("manifest"):
                emit_report(an["report"], manifest_path=cfg.get("manifest"),
                            stdout=False)
            raise MigrationError("迁移预检失败: " + "; ".join(an["errors"][:8]))
        if not cfg.get("yes"):
            raise MigrationError("apply 会写入目标数据；请加 --yes 确认（可先用 --dry-run 预览）")
        gate = disk_gate(cfg, an["pairs"], an["excludes"])
        if not gate["ok"]:
            raise MigrationError("磁盘空间门禁失败: " + gate["detail"])
        D = cfg["target_data"]
        S = cfg["source_home"]
        state_file = os.path.join(D, "migration", "state.json")
        if os.path.exists(state_file):
            raise MigrationError(f"目标已有迁移状态文件，拒绝覆盖: {state_file}（请 --resume 或先 --rollback）")
        mig = migration_dir(cfg)
        os.makedirs(mig, mode=0o700, exist_ok=True)
        pre_dirs = []
        for dp, dns, _fns in os.walk(D, followlinks=False):
            rel = os.path.relpath(dp, D)
            if rel == "." or rel == "migration" or rel.startswith("migration/"):
                continue
            pre_dirs.append(rel.replace(os.sep, "/"))
        pre_dirs.sort()
        at_rest_path = os.path.join(D, AT_REST_REL)
        pre_at_rest = {"exists": os.path.isfile(at_rest_path)}
        if pre_at_rest["exists"]:
            pre_at_rest["mode"] = os.stat(at_rest_path).st_mode & 0o777
        state = {
            "format": 1, "name": "workbuddy-migration", "engine_version": 2,
            "created_at": now(), "updated_at": now(),
            "source_home": S, "target_data": D,
            "layout": cfg["layout"], "source_type": cfg["source_type"],
            "pairs": an["pairs"], "res_root": cfg.get("res_root"),
            "config": {k: cfg.get(k) for k in CONFIG_KEYS},
            "copy_actions": an["copy_actions"],
            "at_rest": an["at_rest"], "pre_at_rest": pre_at_rest,
            "exclude_summary": an["exclude_summary"],
            "report": an["report"], "warnings": an["warnings"],
            "stage": "init", "backups": [], "autostart_disabled": [],
            "installed_external": [], "disk_gate": gate,
            "pre_dirs": pre_dirs,
            "pre_tree": quick_tree_state(cfg, an["pairs"], an["copy_actions"],
                                         at_rest_path=at_rest_path),
        }
        h = os.path.abspath(__file__)
        if os.path.isfile(h):
            state["engine_sha256"] = sha256_file(h)
        save_state(cfg, state, "init")
        pairs = an["pairs"]
        em = an["excludes"]
        copy_actions = an["copy_actions"]
        if cfg.get("manifest"):
            emit_report(an["report"], manifest_path=cfg.get("manifest"), stdout=False)
    else:
        state = resume_state
        cfg = cfg_from_state(state)
        cfg["source_type"] = state.get("source_type", "deb")
        cfg["yes"] = True
        cfg["manifest"] = getattr(args, "manifest", None) or cfg.get("manifest")
        D = cfg["target_data"]
        S = cfg["source_home"]
        pairs = state.get("pairs", [])
        for p in pairs:
            p["exists"] = os.path.isdir(p["src"])
        em, _, _ = resolve_excludes(cfg, pairs)
        copy_actions = state.get("copy_actions", [])
        if not os.path.isdir(S):
            raise MigrationError(f"旧源目录已不存在，无法续跑: {S}")

    stage = state.get("stage", "init")
    if stage == "verified":
        ver = verify_all(cfg, state, pairs, em)
        report = _final_report(cfg, state, ver, "resume")
        report["already_completed"] = True
        print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
        return 0

    if stage in ("init", "backed_up", "copied", "external"):
        mig = migration_dir(cfg)
        os.makedirs(mig, mode=0o700, exist_ok=True)
        if cfg.get("stop_legacy"):
            n_old = stop_legacy_processes(cfg)
            if n_old:
                log(f"已停止旧 WorkBuddy 进程 {n_old} 个")
        stop_new_app_processes(cfg)
        old_left, new_left = scan_processes(cfg)
        if old_left:
            raise MigrationError(
                "旧 WorkBuddy 进程仍在运行，请停止或使用 --stop-legacy: " +
                ", ".join(str(p["pid"]) for p in old_left[:10]))
        if new_left:
            raise MigrationError(
                "新 WorkBuddy 相关进程仍在运行，请先在应用中心停止: " +
                ", ".join(str(p["pid"]) for p in new_left[:10]))
        hits = scan_autostart(cfg, pairs)
        if hits and cfg.get("disable_autostart") and not cfg.get("allow_autostart"):
            before = len(state.get("autostart_disabled", []))
            disable_autostart_entries(cfg, hits, state)
            if len(state.get("autostart_disabled", [])) != before:
                save_state(cfg, state)
        elif hits and not cfg.get("allow_autostart"):
            raise MigrationError("检测到旧自启动项，需 --disable-autostart 或 --allow-autostart")

        if stage == "init":
            backup_pairs(cfg, pairs, state)
            save_state(cfg, state, "backed_up")
            stage = "backed_up"
        if stage == "backed_up":
            copy_pairs_data(cfg, None, state)
            save_state(cfg, state, "copied")
            stage = "copied"
        if stage == "copied":
            install_external_copies(cfg, copy_actions, state)
            save_state(cfg, state, "external")
            stage = "external"
        if stage == "external":
            # On resume, never trust a half-rewritten tree: recopy clean data
            # (external copies and backups are preserved).
            if not fresh:
                copy_pairs_data(cfg, None, state)
            rewrite_and_finalize(cfg, pairs, state)
            save_state(cfg, state, "rewritten")
            stage = "rewritten"

    if stage != "rewritten":
        raise MigrationError(f"未知迁移阶段: {stage}")

    ver = verify_all(cfg, state, pairs, em)
    state["verify"] = ver
    if not ver.get("ok"):
        state["last_verify_errors"] = ver.get("errors", [])
        save_state(cfg, state)
        write_json_atomic(os.path.join(migration_dir(cfg), "verify-failed.json"),
                          ver, 0o600)
        raise MigrationError("迁移校验失败: " + "; ".join(ver.get("errors", [])[:8]))
    state["completed"] = True
    state["completed_at"] = now()
    state.pop("last_verify_errors", None)
    save_state(cfg, state, "verified")
    final = _final_report(cfg, state, ver, "apply" if fresh else "resume")
    write_json_atomic(os.path.join(cfg["target_data"], "migration", "report.json"),
                      final, 0o600)
    append_log(cfg, "迁移完成：verify 全部通过")
    print(json.dumps(final, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


def state_diff(before, after):
    out = []
    for k in sorted(set(before) | set(after)):
        if before.get(k) != after.get(k):
            out.append(k)
            if len(out) >= 20:
                break
    return out


def _remove_path(path, D):
    if not os.path.lexists(path):
        return False
    if not inside(path, D) or os.path.realpath(path) == os.path.realpath(D):
        raise MigrationError(f"拒绝删除目标目录之外的路径: {path}")
    if os.path.islink(path):
        os.unlink(path)
    elif os.path.isdir(path):
        shutil.rmtree(path)
    else:
        os.unlink(path)
    return True


def do_rollback(cfg, state, args=None):
    D = cfg["target_data"]
    S = cfg["source_home"]
    args = args or argparse.Namespace()
    pairs = state.get("pairs", [])
    for p in pairs:
        p["exists"] = os.path.isdir(p["src"])
    em, _, _ = resolve_excludes(cfg, pairs)
    copy_actions = state.get("copy_actions", [])
    force_writes = bool(getattr(args, "force_discard_writes", False))
    force_source = bool(getattr(args, "force_forget_source", False))
    dry = bool(getattr(args, "dry_run", False))
    if state.get("stage") == "rolled_back":
        result = {
            "ok": True, "mode": "rollback-dry-run" if dry else "rollback",
            "stage": "rolled_back", "already_rolled_back": True,
            "timestamp": now(), "source_home": S, "target_data": D,
            "state_path": os.path.join(D, "migration", "state.json"),
        }
        print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
        return 0
    if not os.path.isdir(S) and not force_source:
        raise MigrationError(
            f"旧源目录不存在，默认拒绝回滚（保留证据；确需回滚加 --force-forget-source）: {S}")
    at_rest_path = os.path.join(D, AT_REST_REL)
    pre_ar = state.get("pre_at_rest") or {}
    stage = state.get("stage", "init")
    diffs = []
    if state.get("post_tree") is not None:
        cur = quick_tree_state(cfg, pairs, copy_actions, at_rest_path=at_rest_path)
        diffs = state_diff(state.get("post_tree") or {}, cur)
        if diffs and not force_writes:
            raise MigrationError(
                f"回滚前发现目标数据在迁移后被写入/删除 {len(diffs)} 处（例: {', '.join(diffs[:3])}），"
                "默认拒绝丢弃；请先备份并使用 --force-discard-writes 显式确认")
    backups = state.get("backups", [])
    backup_abs = {}
    for b in backups:
        bp = os.path.join(D, b["path"])
        if not inside(bp, D) or not os.path.lexists(bp):
            raise MigrationError(f"回滚备份缺失: {bp}")
        backup_abs[b["dst"]] = bp
    for a in state.get("autostart_disabled", []):
        if not os.path.lexists(a["stored"]):
            raise MigrationError(f"回滚自启动备份缺失: {a['stored']}")
        if os.path.lexists(a["path"]) and not force_writes:
            raise MigrationError(
                f"自启动路径已被重新创建，默认拒绝覆盖: {a['path']}（--force-discard-writes）")
    # From here on we mutate the target. With --dry-run only report the plan.
    if dry:
        result = {
            "ok": True, "mode": "rollback-dry-run", "stage": stage,
            "timestamp": now(), "source_home": S, "target_data": D,
            "would_restore_pairs": sorted(backup_abs.keys()),
            "would_remove_new_pairs": sorted(
                p["dst"] for p in pairs if p["dst"] not in backup_abs
                and stage in ("backed_up", "copied", "external", "rewritten", "verified")),
            "would_remove_external": sorted(
                a.get("dst") for a in copy_actions if a.get("dst")),
            "would_discard_writes": diffs if force_writes else [],
            "would_restore_autostart": [a["path"] for a in state.get("autostart_disabled", [])],
            "at_rest_pre": pre_ar,
            "state_path": os.path.join(D, "migration", "state.json"),
        }
        print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
        return 0
    stop_new_app_processes(cfg)
    # Checks passed; destroy current target trees and restore backups.
    removed_external = []
    for a in copy_actions:
        dst = a.get("dst")
        if dst and os.path.lexists(dst):
            _remove_path(dst, D)
            removed_external.append(dst)
    restored_pairs = []
    removed_new_pairs = []
    for p in pairs:
        tgt = os.path.join(D, p["dst"])
        if p["dst"] in backup_abs:
            _remove_path(tgt, D)
            os.makedirs(os.path.dirname(tgt), exist_ok=True)
            shutil.move(backup_abs[p["dst"]], tgt)
            restored_pairs.append(p["dst"])
        elif stage in ("backed_up", "copied", "external", "rewritten", "verified"):
            if _remove_path(tgt, D):
                removed_new_pairs.append(p["dst"])
    at_rest_restored = "unchanged"
    pre_ar = state.get("pre_at_rest") or {}
    if state.get("at_rest_backup") and os.path.lexists(state["at_rest_backup"]):
        if os.path.lexists(at_rest_path):
            _remove_path(at_rest_path, D)
        os.makedirs(os.path.dirname(at_rest_path), exist_ok=True)
        shutil.move(state["at_rest_backup"], at_rest_path)
        at_rest_restored = "backup"
    elif pre_ar.get("exists") is False and state.get("at_rest", {}).get("action") == "install":
        if _remove_path(at_rest_path, D):
            at_rest_restored = "removed-installed"
    elif pre_ar.get("exists") and os.path.isfile(at_rest_path) and pre_ar.get("mode") is not None:
        try:
            os.chmod(at_rest_path, int(pre_ar["mode"]))
            at_rest_restored = "mode"
        except OSError:
            pass
    restored_autostart = []
    for a in state.get("autostart_disabled", []):
        if os.path.lexists(a["path"]):
            _remove_path(a["path"], D if inside(a["path"], D) else "/")
        os.makedirs(os.path.dirname(a["path"]), exist_ok=True)
        shutil.move(a["stored"], a["path"])
        restored_autostart.append(a["path"])
    # Remove empty directories that the migration created; keep dirs that
    # existed before the migration and the migration audit directory itself.
    pre_dirs = set(state.get("pre_dirs") or [])
    pruned = []
    for dp, _dn, _fn in os.walk(D, topdown=False, followlinks=False):
        rel = os.path.relpath(dp, D)
        if rel == "." or rel == "migration" or rel.startswith("migration/"):
            continue
        if rel.replace(os.sep, "/") in pre_dirs:
            continue
        try:
            os.rmdir(dp)
            pruned.append(rel)
        except OSError:
            pass
    state["stage"] = "rolled_back"
    state["completed"] = False
    state["rolled_back_at"] = now()
    state["rollback_report"] = {
        "restored_pairs": restored_pairs,
        "removed_new_pairs": removed_new_pairs,
        "removed_external": removed_external,
        "restored_autostart": restored_autostart,
        "at_rest": at_rest_restored,
        "discarded_writes": diffs if force_writes else [],
    }
    save_state(cfg, state)
    result = {
        "ok": True, "mode": "rollback", "stage": "rolled_back",
        "pruned_dirs": sorted(pruned),
        "timestamp": now(), "source_home": S, "target_data": D,
        "restored_pairs": restored_pairs, "removed_new_pairs": removed_new_pairs,
        "removed_external": removed_external,
        "restored_autostart": restored_autostart,
        "at_rest": at_rest_restored,
        "discarded_writes": diffs if force_writes else [],
        "state_path": os.path.join(D, "migration", "state.json"),
    }
    write_json_atomic(os.path.join(D, "migration", "rollback-report.json"),
                      result, 0o600)
    print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


def build_parser():
    p = argparse.ArgumentParser(
        prog="migrate-workbuddy-engine.py",
        description="WorkBuddy 数据迁移引擎：默认 --preflight 只读；--apply 才写目标；"
                    "--resume/--verify-only/--rollback 用状态文件继续。")
    modes = p.add_mutually_exclusive_group()
    modes.add_argument("--preflight", action="store_true", help="只读预检（默认）")
    modes.add_argument("--apply", action="store_true", help="执行迁移")
    modes.add_argument("--verify-only", action="store_true", help="只校验已完成迁移")
    modes.add_argument("--resume", action="store_true", help="从 state.json 断点续跑")
    modes.add_argument("--rollback", action="store_true", help="恢复迁移前备份")
    p.add_argument("--dry-run", action="store_true",
                   help="只读预演（可与 --preflight 默认或 --rollback 同用；不能与 --apply/--resume/--verify-only 同用）")
    p.add_argument("--source", choices=["auto", "deb", "web-fpk", "docker"],
                   default="auto")
    p.add_argument("--source-home", default=None)
    p.add_argument("--target-data", default=None)
    p.add_argument("--res-root", default=None)
    p.add_argument("--service-user", default=None, help="USER:GROUP，默认 workbuddy:workbuddy")
    p.add_argument("--include-workspace-sessions", action="store_true")
    p.add_argument("--include-extras", action="store_true")
    p.add_argument("--exclude-extra", action="append", default=[])
    p.add_argument("--at-rest", dest="at_rest_arg", nargs="?",
                   const=AT_REST_SENTINEL, default=None)
    p.add_argument("--allow-missing-at-rest", action="store_true")
    p.add_argument("--copy-external", action="append", default=[])
    p.add_argument("--authorize-external", action="append", default=[])
    p.add_argument("--map", dest="maps", action="append", default=[])
    p.add_argument("--rewrite-prompts", action="store_true")
    p.add_argument("--allow-running-automation", action="store_true")
    p.add_argument("--stop-legacy", action="store_true")
    p.add_argument("--disable-autostart", action="store_true")
    p.add_argument("--allow-autostart", action="store_true")
    p.add_argument("--merge-existing", action="store_true")
    p.add_argument("--yes", action="store_true")
    p.add_argument("--manifest", default=None)
    p.add_argument("--force-discard-writes", action="store_true")
    p.add_argument("--force-forget-source", action="store_true")
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        if args.dry_run and (args.apply or args.resume or args.verify_only):
            raise MigrationError("--dry-run 只能单独（预演）或与 --rollback 同用，不能与 --apply/--resume/--verify-only 同用")
        if args.rollback:
            st = find_state_for_mode(args)
            cfg = cfg_from_state(st)
            cfg["target_data"] = st["target_data"]
            cfg["source_home"] = st["source_home"]
            return do_rollback(cfg, st, args)
        if args.verify_only:
            st = find_state_for_mode(args)
            cfg = cfg_from_state(st)
            cfg["source_type"] = st.get("source_type", "deb")
            pairs = st.get("pairs", [])
            for p in pairs:
                p["exists"] = os.path.isdir(p["src"])
            ver = verify_all(cfg, st, pairs)
            print(json.dumps(ver, ensure_ascii=False, indent=2, sort_keys=True))
            return 0 if ver.get("ok") else 1
        if args.resume:
            st = find_state_for_mode(args)
            return do_apply(None, args, resume_state=st)
        cfg = make_cfg(args)
        if args.apply:
            return do_apply(cfg, args, None)
        cfg["mode"] = "dry-run" if args.dry_run else "preflight"
        an = analyze(cfg)
        emit_report(an["report"], manifest_path=args.manifest, stdout=True)
        if an["errors"]:
            for e in an["errors"]:
                log("预检失败: " + str(e))
            return 1
        return 0
    except MigrationError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # unexpected: still nonzero, concise message
        print(f"ERROR(unexpected): {exc}", file=sys.stderr)
        if os.environ.get("WB_MIGRATION_DEBUG"):
            raise
        return 1


if __name__ == "__main__":
    sys.exit(main())
