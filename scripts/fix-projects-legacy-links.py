#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""补齐路径改写后遗留的会话历史项目目录（projects）。

背景：2026-12-26 的路径改写把 sessions.cwd 改到 /vol2/... 新路径，但
projects/ 下的历史目录名仍按旧 cwd 压缩（如 home-ewind72000-WorkBuddy-...）。
daemon 按新 cwd 压缩出的键（如 vol2-@appdata-workbuddy-workspace-WorkBuddy-...）
找不到会话 jsonl，前端表现为会话能打开但一直骨架/无数据、运行记录点击后
也看不到会话内容。

本脚本按 sessions.cwd 计算期望项目键，把旧目录里的会话文件（<sid>.jsonl）
与同名子目录（<sid>/...）以硬链接方式补到期望项目目录：
  - 只增不改：不移动、不删除、不覆盖任何已存在文件；
  - 硬链接与源文件共享 inode，旧目录内容不受影响（后续追加也会同步）；
  - 已存在的目标文件/目录一律跳过（幂等）；
  - 同一会话在多个旧目录都有 jsonl 时默认跳过并列出，可用 --ambiguous 指定取舍。

用法（需 root 才能写入 projects，dry-run 只需可读）：
  python3 fix-projects-legacy-links.py                 # 只打印计划（默认 dry-run）
  python3 fix-projects-legacy-links.py --apply         # 执行
  python3 fix-projects-legacy-links.py --apply --ambiguous newest   # 多源时取 mtime 最新
  python3 fix-projects-legacy-links.py --apply --ambiguous largest  # 多源时取最大文件
