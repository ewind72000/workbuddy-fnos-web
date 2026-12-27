#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""提高 WorkBuddy agent-harness 出站消息的节点复杂度上限。

插件市场接口返回的 JSON 节点数超过默认 1e5，守护进程会在写 stdio 前抛
`Outbound message is too complex`，导致插件市场列表为空。这里只把节点数
上限从 1e5 提到 1e6（字节上限仍由 maxOutboundBytes 控制），不改动其他
校验逻辑。

用法：python3 patch_runtime_outbound.py <path/to/agent-harness-server.js>
退出码：0 成功或已打过补丁 / 2 未找到唯一锚点 / 1 文件错误
"""
import hashlib
import sys

ANCHOR = "s=Math.min(1e5,e)"
PATCHED = "s=Math.min(1e6,e)"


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
    if PATCHED in src:
        print(f"already patched: {path}")
        return 0
    count = src.count(ANCHOR)
    if count != 1:
        print(f"anchor_count={count} (expected 1) in {path}", file=sys.stderr)
        return 2
    out = src.replace(ANCHOR, PATCHED, 1)
    try:
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(out)
    except OSError as exc:
        print(f"cannot write {path}: {exc}", file=sys.stderr)
        return 1
    print(f"patched {path}: bytes {len(src)} -> {len(out)}")
    print("sha256", hashlib.sha256(out.encode("utf-8")).hexdigest())
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
