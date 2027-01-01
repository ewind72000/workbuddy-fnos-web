#!/usr/bin/env node
/**
 * workbuddy-fnos-web 自带 gateway（MIT）。
 *
 * 对外只暴露一个带 token 的入口：
 *   /<token>/            → Web 适配器（保留原路径，adapter 自己校验/发 cookie）
 *   /<token>/desktop/    → KasmVNC（只反代回环 web/websocket 端口，并注入 noVNC #path）
 *   非当前模式的入口（Web 模式的 /desktop/、桌面模式的根/Web 路径）302 跳到当前模式入口
 *   /_wb/health          → 网关健康检查（不泄露上游信息）
 *   /_wb/panel           → 模式状态/切换页（token/cookie 鉴权；按钮只调用 cmd/main set-mode web|desktop）
 *
 * 约束：只反代固定回环上游；不开放代理；WebSocket 与 HTTP 使用同一套 token/Origin 校验。
 * 这里刻意不托管进程；模式切换、锁与状态机由 cmd/main 负责，gateway 只以固定参数调用它。
 */
import http from 'node:http';
import net from 'node:net';
import fs from 'node:fs';
import { spawn } from 'node:child_process';
import { createHmac, timingSafeEqual } from 'node:crypto';

const TOKEN_RE = /^[A-Za-z0-9_-]{8,64}$/;
const MODES = new Set(['web', 'desktop']);
const HOP_BY_HOP = new Set([
    'connection', 'keep-alive', 'proxy-authenticate', 'proxy-authorization',
    'te', 'trailer', 'transfer-encoding', 'upgrade',
]);
const HTML_LIMIT = 2 * 1024 * 1024;

function die(message) {
    console.error(`[gateway] FATAL: ${message}`);
    process.exit(1);
}

function usage() {
    console.log(`用法：node server.mjs [选项]
  --port PORT            监听端口（默认 WB_GATEWAY_PORT 或 28471）
  --bind ADDR            监听地址（默认 WB_GATEWAY_BIND 或 127.0.0.1；生产由 main 显式传 0.0.0.0）
  --mode web|desktop     默认模式（默认 WB_GATEWAY_MODE 或 web）
  --mode-file FILE       若存在则每次请求读取 web|desktop；不存在时用 --mode
  --state-file FILE      模式切换状态文件（mode-state.json）；切换阶段返回 503 切换中页
  --control-cmd FILE     状态页按钮调用的 cmd/main 绝对路径（只执行 set-mode web|desktop）
  --token-file FILE      访问令牌文件（默认 WB_TOKEN_FILE，其次环境变量 WB_TOKEN）
  --web-target HOST:PORT        Web 上游（默认 WB_GATEWAY_WEB_TARGET 或 127.0.0.1:28472）
  --desktop-target HOST:PORT    桌面上游（默认 WB_GATEWAY_DESKTOP_TARGET 或 127.0.0.1:16080）
  --log-file FILE        日志文件（默认 stderr）
  -h, --help             显示帮助`);
}

function parseTarget(value, label) {
    const raw = String(value || '').trim();
    const match = /^\[([^\]]+)\]:(\d+)$/.exec(raw) || /^([^:]+):(\d+)$/.exec(raw);
    if (!match) die(`${label} 必须是 HOST:PORT 或 [IPv6]:PORT：${raw || '<empty>'}`);
    const host = match[1];
    const port = Number(match[2]);
    if (!Number.isInteger(port) || port < 1 || port > 65535) die(`${label} 端口无效`);
    return { host, port };
}

function parseArgs(argv) {
    const args = {
        port: Number(process.env.WB_GATEWAY_PORT || 28471),
        bind: process.env.WB_GATEWAY_BIND || '127.0.0.1',
        mode: process.env.WB_GATEWAY_MODE || 'web',
        modeFile: process.env.WB_GATEWAY_MODE_FILE || '',
        stateFile: process.env.WB_GATEWAY_STATE_FILE || '',
        controlCmd: process.env.WB_GATEWAY_CONTROL_CMD || '',
        tokenFile: process.env.WB_TOKEN_FILE || '',
        webTarget: process.env.WB_GATEWAY_WEB_TARGET || '127.0.0.1:28472',
        desktopTarget: process.env.WB_GATEWAY_DESKTOP_TARGET || '127.0.0.1:16080',
        logFile: process.env.WB_GATEWAY_LOG_FILE || '',
    };
    for (let i = 0; i < argv.length; i += 1) {
        const a = argv[i];
        const next = () => {
            if (i + 1 >= argv.length) die(`${a} 需要一个值`);
            i += 1;
            return argv[i];
        };
        switch (a) {
            case '--port': args.port = Number(next()); break;
            case '--bind': args.bind = next(); break;
            case '--mode': args.mode = next(); break;
            case '--mode-file': args.modeFile = next(); break;
            case '--state-file': args.stateFile = next(); break;
            case '--control-cmd': args.controlCmd = next(); break;
            case '--token-file': args.tokenFile = next(); break;
            case '--web-target': args.webTarget = next(); break;
            case '--desktop-target': args.desktopTarget = next(); break;
            case '--log-file': args.logFile = next(); break;
            case '-h': case '--help': usage(); process.exit(0); break;
            default: die(`未知参数：${a}`);
        }
    }
    if (!Number.isInteger(args.port) || args.port < 1 || args.port > 65535) die('--port 无效');
    if (!MODES.has(args.mode)) die('--mode 只接受 web 或 desktop');
    args.web = parseTarget(args.webTarget, '--web-target');
    args.desktop = parseTarget(args.desktopTarget, '--desktop-target');
    return args;
}

