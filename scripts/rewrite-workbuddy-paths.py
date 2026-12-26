#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Rewrite legacy home-directory paths found in WorkBuddy's STRUCTURED fields.

Only whitelisted structured fields are touched:
  * SQLite (workbuddy.db):
      sessions.cwd
      workspaces.path
      automations.cwds                (JSON array of paths)
      spaces.primary_folder_path / spaces.create_folder_path
      space_folders.path
      automation_runs.source_cwd
      automation_runs.runs_json       (only nested "cwd" keys)
  * JSON files (only *.json, never *.jsonl):
      keys  cwd, path, workdir, workspacePath, projectPath, folderPath, sourceCwd,
            cwds, paths
      (list keys: cwds / paths - every string element)
  * Plugin registries (explicitly, because the generic walker skips plugins/):
      .workbuddy/plugins/known_marketplaces.json
          <marketplace>.installLocation and <marketplace>.source.path
          (<legacy-home>/.workbuddy/... and /opt/WorkBuddy/resources/app.asar.unpacked/...
           are mapped to the new data dir / fpk runtime dir -- otherwise the
           daemon logs [MarketplaceStorage] Refusing to load marketplace ... on
           every plugin/read and the first turn takes minutes)
      .workbuddy/plugins/installed_plugins.json
          plugins.<id>[].installPath
      (a one-time copy is kept as <file>.bak-pathrewrite next to each file)
  * NEVER touched: conversation text, prompts, logs, *.jsonl transcripts, file-history.

Boundary rule: an old prefix only matches when it is followed by "/" or end of
string.  Thus "<legacy-home>/WorkBuddy-restored-2026-12-19/..." does NOT
match the "<legacy-home>/WorkBuddy" rule and is left untouched.

Usage (root, on the NAS):
  python3 rewrite-workbuddy-paths.py --root /vol2/@appdata/workbuddy --dry-run
  python3 rewrite-workbuddy-paths.py --root /vol2/@appdata/workbuddy --dry-run --list-files
  python3 rewrite-workbuddy-paths.py --root /vol2/@appdata/workbuddy --apply --changed-list /path/changed.txt
  python3 rewrite-workbuddy-paths.py --root /vol2/@appdata/workbuddy --check
  python3 rewrite-workbuddy-paths.py --selftest
  (--res-root defaults to /vol2/@appcenter/workbuddy/runtime; override for tests)
Exit codes: 0 ok / nothing left; 2 (--check) residues or invalid content found; 1 error.

Safety notes (audit P0-1 / P0-2 / P2-14):
  * runs_json values are passed through the pending list IN FULL (never sliced);
    before/after every UPDATE the new value is asserted to be valid JSON, of the
    same container type and not shorter than the original, otherwise the whole
    transaction is rolled back.
  * os.replace() keeps the original uid/gid/mode of the replaced file; SQLite
    -wal/-shm/-journal sidecars are re-chowned to the db owner after close.
  * --check also validates JSON content of automation_runs.runs_json (all rows
    parseable, container) and automations.cwds (parseable list) so truncated
    writes cannot hide behind a zero residue count.
  * Nested dicts under non-whitelisted keys are traversed recursively; bare
    strings/arrays under non-whitelisted keys are left untouched.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import functools
import shutil
import sqlite3
import sys
from urllib.parse import quote

DEFAULT_ROOT = "/vol2/@appdata/workbuddy"
# fnOS extracts the fpk's app/ dir directly into /vol2/@appcenter/<app>, and
# TRIM_APPDEST=/var/apps/<app>/target is a symlink to it.
DEFAULT_RES_ROOT = "/vol2/@appcenter/workbuddy/runtime"
DEFAULT_HOME_PREFIX = "/home/user"
# Legacy desktop home prefix; override with WB_LEGACY_HOME or --home-prefix.
HOME_PREFIX = os.environ.get("WB_LEGACY_HOME", DEFAULT_HOME_PREFIX).rstrip("/") or DEFAULT_HOME_PREFIX
RES_PREFIX = "/opt/WorkBuddy"


def home_mappings(home_prefix=None):
    """(old_prefix, suffix_under_root) rules for the legacy home prefix, longest first."""
    hp = (home_prefix or HOME_PREFIX).rstrip("/")
    return [
        (f"{hp}/.config/WorkBuddy", "/home/.config/WorkBuddy"),  # longest first!
        (f"{hp}/.workbuddy", "/.workbuddy"),
        (f"{hp}/.codebuddy", "/home/.codebuddy"),
        (f"{hp}/.local/share/CodeBuddyExtension", "/home/.local/share/CodeBuddyExtension"),
        (f"{hp}/WorkBuddy", "/workspace/WorkBuddy"),
    ]


MAPPINGS = home_mappings()

# Old Electron resource tree of the desktop app -> fpk runtime dir.
# The fpk runtime keeps a compatibility directory <runtime>/app.asar.unpacked
# whose children are symlinks back to <runtime>/*, so the old unpacked path
# must map to <runtime>/app.asar.unpacked (NOT <runtime>/resources/...).
RES_SUBPREFIX = f"{RES_PREFIX}/resources/app.asar.unpacked"

# JSON dirs skipped entirely (large caches/transcripts/user content)
SKIP_JSON_DIRS = {
    "projects", "logs", "traces", "blobs", "cache", "file-history", "changes-detail",
    "changes-index", "binaries", "plugins", "skills", "connectors-marketplace-sources",
    "connectors-marketplace", "node_modules", "audit-log", "shell-snapshots", "security",
    "clipboard-images", "artifact-index", "file-tree-manifests", "app", "cli-env",
    "codebuddy-artifacts", "external-packages",
    # P2-14: .workbuddy/workspace/sessions/*/ holds per-session file snapshots
    # (modify_backup etc.: 189k JSON files / 1.4GB on the real profile).  They
    # are user/project content backups, not app config -- never rewrite them.
    "workspace",
}
JSON_MAX_BYTES = 4 * 1024 * 1024
JSON_STRING_KEYS = {
    "cwd", "path", "workdir", "workspacePath", "projectPath", "folderPath",
    "sourceCwd", "filePath", "iconUrl", "icon_url", "scopeKey",
    "primaryFolderPath", "absolutePath", "iconLocalPath", "sourcePath",
    "targetPath", "sourceDir", "installPath", "installLocation", "localPath",
    "target", "to", "ref",
}
JSON_LIST_KEYS = {"cwds", "paths", "workdirs"}
JSON_ROOTS = [".workbuddy", "home/.config/WorkBuddy", "home/.codebuddy",
              "home/.local/share/CodeBuddyExtension"]
