#!/usr/bin/env node
/**
 * workbuddy-fnos-web —— 无桌面环境的 WorkBuddy Web 适配层（原创实现）
 *
 * 版权：本文件由 workbuddy-fnos-web 项目贡献者独立编写，为项目原创实现，
 * 以 MIT License 发布。不包含任何第三方项目的源代码。
 *
 * 本文件做什么：
 *   在缺少桌面/X11/Electron GUI 的 NAS 环境中，以纯 Node 进程方式运行 WorkBuddy
 *   守护进程，并把它的渲染层通过 HTTP + WebSocket 暴露给浏览器：
 *
 *   1. 拉起 `daemon-entry.cjs --stdio`，在 stdio 上使用 JSON-RPC 与守护进程通信
 *      （`rpc-response` 帧以 ASCII US \x1f 分隔 header 与 result）；
 *   2. 提供静态资源服务（renderer/）、入口页配置注入（window.__WB_CONFIG_DIR__
 *      与 /_wb/shim.js）、token 鉴权以及 /_wb/ws 双向通道；
 *   3. 桥接外部 MCP OAuth 回调（GET 回调页、POST 手动回调页、回环回退转发）；
 *   4. 应答桌面主进程专属的本地 RPC（更新、窗口、系统应用等无操作通道），
 *      转发 desktopHost:* 请求，聚合会话事件订阅，规范化工作区路径；
 *   5. 回放 at-rest 凭据保护引导，使守护进程能解开 $wbEncrypted 字段；
 *   6. 日志写入 <DATA_DIR>/logs/adapter.log。
 *
 * 进程拓扑：
 *   browser (renderer + shim.js)
 *       │  WebSocket /_wb/ws（mode=transport 或 mode=host）
 *       ▼
 *   adapter（本文件） ── stdio JSON-RPC ──▶ main/daemon-app-server-entry.js --stdio
 */
import http from 'node:http';
import fs from 'node:fs';
import fsp from 'node:fs/promises';
import path from 'node:path';
import zlib from 'node:zlib';
import { promisify } from 'node:util';
import { spawn } from 'node:child_process';
import { createRequire } from 'node:module';
import { randomUUID } from 'node:crypto';
import { fileURLToPath } from 'node:url';