const cfg = parseArgs(process.argv.slice(2));
let token = '';
try {
    if (cfg.tokenFile) token = fs.readFileSync(cfg.tokenFile, 'utf8').trim();
    else token = String(process.env.WB_TOKEN || '').trim();
} catch (err) {
    die(`无法读取令牌文件 ${cfg.tokenFile}: ${err.code || err.message}`);
}
if (!TOKEN_RE.test(token)) die('访问令牌缺失或格式错误（8-64 位 A-Z a-z 0-9 _ -）');

// 状态页控制入口：只接受启动时由 cmd/main 传入的可执行文件，稍后仅以固定参数调用。
let controlCmd = '';
if (cfg.controlCmd) {
    try {
        const real = fs.realpathSync(cfg.controlCmd);
        const st = fs.statSync(real);
        if (st.isFile()) controlCmd = real;
    } catch {
        controlCmd = '';
    }
}
const panelCsrf = createHmac('sha256', token).update('workbuddy-panel-control-v1').digest('hex');
let controlJob = null;
let controlSeq = 0;

function log(message) {
    const line = `${new Date().toISOString()} [gateway] ${message}\n`;
    if (cfg.logFile) {
        try { fs.appendFileSync(cfg.logFile, line); } catch {}
    } else {
        process.stderr.write(line);
    }
}

function currentMode() {
    if (cfg.modeFile) {
        try {
            const value = fs.readFileSync(cfg.modeFile, 'utf8').trim();
            if (MODES.has(value)) return value;
            return null;
        } catch (err) {
            if (err.code !== 'ENOENT') log(`mode file unreadable: ${err.code || err.message}`);
        }
    }
    return cfg.mode;
}

// 模式状态文件由 cmd/main 原子写入；读取失败或格式不认识都视为“非切换中”，
// 不能因为状态文件损坏就把网关自己变成不可用（模式文件仍是路由依据）。
const SWITCHING_PHASES = new Set(['stopping-old', 'starting-target', 'rolling-back']);
function currentState() {
    if (!cfg.stateFile) return null;
    try {
        const parsed = JSON.parse(fs.readFileSync(cfg.stateFile, 'utf8'));
        if (!parsed || typeof parsed !== 'object') return null;
        const phase = typeof parsed.phase === 'string' ? parsed.phase : '';
        const mode = MODES.has(parsed.mode) ? parsed.mode : '';
        const reason = typeof parsed.reason === 'string' ? parsed.reason.slice(0, 300) : '';
        return { phase, mode, reason, switching: SWITCHING_PHASES.has(phase) };
    } catch (err) {
        if (err.code !== 'ENOENT') log(`state file unreadable: ${err.code || err.message}`);
        return null;
    }
}

// ---------------------------------------------------------------------------
// 后端自愈：gateway 常驻，而 adapter/daemon（或桌面 KasmVNC）可能先死；App Center 只
// 看 28471 端口（checkport），不会发现。这里定期探测当前模式的上游，失败时带退避调用
// cmd/main set-mode <当前模式> 重启后端（与状态页按钮同一固定入口），恢复后清零退避。
const WATCHDOG_INTERVAL_MS = envMs('WB_GATEWAY_WATCHDOG_INTERVAL_MS', 20000);
const WATCHDOG_PROBE_TIMEOUT_MS = envMs('WB_GATEWAY_PROBE_TIMEOUT_MS', 1000);
const WATCHDOG_BASE_COOLDOWN_MS = envMs('WB_GATEWAY_HEAL_BASE_COOLDOWN_MS', 30000);
const WATCHDOG_MAX_COOLDOWN_MS = envMs('WB_GATEWAY_HEAL_MAX_COOLDOWN_MS', 300000);
const backendWatch = {
    status: 'unknown', // unknown | up | down
    lastProbeAt: 0,
    healAttempts: 0,
    lastHealAt: 0,
};
let watchdogTimer = null;
let watchdogBusy = false;

function envMs(name, fallback) {
    const value = Number(process.env[name]);
    return Number.isFinite(value) && value >= 0 ? value : fallback;
}

function backendTarget(mode) {
    return mode === 'desktop' ? cfg.desktop : cfg.web;
}

