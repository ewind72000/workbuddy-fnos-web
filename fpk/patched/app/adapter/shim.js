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

  // The renderer's mobile layout is driven by the `wb-mobile-layout` body
  // class, which the main shell adds through its own ResizeObserver.  Child
  // windows (settings, search, ...) render the same shell but never run that
  // hook, so on a phone they stay in desktop layout inside a 337px-wide
  // window.  This helper adds the missing mobile class and drops the shell's
  // hard-coded 400px min-width.  Embedded ima / lexiang pages get dedicated
  // mobile treatments in installMobileImaPanel / installMobileLexiangHint.
  function installMobileLayoutFixes() {
    try {
      const MOBILE_BREAKPOINT = 600;
      const MOBILE_EXIT_BREAKPOINT = 624;

      // 1) Remove the shell's inline `min-width: 400px` on narrow windows.
      const style = document.createElement('style');
      style.id = 'wb-mobile-fix-style';
      style.textContent =
        '@media (max-width: 599.98px){.layout-window-frame{min-width:0!important}}';
      (document.head || document.documentElement).appendChild(style);

      let mobile = false;
      const syncLayoutClass = () => {
        if (!document.body) return;
        const width = window.innerWidth;
        if (!mobile && width < MOBILE_BREAKPOINT) mobile = true;
        else if (mobile && width >= MOBILE_EXIT_BREAKPOINT) mobile = false;
        if (mobile) {
          if (!document.body.classList.contains('wb-mobile-layout')) {
            document.body.classList.add('wb-mobile-layout');
          }
        } else if (document.body.classList.contains('wb-mobile-layout')) {
          // The shell's own hook may still want the class within its 24px
          // hysteresis window; only remove it once we are comfortably wide.
          document.body.classList.remove('wb-mobile-layout');
        }
      };
      const onReady = () => {
        syncLayoutClass();
        window.addEventListener('resize', syncLayoutClass);
      };
      if (document.body) onReady();
      else document.addEventListener('DOMContentLoaded', onReady, { once: true });
    } catch (e) {}
  }

  // The ima "知识库" panel embeds https://ima.qq.com/open-wikis in an iframe.
  // That page chooses its WorkBuddy host bridge by User-Agent and only works
  // with the host's ima authorization when the UA contains WorkBuddy/LearnBuddy
  // (the fnOS desktop app's own Chromium).  In an ordinary browser — on a PC
  // as well as on a phone — it drops to its own login view or an error page.
  // That page is also a fixed desktop layout (~880px wide) that gets clipped
  // on a phone.  So unless the UA is WorkBuddy's own, we hide the iframe and
  // draw a native list / search / preview panel on top of it, using the same
  // host-side extension API (window.wb.extensions.invoke('ima', ...)).
  function installMobileImaPanel() {
    try {
      const MOBILE_BREAKPOINT = 600;
      const MAX_TEXT_PREVIEW = 400000;
      const BACK_SVG =
        '<svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M15 5l-7 7 7 7"/></svg>';
      const REFRESH_SVG =
        '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M20 11a8 8 0 1 0-2.3 5.7"/><path d="M20 4v7h-7"/></svg>';
      const OPEN_SVG =
        '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M14 4h6v6"/><path d="M20 4L10 14"/><path d="M11 5H5v14h14v-6"/></svg>';
      const FOLDER_SVG =
        '<svg width="22" height="22" viewBox="0 0 24 24" fill="currentColor"><path d="M10.4 4.5H5a2 2 0 0 0-2 2V18a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2V8.5a2 2 0 0 0-2-2h-7.2l-1.9-2.1z"/></svg>';
      const FILE_SVG =
        '<svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linejoin="round"><path d="M6 3h8l4 4v14H6z"/><path d="M14 3v4h4"/></svg>';

      const invokeIma = async (method, params) => {
        const bridge = window.wb;
        if (!bridge || !bridge.extensions || typeof bridge.extensions.invoke !== 'function') {
          throw new Error('ima 扩展接口不可用');
        }
        const res = await bridge.extensions.invoke('ima', method, params || {});
        if (
          res &&
          typeof res === 'object' &&
          res.ret_code !== undefined &&
          Number(res.ret_code) !== 0
        ) {
          throw new Error(res.err_msg || res.message || 'ima 接口调用失败');
        }
        return res;
      };
      const errorText = (err) =>
        (err && err.message) || String(err) || '加载失败';

      if (!document.getElementById('wb-ima-mobile-style')) {
        const style = document.createElement('style');
        style.id = 'wb-ima-mobile-style';
        style.textContent = `
.wb-ima-m{position:absolute;inset:0;z-index:5;display:flex;flex-direction:column;min-height:0;box-sizing:border-box;background:var(--vscode-editor-background,#fff);color:var(--vscode-foreground,#1f2328);font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;-webkit-tap-highlight-color:transparent}
.wb-ima-m *{box-sizing:border-box}
.wb-ima-m__bar{display:flex;align-items:center;gap:2px;padding:6px 8px 4px;flex:0 0 auto}
.wb-ima-m__iconbtn{display:inline-flex;align-items:center;justify-content:center;width:36px;height:36px;flex:0 0 36px;padding:0;border:0;border-radius:8px;background:transparent;color:inherit;cursor:pointer}
.wb-ima-m__iconbtn:active{background:var(--vscode-toolbar-hoverBackground,rgba(128,128,128,.18))}
.wb-ima-m__title{flex:1 1 auto;min-width:0;padding:0 4px;font-size:15px;font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.wb-ima-m__search{display:flex;gap:6px;padding:0 10px 8px;flex:0 0 auto}
.wb-ima-m__search input{flex:1 1 auto;min-width:0;height:36px;padding:0 10px;border:1px solid var(--vscode-input-border,var(--vscode-widget-border,rgba(128,128,128,.35)));border-radius:8px;background:var(--vscode-input-background,#fff);color:var(--vscode-input-foreground,inherit);font-size:14px;outline:none;-webkit-appearance:none;appearance:none}
.wb-ima-m__search input:focus{border-color:var(--vscode-focusBorder,#0a84ff)}
.wb-ima-m__search-btn{flex:0 0 auto;height:36px;padding:0 12px;border:0;border-radius:8px;background:var(--vscode-button-background,#0a84ff);color:var(--vscode-button-foreground,#fff);font-size:14px;cursor:pointer}
.wb-ima-m__crumb{flex:0 0 auto;padding:0 12px 6px;font-size:12px;line-height:1.4;opacity:.6;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.wb-ima-m__scroll{flex:1 1 auto;min-height:0;overflow-y:auto;-webkit-overflow-scrolling:touch;padding:0 8px 24px}
.wb-ima-m__loading,.wb-ima-m__empty{padding:28px 10px;text-align:center;font-size:13px;opacity:.6}
.wb-ima-m__error{margin:14px 2px;padding:12px;border:1px solid rgba(220,70,70,.35);border-radius:8px;background:rgba(220,70,70,.08);font-size:13px;line-height:1.55;word-break:break-word}
.wb-ima-m__retry{margin-top:8px;padding:4px 12px;border:1px solid currentColor;border-radius:6px;background:transparent;color:inherit;font-size:12px;cursor:pointer}
.wb-ima-m__section{margin:12px 4px 4px;font-size:12px;font-weight:600;opacity:.55}
.wb-ima-m__card{display:flex;align-items:center;gap:10px;width:100%;margin:6px 0;padding:12px 10px;border:1px solid var(--vscode-widget-border,rgba(128,128,128,.22));border-radius:10px;background:var(--vscode-sideBar-background,var(--vscode-editor-background,#fff));color:inherit;font:inherit;text-align:left;cursor:pointer}
.wb-ima-m__card:active{background:var(--vscode-list-hoverBackground,rgba(128,128,128,.12))}
.wb-ima-m__row{display:flex;align-items:center;gap:10px;width:100%;padding:11px 6px;border:0;border-bottom:1px solid var(--vscode-widget-border,rgba(128,128,128,.14));background:transparent;color:inherit;font:inherit;text-align:left;cursor:pointer}
.wb-ima-m__row:active{background:var(--vscode-list-hoverBackground,rgba(128,128,128,.12))}
.wb-ima-m__icon{display:inline-flex;flex:0 0 28px;width:28px;height:28px;align-items:center;justify-content:center;font-size:20px;line-height:1;opacity:.7}
.wb-ima-m__info{display:flex;flex:1 1 auto;min-width:0;flex-direction:column;gap:2px}
.wb-ima-m__name{font-size:14px;line-height:1.35;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.wb-ima-m__meta{font-size:11px;line-height:1.3;opacity:.55;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.wb-ima-m__chev{flex:0 0 auto;font-size:20px;line-height:1;opacity:.4}
.wb-ima-m__more{display:block;width:100%;margin:10px 0 0;padding:10px;border:0;border-radius:8px;background:var(--vscode-list-hoverBackground,rgba(128,128,128,.12));color:inherit;font-size:13px;cursor:pointer}
.wb-ima-m__more:disabled{opacity:.5}
.wb-ima-m__notice{margin:8px 2px;padding:10px 12px;border:1px solid rgba(210,150,0,.35);border-radius:8px;background:rgba(210,150,0,.08);font-size:12px;line-height:1.55;word-break:break-word}
.wb-ima-m__preview{display:flex;flex-direction:column;gap:8px;min-height:100%}
.wb-ima-m__image{display:block;max-width:100%;height:auto;margin:0 auto;border-radius:6px}
.wb-ima-m__text{margin:0;padding:12px;border:1px solid var(--vscode-widget-border,rgba(128,128,128,.22));border-radius:8px;background:var(--vscode-editor-background,#fff);font:12px/1.65 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;white-space:pre-wrap;word-break:break-word;overflow-wrap:anywhere}
.wb-ima-m__frame{display:block;width:100%;height:70vh;min-height:420px;border:1px solid var(--vscode-widget-border,rgba(128,128,128,.22));border-radius:8px;background:#fff}
.wb-ima-m--dark{background:#1f1f1f;color:#e6e6e6}
.wb-ima-m--dark .wb-ima-m__search input{background:#2a2a2a;border-color:#454545;color:#e6e6e6}
.wb-ima-m--dark .wb-ima-m__text{background:#1b1b1b;border-color:#3a3a3a}
.wb-ima-m--dark .wb-ima-m__card{background:#252526;border-color:#3a3a3a}
.wb-ima-m--dark .wb-ima-m__notice,.wb-ima-m--dark .wb-ima-m__error{background:rgba(255,255,255,.04)}
.wb-ima-m-host iframe.ima-library-view__iframe{display:none!important}
.wb-ima-m-host{position:relative!important}
@media (min-width:600px){
  .wb-ima-m{padding:0 24px}
  .wb-ima-m__bar,.wb-ima-m__search,.wb-ima-m__crumb,.wb-ima-m__scroll{width:100%;max-width:760px;margin-left:auto;margin-right:auto}
}
`;
        (document.head || document.documentElement).appendChild(style);
      }

      const el = (tag, cls, text) => {
        const node = document.createElement(tag);
        if (cls) node.className = cls;
        if (text !== undefined && text !== null) node.textContent = String(text);
        return node;
      };

      const isDark = () => {
        if (!document.body) return false;
        return (
          document.body.classList.contains('vscode-dark') ||
          document.body.classList.contains('vscode-high-contrast') ||
          document.body.classList.contains('dark')
        );
      };

      let ui = null;
      let state = null;
      let hostView = null;
      let lastKey = '';

      const createState = () => ({
        screen: 'home',
        groups: [],
        groupsLoading: false,
        groupsError: '',
        groupsReq: 0,
        kbQuery: '',
        kbResults: [],
        kbSearching: false,
        kbSearchError: '',
        kbSearchReq: 0,
        kb: null,
        path: [],
        folderId: null,
        items: [],
        cursor: null,
        isEnd: true,
        filesLoading: false,
        filesError: '',
        filesReq: 0,
        fileQuery: '',
        fileResults: null,
        fileSearching: false,
        fileSearchError: '',
        fileSearchReq: 0,
        preview: null,
        previewReq: 0,
      });

      const loadGroups = async () => {
        const st = state;
        if (!st) return;
        const req = ++st.groupsReq;
        st.groupsLoading = true;
        st.groupsError = '';
        render();
        try {
          const res = await invokeIma('kbList', {});
          if (!state || state !== st || st.groupsReq !== req) return;
          const raw = res && Array.isArray(res.groups) ? res.groups : [];
          const groups = [];
          for (const group of raw) {
            if (!group || !Array.isArray(group.items)) continue;
            const items = [];
            for (const item of group.items) {
              if (!item) continue;
              items.push({
                id: item.id,
                name: item.name || '未命名知识库',
                description: item.description || '',
                fileCount: item.fileCount,
              });
            }
            if (items.length) groups.push({ type: group.type, typeName: group.typeName || '知识库', items });
          }
          st.groups = groups;
          st.groupsLoading = false;
          render();
        } catch (err) {
          if (!state || state !== st || st.groupsReq !== req) return;
          st.groupsLoading = false;
          st.groupsError = errorText(err);
          render();
        }
      };

      const runKbSearch = async (queryRaw) => {
        const st = state;
        if (!st) return;
        const query = String(queryRaw || '').trim();
        st.kbQuery = query;
        const req = ++st.kbSearchReq;
        st.kbSearchError = '';
        if (!query) {
          st.kbResults = [];
          st.kbSearching = false;
          render();
          return;
        }
        st.kbSearching = true;
        render();
        try {
          const res = await invokeIma('kbSearch', { query: query, limit: 30 });
          if (!state || state !== st || st.kbSearchReq !== req) return;
          const list = res && Array.isArray(res.items) ? res.items : [];
          st.kbResults = list
            .filter((item) => item && item.id)
            .map((item) => ({
              id: item.id,
              name: item.name || item.title || '未命名知识库',
              description: item.description || '',
            }));
          st.kbSearching = false;
          render();
        } catch (err) {
          if (!state || state !== st || st.kbSearchReq !== req) return;
          st.kbSearching = false;
          st.kbSearchError = errorText(err);
          render();
        }
      };

      const runFileSearch = async (queryRaw) => {
        const st = state;
        if (!st || !st.kb) return;
        const query = String(queryRaw || '').trim();
        st.fileQuery = query;
        const req = ++st.fileSearchReq;
        st.fileSearchError = '';
        if (!query) {
          st.fileResults = null;
          st.fileSearching = false;
          render();
          return;
        }
        st.fileSearching = true;
        render();
        try {
          const res = await invokeIma('filesSearch', {
            kbId: st.kb.id,
            q: query,
            limit: 50,
          });
          if (!state || state !== st || st.fileSearchReq !== req) return;
          const list = res && Array.isArray(res.items) ? res.items : [];
          st.fileResults = list.filter((item) => item && !item.isFolder);
          st.fileSearching = false;
          render();
        } catch (err) {
          if (!state || state !== st || st.fileSearchReq !== req) return;
          st.fileSearching = false;
          st.fileSearchError = errorText(err);
          render();
        }
      };

      const loadFiles = async (reset) => {
        const st = state;
        if (!st || !st.kb) return;
        const req = ++st.filesReq;
        if (reset) {
          st.items = [];
          st.cursor = null;
          st.isEnd = true;
          st.filesError = '';
        }
        st.filesLoading = true;
        render();
        try {
          const params = { kbId: st.kb.id, limit: 50 };
          if (st.folderId) params.folderId = st.folderId;
          if (!reset && st.cursor) params.cursor = st.cursor;
          const res = await invokeIma('filesList', params);
          if (!state || state !== st || st.filesReq !== req) return;
          const items = res && Array.isArray(res.items) ? res.items : [];
          if (reset) st.items = items;
          else st.items = st.items.concat(items);
          st.isEnd = !res || res.isEnd !== false;
          st.cursor = st.isEnd ? null : res && res.nextCursor ? res.nextCursor : null;
          st.filesLoading = false;
          render();
        } catch (err) {
          if (!state || state !== st || st.filesReq !== req) return;
          st.filesLoading = false;
          st.filesError = errorText(err);
          render();
        }
      };

      const openKb = (kb) => {
        const st = state;
        if (!st || !kb) return;
        st.screen = 'kb';
        st.kb = { id: kb.id, name: kb.name || '知识库' };
        st.path = [];
        st.folderId = null;
        st.items = [];
        st.cursor = null;
        st.isEnd = true;
        st.filesError = '';
        st.filesReq++;
        st.fileQuery = '';
        st.fileResults = null;
        st.fileSearchError = '';
        st.fileSearchReq++;
        if (ui) ui.input.value = '';
        render();
        loadFiles(true);
      };

      const enterFolder = (item) => {
        const st = state;
        if (!st) return;
        const info = item.folderInfo || {};
        let folderId = info.folder_id || item.folder_id || item.mediaId || '';
        if (folderId) folderId = String(folderId);
        if (!folderId) return;
        st.path.push({ id: folderId, name: item.title || item.name || '文件夹' });
        st.folderId = folderId;
        st.items = [];
        st.cursor = null;
        st.isEnd = true;
        st.filesError = '';
        st.filesReq++;
        loadFiles(true);
      };

      const openPreview = async (item) => {
        const st = state;
        if (!st || !item) return;
        const req = ++st.previewReq;
        st.screen = 'preview';
        st.preview = {
          item: item,
          title: item.title || item.name || '文件',
          loading: true,
          kind: 'loading',
          content: '',
          src: '',
          message: '',
          openUrl: '',
        };
        render();
        try {
          const view = await invokeIma('filesViewUrl', { fileId: item.mediaId });
          if (!state || state !== st || st.previewReq !== req) return;
          const pv = st.preview;
          const type = Number(item.mediaType);
          const downloadUrl = view && view.download_url ? String(view.download_url) : '';
          const previewUrl = view && view.preview_url ? String(view.preview_url) : '';
          pv.openUrl = previewUrl || downloadUrl;
          if (type === 11) {
            pv.loading = false;
            pv.kind = 'note';
            pv.message =
              'ima 笔记的预览依赖 ima 网页端登录，当前环境无法直接显示。可在电脑端 ima 中查看这篇笔记。';
          } else if (type === 9) {
            if (!downloadUrl) throw new Error('未获取到图片地址');
            pv.loading = false;
            pv.kind = 'image';
            pv.src = downloadUrl;
          } else if (type === 6 || type === 7) {
            if (!downloadUrl) throw new Error('未获取到文件地址');
            const contentRes = await invokeIma('filesContent', { url: downloadUrl });
            if (!state || state !== st || st.previewReq !== req) return;
            const content =
              contentRes && typeof contentRes.content === 'string' ? contentRes.content : '';
            pv.loading = false;
            pv.kind = 'text';
            pv.content = content;
            if (content.length > MAX_TEXT_PREVIEW) {
              pv.content = content.slice(0, MAX_TEXT_PREVIEW);
              pv.message = '内容较长，仅显示前 ' + MAX_TEXT_PREVIEW + ' 个字符。';
            }
          } else if (previewUrl) {
            pv.loading = false;
            pv.kind = 'iframe';
            pv.src = previewUrl;
            pv.message = '若预览空白或提示加载失败，可点击右上角按钮在新窗口打开并登录 ima。';
          } else if (downloadUrl) {
            pv.loading = false;
            pv.kind = 'unsupported';
            pv.message = '该文件暂不支持在线上预览，可点击右上角按钮在新窗口打开或下载。';
          } else {
            pv.loading = false;
            pv.kind = 'unsupported';
            pv.message = '该文件暂不支持在手机上预览。';
          }
          render();
        } catch (err) {
          if (!state || state !== st || st.previewReq !== req) return;
          if (st.preview) {
            st.preview.loading = false;
            st.preview.kind = 'error';
            st.preview.message = errorText(err);
          }
          render();
        }
      };

      const goBack = () => {
        const st = state;
        if (!st || !ui) return;
        if (st.screen === 'preview') {
          st.screen = 'kb';
          st.preview = null;
          st.previewReq++;
          render();
          return;
        }
        if (st.screen === 'kb') {
          if (st.fileResults !== null || st.fileSearching || st.fileSearchError) {
            st.fileQuery = '';
            st.fileResults = null;
            st.fileSearchError = '';
            st.fileSearching = false;
            st.fileSearchReq++;
            ui.input.value = '';
            render();
            return;
          }
          if (st.path.length) {
            st.path.pop();
            st.folderId = st.path.length ? st.path[st.path.length - 1].id : null;
            loadFiles(true);
            return;
          }
          st.screen = 'home';
          st.kb = null;
          st.path = [];
          st.folderId = null;
          st.items = [];
          st.cursor = null;
          st.isEnd = true;
          st.filesError = '';
          st.filesReq++;
          st.fileQuery = '';
          st.fileResults = null;
          st.fileSearchError = '';
          st.fileSearchReq++;
          ui.input.value = st.kbQuery || '';
          render();
          return;
        }
        if (st.screen === 'home' && st.kbQuery) {
          st.kbQuery = '';
          st.kbResults = [];
          st.kbSearchError = '';
          st.kbSearching = false;
          st.kbSearchReq++;
          ui.input.value = '';
          render();
        }
      };

      const searchSubmit = () => {
        const st = state;
        if (!st || !ui) return;
        const q = ui.input.value.trim();
        if (st.screen === 'home') {
          if (!q) {
            st.kbQuery = '';
            st.kbResults = [];
            st.kbSearchError = '';
            st.kbSearching = false;
            st.kbSearchReq++;
            render();
            return;
          }
          runKbSearch(q);
        } else if (st.screen === 'kb') {
          if (!q) {
            st.fileQuery = '';
            st.fileResults = null;
            st.fileSearchError = '';
            st.fileSearching = false;
            st.fileSearchReq++;
            render();
            return;
          }
          runFileSearch(q);
        }
      };

      const refreshCurrent = () => {
        const st = state;
        if (!st) return;
        if (st.screen === 'home') {
          if (st.kbQuery) runKbSearch(st.kbQuery);
          else loadGroups();
        } else if (st.screen === 'kb') {
          if (st.fileQuery) runFileSearch(st.fileQuery);
          else loadFiles(true);
        } else if (st.screen === 'preview' && st.preview && st.preview.item) {
          openPreview(st.preview.item);
        }
      };

      const openExternally = () => {
        const st = state;
        if (!st) return;
        let url = 'https://ima.qq.com/open-wikis';
        if (st.screen === 'preview' && st.preview && st.preview.openUrl) {
          url = st.preview.openUrl;
        }
        window.open(url, '_blank', 'noopener,noreferrer');
      };

      const errorBlock = (message, retry) => {
        const box = el('div', 'wb-ima-m__error', message || '加载失败');
        if (retry) {
          const b = el('button', 'wb-ima-m__retry', '重试');
          b.type = 'button';
          b.addEventListener('click', retry);
          box.appendChild(document.createElement('br'));
          box.appendChild(b);
        }
        return box;
      };

      const sectionTitle = (text) => el('div', 'wb-ima-m__section', text);

      const kbCard = (kb) => {
        const card = el('button', 'wb-ima-m__card');
        card.type = 'button';
        const icon = el('span', 'wb-ima-m__icon', (kb.name || '?').trim().charAt(0) || '?');
        const info = el('span', 'wb-ima-m__info');
        info.appendChild(el('span', 'wb-ima-m__name', kb.name || '未命名知识库'));
        const metaParts = [];
        if (kb.fileCount !== undefined && kb.fileCount !== null) metaParts.push(kb.fileCount + ' 个文件');
        if (kb.description) metaParts.push(kb.description);
        if (metaParts.length) info.appendChild(el('span', 'wb-ima-m__meta', metaParts.join(' · ')));
        card.appendChild(icon);
        card.appendChild(info);
        card.appendChild(el('span', 'wb-ima-m__chev', '›'));
        card.addEventListener('click', () => openKb(kb));
        return card;
      };

      const fileRow = (item) => {
        const row = el('button', 'wb-ima-m__row');
        row.type = 'button';
        const isFolder = !!item.isFolder;
        const icon = el('span', 'wb-ima-m__icon');
        icon.innerHTML = isFolder ? FOLDER_SVG : FILE_SVG;
        const info = el('span', 'wb-ima-m__info');
        info.appendChild(el('span', 'wb-ima-m__name', item.title || item.name || '未命名'));
        const metaParts = [];
        if (item.mediaTypeInfo && item.mediaTypeInfo.name) metaParts.push(item.mediaTypeInfo.name);
        if (item.introduction) metaParts.push(item.introduction);
        else if (item.timeWording) metaParts.push(item.timeWording);
        if (metaParts.length) info.appendChild(el('span', 'wb-ima-m__meta', metaParts.join(' · ')));
        row.appendChild(icon);
        row.appendChild(info);
        if (isFolder) row.appendChild(el('span', 'wb-ima-m__chev', '›'));
        row.addEventListener('click', () => {
          if (!state || state.screen !== 'kb') return;
          if (isFolder) enterFolder(item);
          else openPreview(item);
        });
        return row;
      };

      const ensureUi = () => {
        if (ui) return ui;
        const root = el('div', 'wb-ima-m');
        root.id = 'wb-ima-mobile-root';
        const bar = el('div', 'wb-ima-m__bar');
        const back = el('button', 'wb-ima-m__iconbtn');
        back.type = 'button';
        back.setAttribute('aria-label', '返回');
        back.title = '返回';
        back.innerHTML = BACK_SVG;
        const title = el('div', 'wb-ima-m__title', 'ima 知识库');
        const openButton = el('button', 'wb-ima-m__iconbtn');
        openButton.type = 'button';
        openButton.setAttribute('aria-label', '在新窗口打开');
        openButton.title = '在新窗口打开';
        openButton.innerHTML = OPEN_SVG;
        const refreshButton = el('button', 'wb-ima-m__iconbtn');
        refreshButton.type = 'button';
        refreshButton.setAttribute('aria-label', '刷新');
        refreshButton.title = '刷新';
        refreshButton.innerHTML = REFRESH_SVG;
        bar.appendChild(back);
        bar.appendChild(title);
        bar.appendChild(openButton);
        bar.appendChild(refreshButton);
        const search = el('div', 'wb-ima-m__search');
        const input = document.createElement('input');
        input.type = 'search';
        input.setAttribute('enterkeyhint', 'search');
        input.setAttribute('autocomplete', 'off');
        input.setAttribute('spellcheck', 'false');
        input.setAttribute('aria-label', '搜索知识库或文件');
        const searchButton = el('button', 'wb-ima-m__search-btn', '搜索');
        searchButton.type = 'button';
        search.appendChild(input);
        search.appendChild(searchButton);
        const crumb = el('div', 'wb-ima-m__crumb');
        const body = el('div', 'wb-ima-m__scroll');
        root.appendChild(bar);
        root.appendChild(search);
        root.appendChild(crumb);
        root.appendChild(body);
        ui = { root, back, title, openButton, refreshButton, search, input, searchButton, crumb, body };
        back.addEventListener('click', goBack);
        openButton.addEventListener('click', openExternally);
        refreshButton.addEventListener('click', refreshCurrent);
        searchButton.addEventListener('click', searchSubmit);
        input.addEventListener('keydown', (event) => {
          if (event.key === 'Enter') {
            event.preventDefault();
            searchSubmit();
          }
        });
        return ui;
      };

      const render = () => {
        if (!ui || !state) return;
        const st = state;
        ui.root.classList.toggle('wb-ima-m--dark', isDark());
        const screen = st.screen;

        ui.title.textContent =
          screen === 'home'
            ? 'ima 知识库'
            : screen === 'kb'
              ? (st.kb && st.kb.name) || 'ima 知识库'
              : (st.preview && st.preview.title) || '预览';

        ui.back.style.display = screen === 'home' && !st.kbQuery ? 'none' : '';
        ui.search.style.display = screen === 'preview' ? 'none' : '';
        ui.input.placeholder =
          screen === 'home' ? '搜索知识库' : screen === 'kb' ? '在当前知识库中搜索' : '';

        let crumbText = '';
        if (screen === 'kb' && st.kb) {
          const parts = [st.kb.name];
          st.path.forEach((part) => parts.push(part.name));
          crumbText = parts.join(' / ');
          if (st.fileResults !== null && st.fileQuery) crumbText += ' · 搜索 “' + st.fileQuery + '”';
        } else if (screen === 'preview' && st.kb) {
          const parts = [st.kb.name];
          st.path.forEach((part) => parts.push(part.name));
          crumbText = parts.join(' / ');
        } else if (screen === 'home' && st.kbQuery) {
          crumbText = '搜索 “' + st.kbQuery + '”';
        }
        ui.crumb.textContent = crumbText;
        ui.crumb.style.display = crumbText ? '' : 'none';

        const body = ui.body;
        while (body.firstChild) body.removeChild(body.firstChild);
        body.className = 'wb-ima-m__scroll' + (screen === 'preview' ? ' wb-ima-m__preview' : '');

        if (screen === 'home') {
          if (st.kbSearching) {
            body.appendChild(el('div', 'wb-ima-m__loading', '搜索中…'));
          } else if (st.kbSearchError) {
            body.appendChild(errorBlock(st.kbSearchError, () => runKbSearch(st.kbQuery)));
          } else if (st.kbQuery) {
            const list = st.kbResults || [];
            if (!list.length) {
              body.appendChild(el('div', 'wb-ima-m__empty', '没有找到匹配的知识库'));
            } else {
              body.appendChild(sectionTitle('搜索结果（' + list.length + '）'));
              list.forEach((kb) => body.appendChild(kbCard(kb)));
            }
          } else if (st.groupsLoading && st.groups.length === 0) {
            body.appendChild(el('div', 'wb-ima-m__loading', '加载中…'));
          } else if (st.groupsError && st.groups.length === 0) {
            body.appendChild(errorBlock(st.groupsError, loadGroups));
          } else if (!st.groups.length) {
            body.appendChild(el('div', 'wb-ima-m__empty', '还没有知识库'));
          } else {
            st.groups.forEach((group) => {
              if (!group.items || !group.items.length) return;
              body.appendChild(sectionTitle(group.typeName || '知识库'));
              group.items.forEach((kb) => body.appendChild(kbCard(kb)));
            });
          }
        } else if (screen === 'kb') {
          if (st.fileSearching) {
            body.appendChild(el('div', 'wb-ima-m__loading', '搜索中…'));
          } else if (st.fileSearchError) {
            body.appendChild(errorBlock(st.fileSearchError, () => runFileSearch(st.fileQuery)));
          } else if (st.fileResults !== null) {
            const list = st.fileResults;
            if (!list.length) {
              body.appendChild(
                el('div', 'wb-ima-m__empty', '没有找到与 “' + st.fileQuery + '” 相关的文件')
              );
            } else {
              list.forEach((item) => body.appendChild(fileRow(item)));
            }
          } else if (st.filesLoading && st.items.length === 0) {
            body.appendChild(el('div', 'wb-ima-m__loading', '加载中…'));
          } else if (st.filesError && st.items.length === 0) {
            body.appendChild(errorBlock(st.filesError, () => loadFiles(true)));
          } else {
            if (!st.items.length) {
              body.appendChild(el('div', 'wb-ima-m__empty', '这个文件夹还是空的'));
            }
            st.items.forEach((item) => body.appendChild(fileRow(item)));
            if (st.filesError) body.appendChild(errorBlock(st.filesError, () => loadFiles(true)));
            if (!st.isEnd) {
              const more = el('button', 'wb-ima-m__more', st.filesLoading ? '加载中…' : '加载更多');
              more.type = 'button';
              more.disabled = !!st.filesLoading;
              more.addEventListener('click', () => loadFiles(false));
              body.appendChild(more);
            }
          }
        } else if (screen === 'preview') {
          const pv = st.preview;
          if (!pv || pv.loading) {
            body.appendChild(el('div', 'wb-ima-m__loading', '加载中…'));
          } else if (pv.kind === 'error') {
            body.appendChild(errorBlock(pv.message || '加载失败', () => openPreview(pv.item)));
          } else if (pv.kind === 'image') {
            const img = document.createElement('img');
            img.className = 'wb-ima-m__image';
            img.alt = pv.title || '图片';
            img.src = pv.src;
            img.addEventListener('error', () => {
              if (!img.parentNode) return;
              img.parentNode.insertBefore(
                el('div', 'wb-ima-m__notice', '图片无法加载，可点击右上角按钮在新窗口打开。'),
                img
              );
            });
            body.appendChild(img);
          } else if (pv.kind === 'text') {
            const pre = el('pre', 'wb-ima-m__text');
            pre.textContent = pv.content || '（空内容）';
            body.appendChild(pre);
            if (pv.message) body.appendChild(el('div', 'wb-ima-m__notice', pv.message));
          } else if (pv.kind === 'iframe') {
            if (pv.message) body.appendChild(el('div', 'wb-ima-m__notice', pv.message));
            const frame = document.createElement('iframe');
            frame.className = 'wb-ima-m__frame';
            frame.src = pv.src;
            frame.title = pv.title || '预览';
            body.appendChild(frame);
          } else {
            if (pv.message) body.appendChild(el('div', 'wb-ima-m__notice', pv.message));
          }
        }

        const key =
          screen +
          '|' +
          (st.kb ? st.kb.id : '') +
          '|' +
          st.path.map((part) => part.id).join('/') +
          '|' +
          (st.fileQuery || '') +
          '|' +
          (st.preview && st.preview.item ? st.preview.item.mediaId : '');
        if (key !== lastKey) {
          lastKey = key;
          body.scrollTop = 0;
        }
      };

      const mount = (view) => {
        if (!view) return;
        if (!ui) ensureUi();
        view.classList.add('wb-ima-m-host');
        if (ui.root.parentNode !== view) view.insertBefore(ui.root, view.firstChild);
        hostView = view;
        if (!state) {
          state = createState();
          render();
          loadGroups();
        } else {
          render();
        }
      };

      const unmount = () => {
        if (hostView) hostView.classList.remove('wb-ima-m-host');
        if (ui && ui.root && ui.root.parentNode) ui.root.parentNode.removeChild(ui.root);
        hostView = null;
      };

      let scheduled = false;
      const sync = () => {
        const narrow = window.innerWidth < MOBILE_BREAKPOINT;
        // Only WorkBuddy's own embedded Chromium carries the UA that loads the
        // remote page's WorkBuddyBridge; everywhere else use the native panel.
        const workbuddyUA = /workbuddy|learnbuddy/i.test(navigator.userAgent || '');
        const useNative = narrow || !workbuddyUA;
        const view = document.querySelector('.ima-library-view');
        const visible = !!view && view.getClientRects().length > 0;
        if (!useNative || !view || !visible) {
          unmount();
          return;
        }
        const mounted = !!(ui && ui.root && ui.root.parentNode === view && hostView === view);
        if (!mounted) mount(view);
      };
      const schedule = () => {
        if (scheduled) return;
        scheduled = true;
        requestAnimationFrame(() => {
          scheduled = false;
          sync();
        });
      };

      new MutationObserver(schedule).observe(document.documentElement, {
        childList: true,
        subtree: true,
      });
      window.addEventListener('resize', schedule);
      if (document.body) schedule();
      else document.addEventListener('DOMContentLoaded', schedule, { once: true });
    } catch (e) {}
  }

  // lexiang's embedded OAuth page is rendered in an iframe in Web mode.  On a
  // phone its "微信登录" button opens a weixin:// deep link which the WebView
  // cannot handle (ERR_UNKNOWN_URL_SCHEME); on a desktop browser the page can
  // stay on its login screen or go blank after a redirect while the host polls
  // for the authorization result.  Add a small banner above the embedded page
  // that explains how to finish authorization and offers fallbacks: the other
  // login methods on a phone, or opening the authorization URL in a new tab
  // plus a reload button on a desktop.
  function installMobileLexiangHint() {
    try {
      const MOBILE_BREAKPOINT = 600;
      const MOBILE_HINT =
        '如果「微信登录」打不开或出现 ERR_UNKNOWN_URL_SCHEME，请改用「其他登录方式」中的手机号或腾讯统一身份登录，或在电脑端完成授权。';
      const DESKTOP_HINT =
        '请在下方完成乐享授权（微信扫码等），授权成功后会自动连接。如果页面空白或一直停在登录页，可以点「新窗口打开授权页」，授权完成后回到这里即可。';
      if (!document.getElementById('wb-lexiang-mobile-style')) {
        const style = document.createElement('style');
        style.id = 'wb-lexiang-mobile-style';
        style.textContent = `
.wb-lexiang-m-host{overflow:hidden!important}
.wb-lexiang-m-host > .lexiang-auth-webview{flex:1 1 0%!important;height:auto!important;min-height:0!important}
.wb-lexiang-m-hint{flex:0 0 auto;display:flex;flex-direction:column;gap:6px;margin:0 0 8px;padding:9px 10px;border:1px solid rgba(210,150,0,.35);border-radius:8px;background:rgba(210,150,0,.08);font-size:12px;line-height:1.55;color:var(--vscode-foreground,#1f2328)}
.wb-lexiang-m-hint--dark{background:rgba(255,255,255,.05);color:#e6e6e6}
.wb-lexiang-m-hint__text{word-break:break-word}
.wb-lexiang-m-hint__actions{display:flex;flex-wrap:wrap;gap:8px}
.wb-lexiang-m-hint__btn{padding:4px 10px;border:1px solid currentColor;border-radius:6px;background:transparent;color:inherit;font-size:12px;cursor:pointer}
@media (min-width:600px){.wb-lexiang-m-hint{width:calc(100% - 32px);max-width:760px;margin:0 auto 10px;padding:9px 12px;font-size:13px}}
`;
        (document.head || document.documentElement).appendChild(style);
      }

      const isDark = () => {
        if (!document.body) return false;
        return (
          document.body.classList.contains('vscode-dark') ||
          document.body.classList.contains('vscode-high-contrast') ||
          document.body.classList.contains('dark')
        );
      };

      const removeHint = (container) => {
        const hint = container.querySelector(':scope > .wb-lexiang-m-hint');
        if (hint && hint.parentNode) hint.parentNode.removeChild(hint);
      };

      const buildHint = (container, narrow) => {
        const hint = document.createElement('div');
        hint.className = 'wb-lexiang-m-hint';
        const text = document.createElement('div');
        text.className = 'wb-lexiang-m-hint__text';
        text.textContent = narrow ? MOBILE_HINT : DESKTOP_HINT;
        hint.appendChild(text);
        const actions = document.createElement('div');
        actions.className = 'wb-lexiang-m-hint__actions';
        if (!narrow) {
          const openButton = document.createElement('button');
          openButton.type = 'button';
          openButton.className = 'wb-lexiang-m-hint__btn';
          openButton.textContent = '新窗口打开授权页';
          openButton.addEventListener('click', () => {
            const frame = container.querySelector('iframe.lexiang-auth-webview');
            if (!frame || !frame.src) return;
            window.open(frame.src, '_blank', 'noopener,noreferrer');
          });
          actions.appendChild(openButton);
        }
        const reloadButton = document.createElement('button');
        reloadButton.type = 'button';
        reloadButton.className = 'wb-lexiang-m-hint__btn';
        reloadButton.textContent = '刷新授权页';
        reloadButton.addEventListener('click', () => {
          const frame = container.querySelector('iframe.lexiang-auth-webview');
          if (!frame) return;
          frame.src = frame.src;
        });
        actions.appendChild(reloadButton);
        hint.appendChild(actions);
        return hint;
      };

      const ensureHint = (container) => {
        const mode = window.innerWidth < MOBILE_BREAKPOINT ? 'narrow' : 'wide';
        let hint = container.querySelector(':scope > .wb-lexiang-m-hint');
        if (hint && hint.getAttribute('data-mode') !== mode) {
          hint.parentNode.removeChild(hint);
          hint = null;
        }
        if (!hint) {
          hint = buildHint(container, mode === 'narrow');
          hint.setAttribute('data-mode', mode);
          container.insertBefore(hint, container.firstChild);
        }
        hint.classList.toggle('wb-lexiang-m-hint--dark', isDark());
      };

      let scheduled = false;
      const sync = () => {
        scheduled = false;
        const containers = document.querySelectorAll('.lexiang-auth-webview-container');
        containers.forEach((container) => {
          const frame = container.querySelector('iframe.lexiang-auth-webview');
          if (!frame) {
            container.classList.remove('wb-lexiang-m-host');
            removeHint(container);
            return;
          }
          container.classList.add('wb-lexiang-m-host');
          ensureHint(container);
        });
      };
      const schedule = () => {
        if (scheduled) return;
        scheduled = true;
        requestAnimationFrame(sync);
      };

      new MutationObserver(schedule).observe(document.documentElement, {
        childList: true,
        subtree: true,
      });
      window.addEventListener('resize', schedule);
      if (document.body) schedule();
      else document.addEventListener('DOMContentLoaded', schedule, { once: true });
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
    constructor(urlForMode, router, localInvoke) {
      this.urlForMode = urlForMode;
      this.router = router;
      this.localInvoke = typeof localInvoke === 'function' ? localInvoke : null;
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

      if (this.localInvoke) {
        try {
          const handled = this.localInvoke(channel, context, args);
          if (handled && handled.handled) {
            return Promise.resolve(handled.result).catch((err) => {
              throw err instanceof Error ? err : new Error(String(err));
            });
          }
        } catch (err) {
          return Promise.reject(err instanceof Error ? err : new Error(String(err)));
        }
      }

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
  // 6.5 Web window manager: browser-side emulation of the Electron
  //     wb.windows / menu bridge (child window apps are same-origin iframes)
  // ---------------------------------------------------------------------------
  const WEB_WINDOW_QUERY = new URLSearchParams(location.search);
  const WEB_CHILD_WINDOW_ID = WEB_WINDOW_QUERY.get('windowId') || '';
  const WEB_CHILD_APP_ID =
    WEB_WINDOW_QUERY.get('windowAppId') || WEB_WINDOW_QUERY.get('windowKind') || '';
  const IS_WEB_CHILD_WINDOW =
    window.parent !== window && !!WEB_CHILD_WINDOW_ID && !!WEB_CHILD_APP_ID;
  const WEB_TARGET_ORIGIN =
    location.origin && location.origin !== 'null' ? location.origin : '*';

  function extractBridgeEventName(args) {
    for (const value of args || []) {
      if (typeof value === 'string' && value.indexOf('wb:') === 0) return value;
    }
    return args && typeof args[0] === 'string' ? args[0] : '';
  }

  function createParentWindowClient({ router, selfWindowId }) {
    const pending = new Map();
    let sequence = 0;
    const origin = WEB_TARGET_ORIGIN;

    window.addEventListener('message', (event) => {
      if (event.source !== window.parent) return;
      const data = event.data;
      if (!data || typeof data !== 'object') return;

      if (data.__wbWindowsRpcResult === true) {
        const waiter = pending.get(data.id);
        if (!waiter) return;
        pending.delete(data.id);
        clearTimeout(waiter.timer);
        if (data.ok) waiter.resolve(data.result);
        else waiter.reject(new Error(data.error || 'window bridge request failed'));
        return;
      }

      if (data.__wbWindowsEvent === true && typeof data.event === 'string') {
        router.route('wb:event', { event: data.event, payload: data.payload });
      }
    });

    function request(method, args) {
      return new Promise((resolve, reject) => {
        const id = 'wbrpc-' + (++sequence) + '-' + generateUid();
        const timer = setTimeout(() => {
          if (!pending.has(id)) return;
          pending.delete(id);
          reject(new Error('window bridge request timed out'));
        }, 15000);
        pending.set(id, { resolve, reject, timer });
        try {
          window.parent.postMessage(
            {
              __wbWindowsRpc: true,
              id,
              windowId: selfWindowId,
              method,
              args: Array.isArray(args) ? args : [],
            },
            origin
          );
        } catch (err) {
          clearTimeout(timer);
          pending.delete(id);
          reject(err);
        }
      });
    }

    return {
      windowId: selfWindowId,
      request,
      invokeWindow(method, args) {
        const payload = Array.isArray(args) ? args : [];
        if (method === 'executeMenuCommand') {
          return request('executeMenuCommand', payload);
        }
        return request('wb.windows', [method, payload]);
      },
    };
  }

  function createWebWindowManager({ router }) {
    const MAIN_ID = 'main';
    const WINDOW_APP_DEFAULTS = {
      'global-search': { width: 800, height: 640, single: true, title: 'WorkBuddy 搜索' },
      settings: { width: 900, height: 680, single: true, title: '设置' },
      conversation: { width: 640, height: 800, single: true, title: 'WorkBuddy' },
      'developer-profile': { width: 640, height: 720, single: true, title: '开发者资料' },
      'image-viewer': { width: 960, height: 720, single: true, title: '图片查看' },
      office: { width: 1440, height: 900, single: false, title: '办公文档' },
      'buddy-app': { width: 1440, height: 852, single: false, title: 'Buddy App' },
      'im-reaction-users': { width: 320, height: 322, single: false, title: '表情回应' },
      'im-merge-detail': { width: 560, height: 720, single: false, title: '合并详情' },
      'wechat-chat-history': { width: 560, height: 720, single: false, title: '聊天记录' },
      demo: { width: 760, height: 680, single: false, title: 'Demo' },
    };

    const windows = new Map();
    const mainWindow = {
      windowId: MAIN_ID,
      appId: MAIN_ID,
      ownerModuleId: MAIN_ID,
      businessId: undefined,
      openedAt: Date.now(),
      lastActiveAt: Date.now(),
      lastOpenParams: undefined,
      sessionState: undefined,
      queue: [],
      isMain: true,
      closed: false,
      minimized: false,
      maximized: false,
      fullscreen: false,
      alwaysOnTop: false,
    };
    windows.set(MAIN_ID, mainWindow);

    let layer = null;
    let taskbar = null;
    let zCounter = 100;
    let nativeIdCounter = 0;
    let lastFocusedEditable = null;

    function appConfig(appId) {
      return (
        WINDOW_APP_DEFAULTS[appId] || {
          width: 800,
          height: 600,
          single: false,
          title: 'WorkBuddy',
        }
      );
    }

    function errorResult(message, code) {
      return { __wbError: true, message, code };
    }

    function injectStyles() {
      if (document.getElementById('wb-web-windows-style')) return;
      const style = document.createElement('style');
      style.id = 'wb-web-windows-style';
      style.textContent = [
        '#wb-web-window-layer{position:fixed;inset:0;z-index:2147482000;pointer-events:none;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif}',
        '.wb-web-window{position:absolute;display:flex;flex-direction:column;pointer-events:auto;background:#fff;border-radius:10px;overflow:hidden;box-shadow:0 18px 60px rgba(0,0,0,.34),0 0 0 1px rgba(0,0,0,.12);animation:wb-web-window-in .16s ease-out}',
        '.wb-web-window-frame{flex:1;width:100%;height:100%;border:0;background:#fff}',
        '.wb-web-window-minimized{display:none!important}',
        '.wb-web-window-maximized,.wb-web-window-fullscreen{left:0!important;top:0!important;width:100vw!important;height:100vh!important;border-radius:0!important}',
        '@keyframes wb-web-window-in{from{opacity:0;transform:translateY(8px) scale(.985)}to{opacity:1;transform:none}}',
        '#wb-web-window-taskbar{position:fixed;left:50%;bottom:18px;transform:translateX(-50%);z-index:2147482500;display:none;gap:8px;align-items:center;padding:6px;border-radius:10px;background:rgba(24,24,28,.82);backdrop-filter:blur(8px);box-shadow:0 8px 24px rgba(0,0,0,.3)}',
        '.wb-web-taskbar-chip{display:inline-flex;align-items:center;gap:8px;border:0;border-radius:7px;padding:6px 10px;background:rgba(255,255,255,.14);color:#fff;font:13px/1.2 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;cursor:pointer;max-width:220px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}',
        '.wb-web-taskbar-chip:hover{background:rgba(255,255,255,.24)}',
        '.wb-web-taskbar-close{font-size:15px;line-height:1;opacity:.75;padding:0 2px}',
        '.wb-web-taskbar-close:hover{opacity:1}',
        '#wb-web-toast-host{position:fixed;left:50%;bottom:28px;transform:translateX(-50%);z-index:2147483600;display:flex;flex-direction:column;align-items:center;gap:8px;pointer-events:none}',
        '.wb-web-toast{max-width:min(560px,86vw);padding:10px 16px;border-radius:9px;background:rgba(24,24,28,.92);color:#fff;font:13.5px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;box-shadow:0 8px 28px rgba(0,0,0,.3);transition:opacity .25s,transform .25s}',
        '.wb-web-toast-out{opacity:0;transform:translateY(6px)}',
        '.wb-web-modal-overlay{position:fixed;inset:0;z-index:2147483700;display:flex;align-items:center;justify-content:center;background:rgba(0,0,0,.32);font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif}',
        '.wb-web-modal{width:min(460px,88vw);background:#fff;border-radius:12px;box-shadow:0 24px 70px rgba(0,0,0,.35);overflow:hidden;color:#1f2329}',
        '.wb-web-modal-title{padding:16px 20px 4px;font-size:16px;font-weight:600}',
        '.wb-web-modal-body{padding:10px 20px 4px;font-size:13px;line-height:1.7;color:#4b5563;white-space:pre-line;word-break:break-word}',
        '.wb-web-modal-actions{display:flex;justify-content:flex-end;padding:14px 20px 16px}',
        '.wb-web-modal-button{border:0;border-radius:7px;padding:7px 18px;background:#006eff;color:#fff;font-size:13px;cursor:pointer}',
        '.wb-web-modal-button:hover{background:#0059d6}',
      ].join('\n');
      (document.head || document.documentElement).appendChild(style);
    }

    function ensureLayer() {
      if (layer && layer.isConnected) return layer;
      const root = document.body || document.documentElement;
      if (!root) return null;
      injectStyles();
      layer = document.createElement('div');
      layer.id = 'wb-web-window-layer';
      root.appendChild(layer);
      taskbar = document.createElement('div');
      taskbar.id = 'wb-web-window-taskbar';
      root.appendChild(taskbar);
      return layer;
    }

    function showToast(message) {
      try {
        injectStyles();
        const root = document.body || document.documentElement;
        if (!root) return;
        let host = document.getElementById('wb-web-toast-host');
        if (!host) {
          host = document.createElement('div');
          host.id = 'wb-web-toast-host';
          root.appendChild(host);
        }
        const toast = document.createElement('div');
        toast.className = 'wb-web-toast';
        toast.setAttribute('role', 'status');
        toast.textContent = message;
        host.appendChild(toast);
        setTimeout(() => {
          toast.classList.add('wb-web-toast-out');
          setTimeout(() => toast.remove(), 280);
        }, 3600);
      } catch (e) {}
    }

    function showAboutDialog() {
      try {
        injectStyles();
        const root = document.body || document.documentElement;
        if (!root) return;
        const overlay = document.createElement('div');
        overlay.className = 'wb-web-modal-overlay';
        const box = document.createElement('div');
        box.className = 'wb-web-modal';
        box.setAttribute('role', 'dialog');
        box.setAttribute('aria-modal', 'true');
        box.setAttribute('aria-label', '关于 WorkBuddy');
        const title = document.createElement('div');
        title.className = 'wb-web-modal-title';
        title.textContent = '关于 WorkBuddy';
        const body = document.createElement('div');
        body.className = 'wb-web-modal-body';
        body.textContent =
          'WorkBuddy ' +
          VERSION +
          '\nWeb 模式（workbuddy-fnos-web）\n运行环境：' +
          (navigator.userAgent || '浏览器');
        const actions = document.createElement('div');
        actions.className = 'wb-web-modal-actions';
        const ok = document.createElement('button');
        ok.type = 'button';
        ok.className = 'wb-web-modal-button';
        ok.textContent = '确定';
        const onKey = (event) => {
          if (event.key === 'Escape') close();
        };
        const close = () => {
          overlay.remove();
          document.removeEventListener('keydown', onKey, true);
        };
        ok.addEventListener('click', close);
        overlay.addEventListener('click', (event) => {
          if (event.target === overlay) close();
        });
        document.addEventListener('keydown', onKey, true);
        actions.appendChild(ok);
        box.appendChild(title);
        box.appendChild(body);
        box.appendChild(actions);
        overlay.appendChild(box);
        root.appendChild(overlay);
        try {
          ok.focus();
        } catch (e) {}
      } catch (e) {}
    }

    function resolveLogsDir() {
      if (typeof window.__WB_LOG_DIR__ === 'string' && window.__WB_LOG_DIR__) {
        return window.__WB_LOG_DIR__;
      }
      const dir = String(CONFIG_DIR || '');
      const stripped = dir.replace(/[\\/]\.workbuddy[\\/]?$/, '');
      if (stripped !== dir) return stripped + '/logs';
      const idx = Math.max(dir.lastIndexOf('/'), dir.lastIndexOf('\\'));
      return idx > 0 ? dir.slice(0, idx) + '/logs' : dir + '/logs';
    }

    function buildAppUrl(win) {
      const cfg = appConfig(win.appId);
      const params = new URLSearchParams();
      params.set('windowAppId', win.appId);
      params.set('windowKind', win.appId);
      params.set('windowId', win.windowId);
      params.set('windowPreset', 'utility');
      params.set('windowControls', 'close,minimize,maximize');
      params.set('windowControlPosition', 'platform-default');
      params.set('windowCreatedAt', String(win.openedAt));
      if (ACCESS_TOKEN) params.set('token', ACCESS_TOKEN);
      void cfg;
      return location.pathname + '?' + params.toString();
    }

    function refreshTaskbar() {
      if (!taskbar) return;
      const minimized = [];
      for (const win of windows.values()) {
        if (!win.isMain && !win.closed && win.minimized) minimized.push(win);
      }
      taskbar.textContent = '';
      if (!minimized.length) {
        taskbar.style.display = 'none';
        return;
      }
      taskbar.style.display = 'flex';
      for (const win of minimized) {
        const chip = document.createElement('button');
        chip.type = 'button';
        chip.className = 'wb-web-taskbar-chip';
        chip.title = '恢复窗口';
        const label = document.createElement('span');
        label.textContent = appConfig(win.appId).title || win.appId;
        const close = document.createElement('span');
        close.className = 'wb-web-taskbar-close';
        close.textContent = '×';
        close.title = '关闭';
        close.addEventListener('click', (event) => {
          event.stopPropagation();
          closeWindow(win.windowId);
        });
        chip.addEventListener('click', () => focusWindow(win.windowId));
        chip.appendChild(label);
        chip.appendChild(close);
        taskbar.appendChild(chip);
      }
    }

    function applyWindowState(win) {
      const el = win.el;
      if (!el) return;
      el.classList.toggle('wb-web-window-minimized', !!win.minimized);
      el.classList.toggle('wb-web-window-maximized', !!win.maximized);
      el.classList.toggle('wb-web-window-fullscreen', !!win.fullscreen);
      el.style.zIndex = String(win.zIndex || 101);
      if (win.maximized || win.fullscreen) return;
      if (win.rect) {
        el.style.left = win.rect.left + 'px';
        el.style.top = win.rect.top + 'px';
        el.style.width = win.rect.width + 'px';
        el.style.height = win.rect.height + 'px';
      }
    }

    function placeWindow(win) {
      const cfg = appConfig(win.appId);
      const vw = Math.max(320, window.innerWidth || 1280);
      const vh = Math.max(240, window.innerHeight || 800);
      const width = Math.min(cfg.width || 800, Math.max(320, vw - 24));
      const height = Math.min(cfg.height || 600, Math.max(220, vh - 24));
      const offset = (nativeIdCounter % 6) * 24;
      const rawLeft = Math.round((vw - width) / 2 + offset - 36);
      const rawTop = Math.round((vh - height) / 2 + offset - 24);
      const left = Math.max(8, Math.min(vw - width - 8, rawLeft));
      const top = Math.max(8, Math.min(vh - height - 8, rawTop));
      win.rect = { left, top, width, height };
    }

    function createWindowDom(win) {
      const targetLayer = ensureLayer();
      if (!targetLayer) return;
      const cfg = appConfig(win.appId);
      const el = document.createElement('div');
      el.className = 'wb-web-window';
      el.dataset.windowId = win.windowId;
      el.dataset.appId = win.appId;
      el.style.zIndex = String(win.zIndex || 101);
      placeWindow(win);

      const iframe = document.createElement('iframe');
      iframe.className = 'wb-web-window-frame';
      iframe.title = cfg.title || 'WorkBuddy';
      iframe.setAttribute('allow', 'clipboard-read; clipboard-write; fullscreen');
      iframe.src = buildAppUrl(win);
      iframe.addEventListener('load', () => {
        win.loaded = true;
        win.lastActiveAt = Date.now();
      });
      el.appendChild(iframe);
      el.addEventListener(
        'pointerdown',
        () => {
          focusWindow(win.windowId);
        },
        true
      );
      targetLayer.appendChild(el);
      win.el = el;
      win.iframe = iframe;
      applyWindowState(win);
    }

    function pruneQueue(win) {
      if (!win.queue.length) return;
      const now = Date.now();
      win.queue = win.queue.filter((item) => item.expiresAt > now);
    }

    function postToChild(win, data) {
      if (!win.iframe) return;
      try {
        const target = win.iframe.contentWindow;
        if (target) target.postMessage(data, WEB_TARGET_ORIGIN);
      } catch (e) {}
    }

    function dispatchDelivery(win, delivery) {
      if (win.isMain) {
        router.route('wb:event', { event: 'wb:windows:message', payload: delivery });
      } else {
        postToChild(win, {
          __wbWindowsEvent: true,
          event: 'wb:windows:message',
          payload: delivery,
        });
      }
    }

    function enqueueDelivery(targetWindowId, kind, payload, options) {
      const target = windows.get(targetWindowId);
      if (!target || target.closed) return undefined;
      pruneQueue(target);
      const now = Date.now();
      const opts = options || {};
      const delivery = {
        deliveryId: 'window-message:' + generateUid(),
        targetWindowId,
        kind,
        payload,
        createdAt: now,
        expiresAt: now + 5 * 60 * 1000,
      };
      if (opts.sourceWindowId) delivery.sourceWindowId = opts.sourceWindowId;
      if (opts.channel) delivery.channel = opts.channel;
      if (target.queue.length >= 100) target.queue.shift();
      target.queue.push(delivery);
      dispatchDelivery(target, delivery);
      return delivery;
    }

    function broadcastWindowEvent(event, payload) {
      router.route('wb:event', { event, payload });
      for (const win of windows.values()) {
        if (win.isMain || win.closed) continue;
        postToChild(win, { __wbWindowsEvent: true, event, payload });
      }
    }

    function focusWindow(windowId) {
      let target = null;
      if (typeof windowId === 'number') {
        for (const win of windows.values()) {
          if (win.nativeWindowId === windowId && !win.closed) {
            target = win;
            break;
          }
        }
      } else if (typeof windowId === 'string') {
        target = windows.get(windowId) || null;
      }
      if (!target || target.closed) return false;
      if (target.isMain) {
        target.lastActiveAt = Date.now();
        // Desktop 里主窗口置前后会盖住其它窗口；Web 模式里子窗口是浮层，
        // 用最小化模拟“主窗口回到最前”，子窗口仍在任务栏里可恢复。
        let minimizedAny = false;
        for (const other of windows.values()) {
          if (other.isMain || other.closed || other.minimized) continue;
          other.minimized = true;
          applyWindowState(other);
          minimizedAny = true;
        }
        if (minimizedAny) refreshTaskbar();
        try {
          window.focus();
        } catch (e) {}
        return true;
      }
      if (target.minimized) {
        target.minimized = false;
        refreshTaskbar();
      }
      target.lastActiveAt = Date.now();
      target.zIndex = ++zCounter + 100;
      applyWindowState(target);
      try {
        if (target.iframe && target.iframe.contentWindow) target.iframe.contentWindow.focus();
      } catch (e) {}
      return true;
    }

    function closeWindow(windowId) {
      const win = windows.get(windowId);
      if (!win || win.closed) return false;
      win.closed = true;
      if (win.el && win.el.parentNode) win.el.parentNode.removeChild(win.el);
      if (win.iframe && win.iframe.parentNode) win.iframe.parentNode.removeChild(win.iframe);
      win.el = null;
      win.iframe = null;
      windows.delete(windowId);
      refreshTaskbar();
      broadcastWindowEvent('wb:windows:closed', {
        type: 'closed',
        windowId: win.windowId,
        appId: win.appId,
        ownerModuleId: win.ownerModuleId,
      });
      return true;
    }

    function listWindows(filter) {
      const wanted =
        filter && typeof filter === 'object' ? filter.appId ?? filter.kind : undefined;
      const result = [];
      for (const win of windows.values()) {
        if (win.closed) continue;
        if (wanted && win.appId !== wanted) continue;
        result.push({
          windowId: win.windowId,
          appId: win.appId,
          ownerModuleId: win.ownerModuleId,
          businessId: win.businessId,
          openedAt: win.openedAt,
          lastActiveAt: win.lastActiveAt,
        });
      }
      return result;
    }

    function resolveTarget(target) {
      if (!target || typeof target !== 'object') return null;
      if (typeof target.windowId === 'string' || typeof target.windowId === 'number') {
        const byId = windows.get(String(target.windowId));
        if (byId && !byId.closed) return byId;
        return null;
      }
      if (typeof target.appId === 'string') {
        let best = null;
        for (const win of windows.values()) {
          if (win.closed || win.appId !== target.appId) continue;
          if (!best || win.lastActiveAt > best.lastActiveAt) best = win;
        }
        return best;
      }
      return null;
    }

    function openApp(params, senderWindowId) {
      if (!params || typeof params !== 'object' || Array.isArray(params)) {
        return errorResult('open requires params object', 'INVALID_ARGUMENT');
      }
      const hasUrl = typeof params.url === 'string' && params.url.length > 0;
      const appId = typeof params.appId === 'string' ? params.appId : '';
      if (hasUrl === !!appId) {
        return errorResult('open requires exactly one of appId or url', 'INVALID_ARGUMENT');
      }
      if (hasUrl) {
        return errorResult('Web 模式暂不支持通过 url 打开扩展窗口', 'NOT_SUPPORTED');
      }
      if (appId === 'extension-url') {
        return errorResult(`${appId} is an internal WindowApp`, 'PERMISSION_DENIED');
      }
      if (appId === MAIN_ID) {
        focusWindow(MAIN_ID);
        return { windowId: MAIN_ID, appId: MAIN_ID, ownerModuleId: MAIN_ID, reused: true };
      }

      const cfg = appConfig(appId);
      if (cfg.single) {
        let existing = null;
        for (const win of windows.values()) {
          if (!win.isMain && !win.closed && win.appId === appId) {
            existing = win;
            break;
          }
        }
        if (existing) {
          existing.lastOpenParams = params.params;
          existing.lastActiveAt = Date.now();
          enqueueDelivery(existing.windowId, 'open', params.params, {
            sourceWindowId: senderWindowId,
          });
          focusWindow(existing.windowId);
          return {
            windowId: existing.windowId,
            appId,
            ownerModuleId: appId,
            reused: true,
          };
        }
      }

      nativeIdCounter += 1;
      const openedAt = Date.now();
      const windowId = 'window:' + appId + ':' + generateUid();
      const win = {
        windowId,
        nativeWindowId: nativeIdCounter,
        appId,
        ownerModuleId: appId,
        businessId: params.businessId,
        openedAt,
        lastActiveAt: openedAt,
        lastOpenParams: params.params,
        sessionState: undefined,
        queue: [],
        isMain: false,
        closed: false,
        minimized: false,
        maximized: false,
        fullscreen: false,
        alwaysOnTop: false,
        loaded: false,
        zIndex: ++zCounter + 100,
      };
      windows.set(windowId, win);
      createWindowDom(win);
      focusWindow(windowId);
      broadcastWindowEvent('wb:windows:opened', {
        type: 'opened',
        windowId,
        appId,
        ownerModuleId: appId,
        reused: false,
      });
      return { windowId, appId, ownerModuleId: appId, reused: false };
    }

    function navigate(params, senderWindowId) {
      if (
        !params ||
        typeof params !== 'object' ||
        !params.target ||
        typeof params.target !== 'object' ||
        typeof params.route !== 'string' ||
        !params.route
      ) {
        return errorResult(
          'navigate requires target and non-empty route',
          'INVALID_ARGUMENT'
        );
      }
      let target = resolveTarget(params.target);
      let reused = false;
      if (
        !target &&
        params.createIfMissing &&
        typeof params.target.appId === 'string' &&
        params.target.appId
      ) {
        const opened = openApp({ appId: params.target.appId }, senderWindowId);
        if (opened && opened.__wbError) return opened;
        target = windows.get(opened.windowId) || null;
        reused = !!opened.reused;
      }
      if (!target) return errorResult('navigate target not found', 'NOT_FOUND');
      enqueueDelivery(
        target.windowId,
        'navigate',
        { route: params.route, payload: params.payload },
        { sourceWindowId: senderWindowId }
      );
      focusWindow(target.windowId);
      return {
        windowId: target.windowId,
        appId: target.appId,
        ownerModuleId: target.ownerModuleId,
        reused,
      };
    }

    function postMessage(params, senderWindowId) {
      if (
        !params ||
        typeof params !== 'object' ||
        !params.target ||
        typeof params.target !== 'object' ||
        typeof params.channel !== 'string' ||
        !params.channel
      ) {
        return errorResult(
          'postMessage requires target and non-empty channel',
          'INVALID_ARGUMENT'
        );
      }
      const target = resolveTarget(params.target);
      if (!target) return errorResult('postMessage target not found', 'NOT_FOUND');
      enqueueDelivery(target.windowId, 'message', params.payload, {
        sourceWindowId: senderWindowId,
        channel: params.channel,
      });
      return { ok: true };
    }

    function consumeMessages(senderId) {
      const win = windows.get(senderId);
      if (!win || win.closed) return errorResult('window not registered', 'NOT_FOUND');
      pruneQueue(win);
      return win.queue.slice();
    }

    function ackMessage(senderId, deliveryId) {
      if (typeof deliveryId !== 'string' || !deliveryId) {
        return errorResult('deliveryId is required', 'INVALID_ARGUMENT');
      }
      const win = windows.get(senderId);
      if (!win || win.closed) return errorResult('window not registered', 'NOT_FOUND');
      const index = win.queue.findIndex((item) => item.deliveryId === deliveryId);
      if (index < 0) return false;
      win.queue.splice(index, 1);
      return true;
    }

    function invokeWindow(senderId, method, args) {
      const sender = windows.get(senderId);
      const senderValid = !!sender && !sender.closed;
      const list = Array.isArray(args) ? args : [];
      switch (method) {
        case 'open':
          return openApp(list[0], senderId);
        case 'list':
          return listWindows(list[0]);
        case 'getSelf':
          if (!senderValid) return errorResult('window not registered', 'NOT_FOUND');
          return {
            windowId: sender.windowId,
            appId: sender.appId,
            ownerModuleId: sender.ownerModuleId,
          };
        case 'getInitialPayload':
          return senderValid ? sender.lastOpenParams : undefined;
        case 'setSessionState':
          if (!senderValid) return errorResult('window not registered', 'NOT_FOUND');
          sender.sessionState = list[0];
          return undefined;
        case 'getSessionState':
          return senderValid
            ? sender.sessionState
            : errorResult('window not registered', 'NOT_FOUND');
        case 'consumeMessages':
          return consumeMessages(senderId);
        case 'ackMessage':
          return ackMessage(senderId, list[0]);
        case 'focus':
          if (typeof list[0] !== 'string' && typeof list[0] !== 'number') {
            return errorResult('focus requires windowId', 'INVALID_ARGUMENT');
          }
          return focusWindow(list[0]);
        case 'close':
          if (!senderValid) return undefined;
          if (sender.isMain) {
            try {
              window.close();
            } catch (e) {}
            return undefined;
          }
          closeWindow(sender.windowId);
          return undefined;
        case 'closeById':
          if (typeof list[0] !== 'string' && typeof list[0] !== 'number') {
            return errorResult('closeById requires windowId', 'INVALID_ARGUMENT');
          }
          return closeById(list[0]);
        case 'minimize':
          if (senderValid && !sender.isMain) {
            sender.minimized = true;
            applyWindowState(sender);
            refreshTaskbar();
          }
          return undefined;
        case 'maximize':
          if (senderValid && !sender.isMain) {
            if (sender.fullscreen) sender.fullscreen = false;
            else sender.maximized = !sender.maximized;
            applyWindowState(sender);
          }
          return undefined;
        case 'unmaximize':
          if (senderValid && !sender.isMain) {
            sender.maximized = false;
            applyWindowState(sender);
          }
          return undefined;
        case 'isMaximized':
          return senderValid && !sender.isMain ? !!sender.maximized : false;
        case 'isFullscreen':
          if (!senderValid) return false;
          return sender.isMain ? !!document.fullscreenElement : !!sender.fullscreen;
        case 'setFullscreen':
          if (typeof list[0] !== 'boolean') {
            return errorResult('setFullscreen requires boolean', 'INVALID_ARGUMENT');
          }
          if (senderValid && !sender.isMain) {
            sender.fullscreen = list[0];
            applyWindowState(sender);
          }
          return undefined;
        case 'toggleFullscreen': {
          if (!senderValid) return false;
          if (sender.isMain) {
            const next = !document.fullscreenElement;
            try {
              if (next && document.documentElement.requestFullscreen) {
                document.documentElement.requestFullscreen().catch(() => {});
              } else if (!next && document.exitFullscreen) {
                document.exitFullscreen().catch(() => {});
              }
            } catch (e) {}
            return next;
          }
          sender.fullscreen = !sender.fullscreen;
          applyWindowState(sender);
          return sender.fullscreen;
        }
        case 'isAlwaysOnTop':
          return senderValid ? !!sender.alwaysOnTop : false;
        case 'setAlwaysOnTop':
          if (typeof list[0] !== 'boolean') {
            return errorResult('setAlwaysOnTop requires boolean', 'INVALID_ARGUMENT');
          }
          if (senderValid) {
            sender.alwaysOnTop = list[0];
            applyWindowState(sender);
          }
          return undefined;
        case 'reload':
          if (!senderValid) return undefined;
          if (sender.isMain) {
            location.reload();
          } else if (sender.iframe) {
            sender.iframe.src = buildAppUrl(sender);
          }
          return undefined;
        case 'navigate':
          return navigate(list[0], senderId);
        case 'postMessage':
          return postMessage(list[0], senderId);
        case 'focusOfficeFile':
          return false;
        default:
          return errorResult(
            'Unknown wb.windows method: ' + method,
            'NO_HANDLER'
          );
      }
    }

    function closeById(windowId) {
      const win =
        typeof windowId === 'number'
          ? (() => {
              for (const item of windows.values()) {
                if (item.nativeWindowId === windowId && !item.closed) return item;
              }
              return null;
            })()
          : windows.get(String(windowId)) || null;
      if (!win || win.closed) return false;
      if (win.appId === MAIN_ID) return false;
      return closeWindow(win.windowId);
    }

    function isTextInput(el) {
      if (!el || !el.tagName) return false;
      const tag = el.tagName;
      if (tag === 'TEXTAREA') return true;
      if (tag === 'INPUT') {
        const type = String(el.getAttribute('type') || 'text').toLowerCase();
        return !['button', 'checkbox', 'radio', 'submit', 'reset', 'file', 'image', 'range', 'color'].includes(type);
      }
      if (el.isContentEditable) return true;
      try {
        return !!el.closest('[contenteditable="true"]');
      } catch (e) {
        return false;
      }
    }

    function insertIntoInput(el, text) {
      const tag = el.tagName;
      const proto = tag === 'TEXTAREA' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
      const start =
        typeof el.selectionStart === 'number' ? el.selectionStart : String(el.value || '').length;
      const end =
        typeof el.selectionEnd === 'number' ? el.selectionEnd : String(el.value || '').length;
      const value = String(el.value || '');
      const nextValue = value.slice(0, start) + text + value.slice(end);
      const descriptor = Object.getOwnPropertyDescriptor(proto, 'value');
      if (descriptor && descriptor.set) descriptor.set.call(el, nextValue);
      else el.value = nextValue;
      const pos = start + text.length;
      try {
        if (typeof el.setSelectionRange === 'function') el.setSelectionRange(pos, pos);
      } catch (e) {}
      try {
        el.dispatchEvent(new InputEvent('input', { bubbles: true, inputType: 'insertText', data: text }));
      } catch (e) {
        try {
          el.dispatchEvent(new Event('input', { bubbles: true }));
        } catch (e2) {}
      }
      try {
        el.dispatchEvent(new Event('change', { bubbles: true }));
      } catch (e) {}
    }

    function runEditCommand(command) {
      const map = {
        'menu.edit.undo': 'undo',
        'menu.edit.redo': 'redo',
        'menu.edit.cut': 'cut',
        'menu.edit.copy': 'copy',
        'menu.edit.paste': 'paste',
        'menu.edit.selectAll': 'selectAll',
      };
      const action = map[command];
      if (!action) return;
      let target = document.activeElement;
      if (!isTextInput(target) && lastFocusedEditable && lastFocusedEditable.isConnected) {
        target = lastFocusedEditable;
      }
      if (isTextInput(target) && typeof target.focus === 'function') {
        try {
          target.focus({ preventScroll: true });
        } catch (e) {}
      }
      if (action === 'paste') {
        let done = false;
        try {
          done = document.execCommand('paste', false, undefined);
        } catch (e) {}
        if (done) return;
        if (navigator.clipboard && typeof navigator.clipboard.readText === 'function') {
          navigator.clipboard
            .readText()
            .then((text) => {
              if (!text) return;
              if (isTextInput(target)) insertIntoInput(target, text);
              else document.execCommand('insertText', false, text);
            })
            .catch(() => showToast('浏览器不允许直接读取剪贴板，请按 Ctrl+V 粘贴。'));
        } else {
          showToast('浏览器不支持读取剪贴板，请按 Ctrl+V 粘贴。');
        }
        return;
      }
      let ok = false;
      try {
        ok = document.execCommand(action, false, undefined);
      } catch (e) {}
      if (!ok && action === 'selectAll' && target && typeof target.select === 'function') {
        try {
          target.select();
          ok = true;
        } catch (e) {}
      }
      if (!ok) {
        const hints = {
          copy: '请先选中文本后再使用复制。',
          cut: '请先选中可编辑文本后再使用剪切。',
          undo: '当前输入框不支持撤销。',
          redo: '当前输入框不支持重做。',
          selectAll: '当前页面不支持全选。',
        };
        showToast(hints[action] || '当前页面不支持该编辑操作。');
      }
    }

    function emitHostEvent(event, payload) {
      router.route('wb:event', { event, payload });
    }

    function handleMenuCommand(senderWindowId, commandId) {
      if (typeof commandId !== 'string' || !commandId) return undefined;
      switch (commandId) {
        case 'menu.openSettings':
          openApp(
            { appId: 'settings', params: { route: { tab: 'settings' } } },
            senderWindowId
          );
          return undefined;
        case 'menu.showAboutDialog':
          showAboutDialog();
          return undefined;
        case 'menu.checkForUpdates':
        case 'menu.downloadUpdate':
        case 'menu.installUpdate':
          showToast('Web 版本由服务端统一部署更新，请在 fnOS 应用中心更新 WorkBuddy。');
          return undefined;
        case 'menu.closeWindow':
          if (senderWindowId === MAIN_ID) {
            try {
              window.close();
            } catch (e) {}
            showToast('请直接关闭浏览器标签页退出 WorkBuddy。');
            return undefined;
          }
          if (senderWindowId) closeWindow(senderWindowId);
          return undefined;
        case 'menu.quitApp':
          try {
            window.close();
          } catch (e) {}
          showToast('Web 模式请直接关闭浏览器标签页退出 WorkBuddy。');
          return undefined;
        case 'menu.toggleDevTools':
          showToast('Web 模式请使用浏览器开发者工具（F12）打开控制台。');
          return undefined;
        case 'menu.openLogsFolder':
          showToast('日志目录位于服务器：' + resolveLogsDir());
          return undefined;
        case 'menu.helpFeedback':
          emitHostEvent('menu:openHelpFeedback', undefined);
          return undefined;
        case 'menu.copyUserId':
          showToast('Web 模式暂不支持复制用户 ID。');
          return undefined;
        case 'menu.networkCheck':
          emitHostEvent('menu:openNetworkCheck', undefined);
          return undefined;
        case 'menu.selfCheck':
          emitHostEvent('menu:openSelfCheck', undefined);
          return undefined;
        case 'menu.resourceMonitor':
          emitHostEvent('menu:openResourceMonitor', undefined);
          return undefined;
        case 'menu.edit.undo':
        case 'menu.edit.redo':
        case 'menu.edit.cut':
        case 'menu.edit.copy':
        case 'menu.edit.paste':
        case 'menu.edit.selectAll':
          runEditCommand(commandId);
          return undefined;
        case 'menu.devEnv.addCustom':
          showToast('Web 模式环境由服务端启动配置决定，不支持添加自定义环境。');
          return undefined;
        case 'menu.ioaIm.toggle':
          showToast('Web 模式不支持该菜单项。');
          return undefined;
        default:
          if (commandId.indexOf('menu.devEnv.') === 0) {
            showToast('Web 模式环境由服务端启动配置决定，不支持切换。');
            return undefined;
          }
          if (commandId.indexOf('menu.perf.') === 0) {
            showToast('Web 模式不支持性能录制功能。');
            return undefined;
          }
          return undefined;
      }
    }

    try {
      document.addEventListener(
        'focusin',
        (event) => {
          if (isTextInput(event.target)) lastFocusedEditable = event.target;
        },
        true
      );
    } catch (e) {}

    // 点击主页面空白/内容区域时，主窗口获得焦点，浮层窗口最小化到任务栏。
    if (!IS_WEB_CHILD_WINDOW) {
      try {
        document.addEventListener(
          'pointerdown',
          (event) => {
            if (event.__wbWindowLayerEvent) return;
            let hasChild = false;
            for (const win of windows.values()) {
              if (!win.isMain && !win.closed) {
                hasChild = true;
                break;
              }
            }
            if (hasChild) focusWindow(MAIN_ID);
          },
          true
        );
      } catch (e) {}
    }

    try {
      window.addEventListener('resize', () => {
        for (const win of windows.values()) {
          if (win.isMain || win.closed || !win.el || !win.rect) continue;
          const vw = Math.max(320, window.innerWidth || 1280);
          const vh = Math.max(240, window.innerHeight || 800);
          win.rect.left = Math.max(0, Math.min(win.rect.left, Math.max(0, vw - 80)));
          win.rect.top = Math.max(0, Math.min(win.rect.top, Math.max(0, vh - 60)));
          if (!win.maximized && !win.fullscreen) applyWindowState(win);
        }
      });
    } catch (e) {}

    // RPC endpoint for child iframes (same-origin postMessage, verified by source).
    window.addEventListener('message', (event) => {
      const data = event.data;
      if (!data || typeof data !== 'object' || data.__wbWindowsRpc !== true) return;
      let senderWindow = null;
      for (const win of windows.values()) {
        if (win.isMain || win.closed) continue;
        if (win.iframe && win.iframe.contentWindow === event.source) {
          senderWindow = win;
          break;
        }
      }
      if (!senderWindow || data.windowId !== senderWindow.windowId) return;
      senderWindow.loaded = true;
      senderWindow.lastActiveAt = Date.now();
      const args = Array.isArray(data.args) ? data.args : [];
      let resultPromise;
      if (data.method === 'executeMenuCommand') {
        resultPromise = Promise.resolve(handleMenuCommand(senderWindow.windowId, args[0]));
      } else if (data.method === 'wb.windows') {
        const method = args[0];
        const callArgs = Array.isArray(args[1]) ? args[1] : [];
        resultPromise = Promise.resolve(invokeWindow(senderWindow.windowId, method, callArgs));
      } else {
        resultPromise = Promise.reject(new Error('Unknown window RPC method'));
      }
      resultPromise.then(
        (result) => {
          try {
            event.source.postMessage(
              { __wbWindowsRpcResult: true, id: data.id, ok: true, result },
              WEB_TARGET_ORIGIN
            );
          } catch (e) {}
        },
        (err) => {
          try {
            event.source.postMessage(
              {
                __wbWindowsRpcResult: true,
                id: data.id,
                ok: false,
                error: err && err.message ? err.message : String(err),
              },
              WEB_TARGET_ORIGIN
            );
          } catch (e) {}
        }
      );
    });

    return {
      MAIN_ID,
      openApp,
      listWindows,
      focusWindow,
      closeWindow,
      closeById,
      consumeMessages,
      ackMessage,
      enqueueDelivery,
      broadcastWindowEvent,
      invokeWindow,
      invokeFromMain(method, args) {
        return invokeWindow(MAIN_ID, method, args);
      },
      handleMenuCommand,
      showToast,
      showAboutDialog,
      getWindow: (id) => windows.get(id) || null,
    };
  }

  function createLocalHostInvoker({ router, windowManager, parentWindowClient }) {
    return (channel, context, args) => {
      if (typeof channel !== 'string') return undefined;
      const callArgs = Array.isArray(args) ? args : [];
      if (IS_WEB_CHILD_WINDOW) {
        if (channel.indexOf('wb:windows:') === 0) {
          const method = channel.slice('wb:windows:'.length);
          return {
            handled: true,
            result: parentWindowClient.invokeWindow(method, callArgs),
          };
        }
        if (channel === 'wb:$bridge:subscribeEvent') {
          const eventName = extractBridgeEventName(callArgs);
          if (eventName === 'wb:windows:message') {
            return {
              handled: true,
              result: parentWindowClient
                .request('wb.windows', ['consumeMessages', []])
                .then((queue) => (Array.isArray(queue) ? queue : [])),
            };
          }
          return { handled: true, result: undefined };
        }
        if (channel === 'wb:$bridge:unsubscribeEvent') {
          return { handled: true, result: undefined };
        }
        if (channel === 'executeMenuCommand') {
          return {
            handled: true,
            result: parentWindowClient.request('executeMenuCommand', [callArgs[0]]),
          };
        }
        return undefined;
      }

      if (channel.indexOf('wb:windows:') === 0) {
        const method = channel.slice('wb:windows:'.length);
        return {
          handled: true,
          result: windowManager.invokeFromMain(method, callArgs),
        };
      }
      if (channel === 'wb:$bridge:subscribeEvent') {
        const eventName = extractBridgeEventName(callArgs);
        if (eventName === 'wb:windows:message') {
          return { handled: true, result: windowManager.consumeMessages('main') };
        }
        return { handled: true, result: undefined };
      }
      if (channel === 'wb:$bridge:unsubscribeEvent') {
        return { handled: true, result: undefined };
      }
      if (channel === 'executeMenuCommand') {
        return {
          handled: true,
          result: windowManager.handleMenuCommand('main', callArgs[0]),
        };
      }
      return undefined;
    };
  }

  function runMenuCommand(commandId) {
    if (IS_WEB_CHILD_WINDOW && parentWindowClient) {
      return parentWindowClient.request('executeMenuCommand', [commandId]);
    }
    try {
      return Promise.resolve(windowManager.handleMenuCommand('main', commandId));
    } catch (err) {
      return Promise.reject(err);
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
        // 顶栏菜单通过守护进程传输通道发送 executeMenuCommand，Web 模式下本地处理。
        const json = frame.json;
        if (
          json &&
          typeof json === 'object' &&
          json.type === 'request' &&
          json.channel === 'executeMenuCommand'
        ) {
          const id = json.id;
          const callArgs = Array.isArray(json.args) ? json.args : [];
          runMenuCommand(callArgs[0]).then(
            (result) => {
              if (this.closed) return;
              try {
                this.port.postMessage({
                  kind: 'message',
                  json: { id, type: 'response', channel: 'executeMenuCommand', result: result === undefined ? null : result },
                });
              } catch (e) {
                this.shutdown('port closed');
              }
            },
            (err) => {
              if (this.closed) return;
              try {
                this.port.postMessage({
                  kind: 'message',
                  json: {
                    id,
                    type: 'error',
                    channel: 'executeMenuCommand',
                    error: { code: -32000, message: err && err.message ? err.message : String(err) },
                  },
                });
              } catch (e) {
                this.shutdown('port closed');
              }
            },
          );
          return;
        }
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
  const windowManager = createWebWindowManager({ router });
  const parentWindowClient = IS_WEB_CHILD_WINDOW
    ? createParentWindowClient({ router, selfWindowId: WEB_CHILD_WINDOW_ID })
    : null;
  const localHostInvoker = createLocalHostInvoker({
    router,
    windowManager,
    parentWindowClient,
  });
  const hostBridge = new HostBridge(socketUrlFor, router, localHostInvoker);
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
  // Web 模式没有桌面主进程的进程级采样，这里用浏览器可见的 JS 堆内存构造同形快照，
  // 供「帮助 → 资源占用」弹窗正常展示。
  window.__workbuddyResourceMonitor = {
    sample: () => {
      let rssBytes = 0;
      try {
        const mem = performance && performance.memory;
        rssBytes = mem && Number.isFinite(mem.usedJSHeapSize) ? mem.usedJSHeapSize : 0;
      } catch (e) {}
      return Promise.resolve({
        totalRssBytes: rssBytes,
        totalCpuPercent: 0,
        cpuPartial: true,
        machine: { totalMemoryBytes: null, usedMemoryBytes: null },
        modules: [],
      });
    },
    subscribe: (listener) => {
      let timer = null;
      try {
        timer = setInterval(() => {
          try {
            const mem = performance && performance.memory;
            if (mem && typeof listener === 'function') {
              listener({
                totalRssBytes: Number.isFinite(mem.usedJSHeapSize) ? mem.usedJSHeapSize : 0,
                totalCpuPercent: 0,
                cpuPartial: true,
                machine: { totalMemoryBytes: null, usedMemoryBytes: null },
                modules: [],
              });
            }
          } catch (e) {}
        }, 2000);
      } catch (e) {}
      return () => {
        if (timer) clearInterval(timer);
      };
    },
  };
  window.__wbWebAdapter = true;

  window.__wbInvoke = (...callArgs) =>
    hostBridge.invoke(...callArgs).catch((err) => {
      throw err instanceof Error ? err : new Error(String(err));
    });
  window.__wbHostMenuCommand = (commandId) => runMenuCommand(commandId);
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
  installMobileLayoutFixes();
  installMobileImaPanel();
  installMobileLexiangHint();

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
