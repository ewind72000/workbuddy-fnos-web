#!/bin/bash
# 构建脚本自测：不依赖官方 WorkBuddy deb / KasmVNC deb，用最小 fixture 走完完整流程。
set -euo pipefail
REPO="$(cd "$(dirname "$0")/../.." && pwd)"
TMP="$(mktemp -d /tmp/wb-build-selftest.XXXXXX)"
trap 'rm -rf "$TMP"' EXIT

fail() { echo "[SELFTEST] FAIL: $*" >&2; exit 1; }
ok() { echo "[SELFTEST] OK: $*"; }

command -v dpkg-deb >/dev/null 2>&1 || fail "需要 dpkg-deb 生成 fixture deb"
command -v python3 >/dev/null 2>&1 || fail "需要 python3"

# ---------- 生成 WorkBuddy fixture ----------
WB="$TMP/wb-root"
mkdir -p "$WB/opt/WorkBuddy/resources/app.asar.unpacked" \
         "$WB/opt/WorkBuddy/resources/runtime/node" \
         "$WB/opt/WorkBuddy/resources/runtime/python" \
         "$WB/opt/WorkBuddy/resources/licenses" \
         "$WB/opt/WorkBuddy/locales" \
         "$WB/usr/share/icons/hicolor/64x64/apps" \
         "$WB/usr/share/icons/hicolor/256x256/apps" \
         "$WB/DEBIAN"
python3 "$REPO/tests/build/make_fixture_asar.py" \
    "$WB/opt/WorkBuddy/resources/app.asar" \
    "$WB/opt/WorkBuddy/resources/app.asar.unpacked"
printf '#!/bin/sh\nexit 0\n' > "$WB/opt/WorkBuddy/workbuddy"
chmod 755 "$WB/opt/WorkBuddy/workbuddy"
printf 'node-fixture\n' > "$WB/opt/WorkBuddy/resources/runtime/node/node"
printf 'python-fixture\n' > "$WB/opt/WorkBuddy/resources/runtime/python/python"
printf 'electron-license\n' > "$WB/opt/WorkBuddy/LICENSE.electron.txt"
printf '<html>chromium license</html>\n' > "$WB/opt/WorkBuddy/LICENSES.chromium.html"
printf 'lib\n' > "$WB/opt/WorkBuddy/libEGL.so"
printf 'locale\n' > "$WB/opt/WorkBuddy/locales/en-US.pak"
printf 'third-party-license\n' > "$WB/opt/WorkBuddy/resources/licenses/notice.txt"
printf 'tray\n' > "$WB/opt/WorkBuddy/resources/tray-linux.png"
printf 'not-used-asar\n' > "$WB/opt/WorkBuddy/resources/default_app.asar"
# 1x1 透明 PNG（固定字节）作为图标
python3 - "$WB/usr/share/icons/hicolor/64x64/apps/workbuddy.png" "$WB/usr/share/icons/hicolor/256x256/apps/workbuddy.png" <<'PY'
import base64, sys
png = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==")
for p in sys.argv[1:]:
    open(p, "wb").write(png)
PY
cat > "$WB/DEBIAN/control" <<'EOF'
Package: workbuddy-fixture
Version: 5.11.8
Architecture: amd64
Maintainer: test <test@example.invalid>
Description: WorkBuddy fixture for build-fpk selftest
EOF
dpkg-deb --build --root-owner-group "$WB" "$TMP/workbuddy-fixture.deb" >/dev/null
cp -a "$WB/opt/WorkBuddy" "$TMP/electron-root"

# ---------- 生成 KasmVNC fixture ----------
KA="$TMP/kasm-root"
mkdir -p "$KA/usr/bin" "$KA/usr/share/kasmvnc/www" \
         "$KA/usr/share/doc/kasmvncserver" "$KA/usr/lib/x86_64-linux-gnu" \
         "$KA/etc/kasmvnc" "$KA/DEBIAN"