// ============================================================================
// 1. 配置解析
// ============================================================================
const HERE = path.dirname(fileURLToPath(import.meta.url));
const INSTALL_ROOT = process.env.WB_ROOT || path.resolve(HERE, '..');
const APP_ROOT = process.env.WB_APP_DIR || path.join(INSTALL_ROOT, 'build/app');
const RES_ROOT = process.env.WB_RES_DIR || path.join(INSTALL_ROOT, 'build/root/opt/WorkBuddy/resources');
const NODE_RUNTIME = process.env.WB_NODE_BIN || process.execPath;
const DAEMON_LAUNCHER = path.join(HERE, 'daemon-entry.cjs');
const DATA_ROOT = process.env.WB_DATA_DIR || path.join(INSTALL_ROOT, 'build/data');
const LISTEN_PORT = Number(process.env.WB_PORT || 28472);
const LISTEN_HOST = process.env.WB_HOST || '127.0.0.1';
const AUTH_TOKEN = process.env.WB_TOKEN || '';
const UI_ROOT = path.join(APP_ROOT, 'renderer');
const UI_REAL_ROOT = (() => {
  try { return fs.realpathSync(UI_ROOT); } catch { return path.resolve(UI_ROOT); }
})();
const SHIM_FILE = path.join(HERE, 'shim.js');
const LOG_FOLDER = path.join(DATA_ROOT, 'logs');
// 避免多个系统用户共用 /tmp/workbuddy-host-cli：守护进程/sidecar 用 os.tmpdir()
// 拼 hosted CLI 工作目录，若 /tmp/workbuddy-host-cli 属别的用户，辅助模型加载
// （modelVariants.getLite）会因 EACCES 失败。把 daemon 的 TMPDIR 收到本应用数据目录。
const WB_TMP_DIR = path.join(DATA_ROOT, 'tmp');
// 内置/用户扩展的资源根目录。守护进程给前端的扩展清单里，资源地址都是
// wb-extension://<id>/...；普通浏览器不认识这个自定义协议，因此为 Web 端
// 把它们改写到本服务的 /_wb/ext/<id>/...，并从下列目录静态提供文件。
const EXT_ASSET_ROOTS = [
  path.join(APP_ROOT, 'resources', 'extensions'),
  path.join(DATA_ROOT, 'extensions'),
  path.join(DATA_ROOT, '.workbuddy', 'extensions'),
  path.join(DATA_ROOT, '.workbuddy', 'extensions-dev'),
];
const EXT_ID_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/;
const EXT_URL_RE = /wb-extension:\/\/([A-Za-z0-9][A-Za-z0-9._-]*)([^\s"'`<>]*)/g;

// Web 端所有页面都运行在同一个受 token 保护的主窗口里（没有 Electron 的多窗口 /
// 扩展 iframe 隔离）。Electron 会按 IPC sender 给 wb:invoke 构造可信 subject；
// Web 端必须补上同等的主窗口内置 subject，否则守护进程的扩展本地 RPC 会报
// “Extension Local RPC caller identity is missing”。
const WEB_MAIN_SUBJECT = Object.freeze({
  type: 'window',
  moduleId: 'main',
  kind: 'builtin',
  scopes: [],
  metadata: Object.freeze({ appId: 'main', storageScope: 'shared', windowId: 'main' }),
});

function buildHostInvokeContext(rawContext) {
  const base = rawContext && typeof rawContext === 'object' && !Array.isArray(rawContext)
    ? { ...rawContext }
    : {};
  base.callerId = '__host__';
  base.subject = { ...WEB_MAIN_SUBJECT, instanceId: 'web-main' };
  return base;
}

function rewriteExtensionUrls(value, origin) {
  if (!origin) return value;
  if (typeof value === 'string') {
    if (!value.includes('wb-extension://')) return value;
    // 浏览器侧有些扩展资源请求（例如 <img crossorigin>）不带 cookie，因此把门禁
    // token 一并放进路径：gateway 用 token 路径校验，adapter 见到首段 token 后
    // 会剥离它再按 /_wb/ext/<id>/... 提供文件。
    const tokenPrefix = AUTH_TOKEN ? `/${AUTH_TOKEN}` : '';
    return value.replace(EXT_URL_RE, (_match, id, rest) => `${origin}${tokenPrefix}/_wb/ext/${id}${rest || ''}`);
  }
  if (Array.isArray(value)) {
    for (let i = 0; i < value.length; i += 1) {
      const next = rewriteExtensionUrls(value[i], origin);
      if (next !== value[i]) value[i] = next;
    }
    return value;
  }
  if (value && typeof value === 'object') {
    for (const key of Object.keys(value)) {
      const next = rewriteExtensionUrls(value[key], origin);
      if (next !== value[key]) value[key] = next;
    }
  }
  return value;
}

// OAuth 回调基址解析。MCP 的 OAuth redirect_uri 必须指向用户浏览器可达的 http(s)
// 地址（局域网或 Tailscale），不能是 workbuddy:// deep link。解析出的基址通过
// WORKBUDDY_MCP_OAUTH_REDIRECT_BASE 与守护进程共享（构建脚本会往 runtime/main/server.js
// 注入同名开关，两侧命名保持一致）；路径固定为 /_wb，与下方回调路由对应。
// 未配置时（仅本地试跑）退回回环地址。
function resolveOAuthRedirectBase(raw, port) {
  const loopbackBase = `http://127.0.0.1:${port}/_wb`;
  if (raw === undefined || raw === null || String(raw).trim() === '') {
    return { base: loopbackBase, explicit: false };
  }
  try {
    const candidate = new URL(String(raw).trim());
    if (candidate.protocol !== 'http:' && candidate.protocol !== 'https:') throw new Error('protocol must be http or https');
    if (candidate.username || candidate.password) throw new Error('credentials are not allowed');
    if (candidate.search || candidate.hash) throw new Error('query/fragment are not allowed');
    const trimmedPath = candidate.pathname.replace(/\/+$/, '');
    if (trimmedPath !== '/_wb') throw new Error('path must be /_wb');
    return { base: `${candidate.protocol}//${candidate.host}${trimmedPath}`, explicit: true };
  } catch (err) {
    console.error(`[adapter] FATAL: invalid WB_OAUTH_REDIRECT_BASE (${err.message}); refusing to start`);
    process.exit(1);
  }
}
const OAUTH_BASE_INFO = resolveOAuthRedirectBase(
  process.env.WB_OAUTH_REDIRECT_BASE || process.env.WORKBUDDY_MCP_OAUTH_REDIRECT_BASE,
  LISTEN_PORT
);
const OAUTH_BASE = OAUTH_BASE_INFO.base;

// 没有真实 token 时拒绝启动：空 WB_TOKEN 不能变成放行所有请求。
if (typeof AUTH_TOKEN !== 'string' || AUTH_TOKEN.length < 8) {
  console.error('[adapter] FATAL: WB_TOKEN is missing or shorter than 8 chars; refusing to start without authentication');
  process.exit(1);
}
const PROFILE_DIR = path.join(DATA_ROOT, '.workbuddy');

// at-rest 凭据保护（fields 策略）。桌面端通过 Electron 的
// workbuddyStorage.loggerGet() 绑定拿到密钥材料，并在守护进程 ready 前投递编码后的
// 引导数据；无头适配层回放同一握手，使守护进程能用 profile 的 keyblob
// （<configDir>/keyblob）解密 `$wbEncrypted` 字段（例如登录 token 文件）。
const AT_REST_LOGGER_FILE = process.env.WB_AT_REST_LOGGER || path.join(HERE, 'at-rest-logger.json');
const AT_REST_CHANNEL = 'daemon:credential-protection-bootstrap';
const AT_REST_POLICY = 'fields';

// 渲染层可能只传工作区名称（例如时间戳目录）而不是绝对路径，这里按工作区根目录解析。
const WORKSPACE_ROOTS = [
  path.join(DATA_ROOT, 'workbuddy'),
  path.join(DATA_ROOT, 'workspace'),
  DATA_ROOT,
];

function resolveWorkspacePath(value) {
  if (typeof value !== 'string' || value.length === 0 || path.isAbsolute(value)) return value;
  for (const root of WORKSPACE_ROOTS) {
    const candidate = path.join(root, value);
    try { if (fs.existsSync(candidate)) return candidate; } catch {}
  }
  return value;
}

function rewriteWorkspacePaths(value) {
  if (Array.isArray(value)) return value.map(rewriteWorkspacePaths);
  if (value && typeof value === 'object') {
    const result = {};
    for (const [key, child] of Object.entries(value)) {
      result[key] = key === 'cwd' ? resolveWorkspacePath(child) : rewriteWorkspacePaths(child);
    }
    return result;
  }
  return value;
}

function normalizeWorkspaceArgs(channel, args) {
  const normalized = rewriteWorkspacePaths(Array.isArray(args) ? args : []);
  if (channel === 'workspace:checkPathExists' && typeof normalized[0] === 'string') {
    normalized[0] = resolveWorkspacePath(normalized[0]);
  }
  if (channel === 'workspace:checkPathsExist' && Array.isArray(normalized[0])) {
    normalized[0] = normalized[0].map(resolveWorkspacePath);
  }
  return normalized;
}

// ============================================================================
// 2. 日志
// ============================================================================
fs.mkdirSync(LOG_FOLDER, { recursive: true });
const ADAPTER_LOG = path.join(LOG_FOLDER, 'adapter.log');

function writeLog(...parts) {
  const line = `[${new Date().toISOString()}] ${parts.join(' ')}`;
  console.log(line);
  try { fs.appendFileSync(ADAPTER_LOG, line + '\n'); } catch {}
}

// ============================================================================
// 3. 代理 PAC 规则（desktopHost:resolveProxy 的返回值）
// ============================================================================
// 守护进程及其子进程通过该 hook 解析出站 URL；返回非字符串会让守护进程抛出
// "desktopHost:resolveProxy must return a PAC rule" 并破坏云端调用。
// NAS 部署没有桌面/OS 代理配置，默认 DIRECT；可通过 WB_PAC_RULE
// （例如 "PROXY 127.0.0.1:7890"）或常见 *_PROXY 环境变量强制指定。
const PROXY_ENV_NAMES = ['HTTPS_PROXY', 'https_proxy', 'HTTP_PROXY', 'http_proxy', 'ALL_PROXY', 'all_proxy'];

function resolvePacRule(targetUrl) {
  const explicitRule = String(process.env.WB_PAC_RULE || '').trim();
  if (explicitRule) return explicitRule;
  let rawProxy = '';
  for (const name of PROXY_ENV_NAMES) {
    if (process.env[name]) { rawProxy = process.env[name].trim(); break; }
  }
  if (!rawProxy) return 'DIRECT';
  let proxyHost = '';
  try {
    const withScheme = /^[a-z][a-z0-9+.-]*:\/\//i.test(rawProxy) ? rawProxy : `http://${rawProxy}`;
    proxyHost = new URL(withScheme).host;
  } catch { proxyHost = ''; }
  return proxyHost ? `PROXY ${proxyHost}` : 'DIRECT';
}

// ============================================================================
// 4. 静态资源 MIME 表与 ws 依赖加载
// ============================================================================
const MIME_TYPES = {
  '.html': 'text/html; charset=utf-8',
  '.js': 'text/javascript; charset=utf-8',
  '.mjs': 'text/javascript; charset=utf-8',
  '.css': 'text/css; charset=utf-8',
  '.json': 'application/json; charset=utf-8',
  '.png': 'image/png',
  '.jpg': 'image/jpeg',
  '.jpeg': 'image/jpeg',
  '.gif': 'image/gif',
  '.svg': 'image/svg+xml',
  '.ico': 'image/x-icon',
  '.woff': 'font/woff',
  '.woff2': 'font/woff2',
  '.ttf': 'font/ttf',
  '.map': 'application/json; charset=utf-8',
  '.wasm': 'application/wasm',
  '.pdf': 'application/pdf',
  '.txt': 'text/plain; charset=utf-8',
};

// ============================================================================
// 4.x 静态资源内容协商：gzip 压缩 + ETag/304 缓存校验
// ============================================================================
// renderer 资产约 47MB / 800+ 个请求且上游未压缩；无压缩时慢网打开需要几十秒，
// 会先撞上骨架页 25s 启动看门狗（见 skeleton-bootstrap.js）显示「启动失败」。
// 这里对文本类静态资源做按需 gzip（结果按文件大小+mtime 缓存）并输出 ETag，
// 浏览器再次打开发 If-None-Match 时直接 304，不再重下整个文件。
const gzipAsync = promisify(zlib.gzip);
const STATIC_COMPRESSIBLE_EXT = new Set([
  '.html', '.js', '.mjs', '.css', '.json', '.map', '.svg', '.txt', '.xml',
]);
const STATIC_COMPRESS_MIN_BYTES = 1024;
const STATIC_GZIP_CACHE_MAX_BYTES = 48 * 1024 * 1024;
const staticGzipCache = new Map(); // key -> { body, size, mtimeMs }
const staticGzipInflight = new Map(); // key -> Promise<Buffer>
let staticGzipCacheBytes = 0;

function staticEtagOf(fileStat) {
  return `W/"${fileStat.size.toString(16)}-${Math.floor(fileStat.mtimeMs).toString(16)}"`;
}

function staticIfNoneMatch(req, etag) {
  const header = req.headers['if-none-match'];
  if (!header) return false;
  const clean = (v) => String(v).trim().replace(/^W\//, '');
  const target = clean(etag);
  return String(header).split(',').some((part) => {
    const v = part.trim();
    return v === '*' || clean(v) === target;
  });
}

function staticAcceptsGzip(req) {
  const header = String(req.headers['accept-encoding'] || '');
  for (const part of header.split(',')) {
    const [rawToken, ...params] = part.trim().split(';');
    const token = rawToken.trim().toLowerCase();
    if (token !== 'gzip' && token !== 'x-gzip') continue;
    const q = params.map((p) => p.trim()).find((p) => p.toLowerCase().startsWith('q='));
    if (!q) return true;
    const value = Number.parseFloat(q.slice(2));
    return value > 0;
  }
  return false;
}

async function staticGzipBody(cacheKey, realFile, fileStat) {
  const cached = staticGzipCache.get(cacheKey);
  if (cached && cached.size === fileStat.size && cached.mtimeMs === fileStat.mtimeMs) {
    return cached.body;
  }
  let inflight = staticGzipInflight.get(cacheKey);
  if (!inflight) {
    inflight = (async () => {
      const raw = await fsp.readFile(realFile);
      return await gzipAsync(raw, { level: 5 });
    })().finally(() => staticGzipInflight.delete(cacheKey));
    staticGzipInflight.set(cacheKey, inflight);
  }
  const body = await inflight;
  if (cached) staticGzipCacheBytes -= cached.body.length;
  staticGzipCache.set(cacheKey, { body, size: fileStat.size, mtimeMs: fileStat.mtimeMs });
  staticGzipCacheBytes += body.length;
  while (staticGzipCacheBytes > STATIC_GZIP_CACHE_MAX_BYTES && staticGzipCache.size > 0) {
    const oldestKey = staticGzipCache.keys().next().value;
    const oldest = staticGzipCache.get(oldestKey);
    staticGzipCache.delete(oldestKey);
    staticGzipCacheBytes -= oldest.body.length;
  }
  return body;
}

async function serveStaticAsset(req, res, realFile, fileStat, cacheNamespace) {
  const ext = path.extname(realFile).toLowerCase();
  const contentType = MIME_TYPES[ext] || 'application/octet-stream';
  const etag = staticEtagOf(fileStat);
  const commonHeaders = {
    'Cache-Control': 'no-cache',
    'ETag': etag,
    'Vary': 'Accept-Encoding',
  };
  if (staticIfNoneMatch(req, etag)) {
    res.writeHead(304, commonHeaders);
    res.end();
    return;
  }
  const compressible = STATIC_COMPRESSIBLE_EXT.has(ext) && fileStat.size >= STATIC_COMPRESS_MIN_BYTES;
  if (compressible && staticAcceptsGzip(req)) {
    try {
      const cacheKey = `${cacheNamespace}\u0000${realFile}`;
      const body = await staticGzipBody(cacheKey, realFile, fileStat);
      res.writeHead(200, {
        ...commonHeaders,
        'Content-Type': contentType,
        'Content-Encoding': 'gzip',
        'Content-Length': body.length,
      });
      if (req.method === 'HEAD') res.end();
      else res.end(body);
      return;
    } catch (err) {
      writeLog('static-gzip-failed', realFile, String(err?.message || err));
    }
  }
  res.writeHead(200, {
    ...commonHeaders,
    'Content-Type': contentType,
    'Content-Length': fileStat.size,
  });
  if (req.method === 'HEAD') {
    res.end();
    return;
  }
  const stream = fs.createReadStream(realFile);
  stream.on('error', () => {
    try { res.destroy(); } catch {}
  });
  stream.pipe(res);
}

const { WebSocketServer } = createRequire(path.join(APP_ROOT, 'package.json'))('ws');

// ============================================================================
// 5. 本地无操作通道
// ============================================================================
// 桌面主进程专属的控制通道，守护进程故意没有实现，这里本地确认即可。
function isBridgeNoop(channel) {
  return channel === 'wb:$bridge:subscribeEvent'
    || channel === 'wb:$bridge:unsubscribeEvent'
    || channel === 'wb:windows:postMessage'
    || channel === 'wb:mcp:log';
}

// 属于 Electron 主进程的请求通道（自动更新、桌面伴随应用、原生窗口控制）。
// 无头守护进程没有对应 handler，若不在本地应答，渲染层会在每次启动/菜单点击时
// 记录 `RpcError: No handler for ...`。每个条目返回与桌面主进程在功能关闭时
// 一致的确定性值。新增条目要保守：只加入不需要守护进程状态、永不产生副作用的通道。
const LOCAL_REQUESTS = new Map([
  // 自动更新：NAS 包通过 fnOS 应用中心升级。
  ['update:getState', () => ({ type: 'idle', progress: 0, error: null, explicit: false, forceUpgrade: false })],
  ['update:check', () => null],
  ['update:download', () => null],
  ['update:quitAndInstall', () => null],
  ['update:archMismatchDownload', () => null],
  ['update:archMismatchInstall', () => null],
  ['update:dmgGetLaunchPrompt', () => ({ show: false })],
  ['update:dmgPromptAction', () => null],
  // 桌面伴随应用（CodeBuddy / IMA / Yuanbao）在这里并未安装。
  ['system:hasCodeBuddy', () => false],
  ['system:hasImaApp', () => false],
  ['system:openYuanbao', () => false],
  ['system:openImaApp', () => false],
  ['system:openInCodeBuddy', () => ({ ok: false, code: 'unsupported' })],
  // 原生窗口控制：UI 运行在 fnOS 的浏览器标签页中。
  ['window:setPowerSaveBlocker', () => undefined],
  ['window:setPowerSaveBlockerMode', () => undefined],
  ['window:setPreventSleepWhileRunning', () => undefined],
  ['window:getPowerSaveBlockerState', () => ({ mode: 'off', isEnabled: false, isActive: false })],
  ['window:minimize', () => undefined],
  ['window:maximize', () => undefined],
  ['window:restore', () => undefined],
  ['window:close', () => undefined],
  ['window:isMaximized', () => false],
  ['window:cancelPendingClose', () => undefined],
  ['window:confirmClose', () => undefined],
  ['window:setTrafficLightsVisible', () => undefined],
  ['window:saveLocale', () => undefined],
  ['window:saveDefaultWorkspacePath', () => undefined],
  ['window:setFullscreen', () => undefined],
  ['window:toggleFullscreen', () => undefined],
  ['window:reload', () => undefined],
  ['window:closeAgentManager', () => undefined],
  // 仅存在于桌面主进程的菜单 / 诊断 hook。
  ['app:setMenuLocale', () => undefined],
  ['mcpApps:recordDiagnosticEvent', () => undefined],
  // Electron 主进程的应用级能力：Web 端口没有开机自启注册表，
  // 内置运行时配置保持与桌面默认一致，由守护进程/浏览器自带工具提供。
  ['app:getAutoLaunchEnabled', () => false],
  ['app:setAutoLaunchEnabled', () => undefined],
  ['window:getBundledRuntimeConfig', () => ({
    enabled: true,
    tools: { node: true, python: true, gitBash: true, brokeredShell: true },
  })],
  ['window:saveBundledRuntimeConfig', () => undefined],
]);

function lookupLocalReply(channel) {
  if (typeof channel !== 'string' || !LOCAL_REQUESTS.has(channel)) return { hit: false };
  let value;
  try { value = LOCAL_REQUESTS.get(channel)(); } catch { value = undefined; }
  return { hit: true, value };
}

// ============================================================================
// 6. 凭据引导（at-rest credential bootstrap）
// ============================================================================
function buildCredentialBootstrap() {
  try {
    if (!fs.existsSync(AT_REST_LOGGER_FILE)) {
      writeLog('[CredentialBootstrap] key material not found:', AT_REST_LOGGER_FILE);
      return null;
    }
    const material = fs.readFileSync(AT_REST_LOGGER_FILE, 'utf8');
    const requireFromApp = createRequire(path.join(APP_ROOT, 'package.json'));
    const atRest = requireFromApp('./main/src.js');
    // 打包产物通过导出的 init 函数初始化惰性模块作用域（keyblob 常量等）。
    if (typeof atRest.t === 'function') atRest.t();
    const capabilities = atRest._(material);
    if (!capabilities.symmetric || capabilities.symmetric.status !== 'available') {
      writeLog('[CredentialBootstrap] key material rejected: symmetric=' + (capabilities.symmetric?.category || 'unavailable'));
      return null;
    }
    if (!capabilities.developerPublicKey || capabilities.developerPublicKey.status !== 'available') {
      writeLog('[CredentialBootstrap] key material rejected: developerPublicKey=' + (capabilities.developerPublicKey?.category || 'unavailable'));
      return null;
    }
    const symmetricKey = capabilities.symmetric.value;
    const keyblobPath = process.env.WB_KEYBLOB_PATH || path.join(DATA_ROOT, '.workbuddy', 'keyblob');
    const userKeyResult = atRest.f({ keyblobPath, protectorKey: symmetricKey });
    if (userKeyResult.status !== 'available') {
      writeLog(`[CredentialBootstrap] cannot unlock keyblob (${keyblobPath}): ${userKeyResult.category}`);
      return null;
    }
    const userKey = userKeyResult.value;
    const payload = atRest.s({
      policy: AT_REST_POLICY,
      symmetricKey,
      userKey,
      developerPublicKey: capabilities.developerPublicKey.value,
    });
    // 自检：确认编码后的 payload 能被守护进程解码器接受。
    const selfCheck = atRest.a(payload);
    if (selfCheck.policy !== AT_REST_POLICY || !selfCheck.symmetricKey || !selfCheck.userKey || !selfCheck.developerPublicKey) {
      writeLog('[CredentialBootstrap] encoded payload failed self-check');
      return null;
    }
    writeLog(`[CredentialBootstrap] prepared policy=${AT_REST_POLICY} symmetricKey=${symmetricKey.keyId} userKey=${userKey.keyId} developerKey=${String(capabilities.developerPublicKey.value.id).slice(0, 12)}...`);
    return { policy: AT_REST_POLICY, payload };
  } catch (err) {
    writeLog('[CredentialBootstrap] build failed:', err && err.message ? err.message : String(err));
    return null;
  }
}

// ============================================================================
// 7. 守护进程桥接
// ============================================================================
class DaemonLink {
  constructor() {
    this.child = null;
    this.ready = false;
    this.pending = new Map();    // internalId -> { client, originalId, channel, kind }
    this.rawPending = new Map(); // internalId -> { resolve, reject }
    this.readyWaiters = [];
    this.clients = new Set();     // transport 客户端
    this.hostClients = new Set();
    this.queue = [];
    this.seq = 0;
    this.machineId = randomUUID();
    this.credentialBootstrap = buildCredentialBootstrap();
    this.spawnDaemon();
  }

  spawnDaemon() {
    try { fs.mkdirSync(WB_TMP_DIR, { recursive: true, mode: 0o700 }); } catch {}
    const childEnv = {
      ...process.env,
      WB_APP_DIR: APP_ROOT,
      HOME: process.env.WB_HOME || DATA_ROOT,
      WORKBUDDY_CONFIG_DIR: path.join(DATA_ROOT, '.workbuddy'),
      WORKBUDDY_USER_DATA_DIR: path.join(DATA_ROOT, '.workbuddy/app'),
      WORKBUDDY_APP_NAME: 'workbuddy',
      WORKBUDDY_APP_VERSION: '5.11.8',
      WORKBUDDY_APP_PATH: APP_ROOT,
      WORKBUDDY_RESOURCES_PATH: RES_ROOT,
      WORKBUDDY_PRODUCT_NAME: 'WorkBuddy',
      WORKBUDDY_APPLICATION_NAME: 'WorkBuddy',
      WORKBUDDY_PROMPT_TEMPLATES_DIR: path.join(RES_ROOT, 'app.asar.unpacked/resources/templates'),
      WORKBUDDY_LOCALE: process.env.WB_LOCALE || 'zh-CN',
      WORKBUDDY_MENU_LOCALE: process.env.WB_LOCALE || 'zh-CN',
      WORKBUDDY_IS_PACKAGED: '1',
      WORKBUDDY_FS_PROTECTION_ROLE: 'daemon',
      // Web 模式没有 Electron 主进程托管的 sandbox-center；让 daemon 启动链
      // 复用 server.js 自带的 assembleSandboxCenterHost（认证态取 uid），
      // 并把 spawn-if-missing 透传给 CLI 作为兜底。
      WORKBUDDY_WEB_SHARED_CENTER: '1',
      CODEBUDDY_SANDBOX_CENTER_START_MODE:
        process.env.CODEBUDDY_SANDBOX_CENTER_START_MODE || 'spawn-if-missing',
      TMPDIR: WB_TMP_DIR,
      TMP: WB_TMP_DIR,
      TEMP: WB_TMP_DIR,
      // runtime/main/server.js 的单函数补丁让 resolveMcpOAuthRedirectBase() 优先使用
      // 该环境变量，而不是产品配置里的 mcpSchemaUrl（登录后会变成 workbuddy:// deep link）。
      WORKBUDDY_MCP_OAUTH_REDIRECT_BASE: OAUTH_BASE,
      ...(this.credentialBootstrap ? { WORKBUDDY_AT_REST_ENCRYPTION: AT_REST_POLICY } : {}),
    };
    writeLog('starting daemon:', NODE_RUNTIME, DAEMON_LAUNCHER);
    this.child = spawn(NODE_RUNTIME, [DAEMON_LAUNCHER, '--stdio'], {
      cwd: process.env.WB_WORKSPACE || APP_ROOT,
      env: childEnv,
      stdio: ['pipe', 'pipe', 'pipe', 'pipe', 'pipe'],
      windowsHide: true,
    });
    this.pushCredentialBootstrap();
    this.child.stdout.setEncoding('utf8');
    this.child.stderr.setEncoding('utf8');
    let buffered = '';
    this.child.stdout.on('data', (chunk) => {
      buffered += chunk;
      let newlineAt;
      while ((newlineAt = buffered.indexOf('\n')) >= 0) {
        const line = buffered.slice(0, newlineAt).trim();
        buffered = buffered.slice(newlineAt + 1);
        if (line) this.consumeLine(line);
      }
    });
    this.child.stderr.on('data', (chunk) => {
      for (const line of String(chunk).split(/\r?\n/)) {
        if (!line.trim()) continue;
        if (process.env.WB_DEBUG) writeLog('[daemon]', line.slice(0, 800));
      }
    });
    this.child.on('exit', (code, signal) => {
      writeLog(`daemon exited code=${code} signal=${signal}`);
      this.ready = false;
      for (const entry of this.rawPending.values()) entry.reject(new Error('daemon exited'));
      this.rawPending.clear();
      // 在途 / 排队中的客户端请求必须快速失败，而不是永久挂起；守护进程重连后
      // 渲染层可以重试。
      this.abortPending('daemon exited');
      for (const wake of this.readyWaiters.splice(0)) wake();
      this.child = null;
      setTimeout(() => this.spawnDaemon(), 2000).unref?.();
    });
    this.child.on('error', (err) => writeLog('daemon spawn error:', err.message));
  }

  // 守护进程一旦拉起就尽快投递 at-rest 凭据引导：守护进程的 gate 最多等待 5s，
  // 超时会退回 "unavailable"，之后就无法解密已保存的凭据。
  pushCredentialBootstrap() {
    const bootstrap = this.credentialBootstrap;
    if (!bootstrap) return;
    const id = `bootstrap-${++this.seq}`;
    const expiry = setTimeout(() => {
      if (this.rawPending.delete(id)) writeLog('[CredentialBootstrap] daemon did not acknowledge within 8000ms');
    }, 8000);
    expiry.unref?.();
    this.rawPending.set(id, {
      resolve: (result) => {
        clearTimeout(expiry);
        if (result && result.ok === true && result.policy === bootstrap.policy) {
          writeLog(`[CredentialBootstrap] daemon acknowledged policy=${result.policy}`);
        } else {
          writeLog('[CredentialBootstrap] daemon rejected bootstrap:', JSON.stringify(result));
        }
      },
      reject: (err) => {
        clearTimeout(expiry);
        writeLog('[CredentialBootstrap] delivery failed:', err.message);
      },
    });
    const written = this.writeFrame({
      type: 'rpc-request',
      id,
      channel: AT_REST_CHANNEL,
      args: [bootstrap.payload],
    });
    if (!written) {
      clearTimeout(expiry);
      this.rawPending.delete(id);
      writeLog('[CredentialBootstrap] daemon stdin is not writable');
    }
  }

  writeFrame(frame) {
    if (!this.child?.stdin?.writable) return false;
    try {
      this.child.stdin.write(JSON.stringify(frame) + '\n');
      return true;
    } catch (err) {
      writeLog('daemon write failed:', err.message);
      return false;
    }
  }

  dispatch(channel, args, client, originalId, kind = 'daemon') {
    const id = `wb-${++this.seq}`;
    const frame = { type: 'rpc-request', id, channel, args };
    if (!this.ready) {
      this.queue.push({ frame, client, originalId, channel, kind });
      return;
    }
    this.pending.set(id, { client, originalId, channel, kind });
    if (!this.writeFrame(frame)) {
      this.pending.delete(id);
      client.deliverError(originalId, 'daemon is not running');
    }
  }

  async call(channel, args) {
    if (!this.ready) {
      await new Promise((wake) => this.readyWaiters.push(wake));
    }
    const id = `raw-${++this.seq}`;
    return new Promise((resolve, reject) => {
      this.rawPending.set(id, { resolve, reject });
      if (!this.writeFrame({ type: 'rpc-request', id, channel, args })) {
        this.rawPending.delete(id);
        reject(new Error('daemon is not running'));
      }
    });
  }

  abortPending(message) {
    const inFlight = this.pending.size + this.queue.length;
    if (inFlight > 0) writeLog(`failing ${inFlight} in-flight client request(s): ${message}`);
    for (const entry of this.pending.values()) {
      try {
        if (entry.kind === 'host') {
          entry.client.deliverHostResult(entry.originalId, false, { code: 'DAEMON_EXITED', message });
        } else {
          entry.client.deliverMessage({
            id: entry.originalId,
            type: 'error',
            channel: entry.channel,
            error: { code: -32000, message },
          });
        }
      } catch {}
    }
    this.pending.clear();
    for (const queued of this.queue.splice(0)) {
      try {
        if (queued.kind === 'host') {
          queued.client.deliverHostResult(queued.originalId, false, { code: 'DAEMON_EXITED', message });
        } else {
          queued.client.deliverError(queued.originalId, message);
        }
      } catch {}
    }
  }

  drainQueue() {
    for (const queued of this.queue.splice(0)) {
      this.pending.set(queued.frame.id, queued);
      if (!this.writeFrame(queued.frame)) {
        this.pending.delete(queued.frame.id);
        queued.client.deliverError(queued.originalId, 'daemon is not running');
      }
    }
  }

  consumeLine(line) {
    let frame;
    try {
      // 守护进程的 stdio writer 把 `rpc-response` 帧编码为
      //   {"type":"rpc-response","id":...,"channel":...}\x1f<result-json>\n
      // （header 与 result 以 ASCII US 分隔），其他帧是普通 JSON 行。
      // 这里把两种形态统一成一个对象。
      const separator = line.indexOf('\x1f');
      if (separator >= 0) {
        const header = JSON.parse(line.slice(0, separator));
        const body = line.slice(separator + 1);
        let result;
        try { result = JSON.parse(body); } catch { result = body; }
        frame = { ...header, result };
      } else {
        frame = JSON.parse(line);
      }
    } catch { return; }
    switch (frame.type) {
      case 'ready': {
        this.ready = true;
        writeLog('daemon ready pid=' + frame.pid);
        this.drainQueue();
        for (const wake of this.readyWaiters.splice(0)) wake();
        // Electron 主进程在窗口就绪后会发送该事件；在那之前守护进程只注册内置扩展。
        // 不发送的话常驻的 edge-sync 扩展（设备在线状态 / 云端同步）不会启动，
        // NAS 实例就不会出现在手机端。
        setTimeout(() => {
          this.call('extensions:startupFinished', [])
            .then(() => writeLog('extension startup event dispatched'))
            .catch((err) => writeLog('extension startup event failed:', err.message));
        }, 1200).unref?.();
        return;
      }
      case 'rpc-response':
      case 'rpc-error': {
        const rawEntry = this.rawPending.get(frame.id);
        if (rawEntry) {
          this.rawPending.delete(frame.id);
          if (frame.type === 'rpc-response') rawEntry.resolve(frame.result);
          else rawEntry.reject(new Error(frame.error?.message || 'daemon rpc error'));
          return;
        }
        const entry = this.pending.get(frame.id);
        if (!entry) return;
        this.pending.delete(frame.id);
        if (entry.kind === 'host') {
          if (frame.type === 'rpc-response') entry.client.deliverHostResult(entry.originalId, true, frame.result);
          else entry.client.deliverHostResult(entry.originalId, false, frame.error);
        } else if (frame.type === 'rpc-response') {
          entry.client.deliverMessage({
            id: entry.originalId,
            type: 'response',
            channel: frame.channel ?? entry.channel,
            result: frame.result,
          });
        } else {
          if (process.env.WB_DEBUG) writeLog('daemon rpc error', String(frame.channel ?? entry.channel), String(frame.error?.message || '').slice(0, 200));
          entry.client.deliverMessage({
            id: entry.originalId,
            type: 'error',
            channel: frame.channel ?? entry.channel,
            error: frame.error ?? { code: -32000, message: 'daemon error' },
          });
        }
        return;
      }
      case 'rpc-event': {
        const envelope = {
          id: randomUUID(),
          type: 'event',
          channel: frame.channel,
          result: frame.result,
        };
        for (const client of this.clients) client.deliverMessage(envelope);
        for (const client of this.hostClients) client.deliverHostEvent(envelope);
        return;
      }
      case 'rpc-request':
        this.answerHostRequest(frame);
        return;
      default:
        return;
    }
  }

  answerHostRequest(frame) {
    const channel = String(frame.channel || '');
    let result = null;
    switch (channel) {
      case 'desktopHost:resolveProxy': {
        const arg = Array.isArray(frame.args) ? frame.args[0] : frame.args;
        result = resolvePacRule(arg && typeof arg === 'object' ? arg.targetUrl : '');
        break;
      }
      case 'desktopHost:tencentDocsEngineOriginChanged':
      case 'desktopHost:monitorReportMetric':
      case 'desktopHost:monitorApplyRendererSessionId':
      case 'desktopHost:monitorRecordMarketPageLoad':
      case 'desktopHost:monitorRecordFirstResponse':
      case 'desktopHost:monitorRecordMessageDisplay':
      case 'desktopHost:monitorReportImTraces':
      case 'desktopHost:monitorReportPromptDone':
      case 'desktopHost:monitorReportPromptForwarding':
      case 'desktopHost:monitorReportPromptTrace':
      case 'desktopHost:monitorStoreSessionCreateTiming':
      case 'desktopHost:scheduledTaskArtifactNotification':
      case 'desktopHost:taskCompletedNotification':
      case 'desktopHost:taskPendingNotification':
      case 'desktopHost:taskFailedNotification':
      case 'desktopHost:getKerberosProxyStatus':
      case 'desktopHost:getTuringDeviceToken':
      case 'desktopHost:setActiveLocalTaskCount':
        result = null;
        break;
      case 'desktopHost:getMachineId':
        result = this.machineId;
        break;
      case 'desktopHost:getEffectiveProxyMode':
        // 'none' 让守护进程把 PAC 解析短路为 DIRECT。
        result = 'none';
        break;
      case 'desktopHost:getPickedWorkspaceDirs':
        result = [];
        break;
      case 'desktopHost:getAutoLaunchEnabled':
        result = false;
        break;
      case 'desktopHost:setAutoLaunchEnabled':
        result = null;
        break;
      default:
        writeLog('unhandled host rpc-request:', channel, JSON.stringify(frame.args ?? []).slice(0, 300));
        result = null;
    }
    this.writeFrame({ type: 'rpc-response', id: frame.id, result });
  }
}

// ============================================================================
// 8. 会话事件订阅聚合
// ============================================================================
// 桌面主进程会聚合渲染层的订阅负载（{event, active, conversationId}），并转发
// 规范化形式（{event, activeConversationIds}）给守护进程。缺少这一层时渲染层的
// 订阅调用会被拒绝，消息发送永远不会开始。
class ConversationSubscriptions {
  constructor(link) {
    this.link = link;
    this.states = new Map();
    this.syncChain = Promise.resolve();
  }

  stateOf(client) {
    let state = this.states.get(client);
    if (!state) {
      state = { requestUpdates: new Set(), currentIds: new Set(), currentReported: false, listChanged: false };
      this.states.set(client, state);
    }
    return state;
  }

  async update(client, value) {
    if (!value || typeof value !== 'object' || typeof value.active !== 'boolean') {
      throw new Error('invalid conversation event subscription');
    }
    const state = this.stateOf(client);
    if (value.event === 'listChanged') {
      state.listChanged = value.active;
    } else if (value.event === 'current') {
      const ids = Array.isArray(value.conversationIds)
        ? value.conversationIds
        : (typeof value.conversationId === 'string' ? [value.conversationId] : null);
      if (!ids || !ids.every((id) => typeof id === 'string')) {
        throw new Error('invalid conversation event subscription');
      }
      state.currentReported = true;
      if (value.active && ids.length > 0) state.currentIds = new Set(ids);
      else state.currentIds.clear();
    } else if (value.event === 'requestUpdate') {
      if (typeof value.conversationId !== 'string') {
        throw new Error('invalid conversation event subscription');
      }
      if (value.active) state.requestUpdates.add(value.conversationId);
      else state.requestUpdates.delete(value.conversationId);
    } else {
      throw new Error('invalid conversation event subscription');
    }
    await this.sync();
  }

  remove(client) {
    this.states.delete(client);
    return this.sync();
  }

  sync() {
    const run = () => this.reconcile();
    this.syncChain = this.syncChain.then(run, run);
    return this.syncChain;
  }

  async reconcile() {
    const activeIds = new Set();
    const currentIds = new Set();
    let listChanged = false;
    let currentReported = false;
    for (const state of this.states.values()) {
      for (const id of state.requestUpdates) activeIds.add(id);
      for (const id of state.currentIds) currentIds.add(id);
      listChanged = listChanged || state.listChanged;
      currentReported = currentReported || state.currentReported;
    }
    for (const id of currentIds) activeIds.add(id);
    const channel = 'wb:internal:conversation-event-subscription';
    const jobs = [
      this.link.call(channel, [{ event: 'requestUpdate', activeConversationIds: [...activeIds] }]),
      this.link.call(channel, [{ event: 'listChanged', active: listChanged }]),
    ];
    if (currentReported) {
      jobs.push(this.link.call(channel, [{ event: 'current', currentConversationIds: [...currentIds] }]));
    }
    await Promise.all(jobs);
  }
}

// ============================================================================
// 9. 浏览器侧通道（每个页面 / MessagePort 一个）
// ============================================================================
class BrowserChannel {
  constructor(ws) {
    this.ws = ws;
    this.sessionId = 'local-daemon-' + randomUUID();
  }

  transmit(payload) {
    if (this.ws.readyState === 1) this.ws.send(JSON.stringify(payload));
  }

  deliverMessage(json) {
    if (json && typeof json === 'object' && 'result' in json) {
      json.result = rewriteExtensionUrls(json.result, this.origin);
    }
    this.transmit({ sessionId: this.sessionId, kind: 'message', json });
  }

  deliverError(id, message) {
    this.deliverMessage({ id, type: 'error', error: { code: -32000, message } });
  }

  deliverHostResult(id, ok, value) {
    if (ok) value = rewriteExtensionUrls(value, this.origin);
    this.transmit({ kind: 'hostResult', id, ok, ...(ok ? { result: value } : { error: value }) });
  }

  deliverHostEvent(envelope) {
    if (envelope && typeof envelope === 'object' && 'result' in envelope) {
      envelope.result = rewriteExtensionUrls(envelope.result, this.origin);
    }
    this.transmit({ kind: 'hostEvent', envelope });
  }
}

const daemonLink = new DaemonLink();
const subscriptions = new ConversationSubscriptions(daemonLink);
const wsServer = new WebSocketServer({ noServer: true });

// ============================================================================
// 10. 鉴权辅助
// ============================================================================
function hasValidToken(req, url) {
  if (!AUTH_TOKEN) return false;
  if (url.searchParams.get('token') === AUTH_TOKEN) return true;
  const cookieHeader = req.headers.cookie || '';
  return cookieHeader.split(';').some((part) => part.trim() === `workbuddy_token=${AUTH_TOKEN}`);
}

// 浏览器发起的跨站请求 / WS 握手一律拒绝；没有 Origin 头的请求（curl、node、
// 同源 GET）只要 token 校验通过就放行。
function isOriginAllowed(req) {
  const origin = req.headers.origin;
  if (!origin) return true;
  try {
    const parsed = new URL(origin);
    if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') return false;
    const host = req.headers.host || '';
    if (parsed.host === host) return true;
    return ['127.0.0.1', 'localhost', '[::1]'].includes(parsed.hostname);
  } catch { return false; }
}

// ============================================================================
// 11. MCP OAuth 回调桥
// ============================================================================
// 外部 OAuth 提供方会把浏览器重定向到
//   <OAUTH_BASE>/<server-id>/oauth/callback?state=...&code=...
// 重定向基址归守护进程所有（见 WORKBUDDY_MCP_OAUTH_REDIRECT_BASE），由它校验
// state 并换取 code。本适配层路由是唯一免 token 的写入类端点：它只把 URL 转发
// 给守护进程 RPC，并渲染静态结果页（不重定向、不回显、不记录查询参数）。
const MAX_URL = 8192;
const BODY_LIMIT = 24576;
const RPC_TIMEOUT = 15000;
const OAUTH_CALLBACK_PATH_RE = /^\/_wb\/([^/]+)\/oauth\/callback$/;
const OAUTH_CALLBACK_RPC = 'mcp:handleExternalOAuthCallback';
const DEFAULT_PAGE_CSP = "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'";
const MANUAL_PAGE_CSP = "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'";

function parseOAuthCallbackPath(pathname) {
  const match = OAUTH_CALLBACK_PATH_RE.exec(pathname);
  if (!match) return null;
  const raw = match[1];
  if (!raw || raw.length > 256 || raw === '.' || raw === '..') return null;
  if (/%(?:2f|5c|00|0a|0d)/i.test(raw)) return null;
  let id;
  try { id = decodeURIComponent(raw); } catch { return null; }
  if (!id || id.length > 256 || id === '.' || id === '..' || id.includes('/') || /[\u0000-\u001f\u007f]/.test(id)) return null;
  return { raw, id };
}

function withTimeout(promise, ms, label) {
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => {
      const err = new Error(`${label} timed out`);
      err.code = 'ETIMEDOUT';
      reject(err);
    }, ms);
    timer.unref?.();
    Promise.resolve(promise).then(
      (value) => { clearTimeout(timer); resolve(value); },
      (err) => { clearTimeout(timer); reject(err); }
    );
  });
}