function probeBackend(target, timeoutMs) {
    return new Promise((resolve) => {
        const socket = net.connect({ host: target.host, port: target.port });
        let settled = false;
        const finish = (ok) => {
            if (settled) return;
            settled = true;
            socket.destroy();
            resolve(ok);
        };
        socket.setTimeout(timeoutMs, () => finish(false));
        socket.once('connect', () => finish(true));
        socket.once('error', () => finish(false));
    });
}

function healCooldownMs() {
    const exp = Math.max(0, Math.min(backendWatch.healAttempts - 1, 8));
    return Math.min(WATCHDOG_BASE_COOLDOWN_MS * 2 ** exp, WATCHDOG_MAX_COOLDOWN_MS);
}

// 探测失败后的自愈：调用同一入口 cmd/main set-mode <当前模式> 重启后端。
function requestHeal(mode, reason) {
    if (!controlCmd) return false;
    const state = currentState();
    if (state && state.switching) return false;
    if (controlJob && controlJob.running) return false;
    const now = Date.now();
    if (backendWatch.healAttempts > 0 && now - backendWatch.lastHealAt < healCooldownMs()) return false;
    backendWatch.healAttempts += 1;
    backendWatch.lastHealAt = now;
    log(`self-heal: backend ${mode} unreachable (${reason}); run set-mode ${mode} (attempt ${backendWatch.healAttempts})`);
    startControl(mode);
    return true;
}

async function refreshBackendHealth(mode, reason) {
    const up = await probeBackend(backendTarget(mode), WATCHDOG_PROBE_TIMEOUT_MS);
    backendWatch.lastProbeAt = Date.now();
    if (up) {
        if (backendWatch.status === 'down') log(`self-heal: backend ${mode} recovered`);
        backendWatch.status = 'up';
        backendWatch.healAttempts = 0;
    } else {
        if (backendWatch.status !== 'down') log(`self-heal: backend ${mode} probe failed`);
        backendWatch.status = 'down';
        requestHeal(mode, reason);
    }
    return up;
}

function watchdogTick() {
    if (watchdogBusy || !controlCmd) return;
    const mode = currentMode();
    if (mode === null) return;
    const state = currentState();
    if (state && state.switching) return;
    watchdogBusy = true;
    refreshBackendHealth(mode, 'watchdog').catch(() => {}).finally(() => { watchdogBusy = false; });
}

function startWatchdog() {
    if (!controlCmd || watchdogTimer || WATCHDOG_INTERVAL_MS <= 0) return;
    watchdogTimer = setInterval(watchdogTick, WATCHDOG_INTERVAL_MS);
    if (watchdogTimer.unref) watchdogTimer.unref();
    log(`backend watchdog: probe every ${WATCHDOG_INTERVAL_MS}ms (timeout ${WATCHDOG_PROBE_TIMEOUT_MS}ms, heal cooldown ${WATCHDOG_BASE_COOLDOWN_MS}ms..${WATCHDOG_MAX_COOLDOWN_MS}ms)`);
}

function panelRoute(pathname) {
    return pathname === '/_wb/panel' || tokenInPath(pathname) === '_wb/panel';
}

function controlStatus() {
    if (!controlJob) return { available: Boolean(controlCmd), running: false };
    return {
        available: Boolean(controlCmd),
        running: controlJob.running,
        target: controlJob.target,
        exitCode: controlJob.exitCode,
        signal: controlJob.signal,
        message: controlJob.output.slice(-600),
    };
}

function startControl(target) {
    controlSeq += 1;
    const seq = controlSeq;
    const job = {
        seq,
        target,
        running: true,
        exitCode: null,
        signal: null,
        output: '',
        startedAt: Date.now(),
    };
    controlJob = job;
    let child;
    try {
        child = spawn(controlCmd, ['set-mode', target], {
            env: { ...process.env },
            stdio: ['ignore', 'pipe', 'pipe'],
        });
    } catch (err) {
        job.running = false;
        job.output = `spawn failed: ${err.code || err.message}`;
        return job;
    }
    job.pid = child.pid;
    const append = (chunk) => {
        job.output = (job.output + chunk.toString('utf8')).slice(-4096);
    };
    child.stdout.on('data', append);
    child.stderr.on('data', append);
    child.on('error', (err) => {
        job.running = false;
        job.exitCode = -1;
        append(`\nspawn error: ${err.code || err.message}`);
    });
    child.on('exit', (code, signal) => {
        job.running = false;
        job.exitCode = code;
        job.signal = signal;
    });
    log(`control job #${seq} set-mode ${target} pid=${job.pid}`);
    return job;
}

