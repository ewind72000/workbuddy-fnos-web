#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""修复资料库隐藏 keep-alive 挂载 ima 扩展时的 useLocation 崩溃。

WorkBuddy 资料库应用（library remote）会在后台预载已连接连接器对应的扩展，
其中一个按钮是被渲染为隐藏 <wb-extension> 的 ima。该隐藏挂载点位于
library 远程应用自己的 React 树里，拿不到宿主 react-router 的 context；
而 ima 远程组件调用 useLocation()，于是抛 invariant 崩溃并在隐藏面板里
显示「网络异常重新加载」。

修复方式：在宿主扩展挂载器 ExtensionFederationHost 渲染远程组件时，
若当前 React 树里没有 Router context（useInRouterContext() 为 false），
用宿主共享的同一个 react-router-dom 模块包一层 MemoryRouter。
直接打开扩展页时本来就有宿主 Router，因此不会叠加第二层 Router。

用法：python3 patch_runtime_renderer.py <path/to/runtime/renderer/assets>
退出码：0 成功或已打过补丁 / 2 未找到唯一锚点 / 1 文件错误
"""
import hashlib
import os
import re
import sys
from pathlib import Path


IMPORT_MARK = "__wbPatchUseInRouterContext"
WRAPPER = (
    "function __wbEnsureExtensionRouter({children}){"
    "return __wbPatchUseInRouterContext()?children:"
    "e.createElement(__wbPatchMemoryRouter,null,children)}"
)
CLASS_ANCHOR = "class ExtensionErrorBoundary extends e.Component"
RENDER_ANCHOR = "a(_.component,d??{})"
RENDER_PATCH = (
    "a(__wbEnsureExtensionRouter,null,a(_.component,d??{}))"
)


def find_router_asset(assets: Path):
    """找到导出 useInRouterContext as C 和 MemoryRouter as a 的共享 router chunk。"""
    candidates = []
    for path in sorted(assets.glob("dist-*.js")):
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if "useInRouterContext as C" in text and "MemoryRouter as a" in text:
            candidates.append(path.name)
    if len(candidates) != 1:
        return None, f"router_chunks={candidates}"
    return candidates[0], None


def find_host_asset(assets: Path):
    matches = []
    for path in sorted(assets.glob("renderer-*.js")):
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if "function createExtensionFederationHost" in text:
            matches.append((path, text))
    if len(matches) != 1:
        return None, None, f"host_chunks={[p.name for p, _ in matches]}"
    return matches[0][0], matches[0][1], None


def main(argv):
    if len(argv) != 2:
        print(__doc__, file=sys.stderr)
        return 2
    assets = Path(argv[1])
    if not assets.is_dir():
        print(f"not a directory: {assets}", file=sys.stderr)
        return 1
    host_path, host_src, err = find_host_asset(assets)
    if err:
        print(err, file=sys.stderr)
        return 2
    if IMPORT_MARK in host_src and "__wbEnsureExtensionRouter" in host_src:
        print(f"already patched: {host_path}")
        return 0
    if IMPORT_MARK in host_src:
        print("partially patched host asset; refusing to continue", file=sys.stderr)
        return 2
    router_name, err = find_router_asset(assets)
    if err:
        print(err, file=sys.stderr)
        return 2
    if host_src.count(CLASS_ANCHOR) != 1:
        print(f"anchor_count(class)={host_src.count(CLASS_ANCHOR)} in {host_path}", file=sys.stderr)
        return 2
    if host_src.count(RENDER_ANCHOR) != 1:
        print(f"anchor_count(render)={host_src.count(RENDER_ANCHOR)} in {host_path}", file=sys.stderr)
        return 2
    import_line = (
        f'import{{C as __wbPatchUseInRouterContext,a as __wbPatchMemoryRouter}}'
        f'from"./{router_name}";\n'
    )
    out = import_line + host_src
    out = out.replace(CLASS_ANCHOR, WRAPPER + CLASS_ANCHOR, 1)
    out = out.replace(RENDER_ANCHOR, RENDER_PATCH, 1)
    try:
        backup = host_path.with_suffix(host_path.suffix + ".wb-orig")
        if not backup.exists():
            backup.write_bytes(host_path.read_bytes())
        host_path.write_text(out, encoding="utf-8")
    except OSError as exc:
        print(f"cannot write {host_path}: {exc}", file=sys.stderr)
        return 1
    print(f"patched {host_path}: bytes {len(host_src)} -> {len(out)} (router chunk {router_name})")
    print("sha256", hashlib.sha256(out.encode("utf-8")).hexdigest())
    print(f"backup {backup}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
