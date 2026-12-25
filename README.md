# workbuddy-fnos-web

非官方 WorkBuddy 5.11.8 飞牛 fnOS 原生 Web 适配。把 WorkBuddy 官方 Linux 版里的守护进程直接跑在 NAS 上，用浏览器打开完整工作台——不需要 Xvfb / VNC / 桌面串流；登录态、MCP、技能、会话与自动化都落在 NAS 的应用数据目录里。

> 本项目为社区独立实现，与腾讯及其关联公司无关，也未获其赞助或认可，详见 [NOTICE](NOTICE)。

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
scripts/                   构建、部署、迁移、路径重写、回滚、演练脚本
tests/callback-bridge/     MCP OAuth 回调桥与 WebSocket RPC 的自测/探针脚本
```

## 依赖

- fnOS（脚本默认 `/vol2/@appcenter|@appdata|@apphome|@appconf|@appmeta|@apptemp` 布局与 `/var/apps/<app>` 软链）。
- Node.js v22（应用中心 `nodejs_v22`，由 manifest 的 `install_dep_apps` 声明）。
- 构建端：`bash`、`ar`、`tar`（支持 xz）、`python3`、`sha256sum`、`fnpack`。

## 构建 .fpk

1. 自行获取与 `fpk/base/manifest` 中 `version` 一致的官方 WorkBuddy Linux x64 `.deb`（当前为 5.11.8）。
2. 在仓库根目录执行：

   ```bash
   bash scripts/build-fpk.sh --deb /path/to/WorkBuddy-linux-x64-deb-5.11.8.<build>.deb
   ```

   常用选项：`--work <dir>` 构建工作目录、`--out <file>` 输出路径、`--fnpack <bin>`、`--keep` 保留中间产物、`-h`。
   脚本会解包 deb → 解 `app.asar` 到 runtime 并合并 `app.asar.unpacked` → 重建 8 条相对软链 → 给 `runtime/main/server.js` 打 OAuth 回调基址补丁 → 组装骨架 → `fnpack build --nosign`，最后打印产物大小、`sha256` 与 manifest checksum（可直接用于部署前校验）。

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

在新应用已安装且停止、旧 WorkBuddy 已停止、没有自动化在运行的维护窗口内执行：

```bash
sudo bash scripts/migrate-workbuddy-data.sh [选项]
```

- 目标数据目录默认 `/vol2/@appdata/workbuddy`（`WB_DATA_DIR` 覆盖）；源为主目录下的 `.workbuddy` 等旧 profile（`WB_LEGACY_HOME` 覆盖，默认 `/home/user`）。
- 选项：`--skip-stop-old`、`--skip-symlink`、`--skip-restored-auth`、`--allow-running-automation`、`--allow-autostart`、`--at-rest <file>`（at-rest 引导材料，默认日志目录下 `secrets/at-rest-logger.json`）。
- 不会复制 `~/.workbuddy/workspace/sessions/`（历史文件回滚快照，小文件极多且体积大），旧快照留在原盘；其余目录成对同步并校验。
- 对已还原数据根做就地授权（`chown` + 上级目录遍历 ACL `u:workbuddy:--x`，失败则回退 `chmod` 并记录原模式），供仍含旧绝对路径的会话/工作区继续访问。
- 把 at-rest 引导材料放到 `<数据目录>/etc/at-rest-logger.json`（600），否则旧的 `$wbEncrypted` 凭据字段无法解密。
- 默认把 4 个旧路径切换为指向新数据目录的过渡软链（`.workbuddy`、`WorkBuddy`、`.codebuddy`、`.config/WorkBuddy`）。

## 启动与访问

```bash
sudo bash /var/apps/workbuddy/cmd/main start
curl -s http://127.0.0.1:28471/_wb/health
```

浏览器打开 `http://<NAS_IP>:28471/<令牌>/`（安装后飞牛桌面图标会自动携带令牌）。

`cmd/main` 子命令：`start | stop | restart | status | status-all | browser-start | browser-stop | browser-status`。

## 路径重写与收尾

新服务验收通过并稳定运行 48–72 小时后执行收尾（自动先备份再改写）：

```bash
sudo bash scripts/finalize-workbuddy-paths.sh                 # 备份 + 重写 + 校验 + 重启，保留过渡软链
sudo bash scripts/finalize-workbuddy-paths.sh --remove-symlinks # 同上，并在最后移除 4 条过渡软链
sudo bash scripts/finalize-workbuddy-paths.sh --remove-symlinks-only # 只移除软链（已确认服务正常）
```

重写范围（`scripts/rewrite-workbuddy-paths.py`）：

- SQLite `workbuddy.db`：`sessions.cwd`、`workspaces.path`、`automations.cwds`、`spaces.primary_folder_path` / `spaces.create_folder_path`、`space_folders.path`、`automation_runs.source_cwd` 与 `automation_runs.runs_json` 中嵌套的 `cwd`。
- 白名单键名的 `*.json` 文件（`cwd`、`path`、`workdir`、`workspacePath`、`projectPath`、`folderPath`、`sourceCwd`、`cwds`、`paths` 等）以及插件注册表 `plugins/known_marketplaces.json`、`plugins/installed_plugins.json`。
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
sudo bash scripts/rollback-workbuddy.sh [--dry-run] [--no-start]                 # 退回旧桌面版
sudo bash scripts/rollback-workbuddy.sh --restore-rewrite-backup <备份目录> [--dry-run]  # 保留新应用，只恢复重写前的 DB/JSON
```

回滚会停掉新服务、移除 4 条过渡软链、把 `.pre-migration` 目录还原回去、撤销对已还原数据根的就地授权（chown / ACL / 原 chmod 模式），再按需启动旧版。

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
| `pilot_mcp.py` / `dryrun_env.py` / `external_probe*.py` | MCP 列表、OAuth 基址日志查看与外部 OAuth 元数据/DC R 探测 |

## 已知限制与升级

- 当前适配 **5.11.8**；升级时替换官方 deb、更新 `fpk/base/manifest` 的 `version`，并核对 `fpk/base/cmd/install_callback` 里的运行时/可执行文件清单与 `scripts/build-fpk.sh` 的校验路径。
- 运行时补丁按函数名唯一匹配：若新版本改动导致锚点不唯一或缺失，`patch_runtime_server.py` 会显式失败退出（退出码 2），不会静默产出半成品。
- 部署脚本的 `/vol2/@app*` 路径与 `/var/apps/<app>` 布局为硬编码；迁移/重写脚本另有 `WB_*` 环境变量可覆盖数据目录与旧家目录。
- 仅支持 x86_64 且没有 Xvfb 回退路径；跨公网访问建议放在 TLS 反向代理或 VPN 之后，并把 `WB_OAUTH_REDIRECT_BASE` 设为浏览器可达地址。

## 安全说明

- 仓库不包含任何用户数据、凭据、日志或官方运行时；请勿把本地构建产物、个人路径或日志提交回来。
- 令牌文件 `etc/token` 与 at-rest 引导材料 `etc/at-rest-logger.json` 属主为包用户、权限 600；请妥善保管。
- 迁移与回滚脚本会改动系统用户、目录属主与 ACL，请先读 `--dry-run` 输出并备份数据目录。

## 许可

本项目原创代码以 MIT 许可发布，见 [LICENSE](LICENSE)。WorkBuddy、腾讯等名称与标识归其各自权利人所有，其运行时部分的使用以官方安装包为准，见 [NOTICE](NOTICE)。
