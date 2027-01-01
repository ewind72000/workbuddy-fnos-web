# WorkBuddy fnOS 原生双模式改造方案（v2）

> 状态：**M0–M3 已实施**（2026-12-26，2026-12-27 更新）：M0 PoC/收尾见 §11/§14，M1–M3 见 §12–§15，真机部署与切换见 §16，P1 设置页热修复见 §17；M4 加固与真实账号登录/OAuth 闭环仍待完成。
> 基线：官方 WorkBuddy 5.11.8、KasmVNC 1.5.2。关联：[通用数据迁移方案](migration-plan.md)。

## 0. 修订摘要

本稿接替 2026-12-26 上午的 v1 方案，主要修正：

1. **KasmVNC 从 1.4.0 升到并固定为 1.5.2**（PoC 已验证回环启动）；1.4.0 不再作为随包回退版本。每个 WorkBuddy deb 新版本发布时，都用 KasmVNC 1.5.2 与当时最新版各跑一次兼容检查；KasmVNC 自身发新版也单独触发一次；通过后再更新 pin。
2. **模式切换写成状态机**：文件锁、目标模式预检、旧后端完全停止与端口/display 释放、新后端探活、超时清理和自动回滚，不能只看进程名或版本号。
3. **热升级不能原样覆盖官方 deb**：我们的 runtime 带 OAuth 基址补丁、`app.asar` 解包和 8 条相对软链，升级必须重新执行完整补丁流程，并验证 daemon `--stdio` 握手、adapter 协议能力和 `/_wb/health`；Web runtime 与桌面 Electron 必须同版本。
4. **桌面依赖和隔离写清楚**：`xkbcomp/xkb-data`、openbox、fcitx5 是中文桌面的实际依赖；KasmVNC 只监听回环，由带 token + Origin 校验的网关反代 HTTP 和 WebSocket；不复制容器版的 root / `--no-sandbox` 默认值。
5. **迁移范围按 2026-12-24 已确认方案 C 执行**：默认**不迁** `~/.workbuddy/workspace/sessions/` 整棵子树；数据库 `sessions` 表及会话历史仍在迁移范围内。详见 [迁移方案](migration-plan.md)。
6. **P0/P1 运维项全部保留**：版本元数据/更新检查、可回滚热升级、健康检查/自检/doctor/通知、备份恢复、状态页、日志轮转、CI、构建参数校验、安全基线和文档。

## 1. 目标与边界

### 1.1 目标

- 同一个 fnOS 应用包（应用 id 不变）提供两种入口：**WorkBuddy Web**（默认，纯 Node 适配）与 **WorkBuddy 桌面**（KasmVNC + 完整 Electron 桌面）。
- 两种模式共用**同一套数据目录**、**同一份 SQLite/工作区/登录态**，任何时刻只能有一个后端在写数据。
- 网关常驻 28471，模式切换不改变用户访问入口、不丢 token、不需要重新安装应用。
- 所有功能仅以**包用户**运行；仓库只含自有源码、脚本、文档和测试，不含任何第三方运行时二进制。

### 1.2 非目标

- 不把 fpk 改成容器版架构，不引入 VNC 之外的远程桌面方案作为默认路径。
- 不内置腾讯运行时、Electron 二进制、KasmVNC 二进制或含运行时的 fpk 产物。
- 不做非官方自动签到、注入或风控绕过。
- 不默认以 root 运行 Chromium/Electron，不默认关闭 Chromium 沙箱。
- 不把 Xvfb + x11vnc + noVNC 作为第二条正式发布路径；只在排障文档里保留为思路。

### 1.3 已确认的边界事实

- 现有 Web 版 adapter 通过 stdio JSON-RPC 拉起官方 daemon，浏览器加载官方 renderer 与自有 shim；`build-fpk.sh` 目前只从官方 deb 提取 `resources/`，完整 Electron 壳尚未打包。
- fnOS 应用中心的 `ui/config` 支持多入口；多入口在 fnOS 的实际渲染仍需 M0 真机确认。
- KasmVNC 为 GPL-2+；随 fpk 分发时必须履行对应的源码提供/许可声明义务。

## 2. 目标架构

```
fnOS 应用中心
  ├── 入口 1: WorkBuddy Web    → /<token>/
  └── 入口 2: WorkBuddy 桌面   → /<token>/desktop/

gateway（常驻，28471，包用户运行）
  ├─ token / cookie 鉴权、Origin 校验、/_wb/health、状态页
  ├─ mode=web     → 反向代理 127.0.0.1:28472（HTTP + WebSocket）
  └─ mode=desktop → 反向代理 127.0.0.1:16080（HTTP + WebSocket）

mode=web（互斥）                         mode=desktop（互斥）
web-bridge + daemon + headless Chromium   Xkasmvnc(:30，仅回环)
                                           ├─ openbox（窗口管理）
                                           ├─ fcitx5（中文输入）
                                           └─ Electron WorkBuddy（包用户）
```

### 2.1 组件职责

| 组件 | 职责 |
|---|---|
| `cmd/main` | 读取模式、生命周期管理（start/stop/restart/status）、模式切换、空库保护、进程匹配、状态文件、互斥锁 |
| gateway | 28471 常驻；token/cookie/Origin 鉴权；静态状态页；Web/桌面反代；健康端点；不直接启停业务后端 |
| web-bridge | 现有 `server.mjs` 的 Web 适配部分；仅 web 模式运行；28472 只监听回环 |
| 桌面后端 | 启动 Xkasmvnc、openbox/fcitx5（存在且已通过预检）、官方 Electron；不启动 daemon（桌面 Electron 自己做后端） |
| 可选 supervisor | 仅供 M2 的界面切换使用；只接受固定枚举 `web\|desktop`，不做任意 shell 执行 |

### 2.2 数据布局（原则）

沿用现有 fnOS 包变量，不在文档或脚本中硬编码某台机器的绝对路径：

```
TRIM_PKGVAR=<应用数据目录>            # 实际由 fnOS 注入
HOME=<TRIM_PKGVAR>/home
WB_DATA_DIR=<TRIM_PKGVAR>
WORKBUDDY_CONFIG_DIR=<TRIM_PKGVAR>/.workbuddy
WORKBUDDY_USER_DATA_DIR=<TRIM_PKGVAR>/.workbuddy/app
WB_WORKSPACE=<TRIM_PKGVAR>/workspace
```

硬规则：

- 两种模式必须指向同一 `TRIM_PKGVAR/.workbuddy`、同一个 workspace、同一个 `workbuddy.db`；桌面 Electron 不允许在 `home/.workbuddy` 另建第二份 profile。
- Electron 启动前显式传入 `HOME`、`WORKBUDDY_CONFIG_DIR`、`WORKBUDDY_USER_DATA_DIR`，并把 `--user-data-dir` 指向 `$TRIM_PKGVAR/.workbuddy/app`；M0 必须实测官方 Electron 是否按这些变量复用资料，若仍要求传统路径，只能做受控兼容，不得让两份 profile 并存。
- 写所有权只在安装、升级和迁移时显式做；`cmd/main` 现有 `fix_ownership` 默认只修顶层目录，新增文件不能依赖自动修复。

### 2.3 文件与默认值

| 文件 | 用途 |
|---|---|
| `etc/token`（600） | 访问 token；升级/切换不重置 |
| `etc/mode` | 期望模式，只允许 `web` 或 `desktop`；临时文件 + `mv` 原子写 |
| `etc/mode.prev` | 上一次成功模式，用于失败回退 |
| `run/mode.lock` | 模式切换/升级互斥锁（`flock`） |
| `run/mode-state.json` | 切换阶段、PID、代次、错误原因；便于状态页和故障诊断 |
| `etc/client.env` | 版本元数据：内置/overlay、客户端版本、KasmVNC 版本与 sha256、来源、最近检查时间 |

端口默认值（环境变量可覆盖，实施时统一从 `cmd/main` 注入）：

| 用途 | 默认值 | 监听 |
|---|---|---|
| 网关/用户入口 | 28471 | 对外（现有 fnOS 端口） |
| web-bridge 内部端口 | 28472 | `127.0.0.1` |
| KasmVNC HTTP/WebSocket | 16080 | `127.0.0.1` |
| KasmVNC RFB | 16081 | `127.0.0.1`（1.5.2 实测该参数不产生 TCP 监听，不能作为依赖端口） |
| Chromium CDP（headless / 桌面） | 9222 | `127.0.0.1` |

## 3. 生命周期与模式状态机

### 3.1 状态

- 期望状态：`etc/mode`（web/desktop）。
- 运行状态（`mode-state.json`）：`idle → stopping-old → starting-target → ready`；失败进入 `rolling-back → ready` 或 `degraded`。
- 切换期间 gateway 保持运行，用户请求收到明确的 503/切换中页面，不自动打开陌生代理目标。

### 3.2 互斥与校验

1. 任何 `mode set`、`desktop-start/stop`、`web-start/stop`、热升级共用 `run/mode.lock`；获取不到锁立即报错，不排队等待。
2. 进入切换前先做目标模式预检：二进制/依赖缺失、端口被非自身进程占用、display 锁已存在、磁盘空间不足，直接拒绝，不停止当前后端。
3. 只匹配本安装的进程（按 cmdline 路径+参数，不按模糊进程名）；发现占用端口的陌生进程时报错，绝不 kill。
4. 旧后端停止后必须确认：进程已退出、内部端口不再监听、X display 锁已释放；不满足时 10s 后 TERM→KILL，仍不释放则失败回退。

### 3.3 切换流程

1. 获取锁，记录切换前模式与 PID。
2. 停旧后端：
   - web：headless Chromium → adapter/daemon → 等待 28472 释放；
   - desktop：Electron → fcitx5/openbox → Xkasmvnc → 等待 16080/16081/9222 与 display 资源释放。
3. 启动目标后端：
   - web：等 `/_wb/health`、daemon `--stdio` 能力探测和 28472 监听；保留空库保护；
   - desktop：等 Xkasmvnc 回环 HTTP/WebSocket 端口、X display、Electron 进程存活；依赖检查失败不启动；超时上限可配置，默认桌面 180s、Web 120s。
4. 全部通过后原子更新 `etc/mode` / `etc/mode.prev` / `mode-state.json`；状态页显示「切换中→完成」。
5. 任何一步失败：停掉半启动的目标后端，清理 PID/锁，恢复上一成功模式并重启；写 `logs/mode-error.log`，不留下半启动状态。
6. 开机/应用中心启动：gateway 先起；读到 `desktop` 但启动失败时明确提示并回退 Web（`etc/mode=web`），不保持不可用状态。

桌面模式启动失败、依赖缺失或用户主动关闭时，统一回到 Web 模式；若 Web 也起不来，进入 `degraded` 并在状态页给出修复命令。

### 3.4 界面切换（M2）

- `cmd/main mode set web|desktop` 是可靠的 CLI 路径。
- 状态页提供按钮时，由 gateway 以包用户调用同一套 `cmd/main` 流程；若确实需要 root（目前所有后端进程都可以包用户运行，不默认引入 root 监督进程），只能使用仅接受 `web|desktop` 枚举的 Unix socket 控制接口，并校验 token/CSRF。
- 禁止让 gateway 拼接任意命令或路径后执行。

## 4. 桌面后端

### 4.1 KasmVNC 版本与隔离

- **固定 1.5.2**（PoC 已验证可启动）：
  - amd64: `kasmvncserver_debian_bookworm_1.5.2_amd64.deb`，sha256 `5f4bfda43e89178782eac37ae463b1d95d16ac5e45da8b7989ec75404e764993`
  - arm64: `kasmvncserver_debian_bookworm_1.5.2_arm64.deb`，sha256 `b847429cbcf95736fdd5c3be682eea38cae4d689f012eec9c2d5f221b175d1c2`
- 启动前校验 sha256；构建缓存与 `deps.lock.json` 记录版本、URL、sha256；**仓库和公开 Release 不提交二进制**。
- KasmVNC 为 GPL-2+；`NOTICE` / `THIRD_PARTY.md` 记录许可与源码获取方式，构建脚本提供源码链接或下载指引。

启动参数草案（实际路径按打包位置，全部以包用户运行）：

```bash
Xkasmvnc :30 -geometry 1440x900 -depth 24 \
  -interface 127.0.0.1 -publicIP 127.0.0.1 \
  -rfbport 16081 -websocketPort 16080 -udpPort 0 \
  -httpd "$APPDEST/vendor/kasmvnc/share/kasmvnc/www" \
  -xkbdir "$XKB_DIR" \
  -SecurityTypes None -DisableBasicAuth
```

要求：

- 必须显式 `-interface 127.0.0.1 -publicIP 127.0.0.1`，否则可能触发绑定或 ICE 公网探测；必须 `-udpPort 0`；必须探测实际监听地址，确认只有回环，不出现 `0.0.0.0`/`::`。
- `-DisableBasicAuth -SecurityTypes None` 只在「回环 + gateway token 鉴权」前提下成立；16080/16081 不对外暴露。若未来启用 VNC 自身认证，密码需满足 1.5.2 规则（至少 6 字节、不得包含冒号/换行），不能依赖默认密码。
- 1.5.2 调整过密码/配置行为并修复 WebSocket 握手缓冲区溢出；升级 KasmVNC 前必须重跑兼容与安全验证。
- 启动命令关键字是 `Xkasmvnc`；其他 KasmVNC 辅助二进制仅在需要时打包。
- **M0 实测（1.5.2）**：`-websocketPort` 监听 `127.0.0.1`，同时提供 HTTP 页面与 WebSocket；`-rfbport` 传参后没有 TCP 监听。不要向 gateway 之外暴露端口；在正式包中仍需每次复核这一行为。

### 4.2 gateway 反代