async function invokeExternalOAuthCallback(callbackUrl) {
  if (!daemonLink.ready) return { state: 'not_ready', result: null };
  try {
    const result = await withTimeout(
      daemonLink.call(OAUTH_CALLBACK_RPC, [{ url: callbackUrl }]),
      RPC_TIMEOUT,
      'oauth callback rpc'
    );
    return { state: 'done', result };
  } catch (err) {
    return { state: err && err.code === 'ETIMEDOUT' ? 'timeout' : 'rpc_error', result: null };
  }
}

function describeOAuthOutcome(invocation) {
  if (invocation.state === 'not_ready') {
    return { outcome: 'not_ready', status: 503, ok: false, title: '服务尚未就绪', message: 'WorkBuddy 服务仍在启动，请稍候片刻重新打开当前回调地址，或回到 WorkBuddy 重新发起授权。' };
  }
  if (invocation.state !== 'done') {
    return { outcome: invocation.state, status: 502, ok: false, title: '授权回调处理失败', message: '本机 WorkBuddy 授权服务暂时无法响应，请稍后在 WorkBuddy 中重新发起授权。' };
  }
  const result = invocation.result;
  if (!result || typeof result !== 'object' || result.matched !== true) {
    return { outcome: 'invalid_callback', status: 404, ok: false, title: '回调地址无效', message: '该地址不是有效的 MCP 授权回调地址，请回到 WorkBuddy 重新发起授权。' };
  }
  if (result.success === true) {
    return { outcome: 'success', status: 200, ok: true, title: '授权成功', message: '已完成授权，请返回 WorkBuddy 窗口继续使用。可以关闭此页面。' };
  }
  const rawError = typeof result.error === 'string' ? result.error : '';
  let outcome = 'failed';
  let message = '授权未完成，请回到 WorkBuddy 重新发起授权。';
  if (rawError === '没有进行中的授权') {
    outcome = 'no_pending';
    message = '没有找到进行中的授权（可能已过期或已处理），请回到 WorkBuddy 重新发起授权。';
  } else if (rawError === 'Unknown OAuth state') {
    outcome = 'bad_state';
    message = '授权状态校验失败（state 不匹配或已过期），请回到 WorkBuddy 重新发起授权。';
  } else if (/^(?:access_denied|user_denied|denied)\b/i.test(rawError) || /denied|rejected/i.test(rawError)) {
    outcome = 'denied';
    message = '授权已被取消或拒绝，请回到 WorkBuddy 重新发起授权。';
  } else if (/缺少 code|missing code/i.test(rawError)) {
    outcome = 'missing_code';
    message = '回调缺少授权码，请回到 WorkBuddy 重新发起授权。';
  }
  return { outcome, status: 400, ok: false, title: '授权未完成', message };
}

