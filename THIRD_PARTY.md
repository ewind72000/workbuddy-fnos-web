# 第三方组件与许可（THIRD_PARTY）

本仓库**不包含**下表的任何二进制；它们只在本地构建 `.fpk` 时从用户提供的安装包或锁定的下载源取得，并打进用户本地生成的产物（产物不随仓库分发）。仓库自身代码为 MIT（见 `LICENSE`）。

| 组件 | 是否随本地 fpk 打包 | 版本 / 锁定 | 许可 | 来源 / 说明 |
|---|---|---|---|---|
| WorkBuddy（含 Electron / Chromium / Node / Python 运行时等） | 是（`app/runtime`、`app/electron`） | 5.11.8，以用户提供的官方 Linux `.deb` 为准 | 以腾讯官方安装包内许可为准；Electron/Chromium 的许可文件（`LICENSE.electron.txt`、`LICENSES.chromium.html`、`resources/licenses/`）随树保留 | 用户自行提供官方 `.deb`（`--deb` 或 `DEB_URL` + `DEB_SHA256`）；仓库不分发 |
| KasmVNC Server (`kasmvncserver`) | 是（`app/vendor/kasmvnc`） | **1.5.2**（`deps.lock.json` 固定 deb 与 sha256） | **GPL-2.0-or-later**（deb 内 `/usr/share/doc/kasmvncserver/copyright` 含完整声明与随包第三方组件；该文件随树打包） | <https://github.com/kasmtech/KasmVNC/releases/tag/v1.5.2>（资产 `kasmvncserver_debian_bookworm_1.5.2_amd64.deb`，sha256 `5f4bfda43e89178782eac37ae463b1d95d16ac5e45da8b7989ec75404e764993`）；对应源码见 <https://github.com/kasmtech/KasmVNC/tree/v1.5.2> |
| openbox | 否（可选，使用目标系统已安装包） | 系统包 | GPL-2.0-or-later（以系统包 `/usr/share/doc/openbox/copyright` 为准） | 缺失时桌面无窗口管理器，仍可运行 |
| fcitx5 | 否（可选，使用目标系统已安装包） | 系统包 | LGPL-2.1-or-later（以系统包 `/usr/share/doc/fcitx5/copyright` 为准） | 缺失时桌面无中文输入法 |
| dbus-daemon | 否（可选，使用目标系统已安装包） | 系统包 | GPL-2.0-or-later or AFL-2.1, and Expat and Tcl-BSDish（以系统包 copyright 为准） | 提供桌面会话总线；缺失时跳过 DBus |
| x11-xkb-utils（xkbcomp） | 否（桌面必需，使用目标系统已安装包） | 系统包 | MIT/X11（以系统包 copyright 为准） | 桌面预检要求 `xkbcomp` 与 `/usr/share/X11/xkb` |
| xauth | 否（可选，使用目标系统已安装包） | 系统包 | MIT/X11（以系统包 copyright 为准） | X11 认证工具 |
| Chromium（无头浏览器） | 否（使用目标系统 `/usr/bin/chromium`） | 系统包 | BSD-3-Clause 等（以系统包 copyright 为准） | Web 模式的 CDP 浏览器 |

## GPL 说明（KasmVNC）

- 本地 fpk 内包含 KasmVNC 1.5.2 二进制；对应的完整源码可从上述 GitHub tag 获取，deb 自带的 copyright 文件已复制到 `app/vendor/kasmvnc/usr/share/doc/kasmvncserver/copyright`。
- 若再分发本地 fpk，请自行遵守 GPL-2.0-or-later 的源码提供等义务。仓库自身不包含也不分发这些二进制。

## 构建产物

- `scripts/build-fpk.sh` 会把上述 WorkBuddy 运行时与 KasmVNC 解包进 `app/runtime`、`app/electron`、`app/vendor/kasmvnc`；生成的 `.fpk` 仅为本地构建产物（`.gitignore` 已忽略 `build/`、`dist/`、`*.fpk`）。
- 详见 `COPYRIGHT.md`、`NOTICE`。