function panelHtml(req, url, state) {
    const mode = currentMode();
    const notice = url.searchParams.get('msg') || '';
    const switching = Boolean(state && state.switching);
    const job = controlJob;
    const running = Boolean(job && job.running);
    const disable = !controlCmd || switching || running ? ' disabled' : '';
    const refresh = switching || running ? '<meta http-equiv="refresh" content="2">' : '';
    const control = controlStatus();
    const jobLine = job
        ? `<p class="note">控制任务 #${escapeHtml(job.seq)}：目标 <code>${escapeHtml(job.target)}</code>，`
            + (job.running
                ? '执行中…'
                : `已结束（退出码 <code>${escapeHtml(job.exitCode ?? 'null')}</code>${job.signal ? `，信号 <code>${escapeHtml(job.signal)}</code>` : ''}）`)
            + (job.output ? `<pre>${escapeHtml(job.output)}</pre>` : '')
            + '</p>'
        : '';
    const noticeLine = notice
        ? `<p class="note">${escapeHtml({ started: `已发起切换到 ${job ? job.target : ''}…`, busy: '已有切换正在进行，请稍候。' }[notice] || notice)}</p>`
        : '';
    const stateInfo = state
        ? `阶段 <code>${escapeHtml(state.phase)}</code>${state.reason ? `，原因 <code>${escapeHtml(state.reason)}</code>` : ''}`
        : '阶段 <code>ready</code>';
    const formAction = url.pathname;
    const csrf = escapeHtml(panelCsrf);
    return `<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">${refresh}<title>WorkBuddy 模式控制</title>
<style>
body{font-family:system-ui,-apple-system,"Segoe UI",sans-serif;max-width:760px;margin:8vh auto;padding:0 24px;line-height:1.7;color:#1f2328}
code{background:#f2f3f5;padding:1px 6px;border-radius:4px}
.card{border:1px solid #d8dee4;border-radius:10px;padding:16px 20px;margin:14px 0}
.row{display:flex;gap:12px;flex-wrap:wrap}
button{font:inherit;padding:8px 16px;border-radius:8px;border:1px solid #1f6feb;background:#1f6feb;color:#fff;cursor:pointer}
button.current{background:#fff;color:#1f2328;border-color:#d8dee4;cursor:default}
button:disabled{opacity:.5;cursor:not-allowed}
a.btn{display:inline-block;padding:8px 16px;border-radius:8px;border:1px solid #d8dee4;color:#1f2328;text-decoration:none}
.note{color:#57606a;word-break:break-word}
pre{background:#f6f8fa;padding:8px;border-radius:6px;white-space:pre-wrap;max-height:180px;overflow:auto}
</style></head><body>
<h1>WorkBuddy 模式控制</h1>
<div class="card">
  <p>当前模式：<strong>${escapeHtml(mode || '无效')}</strong></p>
  <p>状态：${stateInfo}${switching ? '（切换中，页面将自动刷新）' : ''}</p>
  ${noticeLine}
  ${jobLine}
  <div class="row">
    <form method="post" action="${escapeHtml(formAction)}">
      <input type="hidden" name="csrf" value="${csrf}">
      <input type="hidden" name="mode" value="web">
      <button type="submit" class="${mode === 'web' ? 'current' : ''}"${disable || (mode === 'web' ? ' disabled' : '')}>切换到 Web 模式</button>
    </form>
    <form method="post" action="${escapeHtml(formAction)}">
      <input type="hidden" name="csrf" value="${csrf}">
      <input type="hidden" name="mode" value="desktop">
      <button type="submit" class="${mode === 'desktop' ? 'current' : ''}"${disable || (mode === 'desktop' ? ' disabled' : '')}>切换到桌面模式</button>
    </form>
  </div>
  ${!controlCmd ? '<p class="note">未配置控制入口（--control-cmd），请使用 CLI：<code>cmd/main set-mode web|desktop</code>。切换前须先完成数据迁移。</p>' : ''}
  ${disable && controlCmd ? '<p class="note">切换进行中或正在切换模式，按钮暂不可用。</p>' : ''}
</div>
<div class="card">
  <p>入口链接：</p>
  <p><a class="btn" href="/${escapeHtml(token)}/">打开 Web 入口</a> <a class="btn" href="/${escapeHtml(token)}/desktop/">打开桌面入口</a></p>
</div>
<p class="note">说明：切换由与 gateway 同用户的 <code>cmd/main set-mode</code> 执行；模式互斥，切换失败会自动回滚。日志见 <code>logs/mode-error.log</code>。</p>
</body></html>`;
}

function writePanel(res, html, status = 200, extraHeaders = {}) {
    const body = Buffer.from(html, 'utf8');
    res.writeHead(status, {
        'Content-Type': 'text/html; charset=utf-8',
        'Content-Length': body.length,
        'Cache-Control': 'no-store',
        ...extraHeaders,
    });
    res.end(body);
}

function readBody(req, limit = 4096) {
    return new Promise((resolve, reject) => {
        const chunks = [];
        let size = 0;
        req.on('data', (chunk) => {
            size += chunk.length;
            if (size > limit) {
                reject(new Error('body too large'));
                req.destroy();
                return;
            }
            chunks.push(chunk);
        });
        req.on('end', () => resolve(Buffer.concat(chunks).toString('utf8')));
        req.on('error', reject);
    });
}