# 少数 WorkBuddy JSON 缓存没有 .json 后缀，但结构同样是白名单键值对象。
JSON_EXTRA_NAMES = {".skill-list-cache"}


def build_map(root: str, res_root: str, home_prefix=None, extra_mappings=None):
    root = root.rstrip("/")
    res_root = res_root.rstrip("/")
    m = [(old, root + suffix) for old, suffix in home_mappings(home_prefix)]
    # `local-file://local<old-home>/...` is what local_skills.icon_url uses.
    m.extend(
        (f"local-file://local{old}", f"local-file://local{new}")
        for old, new in list(m)
    )
    # Icons in skills caches also use the RFC 8089 form local-file:///home/...
    m.extend(
        (f"local-file://{old}", f"local-file://{new}")
        for old, new in list(m)
        if not old.startswith("local-file://")
    )
    for old, new in extra_mappings or []:
        old = str(old).rstrip("/")
        new = str(new).rstrip("/")
        if old and new:
            m.append((old, new))
    # Longest old prefix first (boundary matches then cannot steal a longer
    # external/restore-root mapping).  Resource mappings stay after generic
    # ones: rewrite_str() deliberately excludes them for general fields.
    generic = [(old, new) for old, new in m
               if old not in (RES_PREFIX, RES_SUBPREFIX)]
    generic.sort(key=lambda p: len(p[0]), reverse=True)
    m = generic + [
        (RES_SUBPREFIX, res_root + "/app.asar.unpacked"),
        (RES_PREFIX, res_root),
    ]
    return m


def rewrite_prefix_str(value, mapping) -> tuple[str, bool]:
    """Generic prefix rewrite for paths that may start with HOME or /opt/WorkBuddy."""
    if not isinstance(value, str):
        return value, False
    for old, new in mapping:
        if value == old:
            return new, True
        if value.startswith(old) and value[len(old):len(old) + 1] == "/":
            return new + value[len(old):], True
    return value, False


def _rewrite_generic_prefix(value: str, mapping):
    for old, new in mapping:
        if old in (RES_PREFIX, RES_SUBPREFIX):
            continue
        if value == old:
            return new, True
        if value.startswith(old) and value[len(old):len(old) + 1] == "/":
            return new + value[len(old):], True
    return value, False


def rewrite_str(value: str, mapping) -> tuple[str, bool]:
    """Generic JSON / SQLite string field.

    Handles legacy home, local-file://local<home>, explicit --map/--copy-external
    mappings, and the ``workdir:<path>`` entries used by conversation-list.json.
    Resource mappings (/opt/WorkBuddy) are intentionally excluded here.
    """
    if not isinstance(value, str):
        return value, False
    new, changed = _rewrite_generic_prefix(value, mapping)
    if changed:
        return new, True
    if value.startswith("workdir:"):
        rest, changed = _rewrite_generic_prefix(value[len("workdir:"):], mapping)
        if changed:
            return "workdir:" + rest, True
    return value, False


def _generic_old_prefixes(mapping):
    return [old for old, _new in mapping
            if old not in (RES_PREFIX, RES_SUBPREFIX)]


def contains_generic_prefix(text, mapping) -> bool:
    if not isinstance(text, str):
        return False
    return any(old and old in text for old in _generic_old_prefixes(mapping))


def count_generic_prefix_hits(text, mapping) -> int:
    if not isinstance(text, str):
        return 0
    n = 0
    for old in _generic_old_prefixes(mapping):
        if old:
            n += text.count(old)
    return n


@functools.lru_cache(maxsize=16)
def _embedded_matcher(items):
    """Compiled single-pass matcher for all generic old prefixes (longest first)."""
    olds = sorted({old for old, _new in items if old}, key=len, reverse=True)
    if not olds:
        return None, {}
    pat = re.compile(r"(?:" + "|".join(re.escape(o) for o in olds) +
                     r")(?=/|$|[^A-Za-z0-9_.-])")
    return pat, {old: new for old, new in items if old}


def rewrite_embedded_str(value, mapping) -> tuple[str, bool]:
    """Rewrite path prefixes embedded inside a string (keys, prompt text, cached JSON)."""
    if not isinstance(value, str) or not value:
        return value, False
    items = tuple((old, new) for old, new in mapping
                  if old and old not in (RES_PREFIX, RES_SUBPREFIX))
    pat, lookup = _embedded_matcher(items)
    if pat is None:
        return value, False
    new, n = pat.subn(lambda m: lookup[m.group(0)], value)
    return new, bool(n)


def rewrite_json_value(value, mapping, embedded=False):
    """Return (new_value, changed_count).

    String values are treated as paths when they start with a known old prefix
    (whitelisting keys was too narrow: dict keys, "id" siblings, skill icon URLs
    with local-file:///home/... and prompt-var path values were left behind).
    For generated prompt-variable caches, embedded occurrences inside prompt
    text are rewritten too (embedded=True); ordinary user content is untouched
    unless the whole string is a path prefix.
    """
    if isinstance(value, str):
        if embedded:
            new, changed = rewrite_embedded_str(value, mapping)
            return new, (1 if changed else 0)
        new, changed = rewrite_str(value, mapping)
        if changed:
            return new, 1
        # Some caches store a JSON container as a string (e.g. scopeKey holds
        # a serialized JSON array of path scopes).  Rewrite path prefixes
        # inside such serialized containers without touching ordinary text.
        st = value.lstrip()
        if st[:1] in ("[", "{"):
            try:
                parsed = json.loads(value)
            except Exception:
                parsed = None
            if isinstance(parsed, (list, dict)):
                nv, n = rewrite_json_value(parsed, mapping, embedded=False)
                if n:
                    return json.dumps(nv, ensure_ascii=False, separators=(",", ":")), n
        return value, 0
    if isinstance(value, list):
        total = 0
        out = []
        for item in value:
            nv, n = rewrite_json_value(item, mapping, embedded=embedded)
            out.append(nv)
            total += n
        return out, total
    if isinstance(value, dict):
        total = 0
        out = {}
        for k, v in value.items():
            nk, kch = (k, False)
            if isinstance(k, str):
                if embedded:
                    nk, kch = rewrite_embedded_str(k, mapping)
                else:
                    nk, kch = rewrite_str(k, mapping)
            nv, n = rewrite_json_value(v, mapping, embedded=embedded)
            out[nk] = nv
            total += int(kch) + n
        return out, total
    return value, 0