function escapeHtmlText(value) {
  return String(value).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}

const OAUTH_PAGE_STYLE = `
*{box-sizing:border-box}
body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;background:#f2f4f8;color:#1f2329;font:15px/1.65 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Hiragino Sans GB","Microsoft YaHei",sans-serif}
.card{width:min(560px,calc(100vw - 32px));background:#fff;border:1px solid #e3e6ec;border-radius:14px;padding:28px 30px 24px;box-shadow:0 8px 28px rgba(31,35,41,.08)}
.badge{display:inline-flex;align-items:center;justify-content:center;width:40px;height:40px;border-radius:50%;font-size:20px;font-weight:700;margin-bottom:14px}
.ok .badge{background:#e8f7ee;color:#1a8f4c}
.fail .badge{background:#fdecec;color:#c43b3b}
h1{font-size:20px;line-height:1.4;margin:0 0 8px}
p{margin:0 0 10px}
.sub{color:#4e5969}
.hint{color:#6b7280;font-size:13px;margin-top:16px}
code{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:12.5px;background:#f2f3f5;padding:1px 5px;border-radius:4px;word-break:break-all}
label{display:block;font-weight:600;margin:16px 0 6px}
textarea{width:100%;resize:vertical;min-height:104px;padding:10px 12px;border:1px solid #cfd5df;border-radius:8px;font:13px/1.5 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;color:#1f2329;background:#fff}
textarea:focus{outline:2px solid #2f6fed33;border-color:#2f6fed}
button{margin-top:12px;padding:9px 18px;border:0;border-radius:8px;background:#2f6fed;color:#fff;font-size:14px;font-weight:600;cursor:pointer}
button:hover{background:#245dd3}
.err{color:#c43b3b;background:#fdecec;border:1px solid #f6c9c9;border-radius:8px;padding:8px 10px;margin:12px 0 0;font-size:13.5px}
.foot{margin-top:18px;padding-top:12px;border-top:1px solid #eef0f3;color:#86909c;font-size:12px}
`;