- `/<token>/desktop/` → `http://127.0.0.1:16080/`；`/<token>/desktop/websockify`（WebSocket upgrade）→ `/websockify`；精确校验固定上游，不能成为开放代理。
- 对 WebSocket 同样校验 token/cookie、`Origin` 必须等于本站，拒绝跨站升级；非当前模式的入口只做 302 跳转（见下条）。
- 非当前模式入口自动跳转：Web 模式 `/<token>/desktop[/...]` → 302 `/<token>/`；桌面模式 `/<token>/` 及其他非 `desktop/` 的带 token 路径 → 302 `/<token>/desktop/`（不回传原路径，避免把 Web 内部路径带进桌面）；token/Origin 校验顺序不变。
- 静态资源路径和 noVNC/websockify 的基准路径必须在 M0 实测：若上游页面含绝对路径，优先启动参数/查询串传入 path，必要时仅对该页面做最小 `<base>` 注入，不做通用 HTML 重写。
- **M0 实测**：1.5.2 的 noVNC 默认把 WebSocket 连到站点根 `/websockify`。临时前缀代理（`/desk/*` → `127.0.0.1:16080/*`）下，页面 URL 需要带 `#path=<前缀>/websockify`；不带片段时会请求根 `/websockify` 而失败。正式 gateway 应通过注入 path 或等效配置解决，不能假设相对路径自动生效。
- 模式切换中或模式文件损坏时返回说明页 503 并显示当前状态与切换方法，不裸露上游 502。

### 4.3 窗口管理与中文输入

- 依赖预检：`xkbcomp`、`xkb-data`（必需）、`openbox`、`fcitx5`（桌面模式正式支持的前提）。
- M0 应先确认 fnOS 上这些包的可用性。缺失时：`xkbcomp/xkb-data` 直接禁止切桌面；openbox/fcitx5 缺失默认不启用桌面模式或在状态页明确列出缺失项并需显式确认，不能静默以「界面能打开」冒充可用。
- 若目标用户普遍缺失，M3 再评估随包 vendor（需要逐个登记许可证），不在本稿先假定一定打包。
- GPU 默认关闭 `-hw3d`；只有确认服务用户在 `video/render` 组且 `/dev/dri` 可访问时才尝试，失败自动回退软件渲染。不得为了 GPU 给包用户过宽权限。

### 4.4 Electron 桌面进程

- 以包用户运行；环境清掉 `ELECTRON_RUN_AS_NODE` 等继承变量。优先保留官方 `chrome-sandbox` 沙箱；只有实测不可用才允许回退 `--no-sandbox` 并在文档显著记录，不允许以 root 运行。
- 启动参数中的 `--user-data-dir` 必须指向 `$TRIM_PKGVAR/.workbuddy/app`，工作目录为统一 workspace；是否与 daemon 共用登录态由 M0 验证。
- 资源复用：桌面树使用 `resources/app -> ../../runtime` **并且** `resources/app.asar.unpacked -> ../../runtime/app.asar.unpacked` 两条相对软链（只建 `app` 时官方 Electron 会因找不到 `resources/app.asar.unpacked/cli/product.json` 而启动失败）；删除桌面树中重复的 `app.asar`/`app.asar.unpacked`。必须保证 Web 与桌面使用同一版本、同一补丁。
- 登录/OAuth：桌面内没有普通浏览器，`xdg-open` 包装脚本用回环 display 内的 Chromium 打开 http(s) URL；**M0 实测** 该包装脚本（`.desktop` 的 `Exec=` 不加引号）可把 `workbuddy://oauth-return?...` 送进 primary Electron，主日志记录 `[DeepLink] handled as OAuth return`。真实账号登录和远程浏览器回调闭环尚未验证；备选方案是 Web 登录后共享登录态，但需先证明登录态确实共享。
- **M0 实测数据**：`WORKBUDDY_CONFIG_DIR` 与 `WORKBUDDY_USER_DATA_DIR` 被官方主进程采用，`workbuddy.db`、设置和 Electron profile 落在 `$TRIM_PKGVAR/.workbuddy`；但 UI 设置页仍显示 `~/.workbuddy`，部分日志写在 `$HOME/.workbuddy/logs`，默认工作空间是 `$HOME/WorkBuddy`（`WORKBUDDY_APP_NAME` 可改最后一段名），不是 `WB_WORKSPACE`。PoC 脚本临时用 `$HOME/.workbuddy -> $CONFIG_DIR` 与 `$HOME/WorkBuddy -> $WORKSPACE/WorkBuddy` 两条软链对齐；正式实现必须固化或改为受控兼容，不能留双 profile。
- 剪贴板由 KasmVNC 提供；输入法进程由 display 启动脚本拉起；卸载/停止时同步清理。

### 4.5 资源与降级

- 资源实测（2026-12-26 M0 收尾，`/tmp/wb-gwtest` 隔离环境、真实 `/usr/bin/chromium`、perf 采样含 gateway+adapter+daemon+浏览器/Electron 进程树）：桌面稳态 idle PSS 约 1062MiB、RSS 约 1724MiB、10s 平均 CPU 约 9.7%（单核占比）；Web 稳态 idle PSS 约 1247MiB、RSS 约 2073MiB、CPU 约 8.3%（含无头 Chromium 进程树）；冷启动 Web 约 4.9s（`main start` 到 health ready），web→desktop 切换约 5.4s，desktop→web 约 8.2s。此前“桌面显著高于纯 Web”的判断在 Web 也启动无头 Chromium 的活跃会话下不成立；两者内存同一量级，详见 §14。
- 默认使用保守帧率/分辨率上限（PoC 后定值）；状态页显示当前桌面分辨率/帧率。桌面启动失败自动回 Web。
- 不把 Xvfb + x11vnc + noVNC 作为长期第二条维护路径。

## 5. 版本、更新检查与升级

### 5.1 版本元数据

`etc/client.env` 或等价 manifest 记录：

- 内置客户端版本（官方 deb 解包时的版本）与 deb sha256；
- 当前生效 runtime 来源（builtin/overlay）、版本、路径；
- KasmVNC 版本 + 对应架构 sha256、启动参数摘要；
- 构建时间、兼容检查结果摘要（WorkBuddy deb 版本 × KasmVNC 版本）。

### 5.2 检查更新（P0，只读）

- 先查官方更新接口（容器版当前使用 `https://copilot.tencent.com/v2/update`，失败回退 `https://www.workbuddy.cn/v2/update`）；域名白名单限制为 `download.codebuddy.cn`、`www.workbuddy.cn`、`download.workbuddy.cn`、`copilot.tencent.com`，全部 HTTPS。
- 返回的版本按数值语义比较（不按字符串比），只作为提示；不自动下载或安装。
- 真正下载 deb 时必须计算下载字节的实际 sha256，不能只信接口 JSON 的 `sha256hash`；校验失败不落地、不复用缓存。
- 结果写 `etc/client.env`（600）时用临时文件 + 原子替换；不输出 token/凭据。

### 5.3 可回滚运行时热升级（P0）

命令建议：`scripts/upgrade-runtime.sh --check | --hot [--deb <path>] | --rollback | --rebuild`。

核心规则：

1. **升级单元 = 官方 deb 中 Web runtime + Electron 桌面树同版本**，因为两者共用补丁与数据协议。禁止只替换 Web runtime 导致两端版本不一致。
2. **不复制容器版原样 overlay 做法**：每个新版本都重新解包、解 `app.asar`、合并 `app.asar.unpacked`、重建 8 条相对软链、打 OAuth 基址补丁；产物放独立版本目录 `app-overlay/v<version>/`。
3. 流程：获取锁 → 下载到临时文件并校验 sha256 → 解包到 staging → 重跑完整补丁 → 校验关键文件/动态库 → 写版本 manifest → 停对应服务 → 原子切换 overlay 指针 → 重启并验证 → 失败恢复旧指针和旧服务。
4. 验证不只看进程名/版本号：daemon `--stdio` 握手、adapter 协议能力检查、`/_wb/health`、端口监听、当前模式后端可用；桌面健康不确定时至少验证二进制与依赖并回退 Web。
5. overlay 版本必须**严格高于**内置版本；同版本或更低忽略。只保留 current + prev，自动清理最旧版本；应用中心升级到同版本/更高版本后自动使用内置版本并清掉过期 overlay。
6. `app-overlay` 与内置运行时**不进入默认数据备份**（只在备份 manifest 里记版本）；需要完整快照时另行备份。恢复备份时若 overlay 缺失，提示需重新安装/重建，不能默默回退到不兼容版本。
7. 升级和模式切换共用锁，防止同时切模式与切版本。

### 5.4 新 WorkBuddy deb / 新 KasmVNC 发布时的兼容门禁

每次发布新 WorkBuddy deb，或 KasmVNC 发布新版本，都运行同一套检查并记录结果：

1. 拉取最新版信息（来源与 sha256 校验）。
2. 用**当前 pin 的 KasmVNC 1.5.2** 与 **当时最新 KasmVNC** 分别测试：
   - libc/glib、X11/xcb/xkb 依赖；
   - `-interface/-publicIP/-xkbdir/-udpPort` 等启动参数；
   - 密码/配置文件行为变化；
   - 回环监听、HTTP/WebSocket、剪贴板、输入法；
   - 官方 Electron 启动、`resources/app` 复用、登录态/数据目录兼容。
3. 通过后更新 `deps.lock.json` / `client.env` 并在 CHANGELOG 记录；不通过则维持旧 pin，Web 模式不受影响。
4. 不自动升级 KasmVNC；只有明确通过 M0 级桌面冒烟才改 pin。

## 6. 运维与可观测性（P0/P1）

| 优先级 | 项目 | 方案 | 验收要点 |
|---|---|---|---|
| P0 | 健康检查 + 通知 | `/_wb/health`、`cmd/main status`、deploy/healthcheck；`start_period=300s` 适配 Electron 冷启动；只在“健康→失败”转变时通知，恢复后清除失败标记 | 启动慢不误报；失败能告警；恢复不再重复告警 |
| P0 | 自检与 doctor | `selfcheck.sh` 逐项列出版本、模式、进程、端口、依赖、鉴权、DB 完整性；`doctor.sh` 只读体检端口/目录/依赖/接口/磁盘并输出修复建议 | 缺依赖时能给出可执行修复命令；不打印 token |
| P0 | 备份/恢复 | `backup.sh` 停服务后备份 `$TRIM_PKGVAR` 数据（排除 logs、cache、`.upload-*.part`、运行时/overlay），600 权限，`--keep N`，可选 age/gpg；`restore.sh` 拒绝绝对路径与 `..`、先校验再解压、失败自动恢复服务 | SQLite 一致快照；覆盖/保留旧数据路径安全；恢复后校验可启动 |
| P0 | 状态页 | token 保护下的 `/_wb/status` 或同路径状态页：当前模式、客户端版本、内置/overlay、官方最新版本、KasmVNC 版本、进程、内存/磁盘、通知状态 | 未授权不可见；显示版本来源与切换状态 |
| P0 | 数据迁移 | 见 [迁移方案](migration-plan.md)；迁移是启用新包前的 P0 门禁 | dry-run、完整性、回滚和默认排除范围通过审查 |
| P1 | 日志轮转 | `adapter.log`、`info.log`、`browser.log` 等按大小切分（参考 10MB × 3），避免占满数据盘 | 长期运行日志有上限 |
| P1 | CI | 手动 `workflow_dispatch`：输入 deb URL + sha256，构建 fpk 并产出 `SHA256SUMS` + 临时 artifact；测试不依赖真实官方 deb，用 fixture | 可复现构建；仓库不含运行时二进制 |
| P1 | 构建参数 | `DEB_URL` 与 `DEB_SHA256` 必须成对；`--deb` 本地包优先；`WB_CACHE_BUST`；KasmVNC 下载缓存、镜像/apt 源参数化、失败校验 | 离线/国内源构建可复现；URL 与哈希不能单缺 |
| P1 | 安全基线 | HTTPS/域名白名单、实际 sha256、路径穿越防护、凭据 700/600、回环绑定、Origin/CSRF、token 默认开启（**不照搬容器版 `UPLOAD_AUTH` 默认关**） | 安全测试通过；文档写明边界 |
| P1 | 文档 | README、部署说明、技术说明、反向代理与安全、故障排查、每版本开发记录 | 用户可按文档完成安装/迁移/回滚 |

## 7. 构建、开源与许可

- 仓库只提交自有源码、脚本、模板、文档、测试和 `deps.lock.json`；不提交 deb、asar、Electron/Chromium、KasmVNC 二进制或含 WorkBuddy 运行时的 fpk。
- 构建脚本：本地官方 WorkBuddy deb + KasmVNC deb（或按锁文件下载并 sha256 校验）；没有本地 deb 时清晰报错；支持 `--no-desktop` 继续产出纯 Web 包。
- 许可文件：`NOTICE`、`THIRD_PARTY.md`、`COPYRIGHT.md` 维护 KasmVNC GPL-2+、openbox/fcitx5 等可选组件的许可与获取方式；公开 Release 只放源码 tag 与 checksums，不发布含官方运行时的二进制。
- 体积提示：双模式 fpk 预期显著大于现有 Web 包；PoC 后给出实测安装体积并写入 README，不能不经实测就承诺大小。

## 8. 分阶段实施与验收

