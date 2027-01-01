# workbuddy-fnos-web

非官方 WorkBuddy 5.11.8 飞牛 fnOS 原生 Web 适配。把 WorkBuddy 官方 Linux 版里的守护进程直接跑在 NAS 上，用浏览器打开完整工作台——不需要 Xvfb / VNC / 桌面串流；登录态、MCP、技能、会话与自动化都落在 NAS 的应用数据目录里。

> 本项目为社区独立实现，与腾讯及其关联公司无关，也未获其赞助或认可，详见 [NOTICE](NOTICE)。

> 截至 2026-12-27，当前代码已实现纯 Web 与 Web + 桌面双模式（M0–M3 已实施并完成开发机隔离实测与真机部署；M4 加固及真实账号登录/OAuth 闭环仍待完成）：以下为规划 / 已实施文档：
> - [双模式改造方案（Web + 桌面）](docs/dual-mode-plan.md)（M0–M3 已实施，真机安装与双向切换见 §16，P1 设置页热修复见 §17；M4 尚未实施）
> - [通用数据迁移方案](docs/migration-plan.md)（通用迁移引擎与统一入口已按方案实施）

## 特点

- **纯 Node Web 适配**：adapter 用 HTTP + WebSocket 桥接守护进程的 stdio JSON-RPC，浏览器加载官方 renderer 与原创 `shim.js`，桌面专属能力平滑降级。
- **构建器模式**：仓库只含适配层、fnOS 应用包骨架与构建/部署/迁移脚本，**不含任何 WorkBuddy 运行时**。`scripts/build-fpk.sh` 在本地从你自行获取的官方 Linux `.deb` 现场解包、打补丁、打包出 `.fpk`（产物已在 `.gitignore` 中）。
- **fnOS 原生**：manifest 声明依赖应用中心的 `nodejs_v22`，服务端口 28471，数据布局 `/vol2/@app*`，与旧版桌面串流互不干扰。
- **可迁移、可回滚**：迁移脚本复制旧 profile 并校验，不复制体积极大的文件回滚快照；路径重写只触及白名单结构化字段（SQLite + JSON），不改对话正文；回滚脚本可退回旧桌面版。

## 工作原理

```
browser (官方 renderer + shim.js)
   │  WebSocket /_wb/ws?token=...&mode=transport|host
   ▼
adapter（adapter/server.mjs）── stdio JSON-RPC ──▶ runtime/main/daemon-app-server-entry.js --stdio
```

- adapter 负责静态资源、令牌鉴权、WebSocket 双向桥、外部 MCP OAuth 回调页、`desktopHost:*` RPC 转发、at-rest 凭据引导回放、无操作应答本地桌面 RPC，以及写 `<数据目录>/logs/adapter.log`。
- MCP 的 OAuth `redirect_uri` 必须是用户浏览器可达的 http(s) 地址（如 `http://<NAS_IP>:28471/_wb/`，不能是 deep link）。fnOS 只注入 `TRIM_*` 变量，因此基址默认在 `fpk/base/cmd/main` 的 `WB_OAUTH_REDIRECT_BASE` 一行设置（打包前改这一行，或确保运行环境能传入该变量）；adapter 再以 `WORKBUDDY_MCP_OAUTH_REDIRECT_BASE` 传给守护进程（由 `scripts/patch_runtime_server.py` 注入的开关）。
- 服务启动后会拉起仅监听 `127.0.0.1` 的无头 Chromium（CDP 端口 `WB_BROWSER_CDP_PORT`，默认 9222），供任务监控、`workbuddy-desktop` 等 CDP 客户端继续使用。

## 目录结构

```
fpk/base/                  fnOS 应用包骨架：manifest、cmd/（生命周期与安装回调）、wizard/（安装向导）、config/、ui/
fpk/patched/app/adapter/   适配层源码：server.mjs、daemon-entry.cjs、shim.js
scripts/                   构建、部署、迁移、路径重写、回滚、演练脚本、M0 桌面 PoC 启动器（poc-desktop-m0.sh）、P1 热修复（p1-hotfix-deploy.sh、patch_runtime_outbound.py、patch_runtime_sandbox_center.py、patch_runtime_renderer.py）、gateway 入口跳转热修复（gateway-hotfix-deploy.sh）
tests/callback-bridge/     MCP OAuth 回调桥与 WebSocket RPC 的自测/探针脚本
tests/adapter/             adapter P1 热修复静态/补丁自测
tests/gateway/            gateway 路由/状态页/切换控制（mock 上游与 stub main）自测
tests/migration/          迁移引擎自测夹具
```

