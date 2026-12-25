#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""给 WorkBuddy 运行时 main/server.js 打 OAuth 回调基址环境变量补丁。

构建脚本在本地解包官方安装包后调用本脚本。补丁只做一件事：在
`resolveMcpOAuthRedirectBase` 函数体开头插入环境变量覆盖，使守护进程接受
adapter 通过 WORKBUDDY_MCP_OAUTH_REDIRECT_BASE 传入的浏览器可达回调基址。

定位方式为按函数名匹配（不依赖任何原始源码片段），因此对同一大版本的
小幅更新也能工作；若未命中或命中多处则失败退出。

用法：python3 patch_runtime_server.py <path/to/runtime/main/server.js>
退出码：0 成功或已打过补丁 / 2 未找到唯一锚点 / 1 文件错误
"""
import hashlib
import re
import sys

FN_NAME = "resolveMcpOAuthRedirectBase"
ENV_VAR = "WORKBUDDY_MCP_OAUTH_REDIRECT_BASE"
MARKER = "__wbOAuthBase"


def main(argv):
    if len(argv) < 2:
        print(__doc__, file=sys.stderr)
        return 2
    path = argv[1]
    try:
        with open(path, encoding="utf-8") as fh:
            src = fh.read()
    except OSError as exc:
        print(f"cannot read {path}: {exc}", file=sys.stderr)
        return 1

    if MARKER in src:
        print(f"already patched: {path}")
        return 0

    pattern = re.compile(r"function\s+" + FN_NAME + r"\s*\(([^)]*)\)\s*\{")
    matches = list(pattern.finditer(src))
    if len(matches) != 1:
        print(
            f"anchor_count={len(matches)} (expected 1) for function {FN_NAME} in {path}",
            file=sys.stderr,
        )
        return 2

    match = matches[0]
    params = match.group(1)
    env_expr = "process.env"
    env_param = re.search(r"(\w+)\s*=\s*process\.env\b", params)
    if env_param:
        env_expr = env_param.group(1)

    injection = (
        f"let {MARKER}=({env_expr}).{ENV_VAR}?.trim();"
        f"if({MARKER})return {MARKER};"
    )
    out = src[: match.end()] + injection + src[match.end():]
    try:
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(out)
    except OSError as exc:
        print(f"cannot write {path}: {exc}", file=sys.stderr)
        return 1
    print(f"patched {path}: bytes {len(src)} -> {len(out)} (delta {len(out) - len(src)})")
    print("sha256", hashlib.sha256(out.encode("utf-8")).hexdigest())
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