printf '#!/bin/sh\nexit 0\n' > "$KA/usr/bin/Xkasmvnc"
chmod 755 "$KA/usr/bin/Xkasmvnc"
printf '<html>kasmvnc</html>\n' > "$KA/usr/share/kasmvnc/www/index.html"
printf 'KasmVNC GPL-2+ fixture copyright\n' > "$KA/usr/share/doc/kasmvncserver/copyright"
printf 'lib\n' > "$KA/usr/lib/x86_64-linux-gnu/libfixture.so"
printf 'yaml: fixture\n' > "$KA/etc/kasmvnc/kasmvnc.yaml"
cat > "$KA/DEBIAN/control" <<'EOF'
Package: kasmvncserver
Version: 1.5.2-1
Architecture: amd64
Maintainer: test <test@example.invalid>
Description: KasmVNC fixture for build-fpk selftest
EOF
dpkg-deb --build --root-owner-group "$KA" "$TMP/kasm-fixture.deb" >/dev/null
KASM_SHA="$(sha256sum "$TMP/kasm-fixture.deb" | awk '{print $1}')"

# ---------- stub fnpack ----------
cat > "$TMP/fnpack" <<'EOF'
#!/bin/bash
set -e
[ "${1:-}" = build ] || { echo "stub fnpack: only build supported" >&2; exit 2; }
[ -f manifest ] || { echo "stub fnpack: manifest missing" >&2; exit 3; }
[ -d app ] || { echo "stub fnpack: app missing" >&2; exit 3; }
tar -czf workbuddy.fpk manifest cmd config wizard ICON.PNG ICON_256.PNG app
EOF
chmod +x "$TMP/fnpack"

# ---------- 1) 双模式 fixture 构建 ----------
out1="$TMP/dual.fpk"
bash "$REPO/scripts/build-fpk.sh" --deb "$TMP/workbuddy-fixture.deb" \
    --kasm-deb "$TMP/kasm-fixture.deb" --kasm-sha256 "$KASM_SHA" \
    --fnpack "$TMP/fnpack" --work "$TMP/work1" --out "$out1" --keep >"$TMP/build1.log" 2>&1 \
    || { cat "$TMP/build1.log"; fail "双模式构建失败"; }
[ -s "$out1" ] || fail "双模式 fpk 未生成"
A="$TMP/work1/app"
[ -f "$A/runtime/main/server.js" ] || fail "缺少 runtime/main/server.js"
grep -q "__wbOAuthBase" "$A/runtime/main/server.js" || fail "runtime OAuth 补丁未应用"
[ -f "$A/runtime/native-fixture.bin" ] || fail "未合并 app.asar.unpacked"
[ -x "$A/electron/workbuddy" ] || fail "缺少 electron/workbuddy"
[ ! -e "$A/electron/resources/app.asar" ] || fail "electron 树未删除重复 app.asar"
[ ! -e "$A/electron/resources/app.asar.unpacked" ] || fail "electron 树未删除重复 app.asar.unpacked"
[ -f "$A/electron/resources/runtime/node/node" ] || fail "electron 未保留 resources/runtime"
[ -f "$A/electron/resources/licenses/notice.txt" ] || fail "electron 未保留 licenses"
[ -f "$A/electron/LICENSE.electron.txt" ] || fail "electron 未保留 LICENSE.electron.txt"
[ -f "$A/electron/resources/default_app.asar" ] || fail "electron 未保留 default_app.asar"
[ -x "$A/vendor/kasmvnc/usr/bin/Xkasmvnc" ] || fail "缺少 KasmVNC 可执行文件"
[ -f "$A/vendor/kasmvnc/usr/share/kasmvnc/www/index.html" ] || fail "缺少 KasmVNC www"
[ -f "$A/vendor/kasmvnc/usr/share/doc/kasmvncserver/copyright" ] || fail "缺少 KasmVNC 许可文件"
[ -f "$A/adapter/server.mjs" ] && [ -f "$A/gateway/server.mjs" ] || fail "缺少 adapter/gateway"
grep -q 's=Math.min(1e6,e)' "$A/runtime/node_modules/@genie/agent-harness/lib/server/agent-harness-server.js" \
    || fail "runtime agent-harness outbound 节点上限补丁未应用"