| 阶段 | 内容 | 验收标准 |
|---|---|---|
| **M0 PoC（部分完成，见 §11）** | 真机以包用户手起 KasmVNC 1.5.2（上述参数）+ openbox/fcitx5（若可用）+ 官方 Electron；验证回环监听、WebSocket/iframe、`resources/app` 复用、OAuth、剪贴板、中文输入、终端/对话框 | 能在 VNC 页面完成一次登录并正常输入；记录资源占用、依赖缺口和体积；失败点明确 |
| **M1 状态机与双后端** | 实现锁、模式状态文件、stop/start 清理、端口/display 释放、就绪探测与回滚、共享数据硬规则、Web 兼容回归 | 双向切换连续 5 次无残留；中途杀后端可清理；旧版/陌生进程不被误杀；空库保护仍生效 |
| **M2 入口与界面（已实现，见 §13；fnOS 双入口可见性待目标机安装确认）** | `ui/config` 双入口、gateway 状态/切换页、可选最小权限 supervisor、切换中错误页 | 两个入口在 fnOS 实际可见；按钮切换与失败回滚可用；无任意命令执行面 |
| **M3 构建与许可** | build-fpk 参数化、双树打包、KasmVNC 校验、许可、CI、文档、`deps.lock.json` | 干净环境按文档一键构建；`--no-desktop` 可用；仓库无第三方二进制 |
| **M4 加固** | GPU 降级、无输入法/窗口管理预检、日志/状态、卸载清理、安全复核、长期运行 | 验收清单通过；剩余限制写入文档 |

**M0 必测**：KasmVNC 1.5.2 参数与端口绑定；Electron 不创建第二 profile；Web/桌面共享登录与数据；OAuth 回调；中文输入；剪贴板；缩放；`ui/config` 渲染；执行用户不是 root。

**M1 必测**：切换时端口/display 冲突；已有陌生进程占用；模式文件损坏；切换中 SIGTERM；切桌面失败回 Web；开机自恢复；Web 登录、上传、OAuth、WS 无回归。

## 9. 主要风险与待决

1. **WebSocket 前缀/iframe 路径**：已用临时前缀代理 + `#path=<前缀>/websockify` 验证通过；正式 gateway 的 token 路径与桌面 `/desktop/` 子路径已在 M1 验证（见 §12），Web 模式 `/_wb/ws` 经 gateway 101 升级并收到 daemon 事件。
2. **桌面 OAuth 与登录态共享**：`xdg-open` → 包装脚本 → primary Electron 的 deep link 已测通；VNC 内 Chromium 打开登录页后再回调、Web/桌面共享登录态仍未完成全链路验证（M1 已用 HOME 软链保证两份模式指向同一 `.workbuddy`，不产生第二份 profile）。
3. **Electron 资源复用**：已实测可行，且必须同时建立 `resources/app` 与 `resources/app.asar.unpacked` 两条软链；正式构建需回归检查。
4. **输入法/窗口管理可用性**：当前开发机 openbox/fcitx5 存在且中文输入（`中文 `）验证通过；fnOS 默认是否具备仍需在目标机预检。
5. **共享数据并发**：只靠模式互斥；残留旧业务进程或未知客户端可能造成双写，需要启动前端口/进程检查与文档约束。
6. **GPL/许可与发行边界**：KasmVNC 与可选 openbox/fcitx5 的许可义务必须在发布前完成；不得把含官方运行时的自构建 fpk 放进公开 Release。
7. **迁移范围**：默认排除 `workspace/sessions` 是 2026-12-24 的明确决定（见迁移方案）；若用户还要排除 `workspace` 其他内容，必须另行显式确认，不能默认扩大。

## 10. 下一步

1. M1 生命周期、状态机与 gateway 子路径已完成（2026-12-26，见 §12）；M2 的 `ui/config` 双入口、gateway 状态/切换页与切换按钮已完成（见 §13）。未采用 root supervisor：gateway 与 `cmd/main` 同为包用户，面板经 `--control-cmd` 以固定参数 `set-mode web|desktop` 调用 `cmd/main`；若后续需要跨用户控制，再引入只接受枚举的 Unix socket。
2. M0 收尾进展（2026-12-26，见 §14）：当前 fnOS/Debian 12 包用户（fn-deepseek-harness，uid 953）依赖预检通过（FAIL=0，WARN=1：默认 CDP 端口 9222 已被既有进程占用，部署前停旧版或改端口）；已记录冷启动/切换耗时、稳态 PSS/RSS/CPU 与组件体积。剩余：真实账号登录与 VNC 内浏览器回调闭环、Web/桌面共享登录态全链路（需要真实账号交互，本次未执行）、目标机安装打包后 fpk 确认双入口可见。
3. M3 已完成（2026-12-26，见 §15）：`build-fpk.sh` 默认双模式打包、`deps.lock.json` 锁定 KasmVNC 1.5.2 与 sha256、`THIRD_PARTY.md`/`COPYRIGHT.md`/`NOTICE`、CI workflow、fixture 自测；真实双模式 fpk 已生成并检查（606,067,874 字节，约 578MiB）。下一步：M0 真实登录闭环与 fnOS 上安装实测 → M4（加固）。
4. 2026-12-26/27 更新：已通过 App Center 正式安装、迁移旧数据并验证 Web↔桌面双向切换（§16）；设置页 18 项核验与 P1 热修复已完成（§17）；应用中心双入口已真机确认并按当前模式自动 302 跳转（§21）。剩余：真实账号登录/OAuth 闭环、M4 加固。

## 11. M0 PoC 实测记录（2026-12-26）

- 脚本：`scripts/poc-desktop-m0.sh`（`up` / `status` / `stop`，非 root；全部运行文件隔离在 `--data-dir`；按 PID + starttime 精确停止）。
- 环境：当前开发机 `fn-deepseek-harness` 用户，官方 `/opt/WorkBuddy`（5.11.8）树 + 补丁后 `runtime` + KasmVNC 1.5.2 解包（`/tmp/kasm152-extract`）+ openbox + fcitx5 + 系统 DBus 会话。
- 通过项：KasmVNC 只监听 `127.0.0.1` 的 websocket/HTTP 端口；无 X-Frame-Options，iframe 可加载；临时前缀代理 + `#path` 片段可用；Electron 双软链资源复用（缺 `app.asar.unpacked` 软链会报 product.json 缺失）；不需 `--no-sandbox`（非 root，官方 chrome-sandbox 4755）；中文输入法（XTest 输入 `中文 `）；KasmVNC 1.5.2 自定义二进制剪贴板 type 180 双向同步；CDP remote resize `900x556 → 1150x760`；`workbuddy://` wrapper 回调被 primary Electron 识别为 OAuth return。
- 未完成项：真实账号登录与 VNC 内浏览器回调闭环；Web/桌面共享登录态。（正式 gateway token 子路径、`ui/config` 双入口、依赖预检、CPU/冷启动耗时、资源与组件体积实测已于 M1/M2 及 §14 完成。）

## 12. M1 实施与实测记录（2026-12-26）

实现位置：`fpk/base/cmd/main` 新增 §7.5 双模式状态机与生命周期（`mode-status` / `set-mode` / 互斥锁 / 目标预检 / 双后端启动停止 / 回滚 / 开机回退 / SIGTERM 回滚 / HOME 软链对齐）；`fpk/patched/app/gateway/server.mjs` 接入 `--mode-file`、`--state-file`，按 `etc/mode` 路由 `/` 与 `/desktop/`，切换阶段（`mode-state.json` 中 `switching`）返回 503 切换页，`/_wb/health` 输出模式/阶段/就绪状态。

隔离测试环境：`/tmp/wb-gwtest`（`TRIM_APPDEST=/tmp/wb-gwtest/target`、`TRIM_PKGVAR=/tmp/wb-gwtest/var`、端口 gateway 48471 / web 48472 / desktop 46080 / CDP 49222、KasmVNC 1.5.2 解包 `/tmp/kasm152-extract`、官方 Electron `/opt/WorkBuddy`、openbox/fcitx5；`WB_BROWSER_BIN=/bin/false` 用于跳过真实无头浏览器）。所有改动只在临时副本与隔离数据目录运行，未触碰线上部署。

| 场景 | 结果 |
|---|---|
| 双向切换连续 5 次 | 全部成功（web→desktop 约 3–5s；desktop→web 约 28–33s，其中约 20s 为假浏览器等待）；切换后无残留：web 模式无 X30 锁/socket、46080/49222 释放、仅 48472 adapter；desktop 模式无 48472 adapter、46080/49222 监听；gateway 始终同一 PID 常驻；`etc/mode`/`mode.prev`/`mode-state.json` 正确更新 |
| 切换时端口/display 冲突 | 占用 46080 时 `set-mode desktop` 预检失败（0.13s），web 继续健康，外部进程存活 |
| 已有陌生进程占用 | 停止状态下 48471 被外部监听时 `start` 拒绝启动且不杀外部进程；恢复后正常启动 |
| 模式文件损坏 | `etc/mode` 写入非法值后 gateway `/_wb/health` 503、`/<token>/` 返回 503「模式文件不可用」；`set-mode desktop` 按 `mode.prev`/`web` 归一化后成功切换并写 `mode-error.log` |
| 切换中 SIGTERM | `stopping-old` 阶段发送 TERM：进程退出码 143，自动停半启动目标、恢复原模式；`mode-state.json` 为 `ready`（reason 记录 interrupted），health 正常，无 display 残留 |
| 切桌面失败回 Web / 开机自恢复 | 开机时 46080 被占：desktop 预检失败 → 自动写 `etc/mode=web` 并启动 web（23s，含假浏览器等待）；运行中切换失败则预检直接拒绝保持 web |
| 崩溃后恢复 | desktop 模式下 `kill -9` gateway/Electron/Xkasmvnc 并留下 X30 锁与 pid 文件；再次 `start` 自动清理残留并恢复 desktop（约 15s），health ready |
| 空库保护 | 移走 `workbuddy.db` 后 `start` 拒绝启动（0.16s）且无监听；恢复 DB 后正常启动 |
| 旧版/陌生进程不被误杀 | 开发机原有 `/opt/WorkBuddy`（pid 2661767）与 fygo-browser 的 Xkasmvnc（pid 522941）在 5 次切换、停止/启动、崩溃恢复后仍存活；宿主 DSH 进程不受影响 |
| Web 回归 smoke | 经 gateway：`/<token>/` 200 且下发 HttpOnly cookie、title「WorkBuddy」；`/<token>/_wb/health` ready；`/_wb/shim.js` 200（34KB）；免 token OAuth 回调 `/_wb/<id>/oauth/callback` 到达 adapter（无 state 返回 400 授权未完成页，而非 401）；`/_wb/ws` 带 cookie 返回 101 并收到 daemon 事件；无 cookie 401；跨 Origin 403。桌面模式 `/token/desktop/` 200（noVNC 页面并注入 `#path=<token>/desktop/websockify`），`/token/` 返回 503 指引页（2026-12-27 方案 A 后改为 302 到 `/token/desktop/`，见 §21） |

修复的实现问题：
- gateway `tokenInPath()` 切片少一位导致 `/token/desktop/` 被误判为 Web 入口（所有桌面入口 503）；
- `flock` fd 被后台子进程/`dbus-daemon` 继承，导致后续切模式误报锁占用（后台启动统一 `9>&-`）；
- daemon 子进程清理不能按包用户名或宽泛路径匹配（会误杀宿主/旧作业），改为仅本实例路径/profile/`WB_DATA_DIR` 环境精确匹配；
- Web 模式可能在 `home/.workbuddy` 生成真实目录；Web/桌面启动前统一合并缺失项到 `$TRIM_PKGVAR/.workbuddy`（canonical 优先）并替换为软链，避免第二份 profile。

遗留（转入后续阶段）：真实账号登录/上传等交互式 Web 回归与 Web/桌面共享登录态全链路（M0 收尾）；`ui/config` 双入口与状态页按钮（M2）；打包/许可（M3）；目标 fnOS 依赖与资源实测（M0/M4）。


## 13. M2 实施与实测记录（2026-12-26）

实现位置：
- `fpk/base/app/ui/config` 增加 `workbuddy.desktop` 入口：`url` 为 `/<wizard_path>/desktop/`，其余字段与 Web 入口一致（iframe、28471、`allUsers=true`）。需要安装后由 fnOS 应用中心渲染确认双入口实际可见。
- `fpk/patched/app/gateway/server.mjs`：新增 `/_wb/panel` 状态/切换页与 `--control-cmd FILE`（或环境变量 `WB_GATEWAY_CONTROL_CMD`）；`fpk/base/cmd/main` 启动 gateway 时传入 `--control-cmd "$MAIN_SELF"`（`readlink -f` 解析后的自身路径）。
  - 面板：展示当前模式、阶段、最近原因、控制任务输出；Web/桌面切换按钮（无 `control-cmd`、切换中或任务运行中禁用，并给出 CLI 命令提示）；CSRF 为 `HMAC-SHA256(token, "workbuddy-panel-control-v1")`，POST 同时校验同源 Origin、csrf 与 mode 枚举；鉴权沿用 token 路径或 HttpOnly cookie，token 路径请求下发 cookie。
  - 控制：`spawn(controlCmd, ["set-mode", target])`，无 shell、无可变参数；仅记录 stdout/stderr 末尾片段与退出码，用作面板展示；`/status` 增加 `control` 字段（available/running/target/exitCode/signal/message）。
  - 错误页（模式文件不可用、切换中）均附面板链接；切换中页面自动刷新；非当前模式入口 302 跳转（2026-12-27 方案 A，见 §21）。
  - 安全边界：gateway 与 `cmd/main` 同为包用户，`controlCmd` 必须是启动时 `realpath` 校验过的普通文件；不引入 root supervisor；无任意命令/路径拼接执行面。
- `tests/gateway/selftest_gateway.sh`：隔离临时目录 + 回环随机端口 + mock Web/桌面上游 + stub `control-cmd`，8 组断言。