function renderOAuthResultPage(info) {
  const cls = info.ok ? 'ok' : 'fail';
  const symbol = info.ok ? '✓' : '!';
  return `<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="referrer" content="no-referrer">
<title>${escapeHtmlText(info.title)} · WorkBuddy MCP 授权</title>
<style>${OAUTH_PAGE_STYLE}</style>
</head>
<body>
<main class="card ${cls}">
<div class="badge" aria-hidden="true">${symbol}</div>
<h1>${escapeHtmlText(info.title)}</h1>
<p class="sub">${escapeHtmlText(info.message)}</p>
<div class="foot">WorkBuddy · MCP 授权回调（本页面不会自动跳转，也不会显示或记录授权码）</div>
</main>
</body>
</html>`;
}

function renderManualCallbackPage(errorMessage) {
  const errorHtml = errorMessage ? `<p class="err">${escapeHtmlText(errorMessage)}</p>` : '';
  return `<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="referrer" content="no-referrer">
<title>手动完成 MCP 授权回调 · WorkBuddy</title>
<style>${OAUTH_PAGE_STYLE}</style>
</head>
<body>
<main class="card">
<h1>手动完成 MCP 授权回调</h1>
<p class="sub">仅当授权完成后浏览器无法自动打开回调页时使用：把浏览器地址栏中完整回调地址（<code>…/_wb/&lt;id&gt;/oauth/callback?…</code>，或回环回退的 <code>http://127.0.0.1:&lt;端口&gt;/oauth/callback?…</code>）粘贴到下面并提交。</p>
${errorHtml}
<form method="post" action="/_wb/mcp-callback" autocomplete="off">
<label for="url">回调地址（包含 state 与 code 参数）</label>
<textarea id="url" name="url" rows="5" maxlength="${MAX_URL}" required spellcheck="false" autocomplete="off" autocapitalize="off" placeholder="http://…/_wb/&lt;id&gt;/oauth/callback?state=…&amp;code=…  或  http://127.0.0.1:&lt;端口&gt;/oauth/callback?state=…&amp;code=…"></textarea>
<button type="submit">提交授权回调</button>
</form>
<p class="hint">本页面不会回显或记录你粘贴的地址内容；提交后由本机 WorkBuddy 服务校验 state 并完成换取凭据。</p>
<div class="foot">WorkBuddy · MCP 授权回调</div>
</main>
</body>
</html>`;
}

