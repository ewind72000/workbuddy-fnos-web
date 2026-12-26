# WorkBuddy 旧版数据迁移方案（通用版）

> 状态：**已实施（迁移引擎 P0）** — 2026-12-26 复核修订后，`scripts/migrate-workbuddy-engine.py` 与 `scripts/migrate-workbuddy-data.sh` 已按本稿更新，`rollback-workbuddy.sh --migration` 已接入；双模式改造仍为规划。
> 关联：[双模式改造方案](dual-mode-plan.md)。
> 适用范围：fnOS 旧官方 WorkBuddy deb / 现有 Web fpk 数据；P1 扩展 workbuddy-docker volume 适配器。

## 0. 已确认的迁移范围（先看这里）

### 0.1 默认决策（2026-12-24 方案 C，2026-12-26 复核确认）

- **默认不迁** `~/.workbuddy/workspace/sessions/` 整棵子树。它主要是会话文件回滚快照（`modify_backup`、`.modify_backup_meta`、`backup_settings.json` 等）。
- 原因：小文件极多；在某台机器上 8.0G 逻辑大小、约 143 万文件，放到 64K 簇/大块文件系统上元数据估算可达约 84GiB。具体机器必须由预检按文件数、块大小和剩余空间现场计算，本稿不假定所有文件系统都一样。
- **不排除数据库 `sessions` 表**；数据库里的会话/历史/项目/工作区记录仍迁移，路径字段仍改写。`workspace/sessions` 只是磁盘上的历史快照子树。
- 默认仍迁移：`~/.workbuddy` 其余内容、`workspace` 其余文件、`~/WorkBuddy` 工作区目录、`.codebuddy`、`.config/WorkBuddy`、`CodeBuddyExtension`。
- 如果还想排除 `workspace` 内其他子目录或 `~/WorkBuddy`，必须用 `--exclude-extra PATH` 显式指定并在预检中确认；默认不擅自扩大排除范围。
- 之前方案里写的「取消排除、8G 会话数据完整迁移」**作废**，由本节替代。需要带快照的用户可显式加 `--include-workspace-sessions`（必须通过空间预检）。

### 0.2 迁移总览

| 旧路径（相对旧用户 home） | 内容 | 目标位置 |
|---|---|---|
| `~/.workbuddy/`（默认排除 `workspace/sessions/`） | `workbuddy.db`、WAL、`projects`、`traces`、`logs`、`plugins`、`skills`、`connectors`、`blobs`、`artifact-index`、`workspace` 其余内容、`settings.json`、`credentials`、`keyblob`、`device-id`、`app/` 等 | `$DATA/.workbuddy/`（保持内部相对结构） |
| `~/WorkBuddy/` | 旧默认工作区/历史目录 | `$DATA/workspace/WorkBuddy/` |
| `~/.codebuddy/` | CLI/CodeBuddy 状态 | `$DATA/home/.codebuddy/` |
| `~/.config/WorkBuddy/` | XDG 配置 | `$DATA/home/.config/WorkBuddy/` |
| `~/.local/share/CodeBuddyExtension/` | 登录信息、at-rest 状态 | `$DATA/home/.local/share/CodeBuddyExtension/` |

非官方附加数据（旧 `~/workbuddy` 启动脚本、`~/.workbuddy-key-fallback`、临时备份等）默认**不迁移**，只在 manifest 列出；`--include-extras` 才归档。数据目录 `$DATA` 由用户/调用方指定或自动探测，不在脚本中写死 `/vol2/...`、`/home/user` 或用户名。

## 1. 通用 CLI 设计

建议统一入口仍为 `scripts/migrate-workbuddy-data.sh`，改为明确阶段模式；**默认不修改数据**：

```text
migrate-workbuddy-data.sh --preflight | --dry-run | --apply | --verify-only | --resume | --rollback
  [--source auto|deb|web-fpk|docker]
  [--source-home PATH] [--target-data DIR] [--service-user USER:GROUP]
  [--include-workspace-sessions] [--include-extras]
  [--exclude-extra PATH]... [--at-rest FILE | --allow-missing-at-rest]
  [--copy-external PATH]... [--map OLD=NEW]... [--authorize-external PATH]...
  [--rewrite-prompts] [--allow-running-automation] [--stop-legacy]
  [--disable-autostart | --allow-autostart] [--yes] [--manifest FILE]
```