| 场景 | 结果 |
|---|---|
| gateway mock 自测（`bash tests/gateway/selftest_gateway.sh`） | 8 组全部通过（约 1.5s）：health/auth/路由、status/panel 鉴权、CSRF/POST 校验与按钮切 desktop、桌面路由/`#path` 注入/302/子路径、控制失败 exit 7 且模式不变、切回 Web 后 WS 101、切换中与模式文件损坏 503、无 control-cmd 时 CLI 提示 |
| 真实 `cmd/main` + gateway 面板切换 | 在 `/tmp/wb-gwtest` 隔离目录：`GET /<token>/_wb/panel` 200 且含 CSRF 与 Set-Cookie；`POST mode=desktop` → 303；约 1s 进入 `phase=ready`、`control.exitCode=0`、`/$TOKEN/` 503 桌面指引（方案 A 后改为 302 到 `/$TOKEN/desktop/`，见 §21）、`/$TOKEN/desktop/` 200 注入 `desktop/websockify` |
| 面板切换失败回滚 | 占用 9222/46080 后经面板切 desktop：立即返回（约 1s）`control.exitCode=1`、message「目标模式 desktop 预检失败；当前 web 模式保持不变」，`etc/mode` 仍为 web，health 正常；web→desktop→web 已双向往返 |
| 语法检查 | `bash -n fpk/base/cmd/main`、`node --check fpk/patched/app/gateway/server.mjs`、`bash -n tests/gateway/selftest_gateway.sh` 通过 |

遗留（M2 验收相关）：在目标 fnOS 安装打包后的 fpk 后确认应用中心双入口实际可见（本机未做真机安装/界面截图）。M0 收尾与 M3/M4 见 §10、§11。


## 14. M0 收尾实测记录（2026-12-26）

环境：当前 fnOS 主机（Debian GNU/Linux 12 bookworm），应用包用户 `fn-deepseek-harness`（uid 953，groups `fn-deepseek-harness,TrimApiUsers`）；Node.js v22 来自 `/var/apps/nodejs_v22/target/bin/node`（v22.24.0）；KasmVNC 1.5.2 解包 `/tmp/kasm152-extract`；官方 Electron 树 `/opt/WorkBuddy`；补丁 runtime `/tmp/wb-fpk-m0/app/runtime`；隔离测试环境 `/tmp/wb-gwtest`（gateway 48471 / web 48472 / desktop 46080 / CDP 49222，`WB_BROWSER_BIN=/usr/bin/chromium` 真实浏览器）。

### 14.1 依赖预检

新增 `scripts/preflight-desktop-deps.sh`（只读，支持 `--kasm-root/--electron-root/--runtime/--node/--desktop-port/--cdp-port`，退出码 1 表示存在 FAIL）。执行：

```bash
bash scripts/preflight-desktop-deps.sh --kasm-root /tmp/kasm152-extract   --electron-root /opt/WorkBuddy --runtime /tmp/wb-fpk-m0/app/runtime   --node /var/apps/nodejs_v22/target/bin/node
```

结果：**FAIL=0 WARN=1**。
- PASS：非 root 用户运行；`ss/curl/xkbcomp/dbus-daemon/openbox/fcitx5/xauth/xdg-mime` 均在；`/usr/share/X11/xkb`；Xkasmvnc 的 `ldd` 无缺失；Electron `workbuddy` 的 `ldd` 无缺失；`chrome-sandbox` 为 root 4755 setuid；runtime 目录与入口存在；`/usr/bin/chromium`；`zh_CN.UTF-8` locale；`/dev/dri` 存在（桌面默认 `--disable-gpu`，GPU 降级留 M4）；中文字体 1 个（可用）；`/tmp/.X11-unix` 可写；`:30` 无残留锁/socket；端口 16080 空闲。
- WARN：默认 CDP 端口 **9222 已被本机既有进程占用**（现有旧 WorkBuddy/浏览器相关进程）。部署新服务前需停旧服务或调整 `WB_BROWSER_CDP_PORT`/CDP 端口，否则预检会报冲突；这也说明目标机上旧版与新版并存时端口冲突是真实风险。

### 14.2 冷启动与切换耗时（wall time，`date +%s%N`）

| 操作 | 耗时 | 说明 |
|---|---|---|
| Web 冷启动 `main start`（真实 chromium） | 4.86s | 返回 rc=0 且 gateway `/_wb/health` ready、`/<token>/` 200（gateway+adapter+daemon+headless Chromium 全部起来） |
| web→desktop `set-mode desktop` | 5.40s | rc=0，health ready，`/<token>/desktop/` 200；仍用 `/tmp/wb-gwtest` 既有数据目录 |
| desktop→web `set-mode web` | 8.17s | rc=0，health ready；真实 chromium 拉起；此前用 `WB_BROWSER_BIN=/bin/false` 时约 28–33s 是因为脚本等待浏览器就绪 20s 超时 |

### 14.3 稳态资源（切换后静置，单次采样；PSS 来自 `/proc/<pid>/smaps_rollup`，RSS 来自 `VmRSS`，进程集合按 `/tmp/wb-gwtest` 路径/env 归属）

| 模式 | 进程数 | PSS | RSS | idle CPU（10s 平均） |
|---|---|---|---|---|
| Web（稳态） | 17（含采样器约 9MiB） | 1256MiB | 2085MiB | 8.3% 单核（采样本身并入 <0.1%） |
| 桌面（稳态） | 16 | 1062MiB | 1724MiB | 9.7% 单核 |

明细（Web 约）：gateway 50MiB、adapter 53MiB、daemon node 370MiB；无头 Chromium 树（主进程 120、renderer 337/63/26/16、GPU 42、network 47、zygotes 31、storage 8）。桌面约：gateway 72MiB、Xkasmvnc 61、openbox 16、fcitx5 41、dbus 1、Electron/workbuddy 进程树（主 164、renderer 273/201/68/57、network 28、utility 11、zygotes 80 等）、daemon node 57、at-spi 1.5、app 内 node 57。CPU 受应用后台活动影响，为采样值而非空闲下限；两种模式的资源同一量级，桌面并非“显著高于 Web”（因为 Web 也运行无头 Chromium）。

### 14.4 体积（组件级，双模式 fpk 尚未打包，留 M3）

| 组件 | 大小 | 说明 |
|---|---|---|
| 当前 Web-only fpk `dist/workbuddy-5.11.8-x86.fpk` | 302MB | 2026-12-26 02:09 构建（早于 M1/M2 代码；代码增量可忽略） |
| 补丁 runtime（解包） | 786MB | `/tmp/wb-fpk-m0/app/runtime`，对应 fpk 内 app.tgz 约 303MB |
| KasmVNC 1.5.2 | 2.4MB（.deb）/ 9.2MB（解包） | 解包目录 `/tmp/kasm152-extract` |
| 官方 Electron 树 `/opt/WorkBuddy` | 1.6GB | `workbuddy` 主二进制 192MB；resources 1.4GB（app.asar 165MB、app.asar.unpacked 599MB、runtime 596MB）；其余为 Chromium 库/数据 |

（历史记录）M3 打包时需对 Electron 资源去重（复用补丁 runtime 的软链/删除重复 app.asar.unpacked）后再出完整双模式 fpk；本次未产出双模式 fpk，不将组件合计当作最终包体积。后续已于 2026-12-26 完成双模式 fpk 并真机部署，见 §15.2 / §16。

### 14.5 仍未完成的 M0 项

- 真实账号登录闭环（VNC 页面内完成登录 + `workbuddy://` OAuth 回调）：需要真实账号凭据并在桌面界面交互，本次未执行。
- Web/桌面共享登录态全链路验证：依赖上一项真实登录，本次未执行；共享数据目录/软链机制已在 M1 验证。
- `ui/config` 桌面入口在 fnOS 应用中心实际可见：2026-12-26 已真机安装并确认新 WorkBuddy 图标/页面可用；应用中心内「桌面」入口的实际展示仍待确认（配置与 gateway 路由已验证）。

## 15. M3 构建与许可实测记录（2026-12-26）

### 15.1 实现

| 项 | 内容 |
|---|---|
| 构建脚本 | `scripts/build-fpk.sh` 默认产出双模式 fpk（`app/electron` + `app/vendor/kasmvnc` + `app/runtime` + `app/adapter` + `app/gateway`）；`--no-desktop` 产出纯 Web fpk；`--electron-root` 支持离线本地树；`DEB_URL`+`DEB_SHA256` 成对下载校验；`--kasm-deb`/`--kasm-url`/`--kasm-sha256`/`WB_CACHE_DIR`/`WB_CACHE_BUST` |
| 依赖锁定 | 新增 `deps.lock.json`：WorkBuddy 5.11.8（官方 deb 不随库）、KasmVNC 1.5.2 `kasmvncserver_debian_bookworm_1.5.2_amd64.deb`（官方 release URL，sha256 `5f4bfda43e89178782eac37ae463b1d95d16ac5e45da8b7989ec75404e764993`，2,497,416 字节，GPL-2.0-or-later）、可选系统依赖许可清单 |
| 许可 | 新增 `THIRD_PARTY.md`、`COPYRIGHT.md`；更新 `NOTICE`；KasmVNC 的 GPL-2.0-or-later 源码链接与 deb `/usr/share/doc/kasmvncserver/copyright` 保留；Electron 树保留 `LICENSE.electron.txt`、`LICENSES.chromium.html`、`resources/licenses`、`resources/runtime`、`default_app.asar` |
| 测试 | 新增 `tests/build/make_fixture_asar.py` 与 `tests/build/selftest_build.sh`（fixture deb + KasmVNC deb + stub fnpack，4 组：双模式完整性/去重/许可/补丁、`--no-desktop`、`--electron-root`、错误路径），全部 PASS |
| CI | 新增 `.github/workflows/build-fpk.yml`（`workflow_dispatch`，输入 deb_url/deb_sha256/kasm_url/no_desktop；selftest job + 构建 job，产出 fpk 与 `SHA256SUMS` 上传统计 artifact） |

### 15.2 真实双模式构建

命令：

```bash
bash scripts/build-fpk.sh --electron-root /opt/WorkBuddy \
  --icon64 /tmp/wb-fpk-m0/ICON.PNG --icon256 /tmp/wb-fpk-m0/ICON_256.PNG \
  --kasm-deb /tmp/kasm152.deb \
  --work build --out dist/workbuddy-5.11.8-x86.fpk --keep
```

- 结果：**606,067,874 字节（约 578MiB）**，sha256 `3424205861c868141bba389714fd86de95c5a8d09a85b834cf3381515cf03412`，manifest checksum `48784dfa1ce42452d49a7763bc6138ca`，耗时约 1 分 49 秒。
  （后续用官方 deb 重建的最终部署包为 606,065,049 字节、sha256 `bccbe5c3a25b413c0bd3cd1045e7b91833efcffca03ca32d5bff65314323543b`、manifest checksum `40ee2f307659254a266135482dc28347`，见 §16。）
- fpk 结构：`manifest`、`cmd/*`、`config/*`、`config_callback/*`、`app.tgz` 等 22 项；`app.tgz` 内 25,221 项。
- 组件 apparent size（`du --apparent-size`）：`app/runtime` 754M、`app/electron` 818M、`app/vendor/kasmvnc` 8.5M（`/vol3` 上按 64K 块分配显示的 `du -sh` 偏大，不代表内容大小）。
- 去重检查：`app/electron/resources/app.asar` 与 `app.asar.unpacked` 在 `app.tgz` 清单中均为 0 条；`electron/resources/runtime/` 10,832 项、`electron/resources/licenses/` 保留、`electron/LICENSE.electron.txt` / `LICENSES.chromium.html` 存在；`electron/workbuddy`、`vendor/kasmvnc/usr/bin/Xkasmvnc`、`vendor/kasmvnc/usr/share/doc/kasmvncserver/copyright`、`runtime/main/server.js`、`adapter/server.mjs`、`gateway/server.mjs`、`ui/images/icon_64.png` 均在 `app.tgz` 中。
- 未做（历史记录）：真实官方 WorkBuddy `.deb` 输入下的双模式构建（当时本机无该 deb，等价目录树来自已安装的 `/opt/WorkBuddy`）；`--no-desktop` 真实 deb 构建（仅 fixture 自测覆盖）；在 fnOS 应用中心安装该 fpk 并验证双入口/桌面模式（需目标机操作）。其中官方 deb 重建、正式安装、桌面模式启动与双向切换已于 2026-12-26/27 完成，见 §16 / §17；`--no-desktop` 真实 deb 构建仍未做。

### 15.3 未完成 / 后续

- M0 真实账号登录闭环（VNC 内浏览器 OAuth 回调）与 Web/桌面共享登录态全链路；
- fnOS 目标机已于 2026-12-26 安装 M3 fpk，桌面模式启动与双向切换已实测（§16）；应用中心「桌面」入口实际展示待确认；
- M4 加固（GPU 降级、长期运行、升级/回滚演练等，见 §9 风险清单）。


## 16. 真机部署与双模式实测记录（2026-12-26 晚）