function sendHtmlNoStore(res, status, html, extraHeaders = {}) {
  res.writeHead(status, {
    'Content-Type': 'text/html; charset=utf-8',
    'Cache-Control': 'no-store, no-cache, must-revalidate, max-age=0',
    'Pragma': 'no-cache',
    'Referrer-Policy': 'no-referrer',
    'X-Content-Type-Options': 'nosniff',
    'X-Frame-Options': 'DENY',
    'Content-Security-Policy': DEFAULT_PAGE_CSP,
    ...extraHeaders,
  });
  res.end(html);
}

async function handleOAuthCallbackGet(req, res, url, parsed) {
  if (req.method !== 'GET') {
    sendHtmlNoStore(res, 405, renderOAuthResultPage({ ok: false, title: '请求方法不允许', message: '该回调地址仅支持 GET 请求。' }), { Allow: 'GET' });
    return;
  }
  if ((req.url || '').length > MAX_URL) {
    sendHtmlNoStore(res, 414, renderOAuthResultPage({ ok: false, title: '回调地址过长', message: '授权回调地址超出允许的长度，请回到 WorkBuddy 重新发起授权。' }));
    return;
  }
  const callbackUrl = `${OAUTH_BASE}/${parsed.raw}/oauth/callback${url.search || ''}`;
  if (callbackUrl.length > MAX_URL) {
    sendHtmlNoStore(res, 414, renderOAuthResultPage({ ok: false, title: '回调地址过长', message: '授权回调地址超出允许的长度，请回到 WorkBuddy 重新发起授权。' }));
    return;
  }
  const outcome = describeOAuthOutcome(await invokeExternalOAuthCallback(callbackUrl));
  writeLog(`oauth callback id=${JSON.stringify(parsed.id).slice(0, 140)} outcome=${outcome.outcome}`);
  sendHtmlNoStore(res, outcome.status, renderOAuthResultPage(outcome));
}

function parseCallbackTarget(raw) {
  const text = String(raw || '').trim();
  if (!text || text.length > MAX_URL) return null;
  let parsedUrl;
  try { parsedUrl = new URL(text); } catch { return null; }
  if (parsedUrl.protocol !== 'http:' && parsedUrl.protocol !== 'https:') return null;
  if (parsedUrl.username || parsedUrl.password) return null;
  // 守护进程的回环回退形态（当提供方拒绝 http deep-link redirect_uri 时使用）：
  // http://127.0.0.1:<random port>/oauth/callback?state&code —— 浏览器访问不到 NAS
  // 的回环监听端口，所以这里只允许回环地址 + 固定路径，由适配层代为转发。
  if (parsedUrl.pathname === '/oauth/callback') {
    if (parsedUrl.protocol !== 'http:') return null;
    const hostname = parsedUrl.hostname.toLowerCase();
    if (hostname !== '127.0.0.1' && hostname !== 'localhost') return null;
    const port = Number(parsedUrl.port);
    if (!Number.isInteger(port) || port < 1 || port > 65535) return null;
    return { kind: 'loopback', port, search: parsedUrl.search || '' };
  }
  const parsed = parseOAuthCallbackPath(parsedUrl.pathname);
  if (!parsed) return null;
  return { kind: 'deep', raw: parsed.raw, id: parsed.id, search: parsedUrl.search || '' };
}

