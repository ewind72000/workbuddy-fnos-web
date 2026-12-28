#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""给 WorkBuddy 运行时补 sandbox-center 补丁（Web 模式 Bash 工具）。

背景：Web 模式没有 Electron 主进程托管 sandbox-center。daemon 拉起的 CLI
子进程固定带 CODEBUDDY_HOST=workbuddy-desktop，CLI 的 resolveStartMode() 因此
默认走 connect-only，连不到 center 时 Bash 工具直接 fail-closed
（`center 规则快照不可用 ... 拒绝执行`）。

补丁分两层：
A) daemon 启动链复用桌面同款 SandboxCenterProcessService
   （runtime/main/daemon-app-server-main.js）：
   - 在 CellJS 容器创建后装配 host-power-events.js 的 createSandboxCenterProcessService，
     用当前登录态 uid（authService.getAccount()?.uid）、appHome/configDir
     （workbuddy-paths2.js 的 getWorkbuddyConfigDir）启动单例 center；
   - 订阅 authService.onStateChanged / productManager.onDidChange 重新 sync；
   - sync 时把 SANDBOX_CENTER_UID 写进 daemon 环境（未登录则清除），
     service 内部 ensureSandboxCenterEpochAddress 会写 SANDBOX_CENTER_IPC_ADDRESS，
     daemon 拉起的所有 CLI / sandbox-cli 子进程都会沿用同一地址；
   - 在 stopDaemonServices 中 await dispose（停 center、清 epoch 标记）。
B) 环境变量透传（兜底）：
   1) runtime/main/sidecar-manager.js：buildAgentCliRuntimeEnv 的 copyProcessEnv
      白名单增加 SANDBOX_CENTER_UID、CODEBUDDY_SANDBOX_CENTER_START_MODE（会话
      CLI 与预热池共用）；buildCliEnvFromResolved 的环境复制循环同样增加这两个
      变量（CLI sidecar 使用）。
   2) runtime/main/server.js：buildWorkbuddyHarnessProcessEnv 的环境复制循环增加
      SANDBOX_CENTER_IPC_ADDRESS、SANDBOX_CENTER_UID、CODEBUDDY_SANDBOX_CENTER_START_MODE
      （本地 harness 会话传输使用）。
   adapter/server.mjs 在 daemon 环境注入 spawn-if-missing；CLI 即使没拿到
   SANDBOX_CENTER_IPC_ADDRESS，也会按进程 pid 的 epoch 地址自启 center。

补丁点（按唯一字符串匹配，不依赖源码位置）：
- runtime/main/daemon-app-server-main.js：CellJS 容器创建后注入 daemon 级 center 装配；
  stopDaemonServices 的 hostPowerEvents.dispose 之后 await sandboxCenter.dispose。
- runtime/main/sidecar-manager.js、runtime/main/server.js：START_MODE 透传。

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
    "`SANDBOX_CENTER_UID`,"
    f"`{VAR}`,`OTEL_LOG_RAW_API_BODIES`]);"
)
SIDECAR2_OLD = (
    "for(let e of[...W,`SANDBOX_CENTER_IPC_ADDRESS`])"
    "{let t=process.env[e];t&&(s[e]=t)}"
)
SIDECAR2_NEW = (
    "for(let e of[...W,`SANDBOX_CENTER_IPC_ADDRESS`,"
    f"`SANDBOX_CENTER_UID`,`{VAR}`])"
    "{let t=process.env[e];t&&(s[e]=t)}"
)
SERVER_OLD = "for(let e of[...R._,`OTEL_LOG_RAW_API_BODIES`]){let t=n[e];t&&(i[e]=t)}"
SERVER_NEW = (
    "for(let e of[...R._,`SANDBOX_CENTER_IPC_ADDRESS`,`SANDBOX_CENTER_UID`,"
    f"`{VAR}`,`OTEL_LOG_RAW_API_BODIES`])"
    "{let t=n[e];t&&(i[e]=t)}"
)

DAEMON_ANCHOR = (
    "let I=he.t(Te,{database:F,getColorScheme:()=>C.window.getColorScheme()});"
)
DAEMON_INJECT = (
    ";/* wb-web sandbox-center: Web 模式 daemon 启动链复用桌面同款 SandboxCenterProcessService */"
    "(()=>{try{let s=require(\"./host-power-events.js\");if(typeof s.C!=\"function\")return;"
    "let l={info:(...e)=>$.info(...e),warn:(...e)=>$.warn(...e),error:(...e)=>$.error(...e)};"
    "let g=()=>{try{return I.authService?.getAccount?.()?.uid}catch{return void 0}};"
    "let c=s.C({getCurrentUid:g,resolveAppHome:f.c,resolveConfigDir:f.c,logger:l});"
    "let a=null,u=null;"
    "let sync=()=>{let e=g();try{e?process.env.SANDBOX_CENTER_UID=e:"
    "delete process.env.SANDBOX_CENTER_UID}catch{}"
    "try{let t=c.syncNow();t&&typeof t.catch==\"function\"&&"
    "t.catch(e=>l.warn(\"[SandboxCenter] sync failed:\",e))}"
    "catch(e){l.warn(\"[SandboxCenter] sync failed:\",e)}};"
    "D.sandboxCenter={service:c,dispose:async()=>{try{a&&a()}catch{}try{u&&u()}catch{}"
    "await c.dispose()}};"
    "try{a=I.authService?.onStateChanged?.(()=>sync())||null}"
    "catch(e){l.warn(\"[SandboxCenter] auth subscribe failed:\",e)}"
    "try{let t=I.productManager?.onDidChange?.(()=>sync());"
    "t&&(u=typeof t==\"function\"?t:typeof t.dispose==\"function\"?()=>t.dispose():null)}"
    "catch(e){l.warn(\"[SandboxCenter] product subscribe failed:\",e)}sync()}"
    "catch(e){try{$.warn(\"[SandboxCenter] daemon-level center init failed:\",e)}catch{}}})();"
)
DAEMON_DISPOSE_OLD = "D.hostPowerEvents?.dispose(),D.productRouteSubscription?.dispose(),"
DAEMON_DISPOSE_NEW = (
    "D.hostPowerEvents?.dispose(),"
    "await Promise.resolve(D.sandboxCenter?.dispose?.())"
    ".catch(e=>$.warn(\"[SandboxCenter] dispose failed:\",e)),"
    "D.productRouteSubscription?.dispose(),"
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
    rc = patch_file(
        os.path.join(main_dir, "sidecar-manager.js"), SIDECAR2_OLD, SIDECAR2_NEW
    )
    if rc != 0:
        return rc
    rc = patch_file(os.path.join(main_dir, "server.js"), SERVER_OLD, SERVER_NEW)
    if rc != 0:
        return rc
    daemon_file = os.path.join(main_dir, "daemon-app-server-main.js")
    rc = patch_file(daemon_file, DAEMON_ANCHOR, DAEMON_ANCHOR + DAEMON_INJECT)
    if rc != 0:
        return rc
    rc = patch_file(daemon_file, DAEMON_DISPOSE_OLD, DAEMON_DISPOSE_NEW)
    if rc != 0:
        return rc
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
