#!/usr/bin/env node
/**
 * workbuddy-fnos-web 自带 gateway（MIT）。
 *
 * 对外只暴露一个带 token 的入口：
 *   /<token>/            → Web 适配器（保留原路径，adapter 自己校验/发 cookie）
 *   /<token>/desktop/    → KasmVNC（只反代回环 web/websocket 端口，并注入 noVNC #path）
 *   /_wb/health          → 网关健康检查（不泄露上游信息）
 *
 * 约束：只反代固定回环上游；不开放代理；WebSocket 与 HTTP 使用同一套 token/Origin 校验。
 * 这里刻意不托管进程；模式切换、锁与状态机由后续 M1 的 cmd/main 负责。
 */
import http from 'node:http';
import net from 'node:net';
import fs from 'node:fs';
import { timingSafeEqual } from 'node:crypto';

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
                delete outHeaders['Content-Length'];
                delete outHeaders['content-length'];
                delete outHeaders['Content-Encoding'];
                delete outHeaders['content-encoding'];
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

const server = http.createServer((req, res) => {
    let url;
    try {
        url = new URL(req.url || '/', `http://${req.headers.host || 'localhost'}`);
    } catch {
        writeText(res, 400, 'bad request');
        return;
    }

    if (url.pathname === '/_wb/health' && req.method === 'GET') {
        const mode = currentMode();
        const state = currentState();
        const switching = Boolean(state && state.switching);
        const ready = mode !== null && !switching;
        const body = JSON.stringify({
            ok: ready,
            service: 'workbuddy-gateway',
            ready,
            mode: mode || 'invalid',
            phase: state ? state.phase : 'ready',
            switching,
        });
        res.writeHead(ready ? 200 : 503, {
            'Content-Type': 'application/json; charset=utf-8',
            'Content-Length': Buffer.byteLength(body),
            'Cache-Control': 'no-store',
        });
        res.end(body);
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
        });
        res.writeHead(ready ? 200 : 503, {
            'Content-Type': 'application/json; charset=utf-8',
            'Content-Length': Buffer.byteLength(body),
            'Cache-Control': 'no-store',
        });
        res.end(body);
        return;
    }

    const mode = currentMode();
    if (mode === null) {
        writeHtml(res, 503, '模式文件不可用', '模式配置无效，无法路由请求；请在应用中心重启 WorkBuddy 或查看 <code>logs/mode-error.log</code>。');
        return;
    }
    const state = currentState();
    if (state && state.switching) {
        writeHtml(res, 503, '模式切换中', '正在切换模式，请稍后刷新；当前阶段：<code>' + escapeHtml(state.phase) + '</code>。');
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
        // /<token>/desktop 在 Web 模式下明确不可用，不自动转发。
        if (tokenInPath(url.pathname) !== null && /^desktop(?:\/|$)/.test(tokenInPath(url.pathname))) {
            writeHtml(res, 503, '当前为 Web 模式', '桌面入口当前不可用。请切换到桌面模式后刷新；Web 入口继续使用 <code>/' + escapeHtml(token) + '/</code>。');
            return;
        }
        proxyHttp(req, res, cfg.web, req.url || '/', { mode });
        return;
    }

    // desktop 模式：只接受 /<token>/desktop/... 入口，避免把桌面裸露在其他路径。
    const desktopRoute = parseDesktopPath(url.pathname);
    if (!desktopRoute) {
        const webEntry = tokenInPath(url.pathname) !== null && !/^desktop(?:\/|$)/.test(tokenInPath(url.pathname));
        if (webEntry) {
            writeHtml(res, 503, '当前为桌面模式', 'Web 入口当前不可用；请使用桌面入口 <code>/' + escapeHtml(token) + '/desktop/</code>。');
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
        res.writeHead(302, {
            Location: `/${token}/desktop/${url.search}`,
            'Content-Length': 0,
            'Cache-Control': 'no-store',
        });
        res.end();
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
});

process.on('SIGTERM', () => server.close(() => process.exit(0)));
process.on('SIGINT', () => server.close(() => process.exit(0)));