function forwardLoopbackOAuthCallback(target) {
  return new Promise((resolve) => {
    let settled = false;
    const finish = (result) => { if (!settled) { settled = true; resolve(result); } };
    let request;
    try {
      request = http.request({
        host: '127.0.0.1',
        port: target.port,
        method: 'GET',
        path: `/oauth/callback${target.search}`,
        headers: { Host: `127.0.0.1:${target.port}`, Accept: 'text/html' },
        timeout: RPC_TIMEOUT,
      }, (response) => {
        const status = response.statusCode || 0;
        response.resume();
        response.on('end', () => finish({ state: 'done', status }));
        response.on('error', () => finish({ state: 'error', status }));
      });
    } catch {
      finish({ state: 'error', status: 0 });
      return;
    }
    request.on('timeout', () => { request.destroy(new Error('timeout')); });
    request.on('error', () => finish({ state: 'error', status: 0 }));
    request.end();
  });
}

function describeLoopbackOutcome(invocation) {
  if (invocation.state === 'done' && invocation.status === 200) {
    return { outcome: 'success', status: 200, ok: true, title: '授权成功', message: '已完成授权，请返回 WorkBuddy 窗口继续使用。可以关闭此页面。' };
  }
  if (invocation.state === 'done' && invocation.status === 400) {
    return { outcome: 'failed', status: 400, ok: false, title: '授权未完成', message: '本地授权回调校验未通过（可能已过期或已处理），请回到 WorkBuddy 重新发起授权。' };
  }
  return { outcome: 'error', status: 502, ok: false, title: '授权回调处理失败', message: '无法连接本机授权回调端口（可能授权已过期或服务已重启），请回到 WorkBuddy 重新发起授权。' };
}

function readLimitedBody(req, limit) {
  return new Promise((resolve, reject) => {
    const chunks = [];
    let size = 0;
    let tooLarge = false;
    req.on('data', (chunk) => {
      size += chunk.length;
      if (size > limit) { tooLarge = true; chunks.length = 0; return; }
      chunks.push(chunk);
    });
    req.on('end', () => {
      if (tooLarge) {
        const err = new Error('body too large');
        err.code = 'ETOLARGE';
        reject(err);
        return;
      }
      resolve(Buffer.concat(chunks));
    });
    req.on('error', reject);
  });
}

async function handleManualCallbackPost(req, res) {
  let body;
  try {
    body = await readLimitedBody(req, BODY_LIMIT);
  } catch (err) {
    sendHtmlNoStore(res, 413, renderManualCallbackPage('提交的内容过大，请只粘贴授权回调地址。'), { 'Content-Security-Policy': MANUAL_PAGE_CSP });
    return;
  }
  let pastedUrl = '';
  const contentType = String(req.headers['content-type'] || '').toLowerCase();
  try {
    if (contentType.includes('application/json')) {
      const obj = JSON.parse(body.toString('utf8'));
      pastedUrl = typeof obj?.url === 'string' ? obj.url : '';
    } else {
      pastedUrl = new URLSearchParams(body.toString('utf8')).get('url') || '';
    }
  } catch {
    pastedUrl = '';
  }
  const parsed = parseCallbackTarget(pastedUrl);
  const manualHeaders = { 'Content-Security-Policy': MANUAL_PAGE_CSP };
  if (!parsed) {
    writeLog('oauth manual callback outcome=invalid_url');
    sendHtmlNoStore(res, 400, renderManualCallbackPage('粘贴的地址不是有效的 MCP 授权回调地址（需为 http/https，路径为 /_wb/<id>/oauth/callback，或回环回退地址 http://127.0.0.1:<端口>/oauth/callback）。'), manualHeaders);
    return;
  }
  let outcome;
  if (parsed.kind === 'loopback') {
    outcome = describeLoopbackOutcome(await forwardLoopbackOAuthCallback(parsed));
    writeLog(`oauth manual callback loopback outcome=${outcome.outcome}`);
  } else {
    const callbackUrl = `${OAUTH_BASE}/${parsed.raw}/oauth/callback${parsed.search}`;
    outcome = describeOAuthOutcome(await invokeExternalOAuthCallback(callbackUrl));
    writeLog(`oauth manual callback id=${JSON.stringify(parsed.id).slice(0, 140)} outcome=${outcome.outcome}`);
  }
  sendHtmlNoStore(res, outcome.status, renderOAuthResultPage(outcome));
}

// ============================================================================
// 12. 入口页与 HTTP 服务
// ============================================================================
async function serveIndex(res, withCookie) {
  let html = await fsp.readFile(path.join(UI_ROOT, 'index.html'), 'utf8');
  // 注入真实的 profile configDir，避免 shim.js 把 /data/.workbuddy 写死。
  const configLiteral = JSON.stringify(PROFILE_DIR).replace(/</g, '\\u003c');
  const logFolderLiteral = JSON.stringify(LOG_FOLDER).replace(/</g, '\\u003c');
  const shim = `<script>window.__WB_CONFIG_DIR__=${configLiteral};window.__WB_LOG_DIR__=${logFolderLiteral};</script>\n  <script src="/_wb/shim.js"></script>`;
  if (html.includes('<head>')) html = html.replace('<head>', `<head>\n  ${shim}`);
  else html = shim + html;
  const headers = { 'Content-Type': MIME_TYPES['.html'], 'Cache-Control': 'no-store' };
  if (withCookie && AUTH_TOKEN) {
    headers['Set-Cookie'] = `workbuddy_token=${encodeURIComponent(AUTH_TOKEN)}; Path=/; HttpOnly; SameSite=Lax`;
  }
  res.writeHead(200, headers);
  res.end(html);
}

const httpServer = http.createServer(async (req, res) => {
  let url;
  try {
    url = new URL(req.url || '/', `http://${req.headers.host || 'localhost'}`);
  } catch {
    res.writeHead(400, { 'Content-Type': 'text/plain; charset=utf-8' });
    res.end('bad request');
    return;
  }
  // <token>/ 前缀入口：剥离首段 token，并在返回入口页时下发 HttpOnly cookie。
  let entryToken = false;
  if (AUTH_TOKEN) {
    const parts = url.pathname.split('/');
    let firstSegment = '';
    try { firstSegment = decodeURIComponent(parts[1] || ''); } catch {}
    if (firstSegment === AUTH_TOKEN) {
      entryToken = true;
      const rest = url.pathname.slice(('/' + parts[1]).length);
      url.pathname = rest && rest.startsWith('/') ? rest : '/' + rest;
    }
  }
  if (url.pathname === '/_wb/health') {
    res.writeHead(200, { 'Content-Type': 'application/json' });
    res.end(JSON.stringify({ ok: true, ready: daemonLink.ready }));
    return;
  }
  // 外部 OAuth 回调是顶层浏览器导航，不会携带 WorkBuddy token/cookie（OAuth 提供方
  // 只认识 redirect_uri）。该路由故意免 token，但严格限制为 /_wb/<id>/oauth/callback
  // 这一种路径形态；state 校验与 code 换取由守护进程完成。
  if (url.pathname.startsWith('/_wb/') && (OAUTH_CALLBACK_PATH_RE.test(url.pathname) || url.pathname.includes('/oauth/callback'))) {
    const parsedCallback = parseOAuthCallbackPath(url.pathname);
    if (!parsedCallback) {
      sendHtmlNoStore(res, 404, renderOAuthResultPage({ ok: false, title: '回调地址无效', message: '该地址不是有效的 MCP 授权回调地址，请回到 WorkBuddy 重新发起授权。' }));
      return;
    }
    await handleOAuthCallbackGet(req, res, url, parsedCallback);
    return;
  }
  if (!entryToken && !hasValidToken(req, url)) {
    res.writeHead(401, { 'Content-Type': 'text/plain; charset=utf-8' });
    res.end('unauthorized — open WorkBuddy from the fnOS desktop entry');
    return;
  }
  // 前端诊断上报：浏览器端捕获的 toast/异常原文写入 adapter.log，便于排查
  // 只在用户设备上出现的渲染层错误（如 “t.list is not a function”）。
  if (url.pathname === '/_wb/diag') {
    if (req.method !== 'POST') {
      res.writeHead(405, { Allow: 'POST' });
      res.end('method not allowed');
      return;
    }
    if (!isOriginAllowed(req)) {
      res.writeHead(403);
      res.end('cross-origin request rejected');
      return;
    }
    try {
      const raw = await readLimitedBody(req, 32 * 1024);
      let parsed;
      try { parsed = JSON.parse(raw.toString('utf8')); }
      catch { parsed = { kind: 'unparsed', raw: raw.toString('utf8').slice(0, 4000) }; }
      writeLog('frontend-diag', JSON.stringify(parsed).slice(0, 12000));
      res.writeHead(204);
      res.end();
    } catch (err) {
      const tooLarge = err && err.code === 'ETOLARGE';
      res.writeHead(tooLarge ? 413 : 400);
      res.end(tooLarge ? 'too large' : 'bad request');
    }
    return;
  }
  if (url.pathname === '/_wb/mcp-callback') {
    if (req.method === 'GET') {
      const headers = { 'Content-Security-Policy': MANUAL_PAGE_CSP };
      if (AUTH_TOKEN) headers['Set-Cookie'] = `workbuddy_token=${encodeURIComponent(AUTH_TOKEN)}; Path=/; HttpOnly; SameSite=Lax`;
      sendHtmlNoStore(res, 200, renderManualCallbackPage(''), headers);
      return;
    }
    if (req.method === 'POST') {
      await handleManualCallbackPost(req, res);
      return;
    }
    sendHtmlNoStore(res, 405, renderOAuthResultPage({ ok: false, title: '请求方法不允许', message: '该页面仅支持 GET 或 POST 请求。' }), { Allow: 'GET, POST' });
    return;
  }
  if (url.pathname === '/_wb/shim.js') {
    try {
      const js = await fsp.readFile(SHIM_FILE);
      res.writeHead(200, { 'Content-Type': MIME_TYPES['.js'], 'Cache-Control': 'no-store' });
      res.end(js);
    } catch (err) {
      res.writeHead(500); res.end(String(err));
    }
    return;
  }
  if (url.pathname.startsWith('/_wb/ext/')) {
    if (req.method !== 'GET' && req.method !== 'HEAD') {
      res.writeHead(405, { Allow: 'GET, HEAD' });
      res.end('method not allowed');
      return;
    }
    const rest = url.pathname.slice('/_wb/ext/'.length);
    const slash = rest.indexOf('/');
    if (slash <= 0) {
      res.writeHead(404); res.end('not found'); return;
    }
    let extId;
    let relPath;
    try {
      extId = decodeURIComponent(rest.slice(0, slash));
      relPath = decodeURIComponent(rest.slice(slash + 1));
    } catch {
      res.writeHead(400); res.end('bad request'); return;
    }
    if (!EXT_ID_RE.test(extId) || !relPath || relPath.includes('\0') || relPath.includes('\\')) {
      res.writeHead(404); res.end('not found'); return;
    }
    let served = false;
    for (const root of EXT_ASSET_ROOTS) {
      try {
        const realRoot = await fsp.realpath(path.join(root, extId));
        const candidate = path.resolve(realRoot, relPath);
        if (!candidate.startsWith(realRoot + path.sep)) continue;
        const realFile = await fsp.realpath(candidate);
        if (!realFile.startsWith(realRoot + path.sep)) continue;
        const fileStat = await fsp.stat(realFile);
        if (!fileStat.isFile()) continue;
        await serveStaticAsset(req, res, realFile, fileStat, 'ext');
        served = true;
        break;
      } catch {}
    }
    if (!served) {
      res.writeHead(404); res.end('not found');
    }
    return;
  }
  if (url.pathname === '/' || url.pathname === '/index.html') {
    try { await serveIndex(res, entryToken); } catch (err) { res.writeHead(500); res.end(String(err)); }
    return;
  }
  let relativePath;
  try {
    relativePath = decodeURIComponent(url.pathname).replace(/^\/+/, '');
  } catch {
    res.writeHead(400, { 'Content-Type': 'text/plain; charset=utf-8' });
    res.end('bad request');
    return;
  }
  if (relativePath.includes('\0')) {
    res.writeHead(400, { 'Content-Type': 'text/plain; charset=utf-8' });
    res.end('bad request');
    return;
  }
  const rendererRoot = path.resolve(UI_ROOT);
  const requestedFile = path.resolve(rendererRoot, relativePath);
  if (!requestedFile.startsWith(rendererRoot + path.sep) && requestedFile !== rendererRoot) {
    res.writeHead(403); res.end('forbidden'); return;
  }
  try {
    // 解析符号链接并确认真实目标仍在 renderer/ 目录内。
    const realFile = await fsp.realpath(requestedFile);
    if (realFile !== UI_REAL_ROOT && !realFile.startsWith(UI_REAL_ROOT + path.sep)) {
      res.writeHead(403); res.end('forbidden'); return;
    }
    const fileStat = await fsp.stat(realFile);
    if (fileStat.isFile()) {
      await serveStaticAsset(req, res, realFile, fileStat, 'renderer');
      return;
    }
  } catch {}
  // 无扩展名的路由回退到入口页（SPA fallback）。
  if (!path.extname(url.pathname)) {
    try { await serveIndex(res, entryToken); return; } catch {}
  }
  res.writeHead(404); res.end('not found');
});