- **构建与安装**：从官方 WorkBuddy 5.11.8 与 KasmVNC 1.5.2 构建最终双模式 fpk（606,065,049 B，sha256 `bccbe5c3…`）；按部署脚本安装到 `/vol2/@appcenter/workbuddy`、`/var/apps/workbuddy`，服务用户 `workbuddy`（936:943），数据目录 `/vol2/@appdata/workbuddy`；旧桌面进程按清单停止，自动启动钩子经 `--disable-autostart` 处理。
- **旧数据迁移**：`migrate-workbuddy-data.sh` 预检 0 error（509 外部引用、3 个 copy 动作）；apply/resume/verify 全部通过：101,440 文件（rewritten 23、missing 0、mismatch 0），DB quick_check ok，JSON 改写 0 mismatch，外部 restored 目录（约 22 GiB 块分配/250k 文件）通过复制+映射进入新目录，默认排除 `~/.workbuddy/workspace/sessions` 子树。`at-rest-logger.json` 缺失导致凭据无法解锁，按文档接受并需重新登录。
- **Web 模式**：`main start` 后 28471（gateway）/28472（adapter）/9222（无头 Chromium）就绪；gateway health ready；CDP 打开带 token 的页面并截图，登录态/历史任务/分组/工作区可见。无头 Chromium 需显式 `HOME`/`XDG_*`，已修复。
- **桌面模式首次失败与修复**：root 运行 `main` 创建的 `var/run` 属主为 root，workbuddy 启动器写 pid 失败导致 Electron 未起；旧清理只按 pidfile，留下 `Xkasmvnc :30` 并过早删除 X lock。已加入运行目录 chown、dbus 以包用户启动、按本实例唯一参数清理、确认 X 退出后再删锁并修复 `xdg_runtime` 变量作用域。
- **双向切换实测**：web→desktop 成功：`/_wb/health` = `mode":"desktop","phase":"ready"`，仅监听 28471、`127.0.0.1:16080`（KasmVNC）、`127.0.0.1:9222`（Electron CDP），Xkasmvnc/openbox/fcitx5/dbus 均为 workbuddy 且 X30 锁/socket 正常；desktop→web 成功：health = `mode":"web","phase":"ready"`，监听 28471/28472/9222，桌面进程与 `/tmp/.X30-lock`、`/tmp/.X11-unix/X30` 全部清理，无残留。
- **遗留**：真实账号登录/上传/VNC 内 OAuth 回调与 Web/桌面共享登录态全链路交互回归；应用中心桌面入口展示；M4 加固。

## 17. 设置页核验与 P1 热修复（2026-12-27）

- **设置页全量核验**：18 个设置入口（通用、个人主页、套餐与积分、外观、快捷键、个性化、记忆与进化、智能体、模型、助理、设备连接、对话流、数据导入、数据管理、应用管理、安全中心、关于、获取帮助）均可打开；模型页恢复显示模型列表与辅助任务模型；数据导入恢复显示设备列表；套餐与积分改为提示在新标签页打开官方登录/套餐页的降级方案。
- **P1 修复**（热修复已上线，并由 `scripts/p1-hotfix-deploy.sh` 固化）：
  - `adapter/server.mjs`：`LOCAL_REQUESTS` 增加 `app:getAutoLaunchEnabled`（false）、`app:setAutoLaunchEnabled`、`window:getBundledRuntimeConfig`（与桌面默认一致）与 `window:saveBundledRuntimeConfig`。
  - `adapter/shim.js`：新增 `installCoverUrlBridge()`，把 `wb-cover://cover/?u=...` 还原为原始 https 图片地址；保留套餐 iframe 的 srcdoc 新标签提示方案。
  - `scripts/patch_runtime_outbound.py` + `build-fpk.sh`：将 `@genie/agent-harness` 出站消息节点上限由 `1e5` 提到 `1e6`，解决 `plugin.getPluginMarketplaces` 的 `Outbound message is too complex`；锚点缺失/重复时显式退出 2。
- **测试**：`tests/adapter/selftest_adapter_p1.sh` 覆盖语法、LOCAL_REQUESTS、`wb-cover` 桥、outbound 补丁/幂等/错误路径；`tests/build/selftest_build.sh` 的 fixture asar 增加 agent-harness 文件并断言构建后补丁生效。
- **遗留（非阻塞）**：`ima` 扩展 federated remote 报错（React Router context）、`agent-mail` 重复注册 layout 告警、`plugin.getPluginMarketplaces` 的 outbound 修复需线上复测、真实桌面账号登录/OAuth 回调与共享登录态全链路、M4 加固。

## 18. P4 资料库隐藏 keep-alive 修复（2026-12-27）

- **根因**：资料库远程应用（library remote）的 `ExtensionKeepAliveHost` 会在后台预载已连接连接器对应的扩展，ima 以 `<wb-extension data-inactive="true">` 隐藏挂载；该挂载点在 library 自己的 React 树里，拿不到宿主共享 `react-router` 的 context，ima 远程组件调用 `useLocation()` 时抛 invariant 并显示「网络异常重新加载」。直接打开扩展页或新建任务页不会触发。
- **修复**：`scripts/patch_runtime_renderer.py` 在宿主 `createExtensionFederationHost` 渲染远程组件处包 `__wbEnsureExtensionRouter`：`useInRouterContext()` 为 false 时用宿主共享的 `MemoryRouter` 包裹；已有 Router 时原样渲染。同时修正 `patch_runtime_renderer.py` 的锚点校验/幂等（`renderer-*.js` 唯一含 `createExtensionFederationHost`，共享 router chunk 为 `dist-*.js` 中导出 `C as useInRouterContext`、`a as MemoryRouter`），接入 `build-fpk.sh` 与 `p1-hotfix-deploy.sh`。
- **验证**：CDP 拦截修补后的 `renderer-*.js`，真实点击「资料库」tab 后 hidden host 仍出现，但 ima 不再报错、无 useLocation invariant；`lexiang`/`tdocs` 仍为未安装提示（隐藏、非阻塞）。`tests/adapter/selftest_adapter_p1.sh` 覆盖补丁/幂等/缺锚点失败路径。
- **构建产物**（2026-12-27 14:26）：`dist/workbuddy-5.11.8-x86.fpk`，606,117,172 字节，sha256 `82bd927badc25a9c6a97265a3dd6e4a1edf3a7fded88528ab83803d8835e08ff`，manifest checksum `4d4181a5eee0b702f7476670412cfcf7`。
- **构建注意**：`TMPDIR` 不能指向 `--work`（默认 `build/`）内部，否则 `fnpack build` 会把 build 目录递归复制进自己的临时目录并耗尽磁盘；`build-fpk.sh` 现已检测并拒绝这种用法。构建用 `TMPDIR="$PWD/tmp-fnpack"`（位于 build 之外）。
- **生产部署**：需 root 运行 `bash scripts/p1-hotfix-deploy.sh`（会备份 adapter/shim/renderer 并重启应用）或由 App Center 安装新 fpk；部署前生产 renderer 仍是未打补丁版本。
## 19. P4 补充修复：ima fallback grant 缓存与 lexiang iframe 分支（2026-12-27）

- **ima `Extension Local RPC fallback grant is invalid`**：`createExtensionInvokeRouter` 的 `g`（按 extensionId 的 fallback 缓存）在 5 分钟 `until` 内会一直复用旧 `fallbackToken`，不会重新 `resolveEntry`；daemon 清理该扩展 grant 后，UI 报 `Extension Local RPC fallback grant is invalid`，点重试仍发旧 token。`patch_runtime_renderer.py` 现将缓存路径的 `invokeHostFallback` 包在 try/catch 中：错误（或 cause）为 `PERMISSION_DENIED` / `EXTENSION_CONTEXT_STALE` / `fallback grant is (invalid|stale)` 时 `g.delete(e)` 并回落到重新 `resolveEntry` 再试；其他错误照常抛出。
- **lexiang 打开空白**：`lexiang-VccNwh7W.js` 仅在 `getProductConfiguration?.()?.privateHost?.lexiangHost` 非空时将 `u=!!c` 置真并走 `<webview>` 分支；普通浏览器（本 Web 适配层设置 `window.__wbWebAdapter = true`）没有 `<webview>`，于是白屏。现仅当 `window.__wbWebAdapter` 不为真（Electron 桌面）时接受 `lexiangHost`，Web 下回落到同一组件已有的 `<iframe>` 分支（`useLexiangHostBridge` 已原生支持 iframe 的 `postMessage` 桥）。
- **验证**：临时副本上执行补丁、`node --input-type=module --check` 通过；`tests/adapter/selftest_adapter_p1.sh` 通过（fixture 覆盖两个新锚点与幂等）。补丁后的 `.wb-orig` 备份仍保留。
- **构建产物**（2026-12-27 16:54）：`dist/workbuddy-5.11.8-x86.fpk`，606,162,056 字节，sha256 `006c4153e18ed4b9141f96f48380d4b2e3c2996c0323147c63b404b63bc4272d`，manifest checksum `d258dd6e3d7746bc440155aaaec8a65f`；lexiang chunk sha256 `d0b576dcd31bee08802bad53b0c1e879bafadf4b2ab8dcadee8fa8e4e2bba13a`；`p1-hotfix-deploy.sh` 同步备份/修正 lexiang chunk 属主。
- **状态**：仍需 root 执行 `bash scripts/p1-hotfix-deploy.sh`（或安装新构建 fpk）后才能在生产验证；生产当前运行的是上一版 renderer（仅 Router 补丁）。

## 20. P5：ima 数据加载、辅助任务模型与 Flat 分组查看更多（2026-12-27）

- **ima 发现页加载不出数据**：外层 WorkBuddy Web 未修复前，`发现 → ima` iframe 先显示 ima 登录页；登录后仍无线索，因为 ima 页面脚本按 `navigator.userAgent` 在 `M`(WorkBuddyBridge) / `WOt` 之间选桥，只有 UA 匹配 `/workbuddy|learnbuddy/i` 才选前者；无头 Chromium 默认 `HeadlessChrome/154` 选到 `WOt`，`getToken` 抛 `Method not implemented.`。CDP 对主页面与 iframe 同时设置 UA 并重载 iframe 后，ima 知识库正常显示个人/共享知识库与文件数据；修复为 `cmd/main` 的 Chromium 启动参数增加 `--user-agent`（含 `WorkBuddy/5.11.8`，可被 `WB_BROWSER_UA` 覆盖）。
- **辅助任务模型加载失败**：设置 → 模型 → 辅助任务模型报「加载失败，请稍后重试」；CDP 复核 `window.wb.invoke('wb:modelVariants:getLite', [])` 返回 `EACCES: permission denied, mkdir '/tmp/workbuddy-host-cli/__workbuddy_cli_host__-0-...'`。`/tmp/workbuddy-host-cli` 属用户 `ewind72000`（755），workbuddy 守护进程无法创建子目录；修复为 `adapter/server.mjs` 启动 daemon 时注入 `TMPDIR/TMP/TEMP=${DATA_ROOT}/tmp`，使 `os.tmpdir()` 指向应用自有目录（`/vol2/@appdata/workbuddy/tmp`）。不依赖删除共享 `/tmp` 目录，对其他用户/实例互不影响。
- **会话分组 → 定时任务分组「查看更多」无反应**：新版 Flat 侧栏把定时任务目录（`ut.current` 里的 `grouped-sub-workdir:...automation-...`）的「查看更多」回调 `St` 路由到 `pt/scheduledTaskGroupVisibleCount`，但 `deriveFlatRows` 的 `appendSubfolder` 只读取通用 `ht/groupVisibleCount` 与 `groupCollapsedMap`；因此点击只改 `pt` 不改变列表。`St` 和 `wt` 的 scheduled 特殊分支在 Flat 下应视为普通组：`scripts/patch_runtime_renderer.py` 增加 FLAT 两处替换（`St` 的 `ut.current.has(e)` 前加 `!fn&&`；`wt` 清理 `ht` 的循环条件改为 `(!fn&&ut.current.has(n))`），旧侧栏路径行为不变。CDP 拦截替换测试：点击「查看更多 (6)」后显示「收起」，再点「收起」恢复 `(6)`，双向通过。
- **验证**：`tests/adapter/selftest_adapter_p1.sh` 扩展 fixture 与断言（FLAT showmore/collapse、`cmd/main` UA、adapter TMPDIR），已通过。生产资产属 `workbuddy`，本会话用户无写权限，需 root 部署。

- **构建产物**（2026-12-27 18:06）：`dist/workbuddy-5.11.8-x86.fpk`，606,420,008 字节，sha256 `4371dbb6f5c2cc3b50abb5238ddb25ad7c206f8fe3c65a6b63772ef29f1777f6`，manifest checksum `4938d97df1fa8a88bd556e9da3dc101e`；已从 fpk 解包复核 `cmd/main` UA、adapter `TMPDIR` 与 `src-*.js` 的 Flat show-more/collapse 补丁。
- **部署**：`scripts/p1-hotfix-deploy.sh` 已纳入 `cmd/main` 安装（root:root 0755）、renderer/sidecar 补丁及 JS 属主回收（renderer 目录下 root 属主 JS 改回 workbuddy）；root 运行后重启应用并等 `http://127.0.0.1:28471/_wb/health`。

## 21. 方案 A：非当前模式入口自动 302（2026-12-27）

- **现象**：真机 fnOS 应用中心桌面出现「WorkBuddy」与「WorkBuddy 桌面」两个图标，但两者打开后的地址栏均为 `/<令牌>`（无 `/desktop/`）。桌面模式下根入口命中「当前为桌面模式」503 指引页，导致两个图标都无法直接进入桌面。
- **根因**：fnOS 应用中心对 `ui/config` 多个 `.url` 入口的桌面快捷方式只使用根路径（manifest `desktop_applaunchname=workbuddy.main`，或应用中心未透传第二入口路径）；gateway 原先在桌面模式对根/Web 路径一律返回 503 指引页，而非跳转。21:31 web→desktop 切换后桌面图标消失（App Center 记录同一秒的 `APP_CRASH`，切换导致状态错位）与本现象同源但因果关系仍待 root 日志确认。
- **修改**：`fpk/patched/app/gateway/server.mjs`：新增 `redirect()`；Web 模式 `/<token>/desktop[/...]` 302 → `/<token>/`；桌面模式 `/<token>/` 等非 `desktop/` 的带令牌路径 302 → `/<token>/desktop/`；`/<token>/desktop` 仍 302 补齐斜杠；仅模式切换中 / 模式文件不可用保留 503。token/Origin 校验顺序不变。
- **测试**：`tests/gateway/selftest_gateway.sh` 更新为断言 302 + Location（Web 模式 `/desktop/`、`/desktop`、`/desktop/foo?x=1` → `/<token>/`；桌面模式 `/<token>/`、`/<token>`、`/<token>/foo?x=1` → `/<token>/desktop/`），8 组全过；`node --check` 与 `bash -n` 通过。
- **文档**：README 双模式入口说明与测试覆盖列表、`docs/dual-mode-plan.md` §4.2/§10/§12/§13 同步更新（历史实测记录标注「方案 A 后为 302，见 §21」）。
- **构建产物**（2026-12-27 23:10，含 Content-Length 去重修正）：`dist/workbuddy-5.11.8-x86.fpk`，606,425,971 字节，sha256 `92f9266aafa2aa0d84a97f5110c0e0594095d97401161cffba67fdfa97a248ae`，manifest checksum `c54554aa4aee33bf5ac5a45955731d15`；已从 fpk 解包复核 `gateway/server.mjs` sha256 `f66429b4b3d74120e381d92c496241b15365400f8c3005aaccae0506784941c5` 与仓库一致；旧构建留存为 `dist/workbuddy-5.11.8-x86.pre-r3.fpk`。
- **部署与复验**：gateway 位于 `/vol2/@appcenter/workbuddy/gateway/server.mjs`，需 root 更新并停止/启动应用；可运行 `bash scripts/gateway-hotfix-deploy.sh`（root，备份后替换并重启、等 health），或在 App Center 安装新 fpk。首版（无头去重修正）部署后实测桌面模式 `/<令牌>/` 与 `/<令牌>/desktop` 均 302 到 `/<令牌>/desktop/`、`/<令牌>/desktop/` 返回 200，但浏览器提示 `ERR_RESPONSE_HEADERS_MULTIPLE_CONTENT_LENGTH`；已修复并重构建，**待重新部署复验**（本会话无写权限）。

