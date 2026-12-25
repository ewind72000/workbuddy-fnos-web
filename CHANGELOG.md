# Changelog

本项目采用 [语义化版本](https://semver.org/lang/zh-CN/) 约定，版本号对应适配的 WorkBuddy 官方版本。

## v5.11.8 — 2026-12-26

首个公开版本，适配 WorkBuddy **5.11.8**（fnOS 原生 Web 端口）。

### 新增
- `fpk/patched/app/adapter/`：HTTP + WebSocket 适配层（`server.mjs`、`daemon-entry.cjs`、`shim.js`），把守护进程的 stdio JSON-RPC 桥接到浏览器，并提供 MCP OAuth 回调页、at-rest 凭据引导回放与桌面 RPC 本地应答。
- `fpk/base/`：fnOS 应用包骨架，含 manifest（`version=5.11.8`、`service_port=28471`、依赖应用 `nodejs_v22`）、安装/升级/卸载回调与安装向导。
- `scripts/`：`build-fpk.sh`（从官方 Linux `.deb` 本地构建 `.fpk`）、部署、迁移、路径重写、回滚、OAuth 运行时补丁等脚本。
- `tests/callback-bridge/`：MCP OAuth 回调桥与 WebSocket RPC 的自测与探针脚本。
- `README.md`、`NOTICE`、`LICENSE`（MIT）。

### 修正
- 修正 README 中 `DCR` 的拼写。

### 说明
- 仓库采用**构建器模式**：不随仓分发 WorkBuddy 运行时，需自行获取官方 Linux `.deb` 后本地打包。
- 仅支持 x86_64；不提供 Xvfb/VNC 回退。
- 迁移脚本默认只新增、不覆盖现有会话数据；执行前请先 `--dry-run` 并备份。
- 详见 [README.md](README.md)。