async function handlePanel(req, res, url) {
    const auth = isAuthorized(req, url);
    if (!auth) {
        writeHtml(res, 401, '需要访问令牌', '请从飞牛桌面的 WorkBuddy 入口打开，或使用带正确令牌的状态页地址。');
        return;
    }
    const headers = tokenInPath(url.pathname) !== null ? { 'Set-Cookie': cookieHeader() } : {};
    if (req.method === 'GET') {
        const state = currentState();
        writePanel(res, panelHtml(req, url, state), 200, headers);
        return;
    }
    if (req.method !== 'POST') {
        writeText(res, 405, 'method not allowed', { Allow: 'GET, POST' });
        return;
    }
    if (!originAllowed(req)) {
        writeText(res, 403, 'cross-origin request rejected');
        return;
    }
    let form;
    try {
        form = new URLSearchParams(await readBody(req));
    } catch {
        writeText(res, 413, 'form body too large');
        return;
    }
    const csrf = form.get('csrf') || '';
    if (!safeEqual(csrf, panelCsrf)) {
        writeHtml(res, 403, '无效的操作请求', 'CSRF 校验失败，请刷新状态页后重试。');
        return;
    }
    const target = form.get('mode') || '';
    if (!MODES.has(target)) {
        writeText(res, 400, 'mode 只接受 web 或 desktop');
        return;
    }
    const back = url.pathname;
    if (!controlCmd) {
        writePanel(res, panelHtml(req, new URL(`${back}?msg=${encodeURIComponent('未配置控制入口，请使用 CLI：cmd/main set-mode ' + target)}`, 'http://localhost'), currentState()), 503, headers);
        return;
    }
    if (controlJob && controlJob.running) {
        res.writeHead(303, { Location: `${back}?msg=busy`, 'Cache-Control': 'no-store', ...headers });
        res.end();
        return;
    }
    startControl(target);
    res.writeHead(303, { Location: `${back}?msg=started`, 'Cache-Control': 'no-store', ...headers });
    res.end();
}

function safeEqual(a, b) {
    const ba = Buffer.from(String(a || ''));
    const bb = Buffer.from(String(b || ''));
    if (ba.length !== bb.length) return false;
    return timingSafeEqual(ba, bb);
}

function parseCookies(header) {
    const out = [];
    for (const part of String(header || '').split(';')) {
        const idx = part.indexOf('=');
        if (idx < 0) continue;
        const key = part.slice(0, idx).trim();
        let value = part.slice(idx + 1).trim();
        try { value = decodeURIComponent(value); } catch {}
        out.push([key, value]);
    }
    return out;
}

function tokenInPath(pathname) {
    if (pathname === `/${token}`) return '';
    if (pathname.startsWith(`/${token}/`)) return pathname.slice(token.length + 2);
    return null;
}

function isAuthorized(req, url) {
    if (tokenInPath(url.pathname) !== null) return true;
    const queryToken = url.searchParams.get('token');
    if (queryToken !== null && safeEqual(queryToken, token)) return true;
    for (const [key, value] of parseCookies(req.headers.cookie)) {
        if (key === 'workbuddy_token' && safeEqual(value, token)) return true;
    }
    return false;
}

function originAllowed(req) {
    const origin = req.headers.origin;
    if (!origin) return true;
    try {
        const parsed = new URL(origin);
        return parsed.protocol === 'http:' || parsed.protocol === 'https:'
            ? parsed.host === (req.headers.host || '')
            : false;
    } catch {
        return false;
    }
}

function cookieHeader() {
    return `workbuddy_token=${encodeURIComponent(token)}; Path=/; HttpOnly; SameSite=Lax`;
}

function writeText(res, status, message, extraHeaders = {}) {
    const body = Buffer.from(message + '\n', 'utf8');
    res.writeHead(status, {
        'Content-Type': 'text/plain; charset=utf-8',
        'Content-Length': body.length,
        'Cache-Control': 'no-store',
        ...extraHeaders,
    });
    res.end(body);
}

function writeHtml(res, status, title, message, extraHeaders = {}) {
    const html = `<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>${title}</title><style>body{font-family:system-ui,sans-serif;max-width:680px;margin:10vh auto;padding:0 24px;line-height:1.7;color:#222}code{background:#f2f2f2;padding:1px 5px;border-radius:4px}</style></head><body><h1>${title}</h1><p>${message}</p></body></html>`;
    const body = Buffer.from(html, 'utf8');
    res.writeHead(status, {
        'Content-Type': 'text/html; charset=utf-8',
        'Content-Length': body.length,
        'Cache-Control': 'no-store',
        ...extraHeaders,
    });
    res.end(body);
}

function redirect(res, location) {
    res.writeHead(302, {
        Location: location,
        'Content-Length': 0,
        'Cache-Control': 'no-store',
    });
    res.end();
}

function escapeHtml(s) {
    return String(s).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}