## 22. Web 模式乐享授权 iframe 修复与 ima 浏览器登录限制（2026-12-28）

- **用户反馈**（2026-12-27）：Web 模式下「发现 → ima」和「发现 → 乐享知识库」仍异常。
- **乐享授权页空白根因**：`auth-*.js` 的 `AuthGuide` 在 `authorizing` 状态用 `document.createElement(\`webview\`)` 承载授权页，普通浏览器没有 `<webview>` 元素，点击「立即前往授权」后主区域保持空白（已复现 innerHTML 只有空容器）。CDP 实测在页面 DOM 将 `webview` 替换为同 `src` 的 iframe 后，乐享登录页（微信扫码/企业微信/统一身份）正常加载；`GET /console/as/p/connector/oauth/lexiang-ol/connect` 未见 X-Frame-Options/CSP frame 限制。
- **修复**：`scripts/patch_runtime_renderer.py` 新增 `AUTH_ANCHOR` 唯一锚点替换：`document.createElement(window.__wbWebAdapter?\`iframe\`:\`webview\`)`；Web 适配层（`window.__wbWebAdapter=true`，由 adapter 注入的 shim 设置）用 iframe，Electron 桌面模式未注入 shim，保持 webview。`tests/adapter/selftest_adapter_p1.sh` fixture 新增 `auth-test.js` 断言与幂等重跑；`p1-hotfix-deploy.sh` 备份 `auth-*.js`。真实构建资产验证：`auth-Cma0hy6X.js` 11562 → 11593 字节，补丁脚本幂等通过。
- **ima 普通浏览器限制**：ima 远端页 `https://ima.qq.com/open-wikis` 的主 bundle 用 `/workbuddy|learnbuddy/i.test(navigator.userAgent)` 决定宿主桥：命中才 `import('./lib-DaU4zH6F.js')` 的 `WorkBuddyBridge`（可向 WorkBuddy 请求 ima token）；普通浏览器 UA 走 `new WOt` 空实现，`getToken` 抛 `Method not implemented.`，因此显示「登录一下，即可开启你的专属知识库 / 立即登录」。实测：普通 UA 下 url 追加 `_host=workbuddy` 无效（lib 只在 UA 命中时才被 import）；CDP 强制 WorkBuddy UA 可显示知识库；点击 iframe 内「立即登录」可正常弹出「微信扫码登录」面板（DOM click 验证）。结论：Web 模式普通浏览器需用户在 ima 面板内用 ima 账号扫码登录（独立登录态），无法通过 WorkBuddy 账号免登；桌面模式（Electron UA 含 WorkBuddy）保持免登。未采用代理改写远端脚本的方案。
- **部署**：渲染资产位于 `/vol2/@appcenter/workbuddy/runtime/renderer/assets`（属主 workbuddy），本会话无写权限；需用户 root 运行 `bash scripts/p1-hotfix-deploy.sh`（备份 auth-*.js、应用补丁、重启应用并等 health）或安装新 fpk，之后强制刷新浏览器页面获取新 `auth-*.js`。
- **构建产物**（2026-12-28 00:06）：`dist/workbuddy-5.11.8-x86.fpk`，606,419,315 字节，sha256 `3b30638492e9831f094cb06b7ee6f04d97aaf3e59c08f5153750ac696b59623d`，manifest checksum `578db3b2dfcaa912252d7eb8e4d121a8`；解包复核 `runtime/renderer/assets/auth-Cma0hy6X.js` sha256 `914100392e216126035acb19af9a52e2c81cb6ca4cd2d885b77dfdb9b21e4bca`、含补丁标记 1 处；旧构建留存 `dist/workbuddy-5.11.8-x86.pre-r4.fpk`。

## 23. 手机端「t.list is not a function」诊断补丁（2026-12-28）

- **现象**：用户从飞牛手机 App 打开 WorkBuddy（Web 模式）时，从会话列表打开定时任务运行记录没反应；在定时任务里点击某个定时任务定义打开会话，弹红色 toast「t.list is not a function」；之前日期多次执行的历史会话点开也没反应。桌面浏览器与无头 Chromium（含移动端 UA/视口、普通 UA）均未复现；daemon 日志中 `wb:conversations:get` 等调用均成功，`adapter.log` 无对应错误。toast 为渲染层 `toast.error`，原文可能来自某个 catch 的 `e.message`（如 `createConversation` 的 `Y.error(n.message)`），需拿到真实调用栈才能定位。
- **方案 A（用户选定）**：临时前端错误上报补丁，不动业务逻辑。
  - `fpk/patched/app/adapter/shim.js`：新增 `createDiagReporter()`/`installConsoleDiag()`/`window.__wbDiag`。捕获 `error`、`unhandledrejection`、含 `is not a function|Cannot read propert|TypeError` 的 `console.error`（去重发送），携带最近 12 次点击轨迹、`location.href`、UA、视口；通过 `navigator.sendBeacon` POST 到 `/<令牌>/_wb/diag`（令牌取当前路径首段；退回 `/_wb/diag`）。
  - `fpk/patched/app/adapter/server.mjs`：新增鉴权后的 `POST /_wb/diag`（同源校验 + 32KB 限制，JSON 写入 `adapter.log`，`writeLog('frontend-diag', ...)`）；静态渲染资源响应加 `Cache-Control: no-cache`，让手机端拿到最新 bundle。
  - `scripts/patch_runtime_renderer.py`：新增第 6 个补丁，把 `toast-manage-*.js` 中的 `toast.error=(e,t={})=>toast({...t,message:e,type:\`error\`})` 包一层，在 `toast.error` 调用时把 `message` 与 `new Error().stack` 发给 `window.__wbDiag`；幂等标记 `window.__wbDiag&&window.__wbDiag(\`toast.error\``。已用生产 5 个资产文件副本验证：`toast-manage-CJtDguZ8.js` 7027 → 7143 字节，二次运行输出 already patched，`node --check` 通过。
  - `tests/adapter/selftest_adapter_p1.sh`：新增 `_wb/diag` 路由、`window.__wbDiag`、toast fixture 断言；`bash tests/adapter/selftest_adapter_p1.sh` 全部通过。
  - `scripts/p1-hotfix-deploy.sh`：备份 `toast-manage-*.js`；health 通过后提示 `grep frontend-diag /vol2/@appdata/workbuddy/logs/adapter.log`。
- **部署与下一步**：需用户 root 执行 `bash scripts/p1-hotfix-deploy.sh`（会重启 WorkBuddy 应用）。之后在手机端复现报错，读取 `adapter.log` 中 `frontend-diag` 条目即可得到报错原文、调用栈与最近点击轨迹，再据此修复根因。

## 24. 手机端会话内容骨架/运行记录点击无反应修复（2026-12-28）

- **现象**（2026-12-28 09:52）：手机 Web 模式下会话列表的单独会话可以点开，但进入后一直骨架无数据；定时任务「运行记录」中的会话点击「没有反应」。
- **根因 1（历史找不到）**：2026-12-26 路径改写只把 DB `sessions.cwd` 改到 `/vol2/...` 新路径，`projects/` 历史目录名仍按旧 cwd 压缩（`home-ewind72000-WorkBuddy-…`）。daemon 的 `resolveWorkspaceProjectKeyCandidates()` 按新 cwd 算 `vol2-@appdata-workbuddy-workspace-WorkBuddy-…`，在 `projects/` 下找不到会话 jsonl（daemon.log 记 `history-missing`），前端渲染层只拿到空会话；`conversations:get` 本身成功，所以界面不报错。同类状态也解释了运行记录点开后主区空白。
- **修复 1**：新增 `scripts/fix-projects-legacy-links.py`，按 `project_key(cwd)=cwd.replace("/","-").lstrip("-")` 计算期望目录，把旧目录中的 `<sid>.jsonl` 与 `<sid>/` 子树以硬链接补到期望目录（只增不改/不覆盖/幂等；`--apply` 需 root；多源默认跳过，`--ambiguous newest|oldest|largest` 取舍；`--include-deleted` 可选）。dry-run：551 会话，已在位 15，待补 503（含 1 多源 `511add72`、12 无源、20 已删除），将新建 459 目录、5801 硬链接。已在真实生产副本与合成数据上验证脚本逻辑与幂等。
- **根因 2（窄屏抽屉遮挡）**：运行记录详情面板在手机（≤640px）下是覆盖主区的全屏抽屉（`layout-window-frame__aside is-window is-drawer`），点击记录后路由已跳到会话、主区在背后渲染，但抽屉仍盖住全部内容，用户观感为「点击没反应」；点击时调用的 `AutomationRunsDetailPanel` 还会 `c.detail.open(...)`，路由带 `automationId&recordId` 时 `AutomationRouteProvider` 的 effect 还会自动重开抽屉。
- **修复 2**：`scripts/patch_runtime_renderer.py` 新增第 7 个补丁（`common-*.js`）：窄屏且非 artifact 详情时点击记录改为 `l.close()`（关闭抽屉）后 `a('/conversation/<id>')`；窄屏下 `AutomationRouteProvider` 的自动打开 effect 加 `window.innerWidth>640` 守卫。补丁锚点各 1 次命中，生产资产副本验证 6666759→6666821 字节、`node --check` 通过、重复运行幂等。
- **部署**：`scripts/p1-hotfix-deploy.sh` 备份新增 `common-*.js`；新增 `scripts/p2-hotfix-deploy.sh`（root）：先 `fix-projects-legacy-links.py --apply`，再执行 P1 热修复（含重启应用），需用户执行。自测 `tests/adapter/selftest_adapter_p1.sh` 增加 common fixture 断言并通过。

## 25. PC 浏览器慢网「启动失败」误报修复：静态资源 gzip + ETag 与骨架页超时放宽（2026-12-28）

- **现象**：用户反馈手机端已正常；PC 浏览器从飞牛网址点 WorkBuddy 图标，网速慢时弹出「启动失败」+「重启」弹窗（背景为骨架占位），等很久后界面才显示。
- **根因 1（超时看门狗）**：`runtime/renderer/skeleton/skeleton-bootstrap.js` 在加载后 `setTimeout(()=>{b||V()},25e3)`（25 秒）未收到启动完成即调用 `V()` 显示 `#sk-overlay`（「启动失败」/「重启」，按钮发送 `app:restart`）。Web 模式下 shim 提供 `window.workbuddyDesktop.ipcRenderer`，看门狗生效；应用挂载完成后由 `window.__removeSkeleton()` 移除骨架。无头实测本地加载骨架移除耗时 6.56s。
- **根因 2（首屏体积）**：CDP Network 实测首屏本地 28471 请求 801 次、约 47.75MB，0 个响应带 `Content-Encoding`；渲染资产服务（`adapter/server.mjs`）仅 `Cache-Control: no-cache` 无 ETag/Last-Modified、不压缩，每次打开全量重下（`common-DsqQVhiZ.js` 6.67MB、`editor.api2` 3.93MB、`esm-DyAPoyKW.js` 3.49MB 等）；gzip -5 估算 796 个文件共约 12.23MB。网关只透传（web 模式 `injectPath` 未设置时保留 Accept-Encoding）。
- **修复 A（`fpk/patched/app/adapter/server.mjs`）**：新增 `serveStaticAsset`，renderer 静态服务与 `/_wb/ext/` 共用：文本类扩展（js/mjs/css/html/json/map/svg/txt/xml）≥1KB 且请求 `Accept-Encoding` 接受 gzip 时返回 `Content-Encoding: gzip`（level 5，异步压缩，按 size+mtime 缓存，LRU 上限 48MB，同文件并发压缩合并）；所有静态响应带弱 ETag `W/"<size>-<mtime>"` 与 `Vary: Accept-Encoding`，`If-None-Match` 命中返回 304；`Cache-Control: no-cache` 保留，二次打开仅做校验；HEAD 只返回头；gzip 失败回落明文流。
- **修复 B（`scripts/patch_runtime_renderer.py`）**：新增骨架页唯一锚点补丁 `setTimeout(()=>{b||V()},25e3)` → `setTimeout(()=>{b||V()},window.__wbWebAdapter?12e4:25e3)`：Web 适配层放宽到 120 秒，Electron 桌面模式保持 25 秒；幂等标记 `window.__wbWebAdapter?12e4:25e3`。基准锚点在线上 80,655 字节文件命中 1 次，补丁后 80,682 字节，`node --check` 通过。
- **部署**：`scripts/p1-hotfix-deploy.sh` 备份新增 `skeleton-bootstrap.js` 并回收 skeleton 目录 root 属主 JS；用户 root 执行 `bash scripts/p1-hotfix-deploy.sh` 即可（覆盖 server.mjs + 运行全部 renderer 补丁 + 重启应用）。
- **测试**：新增 `tests/adapter/selftest_static_assets.mjs`（从 server.mjs 提取静态处理代码起本地 HTTP 服务，断言 gzip 可还原、304 无体、明文 Content-Length、HEAD）并接入 `tests/adapter/selftest_adapter_p1.sh`；selftest 增加 gzip/ETag 与骨架页 fixture 断言；`bash tests/adapter/selftest_adapter_p1.sh` 全部通过（含幂等重跑与缺锚点失败路径）。