grep -q '__wbEnsureExtensionRouter' "$A/runtime/renderer/assets/renderer-fixture.js" \
    || fail "runtime renderer 隐藏 keep-alive 路由补丁未应用"
grep -q 'createElement(window.__wbWebAdapter?`iframe`:`webview`)' "$A/runtime/renderer/assets/auth-fixture.js" \
    || fail "runtime renderer 乐享授权页 iframe 补丁未应用"
tar -tzf "$out1" > "$TMP/list1.txt"
grep -qx 'manifest' "$TMP/list1.txt" || fail "fpk 缺少 manifest"
grep -qx 'app/runtime/main/server.js' "$TMP/list1.txt" || fail "fpk 缺少 runtime"
grep -qx 'app/electron/workbuddy' "$TMP/list1.txt" || fail "fpk 缺少 electron"
grep -qx 'app/vendor/kasmvnc/usr/bin/Xkasmvnc' "$TMP/list1.txt" || fail "fpk 缺少 kasmvnc"
ok "双模式构建（去重/许可/补丁/组件齐全）"

# ---------- 2) --no-desktop 构建（不需要 KasmVNC） ----------
out2="$TMP/webonly.fpk"
bash "$REPO/scripts/build-fpk.sh" --deb "$TMP/workbuddy-fixture.deb" --no-desktop \
    --fnpack "$TMP/fnpack" --work "$TMP/work2" --out "$out2" --keep >"$TMP/build2.log" 2>&1 \
    || { cat "$TMP/build2.log"; fail "--no-desktop 构建失败"; }
A2="$TMP/work2/app"
[ ! -e "$A2/electron" ] && [ ! -e "$A2/vendor" ] || fail "--no-desktop 仍包含桌面组件"
[ -f "$A2/runtime/main/server.js" ] || fail "--no-desktop 缺少 runtime"
tar -tzf "$out2" > "$TMP/list2.txt"
grep -q '^app/electron' "$TMP/list2.txt" && fail "--no-desktop fpk 含 electron" || true
ok "--no-desktop 构建（不含 Electron/KasmVNC）"

# ---------- 3) --electron-root 离线构建（不需要 WorkBuddy deb） ----------
out3="$TMP/electronroot.fpk"
bash "$REPO/scripts/build-fpk.sh" --electron-root "$TMP/electron-root" \
    --icon64 "$WB/usr/share/icons/hicolor/64x64/apps/workbuddy.png" \
    --icon256 "$WB/usr/share/icons/hicolor/256x256/apps/workbuddy.png" \
    --kasm-deb "$TMP/kasm-fixture.deb" --kasm-sha256 "$KASM_SHA" \
    --fnpack "$TMP/fnpack" --work "$TMP/work3" --out "$out3" >"$TMP/build3.log" 2>&1 \
    || { cat "$TMP/build3.log"; fail "--electron-root 构建失败"; }
[ -s "$out3" ] || fail "--electron-root fpk 未生成"
ok "--electron-root 离线构建"

# ---------- 4) 错误路径 ----------
set +e
bash "$REPO/scripts/build-fpk.sh" --fnpack "$TMP/fnpack" --work "$TMP/work4" --out "$TMP/x.fpk" >"$TMP/err1.log" 2>&1
rc1=$?
bash "$REPO/scripts/build-fpk.sh" --deb "$TMP/workbuddy-fixture.deb" \
    --kasm-deb "$TMP/kasm-fixture.deb" --kasm-sha256 "0000000000000000000000000000000000000000000000000000000000000000" \
    --fnpack "$TMP/fnpack" --work "$TMP/work5" --out "$TMP/x.fpk" >"$TMP/err2.log" 2>&1
rc2=$?
set -e
[ "$rc1" -ne 0 ] && grep -q "必须用 --deb" "$TMP/err1.log" || fail "缺少 deb 时未给出清晰错误"
[ "$rc2" -ne 0 ] && grep -q "sha256 不匹配" "$TMP/err2.log" || fail "KasmVNC sha256 错误未被拒绝"
ok "错误路径（缺 deb / 校验失败）"

echo "[SELFTEST] ALL PASS"
