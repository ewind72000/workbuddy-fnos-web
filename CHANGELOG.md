# Changelog

本项目采用 [语义化版本](https://semver.org/lang/zh-CN/) 约定，版本号对应适配的 WorkBuddy 官方版本。

## v5.11.8 修订 — 2026-12-27（未发布）

### 修正（2026-12-28）
- 修复 Web 模式 daemon 级 sandbox-center 部署后未启动（2026-12-28）：§30 方案部署 `37a0e10` 后补丁已生效，但 daemon 未拉起 center。排查发现 `runtime/main/server.js` 已有 `assembleSandboxCenterHost()` 内置装配，只有 `bootstrapWorkbuddyAppServer` 的 `assembleSandboxCenter===true` 时启用，而 daemon 的 `bootstrapDaemon` 包装层没有透传该选项。`scripts/patch_runtime_sandbox_center.py` 改为在 `runtime/main/daemon-bootstrap.js` 的 `bootstrapWorkbuddyAppServer` 调用参数中按 `WORKBUDDY_WEB_SHARED_CENTER=1` 启用内置装配，并幂等清理 §30 注入到 `daemon-app-server-main.js` 的旧装配与 dispose；保留环境变量白名单透传。`fpk/patched/app/adapter/server.mjs` 的 daemon `childEnv` 增加 `WORKBUDDY_WEB_SHARED_CENTER=1`；`p1-hotfix-deploy.sh` 备份/回收 `daemon-bootstrap.js` 属主；自测新增内置装配与旧注入清理断言。验证：运行时副本补丁清理旧注入并通过、二次幂等、四个 JS `node --check`、`tests/adapter/selftest_adapter_p1.sh` 通过；生效需 root 重新执行部署。详见 `docs/dual-mode-plan.md` §31。
- 增强 Web 模式 Bash 沙箱：sandbox-center 改为 daemon 级共享（与桌面同构，2026-12-28）。`scripts/patch_runtime_sandbox_center.py` 新增对 `runtime/main/daemon-app-server-main.js` 的补丁：在 CellJS 容器创建后复用 `host-power-events.js` 的 `createSandboxCenterProcessService`（`getCurrentUid` 取 `I.authService.getAccount()?.uid`，`resolveAppHome`/`resolveConfigDir` 取 `getWorkbuddyConfigDir`），订阅 `authService.onStateChanged` 与 `productManager.onDidChange` 重新 `syncNow()`，同步写入/清除 `SANDBOX_CENTER_UID`，由 service 写入 `SANDBOX_CENTER_IPC_ADDRESS` 供 daemon 拉起的 CLI/harness/sandbox-cli 共用同一 epoch socket；`stopDaemonServices` 中 `await` 其 `dispose()`。原 `CODEBUDDY_SANDBOX_CENTER_START_MODE` 透传保留为兜底。`p1-hotfix-deploy.sh` 备份并回收 `daemon-app-server-main.js` 属主；自测补充装配/订阅/清理与缺锚点断言。验证：临时副本补丁幂等、`node --check`、隔离测试 service 拉起 sandbox-center 并生成 socket、dispose 后清理、`tests/adapter/selftest_adapter_p1.sh` 通过；生效需 root 执行 `bash scripts/p1-hotfix-deploy.sh` 后验证 Bash。详见 `docs/dual-mode-plan.md` §30。
- 修复 Web 模式交互会话 Bash 工具全部失败（`SandboxError 0xFFFFF826 ... center 规则快照不可用 ... 拒绝执行`，2026-12-28）：桌面模式的 sandbox-center 由 Electron 主进程（`runtime/main/main-bootstrap.js` 的 `startSandboxCenterStep` / `host-power-events.js`）托管，Web 模式 daemon 链不启动它；而 daemon 拉起的 CLI 子进程固定带 `CODEBUDDY_HOST=workbuddy-desktop`，CLI `resolveStartMode()` 默认 `connect-only`，连不到 center 即 fail-closed。`fpk/patched/app/adapter/server.mjs` 在 spawn daemon 的 `childEnv` 注入 `CODEBUDDY_SANDBOX_CENTER_START_MODE=spawn-if-missing`（尊重已有同名环境变量）；新增 `scripts/patch_runtime_sandbox_center.py` 在 `runtime/main/sidecar-manager.js` 的 `buildAgentCliRuntimeEnv` 与 `runtime/main/server.js` 的 `buildWorkbuddyHarnessProcessEnv` 环境复制白名单补上该变量，使 CLI/本地 harness 会话按进程 pid 的 epoch 地址自启 `runtime/cli/vendor/sandbox/*/sandbox-center`（与独立 CLI 模式一致）；`build-fpk.sh`、`p1-hotfix-deploy.sh` 接入补丁并备份/回收 `runtime/main` 两个文件属主；`tests/adapter/selftest_adapter_p1.sh` 补齐断言。已验证：补丁脚本幂等/缺锚点失败、`node --check`、`buildAgentCliRuntimeEnv` 透传输出、`sandbox-center` 以临时 appHome + 合法 epoch 地址可拉起并建 socket、自测通过；生效需 root 执行 `bash scripts/p1-hotfix-deploy.sh` 后在交互会话跑一条 Bash 命令确认。详见 `docs/dual-mode-plan.md` §29。
- 修复 PC 普通浏览器下「发现 → ima」报错/登录页与「发现 → 乐享知识库」授权页异常（2026-12-28）：fnOS「WorkBuddy 桌面」自带 Chromium 的 UA 含 `WorkBuddy/5.11.8`，ima 远端页据此加载 `WorkBuddyBridge`、复用宿主授权，而普通 PC 浏览器 UA 不含该标识，只能落到 ima 自身登录页或「出错了 / 重试」；同宽下乐享 OAuth iframe 也可能停在登录页或白屏。`fpk/patched/app/adapter/shim.js` 将原生 ima 知识库面板的启用条件改为「宽度 < 600px 或 UA 不含 WorkBuddy/LearnBuddy」（非 WorkBuddy UA 在任意宽度都隐藏远端 iframe、复用宿主扩展 API，桌面宽度最大 760px 居中）；乐享授权提示条改为全宽度生效（手机提示改用「其他登录方式」手机号/腾讯统一身份，PC 增加「新窗口打开授权页」+「刷新授权页」并保持 iframe 自适应高度）；`tests/adapter/selftest_adapter_p1.sh` 补充断言；CDP 以普通 UA（HeadlessChrome，1440×900 与 360×800）通过 `/tmp/pc-harness.mjs` 拦截注入本地 shim 实测 ima 原生面板（知识库列表、md 预览）与乐享提示条（窄/宽两种文案）正常。详见 `docs/dual-mode-plan.md` §28。
- 修复手机端（<600px）内嵌窗口与「发现」中 ima/乐享知识库显示异常（2026-12-28）：设置等子窗口不运行主壳移动布局 hook，窄屏仍按桌面双列导航渲染；`ima.qq.com` 嵌入页为固定 880px 桌面页面且普通浏览器 UA 下无法启用 WorkBuddy 免登，登录入口被裁切；`.layout-window-frame` 行内 `min-width:400px` 导致乐享授权 iframe 在 360/390 屏溢出，乐享移动登录页「微信登录」走 `weixin://` 深链在 WebView 内报 `ERR_UNKNOWN_URL_SCHEME`。`fpk/patched/app/adapter/shim.js` 新增 `installMobileLayoutFixes()`（窄窗 <600px，≥624px 退出，给 `body` 补 `wb-mobile-layout` 并覆盖窄屏 `min-width`）、`installMobileImaPanel()`（窄屏在 `.ima-library-view` 内渲染原生 ima 知识库面板：知识库分组/搜索、文件夹浏览、文件分页、按 API 返回的 `preview_url`/`download_url` 预览图片、文本、PDF/Office iframe 及笔记提示，宽屏或切走时卸载并还原官方 iframe）、`installMobileLexiangHint()`（乐享授权 iframe 顶部提示改用手机号/腾讯统一身份或电脑端授权并提供刷新按钮）；`tests/adapter/selftest_adapter_p1.sh` 补充断言。CDP 移动端（360×800，脚手架 `/tmp/mob-harness.mjs` 控制口 9334）实测设置横向导航、ima 知识库/搜索/文件夹/图片预览/PDF 预览、乐享提示条与授权 iframe 正常；`node --check`、自检通过。详见 `docs/dual-mode-plan.md` §27。
- 修复 Web 模式顶栏搜索按钮与导航栏菜单无反应（2026-12-28）：普通浏览器中缺失 Electron 主进程的窗口管理能力，搜索按钮调用 `wb.windows.open({appId:'global-search'})` 无 handler，菜单「关于/设置/诊断工具/资源占用/编辑」等命令经 host bridge 或 daemon transport 的 `executeMenuCommand` 通道后无应答。`fpk/patched/app/adapter/shim.js` 新增 `createWebWindowManager`（本地窗口层：global-search/settings 等独立窗口 iframe，单实例复用、窗口画布/任务栏/拖动/缩放、最小化/最大化/关闭/焦点、`wb:windows:*` 请求与 opened/closed/stateChanged/message 事件、`navigate`/`postMessage`/`consumeMessages`/`ackMessage`、`getInitialPayload`），并补齐 `window.__wbHostMenuCommand` 与 `executeMenuCommand` 本地处理（设置、关于、检查更新提示、帮助文档、诊断工具、意见反馈、打开服务器日志目录、资源占用、编辑撤销/重做/剪切/复制/粘贴/全选）；`server.mjs` 将 `LOG_FOLDER` 注入 shim 供「打开日志目录」提示。CDP 9222 实测搜索、设置、关于、诊断工具、资源占用、日志目录、意见反馈、编辑菜单通过，详见 `docs/dual-mode-plan.md` §26。
- 修复 PC 浏览器慢网环境下 WorkBuddy 显示「启动失败 / 重启」弹窗（2026-12-28）：根因是骨架页 `skeleton/skeleton-bootstrap.js` 的 25 秒启动看门狗，而首屏约 47.75MB / 801 个请求的渲染资产未压缩（本地 6.56s 才移除骨架），慢网加载超过 25 秒即误报。`fpk/patched/app/adapter/server.mjs` 新增静态资源内容协商：文本类资产（js/css/html/json/svg/map/txt 等，≥1KB）按需 gzip（按 size+mtime 缓存，上限 48MB）并输出弱 ETag，`If-None-Match` 命中直接 304，保留 `Cache-Control: no-cache` 与 `Vary: Accept-Encoding`，覆盖 renderer 资产与 `/_wb/ext/` 两处静态服务；`scripts/patch_runtime_renderer.py` 新增骨架页补丁（Web 适配层 `window.__wbWebAdapter` 下 25s → 120s，桌面模式不变）；`scripts/p1-hotfix-deploy.sh` 备份骨架页并回收属主；新增 `tests/adapter/selftest_static_assets.mjs` 验证 gzip/304/明文/HEAD，自测脚本同步覆盖。详见 `docs/dual-mode-plan.md` §25。

### 修正
- 双模式入口自动跳转（方案 A）：fnOS 应用中心的「WorkBuddy」与「WorkBuddy 桌面」两个快捷方式实际都指向根入口 `/<令牌>`，桌面模式下点击两者均落到「当前为桌面模式」503 指引页。gateway 现改为按当前模式自动 302：Web 模式访问 `/<令牌>/desktop[/...]` → `/<令牌>/`；桌面模式访问 `/<令牌>/` 等非 `desktop/` 的带令牌路径 → `/<令牌>/desktop/`；`/<令牌>/desktop` 仍 302 补齐斜杠；仅模式切换中 / 模式文件不可用时保留 503 说明页。涉及 `fpk/patched/app/gateway/server.mjs`、`tests/gateway/selftest_gateway.sh`、`README.md`、`docs/dual-mode-plan.md` §21。
- 修正桌面入口页响应重复 `Content-Length`：KasmVNC 返回混合大小写 `Content-length`，gateway 原只删除 `Content-Length` 与 `content-length`，注入 `<head>` 脚本后又写入新的 `Content-Length`，导致浏览器报 `ERR_RESPONSE_HEADERS_MULTIPLE_CONTENT_LENGTH`。现按大小写不敏感的方式清除上游 `content-length` / `content-encoding` 再写入新值；selftest 模拟该头并断言仅一个 `Content-Length` 且与 body 长度一致。
- 新增 `scripts/gateway-hotfix-deploy.sh`：root 下备份后热替换已安装的 `gateway/server.mjs` 并重启 App Center 应用、等待 health；用于不停机重装即可应用方案 A。
- 修复 Web 模式下「发现 → 乐享知识库」点击「立即前往授权」后空白：授权页组件 `AuthGuide` 原使用 Electron `<webview>`，普通浏览器不存在该元素。`scripts/patch_runtime_renderer.py` 新增唯一锚点补丁，在 Web 适配层（`window.__wbWebAdapter` 为真）改用 `<iframe>`，桌面 Electron 保持 `<webview>`；`p1-hotfix-deploy.sh` 备份 `auth-*.js`，自测补充对应断言与幂等验证。另：`发现 → ima` 在普通浏览器中因 ima 远端页按 `navigator.userAgent` 选择宿主桥（仅 UA 含 `WorkBuddy`/`LearnBuddy` 时启用免登），只能点击面板内「立即登录」使用 ima 自身扫码登录；Web/桌面共用 UA 的方案不适用，详见 `docs/dual-mode-plan.md` §22。
- 诊断补丁（临时，定位手机端 `t.list is not a function`）：`shim.js` 新增 `window.__wbDiag` 前端上报（window error / unhandledrejection / console.error / 最近点击轨迹），`adapter/server.mjs` 新增 `POST /_wb/diag` 将上报写入 `adapter.log`（`frontend-diag` 前缀）并给渲染静态资源响应加 `Cache-Control: no-cache`；`scripts/patch_runtime_renderer.py` 新增 toast 诊断补丁（`toast.error` 调用时上报 message+stack）。`p1-hotfix-deploy.sh` 备份 `toast-manage-*.js` 并在成功后提示日志查看命令。详见 `docs/dual-mode-plan.md` §23。

- 修复会话能打开但内容一直是骨架、定时任务运行记录点开会话「没反应」（2026-12-28）：路径改写把 `sessions.cwd` 迁到 `/vol2/...` 新路径，但 `projects/` 历史目录名仍按旧 cwd 压缩（如 `home-ewind72000-WorkBuddy-…`），daemon 按新 cwd 找不到会话 jsonl（`history-missing`），且窄屏（≤640px）下运行记录详情抽屉会全屏盖住主区。新增 `scripts/fix-projects-legacy-links.py`（默认 dry-run，`--apply` 仅硬链接新增、不动旧数据）按 `sessions.cwd` 补齐期望项目目录；`scripts/patch_runtime_renderer.py` 新增窄屏补丁：点击运行记录条目直接关闭抽屉、路由到会话后不再自动重开抽屉；新增 `scripts/p2-hotfix-deploy.sh`（root，先补历史再跑 P1 热修复）。自测在 `tests/adapter/selftest_adapter_p1.sh` 补充 fixture 与断言。

## v5.11.8 — 2026-12-26

首个公开版本，适配 WorkBuddy **5.11.8**（fnOS 原生 Web 端口）。

### 新增
- `fpk/patched/app/adapter/`：HTTP + WebSocket 适配层（`server.mjs`、`daemon-entry.cjs`、`shim.js`），把守护进程的 stdio JSON-RPC 桥接到浏览器，并提供 MCP OAuth 回调页、at-rest 凭据引导回放与桌面 RPC 本地应答。
- `fpk/base/`：fnOS 应用包骨架，含 manifest（`version=5.11.8`、`service_port=28471`、依赖应用 `nodejs_v22`）、安装/升级/卸载回调与安装向导。
- `scripts/`：`build-fpk.sh`（从官方 Linux `.deb` 本地构建 `.fpk`）、部署、迁移、路径重写、回滚、OAuth 运行时补丁等脚本。
- `tests/callback-bridge/`：MCP OAuth 回调桥与 WebSocket RPC 的自测与探针脚本。
- 双模式 M2：`fpk/base/app/ui/config` 增加「WorkBuddy 桌面」第二入口（`/<wizard_path>/desktop/`）；gateway 新增 `/_wb/panel` 状态/切换页（token/cookie 鉴权 + 同源 Origin + CSRF HMAC），通过 `--control-cmd`（默认由 `cmd/main` 传入自身路径）仅以固定参数 `set-mode web|desktop` 调用同一套生命周期，展示阶段/控制输出与失败原因，不引入 root supervisor，不拼接任意命令/路径。
- `tests/gateway/selftest_gateway.sh`：gateway 路由、鉴权、模式切换页、控制命令成功/失败与降级提示的隔离自测。
- `scripts/preflight-desktop-deps.sh`：桌面双模式依赖预检（用户/命令/Node/KasmVNC/Electron/runtime/Chromium/字体/端口/display）。
- M0 收尾实测记录（§14）：真实 chromium 下 Web 冷启动 4.9s、web→desktop 5.4s、desktop→web 8.2s；稳态 idle PSS 桌面约 1062MiB、Web 约 1247MiB；依赖预检 FAIL=0/WARN=1（默认 CDP 端口 9222 被既有进程占用）；组件体积：Web-only fpk 302MB、runtime 786MB、KasmVNC 9.2MB、Electron 树 1.6GB。
- 双模式（Web + 桌面）M1：`cmd/main` 状态机与 `set-mode`/`mode-status`、常驻 gateway 的 `etc/mode` 路由与切换中 503、双后端启停/预检/回滚、崩溃残留清理、HOME 软链共享 `.workbuddy`；详见 `docs/dual-mode-plan.md` §12。
- M3 双模式打包与许可：`scripts/build-fpk.sh` 默认打包 Electron 树（去重 `resources/app.asar` 与 `app.asar.unpacked`）与 KasmVNC 1.5.2，`--no-desktop` 产出纯 Web 包，`--electron-root` 支持离线开发树，`DEB_URL`+`DEB_SHA256` 强制校验；新增 `deps.lock.json`、`THIRD_PARTY.md`、`COPYRIGHT.md`、`.github/workflows/build-fpk.yml`、`tests/build/selftest_build.sh` 与 asar fixture；真实双模式 fpk 实测 606,067,874 字节（约 578MiB，sha256 `34242058…`）；详见 `docs/dual-mode-plan.md` §15。
- `README.md`、`NOTICE`、`LICENSE`（MIT）。

### 修正
- `patch_runtime_renderer.py` 扩展：`createExtensionInvokeRouter` 的 fallback grant 缓存遇 `PERMISSION_DENIED` / `EXTENSION_CONTEXT_STALE` / `fallback grant is invalid/stale` 时清缓存并重试一次；lexiang 远程页在 Web 适配层（`window.__wbWebAdapter = true`，无 Electron `<webview>`）回落到原生 iframe 分支，修复「乐享知识库打开空白」。
- 新增 `scripts/patch_runtime_renderer.py`：修复「资料库」tab 的隐藏 keep-alive `<wb-extension>` 挂载 ima 远程组件时，因 `useLocation` 缺少 react-router context 导致的崩溃；当远程组件不在宿主 Router 内时包一层共享 `MemoryRouter`，并接入 `build-fpk.sh` 与 `p1-hotfix-deploy.sh`。
- 修正 README 中 `DCR` 的拼写。
- 补齐设置页依赖的桌面本地 RPC 默认应答：`app:getAutoLaunchEnabled`（false）、`app:setAutoLaunchEnabled`、`window:getBundledRuntimeConfig`（与桌面默认一致）与 `window:saveBundledRuntimeConfig`，修复「设置 → 通用/安全中心」报 `No handler for ...` 的噪音。
- 新增 `shim.js` 的 `wb-cover://cover/?u=...` 还原桥：外观设置里的封面图片在浏览器下还原回原始 https 地址，避免 `ERR_UNKNOWN_URL_SCHEME`。
- 新增 `scripts/patch_runtime_outbound.py`：把 agent-harness 出站消息的节点复杂度上限从 `1e5` 提到 `1e6`（字节上限不变），修复「应用市场 / plugin.getPluginMarketplaces」的 `Outbound message is too complex`；`scripts/build-fpk.sh` 构建时自动调用，锚点缺失/重复时显式失败退出。
- 新增 `scripts/p1-hotfix-deploy.sh`：root 下备份后热替换 adapter/server.mjs、shim.js 并给 runtime 的 agent-harness-server.js 打补丁，重启应用并等待 health；适配已正式安装的 App Center 应用。
- 新增 `tests/adapter/selftest_adapter_p1.sh`；`tests/build/selftest_build.sh` 增加 runtime outbound 补丁断言，fixture asar 补上 agent-harness fixture。
- 修正 gateway `tokenInPath()` 切片错误导致 `/token/desktop/` 入口被误判为 Web 入口；修正双模式切换锁被后台子进程继承与 daemon 子进程清理范围过宽的问题。
- 修正无头 Chromium 经 `runuser` 以包用户启动时缺少 `HOME`/`XDG_*`，导致 crashpad 报 `--database is required`；启动前同步修正浏览器 profile 与 HOME 子目录属主。
- 修正以 root 运行 `cmd/main` 时 `var/run` 归 root 所有，导致桌面启动器写 pid 报 `Permission denied`；新增 `prepare_runtime_dirs` 在启动/加锁前将运行目录交给包用户，`mode-generation` 原子写入，`dbus-daemon` 改为以包用户启动。
- 加固桌面停止/残留清理：按本实例唯一参数与脚本路径匹配（不碰旧版或 fygo 桌面），确认 Xkasmvnc 退出后才释放 X lock/socket，避免产生孤儿 X 服务并误报 display 冲突。
- 修正 Web 适配层扩展资源 URL 未携带门禁 token，导致部分扩展图标/资源请求因不带 cookie 被 gateway 401：`rewriteExtensionUrls` 现在把 `/<token>` 前缀一并写入 URL，gateway 按 token 路径放行、adapter 剥离后继续由 `/_wb/ext/` 提供文件。
- 修正 Web 适配层与内置扩展的互通：把扩展下发的 `wb-extension://<id>/...` 资源 URL 改写为 `/_wb/ext/<id>/...` 并由适配层静态服务，同时在 `wb:invoke` 的 Web 上下文中注入 main 窗口的 trusted subject，修复「数据导入」等扩展页的 `Extension Local RPC caller identity is missing` 报错。
- 修正 Web 适配层 `localModels.getDeploymentPlan` 返回 `{}` 导致「设置 → 模型」页崩溃（读取 `engine.ready`）：返回结构合法的默认计划，模型设置页可正常打开并展示模型列表。
- 修正「设置 → 套餐与积分」内嵌 iframe 因第三方 Cookie 被浏览器拦截导致扫码后仍停留在二维码的问题：改为提示并在新标签页打开官方登录/套餐页面。
- 补充 Web 适配层网络上下文：`WB_OAUTH_REDIRECT_BASE` 未设置时 `cmd/main` 自动使用本机首个 LAN IPv4（`http://<LAN_IP>:28471/_wb`）；部署 at-rest 凭据引导文件后云端 API 401 问题消失。
- `fpk/base/cmd/main` 启动参数加 `--user-agent`（由 Chromium 主版本拼出 `Mozilla/5.0 ... Chrome/<ver>.0.0.0 Safari/537.36 WorkBuddy/5.11.8`，支持 `WB_BROWSER_UA` 覆盖）：ima 知识库页面只在 UA 匹配 `workbuddy|learnbuddy` 时才加载 WorkBuddyBridge；默认 `HeadlessChrome` UA 会选到未实现的 WOt 桥，修复「发现 → ima」加载不出数据。
- `adapter/server.mjs` 为 daemon 子进程设置 `TMPDIR/TMP/TEMP=${DATA_ROOT}/tmp`，避开多用户共享 `/tmp/workbuddy-host-cli` 的所有权冲突；修复设置 → 模型 → 辅助任务模型报 `modelVariants.getLite` / `EACCES: permission denied, mkdir` 的「辅助任务模型加载失败」。
- `scripts/patch_runtime_renderer.py` 新增 Flat 侧栏补丁：Flat 视图下把 `grouped-sub-*` 定时任务分组也交给 `ht`/持久化 `groupVisibleCount`，且 `wt` 收起时同样清理这些 key；修复会话分组中定时任务分组「查看更多 (N)」/「收起」无反应。
- 真机 fnOS 部署验证：旧 WorkBuddy 数据迁移校验通过（101,440 文件、DB quick_check、JSON 改写 0 mismatch）；Web 与桌面双向热切换、失败回滚与 web 入口回归通过（见 `docs/dual-mode-plan.md` §16）。

### 说明
- 仓库采用**构建器模式**：不随仓分发 WorkBuddy 运行时，需自行获取官方 Linux `.deb` 后本地打包。
- 仅支持 x86_64；不提供 Xvfb/VNC 回退。
- 迁移脚本默认只新增、不覆盖现有会话数据；执行前请先 `--dry-run` 并备份。
- 详见 [README.md](README.md)。