## 26. Web 模式顶栏搜索与导航栏菜单修复（2026-12-28）

- **现象**：Web 模式下点击主界面左上角「搜索」按钮无任何反应；点击顶栏「编辑 / 窗口 / 帮助 / 关于」菜单项（设置、关于 WorkBuddy、检查更新、诊断工具、资源占用、打开日志目录、意见反馈、编辑操作等）也没有反应，个别项报错或静默失败。
- **根因**：桌面端这些能力由 Electron 主进程提供：搜索按钮调用 `wb.windows.open({appId:'global-search'})`，需要 `WindowsService` 创建独立窗口；菜单命令调用 `executeMenuCommand`（部分经 `window.__wbHostMenuCommand`），需要主进程 fallback 处理。Web 适配层原先没有 `wb:windows:*` handler，`executeMenuCommand` 经 `hostInvoke` 或 daemon transition 的 `message` 请求转发给守护进程后返回 `No handler`，渲染层 `.catch(()=>{})` 吞掉错误，因此表现为点击无反应。
- **实现（`fpk/patched/app/adapter/shim.js`）**：
  - 新增 `createWebWindowManager`：在浏览器内提供同形窗口服务。注册 main / global-search / settings / conversation / image-viewer / office / buddy-app / im-* / wechat-chat-history / developer-profile 等窗口应用，iframe 加载 `?windowAppId=<appId>&windowKind=...&windowId=window:<appId>:<uuid>&windowPreset=...&token=...`；支持单实例策略复用、窗口层级/任务栏/拖动/最小化/最大化/关闭/焦点、`wb:windows:*` 完整方法（`open/list/getSelf/getInitialPayload/postMessage/consumeMessages/ackMessage/focus/closeById/navigate/minimize/maximize/unmaximize/reload/...`）、事件 `wb:windows:opened/closed/stateChanged/message` 与 `navigate` 投递（main 窗口经 SDK 事件总线消费，子窗口经 `postMessage` 投递）；主窗口失焦后浮层窗口最小化到任务栏，点击主区域或任务栏恢复。
  - 本地拦截 `wb:windows:*`、`wb:$bridge:*`（仅订阅相关事件名）与 `executeMenuCommand`：`HostBridge` 通过 `createLocalHostInvoker` 优先本地处理，子窗口通过同源 `postMessage` RPC 转发到父窗口；`TransportBridge` 对 `message` 帧中的 `executeMenuCommand` 请求本地执行并按 `response/error` 格式回包，避免发往 daemon 得到 `No handler`；新增 `window.__wbHostMenuCommand = (commandId) => runMenuCommand(commandId)`。
  - 菜单命令本地实现：打开设置窗口（`settings`，默认定位「设置」tab）、关于弹窗（Web 模式说明 + 版本号）、检查更新/下载/安装更新提示（提示在 fnOS 应用中心更新）、诊断工具/网络检测/资源占用/意见反馈（经 SDK host event 打开对应弹窗）、打开日志目录（提示服务器日志路径）、编辑菜单（撤销/重做/剪切/复制/粘贴/全选，优先输入框，粘贴走 `navigator.clipboard` 并带降级提示）；不支持项（退出、退出应用、DevTools、复制用户 ID、自定义环境/环境切换、性能录制、IOA 开关）给出明确 toast 提示。
  - 其他：`window.__workbuddyResourceMonitor` 补齐 `sample()`/`subscribe()` 同形快照（基于 `performance.memory`，不虚报 CPU），使「资源占用」弹窗可挂载；`server.mjs` 在首页 shim 配置中注入 `window.__WB_LOG_DIR__` 供「打开日志目录」使用。
- **验证**：CDP 9222 真实浏览器（测试脚手架 `/tmp/wb-test-harness.mjs`，控制口 127.0.0.1:9333）实测：搜索按钮打开 global-search 窗口、搜索结果跳转主窗口并聚焦、Esc 关闭；帮助→设置/诊断工具/资源占用/打开日志目录/意见反馈、关于→关于 WorkBuddy/检查更新提示、编辑→全选（textarea 选区 0..11）均通过；`node --check` 通过。
- **部署**：无新增运行依赖，用户 root 执行 `bash scripts/p1-hotfix-deploy.sh`（覆盖 `server.mjs`/`shim.js` 并重启 WorkBuddy 应用）即可生效。

## 27. 手机端内嵌窗口与第三方应用显示修复（2026-12-28）

- **现象**：在约 360 CSS px 宽的移动 WebView 中，设置窗口顶部导航仍按桌面双列竖排；「发现 → ima」显示为被缩小的桌面页，登录入口尺寸极小/点击后登录失败；「发现 → 乐享知识库」授权页可显示，但移动登录页点「微信登录」后报 `ERR_UNKNOWN_URL_SCHEME`（移动页用 `weixin://dl/business?...` 深链拉起微信）。
- **根因**：
  1. 主壳移动布局由 `useShellLayoutFacts` 按 600px 断点（24px 回滞）计算，`useMobileLayoutBodyClass` 给 `<body>` 加 `wb-mobile-layout`；设置等独立窗口不跑该 hook。
  2. `.layout-window-frame` 行内 `min-width:400px`，360/390 视口下乐享授权 iframe 溢出被裁切。
  3. `ima.qq.com/open-wikis` 为固定 880px 桌面页面（容器 `min-width:880px`）；普通浏览器 UA 下其宿主桥走占位实现（仅 `WorkBuddy/LearnBuddy` UA 才加载 `WorkBuddyBridge`），无法复用 WorkBuddy 已登录的 ima 授权（daemon `extensions.invoke('ima','authStatus')` 已 authed），因此在 Web 中只能出现「立即登录」；把页面整体等比缩小后字号约 0.35 倍，登录入口仍难用且嵌套登录 iframe 在部分 WebView 中报「页面错误」。
  4. 乐享移动登录页对微信登录使用深链，普通 WebView 无法处理；页面自身另有「手机号」「腾讯统一身份」入口可正常使用。
- **实现（`fpk/patched/app/adapter/shim.js`）**：
  - `installMobileLayoutFixes()`：窄屏（`innerWidth < 600`，`>= 624` 退出）同步 `body.wb-mobile-layout`；注入 `@media (max-width:599.98px){.layout-window-frame{min-width:0!important}}`；不再缩放 ima iframe。
  - `installMobileImaPanel()`：窄屏且 `.ima-library-view` 可见时挂原生面板 `#wb-ima-mobile-root.wb-ima-m`（顶部返回/标题/新窗口打开/刷新、知识库搜索与库内搜索、面包屑、分组卡片、文件夹与分页、文件预览），容器加 `wb-ima-m-host` 隐藏官方 iframe；宽屏或不可见时卸载（保留状态）。数据通过 `window.wb.extensions.invoke('ima', …)` 调用 `kbList`/`kbSearch`/`filesList`/`filesSearch`/`filesViewUrl`/`filesContent`；预览规则：图片 `download_url`，text/markdown `filesContent`，笔记给提示，PDF/Office 等使用 `preview_url` iframe（顶部提示可在新窗口打开），其余给不支持提示。全部文本用 `textContent` 渲染。
  - `installMobileLexiangHint()`：窄屏且 `.lexiang-auth-webview-container` 中存在 `iframe.lexiang-auth-webview` 时加 `wb-lexiang-m-host`（iframe 自适应剩余高度）并在顶部插入 `.wb-lexiang-m-hint` 提示（改用「其他登录方式」的手机号或腾讯统一身份，或电脑端授权）与「刷新授权页」按钮；宽屏移除。
- **验证**：`node --check`、`bash tests/adapter/selftest_adapter_p1.sh` 通过；CDP 移动端（360×800，模拟 Android WebView UA，脚手架 `/tmp/mob-harness.mjs` 控制口 9334 拦截 `/_wb/shim.js` 注入本地 shim）：设置窗口 iframe body 含 `wb-mobile-layout`、导航横向滚动；ima 面板列出个人/共享知识库（even的知识库 30646、小苹果错题本 21、股票 1、IT技术 0），库内搜索「数学」返回 4 条，知识库搜索「IT」命中 IT技术，进入文件夹与图片预览（2322×3370 原图），`表.pdf` 的 `preview_url` iframe 正常渲染，TXT 走 `open-txt` iframe；切到宽屏（700px）时面板卸载、iframe 还原，回到 360px 重新挂载并保留状态；乐享授权 iframe 出现后提示条显示且 iframe 高度 654px（360 视口内完整显示 Logo/微信登录/其他登录方式）。截图：`/tmp/mob-ima-new.png`、`/tmp/mob-ima-kb.png`、`/tmp/mob-ima-img.png`、`/tmp/mob-ima-pdf.png`、`/tmp/mob-lex-auth.png`。
- **限制与说明**：ima 面板只覆盖知识库浏览、搜索与只读预览，不包含 ima 聊天/上传/编辑；原生面板依赖 ima 扩展 API 的应用层密钥机制（`window.wb.extensions.invoke`），因此手机 WebView 复用 WorkBuddy 已登录的 ima 授权；乐享微信登录深链需实体微信客户端，提示仅引导使用页内其他登录方式（说明文案已确认在移动登录页可见）。桌面模式不受影响。部署：root 执行 `bash scripts/p1-hotfix-deploy.sh`。

## 28. PC 普通浏览器下 ima / 乐享内嵌应用修复（2026-12-28）

- **现象**：用户在 PC 浏览器打开 fnOS 桌面中的 WorkBuddy Web 后，「发现 → ima」显示「出错了 / 重试」（ima 远端页的错误态），「发现 → 乐享知识库」授权 iframe 停在登录页/二维码页；同一台机器用 WorkBuddy 桌面自带 Chromium（UA 含 `WorkBuddy/5.11.8`）打开时 ima 正常。
- **根因**：
  1. `ima.qq.com/open-wikis` 的主包按 `navigator.userAgent` 选择宿主桥：仅 `/workbuddy|learnbuddy/i.test(navigator.userAgent)` 时动态加载 `WorkBuddyBridge`（`lib-*.js`），否则加载占位实现。fnOS「WorkBuddy 桌面」的 Chromium 由 `fpk/base/cmd/main` 启动时附带 `--user-agent=... WorkBuddy/5.11.8 ...`；普通 PC 浏览器 UA 不含该标识，无法通过宿主桥拿到 daemon 的 ima 授权（`extensions.invoke('ima','authStatus')` 已 `authed`），只能走远端自己的登录流程，在普通 WebView/浏览器中出现登录页或错误态。`_host=workbuddy` 参数也不能改变 import 分支。
  2. 乐享授权 iframe 在 Web 模式由 `AuthGuide` 以 `<iframe>` 渲染；PC 浏览器中 OAuth 页面可能停在登录页或重定向后空白，而 §27 的提示条只覆盖窄屏（<600px）。
- **实现（`fpk/patched/app/adapter/shim.js`）**：
  - `installMobileImaPanel()`：启用条件由 `innerWidth < 600` 改为 `innerWidth < 600 || !/workbuddy|learnbuddy/i.test(navigator.userAgent)`；非 WorkBuddy UA 在任意宽度都会隐藏官方 iframe（`.wb-ima-m-host iframe.ima-library-view__iframe{display:none}`）并挂载原生面板，桌面宽度下用 `@media (min-width:600px)` 把面板宽度限制为 760px 居中；WorkBuddy 桌面自带 Chromium 在宽屏下仍使用官方 iframe。
  - `installMobileLexiangHint()`：提示条对宽度不再设门槛；手机宽度使用原提示（微信深链不可用时改用手机号/腾讯统一身份或电脑端授权）+「刷新授权页」；PC 宽度提示在下方完成授权（微信扫码等），并提供「新窗口打开授权页」（`window.open(frame.src, '_blank', 'noopener,noreferrer')`，授权完成后主窗口轮询 `connectorOauthStatus` 自动连接）与「刷新授权页」；`.wb-lexiang-m-host` 保持 iframe `flex:1;height:auto;min-height:0`，PC 下提示条最大 760px 居中。
- **验证**：普通 UA（HeadlessChrome/154，`/tmp/pc-harness.mjs` 控制口 9335、CDP 9223，拦截 `/_wb/shim.js` 注入本地 shim）：1440×900 打开 发现 → ima：`.wb-ima-m` 挂载、官方 iframe 隐藏、知识库分组（even的知识库 30646、小苹果错题本 21、股票 1、IT技术 0）显示、进入「even的知识库」列出文件夹/Excel/Markdown/Word、md 文件文本预览正常；360×800：布局与移动端一致无横向溢出。乐享：1440 点击「立即前往授权」后容器加 `wb-lexiang-m-host`、提示条 760×92 含两个按钮、iframe 自适应 768px；360 下提示条切换为窄屏文案（仅刷新按钮）、iframe 590px。`node --check` 通过。
- **说明**：普通浏览器中 ima 仍使用 WorkBuddy 宿主已登录的 ima 授权，不再依赖远端页登录；乐享授权完成后会自动连接。部署：root 执行 `bash scripts/p1-hotfix-deploy.sh`。