- `--preflight`：只读检查并输出结论；`--dry-run` 额外列出将复制/改写/排除的清单与统计；`--apply` 才改目标。
- `--verify-only`：对已完成迁移做校验（不重做复制）；`--resume` 从 `$DATA/migration/state.json` 未完成阶段续跑；`--rollback` 停止新服务并恢复迁移前备份。
- `--source docker|deb|web-fpk` 类型探测（P1 加 Docker 数据卷适配器；P0 覆盖旧 deb 与现有 fpk）；类型未知时输出探测结果并退出非 0。
- 环境变量可覆盖同名参数（`WB_LEGACY_HOME`、`WB_DATA_DIR`、`WB_SERVICE_USER` 等），命令行优先。
- 必须支持只读的 `--preflight`，避免在旧路径错误时执行到一半才失败。

## 2. 自动探测与预检（preflight）

### 2.1 旧 home 与目标目录

1. 旧 home 候选来源：显式 `--source-home` → `$WB_LEGACY_HOME` → `$SUDO_USER` 的 home → `$HOME` → 扫描 `/home/*/.workbuddy/workbuddy.db` 与 `/root/.workbuddy/workbuddy.db`。
2. 若多个候选都像旧数据：列出候选、用户名、DB 时间/大小，要求显式指定，**不猜**。
3. 排除等于目标数据目录、当前新应用目录的候选，防止把目标源当旧源。
4. 目标目录来源：`--target-data` → `WB_DATA_DIR` → fnOS 当前包环境 → 交互确认的现有安装目录。目标不能是 `/`、`/home`、系统目录或权限过宽的父目录。
5. 输出预检摘要：旧 home、新数据目录、当前旧/新进程、旧库是否存在、将迁/排除的路径和体积。

### 2.2 磁盘、inode 与文件系统估算

- 统计选中迁移范围（默认排除 `workspace/sessions`）的字节数、文件数、目录数、最大文件；若启用 `--include-workspace-sessions`，单独列出该子树文件数与逻辑字节并给空间警告。
- 检查目标文件系统：剩余字节、剩余 inode、块大小（如可获取）；按源文件数与目标簇大小保守估算小文件块开销；建议要求 `free >= 估算实际占用 × 1.2 + 固定缓冲`（缓冲至少 1 GiB）。
- 结果写入 manifest；不足时在预检阶段退出，不能在复制到一半才 ENOSPC。
- 注意逻辑字节与文件系统实际占用可能差异巨大；以文件数、块大小和 stat blocks/估算为准，不能只看 `du -sh`。

### 2.3 旧进程、端口、自启动

1. 检测旧版进程：按 cmdline 包含旧安装路径/旧 home 的 WorkBuddy Electron、daemon、sidecar、Xvfb/Xkasmvnc、x11vnc、websockify、fndesk 代理等；不要只按进程名。
2. 检测常见桌面/调试端口占用（如 34302、9222、5908、5900、6080 及实际配置端口），列出 PID/cmdline；无法判定归属时要求用户确认。
3. 默认要求旧服务已停止；`--stop-legacy` 只停止确认属于旧 WorkBuddy 的进程（TERM→wait→KILL），`--allow-running-automation` 仅用于显式覆盖 `automation_runtime_state.running=1` 检查。
4. 检查并列出旧自启动来源：crontab、`/etc/cron*`、systemd、shell rc、旧 `restart-workbuddy.sh`、fnOS 应用中心/fndesk 相关项。fnOS 侧的应用中心/fndesk 拉起方式无法只靠脚本全自动识别，报告必须给出人工核对清单；若发现旧启动脚本仍在，默认禁止 `--apply`，除非明确 `--disable-autostart`（禁用并保留备份）或 `--allow-autostart`。
5. 目标服务必须停止且不得在迁移中自启；若新包 `cmd/main` 在运行，先停新服务。

### 2.4 外部路径与 at-rest 材料

