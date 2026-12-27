#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""修补 WorkBuddy Web 运行时 renderer 的两个兼容问题：
1) 资料库隐藏 keep-alive 挂载 ima 扩展时的 useLocation 崩溃；
2) ima 扩展 fallback grant 失效后 renderer 仍缓存旧 token 的问题；
3) 普通浏览器里 lexiang 页面误走 <webview> 分支导致空白的问题。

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
ROUTER_ANCHOR = (
    "let d=g.get(e);if(d){if(d.until>o()){if(!methodsSupport(d.allowedMethods,e,t))"
    "throw new f(c.METHOD_UNKNOWN,`Extension Local RPC method is unavailable: ${e}/${t}`);"
    "return s?.(),checkDemand(),invokeHostFallback(e,t,r,d.fallbackToken,d.fallbackResultVersion,"
    "void 0,n(l?.diagnostics))}g.delete(e)}"
)
ROUTER_PATCH = (
    "let d=g.get(e);if(d){if(d.until>o()){if(!methodsSupport(d.allowedMethods,e,t))"
    "throw new f(c.METHOD_UNKNOWN,`Extension Local RPC method is unavailable: ${e}/${t}`);"
    "try{s?.();checkDemand();return await invokeHostFallback(e,t,r,d.fallbackToken,"
    "d.fallbackResultVersion,void 0,n(l?.diagnostics))}catch(k){let q=k?.cause??k;"
    "if(q?.code===`PERMISSION_DENIED`||q?.code===`EXTENSION_CONTEXT_STALE`||"
    "/fallback grant is (invalid|stale)/i.test(String(q?.message??k?.message??``)))g.delete(e);"
    "else throw k}}g.delete(e)}"
)
ROUTER_MARK = "catch(k){let q=k?.cause??k;if(q?.code===`PERMISSION_DENIED`"
LEXIANG_ANCHOR = (
    "let t=(await r.getProductConfiguration?.())?.privateHost?.lexiangHost;"
    "!e&&t&&l(M(t))"
)
LEXIANG_PATCH = (
    "let t=(await r.getProductConfiguration?.())?.privateHost?.lexiangHost;"
    "!e&&t&&typeof window.__wbInvoke!==`function`&&l(M(t))"
)
LEXIANG_MARK = "typeof window.__wbInvoke!==`function`&&l(M(t))"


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


def find_lexiang_asset(assets: Path):
    matches = []
    for path in sorted(assets.glob("lexiang-*.js")):
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if LEXIANG_ANCHOR in text or LEXIANG_MARK in text:
            matches.append((path, text))
    if len(matches) != 1:
        return None, None, f"lexiang_chunks={[p.name for p, _ in matches]}"
    return matches[0][0], matches[0][1], None


def write_with_backup(path: Path, data: bytes):
    backup = path.with_suffix(path.suffix + ".wb-orig")
    if not backup.exists():
        backup.write_bytes(path.read_bytes())
    path.write_bytes(data)
    return backup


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
    host_patched = IMPORT_MARK in host_src and "__wbEnsureExtensionRouter" in host_src
    if IMPORT_MARK in host_src and not host_patched:
        print("partially patched host asset; refusing to continue", file=sys.stderr)
        return 2
    router_patched = ROUTER_MARK in host_src

    lexiang_path, lexiang_src, err = find_lexiang_asset(assets)
    if err:
        print(err, file=sys.stderr)
        return 2
    lexiang_patched = LEXIANG_MARK in lexiang_src

    if host_patched and router_patched and lexiang_patched:
        print(f"already patched: {host_path}, {lexiang_path}")
        return 0

    host_out = host_src
    router_name = None
    if host_patched and not router_patched:
        if host_src.count(ROUTER_ANCHOR) != 1:
            print(f"anchor_count(router)={host_src.count(ROUTER_ANCHOR)} in {host_path}", file=sys.stderr)
            return 2
        host_out = host_src.replace(ROUTER_ANCHOR, ROUTER_PATCH, 1)
    elif not host_patched:
        if host_src.count(CLASS_ANCHOR) != 1:
            print(f"anchor_count(class)={host_src.count(CLASS_ANCHOR)} in {host_path}", file=sys.stderr)
            return 2
        if host_src.count(RENDER_ANCHOR) != 1:
            print(f"anchor_count(render)={host_src.count(RENDER_ANCHOR)} in {host_path}", file=sys.stderr)
            return 2
        if ROUTER_MARK not in host_src:
            if host_src.count(ROUTER_ANCHOR) != 1:
                print(f"anchor_count(router)={host_src.count(ROUTER_ANCHOR)} in {host_path}", file=sys.stderr)
                return 2
        router_name, err = find_router_asset(assets)
        if err:
            print(err, file=sys.stderr)
            return 2
        import_line = (
            f'import{{C as __wbPatchUseInRouterContext,a as __wbPatchMemoryRouter}}'
            f'from"./{router_name}";\n'
        )
        host_out = import_line + host_src
        host_out = host_out.replace(CLASS_ANCHOR, WRAPPER + CLASS_ANCHOR, 1)
        host_out = host_out.replace(RENDER_ANCHOR, RENDER_PATCH, 1)
        if ROUTER_MARK not in host_out:
            host_out = host_out.replace(ROUTER_ANCHOR, ROUTER_PATCH, 1)

    lexiang_out = lexiang_src
    if not lexiang_patched:
        if lexiang_src.count(LEXIANG_ANCHOR) != 1:
            print(f"anchor_count(lexiang)={lexiang_src.count(LEXIANG_ANCHOR)} in {lexiang_path}", file=sys.stderr)
            return 2
        lexiang_out = lexiang_src.replace(LEXIANG_ANCHOR, LEXIANG_PATCH, 1)

    try:
        if host_out != host_src:
            backup = write_with_backup(host_path, host_out.encode("utf-8"))
            print(f"patched {host_path}: bytes {len(host_src)} -> {len(host_out)} (router chunk {router_name})")
            print("sha256", hashlib.sha256(host_out.encode("utf-8")).hexdigest())
            print(f"backup {backup}")
        if not lexiang_patched:
            backup = write_with_backup(lexiang_path, lexiang_out.encode("utf-8"))
            print(f"patched {lexiang_path}: bytes {len(lexiang_src)} -> {len(lexiang_out)}")
            print("sha256", hashlib.sha256(lexiang_out.encode("utf-8")).hexdigest())
            print(f"backup {backup}")
    except OSError as exc:
        print(f"cannot write renderer assets: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