httpServer.on('upgrade', (req, socket, head) => {
  let url;
  try {
    url = new URL(req.url || '/', `http://${req.headers.host || 'localhost'}`);
  } catch {
    socket.write('HTTP/1.1 400 Bad Request\r\n\r\n');
    socket.destroy();
    return;
  }
  if (!isOriginAllowed(req) || !hasValidToken(req, url)) {
    socket.write('HTTP/1.1 401 Unauthorized\r\n\r\n');
    socket.destroy();
    return;
  }
  if (url.pathname !== '/_wb/ws') {
    socket.write('HTTP/1.1 404 Not Found\r\n\r\n');
    socket.destroy();
    return;
  }
  wsServer.handleUpgrade(req, socket, head, (ws) => wsServer.emit('connection', ws, req));
});

// ============================================================================
// 13. WebSocket 会话处理
// ============================================================================
wsServer.on('connection', (ws, req) => {
  const url = new URL(req.url || '/', `http://localhost`);
  const hostMode = url.searchParams.get('mode') === 'host';
  const client = new BrowserChannel(ws);
  if (req.headers.origin) {
    try {
      const parsedOrigin = new URL(req.headers.origin);
      if (parsedOrigin.protocol === 'http:' || parsedOrigin.protocol === 'https:') {
        client.origin = parsedOrigin.origin;
      }
    } catch {}
  }
  if (!client.origin && req.headers.host) {
    client.origin = `http://${req.headers.host}`;
  }
  if (hostMode) {
    daemonLink.hostClients.add(client);
  } else {
    daemonLink.clients.add(client);
    client.transmit({ sessionId: client.sessionId, kind: 'open' });
  }
  writeLog(`ws connected mode=${hostMode ? 'host' : 'transport'} session=${client.sessionId}`);
  ws.on('message', (data) => {
    let msg;
    try { msg = JSON.parse(String(data)); } catch { return; }
    if (!msg || typeof msg !== 'object') return;
    if (msg.kind === 'close') { ws.close(); return; }
    if (msg.kind === 'message') {
      const frame = msg.json ?? msg.text;
      let envelope;
      try { envelope = typeof frame === 'string' ? JSON.parse(frame) : frame; } catch { return; }
      if (!envelope || envelope.type !== 'request') return;
      if (process.env.WB_DEBUG) writeLog('transport request', String(envelope.channel || '').slice(0, 120));
      if (isBridgeNoop(envelope.channel)) {
        client.deliverMessage({ id: envelope.id, type: 'response', channel: envelope.channel, result: undefined });
        return;
      }
      const local = lookupLocalReply(envelope.channel);
      if (local.hit) {
        client.deliverMessage({ id: envelope.id, type: 'response', channel: envelope.channel, result: local.value });
        return;
      }
      if (envelope.channel === 'wb:internal:conversation-event-subscription') {
        const value = Array.isArray(envelope.args) ? envelope.args[0] : undefined;
        subscriptions.update(client, value).then(() => {
          client.deliverMessage({ id: envelope.id, type: 'response', channel: envelope.channel, result: undefined });
        }).catch((err) => {
          client.deliverMessage({
            id: envelope.id,
            type: 'error',
            channel: envelope.channel,
            error: { code: -32602, message: err.message || 'invalid conversation event subscription' },
          });
        });
        return;
      }
      const normalized = normalizeWorkspaceArgs(envelope.channel, envelope.args);
      if (typeof envelope.channel === 'string' && envelope.channel.startsWith('workspace:')) {
        writeLog('workspace request', envelope.channel, JSON.stringify(normalized).slice(0, 500));
      }
      daemonLink.dispatch(envelope.channel, normalized, client, envelope.id, 'daemon');
      return;
    }
    if (msg.kind === 'hostInvoke') {
      const inner = msg.channel;
      const ctx = buildHostInvokeContext(rewriteWorkspacePaths(msg.context));
      const args = normalizeWorkspaceArgs(inner, msg.args);
      if (isBridgeNoop(inner)) {
        client.deliverHostResult(msg.id, true, undefined);
        return;
      }
      const localHost = lookupLocalReply(inner);
      if (localHost.hit) {
        client.deliverHostResult(msg.id, true, localHost.value);
        return;
      }
      if (typeof inner === 'string' && inner.startsWith('workspace:')) {
        const ctxJson = JSON.stringify(ctx);
        writeLog('workspace hostInvoke', inner, 'ctx=', (ctxJson === undefined ? 'undefined' : ctxJson).slice(0, 300), 'args=', JSON.stringify(args).slice(0, 500));
      }
      if (inner === 'wb:internal:conversation-event-subscription') {
        subscriptions.update(client, args[0]).then(() => {
          client.deliverHostResult(msg.id, true, undefined);
        }).catch((err) => {
          client.deliverHostResult(msg.id, false, { code: 'INVALID_ARGUMENT', message: err.message || 'invalid conversation event subscription' });
        });
        return;
      }
      // 与桌面主进程一致：带命名空间的 SDK 通道走守护进程的 `wb:invoke` 方法通道，
      // 其余直接作为普通 RPC。
      if (typeof inner === 'string' && inner.startsWith('wb:')) {
        daemonLink.dispatch('wb:invoke', [inner, ctx, ...args], client, msg.id, 'host');
      } else {
        daemonLink.dispatch(inner, args, client, msg.id, 'host');
      }
      return;
    }
  });
  ws.on('close', () => {
    daemonLink.clients.delete(client);
    daemonLink.hostClients.delete(client);
    subscriptions.remove(client).catch((err) => writeLog('conversation subscription cleanup failed:', err.message));
    writeLog('ws closed', client.sessionId);
  });
  ws.on('error', () => {});
});

// ============================================================================
// 14. 启动
// ============================================================================
httpServer.listen(LISTEN_PORT, LISTEN_HOST, () => {
  writeLog(`WorkBuddy NAS adapter listening on http://${LISTEN_HOST}:${LISTEN_PORT}`);
  writeLog(`app=${APP_ROOT}`);
  writeLog(`renderer=${UI_ROOT}`);
  writeLog(`data=${DATA_ROOT}`);
  writeLog(`oauthRedirectBase=${OAUTH_BASE}${OAUTH_BASE_INFO.explicit ? '' : ' (default loopback; set WB_OAUTH_REDIRECT_BASE for browser callback)'}`);
});