1. 扫描旧 DB/JSON 中引用旧 home 之外的绝对路径：还原根目录、外部插件/工作区/上传目录等，逐一列出。
2. 对每个外部路径判断包用户是否可读、祖先目录是否可进入（`namei` 或等价检查）。不可读时预检必须失败并给出选择：
   - `--copy-external PATH`：复制进 `$DATA/external/<稳定标识>/`（归服务用户），自动建立映射并改写引用；
   - `--map OLD=NEW`：由用户显式指定映射；
   - `--authorize-external PATH`：只验证服务用户已有读权限，**不自动 chmod/chown 任何祖先目录**；祖先阻挡时报错并建议 `--copy-external`。
3. 不默认批量开放 `/vol2/1000`、`/home/<olduser>` 等上级目录权限；不得把源目录 chown 给新用户。
4. at-rest 引导材料：通过 `--at-rest FILE` 指定。文件不存在或未提供时：
   - 默认预检失败，并说明影响：旧 `$wbEncrypted` 等加密凭据无法解密，可能需要重新登录；
   - `--allow-missing-at-rest` 才允许继续，且在 manifest 和终端输出中显著标注「未迁移 at-rest 材料」；
   - 找到后复制到 `$DATA/etc/at-rest-logger.json`，属主服务用户、权限 600，不打印内容。

### 2.5 库/JSON 探测

- 只读打开 `workbuddy.db`：输出 schema 指纹、关键表行数、WAL 是否存在、`integrity_check` 预检结果。
- 扫描 DB 中所有 TEXT/JSON 列的旧前缀命中（不改数据），并扫描旧 home/XDG 下的 JSON/JSONL 候选；命中数与样本路径写入预检报告。
- schema 与预期不符（缺列/未知新表）时不要盲目改写；输出全部命中的列，交白名单确认，未知列先保留并在校验阶段报告。

## 3. 执行流程

各阶段写 `$DATA/migration/state.json`（临时文件+原子替换），记录阶段、映射、哈希、备份路径与结果，支持断点续跑。

### 3.1 停旧服务与备份

1. 再次确认旧进程停止、端口释放、旧自启动项处置符合预检。
2. 旧 DB 一致性快照：使用 SQLite 备份 API / `.backup`（或等价 `VACUUM INTO`）生成一致副本；不直接复制正在写的 `.db`/WAL。
3. 如果目标目录已有数据：先备份到 `$DATA/backup/pre-migration-<timestamp>/`；非空目标未经 `--merge-existing` 明确确认则中止。**永远不覆盖新安装的 `etc/token` 与 `etc/at-rest-logger.json`**（除非用户明确指定）。
4. 清理新副本中的 Electron/Chromium `Singleton*` 锁文件（只清目标副本，不动旧源）。

### 3.2 复制

- 使用 `rsync -aHAX` 或等价实现保留权限/ACL/xattr/软链/硬链；先写 staging，再原子换入（同文件系统）。
- 默认 excludes 只包含 `~/.workbuddy/workspace/sessions/`（整棵子树，方案 C）；日志、缓存等其他目录默认仍迁移，若用户要跳过必须用 `--exclude-extra PATH` 显式声明并在预检中列出确认，脚本不擅自扩大排除。
- 显式 `--include-workspace-sessions` 时不应用第一条 exclude，并要求满足 2.2 空间预检；迁移完成后在 manifest 标注包含。
- 五组路径按表 0.2 映射；不做双向覆盖或删除；不覆盖目标已有 `etc/` 服务配置。
- 外部引用按 `--copy-external`/`--map` 复制到目标或保留；不允许把不可读外部路径留作未处理。
- 源文件不修改；只读访问失败立即中止并保留状态。

### 3.3 权限与所有权

- 迁移脚本显式对目标数据目录做 `chown -R <service-user>:<group>`（先确认目标路径合法、无符号链接逃逸）；凭据、数据库、at-rest 文件设 700/600 等。
- 不能依赖 `cmd/main` 的 `fix_ownership`（默认只修顶层目录）；安装/升级回调的递归 chown 也覆盖不了迁移后的新文件。
- 外部路径默认不 chown；只有 `--copy-external` 复制进目标的数据才归服务用户。
- manifest 记录每个受保护文件的权限检查结果；发现 token/凭据权限过宽直接失败。

### 3.4 路径改写

#### 映射来源