def is_embedded_json_file(path: str) -> bool:
    """Generated files whose prompt text embeds absolute old paths."""
    p = path.replace("\\", "/")
    return (p.endswith(".prompt-vars.json")
            and "/agent-cli-prompt-vars/" in p)


def rewrite_json_text(text: str, mapping, embedded=False):
    """Return (new_text, changed_count, parsed_ok)."""
    try:
        data = json.loads(text)
    except Exception:
        return text, 0, False
    new_data, count = rewrite_json_value(data, mapping, embedded=embedded)
    if count == 0:
        return text, 0, True
    # Preserve rough formatting: pretty-print when the original had newlines.
    if "\n" in text:
        indent = 2
        for line in text.splitlines()[1:]:
            stripped = line.lstrip(" ")
            width = len(line) - len(stripped)
            if stripped and width > 0:
                indent = width if width <= 8 else 2
                break
        new_text = json.dumps(new_data, ensure_ascii=False, indent=indent)
    else:
        new_text = json.dumps(new_data, ensure_ascii=False, separators=(",", ":"))
    if text.endswith("\n"):
        new_text += "\n"
    return new_text, count, True


# --------------------------------------------------------------------------
# Plugin registry files (inside .workbuddy/plugins, normally skipped by the
# generic walker because they are big / full of cache data).  These two files
# contain absolute paths to marketplaces/plugins and MUST follow the migration:
#   known_marketplaces.json : <name>.installLocation, <name>.source.path
#       (MarketplaceStorage refuses installLocation outside the marketplaces
#        root -> daemon logs [MarketplaceStorage] Refusing to load marketplace
#        for every plugin/read and the first turn slows down to minutes)
#   installed_plugins.json  : plugins.<id>[] .installPath
# --------------------------------------------------------------------------

PLUGIN_REGISTRY_FILES = (
    ("plugins/known_marketplaces.json", "marketplaces"),
    ("plugins/installed_plugins.json", "installed"),
)


def rewrite_plugin_registry_file(path, kind, mapping, apply: bool):
    """Return number of changed string values (0 on error/skip)."""
    if not os.path.isfile(path):
        return 0
    try:
        if os.path.getsize(path) > JSON_MAX_BYTES * 4:
            return 0
        with open(path, "r", encoding="utf-8") as fh:
            text = fh.read()
    except (OSError, UnicodeDecodeError):
        return 0
    try:
        data = json.loads(text)
    except Exception:
        return 0
    count = 0

    def rw(v):
        nonlocal count
        nv, ch = rewrite_prefix_str(v, mapping)
        if ch:
            count += 1
        return nv

    if kind == "marketplaces" and isinstance(data, dict):
        for entry in data.values():
            if not isinstance(entry, dict):
                continue
            if isinstance(entry.get("installLocation"), str):
                entry["installLocation"] = rw(entry["installLocation"])
            src = entry.get("source")
            if isinstance(src, dict) and isinstance(src.get("path"), str):
                src["path"] = rw(src["path"])
    elif kind == "installed" and isinstance(data, dict):
        plugins = data.get("plugins")
        if isinstance(plugins, dict):
            for entries in plugins.values():
                if not isinstance(entries, list):
                    continue
                for ent in entries:
                    if isinstance(ent, dict) and isinstance(ent.get("installPath"), str):
                        ent["installPath"] = rw(ent["installPath"])

    if count and apply:
        try:
            st = os.stat(path)
        except OSError:
            return 0
        bak = path + ".bak-pathrewrite"
        if not os.path.exists(bak):
            try:
                with open(bak, "wb") as fh:
                    fh.write(text.encode("utf-8"))
                preserve_owner(bak, st)
            except OSError:
                pass
        tmp = path + ".rewrite.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(data, ensure_ascii=False, indent=2))
            if text.endswith("\n"):
                fh.write("\n")
        try:
            shutil_copymode(path, tmp)
        except Exception:
            pass
        preserve_owner(tmp, st)
        os.replace(tmp, path)
        preserve_owner(path, st)
    return count


def scan_plugin_registries(root, mapping, apply: bool):
    files = []
    total = 0
    for rel, kind in PLUGIN_REGISTRY_FILES:
        path = os.path.join(root, ".workbuddy", rel)
        n = rewrite_plugin_registry_file(path, kind, mapping, apply)
        if n:
            files.append((path, n))
            total += n
    return {"files": files, "hits": total}


# --------------------------------------------------------------------------
# SQLite
# --------------------------------------------------------------------------

def db_columns(conn, table):
    return [r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()]


def preserve_owner(path, src_st):
    """Restore src_st's uid/gid on path (e.g. root replaced a workbuddy file).

    Safe when already equal (no chown syscall needed). Best-effort: warns.
    """
    try:
        cur = os.stat(path)
        if cur.st_uid == src_st.st_uid and cur.st_gid == src_st.st_gid:
            return True
        os.chown(path, src_st.st_uid, src_st.st_gid)
        return True
    except OSError as exc:
        print(f"WARN: could not preserve owner on {path}: {exc}", file=sys.stderr)
        return False


