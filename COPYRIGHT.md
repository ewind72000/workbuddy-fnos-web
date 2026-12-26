# 版权与许可说明（COPYRIGHT）

- **本项目原创部分**（`fpk/patched/app/adapter`、`gateway`、`fpk/base` 中的脚本与模板、`scripts/`、`tests/`、文档等）：MIT，见 [`LICENSE`](LICENSE)。本项目与腾讯及其关联公司无任何关系，未获其赞助或认可（见 [`NOTICE`](NOTICE)）。
- **WorkBuddy / Electron / Chromium 等第三方组件**：版权归其各自权利人所有，许可与使用条款由用户自行获取的官方 WorkBuddy 安装包及其内随附许可文件决定。仓库不包含这些二进制；本地构建生成的 `.fpk` 是用户自行制作的产物，不随仓库分发。构建脚本会保留 Electron 许可文件（`LICENSE.electron.txt`、`LICENSES.chromium.html`、`resources/licenses/`）。
- **KasmVNC 1.5.2**：Copyright © Kasm Technologies LLC 等，**GPL-2.0-or-later**。二进制仅在本地构建时从锁定 deb（`deps.lock.json`，sha256 校验）取得；随树保留 deb 的 `/usr/share/doc/kasmvncserver/copyright`。源码：<https://github.com/kasmtech/KasmVNC/tree/v1.5.2>。若分发包含 KasmVNC 的本地 fpk，需遵守 GPL-2.0-or-later。
- **系统可选组件**（openbox、fcitx5、dbus-daemon、x11-xkb-utils、xauth、Chromium 等）：不在打包范围内，使用目标机系统包，许可见目标机 `/usr/share/doc/<包>/copyright`。

完整组件清单见 [`THIRD_PARTY.md`](THIRD_PARTY.md)。