- 由预检生成映射表（最长前缀优先、路径边界匹配，避免 `/home/ab` 误改 `/home/abc`）。
- 至少覆盖：旧 home → 新 home/数据布局；旧运行时安装路径 → 新 fpk 运行时路径（如适用）；`--copy-external`/`--map` 的旧外部路径 → 新位置。
- 改写前对 DB 做备份（`$DATA/backup/pre-rewrite-<timestamp>/`），改写后保存 diff 报告。

#### SQLite 字段

在现有白名单基础上补齐（以全库 dry-run 实际为准，不限于以下）：

- 已有：`sessions.cwd`、`workspaces.path`、`spaces.*`、`space_folders.path`、`automations.cwds`、`automation_runs.source_cwd`、`automation_runs.runs_json` 等。
- 必须补：`workspace_trust_decisions.workspace_key`、`local_skills.file_path`、`local_skills.description`（仅路径前缀命中时）、`local_skills.meta_json`、`local_skills.icon_url`、`migration_meta.value`、`automation_delivery_outbox.payload_json`、`automation_runs.thread_title`（仅路径前缀命中时）。
- `automations.prompt`：包含用户编写的自动化指令与路径。**默认保留不改**并在报告中列出命中；用户明确 `--rewrite-prompts` 时才做前缀替换并输出 diff，防止静默改动用户任务语义。
- 对 JSON 文本列（如 `payload_json`/`runs_json`）先解析、递归处理字符串值再序列化，不能对整段文本粗暴 `sed`；解析失败则跳过并报错，保证可回滚。

#### JSON/JSONL

- 只处理白名单文件（示例：`settings.json`、`.skill-list-cache.json`、`workspace-display-names.json`、`skills-installed-store.json`、`migration-reports/import-*.json`、`conversation-list.json`、`sidebar-list-snapshot.json`、`space-history`、`tasks`、`cloudstudio-deploy-history` 等，具体以全量扫描结果为准）。
- 解析后只改写精确前缀/键；不做全文件字符串替换。未知 JSON 命中先记入报告（文件名/字段/命中数），不写回，供人工决定是否扩展白名单。
- 文件写入前备份，用于对比与回滚；JSON 写回要求可解析。

#### 校验残留

- 扫描被改写的 DB 列与白名单 JSON，报告每个旧前缀剩余命中数；除显式保留的外部路径、排除的 `workspace/sessions` 及用户内容外应为 0。
- 改写命中统计按表/列/文件输出到 manifest；失败时回滚到改写前备份。

## 4. 校验门禁

全部通过才允许把迁移标记为完成：

1. **文件完整性**：选中迁移范围的文件数、字节数、相对路径一致；对选中文件做 sha256（或等价强校验）对比；排除子树不出现在目标并在 manifest 记录排除原因。复制前后分别记录 source 与 target 清单（不修改源）。
2. **数据库**：`PRAGMA integrity_check` 为 `ok`；关键表行数改写前后一致（白名单改写不改变行数）；DB 快照与 WAL 处理正确；路径字段残留为 0（外部保留项除外）。
3. **JSON**：白名单 JSON 全部可解析；改动文件可 diff；未处理命中已列出。
4. **权限与凭据**：`etc/token`、`etc/at-rest-logger.json`、DB、凭据目录权限符合 600/700 预期；所有迁移数据属主为服务用户（或显式保留外部路径的权限验证通过）。
5. **服务验证**：以包用户启动新应用（至少 Web 模式；若计划桌面模式则同时验证）；`/_wb/health` 正常、daemon 协议握手成功、数据库可打开；确认不连接旧 DB。
6. **迁移报告**：写入 `$DATA/migration/report.json`（源/目标、包含/排除清单、哈希算法与结果、改写计数、未解决项、时间、版本）；报告不能包含 token/凭据明文。

任一门禁失败：停止新服务，保留现场，提示回滚；不能把半完成状态报告为成功。

## 5. 切换、保留与回滚