"""
import argparse
import os
import sqlite3
import stat
import sys
import time

DEFAULT_DB = "/vol2/@appdata/workbuddy/.workbuddy/workbuddy.db"
DEFAULT_PROJECTS = "/vol2/@appdata/workbuddy/.workbuddy/projects"


def project_key(cwd: str) -> str:
    """与 WorkBuddy 的 workspace 路径压缩规则一致：'/' -> '-'，去前导 '-'。"""
    return cwd.replace("/", "-").lstrip("-")


def stat_str(st):
    return f"{st.st_size}B mtime={time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(st.st_mtime))}"


def pick_source(sources, mode):
    if len(sources) == 1:
        return sources[0]
    if mode == "newest":
        return max(sources, key=lambda p: os.stat(p).st_mtime)
    if mode == "oldest":
        return min(sources, key=lambda p: os.stat(p).st_mtime)
    if mode == "largest":
        return max(sources, key=lambda p: os.stat(p).st_size)
    return None


def iter_tree_files(src_dir):
    """返回 src_dir 下所有相对路径的普通/符号链接文件（不含目录）。"""
    out = []
    for root, dirs, files in os.walk(src_dir):
        dirs[:] = [d for d in dirs if not os.path.islink(os.path.join(root, d))]
        for f in files:
            p = os.path.join(root, f)
            out.append(os.path.relpath(p, src_dir))
    return out


def link_file(src, dst, uid, gid, apply, created_links, created_dirs, existing):
    dst_dir = os.path.dirname(dst)
    if not os.path.isdir(dst_dir):
        created_dirs.append(dst_dir)
        if apply:
            os.makedirs(dst_dir, mode=0o755, exist_ok=True)
            os.chown(dst_dir, uid, gid)
    if os.path.lexists(dst):
        # 已存在：硬链接源与目标同一 inode 或内容相同都算正常，跳过
        existing.append(dst)
        return
    created_links.append((src, dst))
    if apply:
        os.link(src, dst)
        os.chown(dst, uid, gid, follow_symlinks=False)


def main(argv=None):
    ap = argparse.ArgumentParser(description="补齐 WorkBuddy projects 历史目录硬链接")
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--projects", default=DEFAULT_PROJECTS)
    ap.add_argument("--apply", action="store_true", help="真正写入（默认 dry-run）")
    ap.add_argument("--ambiguous", choices=["newest", "oldest", "largest", "skip"], default="skip",
                    help="同一会话多源时的取舍（默认 skip 并列出）")
    ap.add_argument("--include-deleted", action="store_true", help="也处理 deleted_at 非空会话")
    ap.add_argument("--allow-nonroot", action="store_true", help=argparse.SUPPRESS)
    args = ap.parse_args(argv)

    projects = os.path.abspath(args.projects)
    if not os.path.isdir(projects):
        print(f"projects 目录不存在: {projects}", file=sys.stderr)
        return 1
    if args.apply and os.geteuid() != 0 and not args.allow_nonroot:
        print("--apply 需要 root（projects 属 workbuddy，直接写入会 Permission denied）", file=sys.stderr)
        return 1
    if not os.path.isfile(args.db):
        print(f"数据库不存在: {args.db}", file=sys.stderr)
        return 1

    pst = os.stat(projects)
    uid, gid = pst.st_uid, pst.st_gid

    # 索引所有现存 jsonl：sid -> [完整路径...]
    index = {}
    dirs = [d for d in os.listdir(projects) if os.path.isdir(os.path.join(projects, d))]
    for d in dirs:
        dp = os.path.join(projects, d)
        try:
            names = os.listdir(dp)
        except OSError:
            continue
        for f in names:
            if f.endswith(".jsonl"):
                index.setdefault(f[:-6], []).append(os.path.join(dp, f))

    con = sqlite3.connect("file:" + args.db + "?mode=ro", uri=True)
    rows = con.execute("select id, title, cwd, deleted_at from sessions").fetchall()
    con.close()

    counts = dict(total=len(rows), ok=0, to_link=0, no_cwd=0, deleted=0,
                  no_source=0, ambiguous=0, skipped_managed=0)
    plan = []          # (sid, title, key, src_jsonl)
    ambiguous = []     # (sid, title, sources)
    no_source = []

    for sid, title, cwd, deleted_at in rows:
        if deleted_at and not args.include_deleted:
            counts["deleted"] += 1
            continue
        if not cwd:
            counts["no_cwd"] += 1
            continue
        key = project_key(cwd)
        tfile = os.path.join(projects, key, sid + ".jsonl")
        if os.path.exists(tfile):
            counts["ok"] += 1
            continue
        srcs = [p for p in index.get(sid, []) if os.path.dirname(p) != os.path.join(projects, key)]
        if not srcs:
            counts["no_source"] += 1
            no_source.append((sid, title))
            continue
        chosen = pick_source(srcs, args.ambiguous)
        if chosen is None:
            counts["ambiguous"] += 1
            ambiguous.append((sid, title, srcs))
            continue
        plan.append((sid, title, key, chosen))

    print(f"数据库: {args.db}")
    print(f"projects: {projects}")
    print(f"模式: {'APPLY' if args.apply else 'dry-run'}")
    print(f"会话总数={counts['total']} 已在位={counts['ok']} 待补={len(plan)} "
          f"多源待定={counts['ambiguous']} 无源={counts['no_source']} "
          f"无cwd={counts['no_cwd']} 已删除跳过={counts['deleted']}")

    created_links, created_dirs, existing = [], [], []
    for sid, title, key, src_jsonl in plan:
        src_dir = os.path.dirname(src_jsonl)
        src_base = sid
        tdir = os.path.join(projects, key)
        tfile = os.path.join(tdir, sid + ".jsonl")
        print(f"- LINK {sid} [{key[:70]}...] <- {os.path.basename(src_dir)} ({title or ''})")
        link_file(src_jsonl, tfile, uid, gid, args.apply, created_links, created_dirs, existing)
        # 同名子目录（subagents 等）整棵树硬链接
        src_sub = os.path.join(src_dir, src_base)
        if os.path.isdir(src_sub):
            for rel in iter_tree_files(src_sub):
                s = os.path.join(src_sub, rel)
                d = os.path.join(tdir, src_base, rel)
                ddir = os.path.dirname(d)
                if not os.path.isdir(ddir):
                    created_dirs.append(ddir)
                    if args.apply:
                        os.makedirs(ddir, mode=0o755, exist_ok=True)
                        os.chown(ddir, uid, gid)
                if os.path.lexists(d):
                    existing.append(d)
                    continue
                created_links.append((s, d))
                if args.apply:
                    os.link(s, d)
                    os.chown(d, uid, gid, follow_symlinks=False)

    if ambiguous:
        print(f"\n多源同一会话（未处理，可用 --ambiguous newest/largest 选择）：")
        for sid, title, srcs in ambiguous:
            print(f"  * {sid} {title or ''}")
            for p in srcs:
                print(f"      {p} {stat_str(os.stat(p))}")
    if no_source:
        print(f"\n找不到历史文件的会话 {len(no_source)} 条（无 jsonl 源）：")
        for sid, title in no_source[:50]:
            print(f"  - {sid} {title or ''}")

    if args.apply:
        print(f"\n完成：新建目录 {len(created_dirs)}，硬链接 {len(created_links)}，已存在跳过 {len(existing)}")
    else:
        print(f"\n[dry-run] 将新建目录 {len(set(created_dirs))}，硬链接 {len(created_links)}，"
              f"已存在跳过 {len(existing)}；加 --apply 执行")
    return 0


if __name__ == "__main__":
    sys.exit(main())