function hasUnsafePath(rawPath) {
    if (!rawPath) return true;
    if (rawPath.includes('\\') || rawPath.includes('\0')) return true;
    let decoded;
    try { decoded = decodeURIComponent(rawPath); } catch { return true; }
    if (decoded.includes('\\') || decoded.includes('\0')) return true;
    return decoded.split('/').some((seg) => seg === '..');
}

function parseDesktopPath(pathname) {
    const rest = tokenInPath(pathname);
    if (rest === null) return null;
    if (rest === 'desktop') return { redirectToSlash: true, rest: '/' };
    if (!rest.startsWith('desktop/')) return null;
    const suffix = rest.slice('desktop'.length); // 以 / 开头
    if (hasUnsafePath(suffix)) return { unsafe: true };
    return { redirectToSlash: false, rest: suffix || '/' };
}

function buildUpstreamHeaders(req, { identity = false } = {}) {
    const headers = {};
    for (let i = 0; i < req.rawHeaders.length; i += 2) {
        const key = req.rawHeaders[i];
        const lower = key.toLowerCase();
        if (HOP_BY_HOP.has(lower)) continue;
        if (identity && lower === 'accept-encoding') continue;
        const value = req.rawHeaders[i + 1];
        if (Object.prototype.hasOwnProperty.call(headers, key)) {
            headers[key] = `${headers[key]}, ${value}`;
        } else {
            headers[key] = value;
        }
    }
    if (identity) headers['Accept-Encoding'] = 'identity';
    return headers;
}

function copyResponseHeaders(upstreamHeaders) {
    const headers = {};
    for (let i = 0; i < upstreamHeaders.length; i += 2) {
        const key = upstreamHeaders[i];
        const lower = key.toLowerCase();
        if (HOP_BY_HOP.has(lower)) continue;
        const value = upstreamHeaders[i + 1];
        if (lower === 'set-cookie') {
            headers['set-cookie'] = Array.isArray(headers['set-cookie'])
                ? [...headers['set-cookie'], value] : [value];
        } else if (Object.prototype.hasOwnProperty.call(headers, key)) {
            headers[key] = `${headers[key]}, ${value}`;
        } else {
            headers[key] = value;
        }
    }
    return headers;
}

function injectPathScript(html, pathValue) {
    const script = `<script>(function(){try{var h=location.hash||"";if(!/(?:^#|&)path=/.test(h)){history.replaceState(null,"",location.pathname+location.search+"#path="+${JSON.stringify(pathValue)});}}catch(e){}})();</script>`;
    if (/<head[^>]*>/i.test(html)) return html.replace(/<head[^>]*>/i, (m) => m + script);
    if (/<html[^>]*>/i.test(html)) return html.replace(/<html[^>]*>/i, (m) => m + script);
    return script + html;
}

function addSetCookie(headers, value) {
    if (!value) return;
    if (Array.isArray(headers['set-cookie'])) headers['set-cookie'] = [...headers['set-cookie'], value];
    else if (headers['set-cookie']) headers['set-cookie'] = [headers['set-cookie'], value];
    else headers['set-cookie'] = value;
}

function proxyHttp(req, res, target, upstreamPath, opts = {}) {
    const headers = buildUpstreamHeaders(req, { identity: opts.injectPath !== undefined });
    let upstream;
    try {
        upstream = http.request({
            host: target.host,
            port: target.port,
            method: req.method,
            path: upstreamPath,
            headers,
            agent: false,
        }, (upRes) => {
            const status = upRes.statusCode || 502;
            const outHeaders = copyResponseHeaders(upRes.rawHeaders);
            if (opts.setCookie) addSetCookie(outHeaders, cookieHeader());

            const contentType = String(upRes.headers['content-type'] || '');
            const contentEncoding = String(upRes.headers['content-encoding'] || '').toLowerCase();
            const canInject = opts.injectPath !== undefined
                && req.method === 'GET'
                && /^text\/html\b/i.test(contentType)
                && (contentEncoding === '' || contentEncoding === 'identity');

            if (!canInject) {
                res.writeHead(status, outHeaders);
                upRes.pipe(res);
                upRes.on('error', () => res.destroy());
                return;
            }

            const chunks = [];
            let size = 0;
            let tooLarge = false;
            upRes.on('data', (chunk) => {
                if (tooLarge) return;
                size += chunk.length;
                if (size > HTML_LIMIT) {
                    tooLarge = true;
                    res.writeHead(status, outHeaders);
                    res.write(chunks.shift() || Buffer.alloc(0));
                    for (const c of chunks) res.write(c);
                    res.write(chunk);
                    upRes.pipe(res);
                    return;
                }
                chunks.push(chunk);
            });
            upRes.on('end', () => {
                if (tooLarge || res.headersSent) return;
                let html = Buffer.concat(chunks).toString('utf8');
                html = injectPathScript(html, opts.injectPath);
                const body = Buffer.from(html, 'utf8');
                // 上游可能有任意大小写（KasmVNC 发送 `Content-length`），必须大小写不敏感去重，
                // 否则会同时出现两个 Content-Length，浏览器报 ERR_RESPONSE_HEADERS_MULTIPLE_CONTENT_LENGTH。
                for (const key of Object.keys(outHeaders)) {
                    const lower = key.toLowerCase();
                    if (lower === 'content-length' || lower === 'content-encoding') delete outHeaders[key];
                }
                outHeaders['Content-Length'] = String(body.length);
                res.writeHead(status, outHeaders);
                res.end(body);
            });
            upRes.on('error', () => { try { res.destroy(); } catch {} });
        });
    } catch (err) {
        writeText(res, 502, `gateway: upstream request failed (${err.code || 'ERROR'})`);
        return;
    }
    upstream.on('error', (err) => {
        if (!res.headersSent) {
            writeHtml(res, 503, '桌面/服务暂不可用', `当前模式：<code>${escapeHtml(opts.mode || 'unknown')}</code>。上游没有响应（${escapeHtml(err.code || 'upstream error')}），请确认对应后端已启动后刷新。`);
        } else {
            try { res.destroy(); } catch {}
        }
    });
    req.on('aborted', () => upstream.destroy());
    req.on('error', () => upstream.destroy());
    req.pipe(upstream);
}