## 29. Web 模式 Bash 沙箱不可用：CLI 自启 sandbox-center（2026-12-28）

- **现象**：Web 模式（无 Electron 主进程）下交互会话的 Bash 工具全部失败，报 `SandboxError 0xFFFFF826 ... center 规则快照不可用（--uid 未传或 center 从未可达且无缓存）——拒绝执行（fail-closed）`；后台自动化会话（跳过沙箱）正常。
- **根因**：桌面模式的 sandbox-center 由 Electron 主进程启动（`runtime/main/main-bootstrap.js` 的 `startSandboxCenterStep` → `host-power-events.js` 的 `SandboxCenterProcessService`）；Web 模式 daemon 链（`adapter/server.mjs` → `daemon-entry.cjs` → `daemon-app-server-entry.js` → `daemon-app-server-main.js` → `daemon-bootstrap.js`）没有任何 sandbox-center 启动代码，也不注入 `SANDBOX_CENTER_*` 环境。同时 daemon 拉起的 CLI 子进程固定带 `CODEBUDDY_HOST=workbuddy-desktop`（`sidecar-manager.js` 的 `buildAgentCliRuntimeEnv` / `server.js` 的 `buildWorkbuddyHarnessProcessEnv`），CLI 的 `resolveStartMode()` 因此在没有环境覆盖时默认 `connect-only`（只连不拉），连不到 center 时直接 fail-closed。
- **修复**：
  1. `adapter/server.mjs` 在 spawn daemon 的 `childEnv` 注入 `CODEBUDDY_SANDBOX_CENTER_START_MODE=spawn-if-missing`（已有同名环境变量时尊重原值）。
  2. 新增 `scripts/patch_runtime_sandbox_center.py`：在 `runtime/main/sidecar-manager.js` 的 `buildAgentCliRuntimeEnv`（`copyProcessEnv(a,s,[...W,`SANDBOX_CENTER_IPC_ADDRESS`,`OTEL_LOG_RAW_API_BODIES`])`）与 `runtime/main/server.js` 的 `buildWorkbuddyHarnessProcessEnv` 环境复制列表中补上 `CODEBUDDY_SANDBOX_CENTER_START_MODE`，把 daemon 的启动模式透传给 CLI / 本地 harness 会话；锚点缺失或重复时退出 2，重复执行幂等。
  3. `scripts/build-fpk.sh`、`scripts/p1-hotfix-deploy.sh` 接入补丁脚本并备份/回收 `runtime/main/sidecar-manager.js`、`server.js` 属主；`tests/adapter/selftest_adapter_p1.sh` 增加补丁/幂等/错误路径断言。
- **效果与验证**：CLI 收到 `spawn-if-missing` 后，在首次需要沙箱时由自身 `resolveRuntimeContext()` 取已登录账号 uid，按进程 pid 的 epoch 地址（`/tmp/workbuddy-sandbox-center-<appHomeHash>-<pid>.sock`）自启 `cli/vendor/sandbox/5.11.8/sandbox-center`，使用与独立 CLI 模式相同的机制，不依赖 Electron 主进程或桌面 `sandbox-center`。验证：补丁脚本在运行时副本上通过、`node --check` 通过、`buildAgentCliRuntimeEnv` 输出含 `CODEBUDDY_SANDBOX_CENTER_START_MODE=spawn-if-missing`；沙箱二进制以临时目录 + 合法 epoch 地址启动成功并生成 socket（随启随停，已清理）；`bash tests/adapter/selftest_adapter_p1.sh` 通过。线上生效需 root 执行 `bash scripts/p1-hotfix-deploy.sh` 重启应用后，在交互会话里跑一条 Bash 命令确认（会自建 sandbox-center 进程与 socket）。
- **已知边界**：每个 CLI 进程按自身 pid 启动独立 center（与独立 CLI 模式一致，资源占用随 CLI 进程数增长）；若设计需要 daemon 级共享 center，可在后续改为由 adapter/daemon 统一拉起并用 `SANDBOX_CENTER_IPC_ADDRESS` + uid 注入（已在 §30 实现）。

## 30. Web 模式 sandbox-center 改为 daemon 级共享（与桌面同构，2026-12-28）

> 注：本节注入方案部署后未能拉起 center，已由 §31 改为启用 server.js 内置装配并清理旧注入。

- **目标**：Web 模式不再依赖每个 CLI 进程各自拉起 center，而是由 daemon 启动链复用桌面同款 `host-power-events.js` 的 `createSandboxCenterProcessService` 启动单例 center；把 `SANDBOX_CENTER_IPC_ADDRESS`、`SANDBOX_CENTER_UID` 注入 daemon 环境并透传给 CLI，登录态变化时重启/停止，daemon 退出时清理；`CODEBUDDY_SANDBOX_CENTER_START_MODE` 透传保留为兜底。
- **实现**（扩展 `scripts/patch_runtime_sandbox_center.py`）：
  1. 在 `runtime/main/daemon-app-server-main.js` 的 CellJS 容器创建后（`let I=he.t(Te,{database:F,getColorScheme:()=>C.window.getColorScheme()});`）注入装配：`createSandboxCenterProcessService({getCurrentUid:()=>I.authService?.getAccount?.()?.uid, resolveAppHome:f.c, resolveConfigDir:f.c, logger})`（`f.c` 即 `getWorkbuddyConfigDir`，与桌面 `main-bootstrap.js` 的 `startSandboxCenterStep` 一致）；订阅 `I.authService.onStateChanged` 与 `I.productManager.onDidChange` 重新 `syncNow()`；`sync` 时按当前 uid 写入/清除 `process.env.SANDBOX_CENTER_UID`，service 内部的 `ensureSandboxCenterEpochAddress` 会把 `SANDBOX_CENTER_IPC_ADDRESS` 写入 daemon 环境，daemon 后续拉起的 CLI、本地 harness、sandbox-cli 均沿用同一地址。
  2. 在 `stopDaemonServices` 的 `D.hostPowerEvents?.dispose()` 之后 `await Promise.resolve(D.sandboxCenter?.dispose?.())`，停止 center、清除 epoch 标记并取消订阅。
  3. 环境透传同步补齐：`sidecar-manager.js` 的 `buildAgentCliRuntimeEnv` / `buildCliEnvFromResolved` 与 `server.js` 的 `buildWorkbuddyHarnessProcessEnv` 把 `SANDBOX_CENTER_IPC_ADDRESS`、`SANDBOX_CENTER_UID`、`CODEBUDDY_SANDBOX_CENTER_START_MODE` 一并透传给 CLI / harness / CLI sidecar。
  4. `scripts/p1-hotfix-deploy.sh` 备份并回收 `runtime/main/daemon-app-server-main.js` 属主；`tests/adapter/selftest_adapter_p1.sh` 增加装配/订阅/清理断言与缺锚点失败路径。
- **效果**：Web daemon 启动后（已登录）常驻一个 sandbox-center（`cli/vendor/sandbox/5.11.8/sandbox-center`，socket 为 `daemon pid` 的 epoch 地址）；登录/登出/切换账号时 `onStateChanged` 触发 sync 重启或停止；未登录时不启动，登录后自动拉起；daemon 退出时停 center 并清理 socket/epoch 标记。与桌面相比未传 `approvalServerFactory`（Web 无审批 UI）与 Windows `assignToAppLifetimeJob`；`resolveManagedDetectionEnabled` 未传，走 `settings.json` 的 `sensitiveProtection.enabled` 默认值。
- **验证**：补丁在运行时副本上通过且幂等、`node --check` 通过；隔离测试 `createSandboxCenterProcessService`（uid=当前用户字符串、临时 appHome/configDir）成功拉起 sandbox-center 并生成 socket，`dispose()` 后 socket 清理；`bash tests/adapter/selftest_adapter_p1.sh` 通过。线上生效需 root 执行 `bash scripts/p1-hotfix-deploy.sh` 重启应用后，在交互会话里跑一条 Bash 命令确认。

## 31. daemon 级共享 sandbox-center 改走 server.js 内置装配（2026-12-28）

- **现象与排查**：§30 部署 `37a0e10` 后（用户已执行 `p1-hotfix-deploy.sh`），`_wb/health` 正常、补丁标记齐全，但无 `sandbox-center` 进程与 socket，`adapter.log` 无 `SandboxCenter` 记录。源码中 `runtime/main/server.js` 本身已有 `assembleSandboxCenterHost()`，`bootstrapWorkbuddyAppServer` 仅在 `assembleSandboxCenter === true` 时调用它；而 daemon 调用链 `daemon-app-server-main.js → daemon-bootstrap.js（bootstrapDaemon 包装）→ server.js` 的包装层没有接收或透传该选项，所以 daemon 模式一直未启用该内置装配。
- **修复**：
  1. `scripts/patch_runtime_sandbox_center.py` 改为：在 `runtime/main/daemon-bootstrap.js` 的 `Z=await y.t({celljs:e,resolveHarnessRuntimeAssetPath:...})` 参数中增加 `assembleSandboxCenter`（值为 `process.env.WORKBUDDY_WEB_SHARED_CENTER` 与字符串 `1` 的严格比较结果）；保留 `sidecar-manager.js` / `server.js` 的环境白名单透传；清理 §30 写进 `daemon-app-server-main.js` 的 IIFE 与 dispose 改动，避免重复装配。补丁对运行时副本幂等。
  2. `fpk/patched/app/adapter/server.mjs` 的 daemon `childEnv` 增加 `WORKBUDDY_WEB_SHARED_CENTER: '1'`。
  3. `scripts/p1-hotfix-deploy.sh` 增加备份并回收 `runtime/main/daemon-bootstrap.js` 属主。
- **效果**：Web daemon 启动链经 `bootstrapDaemon` 传入 `assembleSandboxCenter:true` 后，`server.js` 内置的 `assembleSandboxCenterHost` 用 `authenticationManager.currentSessionSubject` 里的 `account.uid` 启动单例 center，并订阅该 subject 的后续变化；`ensureSandboxCenterEpochAddress` 把 `SANDBOX_CENTER_IPC_ADDRESS` 写入 daemon 环境，CLI 子进程沿用同一 socket。旧的自写 uid 订阅装配被移除。
- **验证**：运行时副本补丁首次清理旧注入并打上 bootstrap 锚点、二次幂等；四个被改 JS `node --check` 通过；`bash tests/adapter/selftest_adapter_p1.sh` 通过（新增内置装配断言与旧注入清理断言）。线上生效待 root 重新执行部署并在交互会话验证 Bash。
- **已知边界**：内置装配未订阅 `productManager` 配置变更（`settings.json` 自身变化仍由 service 的文件 watcher 触发 sync）；Web 模式未传 `approvalServerFactory`。

## 32. gateway 后端自愈：health 探测 + 自动重启后端（2027-01-01）

- **现象**：2027-01-01 08:48 起 WorkBuddy 页面不可用，但 28471 仍在监听、`/_wb/health` 返回 `ok:true`（mode=web, phase=ready）。`ps` 显示 daemon（2192669）与 adapter（28472）已消失，gateway（2192531）存活；会话日志在 08:48 报 `connect ECONNREFUSED ... workbuddy-pac-2192669-*.sock`。App Center 只检查 `service_port`（manifest `checkport=true`），不会发现后端已死，服务处于「静默不可用」。
- **修复**（`fpk/patched/app/gateway/server.mjs`）：
  1. `probeBackend()`：TCP 连接当前模式上游（web 为 `cfg.web`，desktop 为 `cfg.desktop`），超时 `WB_GATEWAY_PROBE_TIMEOUT_MS`（默认 1000ms）。
  2. `refreshBackendHealth(mode, reason)`：探测结果写入 `backendWatch`（up/down）；不可达时调用 `requestHeal()`。
  3. `requestHeal()`：与状态页按钮同一入口，`spawn(controlCmd, ['set-mode', mode])` 重启当前模式后端；`controlJob` 运行中、切换阶段（`mode-state.json` 的 switching）、无 `--control-cmd` 时不触发；失败退避 30s 起指数增长至 300s，探测成功后清零。
  4. 后台看门狗：`server.listen` 后每 `WB_GATEWAY_WATCHDOG_INTERVAL_MS`（默认 20000ms）执行一次 `watchdogTick()`（模式无效/切换阶段跳过）。
  5. `/_wb/health` 改为 async：新增 `backend` 字段（`up|down|unknown`）；后端不可达时 `ready=false`，但 HTTP 仍回 200（避免 App Center 判 APP_CRASH 清图标），每次健康探测同时触发一次自愈评估。
- **效果**：后端死亡后最迟约 20s 由 gateway 自动调用 `cmd/main set-mode <当前模式>` 重启 adapter/daemon（桌面模式为 KasmVNC/Electron）；`/_wb/health` 期间呈 `backend:"down", ready:false, ok:true`，恢复后 `backend:"up", ready:true`。
- **验证**：`node --check` 通过；`bash tests/gateway/selftest_gateway.sh` 通过（新增 §9：上游指向无人监听端口 → health 报 down/false 且 stub 收到 `set-mode web`；上游恢复后报 up/true 且不再触发自愈）。
- **部署**：需要 root 执行 `bash scripts/gateway-hotfix-deploy.sh`（备份并替换 `gateway/server.mjs`，`appcenter-cli stop/start workbuddy`）。**会重启应用并中断正在运行的会话/批处理**，应在 v5-B 批次等长任务结束后再执行。
- **边界**：自愈复用原有 `cmd/main` 生命周期；若 `cmd/main` 自身引导失败（预检/端口占用），看门狗会按退避重试并受 `controlJob` 保护；仅探测 TCP 可达，不验证 adapter 内部会话是否正常。
