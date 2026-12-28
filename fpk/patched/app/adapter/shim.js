/*
 * workbuddy-fnos-web — browser shim (original implementation).
 *
 * This file is an independent implementation written for the
 * workbuddy-fnos-web project and is distributed under the MIT License.
 *
 * Why it exists
 * -------------
 * The WorkBuddy desktop renderer is built for Electron and assumes that a
 * preload script has already installed `window.workbuddyDesktop`, a family of
 * `window.__wb*` helpers, `window.vscode`, and a MessagePort connected to the
 * daemon process.  When the renderer is served from the fnOS web adapter there
 * is no Electron runtime.  This shim recreates the preload surface with plain
 * browser APIs and relays daemon traffic over the adapter's WebSocket endpoint
 * (`/_wb/ws?token=...&mode=transport|host`), so the unmodified renderer can
 * start, reach the daemon, and degrade desktop-only features gracefully.
 */
(() => {
  'use strict';

  // ---------------------------------------------------------------------------
  // 1. crypto.randomUUID fallback for insecure origins (plain LAN HTTP)
  // ---------------------------------------------------------------------------
  function installRandomUuidFallback() {
    try {
      const api = window.crypto || (window.crypto = {});
      if (typeof api.randomUUID === 'function') return;
      api.randomUUID = () => {
        const bytes = new Uint8Array(16);
        if (typeof api.getRandomValues === 'function') {
          api.getRandomValues(bytes);
        } else {
          for (let i = 0; i < bytes.length; i += 1) {
            bytes[i] = Math.floor(Math.random() * 256);
          }
        }
        bytes[6] = (bytes[6] & 0x0f) | 0x40;
        bytes[8] = (bytes[8] & 0x3f) | 0x80;
        let hex = '';
        for (let i = 0; i < bytes.length; i += 1) {
          hex += bytes[i].toString(16).padStart(2, '0');
        }
        return (
          hex.slice(0, 8) + '-' +
          hex.slice(8, 12) + '-' +
          hex.slice(12, 16) + '-' +
          hex.slice(16, 20) + '-' +
          hex.slice(20)
        );
      };
    } catch (e) {}
  }

  // Some settings pages (e.g. 套餐与积分) render www.workbuddy.cn inside an
  // iframe.  Mobile/desktop browsers typically block third-party cookies, so
  // the remote login code is accepted once but the newly issued session cookie
  // is dropped and the iframe falls back to a QR page that can never complete.
  // Serve an in-place link instead, opening the same one-time login URL at
  // top level where first-party cookies work normally.
  function installBillingIframeWorkaround() {
    try {
      const BILLING_RE =
        /^https:\/\/www\.workbuddy\.cn\/(?:console\/client-login|profile\/credits-usage)(?:[/?#]|$)/;
      const escapeHtml = (value) =>
        String(value)
          .replace(/&/g, '&amp;')
          .replace(/"/g, '&quot;')
          .replace(/</g, '&lt;');
      const buildPlaceholder = (url) =>
        '<!doctype html><meta charset="utf-8">' +
        '<style>html,body{height:100%;margin:0;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;background:#fff}' +
        'body{display:flex;align-items:center;justify-content:center}' +
        '.box{max-width:420px;padding:24px;text-align:center;color:#333}' +
        '.box p{font-size:14px;line-height:1.7;margin:0 0 16px}' +
        '.box a{display:inline-block;padding:10px 18px;border-radius:8px;background:#006eff;color:#fff;text-decoration:none;font-size:14px}' +
        '.box .hint{margin:14px 0 0;color:#888;font-size:12px}</style>' +
        '<div class="box"><p>套餐与积分页面由 workbuddy.cn 提供，需要登录。由于浏览器会拦截嵌入页面的第三方 Cookie，请在新标签页中打开并登录：</p>' +
        '<a href="' +
        escapeHtml(url) +
        '" target="_blank" rel="noopener noreferrer">在新标签页打开套餐与积分</a>' +
        '<p class="hint">若页面提示凭证过期，登录页的扫码登录同样可用。</p></div>';
      const shouldIntercept = (value) =>
        typeof value === 'string' && BILLING_RE.test(value);
      const proto = window.HTMLIFrameElement && window.HTMLIFrameElement.prototype;
      if (!proto) return;
      const replaceSrc = (frame, url) => {
        frame.removeAttribute('src');
        frame.srcdoc = buildPlaceholder(url);
      };
      const desc = Object.getOwnPropertyDescriptor(proto, 'src');
      if (desc && desc.set && desc.configurable) {
        Object.defineProperty(proto, 'src', {
          configurable: true,
          enumerable: desc.enumerable,
          get: desc.get,
          set(value) {
            if (shouldIntercept(value)) {
              try {
                replaceSrc(this, value);
                return;
              } catch (e) {}
            }
            return desc.set.call(this, value);
          },
        });
      }
      const originalSetAttribute = proto.setAttribute;
      proto.setAttribute = function patchedSetAttribute(name, value) {
        if (String(name).toLowerCase() === 'src' && shouldIntercept(value)) {
          try {
            replaceSrc(this, value);
            return;
          } catch (e) {}
        }
        return originalSetAttribute.apply(this, arguments);
      };
    } catch (e) {}
  }

  // ---------------------------------------------------------------------------
  // 2. Runtime configuration and small identity helpers
  // ---------------------------------------------------------------------------
  const VERSION = '5.11.8';
  const DEFAULT_CONFIG_DIR = '/data/.workbuddy';
  const MACHINE_ID_STORAGE_KEY = 'workbuddy.nas.machineId';

  function resolveConfigDir() {
    const injected = window.__WB_CONFIG_DIR__;
    return typeof injected === 'string' && injected ? injected : DEFAULT_CONFIG_DIR;
  }

  function resolveAccessToken() {
    const fromQuery = new URLSearchParams(location.search).get('token');
    if (fromQuery) return fromQuery;
    return location.pathname.split('/')[1] || '';
  }

  const CONFIG_DIR = resolveConfigDir();
  const ACCESS_TOKEN = resolveAccessToken();
  const WS_BASE = (() => {
    let url = (location.protocol === 'https:' ? 'wss://' : 'ws://') + location.host + '/_wb/ws';
    if (ACCESS_TOKEN) url += '?token=' + encodeURIComponent(ACCESS_TOKEN);
    return url;
  })();

  function socketUrlFor(mode) {
    const glue = WS_BASE.indexOf('?') >= 0 ? '&' : '?';
    return WS_BASE + glue + 'mode=' + mode;
  }

  function generateUid() {
    const api = window.crypto;
    if (api && typeof api.randomUUID === 'function') return api.randomUUID();
    return 'wb-' + Date.now().toString(36) + '-' + Math.random().toString(36).slice(2);
  }

  function getMachineId() {
    try {
      let stored = localStorage.getItem(MACHINE_ID_STORAGE_KEY);
      if (!stored) {
        stored = generateUid();
        localStorage.setItem(MACHINE_ID_STORAGE_KEY, stored);
      }
      return stored;
    } catch (e) {
      return 'nas-machine';
    }
  }

  // ---------------------------------------------------------------------------
  // 3. Topic bus (backs host.events, __wbOn and ipcRenderer.on)
  // ---------------------------------------------------------------------------
  class TopicBus {
    constructor() {
      this.topics = new Map();
    }

    subscribe(topic, handler) {
      let bucket = this.topics.get(topic);
      if (!bucket) {
        bucket = new Set();
        this.topics.set(topic, bucket);
      }
      bucket.add(handler);
      return () => {
        const current = this.topics.get(topic);
        if (current) current.delete(handler);
      };
    }

    unsubscribe(topic, handler) {
      const bucket = this.topics.get(topic);
      if (bucket) bucket.delete(handler);
    }

    publish(topic, payload) {
      const bucket = this.topics.get(topic);
      if (!bucket) return;
      for (const handler of Array.from(bucket)) {
        try {
          handler(payload);
        } catch (err) {
          console.error('[wb-shim] event handler failed', topic, err);
        }
      }
    }
  }

  // ---------------------------------------------------------------------------
  // 4. Diagnostics, clipboard fallbacks, window.open recorder, downloads
  // ---------------------------------------------------------------------------
  function createDiagReporter() {
    const clicks = [];
    const MAX_CLICKS = 12;
    let sent = 0;

    function label(el) {
      try {
        if (!el || !el.tagName) return '';
        const tag = String(el.tagName).toLowerCase();
        const cls = typeof el.className === 'string' ? el.className.slice(0, 100) : '';
        const text = (el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 80);
        const aria = el.getAttribute && (el.getAttribute('aria-label') || el.getAttribute('title') || '');
        return tag + (cls ? '.' + cls.replace(/\s+/g, '.') : '') + (aria ? ' [' + aria + ']' : '') + (text ? ' "' + text + '"' : '');
      } catch (e) {
        return '';
      }
    }

    function wire(detail) {
      const out = {};
      for (const k of Object.keys(detail || {})) {
        const v = detail[k];
        if (typeof v === 'string') out[k] = v.length > 6000 ? v.slice(0, 6000) + '…' : v;
        else if (v === null || typeof v === 'number' || typeof v === 'boolean') out[k] = v;
        else { try { out[k] = JSON.stringify(v).slice(0, 2000); } catch (e) { out[k] = String(v).slice(0, 500); } }
      }
      return out;
    }

    function report(kind, detail) {
      try {
        if (sent > 200) return;
        sent += 1;
        const payload = {
          kind: String(kind || ''),
          at: new Date().toISOString(),
          href: String(location.href || ''),
          viewport: window.innerWidth + 'x' + window.innerHeight,
          ua: String(navigator.userAgent || ''),
          ...wire(detail),
          clicks: clicks.slice(-MAX_CLICKS),
        };
        const body = JSON.stringify(payload);
        const diagUrl = (() => {
          try {
            const first = (location.pathname || '').split('/').filter(Boolean)[0] || '';
            if (/^[A-Za-z0-9_-]{16,}$/.test(first)) return '/' + first + '/_wb/diag';
          } catch (e) {}
          return '/_wb/diag';
        })();
        if (typeof navigator.sendBeacon === 'function') {
          const blob = new Blob([body], { type: 'application/json' });
          if (navigator.sendBeacon(diagUrl, blob)) return;
        }
        fetch(diagUrl, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body, keepalive: true }).catch(() => {});
      } catch (e) {}
    }

    window.addEventListener('click', (event) => {
      try {
        const path = typeof event.composedPath === 'function' ? event.composedPath() : [];
        const target = path[0] || event.target;
        clicks.push({ t: Date.now(), label: label(target), x: event.clientX, y: event.clientY });
        if (clicks.length > MAX_CLICKS) clicks.shift();
      } catch (e) {}
    }, true);

    window.__wbDiag = report;
    return report;
  }

  function installConsoleDiag(reportDiag) {
    const original = console.error;
    if (typeof original !== 'function') return;
    console.error = function (...args) {
      try {
        const text = args.map((a) => (a && a.stack) ? a.stack : (typeof a === 'string' ? a : String(a))).join(' ');
        if (/is not a function|Cannot read propert|TypeError/.test(text)) {
          const withStack = args.find((a) => a && a.stack);
          reportDiag('console.error', { message: text.slice(0, 4000), stack: withStack && withStack.stack ? String(withStack.stack) : '' });
        }
      } catch (e) {}
      return original.apply(this, args);
    };
  }

  function createDebugRecorder(reportDiag) {
    const debug = { openUrls: [], errors: [], clipboard: [] };
    window.__wbDebug = debug;
    window.addEventListener('error', (event) => {
      debug.errors.push(String(event.message || event.error || 'error'));
      if (reportDiag) {
        reportDiag('window.error', {
          message: String(event.message || ''),
          stack: event.error && event.error.stack ? String(event.error.stack) : '',
          source: String(event.filename || ''),
          line: event.lineno || 0,
          col: event.colno || 0,
        });
      }
    });
    window.addEventListener('unhandledrejection', (event) => {
      const reason = event.reason;
      debug.errors.push(
        'unhandledrejection: ' +
          String(reason && (reason.stack || reason.message) || reason)
      );
      if (reportDiag) {
        reportDiag('unhandledrejection', {
          message: String(reason && (reason.message || reason) || ''),
          stack: reason && reason.stack ? String(reason.stack) : '',
        });
      }
    });
    return debug;
  }

  function createClipboardBridge(debug) {
    const api = navigator.clipboard;
    const nativeRead = api && api.readText ? api.readText.bind(api) : null;
    const nativeWrite = api && api.writeText ? api.writeText.bind(api) : null;
    const asText = (value) => String(value == null ? '' : value);

    return {
      readText() {
        if (nativeRead) return nativeRead().catch(() => '');
        return Promise.resolve('');
      },
      writeText(text) {
        const value = asText(text);
        debug.clipboard.push(value);
        if (nativeWrite) return nativeWrite(value).catch(() => {});
        try {
          const area = document.createElement('textarea');
          area.value = value;
          area.style.position = 'fixed';
          area.style.left = '-9999px';
          document.body.appendChild(area);
          area.select();
          document.execCommand('copy');
          area.remove();
        } catch (e) {}
        return Promise.resolve();
      },
    };
  }

  function installOpenRecorder(debug) {
    const originalOpen = window.open.bind(window);
    window.open = function (url, target, features) {
      debug.openUrls.push(String(url));
      try {
        return originalOpen(url, target, features);
      } catch (err) {
        debug.errors.push('window.open: ' + err.message);
        return null;
      }
    };
  }

  function saveDataUrl(dataUrl, name) {
    try {
      const anchor = document.createElement('a');
      anchor.href = dataUrl;
      anchor.download = name || 'download';
      document.body.appendChild(anchor);
      anchor.click();
      anchor.remove();
      return true;
    } catch (e) {
      return false;
    }
  }

  function openExternalUrl(url) {
    try {
      window.open(url, '_blank', 'noopener,noreferrer');
    } catch (e) {}
    return Promise.resolve(true);
  }

  // ---------------------------------------------------------------------------
  // 5. Login banner and daemon event fan-out
  // ---------------------------------------------------------------------------
  function showLoginBanner(url) {
    window.__wbAuthUrl = url;
    try {
      window.open(url, '_blank', 'noopener,noreferrer');
    } catch (e) {}

    const previous = document.getElementById('wb-auth-banner');
    if (previous) previous.remove();

    const banner = document.createElement('div');
    banner.id = 'wb-auth-banner';
    banner.style.cssText = [
      'position:fixed', 'top:14px', 'left:50%', 'transform:translateX(-50%)',
      'z-index:2147483647', 'max-width:min(720px,92vw)', 'box-sizing:border-box',
      'padding:12px 16px', 'border-radius:10px', 'background:#0f6f5c', 'color:#fff',
      'font:14px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif',
      'box-shadow:0 8px 28px rgba(0,0,0,.28)', 'display:flex', 'gap:12px',
      'align-items:center', 'flex-wrap:wrap',
    ].join(';');

    const label = document.createElement('span');
    label.textContent = 'WorkBuddy 需要登录。若浏览器没有自动打开，请点击右侧按钮完成登录。';

    const link = document.createElement('a');
    link.href = url;
    link.target = '_blank';
    link.rel = 'noopener noreferrer';
    link.textContent = '打开登录页';
    link.style.cssText = 'color:#fff;font-weight:600;text-decoration:underline;white-space:nowrap';

    const dismiss = document.createElement('button');
    dismiss.type = 'button';
    dismiss.textContent = '关闭';
    dismiss.style.cssText = 'margin-left:auto;background:rgba(255,255,255,.16);border:0;color:#fff;padding:4px 10px;border-radius:6px;cursor:pointer';
    dismiss.onclick = () => banner.remove();

    banner.appendChild(label);
    banner.appendChild(link);
    banner.appendChild(dismiss);
    document.body.appendChild(banner);
  }

  class DaemonEventRouter {
    constructor(wbBus, hostBus, ipcBus, onAuthUrl) {
      this.wbBus = wbBus;
      this.hostBus = hostBus;
      this.ipcBus = ipcBus;
      this.onAuthUrl = onAuthUrl;
      this.bridges = new Set();
    }

    addBridge(callback) {
      this.bridges.add(callback);
      return () => {
        this.bridges.delete(callback);
      };
    }

    route(channel, result) {
      if (channel === 'authUrlChanged' && result && result.authUrl) {
        this.onAuthUrl(result.authUrl);
      }

      if (channel === 'wb:event') {
        const event = result && result.event;
        const payload = result && result.payload;
        if (event === 'authUrlChanged' && payload && payload.authUrl) {
          this.onAuthUrl(payload.authUrl);
        }
        if (typeof event === 'string') {
          for (const callback of Array.from(this.bridges)) {
            try {
              callback(event, payload);
            } catch (err) {
              console.error('[wb-shim] event bridge failed', err);
            }
          }
          this.wbBus.publish(event, payload);
          this.hostBus.publish(event, payload);
          this.hostBus.publish('workbuddy:event:' + event, payload);
          this.ipcBus.publish(event, payload);
        }
        return;
      }

      this.wbBus.publish(channel, result);
      this.hostBus.publish(channel, result);
      this.ipcBus.publish(channel, result);
    }
  }

  // ---------------------------------------------------------------------------
  // 6. Host bridge: request/response channel over WebSocket mode=host
  // ---------------------------------------------------------------------------
  class HostBridge {
    constructor(urlForMode, router) {
      this.urlForMode = urlForMode;
      this.router = router;
      this.socket = null;
      this.ready = false;
      this.sequence = 0;
      this.pending = new Map();
      this.outbox = [];
    }

    ensureSocket() {
      if (this.socket && (this.socket.readyState === 0 || this.socket.readyState === 1)) return;
      this.ready = false;
      const socket = new WebSocket(this.urlForMode('host'));
      this.socket = socket;

      socket.onopen = () => {
        this.ready = true;
        const queued = this.outbox.splice(0);
        for (const item of queued) {
          try {
            socket.send(JSON.stringify(item));
          } catch (err) {
            this.rejectPending(item.id, err);
          }
        }
      };

      socket.onmessage = (event) => this.handleFrame(event);

      socket.onclose = () => {
        this.ready = false;
        for (const [id, waiter] of this.pending) {
          waiter.reject(new Error('host bridge closed'));
          this.pending.delete(id);
        }
      };

      socket.onerror = () => {};
    }

    handleFrame(event) {
      let frame;
      try {
        frame = JSON.parse(event.data);
      } catch (e) {
        return;
      }
      if (!frame || typeof frame !== 'object') return;

      if (frame.kind === 'hostResult') {
        const waiter = this.pending.get(frame.id);
        if (!waiter) return;
        this.pending.delete(frame.id);
        if (frame.ok) {
          waiter.resolve(frame.result);
        } else {
          waiter.reject(
            new Error(frame.error && frame.error.message ? frame.error.message : 'host invoke failed')
          );
        }
        return;
      }

      if (frame.kind === 'hostEvent' && frame.envelope) {
        this.router.route(frame.envelope.channel, frame.envelope.result);
      }
    }

    rejectPending(id, err) {
      const waiter = this.pending.get(id);
      if (waiter) {
        this.pending.delete(id);
        waiter.reject(err);
      }
    }

    invoke(...callArgs) {
      const channel = callArgs[0];
      const context = callArgs[1];
      const args = callArgs.slice(2);

      this.ensureSocket();
      const id = 'host-' + (++this.sequence) + '-' + generateUid();

      return new Promise((resolve, reject) => {
        this.pending.set(id, { resolve, reject });
        const message = { kind: 'hostInvoke', id, channel, context, args };
        if (this.ready && this.socket && this.socket.readyState === 1) {
          try {
            this.socket.send(JSON.stringify(message));
          } catch (err) {
            this.pending.delete(id);
            reject(err);
          }
        } else {
          this.outbox.push(message);
        }
      });
    }
  }

  // ---------------------------------------------------------------------------
  // 7. Transport bridge: MessagePort <-> WebSocket mode=transport
  // ---------------------------------------------------------------------------
  class TransportBridge {
    constructor(port, urlForMode) {
      this.port = port;
      this.sessionId = null;
      this.opened = false;
      this.closed = false;
      this.socket = new WebSocket(urlForMode('transport'));

      this.socket.onmessage = (event) => this.handleSocketFrame(event);
      this.socket.onclose = () => {
        if (this.opened) this.shutdown('daemon bridge closed');
      };
      this.socket.onerror = () => {
        if (!this.opened) this.shutdown('daemon bridge unavailable');
      };

      this.port.onmessage = (event) => this.handlePortFrame(event);
      if (this.port.start) this.port.start();
    }

    shutdown(reason) {
      if (this.closed) return;
      this.closed = true;
      try {
        this.socket.close();
      } catch (e) {}
      try {
        this.port.postMessage({
          sessionId: this.sessionId || '',
          kind: 'close',
          code: 1000,
          reason: reason || 'transport closed',
        });
      } catch (e) {}
      try {
        this.port.close();
      } catch (e) {}
    }

    handleSocketFrame(event) {
      let frame;
      try {
        frame = JSON.parse(event.data);
      } catch (e) {
        return;
      }
      if (!frame || typeof frame !== 'object') return;

      if (frame.kind === 'open') {
        this.sessionId = frame.sessionId;
        this.opened = true;
        try {
          this.port.postMessage({ sessionId: this.sessionId, kind: 'open' });
        } catch (e) {
          this.shutdown('port closed');
        }
        return;
      }

      if (!this.opened) return;
      if (frame.kind === 'message' || frame.kind === 'close' || frame.kind === 'error') {
        try {
          this.port.postMessage(frame);
        } catch (e) {
          this.shutdown('port closed');
        }
      }
    }

    handlePortFrame(event) {
      if (this.closed) return;
      const data = event.data;
      if (!data || typeof data !== 'object') return;

      if (data.kind === 'close') {
        this.shutdown('client closed');
        return;
      }

      if (data.kind === 'message') {
        const frame = { kind: 'message' };
        if (data.json !== undefined) frame.json = data.json;
        else if (data.text !== undefined) frame.text = data.text;
        else if (data.binaryBase64 !== undefined) frame.binaryBase64 = data.binaryBase64;
        try {
          if (this.socket.readyState === 1) this.socket.send(JSON.stringify(frame));
        } catch (e) {
          this.shutdown('send failed');
        }
      }
    }
  }

  const openTransport = (port) => new TransportBridge(port, socketUrlFor);

  window.addEventListener('message', (event) => {
    if (event.source !== window) return;
    const data = event.data;
    if (!data || typeof data !== 'object' || data.type !== 'workbuddy:open-local-daemon-transport-port') {
      return;
    }
    const port = event.ports && event.ports[0];
    if (port) openTransport(port);
  });

  // ---------------------------------------------------------------------------
  // 8. Browser-backed window controls
  // ---------------------------------------------------------------------------
  function createWindowControls() {
    const controls = {
      minimize: () => Promise.resolve(),
      maximize: () => Promise.resolve(),
      close() {
        window.close();
        return Promise.resolve();
      },
      isMaximized: () => Promise.resolve(false),
      isFullscreen: () => Promise.resolve(!!document.fullscreenElement),
      isDevToolsOpened: () => Promise.resolve(false),
      setFullscreen(flag) {
        try {
          if (flag && document.documentElement.requestFullscreen) {
            return document.documentElement.requestFullscreen().then(() => {});
          }
          if (!flag && document.exitFullscreen) {
            return document.exitFullscreen().catch(() => {});
          }
        } catch (e) {}
        return Promise.resolve();
      },
      saveFileAs: () => Promise.resolve(false),
      printContent() {
        try {
          window.print();
        } catch (e) {}
        return Promise.resolve();
      },
      toggleFullscreen() {
        return controls
          .setFullscreen(!document.fullscreenElement)
          .then(() => !!document.fullscreenElement);
      },
      openStartupAnalysis: () => Promise.resolve(),
      startDrag: () => Promise.resolve(),
      stopDrag: () => Promise.resolve(),
      onMaximizeChange: (handler) => () => {},
      onFocusChange(handler) {
        const onFocus = () => handler(true);
        const onBlur = () => handler(false);
        window.addEventListener('focus', onFocus);
        window.addEventListener('blur', onBlur);
        return () => {
          window.removeEventListener('focus', onFocus);
          window.removeEventListener('blur', onBlur);
        };
      },
      onFullscreenChange(handler) {
        const onChange = () => handler(!!document.fullscreenElement);
        document.addEventListener('fullscreenchange', onChange);
        return () => document.removeEventListener('fullscreenchange', onChange);
      },
      onDevToolsOpenedChange: (handler) => () => {},
    };
    return controls;
  }

  // ---------------------------------------------------------------------------
  // 9. IPC invoke table and ipcRenderer facade
  // ---------------------------------------------------------------------------
  function createIpcHandlers(context) {
    const { windowControls, clipboard, machineId } = context;

    const handlers = {
      '__bootstrap': () => Promise.resolve({}),
      'app:getOpenUrlRendererGeneration': () => Promise.resolve(0),
      'app:consumePendingOpenUrls': () => Promise.resolve([]),
      'app:consumePendingWechatChatHistoryChips': () => Promise.resolve([]),
      'app:ackWechatChatHistoryChip': () => Promise.resolve(true),
      'workbuddy:machineId': () => Promise.resolve(machineId()),
      'workbuddy:network:isOnline': () => Promise.resolve(navigator.onLine),
      'workbuddy:window:isMaximized': () => Promise.resolve(false),
      'workbuddy:window:isFullscreen': () => Promise.resolve(!!document.fullscreenElement),
      'workbuddy:window:isDevToolsOpened': () => Promise.resolve(false),
      'workbuddy:window:toggleFullscreen': () => windowControls.toggleFullscreen(),
      'workbuddy:clipboard:readText': () => clipboard.readText(),
      'workbuddy:clipboard:writeText': (text) => clipboard.writeText(text),
      'workbuddy:clipboard:readImage': () => Promise.resolve(null),
      'workbuddy:clipboard:writeImage': () => Promise.resolve(true),
      'workbuddy:clipboard:write': (payload) => clipboard.writeText(payload && payload.text),
      'workbuddy:notification:isSupported': () => Promise.resolve(typeof Notification !== 'undefined'),
      'workbuddy:notification:requestRegistration': () => Promise.resolve(true),
      'workbuddy:notification:send': (payload) => {
        try {
          const options = payload || {};
          if (typeof Notification !== 'undefined') {
            new Notification(options.title || 'WorkBuddy', { body: options.body || '' });
          }
        } catch (e) {}
        return Promise.resolve(true);
      },
      'workbuddy:local-model:list': () => Promise.resolve([]),
      'workbuddy:local-model:llama-status': () =>
        Promise.resolve({ ready: false, cpu: '', memoryGB: 0, variant: 'cpu', arch: 'x64' }),
      'workbuddy:local-model:deployment-plan': () =>
        Promise.resolve({
          hardwareEligible: false,
          engine: { variant: 'cpu', ready: false, needsUpdate: false, deployStatus: null },
          models: [],
          system: { os: 'linux', arch: 'x64', cpu: '', memoryGB: 0 },
        }),
      'workbuddy:renderer:getPerformanceMetrics': () => Promise.resolve({}),
      'workbuddy:window:saveFileAs': () => Promise.resolve(false),
      'workbuddy:window:printContent': () => windowControls.printContent(),
      'workbuddy:opener:openUrl': (url) => openExternalUrl(String(url || '')),
      'workbuddy:opener:openUrlInBrowser': (url) => openExternalUrl(String(url || '')),
      'dialog:saveImage': (dataUrl, name) => Promise.resolve(saveDataUrl(dataUrl, name)),
      'workbuddy:local-daemon-transport:port': () => Promise.resolve(),
    };

    for (const channel of [
      'workbuddy:local-model:start-download',
      'workbuddy:local-model:pause-download',
      'workbuddy:local-model:toggle-enabled',
      'workbuddy:local-model:start-llama-download',
      'workbuddy:local-model:delete-llama',
      'workbuddy:local-model:delete-model',
      'workbuddy:local-model:set-engine-keep-alive',
    ]) {
      handlers[channel] = () => Promise.resolve(true);
    }

    return handlers;
  }

  function createIpcInvoker(handlers, hostBridge) {
    return function invokeIpc(channel, ...callArgs) {
      if (Object.prototype.hasOwnProperty.call(handlers, channel)) {
        return handlers[channel](...callArgs);
      }
      if (channel === 'wb:invoke') {
        return hostBridge.invoke(...callArgs);
      }
      return Promise.resolve(null);
    };
  }

  const SYNC_CONSTANT_REPLIES = {
    'app:getOpenUrlRendererGeneration': 0,
    'workbuddy:window:isMaximized': false,
    'workbuddy:window:isFullscreen': false,
    'workbuddy:window:isDevToolsOpened': false,
  };

  function createIpcRenderer(invokeIpc, ipcBus) {
    return {
      invoke: invokeIpc,
      send(channel) {
        if (channel === 'renderer:ready') console.info('[wb-shim] renderer:ready');
      },
      sendSync(channel) {
        if (Object.prototype.hasOwnProperty.call(SYNC_CONSTANT_REPLIES, channel)) {
          return SYNC_CONSTANT_REPLIES[channel];
        }
        if (channel === 'workbuddy:host-platform:get-sync') {
          return {
            platform: 'linux',
            arch: 'x64',
            hostArch: 'x64',
            appVersion: VERSION,
            configDir: CONFIG_DIR,
            isDev: false,
            probe: { resolvedBy: 'browser' },
          };
        }
        return null;
      },
      postMessage(channel, message, transfer) {
        if (channel === 'workbuddy:local-daemon-transport:port' && transfer && transfer[0]) {
          openTransport(transfer[0]);
        }
      },
      on(channel, listener) {
        return ipcBus.subscribe(channel, (payload) => listener({}, payload));
      },
      once(channel, listener) {
        const off = ipcBus.subscribe(channel, (payload) => {
          off();
          listener({}, payload);
        });
        return off;
      },
      removeListener(channel, listener) {
        ipcBus.unsubscribe(channel, listener);
      },
      off(channel, listener) {
        ipcBus.unsubscribe(channel, listener);
      },
    };
  }

  // ---------------------------------------------------------------------------
  // 10. desktopHost facade (the object Electron preload normally exposes)
  // ---------------------------------------------------------------------------
  function createDesktopHost(context) {
    const { hostBus, ipcRenderer, windowControls, clipboard } = context;

    return {
      platform: 'linux',
      appVersion: VERSION,
      configDir: CONFIG_DIR,
      isDev: false,
      machineId: () => Promise.resolve(getMachineId()),
      network: {
        isOnline: () => Promise.resolve(navigator.onLine),
        onStateChanged(handler) {
          const onOnline = () => handler(true);
          const onOffline = () => handler(false);
          window.addEventListener('online', onOnline);
          window.addEventListener('offline', onOffline);
          return () => {
            window.removeEventListener('online', onOnline);
            window.removeEventListener('offline', onOffline);
          };
        },
      },
      app: {
        getBootstrapInfo: () => Promise.resolve({}),
        getPendingDisplayLanguageMigration: () => Promise.resolve(null),
        completeDisplayLanguageMigration: () => Promise.resolve(),
        consumePendingOpenUrls: () => Promise.resolve([]),
        consumePendingWechatChatHistoryChips: () => Promise.resolve([]),
        ackWechatChatHistoryChip: () => Promise.resolve(true),
      },
      invoke: () => Promise.resolve(null),
      events: {
        on: (event, handler) => hostBus.subscribe(event, handler),
      },
      window: {
        getCurrentWindow: () => windowControls,
      },
      opener: {
        openUrl: (url) => openExternalUrl(String(url)),
        openUrlInBrowser: (url) => openExternalUrl(String(url)),
      },
      browserData: {
        clear: () => Promise.resolve(),
      },
      browserDeviceEmulation: {
        set: () => Promise.resolve(),
      },
      localFile: {
        open: () => Promise.resolve(null),
      },
      dialog: {
        open(options) {
          return new Promise((resolve) => {
            try {
              const picker = document.createElement('input');
              picker.type = 'file';
              const properties = (options && options.properties) || [];
              picker.multiple = properties.indexOf('multiSelections') >= 0;
              if (properties.indexOf('openDirectory') >= 0) picker.webkitdirectory = true;
              if (options && Array.isArray(options.filters)) {
                let extensions = [];
                for (const filter of options.filters) {
                  if (filter && Array.isArray(filter.extensions)) {
                    extensions = extensions.concat(filter.extensions);
                  }
                }
                if (extensions.length) {
                  picker.accept = extensions.map((ext) => '.' + ext).join(',');
                }
              }
              picker.onchange = () => {
                const files = Array.from(picker.files || []);
                if (!files.length) {
                  resolve({ canceled: true, filePaths: [] });
                  return;
                }
                resolve({
                  canceled: false,
                  filePaths: files.map((file) => file.name),
                  files,
                });
              };
              picker.click();
            } catch (e) {
              resolve({ canceled: true, filePaths: [] });
            }
          });
        },
        showMessageBox(options) {
          const buttons = options && Array.isArray(options.buttons) ? options.buttons : [];
          const message = (options && options.message) || '';
          let response = 0;
          try {
            if (buttons.length > 1 && typeof window.confirm === 'function') {
              response = window.confirm(message) ? 0 : Math.max(0, buttons.length - 1);
            }
          } catch (e) {}
          return Promise.resolve({ response, checkboxChecked: false });
        },
        saveImage: (dataUrl, name) => Promise.resolve(saveDataUrl(dataUrl, name)),
      },
      clipboard: {
        readText: clipboard.readText,
        readImage: () => Promise.resolve(null),
        writeText: clipboard.writeText,
        writeImage: () => Promise.resolve(true),
        write: (payload) => clipboard.writeText(payload && payload.text),
      },
      notification: {
        isSupported: () => Promise.resolve(typeof Notification !== 'undefined'),
        requestRegistration: () => Promise.resolve(true),
        sendNotification(payload) {
          try {
            if (typeof Notification !== 'undefined') {
              new Notification(
                (payload && payload.title) || 'WorkBuddy',
                { body: (payload && payload.body) || '' }
              );
            }
          } catch (e) {}
          return Promise.resolve(true);
        },
      },
      globalShortcut: {
        updateToggleWindow: () => Promise.resolve(true),
        onRegistrationStatus: (handler) => () => {},
      },
      localModels: {
        list: () => Promise.resolve([]),
        startDownload: () => Promise.resolve(),
        pauseDownload: () => Promise.resolve(),
        toggleEnabled: () => Promise.resolve(),
        onProgress: (handler) => () => {},
        getLlamaStatus: () =>
          Promise.resolve({ ready: false, cpu: '', memoryGB: 0, variant: 'cpu', arch: 'x64' }),
        startLlamaDownload: () => Promise.resolve(),
        deleteLlamaServer: () => Promise.resolve(),
        deleteModel: () => Promise.resolve(),
        getDeploymentPlan: () =>
          Promise.resolve({
            hardwareEligible: false,
            engine: { variant: 'cpu', ready: false, needsUpdate: false, deployStatus: null },
            models: [],
            system: { os: 'linux', arch: 'x64', cpu: '', memoryGB: 0 },
          }),
        setEngineKeepAlive: () => Promise.resolve(),
        onPlanUpdate: (handler) => () => {},
      },
      performance: {
        getRendererMetrics: () => Promise.resolve({}),
      },
      ipcRenderer,
    };
  }

  // ---------------------------------------------------------------------------
  // 11. Assemble modules and expose the preload-compatible globals
  // ---------------------------------------------------------------------------
  // The renderer rewrites some remote https images to `wb-cover://cover/?u=...`
  // when it believes it is running in the desktop app. Browsers cannot load
  // that custom scheme, so unwrap it back to the original https URL in time.
  function installCoverUrlBridge() {
    function rewriteCoverUrl(value) {
      if (typeof value !== 'string' || !value.startsWith('wb-cover://cover/?u=')) return value;
      try {
        const decoded = decodeURIComponent(value.slice('wb-cover://cover/?u='.length));
        return /^https?:\/\//i.test(decoded) ? decoded : value;
      } catch {
        return value;
      }
    }
    try {
      const descriptor = Object.getOwnPropertyDescriptor(HTMLImageElement.prototype, 'src');
      if (descriptor && typeof descriptor.set === 'function') {
        Object.defineProperty(HTMLImageElement.prototype, 'src', {
          configurable: true,
          enumerable: descriptor.enumerable,
          get: descriptor.get,
          set(value) { descriptor.set.call(this, rewriteCoverUrl(value)); },
        });
      }
      const originalSetAttribute = Element.prototype.setAttribute;
      Element.prototype.setAttribute = function (name, value) {
        if (this instanceof HTMLImageElement && String(name).toLowerCase() === 'src') {
          return originalSetAttribute.call(this, name, rewriteCoverUrl(value));
        }
        return originalSetAttribute.call(this, name, value);
      };
    } catch {}
  }

  installCoverUrlBridge();
  installRandomUuidFallback();

  const reportDiag = createDiagReporter();
  installConsoleDiag(reportDiag);
  const debug = createDebugRecorder(reportDiag);
  installOpenRecorder(debug);
  const clipboard = createClipboardBridge(debug);

  const wbBus = new TopicBus();
  const hostBus = new TopicBus();
  const ipcBus = new TopicBus();

  const router = new DaemonEventRouter(wbBus, hostBus, ipcBus, showLoginBanner);
  const hostBridge = new HostBridge(socketUrlFor, router);
  const windowControls = createWindowControls();

  const ipcHandlers = createIpcHandlers({ windowControls, clipboard, machineId: getMachineId });
  const invokeIpc = createIpcInvoker(ipcHandlers, hostBridge);
  const ipcRenderer = createIpcRenderer(invokeIpc, ipcBus);
  const desktopHost = createDesktopHost({ hostBus, ipcRenderer, windowControls, clipboard });

  window.workbuddyDesktop = desktopHost;
  window.vscode = {
    webUtils: {
      getPathForFile: () => '',
    },
  };
  window.__hostPlatform = Object.freeze({ platform: 'linux', arch: 'x64', hostArch: 'x64' });
  window.__hostPlatformProbe = Object.freeze({ resolvedBy: 'browser' });
  window.__WORKBUDDY_VERSION__ = VERSION;
  window.__workbuddyStartupPerfD = { drain: () => [] };
  // Web 适配层没有桌面主进程的本地 PTY 终端能力。提供与 Electron preload 同形的
  // 完整 bridge（list/create/close/rename/attach/poll/input/resize/detach），
  // 避免渲染层 useConversationTerminals 调 list() 时抛 "t.list is not a function"。
  window.__workbuddyDevtoolsTerminal = {
    list: async () => [],
    create: async () => {
      throw new Error('Web 模式下暂不支持终端');
    },
    close: async () => ({ ok: true }),
    rename: async (sessionId, title) => ({ id: sessionId, title, cwd: '', status: 'exited' }),
    attach: async () => {
      throw new Error('Web 模式下暂不支持终端');
    },
    poll: () => ({ events: [] }),
    input: async () => {},
    resize: async () => {},
    detach: async () => {},
  };
  window.__workbuddyResourceMonitor = { on: () => () => {} };
  window.__wbWebAdapter = true;

  window.__wbInvoke = (...callArgs) =>
    hostBridge.invoke(...callArgs).catch((err) => {
      throw err instanceof Error ? err : new Error(String(err));
    });
  window.__wbOn = (channel, listener) => wbBus.subscribe(channel, listener);
  window.__wbOff = (channel, listener) => {
    wbBus.unsubscribe(channel, listener);
  };
  window.__wbEventBridge = (callback) => router.addBridge(callback);
  window.__wbBrowserPreviewSurfaceAck = () => {};

  let browserTabsRevision = 0;
  window.__wbBrowserTabs = {
    invoke(payload) {
      const type = payload && payload.type;
      if (type === 'snapshot') {
        return Promise.resolve({ revision: browserTabsRevision, pages: [], groups: [] });
      }
      if (type === 'capture-context') {
        return Promise.resolve({});
      }
      browserTabsRevision += 1;
      return Promise.resolve({ ok: true });
    },
    layout() {},
  };

  const noop = () => {};
  const resolveVoid = () => Promise.resolve();
  const resolveWith = (value) => () => Promise.resolve(value);
  const returnNoop = () => noop;

  window.__setShortcutRecordingState = noop;
  window.__openStartupAnalysis = noop;
  window.__getStartupTraceid = resolveWith('');
  window.__signalStartupFirstPaint = resolveVoid;
  window.__signalFirstLocalListRendered = resolveVoid;
  window.__signalConversationIntent = resolveWith(false);
  window.__onRemoteWindowCloseRequest = returnNoop;
  window.__markRemoteWindowCloseReady = resolveVoid;
  window.__confirmRemoteWindowClose = resolveVoid;
  window.__cancelRemoteWindowClose = resolveVoid;
  window.__getTdocImportPreloadUrl = resolveWith('');
  window.__getTdocPreviewPreloadUrl = resolveWith('');
  window.__getHostWebviewPreloadUrl = resolveWith('');
  window.__getLexiangWebviewPreloadUrl = resolveWith('');
  window.__getClientMenuPreloadUrl = resolveWith('');
  window.__setTencentDocsLanguage = resolveVoid;
  window.__setTencentDocsTheme = resolveVoid;

  // Renderer patches navigator.clipboard through the host bridge in Electron.
  try {
    if (navigator.clipboard) {
      navigator.clipboard.writeText = (text) => clipboard.writeText(text);
    }
  } catch (e) {}

  // Open the host channel early so daemon events are not missed.
  hostBridge.ensureSocket();

  installBillingIframeWorkaround();

  // The window controls belong to the Electron frame; inside fnOS iframes
  // they are meaningless, so hide them.
  try {
    const style = document.createElement('style');
    style.id = 'wb-nas-style';
    style.textContent = '#workbuddy-window-controls-container{display:none!important}';
    (document.head || document.documentElement).appendChild(style);
  } catch (e) {}

  console.info('[wb-shim] WorkBuddy NAS bridge installed');
})();