## 依赖

- fnOS（脚本默认 `/vol2/@appcenter|@appdata|@apphome|@appconf|@appmeta|@apptemp` 布局与 `/var/apps/<app>` 软链）。
- Node.js v22（应用中心 `nodejs_v22`，由 manifest 的 `install_dep_apps` 声明）。
- 构建端：`bash`、`ar`、`tar`（支持 xz）、`python3`、`sha256sum`、`fnpack`。

## 构建 .fpk

构建需要两部分本地输入：与 `fpk/base/manifest` 中 `version` 一致的官方 WorkBuddy Linux x64 `.deb`（当前为 5.11.8），以及 KasmVNC 1.5.2 的 `kasmvncserver_debian_bookworm_1.5.2_amd64.deb`（`deps.lock.json` 固定其 URL 与 sha256；本机缓存没有时脚本会下载并校验）。

1. 自行获取官方 WorkBuddy `.deb`（仓库不分发；本地开发也可用 `--electron-root` 指向已解包的 WorkBuddy 目录，但这不是官方 deb 路径）。
2. 在仓库根目录执行（默认产出**双模式** fpk：Web + Electron/KasmVNC 桌面）：

   ```bash
   bash scripts/build-fpk.sh --deb /path/to/WorkBuddy-linux-x64-deb-5.11.8.<build>.deb
   ```

   - 只构建纯 Web 包：加 `--no-desktop`（不下载/不打包 KasmVNC 与 Electron，默认输出 `dist/workbuddy-<版本>-x86-webonly.fpk`）。
   - KasmVNC deb：默认按 `deps.lock.json` 下载并校验；离线可加 `--kasm-deb /path/to/kasmvncserver_debian_bookworm_1.5.2_amd64.deb`（仍会校验 sha256）；镜像可用 `--kasm-url` 或 `KASM_URL`，`--kasm-sha256` 可在测试/自定义场景覆盖；`WB_CACHE_DIR` 改缓存目录（默认 `~/.cache/workbuddy-fnos-web`），`WB_CACHE_BUST=1` 强制重下。
   - CI / 非交互：同时设置 `DEB_URL` 与 `DEB_SHA256`（成对，缺一即报错；拒绝未校验下载），不传 `--deb` 即可；校验失败会中止。
   - 本地开发替代：`--electron-root <已解包的 WorkBuddy 目录>`（需含 `workbuddy` 与 `resources/{app.asar,app.asar.unpacked}`）+ `--icon64` / `--icon256`。
   - 其他：`--work <dir>`、`--out <file>`、`--fnpack <bin>`、`--keep`、`-h`。

   脚本流程：解包 WorkBuddy → 解 `app.asar` 到 `app/runtime` 并合并 `app.asar.unpacked`、重建 8 条相对软链、给 `runtime/main/server.js` 打 OAuth 回调基址补丁；双模式再解包 KasmVNC 1.5.2 到 `app/vendor/kasmvnc`、把 Electron 树放进 `app/electron`（去掉与 runtime 重复的 `resources/app.asar`、`resources/app.asar.unpacked`，保留 `resources/runtime` 与许可文件）；最后 `fnpack build --nosign`，打印产物大小、`sha256` 与 manifest checksum。

   双模式 fpk 实测（2026-12-26，`--electron-root /opt/WorkBuddy` + 锁定 KasmVNC，`--keep` 检查）：**606,067,874 字节（约 578MiB）**，sha256 `3424205861c868141bba389714fd86de95c5a8d09a85b834cf3381515cf03412`，耗时约 1 分 49 秒；包内 `app.tgz` 25,221 项，组件 apparent size 为 runtime 754M + electron 818M + kasmvnc 8.5M，已确认 `app/electron/resources` 下无重复的 `app.asar` / `app.asar.unpacked`。详见 [docs/dual-mode-plan.md §15](docs/dual-mode-plan.md#15-m3-构建与许可实测记录2026-12-26)。

> 构建产物属于本地衍生文件，不随仓库分发；其中 WorkBuddy 运行时的许可与使用条款以官方安装包为准。

## 安装

两条路径二选一：

**应用中心安装**：上传 `.fpk` 安装（未签名包在部分环境会被拒绝或要求签名）。

**布局部署脚本**（应用中心不可用或拒绝未签名包时，需要 root）：

```bash
sudo bash scripts/deploy-workbuddy-fpk-layout.sh --token '<32 位随机串>' \
  --fpk /path/to/workbuddy-5.11.8-x86.fpk [--start] [--dry-run]
```

脚本会创建 `workbuddy` 用户/组、`/vol2/@app*` 目录与 `/var/apps/workbuddy/*` 软链、解包 fpk、以与 fnOS 相同环境运行 `cmd/install_callback`（建数据目录、校验载荷、写 `etc/token` 权限 600），默认**不启动**（`cmd/main` 有空库保护，需先迁移数据）。拒绝覆盖已有安装；发现旧版自启/cron 残留时默认中止（`--allow-autostart` 放行）。

- 访问令牌：`^[A-Za-z0-9_-]{8,64}$`，建议 32 位随机串，例如 `LC_ALL=C tr -dc 'A-Za-z0-9_-' </dev/urandom | head -c 32; echo`。
- 可选校验：设置 `WB_FPK_SHA256`、`WB_FPK_MANIFEST_CHECKSUM` 后脚本会强制比对。

## 迁移旧版数据

统一入口 `scripts/migrate-workbuddy-data.sh` 是 `scripts/migrate-workbuddy-engine.py` 的薄包装（旧 root/rsync/软链脚本保留为 `scripts/migrate-workbuddy-data-legacy.sh`，仅供旧回滚参考）。**默认只读预检，不改任何数据**；写操作必须显式 `--apply --yes`：

```bash
# 默认 --preflight 只读；可先 --dry-run 看将复制/改写/排除的清单
sudo bash scripts/migrate-workbuddy-data.sh --preflight
sudo bash scripts/migrate-workbuddy-data.sh --dry-run
# 确认预检通过且维护窗口内旧服务已停后
sudo bash scripts/migrate-workbuddy-data.sh --apply --yes
# 迁移校验 / 断点续跑 / 恢复（恢复会先校验迁移后是否被新写入）
bash scripts/migrate-workbuddy-data.sh --verify-only
bash scripts/migrate-workbuddy-data.sh --resume
bash scripts/migrate-workbuddy-data.sh --rollback --dry-run
bash scripts/migrate-workbuddy-data.sh --rollback --force-discard-writes
```

- 自动探测旧 home（`--source-home` / `WB_LEGACY_HOME` / 当前用户 / 候选扫描）与目标数据目录（`--target-data` / `WB_DATA_DIR` / fnOS 包环境）；不对 `/home/user` 或 `/vol2/...` 做硬编码依赖。多候选或权限、空间门禁不通过时默认失败并说明，不擅自降级。
- **默认排除整个 `~/.workbuddy/workspace/sessions/` 子树**（方案 C，2026-12-24 已确认；历史文件回滚快照，小文件 140 万级、64K 簇下元数据可膨胀到约 84GiB）；数据库里的 `sessions` 表仍迁移并改写路径。需要快照时加 `--include-workspace-sessions`（必须过空间门禁）。
- 选项：`--source auto|deb|web-fpk|docker`、`--include-workspace-sessions`、`--include-extras`、`--exclude-extra PATH`、`--at-rest FILE | --allow-missing-at-rest`、`--copy-external PATH`、`--map OLD=NEW`、`--authorize-external PATH`、`--rewrite-prompts`（默认不改提示词；用了会生成 prompt-diff 并需确认）、`--allow-running-automation`、`--stop-legacy`、`--disable-autostart | --allow-autostart`、`--merge-existing`、`--force-discard-writes`、`--force-forget-source`。
- 旧参数 `--skip-stop-old` / `--skip-symlink` / `--skip-restored-auth` 仅按 no-op 兼容：新引擎默认不停旧服务、不建软链、不就地授权旧恢复目录。
- 显式 chown 到服务用户（默认 `workbuddy:workbuddy`，`--service-user` 覆盖）、凭据目录 700 / 文件 600；凭据、DB 一致性快照、备份、状态文件与报告放在 `<数据目录>/migration/`。v2 引擎不创建旧版 4 条过渡软链。外部路径不在旧 home 内时先按 `--copy-external` 复制或 `--map` 映射，未处理的外部引用默认阻断（不批量授权上级目录）。
- at-rest 引导材料：优先 `--at-rest <file>`，其次 `<日志目录>/secrets/at-rest-logger.json`；都缺时预检失败，显式 `--allow-missing-at-rest` 才通过并记警告。
- 迁移状态机持久化到 `<数据目录>/migration/state.json`，支持 `--resume`、`--verify-only`、`--rollback`；回报 `migration/report.json`、`migration/rollback-report.json`。

## 启动与访问

```bash
sudo bash /var/apps/workbuddy/cmd/main start
curl -s http://127.0.0.1:28471/_wb/health
```

浏览器打开 `http://<NAS_IP>:28471/<令牌>/`（安装后飞牛桌面图标会自动携带令牌）。

`/_wb/health` 的 `backend` 字段是当前模式上游（Web 适配器 28472 / 桌面 KasmVNC 16080）的实时探测结果（`up|down|unknown`）。gateway 每 20 秒探测一次上游；不可达时自动调用 `cmd/main set-mode <当前模式>` 重启后端（带 30s→300s 退避，恢复后清零），期间 `ready=false` 但 HTTP 仍回 200（避免 App Center 判 APP_CRASH 清图标）。

双模式（Web + 桌面）在同一端口由常驻 gateway 分发：Web 模式访问 `http://<NAS_IP>:28471/<令牌>/`；桌面模式访问 `http://<NAS_IP>:28471/<令牌>/desktop/`。非当前模式的入口会自动 302 到当前模式入口：Web 模式访问 `/desktop/` → `/<令牌>/`，桌面模式访问 `/<令牌>/` 等 Web 路径 → `/<令牌>/desktop/`（fnOS 应用中心的「WorkBuddy」与「WorkBuddy 桌面」两个图标都可能只带根路径，桌面模式下点任一图标都会进入桌面入口）。

```bash
# 查看模式、切换阶段、gateway 与各后端健康状态
sudo bash /var/apps/workbuddy/cmd/main mode-status
# 热切换（服务运行时：停旧后端 → 起新后端 → 预检/回滚；服务停止时：保存下次启动模式）
sudo bash /var/apps/workbuddy/cmd/main set-mode desktop   # 或 web
curl -s http://127.0.0.1:28471/_wb/health
```

> 若当前 shell 继承了其他 DSH/应用注入的 `TRIM_*` 变量，`cmd/main` 会指向错误的应用路径；先执行 `env -u TRIM_PKGVAR -u TRIM_APPDEST -u TRIM_PKGHOME -u TRIM_USERNAME -u TRIM_GROUPNAME -u TRIM_SERVICE_PORT bash ...`。

`cmd/main` 子命令：`start | stop | restart | status | status-all | mode-status | set-mode <web|desktop> | browser-start | browser-stop | browser-status`。

## 路径重写与收尾

新服务验收通过并稳定运行 48–72 小时后执行收尾（自动先备份再改写）：

```bash
sudo bash scripts/finalize-workbuddy-paths.sh                 # 备份 + 重写 + 校验 + 重启，保留过渡软链
sudo bash scripts/finalize-workbuddy-paths.sh --remove-symlinks # 同上，并在最后移除 4 条过渡软链
sudo bash scripts/finalize-workbuddy-paths.sh --remove-symlinks-only # 只移除软链（已确认服务正常）
```

重写范围（`scripts/rewrite-workbuddy-paths.py`）：

- SQLite `workbuddy.db`：`sessions.cwd`、`workspaces.path`、`automations.cwds`、`spaces.primary_folder_path` / `spaces.create_folder_path`、`space_folders.path`、`automation_runs.source_cwd` 与 `automation_runs.runs_json` 中嵌套的 `cwd`。
- 白名单键名的 `*.json` 文件（`cwd`、`path`、`workdir`、`workspacePath`、`projectPath`、`folderPath`、`sourceCwd`、`cwds`、`paths` 等）、无 `.json` 后缀的 `.skill-list-cache` 缓存，以及插件注册表 `plugins/known_marketplaces.json`、`plugins/installed_plugins.json`。
- 绝不触碰：对话正文、提示词、日志、`*.jsonl` 转录、文件历史；非白名单键下的裸字符串保持原样。

独立用法：

```bash
python3 scripts/rewrite-workbuddy-paths.py --root /vol2/@appdata/workbuddy --dry-run --list-files
python3 scripts/rewrite-workbuddy-paths.py --root /vol2/@appdata/workbuddy --apply --changed-list /path/changed.txt
python3 scripts/rewrite-workbuddy-paths.py --root /vol2/@appdata/workbuddy --check
python3 scripts/rewrite-workbuddy-paths.py --selftest
```

`--check` 残留或内容校验失败时退出码为 2。正式改写前建议先演练一遍：

```bash
bash scripts/rehearse-rewrite-db.sh [scratch-dir]
```

演练只以只读快照读取真实库，在临时副本上完整跑一遍重写与校验，不改动线上数据。

## 回滚

```bash
# v2 通用迁移引擎回滚（按 <数据目录>/migration/state.json；默认拒绝丢弃迁移后的新写入）
WB_DATA_DIR=/var/apps/workbuddy/var sudo bash scripts/rollback-workbuddy.sh --migration --dry-run
WB_DATA_DIR=/var/apps/workbuddy/var sudo bash scripts/rollback-workbuddy.sh --migration --force-discard-writes
# 旧桌面流式版回滚（旧 root/软链流程仍保留）
sudo bash scripts/rollback-workbuddy.sh [--dry-run] [--no-start]
sudo bash scripts/rollback-workbuddy.sh --restore-rewrite-backup <备份目录> [--dry-run]  # 保留新应用，只恢复重写前的 DB/JSON
```

`--migration` 委托 `migrate-workbuddy-engine.py --rollback`：停新服务（dry-run 不停）、移除迁移新建树并还原迁移前备份/自启动备份、恢复 at_rest、清理迁移新建空目录；若迁移后目标有写入/删除，默认拒绝，须先备份并显式 `--force-discard-writes`。旧模式回滚会停掉新服务、移除 4 条过渡软链、把 `.pre-migration` 目录还原回去、撤销对已还原数据根的就地授权（chown / ACL / 原 chmod 模式），再按需启动旧版。

## 常用环境变量

| 变量 | 作用 |
| --- | --- |
| `WB_OAUTH_REDIRECT_BASE` | MCP OAuth 回调基址，形如 `http://<NAS_IP>:28471/_wb` |
| `WB_BROWSER_BIN` / `WB_BROWSER_CDP_PORT` | 无头 Chromium 路径 / CDP 端口（默认 `/usr/bin/chromium`、9222） |
| `WB_FORCE_CHOWN` | `1` 时启动时递归 `chown` 整个数据目录（默认只修正顶层） |
| `WB_ALLOW_EMPTY_DB` | 允许空数据库启动（仅调试用） |
| `WB_AT_REST_LOGGER` | at-rest 引导材料路径（默认 `<数据目录>/etc/at-rest-logger.json`） |
| `WB_DATA_DIR` / `WB_RES_ROOT` / `WB_BACKUP_DIR` | 数据目录 / runtime 目录 / 路径重写备份目录 |
| `WB_LEGACY_HOME` / `WB_LEGACY_USER` | 旧桌面版用户主目录与用户名 |
| `WB_MIGRATION_LOG_DIR` / `WB_ROLLBACK_LOG_DIR` / `WB_DEPLOY_LOG_DIR` | 迁移 / 回滚 / 部署日志目录 |
| `WB_FPK` / `WB_FPK_SHA256` / `WB_FPK_MANIFEST_CHECKSUM` | 部署脚本的默认包路径与可选完整性校验 |
| `WB_TEST_BASE` / `WB_TEST_HOST` | 测试脚本的临时根目录 / 目标主机 |

## 测试

`tests/callback-bridge/` 下的脚本针对 MCP OAuth 回调桥与 WebSocket RPC，均需在 `$WB_TEST_BASE`（默认 `/tmp/wb-callback-bridge`）下准备 `repo/app/adapter/`（来自 `fpk/patched/app/adapter/`）与解包后的 `repo/app/runtime/`，并另备 mock OAuth 服务与假会话（见各脚本头部说明），在隔离的临时 profile 中运行，不会触碰线上数据：

| 脚本 | 用途 |
| --- | --- |
| `selftest_callback.py` | 端到端自测：回环 OAuth 回调、DCR、PKCE、授权与凭据回放 |
| `selftest_callback_tailscale.py` | 同上，但 OAuth 基址为 `http://<WB_TEST_HOST>:28473/_wb` 的远端可达变体 |
| `mock_oauth_mcp.py` | 标准库实现的 mock OAuth 2.1 + MCP 服务 |
| `make_fake_session.mjs` | 生成假会话与自包含 at-rest 引导材料 |
| `ws_rpc.mjs` / `ws_rpc_tailscale.mjs` / `ws_probe.mjs` | 经 `/_wb/ws` 调用守护进程 RPC 的命令行客户端与探针 |
| `pilot_mcp.py` / `dryrun_env.py` / `external_probe*.py` | MCP 列表、OAuth 基址日志查看与外部 OAuth 元数据/DCR 探测 |

迁移引擎自测（临时夹具，不触碰线上数据；见 `tests/migration/`）：

```bash
bash tests/migration/selftest_migration.sh
```

gateway 自测（隔离临时目录 + mock 上游 + stub `cmd/main`，不需要 WorkBuddy runtime 或真实桌面依赖，不触碰线上数据）：

```bash
bash tests/gateway/selftest_gateway.sh
```

覆盖：健康/鉴权、`/token/` 与 `/token/desktop/` 路由、非当前模式入口 302 自动跳转、桌面 `#path` 注入与 302/子路径、WebSocket 101、模式切换中/模式文件损坏的 503、状态页 CSRF 与同源校验、`--control-cmd` 调 `set-mode` 成功/失败（exit code 与输出）、无 control-cmd 时的面板降级提示。

adapter P1 热修复自测（语法、LOCAL_REQUESTS 默认应答、`wb-cover://` 还原桥、`patch_runtime_outbound.py`、`patch_runtime_sandbox_center.py` 与 `patch_runtime_renderer.py` 的补丁/幂等/错误路径，不需要 runtime 或线上环境）：

```bash
bash tests/adapter/selftest_adapter_p1.sh
```

构建脚本自测（用 dpkg-deb 造 WorkBuddy/KasmVNC 最小 fixture + stub `fnpack`，不依赖官方 deb、不联网、不触碰线上数据；覆盖双模式组件布局、去重、补丁与许可文件、`--no-desktop`、`--electron-root`、缺 deb/校验失败错误路径）：

```bash
bash tests/build/selftest_build.sh
```

M0 桌面 PoC（开发验证，不是生产入口；用官方 Electron 树 + 补丁后的 runtime + KasmVNC 1.5.2 + openbox/fcitx5，全部运行在独立的 `--data-dir` 下）：

```bash
scripts/poc-desktop-m0.sh up --data-dir /tmp/workbuddy-m0-data \
  --runtime /tmp/workbuddy-m0/runtime --kasm-root /tmp/kasm152-extract
scripts/poc-desktop-m0.sh status --data-dir /tmp/workbuddy-m0-data
scripts/poc-desktop-m0.sh stop --data-dir /tmp/workbuddy-m0-data
```

M1 双模式状态机的开发机实测记录（连续切换无残留、陌生端口占用、模式文件损坏、切换中 SIGTERM、桌面失败回 Web、崩溃后自恢复、空库保护、旧进程不被误杀、Web 路由/健康/WS/OAuth 回调 smoke）见 [双模式改造方案 §12](docs/dual-mode-plan.md#12-m1-实施与实测记录2026-12-26)；M2 双入口与状态页/切换按钮见 §13；M0 收尾（依赖预检、冷启动/切换耗时、内存/CPU、组件体积）见 §14；M3 双模式打包与许可见 §15。

桌面双模式依赖预检（只读，可在 fnOS 包用户下运行；退出码 1 表示存在必需项缺失）：

```bash
bash scripts/preflight-desktop-deps.sh \
  --kasm-root /path/to/kasm152-extract \
  --electron-root /path/to/WorkBuddy \
  --runtime /path/to/patched/runtime
```

不传参数时按 `cmd/main` 的默认候选路径查找（`$TRIM_APPDEST/vendor/kasmvnc`、`$TRIM_APPDEST/electron`、`$TRIM_APPDEST/runtime`、`/var/apps/nodejs_v22/target/bin/node` 等）。

## 已知限制与升级

- 当前适配 **5.11.8**；升级时替换官方 deb、更新 `fpk/base/manifest` 的 `version`，并核对 `fpk/base/cmd/install_callback` 里的运行时/可执行文件清单与 `scripts/build-fpk.sh` 的校验路径。
- 运行时补丁按唯一锚点匹配：若新版本改动导致锚点不唯一或缺失，`patch_runtime_server.py` / `patch_runtime_outbound.py` / `patch_runtime_sandbox_center.py` / `patch_runtime_renderer.py` 会显式失败退出（退出码 2），不会静默产出半成品。
- 部署脚本的 `/vol2/@app*` 路径与 `/var/apps/<app>` 布局仍为默认假设；迁移引擎已支持自动探测旧 home/目标及 `WB_*` 环境变量/参数覆盖。
- 仅支持 x86_64 且没有 Xvfb 回退路径；跨公网访问建议放在 TLS 反向代理或 VPN 之后，并把 `WB_OAUTH_REDIRECT_BASE` 设为浏览器可达地址。
- 桌面双模式（Electron + KasmVNC）的 M1 生命周期与 gateway 子路径、M2 的 `ui/config` 双入口与状态页/切换按钮、M3 的双模式打包/依赖锁定/许可/CI 已实现并在开发机隔离环境验证；真机 fnOS 已完成 App Center 安装、数据迁移与 Web ↔ 桌面双向热切换实测（见 `docs/dual-mode-plan.md` §16）；P1 设置页热修复（`LOCAL_REQUESTS` 桌面默认应答、`wb-cover://` 还原、agent-harness 出站节点上限）见 §17；fnOS 应用中心真机确认出现「WorkBuddy」「WorkBuddy 桌面」两个图标且两者均指向根入口，gateway 已按当前模式自动 302 跳转（见 §21）；GPU 降级与长期运行加固（M4）尚未实施。
- Web 模式「发现」页的两个知识库连接器：乐享知识库授权页在 Web 适配层改用 `<iframe>`（桌面 Electron 保持 `<webview>`，见 §22）；ima 在普通浏览器（非 WorkBuddy UA）只能使用 ima 自身登录（点击面板「立即登录」扫码），无法由 WorkBuddy 账号免登。
- M0 收尾已完成依赖预检与冷启动/切换耗时、稳态内存/CPU、组件体积实测（见 §14），M3 已完成双模式 fpk 体积实测（见 §15）；真实账号登录与 VNC 内 OAuth 回调闭环、Web/桌面共享登录态全链路仍未完成（需真实账号交互）；套餐与积分入口当前为提示新标签打开官方页面的降级方案；当前 Web/桌面自动化回归覆盖路由、健康、WS、OAuth 回调、入口与状态页，真实登录与界面内上传未在自动化冒烟中执行。

## 安全说明

- 仓库不包含任何用户数据、凭据、日志或官方运行时；请勿把本地构建产物、个人路径或日志提交回来。
- 令牌文件 `etc/token` 与 at-rest 引导材料 `etc/at-rest-logger.json` 属主为包用户、权限 600；请妥善保管。
- 迁移与回滚脚本会改动系统用户、目录属主与 ACL，请先读 `--dry-run` 输出并备份数据目录。

## 许可

本项目原创代码以 MIT 许可发布，见 [LICENSE](LICENSE)。WorkBuddy、腾讯等名称与标识归其各自权利人所有，其运行时部分的使用以官方安装包为准，见 [NOTICE](NOTICE)。随构建产物打包的第三方组件（KasmVNC GPL-2.0-or-later、Electron/Chromium、WorkBuddy 运行时、可选系统依赖）见 [THIRD_PARTY.md](THIRD_PARTY.md) 与 [COPYRIGHT.md](COPYRIGHT.md)。