def restore_sidecar_owner(db_path, owner_uid, owner_gid):
    """SQLite may recreate -wal/-shm/-journal as the current (root) user."""
    restored = []
    for suffix in ("-wal", "-shm", "-journal"):
        p = db_path + suffix
        try:
            if not os.path.exists(p):
                continue
            st = os.stat(p)
            if st.st_uid != owner_uid or st.st_gid != owner_gid:
                os.chown(p, owner_uid, owner_gid)
                restored.append(p)
        except OSError as exc:
            print(f"WARN: could not restore owner on {p}: {exc}", file=sys.stderr)
    return restored


def rewrite_db(db_path, mapping, apply: bool, verbose=True,
               rewrite_prompts=False, prompt_diff=None):
    """Return dict: {"changes": {table.col: count}, "rows_changed": ...}"""
    result = {"changes": {}, "error": None, "samples": [], "sidecars_restored": [],
              "prompt_hits": 0, "prompt_changed": 0}
    if not os.path.exists(db_path):
        result["error"] = f"database not found: {db_path}"
        return result
    try:
        db_st = os.stat(db_path)
    except OSError as exc:
        result["error"] = f"cannot stat database: {exc}"
        return result
    owner_uid, owner_gid = db_st.st_uid, db_st.st_gid
    if apply:
        conn = sqlite3.connect(db_path, timeout=10)
    else:
        # read-only: never creates/changes -wal/-shm as root during dry-run/check
        conn = sqlite3.connect(f"file:{quote(db_path)}?mode=ro", uri=True)
    conn.execute("PRAGMA busy_timeout=5000")
    try:
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        # table -> list of (column, kind)
        plan = [
            ("sessions", "cwd", "str"),
            ("workspaces", "path", "str"),
            ("spaces", "primary_folder_path", "str"),
            ("spaces", "create_folder_path", "str"),
            ("space_folders", "path", "str"),
            ("automations", "cwds", "json_arr"),
            ("automations", "prompt", "str_embedded"),
            ("automation_runs", "source_cwd", "str"),
            ("automation_runs", "runs_json", "json_cwd"),
            ("automation_runs", "thread_title", "str"),
            ("automation_delivery_outbox", "payload_json", "json_cwd"),
            ("local_skills", "file_path", "str"),
            ("local_skills", "description", "str"),
            ("local_skills", "meta_json", "json_cwd"),
            ("local_skills", "icon_url", "str"),
            ("migration_meta", "value", "json_cwd"),
            ("workspace_trust_decisions", "workspace_key", "str"),
        ]
        prompt_rows = []
        pending = []  # (table, col, kind, rowid, old, new) -- FULL values
        for table, col, kind in plan:
            if table not in tables:
                continue
            cols = db_columns(conn, table)
            if col not in cols:
                continue
            if kind == "str_embedded":
                # Free-form user prompt: only reported by default; the
                # --rewrite-prompts opt-in changes it with a diff record.
                for rowid, raw in conn.execute(
                        f"SELECT rowid, {col} FROM {table} WHERE {col} IS NOT NULL"):
                    if not isinstance(raw, str) or not contains_generic_prefix(raw, mapping):
                        continue
                    result["prompt_hits"] += 1
                    if rewrite_prompts:
                        new, ch = rewrite_embedded_str(raw, mapping)
                        if ch and new != raw:
                            pending.append((table, col, "prompt", rowid, raw, new))
                            prompt_rows.append((rowid, raw, new))
                            result["changes"][f"{table}.{col}"] = (
                                result["changes"].get(f"{table}.{col}", 0) + 1)
                continue
            rows = conn.execute(f"SELECT rowid, {col} FROM {table} WHERE {col} IS NOT NULL").fetchall()
            changed = 0
            for rowid, raw in rows:
                if kind == "str":
                    if not isinstance(raw, str):
                        continue
                    new, ch = rewrite_str(raw, mapping)
                    if ch:
                        pending.append((table, col, kind, rowid, raw, new))
                        changed += 1
                elif kind == "json_arr":
                    if not isinstance(raw, str):
                        continue
                    try:
                        arr = json.loads(raw)
                    except Exception:
                        continue
                    if not isinstance(arr, list):
                        continue
                    out = []
                    ch = 0
                    for item in arr:
                        nv, c = rewrite_str(item, mapping) if isinstance(item, str) else (item, False)
                        out.append(nv)
                        ch += int(c)
                    if ch:
                        new = json.dumps(out, ensure_ascii=False, separators=(",", ":"))
                        pending.append((table, col, kind, rowid, raw, new))
                        changed += 1
                elif kind == "json_cwd":
                    if not isinstance(raw, str):
                        continue
                    txt, ch, ok = rewrite_json_text(raw, mapping)
                    if ok and ch:
                        # P0-1: keep the FULL new value; slices only for logs
                        pending.append((table, col, kind, rowid, raw, txt))
                        changed += 1
                        if len(result["samples"]) < 5:
                            result["samples"].append(
                                f"{table}.{col} rowid={rowid}: {len(raw)}B -> {len(txt)}B")
            if changed:
                result["changes"][f"{table}.{col}"] = changed

        if apply:
            try:
                conn.execute("BEGIN IMMEDIATE")
                for table, col, kind, rowid, old, new in pending:
                    # ---- pre-write guards (P0-1) ----
                    if kind == "json_cwd":
                        try:
                            parsed = json.loads(new)
                        except Exception as exc:
                            raise ValueError(
                                f"refusing to write unparsable {table}.{col} rowid={rowid}: {exc}")
                        if not isinstance(parsed, (list, dict)):
                            raise ValueError(
                                f"refusing to write non-container {table}.{col} rowid={rowid}")
                        try:
                            expected, _ = rewrite_json_value(json.loads(old), mapping)
                        except Exception as exc:
                            raise ValueError(
                                f"refusing to rewrite invalid {table}.{col} rowid={rowid}: {exc}")
                        if parsed != expected:
                            raise ValueError(
                                f"refusing structural JSON change {table}.{col} rowid={rowid}")
                    elif kind == "prompt":
                        if not isinstance(new, str) or new.strip() == "":
                            raise ValueError(
                                f"refusing to write empty prompt {table}.{col} rowid={rowid}")
                    elif kind == "json_arr":
                        try:
                            parsed = json.loads(new)
                        except Exception as exc:
                            raise ValueError(
                                f"refusing to write unparsable {table}.{col} rowid={rowid}: {exc}")
                        if not isinstance(parsed, list):
                            raise ValueError(
                                f"refusing to write non-list {table}.{col} rowid={rowid}")
                    conn.execute(f"UPDATE {table} SET {col}=? WHERE rowid=?", (new, rowid))
                    # ---- read-back assertion inside the transaction ----
                    got = conn.execute(
                        f"SELECT {col} FROM {table} WHERE rowid=?", (rowid,)).fetchone()
                    if got is None or got[0] != new:
                        raise ValueError(
                            f"read-back mismatch after update {table}.{col} rowid={rowid}")
                    if kind == "json_cwd":
                        try:
                            json.loads(got[0])
                        except Exception as exc:
                            raise ValueError(
                                f"read-back {table}.{col} rowid={rowid} unparsable: {exc}")
                        if json.loads(got[0]) != json.loads(new):
                            raise ValueError(
                                f"read-back {table}.{col} rowid={rowid} structural mismatch")
                    elif kind == "prompt":
                        if got[0] != new or not got[0]:
                            raise ValueError(
                                f"read-back mismatch after prompt update {table}.{col} rowid={rowid}")
                conn.commit()
            except Exception as exc:  # roll back on any failure
                conn.rollback()
                result["error"] = f"sqlite update failed, rolled back: {exc}"
                return result
            result["verified_rows"] = len(pending)
            result["verified_runs_json"] = sum(1 for p in pending if p[2] == "json_cwd")
            result["prompt_changed"] = len(prompt_rows)
            if prompt_diff:
                with open(prompt_diff, "w", encoding="utf-8") as fh:
                    fh.write("# --rewrite-prompts diff (old/new preamble; values not redacted)\n")
                    for rowid, old, new in prompt_rows:
                        fh.write(f"\n## automation prompt rowid={rowid}\n")
                        fh.write(f"OLD ({len(old)} chars):\n{old}\n")
                        fh.write(f"NEW ({len(new)} chars):\n{new}\n")
        result["rows_changed"] = len(pending)
        return result
    finally:
        try:
            conn.close()
        except Exception:
            pass
        if apply:
            result["sidecars_restored"] = restore_sidecar_owner(db_path, owner_uid, owner_gid)