function rejectUpgrade(socket, status, reason) {
    try {
        socket.write(`HTTP/1.1 ${status} ${reason}\r\nConnection: close\r\nContent-Length: 0\r\n\r\n`);
    } catch {}
    socket.destroy();
}

function proxyUpgrade(req, socket, head, target, upstreamPath) {
    const lines = [`${req.method} ${upstreamPath} HTTP/1.1`];
    for (let i = 0; i < req.rawHeaders.length; i += 2) {
        lines.push(`${req.rawHeaders[i]}: ${req.rawHeaders[i + 1]}`);
    }
    const raw = Buffer.from(lines.join('\r\n') + '\r\n\r\n', 'latin1');
    const upstream = net.connect({ host: target.host, port: target.port }, () => {
        upstream.write(raw);
        if (head && head.length) upstream.write(head);
        upstream.pipe(socket);
        socket.pipe(upstream);
    });
    upstream.on('error', () => {
        try { socket.destroy(); } catch {}
    });
    socket.on('error', () => {
        try { upstream.destroy(); } catch {}
    });
    socket.on('close', () => upstream.destroy());
    upstream.on('close', () => socket.destroy());
    socket.setTimeout(0);
    upstream.setTimeout(0);
}

// 健康探测：模式可用即 200（切换/后端故障也不能回 503，否则 App Center 判 APP_CRASH 清图标）；
// ready 反映当前模式后端是否可达，后端不可达时顺手触发自愈（见 requestHeal）。
async function handleHealth(res) {
    const mode = currentMode();
    const state = currentState();
    const switching = Boolean(state && state.switching);
    const healthy = mode !== null;
    let backend = 'unknown';
    if (healthy && !switching) {
        const up = await refreshBackendHealth(mode, 'health');
        backend = up ? 'up' : 'down';
    }
    const ready = healthy && !switching && backend !== 'down';
    const body = JSON.stringify({
        ok: healthy,
        service: 'workbuddy-gateway',
        ready,
        mode: mode || 'invalid',
        phase: state ? state.phase : 'ready',
        switching,
        backend,
    });
    res.writeHead(healthy ? 200 : 503, {
        'Content-Type': 'application/json; charset=utf-8',
        'Content-Length': Buffer.byteLength(body),
        'Cache-Control': 'no-store',
    });
    res.end(body);
}

