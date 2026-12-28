#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""给 WorkBuddy 运行时补 sandbox-center 启动模式透传补丁（Web 模式 Bash 工具）。

背景：Web 模式没有 Electron 主进程托管 sandbox-center。daemon 拉起的 CLI
子进程固定带 CODEBUDDY_HOST=workbuddy-desktop，CLI 的 resolveStartMode() 因此
默认走 connect-only，连不到 center 时 Bash 工具直接 fail-closed
（`center 规则快照不可用 ... 拒绝执行`）。

补丁只做一件事：让 daemon 进程环境里的 CODEBUDDY_SANDBOX_CENTER_START_MODE
透传到 CLI 子进程（默认白名单没有这个变量）。adapter/server.mjs 在 daemon
环境里注入 spawn-if-missing 后，CLI 会在首次需要时按进程 pid 的 epoch 地址
自启 sandbox-center（与独立 CLI 模式一致，不依赖 Electron 主进程）。

补丁点（按唯一字符串匹配，不依赖源码位置）：
1) runtime/main/sidecar-manager.js：buildAgentCliRuntimeEnv 的 copyProcessEnv
   白名单增加 CODEBUDDY_SANDBOX_CENTER_START_MODE（会话 CLI 与预热池共用）。
2) runtime/main/server.js：buildWorkbuddyHarnessProcessEnv 的环境复制循环增加
   同一变量（本地 harness 会话传输使用）。

用法：python3 patch_runtime_sandbox_center.py <path/to/runtime/main>
退出码：0 成功或已打过补丁 / 2 未找到唯一锚点 / 1 文件错误
"""
import hashlib
import os
import sys

VAR = "CODEBUDDY_SANDBOX_CENTER_START_MODE"

SIDECAR_OLD = (
    "copyProcessEnv(a,s,[...W,`SANDBOX_CENTER_IPC_ADDRESS`,"
    "`OTEL_LOG_RAW_API_BODIES`]);"
)
SIDECAR_NEW = (
    "copyProcessEnv(a,s,[...W,`SANDBOX_CENTER_IPC_ADDRESS`,"
    f"`{VAR}`,`OTEL_LOG_RAW_API_BODIES`]);"
)
SERVER_OLD = "for(let e of[...R._,`OTEL_LOG_RAW_API_BODIES`]){let t=n[e];t&&(i[e]=t)}"
SERVER_NEW = (
    f"for(let e of[...R._,`{VAR}`,`OTEL_LOG_RAW_API_BODIES`])"
    "{let t=n[e];t&&(i[e]=t)}"
)


def patch_file(path, old, new):
    try:
        with open(path, encoding="utf-8") as fh:
            src = fh.read()
    except OSError as exc:
        print(f"cannot read {path}: {exc}", file=sys.stderr)
        return 1

    if new in src:
        print(f"already patched: {path}")
        return 0
    count = src.count(old)
    if count != 1:
        print(
            f"anchor_count={count} (expected 1) in {path}",
            file=sys.stderr,
        )
        return 2
    out = src.replace(old, new)
    try:
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(out)
    except OSError as exc:
        print(f"cannot write {path}: {exc}", file=sys.stderr)
        return 1
    print(f"patched {path}: bytes {len(src)} -> {len(out)} (delta {len(out) - len(src)})")
    print("sha256", hashlib.sha256(out.encode("utf-8")).hexdigest())
    return 0


def main(argv):
    if len(argv) < 2:
        print(__doc__, file=sys.stderr)
        return 2
    main_dir = argv[1]
    if not os.path.isdir(main_dir):
        print(f"not a directory: {main_dir}", file=sys.stderr)
        return 1
    rc = patch_file(os.path.join(main_dir, "sidecar-manager.js"), SIDECAR_OLD, SIDECAR_NEW)
    if rc != 0:
        return rc
    rc = patch_file(os.path.join(main_dir, "server.js"), SERVER_OLD, SERVER_NEW)
    if rc != 0:
        return rc
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