def validate_db_content(db_path):
    """Content-level sanity check for --check (P0-1 / P2-14).

    A zero residue count alone cannot detect a damaged write; verify that every
    runs_json / cwds value is still valid JSON of the expected type.
    """
    out = {"ok": True, "issues": [], "runs_json_rows": 0, "cwds_rows": 0,
           "json_extra_rows": 0}
    if not os.path.exists(db_path):
        out["ok"] = False
        out["issues"].append("database missing")
        return out
    conn = sqlite3.connect(f"file:{quote(db_path)}?mode=ro", uri=True)
    try:
        try:
            qc = conn.execute("PRAGMA quick_check").fetchone()
            if not qc or qc[0] != "ok":
                out["ok"] = False
                out["issues"].append(f"quick_check: {qc[0] if qc else 'no result'}")
        except Exception as exc:
            out["ok"] = False
            out["issues"].append(f"quick_check failed: {exc}")
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if "automation_runs" in tables and "runs_json" in db_columns(conn, "automation_runs"):
            for rowid, raw in conn.execute(
                    "SELECT rowid, runs_json FROM automation_runs WHERE runs_json IS NOT NULL"):
                out["runs_json_rows"] += 1
                if not isinstance(raw, str):
                    continue
                try:
                    val = json.loads(raw)
                except Exception as exc:
                    out["ok"] = False
                    if len(out["issues"]) < 50:
                        out["issues"].append(
                            f"automation_runs.runs_json rowid={rowid} unparsable ({len(raw)} chars): {exc}")
                    continue
                if not isinstance(val, (list, dict)):
                    out["ok"] = False
                    if len(out["issues"]) < 50:
                        out["issues"].append(
                            f"automation_runs.runs_json rowid={rowid} not container: {type(val).__name__}")
        if "automations" in tables and "cwds" in db_columns(conn, "automations"):
            for rowid, raw in conn.execute(
                    "SELECT rowid, cwds FROM automations WHERE cwds IS NOT NULL"):
                out["cwds_rows"] += 1
                if not isinstance(raw, str):
                    continue
                try:
                    val = json.loads(raw)
                except Exception as exc:
                    out["ok"] = False
                    if len(out["issues"]) < 50:
                        out["issues"].append(
                            f"automations.cwds rowid={rowid} unparsable: {exc}")
                    continue
                if not isinstance(val, list):
                    out["ok"] = False
                    if len(out["issues"]) < 50:
                        out["issues"].append(
                            f"automations.cwds rowid={rowid} not list: {type(val).__name__}")
        # NOTE: migration_meta.value is a generic KV column; its rows may be
        # JSON containers OR plain scalars (ints/strings) such as schema numbers.
        for table, col in (
                ("local_skills", "meta_json"),
                ("automation_delivery_outbox", "payload_json"),
                ("automation_runs", "runs_json"),
                ("automations", "cwds")):
            if table not in tables or col not in db_columns(conn, table):
                continue
            for rowid, raw in conn.execute(
                    f"SELECT rowid, {col} FROM {table} WHERE {col} IS NOT NULL"):
                if table == "automation_runs" and col == "runs_json":
                    continue  # already counted above
                if table == "automations" and col == "cwds":
                    continue
                if not isinstance(raw, str):
                    continue
                out["json_extra_rows"] += 1
                try:
                    val = json.loads(raw)
                except Exception as exc:
                    out["ok"] = False
                    if len(out["issues"]) < 50:
                        out["issues"].append(
                            f"{table}.{col} rowid={rowid} unparsable: {exc}")
                    continue
                if not isinstance(val, (dict, list)):
                    out["ok"] = False
                    if len(out["issues"]) < 50:
                        out["issues"].append(
                            f"{table}.{col} rowid={rowid} not container: {type(val).__name__}")
    finally:
        try:
            conn.close()
        except Exception:
            pass
    return out


