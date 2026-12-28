#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""修补 WorkBuddy Web 运行时 renderer 的两个兼容问题：
1) 资料库隐藏 keep-alive 挂载 ima 扩展时的 useLocation 崩溃；
2) ima 扩展 fallback grant 失效后 renderer 仍缓存旧 token 的问题；
3) 普通浏览器里 lexiang 页面误走 <webview> 分支导致空白的问题；
4) 侧边栏分组（新版 Flat 视图）里定时任务分组「查看更多」无反应的问题。
5) 普通浏览器里 lexiang 授权页（AuthGuide）创建 Electron <webview> 导致
   点击「立即前往授权」后主区域空白的问题：Web 适配层（window.__wbWebAdapter）
   下改用 iframe，Electron 桌面模式仍保持 <webview>。
6) 诊断补丁（临时）：toast.error 调用时向 /_wb/diag 上报 message 与调用栈，
    用于定位只在用户设备上出现的渲染层报错（如 t.list is not a function）；
7) 窄屏（手机 Web，≤640px）点击定时任务「运行记录」里的会话条目时，不再
   打开/保留全屏的运行记录抽屉：否则路由切到会话后抽屉仍盖住主区，用户看到
   「点击没反应」。窄屏点击条目直接关闭抽屉，由路由定位到会话；桌面端保持
   原抽屉行为。
8) 骨架页（skeleton/skeleton-bootstrap.js）在 25 秒后仍未收到启动完成信号时
   显示「启动失败 / 重启」弹窗。慢网加载约 47MB 的前端资产很容易超过 25 秒，
   导致误报。Web 适配层（window.__wbWebAdapter）放宽到 120 秒；Electron 桌面
   模式保持 25 秒。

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
    "!e&&t&&!window.__wbWebAdapter&&l(M(t))"
)
LEXIANG_MARK = "!window.__wbWebAdapter&&l(M(t))"
AUTH_ANCHOR = (
    "let t=document.createElement(`webview`);return t.setAttribute(`src`,s),"
    "t.className=`lexiang-auth-webview`,e.appendChild(t)"
)
AUTH_PATCH = (
    "let t=document.createElement(window.__wbWebAdapter?`iframe`:`webview`);"
    "return t.setAttribute(`src`,s),t.className=`lexiang-auth-webview`,e.appendChild(t)"
)
AUTH_MARK = "createElement(window.__wbWebAdapter?`iframe`:`webview`)"
FLAT_SHOWMORE_ANCHOR = (
    "St=(0,Q.useCallback)((e,n)=>{if(ut.current.has(e)){mt(r=>{let i=r[e]??3"
)
FLAT_SHOWMORE_PATCH = (
    "St=(0,Q.useCallback)((e,n)=>{if(!fn&&ut.current.has(e)){mt(r=>{let i=r[e]??3"
)
FLAT_COLLAPSE_ANCHOR = (
    "for(let n of e)ut.current.has(n)||r[n]===void 0||(delete r[n],persistGroupVisibleCount(n,5),i=!0)"
)
FLAT_COLLAPSE_PATCH = (
    "for(let n of e)(!fn&&ut.current.has(n))||r[n]===void 0||(delete r[n],persistGroupVisibleCount(n,5),i=!0)"
)
FLAT_MARK_SHOW = "if(!fn&&ut.current.has(e)){mt(r=>{let i=r[e]??3"
FLAT_MARK_COLLAPSE = "for(let n of e)(!fn&&ut.current.has(n))||r[n]===void 0||("
TOAST_ANCHOR = "toast.error=(e,t={})=>toast({...t,message:e,type:`error`})"
TOAST_PATCH = (
    "toast.error=(e,t={})=>{try{window.__wbDiag&&window.__wbDiag(`toast.error`,"
    "{message:String(e),stack:(new Error).stack})}catch(ww){}"
    "return toast({...t,message:e,type:`error`})}"
)
TOAST_MARK = "window.__wbDiag&&window.__wbDiag(`toast.error`"
MOBILE_RUNS_ANCHOR = (
    "c.detail.open(S?{view:`custom`,conversationId:n,surfaceId:`automation-artifact`,"
    "ownerId:`automation-artifact:${r}`,data:{automationId:t,recordId:r,artifactId:S}}:"
    "{view:`custom`,conversationId:n,surfaceId:`automation-runs`,ownerId:`automation-runs:${t}`,"
    "data:{automationId:t,recordId:r},widthSlot:j0,restoreAfterArtifactsClosed:!0}),"
    "a(`/conversation/${encodeURIComponent(n)}${w}`)"
)
MOBILE_RUNS_PATCH = (
    "(window.innerWidth<=640&&!S?l.close():c.detail.open(S?{view:`custom`,"
    "conversationId:n,surfaceId:`automation-artifact`,ownerId:`automation-artifact:${r}`,"
    "data:{automationId:t,recordId:r,artifactId:S}}:{view:`custom`,conversationId:n,"
    "surfaceId:`automation-runs`,ownerId:`automation-runs:${t}`,data:{automationId:t,"
    "recordId:r},widthSlot:j0,restoreAfterArtifactsClosed:!0})),"
    "a(`/conversation/${encodeURIComponent(n)}${w}`)"
)
MOBILE_RUNS_MARK = "window.innerWidth<=640&&!S?l.close():c.detail.open("
MOBILE_ROUTE_ANCHOR = "w.current!==y&&(w.current=y,i.view.detail.open(S?"
MOBILE_ROUTE_PATCH = "w.current!==y&&window.innerWidth>640&&(w.current=y,i.view.detail.open(S?"
MOBILE_ROUTE_MARK = "w.current!==y&&window.innerWidth>640&&(w.current=y,i.view.detail.open(S?"
SKELETON_ANCHOR = "setTimeout(()=>{b||V()},25e3)"
SKELETON_PATCH = "setTimeout(()=>{b||V()},window.__wbWebAdapter?12e4:25e3)"
SKELETON_MARK = "window.__wbWebAdapter?12e4:25e3"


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