- 默认不删除旧数据，不卸载旧应用；迁移完成后至少保留 48–72 小时；清理旧数据必须是独立人工步骤并有确认。
- 旧自启动项只禁用、保留备份；验证重启后不会拉起旧服务。
- 旧脚本的 4 条过渡软链（`.workbuddy`、`WorkBuddy`、`.codebuddy`、`.config/WorkBuddy`）只留在旧版 legacy 脚本里作历史参考；v2 引擎不创建软链，切流以数据布局映射 + DB/JSON 改写为主。
- `scripts/rollback-workbuddy.sh --migration`：停新服务 → 恢复 `$DATA` 迁移前备份 → 恢复旧软链/自启动状态 → 写报告。回滚前若新环境已写入新数据，必须先备份并显式确认，不能静默丢弃；默认拒绝在用户已开始使用后自动回滚。
- 回滚只恢复本脚本改动过的路径与配置，不触碰其他安装。

## 6. 实现清单与实施顺序

### 6.1 必改文件

- `scripts/migrate-workbuddy-data.sh`：自动探测、预检、范围开关、显式 chown、外部路径复制/映射、阶段状态与回滚；
- `scripts/rewrite-workbuddy-paths.py`：补 DB 列与 JSON 白名单、结构化 JSON、dry-run diff、备份和残留校验；
- `scripts/finalize-workbuddy-paths.sh`：备份/计数/权限校验并入完整门禁；
- `scripts/rollback-workbuddy.sh`：加 migration 模式，先检测新数据写入；
- `README.md`：默认排除说明、CLI/参数、当前默认路径和探测方式与脚本保持一致（README 目前仍写默认 `/home/user` 且当前脚本仍硬编码部分路径，必须同步修订）；
- 测试 fixture：假 home（跳过 sessions / 包含 sessions）、SQLite 样例、JSON 白名单样例、外部路径不可读场景、at-rest 缺失、进程占用、断点续跑与回滚。

### 6.2 顺序（与复核建议一致）

1. 先做自动探测和预检输出，不再写死 `/home/user`、目标路径和还原根。
2. 落实第 0 节的默认范围与显式开关，并把排除信息写入 manifest。
3. 实现外部路径、at-rest 策略与 DB/JSON 完整映射；先全量 dry-run，人工确认无遗漏后才 `--apply`。
4. 加完整性/权限/路径残留门禁和可恢复回滚，复跑现有测试。
5. 文档与双模式方案联动更新；迁移脚本作为新包启用前的 P0 门禁。

## 7. 现场核对记录（2026-12-26，脱敏）

以下问题在当前机器实际存在，脚本修改和验收必须覆盖：

1. 旧数据实际不在默认 `/home/user`，而在 `/home/<旧用户>/.workbuddy` 等目录，所有者非新包用户；默认值必须改为自动探测 + 显式参数。
2. 数据库引用的 restored root 位于另一个用户目录下（路径与脚本写死的 `RESTORED_ROOT` 不一致），其上级目录对包用户不可遍历；`TRAVERSAL_CHAIN` 无法通用。应复制/映射到目标数据目录并改写引用，不给上级目录批量授权。
3. at-rest 材料在本机原默认路径不存在；需要 `--at-rest` 或显式 `--allow-missing-at-rest` 降级并在报告注明。
4. 旧实例仍在运行，并可由旧 `restart` 脚本重新拉起；迁移前必须停旧实例并确认 fnOS/应用中心/fndesk 不会自动恢复。
5. 全库与 JSON 扫描已验证存在未覆盖字段和文件：例如 `workspace_trust_decisions.workspace_key`、`local_skills.*`、`migration_meta.value`、`automation_delivery_outbox.payload_json`、`automation_runs.thread_title`；JSON 扫描 4,061 个文件、18 个命中（包括技能缓存、迁移报告、工作区显示名、会话列表快照等）。
6. `~/.workbuddy/workspace/sessions` 默认排除；数据库中的会话/项目/工作区/自动化仍要完整迁移并改写。

## 8. 待确认

- 默认排除范围严格限定为 `~/.workbuddy/workspace/sessions/` 整棵子树（按 2026-12-24 决策）；若还要排除 `workspace` 其他内容或 `~/WorkBuddy`，需追加 `--exclude-extra`。
- at-rest 材料缺失时是否允许显式降级（默认不静默跳过，允许 `--allow-missing-at-rest`）。
- 当前仓库脚本和 README 尚未实施上述修订；本方案是下一步实现依据。