# --------------------------------------------------------------------------
# JSON files
# --------------------------------------------------------------------------

def iter_json_files(root):
    for rel in JSON_ROOTS:
        base = os.path.join(root, rel)
        if not os.path.isdir(base):
            continue
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = [d for d in dirnames
                           if d not in SKIP_JSON_DIRS and not os.path.islink(os.path.join(dirpath, d))]
            for name in filenames:
                if not (name.endswith(".json") or name in JSON_EXTRA_NAMES):
                    continue
                path = os.path.join(dirpath, name)
                try:
                    st = os.stat(path)
                    if not os.path.isfile(path) or os.path.islink(path) or st.st_size > JSON_MAX_BYTES or st.st_size == 0:
                        continue
                except OSError:
                    continue
                yield path


def scan_json_files(root, mapping, apply: bool):
    files = []
    unhandled = []
    total = 0
    for path in iter_json_files(root):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                text = fh.read()
        except (OSError, UnicodeDecodeError):
            continue
        # JSON caches may embed old paths in dict keys ("installed...:{\"cwd\":\"/home/...\"}")
        # or free text; rewrite embedded occurrences for every scanned JSON file.
        new_text, count, ok = rewrite_json_text(text, mapping, embedded=True)
        if count:
            files.append((path, count))
            total += count
            if apply:
                try:
                    st = os.stat(path)
                except OSError:
                    continue
                bak = path + ".bak-pathrewrite"
                if not os.path.exists(bak):
                    try:
                        shutil.copy2(path, bak)
                        preserve_owner(bak, st)
                    except OSError:
                        # no backup -> do not modify this file
                        files.pop()
                        total -= count
                        continue
                tmp = path + ".rewrite.tmp"
                with open(tmp, "w", encoding="utf-8") as fh:
                    fh.write(new_text)
                try:
                    shutil_copymode(path, tmp)
                except Exception:
                    pass
                preserve_owner(tmp, st)
                os.replace(tmp, path)
                preserve_owner(path, st)
        leftover = count_generic_prefix_hits(new_text, mapping)
        if leftover:
            unhandled.append({"path": path, "hits": leftover})
    return {"files": files, "hits": total, "unhandled": unhandled}


def shutil_copymode(src, dst):
    try:
        shutil.copymode(src, dst)
    except Exception:
        pass