def find_flat_asset(assets: Path):
    matches = []
    for path in sorted(assets.glob("*.js")):
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if FLAT_SHOWMORE_ANCHOR in text or FLAT_MARK_SHOW in text:
            matches.append((path, text))
    if len(matches) != 1:
        return None, None, f"flat_chunks={[p.name for p, _ in matches]}"
    return matches[0][0], matches[0][1], None


def find_auth_asset(assets: Path):
    matches = []
    for path in sorted(assets.glob("auth-*.js")):
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if AUTH_ANCHOR in text or AUTH_MARK in text:
            matches.append((path, text))
    if len(matches) != 1:
        return None, None, f"auth_chunks={[p.name for p, _ in matches]}"
    return matches[0][0], matches[0][1], None


def find_toast_asset(assets: Path):
    matches = []
    for path in sorted(assets.glob("toast-manage-*.js")):
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if TOAST_ANCHOR in text or TOAST_MARK in text:
            matches.append((path, text))
    if len(matches) != 1:
        return None, None, f"toast_chunks={[p.name for p, _ in matches]}"
    return matches[0][0], matches[0][1], None


def find_common_asset(assets: Path):
    matches = []
    for path in sorted(assets.glob("common-*.js")):
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if (MOBILE_RUNS_ANCHOR in text or MOBILE_RUNS_MARK in text
                or MOBILE_ROUTE_ANCHOR in text or MOBILE_ROUTE_MARK in text):
            matches.append((path, text))
    if len(matches) != 1:
        return None, None, f"common_chunks={[p.name for p, _ in matches]}"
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
    skeleton_path = assets.parent / "skeleton" / "skeleton-bootstrap.js"
    if not skeleton_path.is_file():
        print(f"missing skeleton bootstrap: {skeleton_path}", file=sys.stderr)
        return 2
    try:
        skeleton_src = skeleton_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        print(f"cannot read skeleton bootstrap: {exc}", file=sys.stderr)
        return 1
    skeleton_patched = SKELETON_MARK in skeleton_src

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

    flat_path, flat_src, err = find_flat_asset(assets)
    if err:
        print(err, file=sys.stderr)
        return 2
    flat_show_patched = FLAT_MARK_SHOW in flat_src
    flat_collapse_patched = FLAT_MARK_COLLAPSE in flat_src
    flat_patched = flat_show_patched and flat_collapse_patched
    auth_path, auth_src, err = find_auth_asset(assets)
    if err:
        print(err, file=sys.stderr)
        return 2
    auth_patched = AUTH_MARK in auth_src
    toast_path, toast_src, err = find_toast_asset(assets)
    if err:
        print(err, file=sys.stderr)
        return 2
    toast_patched = TOAST_MARK in toast_src
    common_path, common_src, err = find_common_asset(assets)
    if err:
        print(err, file=sys.stderr)
        return 2
    mobile_runs_patched = MOBILE_RUNS_MARK in common_src
    mobile_route_patched = MOBILE_ROUTE_MARK in common_src
    mobile_patched = mobile_runs_patched and mobile_route_patched
    if (host_patched and router_patched and lexiang_patched and flat_patched
            and auth_patched and toast_patched and mobile_patched and skeleton_patched):
        print(f"already patched: {host_path}, {lexiang_path}, {flat_path}, "
              f"{auth_path}, {toast_path}, {common_path}, {skeleton_path}")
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

    flat_out = flat_src
    for anchor, patch, label, already in (
        (FLAT_SHOWMORE_ANCHOR, FLAT_SHOWMORE_PATCH, "showmore", flat_show_patched),
        (FLAT_COLLAPSE_ANCHOR, FLAT_COLLAPSE_PATCH, "collapse", flat_collapse_patched),
    ):
        if already:
            continue
        if flat_out.count(anchor) != 1:
            print(f"anchor_count(flat_{label})={flat_out.count(anchor)} in {flat_path}", file=sys.stderr)
            return 2
        flat_out = flat_out.replace(anchor, patch, 1)

    auth_out = auth_src
    if not auth_patched:
        if auth_src.count(AUTH_ANCHOR) != 1:
            print(f"anchor_count(auth)={auth_src.count(AUTH_ANCHOR)} in {auth_path}", file=sys.stderr)
            return 2
        auth_out = auth_src.replace(AUTH_ANCHOR, AUTH_PATCH, 1)

    toast_out = toast_src
    if not toast_patched:
        if toast_src.count(TOAST_ANCHOR) != 1:
            print(f"anchor_count(toast)={toast_src.count(TOAST_ANCHOR)} in {toast_path}", file=sys.stderr)
            return 2
        toast_out = toast_src.replace(TOAST_ANCHOR, TOAST_PATCH, 1)

    common_out = common_src
    if not mobile_runs_patched:
        if common_src.count(MOBILE_RUNS_ANCHOR) != 1:
            print(f"anchor_count(mobile_runs)={common_src.count(MOBILE_RUNS_ANCHOR)} in {common_path}",
                  file=sys.stderr)
            return 2
        common_out = common_out.replace(MOBILE_RUNS_ANCHOR, MOBILE_RUNS_PATCH, 1)
    if not mobile_route_patched:
        if common_out.count(MOBILE_ROUTE_ANCHOR) != 1:
            print(f"anchor_count(mobile_route)={common_out.count(MOBILE_ROUTE_ANCHOR)} in {common_path}",
                  file=sys.stderr)
            return 2
        common_out = common_out.replace(MOBILE_ROUTE_ANCHOR, MOBILE_ROUTE_PATCH, 1)

    skeleton_out = skeleton_src
    if not skeleton_patched:
        if skeleton_src.count(SKELETON_ANCHOR) != 1:
            print(f"anchor_count(skeleton)={skeleton_src.count(SKELETON_ANCHOR)} in {skeleton_path}",
                  file=sys.stderr)
            return 2
        skeleton_out = skeleton_src.replace(SKELETON_ANCHOR, SKELETON_PATCH, 1)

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
        if not flat_patched:
            backup = write_with_backup(flat_path, flat_out.encode("utf-8"))
            print(f"patched {flat_path}: bytes {len(flat_src)} -> {len(flat_out)}")
            print("sha256", hashlib.sha256(flat_out.encode("utf-8")).hexdigest())
            print(f"backup {backup}")
        if not auth_patched:
            backup = write_with_backup(auth_path, auth_out.encode("utf-8"))
            print(f"patched {auth_path}: bytes {len(auth_src)} -> {len(auth_out)}")
            print("sha256", hashlib.sha256(auth_out.encode("utf-8")).hexdigest())
            print(f"backup {backup}")
        if not toast_patched:
            backup = write_with_backup(toast_path, toast_out.encode("utf-8"))
            print(f"patched {toast_path}: bytes {len(toast_src)} -> {len(toast_out)}")
            print("sha256", hashlib.sha256(toast_out.encode("utf-8")).hexdigest())
            print(f"backup {backup}")
        if not mobile_patched:
            backup = write_with_backup(common_path, common_out.encode("utf-8"))
            print(f"patched {common_path}: bytes {len(common_src)} -> {len(common_out)}")
            print("sha256", hashlib.sha256(common_out.encode("utf-8")).hexdigest())
            print(f"backup {backup}")
        if not skeleton_patched:
            backup = write_with_backup(skeleton_path, skeleton_out.encode("utf-8"))
            print(f"patched {skeleton_path}: bytes {len(skeleton_src)} -> {len(skeleton_out)}")
            print("sha256", hashlib.sha256(skeleton_out.encode("utf-8")).hexdigest())
            print(f"backup {backup}")
    except OSError as exc:
        print(f"cannot write renderer assets: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