const server = http.createServer((req, res) => {
    let url;
    try {
        url = new URL(req.url || '/', `http://${req.headers.host || 'localhost'}`);
    } catch {
        writeText(res, 400, 'bad request');
        return;
    }

    if (url.pathname === '/_wb/health' && req.method === 'GET') {
        handleHealth(res).catch((err) => {
            log(`health handler error: ${err && err.message ? err.message : err}`);
            if (!res.headersSent) writeText(res, 500, 'health error');
            else try { res.destroy(); } catch {}
        });
        return;
    }

    if (url.pathname === '/_wb/status' && req.method === 'GET') {
        if (!originAllowed(req) || !isAuthorized(req, url)) {
            writeText(res, 401, 'unauthorized');
            return;
        }
        const mode = currentMode();
        const state = currentState();
        const switching = Boolean(state && state.switching);
        const ready = mode !== null && !switching;
        const body = JSON.stringify({
            ok: ready,
            mode: mode || 'invalid',
            phase: state ? state.phase : 'ready',
            switching,
            reason: state ? state.reason : '',
            upstreamConfigured: true,
            control: controlStatus(),
        });
        res.writeHead(ready ? 200 : 503, {
            'Content-Type': 'application/json; charset=utf-8',
            'Content-Length': Buffer.byteLength(body),
            'Cache-Control': 'no-store',
        });
        res.end(body);
        return;
    }

    if (panelRoute(url.pathname)) {
        handlePanel(req, res, url).catch((err) => {
            if (!res.headersSent) writeHtml(res, 500, '状态页错误', '无法处理该请求：' + escapeHtml(err && err.message ? err.message : String(err)));
        });
        return;
    }

    const mode = currentMode();
    if (mode === null) {
        writeHtml(res, 503, '模式文件不可用', '模式配置无效，无法路由请求；请在应用中心重启 WorkBuddy 或查看 <code>logs/mode-error.log</code>。<br><a href="/' + token + '/_wb/panel">打开模式控制面板</a>');
        return;
    }
    const state = currentState();
    if (state && state.switching) {
        writeHtml(res, 503, '模式切换中', '正在切换模式，页面将自动刷新；当前阶段：<code>' + escapeHtml(state.phase) + '</code>。<br><a href="/' + token + '/_wb/panel">打开模式控制面板</a><script>setTimeout(function(){location.reload()},2000)</script>');
        return;
    }
    if (!originAllowed(req)) {
        writeText(res, 403, 'cross-origin request rejected');
        return;
    }

    const callbackExempt = mode === 'web' && /^\/_wb\/[^/]+\/oauth\/callback$/.test(url.pathname);
    if (!callbackExempt && !isAuthorized(req, url)) {
        writeHtml(res, 401, '需要访问令牌', '请从飞牛桌面的 WorkBuddy 图标打开，或使用带正确令牌的入口地址。');
        return;
    }

    if (mode === 'web') {
        // 非当前模式的入口自动跳到当前模式入口（fnOS 应用中心两个图标都可能只带根路径）。
        const rest = tokenInPath(url.pathname);
        if (rest !== null && /^desktop(?:\/|$)/.test(rest)) {
            redirect(res, `/${token}/`);
            return;
        }
        proxyHttp(req, res, cfg.web, req.url || '/', { mode });
        return;
    }

    // desktop 模式：只反代 /<token>/desktop/...；其余带 token 的路径 302 跳到桌面入口。
    const desktopRoute = parseDesktopPath(url.pathname);
    if (!desktopRoute) {
        const rest = tokenInPath(url.pathname);
        const webEntry = rest !== null && !/^desktop(?:\/|$)/.test(rest);
        if (webEntry) {
            redirect(res, `/${token}/desktop/`);
            return;
        }
        writeHtml(res, 404, '地址不可用', '请从飞牛桌面的 WorkBuddy 入口打开。');
        return;
    }
    if (desktopRoute.unsafe) {
        writeText(res, 400, 'bad request');
        return;
    }
    if (desktopRoute.redirectToSlash) {
        redirect(res, `/${token}/desktop/${url.search}`);
        return;
    }
    const upstreamPath = `${desktopRoute.rest}${url.search}`;
    const injectPath = `${token}/desktop/websockify`;
    proxyHttp(req, res, cfg.desktop, upstreamPath, {
        mode,
        injectPath,
        setCookie: true,
    });
});

server.on('upgrade', (req, socket, head) => {
    let url;
    try {
        url = new URL(req.url || '/', `http://${req.headers.host || 'localhost'}`);
    } catch {
        rejectUpgrade(socket, 400, 'Bad Request');
        return;
    }
    const mode = currentMode();
    if (mode === null) {
        rejectUpgrade(socket, 503, 'Service Unavailable');
        return;
    }
    const state = currentState();
    if (state && state.switching) {
        rejectUpgrade(socket, 503, 'Service Unavailable');
        return;
    }
    if (!originAllowed(req)) {
        rejectUpgrade(socket, 403, 'Forbidden');
        return;
    }
    if (!isAuthorized(req, url)) {
        rejectUpgrade(socket, 401, 'Unauthorized');
        return;
    }

    if (mode === 'web') {
        if (url.pathname !== '/_wb/ws') {
            rejectUpgrade(socket, 404, 'Not Found');
            return;
        }
        proxyUpgrade(req, socket, head, cfg.web, req.url || '/');
        return;
    }

    const route = parseDesktopPath(url.pathname);
    if (!route || route.unsafe || route.redirectToSlash) {
        rejectUpgrade(socket, 404, 'Not Found');
        return;
    }
    const upstreamPath = `${route.rest}${url.search}`;
    proxyUpgrade(req, socket, head, cfg.desktop, upstreamPath);
});

server.on('clientError', (err, socket) => {
    disconnectSocket(socket);
});

function disconnectSocket(socket) {
    try { socket.end('HTTP/1.1 400 Bad Request\r\n\r\n'); } catch {}
}

server.listen(cfg.port, cfg.bind, () => {
    log(`listening on ${cfg.bind}:${cfg.port} (web=${cfg.web.host}:${cfg.web.port}, desktop=${cfg.desktop.host}:${cfg.desktop.port})`);
    startWatchdog();
});

process.on('SIGTERM', () => server.close(() => process.exit(0)));
process.on('SIGINT', () => server.close(() => process.exit(0)));