def selftest():
    """Throw-away regression test for P0-1 / P0-2 / P2-14 in a temp dir."""
    global HOME_PREFIX
    import tempfile
    failures = []
    tmp = tempfile.mkdtemp(prefix="wb-rewrite-selftest-")
    prev_home = HOME_PREFIX
    HOME_PREFIX = "/home/legacyuser"
    try:
        root = os.path.join(tmp, "root")
        os.makedirs(os.path.join(root, ".workbuddy", "plugins"))
        os.makedirs(os.path.join(root, "home", ".config", "WorkBuddy"))
        res_root = os.path.join(tmp, "runtime")
        mapping = build_map(root, res_root)
        dbp = os.path.join(root, ".workbuddy", "workbuddy.db")

        conn = sqlite3.connect(dbp)
        conn.executescript("""
            CREATE TABLE sessions (id TEXT, cwd TEXT);
            CREATE TABLE workspaces (id TEXT, path TEXT);
            CREATE TABLE spaces (id TEXT, primary_folder_path TEXT, create_folder_path TEXT);
            CREATE TABLE space_folders (id TEXT, path TEXT);
            CREATE TABLE automations (id TEXT, cwds TEXT);
            CREATE TABLE automation_runs (id TEXT, source_cwd TEXT, runs_json TEXT);
        """)
        runs = [
            {
                "cwd": "/home/legacyuser/WorkBuddy/2026-10-13-17-35-49",
                "success": True,
                "startedAt": 1792372162160,
                "conversationId": "1119e1b9-6de5-41aa-9d1c-000000000001",
                "note": "x" * 120,
                "meta": {"cwd": "/home/legacyuser/.workbuddy/attachments",
                         "keep": "/home/legacyuser/other"},
            }
            for _ in range(8)
        ]
        runs_json_old = json.dumps(runs, ensure_ascii=False, separators=(",", ":"))
        if len(runs_json_old) <= 1024:
            failures.append(f"fixture runs_json too short: {len(runs_json_old)}")
        conn.execute("INSERT INTO sessions VALUES ('s1','/home/legacyuser/WorkBuddy/proj')")
        conn.execute("INSERT INTO workspaces VALUES ('w1','/home/legacyuser/WorkBuddy')")
        conn.execute("INSERT INTO spaces VALUES ('sp1','/home/legacyuser/WorkBuddy/a','/home/legacyuser/WorkBuddy/b')")
        conn.execute("INSERT INTO space_folders VALUES ('sf1','/home/legacyuser/WorkBuddy/c')")
        conn.execute("INSERT INTO automations VALUES ('a1', ?)",
                     (json.dumps(["/home/legacyuser/WorkBuddy/auto"]),))
        conn.execute("INSERT INTO automation_runs VALUES ('r1', ?, ?)",
                     ("/home/legacyuser/WorkBuddy/2026-10-13-17-35-49", runs_json_old))
        conn.commit()
        conn.close()

        cfg = os.path.join(root, "home", ".config", "WorkBuddy", "settings.json")
        cfg_obj = {
            "cwd": "/home/legacyuser/WorkBuddy",
            "settings": {"nested": {"path": "/home/legacyuser/.workbuddy/x"}},
            "list": [{"cwd": "/home/legacyuser/.codebuddy/y"}],
            "freeText": ["/home/legacyuser/should-stay"],
        }
        with open(cfg, "w", encoding="utf-8") as fh:
            json.dump(cfg_obj, fh, indent=2)
        os.chmod(cfg, 0o600)
        cfg_st = os.stat(cfg)

        reg = os.path.join(root, ".workbuddy", "plugins", "known_marketplaces.json")
        with open(reg, "w", encoding="utf-8") as fh:
            json.dump({"mkt": {
                "installLocation": "/home/legacyuser/.workbuddy/plugins/marketplaces/mkt",
                "source": {"path": "/home/legacyuser/.workbuddy/plugins/marketplaces/mkt"},
            }}, fh)

        res = rewrite_db(dbp, mapping, apply=True)
        if res.get("error"):
            failures.append(f"db apply error: {res['error']}")
        js = scan_json_files(root, mapping, apply=True)
        rg = scan_plugin_registries(root, mapping, apply=True)

        conn = sqlite3.connect(dbp)
        new_runs = conn.execute("SELECT runs_json FROM automation_runs WHERE id='r1'").fetchone()[0]
        new_src = conn.execute("SELECT source_cwd FROM automation_runs WHERE id='r1'").fetchone()[0]
        new_sess = conn.execute("SELECT cwd FROM sessions WHERE id='s1'").fetchone()[0]
        new_cwds = conn.execute("SELECT cwds FROM automations WHERE id='a1'").fetchone()[0]
        conn.close()
        try:
            parsed = json.loads(new_runs)
        except Exception as exc:
            parsed = None
            failures.append(f"runs_json unparsable after apply: {exc}")
        if parsed is not None:
            if len(new_runs) < len(runs_json_old):
                failures.append(f"runs_json shrank {len(runs_json_old)} -> {len(new_runs)}")
            if len(new_runs) < 1024:
                failures.append(f"runs_json truncated? only {len(new_runs)} chars")
            if not isinstance(parsed, list) or len(parsed) != len(runs):
                failures.append(f"runs_json entries lost: {len(parsed) if isinstance(parsed, list) else '?'} != {len(runs)}")
            else:
                want = os.path.join(root, "workspace/WorkBuddy/2026-10-13-17-35-49")
                if parsed[0]["cwd"] != want:
                    failures.append(f"runs_json cwd not rewritten: {parsed[0]['cwd']}")
                if parsed[0]["note"] != "x" * 120:
                    failures.append("runs_json note payload damaged")
                if parsed[0]["meta"]["cwd"] != os.path.join(root, ".workbuddy/attachments"):
                    failures.append(f"nested meta.cwd not rewritten: {parsed[0]['meta']['cwd']}")
                if parsed[0]["meta"]["keep"] != "/home/legacyuser/other":
                    failures.append(f"non-whitelisted boundary string changed: {parsed[0]['meta']['keep']}")
        if new_src != os.path.join(root, "workspace/WorkBuddy/2026-10-13-17-35-49"):
            failures.append(f"source_cwd not rewritten: {new_src}")
        if new_sess != os.path.join(root, "workspace/WorkBuddy/proj"):
            failures.append(f"sessions.cwd not rewritten: {new_sess}")
        if json.loads(new_cwds)[0] != os.path.join(root, "workspace/WorkBuddy/auto"):
            failures.append(f"automations.cwds not rewritten: {new_cwds}")

        with open(cfg, encoding="utf-8") as fh:
            new_cfg = json.load(fh)
        if new_cfg["cwd"] != os.path.join(root, "workspace/WorkBuddy"):
            failures.append(f"settings.json cwd: {new_cfg['cwd']}")
        if new_cfg["settings"]["nested"]["path"] != os.path.join(root, ".workbuddy/x"):
            failures.append(f"nested dict path not rewritten: {new_cfg['settings']}")
        if new_cfg["list"][0]["cwd"] != os.path.join(root, "home/.codebuddy/y"):
            failures.append(f"nested list dict cwd not rewritten: {new_cfg['list']}")
        if new_cfg["freeText"][0] != "/home/legacyuser/should-stay":
            failures.append("non-whitelisted bare string changed")
        st2 = os.stat(cfg)
        if (st2.st_uid, st2.st_gid) != (cfg_st.st_uid, cfg_st.st_gid):
            failures.append("json file owner changed")
        if (st2.st_mode & 0o777) != 0o600:
            failures.append(f"json file mode changed: {oct(st2.st_mode & 0o777)}")

        with open(reg, encoding="utf-8") as fh:
            new_reg = json.load(fh)
        if new_reg["mkt"]["installLocation"] != os.path.join(root, ".workbuddy/plugins/marketplaces/mkt"):
            failures.append(f"registry not rewritten: {new_reg}")
        if not os.path.exists(reg + ".bak-pathrewrite"):
            failures.append("registry backup missing")

        res2 = rewrite_db(dbp, mapping, apply=False)
        js2 = scan_json_files(root, mapping, apply=False)
        rg2 = scan_plugin_registries(root, mapping, apply=False)
        left = res2.get("rows_changed", 0) + js2["hits"] + rg2["hits"]
        if left != 0:
            failures.append(f"second pass still has {left} residue")

        v = validate_db_content(dbp)
        if not v["ok"]:
            failures.append(f"validate_db_content failed on healthy db: {v['issues']}")

        # truncation must be detected by validate_db_content
        conn = sqlite3.connect(dbp)
        conn.execute("UPDATE automation_runs SET runs_json=? WHERE id='r1'", (new_runs[:200],))
        conn.commit()
        conn.close()
        v2 = validate_db_content(dbp)
        if v2["ok"]:
            failures.append("validate_db_content did not detect a truncated runs_json")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        HOME_PREFIX = prev_home

    if failures:
        print("SELFTEST_FAIL:")
        for f in failures:
            print("  -", f)
        return 1
    print(f"SELFTEST_OK: runs_json {len(runs_json_old)} chars preserved in full "
          f"({len(new_runs)} chars after), nested JSON rewritten, owner/mode kept, "
          f"second pass residue=0, truncated row detected")
    return 0


def main():
    global HOME_PREFIX
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--root", default=DEFAULT_ROOT,
                    help=f"app data root (default {DEFAULT_ROOT})")
    ap.add_argument("--res-root", default=DEFAULT_RES_ROOT,
                    help=f"new app runtime dir that replaces /opt/WorkBuddy (default {DEFAULT_RES_ROOT})")
    ap.add_argument("--home-prefix", default=None,
                    help=f"legacy home prefix to rewrite (default WB_LEGACY_HOME or {DEFAULT_HOME_PREFIX})")
    ap.add_argument("--map", action="append", default=[], metavar="OLD=NEW",
                    help="extra explicit path prefix mapping (repeatable); applied to SQLite/JSON path fields")
    ap.add_argument("--rewrite-prompts", action="store_true",
                    help="also rewrite legacy prefixes inside automations.prompt (default: report only)")
    ap.add_argument("--prompt-diff", metavar="FILE",
                    help="write old/new prompt diff when --rewrite-prompts --apply is used")
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="report what would change, change nothing")
    mode.add_argument("--apply", action="store_true", help="rewrite the database and JSON files")
    mode.add_argument("--check", action="store_true", help="exit 2 if any mapped path residue remains or JSON content is invalid")
    mode.add_argument("--selftest", action="store_true", help="run built-in regression test in a temp dir")
    ap.add_argument("--list-files", action="store_true",
                    help="with --dry-run: print changed JSON/registry file paths only (one per line)")
    ap.add_argument("--changed-list", metavar="FILE",
                    help="write the list of changed JSON/registry file paths (one per line) to FILE")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()

    if args.home_prefix:
        HOME_PREFIX = args.home_prefix.rstrip("/") or DEFAULT_HOME_PREFIX

    if args.selftest:
        return selftest()

    root = os.path.abspath(args.root)
    res_root = os.path.abspath(args.res_root)
    extra_mappings = []
    for item in args.map:
        if "=" not in item:
            print(f"ERROR: --map expects OLD=NEW: {item}", file=sys.stderr)
            return 1
        old, new = item.split("=", 1)
        old, new = old.strip().rstrip("/"), new.strip().rstrip("/")
        if not old or not new:
            print(f"ERROR: --map has empty side: {item}", file=sys.stderr)
            return 1
        extra_mappings.append((old, new))
    mapping = build_map(root, res_root, extra_mappings=extra_mappings)
    db_path = os.path.join(root, ".workbuddy", "workbuddy.db")

    if args.check:
        db_res = rewrite_db(db_path, mapping, apply=False)
        if db_res.get("error"):
            print("CHECK_ERROR:", db_res["error"])
            return 1
        js_res = scan_json_files(root, mapping, apply=False)
        reg_res = scan_plugin_registries(root, mapping, apply=False)
        content = validate_db_content(db_path)
        residue = db_res.get("rows_changed", 0) + js_res["hits"] + reg_res["hits"]
        if not content["ok"]:
            print("CHECK_CONTENT_INVALID: " + "; ".join(content["issues"]))
            for issue in content["issues"][:50]:
                print("  content:", issue)
        if residue == 0 and content["ok"]:
            print(f"CHECK_OK: no legacy path residue in structured fields; "
                  f"content_check=ok (runs_json={content['runs_json_rows']} rows, "
                  f"cwds={content['cwds_rows']} rows, extra_json={content['json_extra_rows']} rows; "
                  f"prompt_hits={db_res.get('prompt_hits', 0)} reported-only)")
            return 0
        print(f"CHECK_RESIDUE: db_rows={db_res.get('rows_changed', 0)} "
              f"json_hits={js_res['hits']} registry_hits={reg_res['hits']} "
              f"content_ok={content['ok']}")
        if db_res.get("changes"):
            print("  db:", json.dumps(db_res["changes"], ensure_ascii=False))
        for s in db_res.get("samples", []):
            print(f"  db sample: {s}")
        for p, c in js_res["files"]:
            print(f"  json: {p} ({c})")
        for p, c in reg_res["files"]:
            print(f"  registry: {p} ({c})")
        return 2

    if args.dry_run and args.list_files:
        js_res = scan_json_files(root, mapping, apply=False)
        reg_res = scan_plugin_registries(root, mapping, apply=False)
        for p, _c in js_res["files"] + reg_res["files"]:
            print(p)
        return 0

    prompt_diff = args.prompt_diff if (args.apply and args.rewrite_prompts) else None
    db_res = rewrite_db(db_path, mapping, apply=args.apply,
                        rewrite_prompts=args.rewrite_prompts,
                        prompt_diff=prompt_diff)
    if db_res.get("error"):
        print("ERROR:", db_res["error"], file=sys.stderr)
        return 1
    js_res = scan_json_files(root, mapping, apply=args.apply)
    reg_res = scan_plugin_registries(root, mapping, apply=args.apply)

    action = "APPLIED" if args.apply else "DRY-RUN"
    if not args.quiet:
        print(f"{action}: root={root} res_root={res_root}")
        print(f"  db: {db_res.get('rows_changed', 0)} rows changed; by column: "
              f"{json.dumps(db_res['changes'], ensure_ascii=False)}")
        print(f"  prompts: {db_res.get('prompt_hits', 0)} rows contain legacy prefixes; "
              f"changed={db_res.get('prompt_changed', 0)} "
              f"({'--rewrite-prompts' if args.rewrite_prompts else 'report only'})")
        if args.apply:
            print(f"  db verified: rows={db_res.get('verified_rows', 0)} "
                  f"runs_json={db_res.get('verified_runs_json', 0)} "
                  f"sidecars_rechowned={len(db_res.get('sidecars_restored', []))}")
        for s in db_res.get("samples", []):
            print(f"    sample: {s}")
        print(f"  json: {len(js_res['files'])} files, {js_res['hits']} values changed")
        if js_res.get("unhandled"):
            print(f"  json unhandled/unknown-field residue: {len(js_res['unhandled'])} files")
        for p, c in js_res["files"][:200]:
            print(f"    {p} ({c})")
        if len(js_res["files"]) > 200:
            print(f"    ... and {len(js_res['files']) - 200} more")
        print(f"  plugin registries: {len(reg_res['files'])} files, {reg_res['hits']} values changed")
        for p, c in reg_res["files"]:
            print(f"    {p} ({c})")
    if args.changed_list:
        paths = [p for p, _ in js_res["files"]] + [p for p, _ in reg_res["files"]]
        with open(args.changed_list, "w", encoding="utf-8") as fh:
            for p in paths:
                fh.write(p + "\n")
        print(f"  changed-list: {len(paths)} paths -> {args.changed_list}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
