// ==UserScript==
// @name         Gemini Local MCP Bridge
// @namespace    https://github.com/recomvery566j/
// @version      2.2.0
// @description  Gemini 网页端统一本地桥接脚本 —— 按槽位独立对接两个职责不同、物理分立的开源后端（不做后端融合）：🛠 单兵工作台底座 Gemini-Windows-Mcp (:15672) 与 🎯 主从编排调度台 Web2Pc-Harness (:15673)。支持双槽位一键秒切与按会话记忆、草稿避让锁、跨设备会话自动同步与多派发合批唤醒。
// @match        https://gemini.google.com/*
// @grant        GM_xmlhttpRequest
// @grant        GM_getValue
// @grant        GM_setValue
// @grant        GM_registerMenuCommand
// @grant        GM_openInTab
// @grant        unsafeWindow
// @connect      127.0.0.1
// @connect      localhost
// @connect      *
// @noframes
// @run-at       document-idle
// ==/UserScript==

/*
 * ============================================================================
 * 【双独立项目说明 · 物理分立不做融合】
 * 本油猴脚本仅在浏览器端提供统一槽位切换与会话桥接，后端对应两个完全独立的开源仓库：
 *
 *   1. 🛠 单兵工作台底座 —— Gemini-Windows-Mcp (默认 :15672)
 *      仓库: https://github.com/recomvery566j/Gemini-Windows-Mcp
 *      定位: Web 端 Gemini 亲自读写本地文件、执行 PowerShell/Python/Bash、上传下载媒体。
 *
 *   2. 🎯 主从编排调度台 —— Web2Pc-Harness (默认 :15673)
 *      仓库: https://github.com/recomvery566j/web2pc-harness
 *      定位: Web 端 Gemini 仅作只读侦察、拆单派发与增量 Diff 验收；本地独立 Worker 多路并行施工。
 *
 * 为什么要拆成两个独立服务而不合并成一个 MCP？
 *   - 物理收缴主控写权限，根治主控越俎代庖亲自改代码；
 *   - 规避云端 MCP 网关对同一服务端点缓存历史工具列表造成的单兵/主从工具面串扰。
 * ============================================================================
 */

(function () {
  'use strict';

  // 严禁在同源隐藏 iframe（如 https://gemini.google.com/_/bscframe）中运行，避免共享 sessionStorage 覆盖会话 ID
  if (window.top !== window.self) return;
  if (location.pathname.startsWith('/_/')) return;

  // 防双开幂等锁：若页面已挂载过本脚本实例，避免重复注册监听器
  const pageWin = typeof unsafeWindow !== 'undefined' ? unsafeWindow : window;
  if (pageWin.__pcMcpDualBridgeActive) return;
  pageWin.__pcMcpDualBridgeActive = true;

  // -------------------------------------------------------------------------
  // 服务端动态注入占位符（兼容 Gemini-Windows-Mcp 与 Web2Pc-Harness 双端在线安装链接）
  // -------------------------------------------------------------------------
  const EMBEDDED_WORK_BASE_URL = "__PC_WORK_MCP_BASE_URL__";
  const EMBEDDED_WORK_TOKEN = "__PC_WORK_MCP_TOKEN__";
  const EMBEDDED_HARNESS_BASE_URL = "__PC_HARNESS_MCP_BASE_URL__";
  const EMBEDDED_HARNESS_TOKEN = "__PC_HARNESS_MCP_TOKEN__";
  const EMBEDDED_DEFAULT_SLOT = "__EMBEDDED_DEFAULT_SLOT__";

  const SOLO_REPO_URL = 'https://github.com/recomvery566j/Gemini-Windows-Mcp';
  const HARNESS_REPO_URL = 'https://github.com/recomvery566j/web2pc-harness';

  // 存储键：solo 槽位 100% 沿用旧版键名，老用户升级零配置无缝继承
  const KEY_SOLO_BASE_URL = 'pc_work_mcp_base_url';
  const KEY_SOLO_TOKEN = 'pc_work_mcp_token';
  const KEY_HARNESS_BASE_URL = 'pc_harness_mcp_base_url';
  const KEY_HARNESS_TOKEN = 'pc_harness_mcp_token';
  const KEY_ACTIVE_SLOT = 'pc_mcp_active_slot';
  const KEY_SLOT_MEMORY_ENABLED = 'pc_mcp_slot_memory_enabled';
  const KEY_CONV_SLOT_MAP = 'pc_mcp_conv_slot_map';
  const TAB_ID_KEY = 'pc_work_mcp_tab_id';

  const DEFAULT_SOLO_URL = 'http://127.0.0.1:15672';
  const DEFAULT_HARNESS_URL = 'http://127.0.0.1:15673';
  const MAX_REMEMBERED_CONVERSATIONS = 80;

  const SLOT_META = {
    solo: {
      id: 'solo',
      shortBadge: '🛠 单兵',
      panelTitle: '🛠 Gemini-Windows-Mcp 单兵台 (:15672)',
      repoUrl: SOLO_REPO_URL,
      accent: '#3b82f6',
      accentBg: 'rgba(37, 99, 235, 0.22)',
      accentBorder: 'rgba(96, 165, 250, 0.55)',
      defaultUrl: DEFAULT_SOLO_URL,
    },
    harness: {
      id: 'harness',
      shortBadge: '🎯 主从',
      panelTitle: '🎯 Web2Pc-Harness 主从台 (:15673)',
      repoUrl: HARNESS_REPO_URL,
      accent: '#f59e0b',
      accentBg: 'rgba(217, 119, 6, 0.24)',
      accentBorder: 'rgba(251, 191, 36, 0.6)',
      defaultUrl: DEFAULT_HARNESS_URL,
    },
  };

  function isInjectedValue(val) {
    const s = String(val || '').trim();
    return Boolean(s && !s.startsWith('__PC_'));
  }

  function normalizeSlot(slot) {
    return slot === 'harness' ? 'harness' : 'solo';
  }

  function detectDefaultSlot() {
    const saved = String(GM_getValue(KEY_ACTIVE_SLOT, '') || '').trim();
    if (saved === 'solo' || saved === 'harness') return saved;
    if (EMBEDDED_DEFAULT_SLOT === 'harness' || EMBEDDED_DEFAULT_SLOT === 'solo') {
      return EMBEDDED_DEFAULT_SLOT;
    }
    if (isInjectedValue(EMBEDDED_HARNESS_TOKEN) || isInjectedValue(EMBEDDED_HARNESS_BASE_URL)) {
      return 'harness';
    }
    if (isInjectedValue(EMBEDDED_WORK_BASE_URL) && /:15673(\/|$)/.test(EMBEDDED_WORK_BASE_URL)) {
      return 'harness';
    }
    const hTok = String(GM_getValue(KEY_HARNESS_TOKEN, '') || '').trim();
    const sTok = String(GM_getValue(KEY_SOLO_TOKEN, '') || '').trim();
    if (hTok && !sTok) return 'harness';
    return 'solo';
  }

  let activeSlot = detectDefaultSlot();

  function getActiveSlot() {
    return activeSlot;
  }

  function getSlotBaseUrl(slot = activeSlot) {
    const target = normalizeSlot(slot);
    if (target === 'harness') {
      const saved = String(GM_getValue(KEY_HARNESS_BASE_URL, '') || '').trim();
      if (saved) return saved.replace(/\/+$/, '');
      if (isInjectedValue(EMBEDDED_HARNESS_BASE_URL)) {
        return EMBEDDED_HARNESS_BASE_URL.trim().replace(/\/+$/, '');
      }
      if (isInjectedValue(EMBEDDED_WORK_BASE_URL) && /:15673(\/|$)/.test(EMBEDDED_WORK_BASE_URL)) {
        return EMBEDDED_WORK_BASE_URL.trim().replace(/\/+$/, '');
      }
      return DEFAULT_HARNESS_URL;
    }
    const saved = String(GM_getValue(KEY_SOLO_BASE_URL, '') || '').trim();
    if (saved) return saved.replace(/\/+$/, '');
    if (isInjectedValue(EMBEDDED_WORK_BASE_URL) && !/:15673(\/|$)/.test(EMBEDDED_WORK_BASE_URL)) {
      return EMBEDDED_WORK_BASE_URL.trim().replace(/\/+$/, '');
    }
    return DEFAULT_SOLO_URL;
  }

  function getSlotToken(slot = activeSlot) {
    const target = normalizeSlot(slot);
    if (target === 'harness') {
      const saved = String(GM_getValue(KEY_HARNESS_TOKEN, '') || '').trim();
      if (saved) return saved;
      if (isInjectedValue(EMBEDDED_HARNESS_TOKEN)) {
        return EMBEDDED_HARNESS_TOKEN.trim();
      }
      if (
        isInjectedValue(EMBEDDED_WORK_TOKEN) &&
        isInjectedValue(EMBEDDED_WORK_BASE_URL) &&
        /:15673(\/|$)/.test(EMBEDDED_WORK_BASE_URL)
      ) {
        return EMBEDDED_WORK_TOKEN.trim();
      }
      return '';
    }
    const saved = String(GM_getValue(KEY_SOLO_TOKEN, '') || '').trim();
    if (saved) return saved;
    if (isInjectedValue(EMBEDDED_WORK_TOKEN) && !/:15673(\/|$)/.test(EMBEDDED_WORK_BASE_URL || '')) {
      return EMBEDDED_WORK_TOKEN.trim();
    }
    return '';
  }

  function setSlotConfig(slot, baseUrl, token) {
    const target = normalizeSlot(slot);
    const cleanUrl = String(baseUrl || '').trim().replace(/\/+$/, '');
    const cleanTok = String(token || '').trim();
    if (target === 'harness') {
      GM_setValue(KEY_HARNESS_BASE_URL, cleanUrl);
      GM_setValue(KEY_HARNESS_TOKEN, cleanTok);
    } else {
      GM_setValue(KEY_SOLO_BASE_URL, cleanUrl);
      GM_setValue(KEY_SOLO_TOKEN, cleanTok);
    }
  }

  function getBaseUrl() {
    return getSlotBaseUrl(activeSlot);
  }

  function getToken() {
    return getSlotToken(activeSlot);
  }

  function isSlotMemoryEnabled() {
    const raw = GM_getValue(KEY_SLOT_MEMORY_ENABLED, true);
    return raw !== false && raw !== 'false';
  }

  function setSlotMemoryEnabled(enabled) {
    GM_setValue(KEY_SLOT_MEMORY_ENABLED, Boolean(enabled));
  }

  function loadConvSlotEntries() {
    try {
      const raw = GM_getValue(KEY_CONV_SLOT_MAP, '[]');
      const parsed = typeof raw === 'string' ? JSON.parse(raw || '[]') : raw;
      if (Array.isArray(parsed)) {
        return parsed.filter(
          (it) => it && typeof it.cid === 'string' && (it.slot === 'solo' || it.slot === 'harness')
        );
      }
      if (parsed && typeof parsed === 'object') {
        return Object.entries(parsed)
          .filter(([k, v]) => k && (v === 'solo' || v === 'harness'))
          .map(([cid, slot]) => ({ cid, slot, ts: 0 }));
      }
    } catch {}
    return [];
  }

  function saveConvSlotEntries(entries) {
    const trimmed = entries.slice(-MAX_REMEMBERED_CONVERSATIONS);
    GM_setValue(KEY_CONV_SLOT_MAP, JSON.stringify(trimmed));
  }

  function rememberConversationSlot(cid, slot) {
    if (!cid || !isSlotMemoryEnabled()) return;
    const cleanSlot = normalizeSlot(slot);
    const entries = loadConvSlotEntries().filter((it) => it.cid !== cid);
    entries.push({ cid, slot: cleanSlot, ts: Date.now() });
    saveConvSlotEntries(entries);
  }

  function getRememberedSlotForConversation(cid) {
    if (!cid || !isSlotMemoryEnabled()) return null;
    const found = loadConvSlotEntries().find((it) => it.cid === cid);
    return found ? normalizeSlot(found.slot) : null;
  }

  function getTabId() {
    let tid = sessionStorage.getItem(TAB_ID_KEY);
    if (!tid) {
      tid = 'tab_' + Math.random().toString(36).slice(2, 10) + Date.now().toString(36);
      sessionStorage.setItem(TAB_ID_KEY, tid);
    }
    return tid;
  }

  const TAB_ID = getTabId();
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

  // -------------------------------------------------------------------------
  // 轻提示 Toast（Shadow DOM 隔离，TrustedHTML 安全）
  // -------------------------------------------------------------------------
  let toastHost = null;
  let toastRoot = null;

  function ensureToastRoot() {
    if (toastHost && toastHost.isConnected && toastRoot) return toastRoot;
    if (!document.body && !document.documentElement) return null;
    toastHost = document.createElement('div');
    toastHost.id = 'pc-mcp-toast-host';
    Object.assign(toastHost.style, {
      position: 'fixed',
      top: '18px',
      right: '18px',
      zIndex: '100010',
      pointerEvents: 'none',
    });
    toastRoot = typeof toastHost.attachShadow === 'function'
      ? toastHost.attachShadow({ mode: 'closed' })
      : toastHost;
    const list = document.createElement('div');
    list.id = 'toast-list';
    Object.assign(list.style, {
      display: 'flex',
      flexDirection: 'column',
      gap: '8px',
      alignItems: 'flex-end',
      fontFamily: 'system-ui, -apple-system, sans-serif',
    });
    toastRoot.appendChild(list);
    (document.body || document.documentElement).appendChild(toastHost);
    return toastRoot;
  }

  function showToast(message, kind = 'info', durationMs = 3400) {
    const root = ensureToastRoot();
    if (!root) return;
    const list = root.firstChild;
    if (!list) return;

    const palette = {
      info: { border: '#3b82f6', bg: 'rgba(24, 24, 27, 0.95)', fg: '#e4e4e7' },
      success: { border: '#10b981', bg: 'rgba(20, 29, 25, 0.96)', fg: '#d1fae5' },
      warn: { border: '#f59e0b', bg: 'rgba(31, 25, 16, 0.96)', fg: '#fef3c7' },
      error: { border: '#ef4444', bg: 'rgba(34, 18, 20, 0.96)', fg: '#fee2e2' },
    };
    const theme = palette[kind] || palette.info;

    const item = document.createElement('div');
    item.textContent = String(message || '');
    Object.assign(item.style, {
      maxWidth: '380px',
      padding: '9px 13px',
      borderRadius: '10px',
      background: theme.bg,
      color: theme.fg,
      border: `1px solid ${theme.border}`,
      boxShadow: '0 8px 24px rgba(0, 0, 0, 0.45)',
      fontSize: '12px',
      lineHeight: '1.45',
      wordBreak: 'break-word',
      opacity: '0',
      transform: 'translateY(-6px)',
      transition: 'opacity 0.18s ease, transform 0.18s ease',
      pointerEvents: 'auto',
    });
    list.appendChild(item);
    requestAnimationFrame(() => {
      item.style.opacity = '1';
      item.style.transform = 'translateY(0)';
    });
    setTimeout(() => {
      item.style.opacity = '0';
      item.style.transform = 'translateY(-6px)';
      setTimeout(() => item.remove(), 200);
    }, durationMs);
  }

  // -------------------------------------------------------------------------
  // 网络监听：追踪原生上传并发计数与生成产物 CDN URL（100% 保留单兵能力）
  // -------------------------------------------------------------------------
  let inflightUploads = 0;
  let lastUploadDoneAt = 0;
  const recentMediaUrls = [];
  const blobUrlCache = new Map();

  function cacheBlobUrl(blobUrl, obj) {
    try {
      if (!blobUrl || !(obj instanceof Blob)) return;
      if (!/^(image|video|audio)\//i.test(obj.type || '') && obj.size < 10240) return;
      blobUrlCache.set(blobUrl, obj);
      if (blobUrlCache.size > 15) {
        const oldest = blobUrlCache.keys().next().value;
        blobUrlCache.delete(oldest);
      }
    } catch {}
  }

  function pushRecentMediaUrl(url, kindHint) {
    if (!url || typeof url !== 'string') return;
    if (
      !/googleusercontent\.com\/(gg-dl|rd-gg-dl)|work\.fife\.usercontent\.google\.com|contribution\.usercontent\.google\.com\/download/i.test(
        url
      )
    ) {
      return;
    }
    recentMediaUrls.push({ url, kindHint: kindHint || 'auto', ts: Date.now() });
    if (recentMediaUrls.length > 30) recentMediaUrls.shift();
  }

  function scanTextForMediaUrls(text) {
    if (!text || typeof text !== 'string') return;
    const normalized = text
      .replace(/\\\//g, '/')
      .replace(/\\u003d/gi, '=')
      .replace(/\\u0026/gi, '&');
    const re = /https:\/\/(?:lh3\.googleusercontent\.com\/(?:gg-dl|rd-gg-dl)|work\.fife\.usercontent\.google\.com|contribution\.usercontent\.google\.com\/download)[^\s"'\\<>]+/g;
    let m;
    while ((m = re.exec(normalized)) !== null) {
      pushRecentMediaUrl(m[0], 'auto');
    }
  }

  function hookNetwork() {
    const win = typeof unsafeWindow !== 'undefined' ? unsafeWindow : window;
    if (win.__pcWorkMcpHooked) return;
    win.__pcWorkMcpHooked = true;

    const isUploadUrl = (u) => /push\.clients6\.google\.com\/upload/i.test(String(u || ''));

    if (win.URL && typeof win.URL.createObjectURL === 'function') {
      const origCreateObjectUrl = win.URL.createObjectURL.bind(win.URL);
      win.URL.createObjectURL = function (obj) {
        const resUrl = origCreateObjectUrl(obj);
        cacheBlobUrl(resUrl, obj);
        return resUrl;
      };
    }

    const origFetch = win.fetch;
    if (typeof origFetch === 'function') {
      win.fetch = function (...args) {
        const reqUrl = typeof args[0] === 'string' ? args[0] : (args[0] && args[0].url) || '';
        const tracked = isUploadUrl(reqUrl);
        if (tracked) inflightUploads++;
        return origFetch.apply(this, args).then(
          (resp) => {
            if (tracked) {
              inflightUploads = Math.max(0, inflightUploads - 1);
              lastUploadDoneAt = Date.now();
            }
            try {
              if (/StreamGenerate|batchexecute|processSession/i.test(reqUrl) && resp && resp.clone) {
                resp.clone().text().then(scanTextForMediaUrls).catch(() => {});
              }
            } catch {}
            return resp;
          },
          (err) => {
            if (tracked) {
              inflightUploads = Math.max(0, inflightUploads - 1);
              lastUploadDoneAt = Date.now();
            }
            throw err;
          }
        );
      };
    }

    const OrigXHR = win.XMLHttpRequest;
    if (OrigXHR && OrigXHR.prototype) {
      const origOpen = OrigXHR.prototype.open;
      const origSend = OrigXHR.prototype.send;
      OrigXHR.prototype.open = function (method, url, ...rest) {
        this.__pcWorkMcpUrl = String(url || '');
        return origOpen.call(this, method, url, ...rest);
      };
      OrigXHR.prototype.send = function (...args) {
        const tracked = isUploadUrl(this.__pcWorkMcpUrl);
        if (tracked) {
          inflightUploads++;
          this.addEventListener(
            'loadend',
            () => {
              inflightUploads = Math.max(0, inflightUploads - 1);
              lastUploadDoneAt = Date.now();
            },
            { once: true }
          );
        } else if (/StreamGenerate|batchexecute|processSession/i.test(this.__pcWorkMcpUrl || '')) {
          this.addEventListener(
            'load',
            () => {
              try {
                if (typeof this.responseText === 'string') scanTextForMediaUrls(this.responseText);
              } catch {}
            },
            { once: true }
          );
        }
        return origSend.apply(this, args);
      };
    }
  }

  // -------------------------------------------------------------------------
  // GM_xmlhttpRequest 封装（支持双槽位指定调用与 Bearer + X-Auth-Token 双头鉴权）
  // -------------------------------------------------------------------------
  function gmRequest({ method = 'GET', url, headers = {}, data = undefined, responseType = 'json', timeout = 30000 }) {
    return new Promise((resolve, reject) => {
      GM_xmlhttpRequest({
        method,
        url,
        headers,
        data,
        responseType,
        timeout,
        onload: (res) => {
          if (res.status >= 200 && res.status < 300) {
            if (responseType === 'json') {
              try {
                resolve(res.response !== undefined && res.response !== null ? res.response : JSON.parse(res.responseText || '{}'));
              } catch {
                resolve({});
              }
            } else {
              resolve(res);
            }
          } else {
            const err = new Error(`HTTP ${res.status}: ${(res.responseText || '').slice(0, 160)}`);
            err.status = res.status;
            reject(err);
          }
        },
        onerror: (err) => reject(new Error(err?.error || 'network error')),
        ontimeout: () => reject(new Error('request timeout')),
      });
    });
  }

  function mcpJsonForSlot(slot, method, path, bodyObj) {
    const target = normalizeSlot(slot);
    const token = getSlotToken(target);
    if (!token) return Promise.reject(new Error(`未配置 ${SLOT_META[target].panelTitle} Auth Token`));
    const headers = {
      Authorization: 'Bearer ' + token,
      'X-Auth-Token': token,
    };
    let data;
    if (bodyObj !== undefined) {
      headers['Content-Type'] = 'application/json';
      data = JSON.stringify(bodyObj);
    }
    return gmRequest({
      method,
      url: getSlotBaseUrl(target) + path,
      headers,
      data,
      responseType: 'json',
    });
  }

  function mcpJson(method, path, bodyObj) {
    return mcpJsonForSlot(activeSlot, method, path, bodyObj);
  }

  function mcpDownloadBuffer(path, slot = activeSlot) {
    const target = normalizeSlot(slot);
    const token = getSlotToken(target);
    return gmRequest({
      method: 'GET',
      url: getSlotBaseUrl(target) + path,
      headers: {
        Authorization: 'Bearer ' + token,
        'X-Auth-Token': token,
      },
      responseType: 'arraybuffer',
      timeout: 120000,
    }).then((res) => res.response);
  }

  function mcpUploadArtifact(taskId, index, filename, mimeType, buffer, slot = activeSlot) {
    const target = normalizeSlot(slot);
    const token = getSlotToken(target);
    const qs =
      `task_id=${encodeURIComponent(taskId)}&index=${encodeURIComponent(String(index))}` +
      `&filename=${encodeURIComponent(filename)}&mime=${encodeURIComponent(mimeType || 'application/octet-stream')}`;
    const blob = new Blob([buffer], { type: mimeType || 'application/octet-stream' });
    return gmRequest({
      method: 'POST',
      url: `${getSlotBaseUrl(target)}/bridge/task_upload?${qs}`,
      headers: {
        Authorization: 'Bearer ' + token,
        'X-Auth-Token': token,
        'Content-Type': mimeType || 'application/octet-stream',
      },
      data: blob,
      responseType: 'json',
      timeout: 120000,
    });
  }

  // 统一任务结单：兼容 pc-harness-mcp (/bridge/tasks/<id>/complete) 与 pc-work-mcp (/bridge/task_result)
  async function completeTask(taskId, status = 'completed', extra = {}, slot = activeSlot) {
    if (!taskId) return null;
    const target = normalizeSlot(slot);
    const payload = {
      task_id: taskId,
      status,
      conversation_id: getConversationId(),
      tab_id: TAB_ID,
      ...extra,
    };
    const encodedId = encodeURIComponent(String(taskId));
    if (target === 'harness') {
      try {
        return await mcpJsonForSlot(target, 'POST', `/bridge/tasks/${encodedId}/complete`, payload);
      } catch (err) {
        if (err && err.status === 404) {
          return await mcpJsonForSlot(target, 'POST', '/bridge/task_result', payload);
        }
        throw err;
      }
    } else {
      try {
        return await mcpJsonForSlot(target, 'POST', '/bridge/task_result', payload);
      } catch (err) {
        if (err && err.status === 404) {
          return await mcpJsonForSlot(target, 'POST', `/bridge/tasks/${encodedId}/complete`, payload);
        }
        throw err;
      }
    }
  }

  // -------------------------------------------------------------------------
  // Gemini 会话 ID & DOM 输入框探测工具（全量基于 createElement，零动态 HTML 拼接，兼容 TrustedHTML）
  // -------------------------------------------------------------------------
  function getConversationIdFromUrl() {
    const m = location.pathname.match(/^\/app\/([A-Za-z0-9_-]{6,64})/i);
    return m ? m[1] : null;
  }

  function getConversationId() {
    const fromUrl = getConversationIdFromUrl();
    if (fromUrl) return fromUrl;
    // 首轮刚发出时侧边栏可能先于地址栏高亮出新会话链接
    const hasTurns = document.querySelectorAll('user-query, model-response').length > 0;
    if (hasTurns) {
      const activeNav = document.querySelector('a[href*="/app/"].is-active, a[href*="/app/"].mdc-list-item--activated');
      if (activeNav) {
        const href = activeNav.getAttribute('href') || '';
        const m2 = href.match(/\/app\/([A-Za-z0-9_-]{6,64})/i);
        if (m2) return m2[1];
      }
    }
    return null;
  }

  function getEditorBox() {
    return document.querySelector(
      'rich-textarea .ql-editor, rich-textarea [contenteditable="true"], div[contenteditable="true"][role="textbox"], .ql-editor[contenteditable="true"], rich-textarea textarea, textarea[aria-label]'
    );
  }

  /**
   * 精准读取当前 Gemini 输入框中的真实用户手敲草稿文本：
   * 自动剔除零宽字符与 Quill 空编辑器常见的单个 '\n' 占位符 / ql-blank 空态。
   */
  function getComposerDraftText() {
    const box = getEditorBox();
    if (!box) return '';
    if (box.tagName === 'TEXTAREA' || box.tagName === 'INPUT') {
      const val = String(box.value || '').replace(/[\u200B-\u200D\uFEFF]/g, '');
      return val.trim().length > 0 ? val : '';
    }
    if (box.classList && box.classList.contains('ql-blank')) {
      return '';
    }
    const raw = String(box.innerText !== undefined ? box.innerText : (box.textContent || ''))
      .replace(/[\u200B-\u200D\uFEFF]/g, '');
    if (!raw || raw === '\n' || raw === '\r\n' || raw.trim().length === 0) {
      return '';
    }
    // 去掉 Quill 段落末尾自带的单个换行，但完整保留用户多行草稿内容
    return raw.replace(/\r?\n$/, '');
  }

  function dispatchComposerEvents(box, textVal = '') {
    if (!box) return;
    try {
      box.dispatchEvent(new InputEvent('input', { bubbles: true, data: textVal, inputType: 'insertText' }));
    } catch {
      box.dispatchEvent(new Event('input', { bubbles: true }));
    }
    box.dispatchEvent(new Event('change', { bubbles: true }));
    box.dispatchEvent(new KeyboardEvent('keyup', { bubbles: true, key: ' ' }));
  }

  async function clearComposerText() {
    const box = getEditorBox();
    if (!box) return;
    box.focus();
    if (box.tagName === 'TEXTAREA' || box.tagName === 'INPUT') {
      box.value = '';
      dispatchComposerEvents(box, '');
      await sleep(80);
      return;
    }
    try {
      const sel = window.getSelection();
      if (sel) {
        sel.selectAllChildren(box);
        document.execCommand('delete', false, null);
      }
    } catch {}
    if (getComposerDraftText().trim().length > 0) {
      while (box.firstChild) box.removeChild(box.firstChild);
      const p = document.createElement('p');
      p.appendChild(document.createElement('br'));
      box.appendChild(p);
      if (box.classList) box.classList.add('ql-blank');
    }
    dispatchComposerEvents(box, '');
    await sleep(80);
  }

  async function setComposerText(fullText) {
    await clearComposerText();
    if (!fullText) return;
    await insertPromptText(fullText);
  }

  function findSendButton() {
    const btns = Array.from(document.querySelectorAll('input-area-v2 button, chat-window button'));
    return btns.find((b) => {
      const icon = b.querySelector('mat-icon')?.getAttribute('fonticon') || b.querySelector('mat-icon')?.textContent?.trim();
      const aria = b.getAttribute('aria-label') || '';
      return icon === 'arrow_upward' || icon === 'send' || /发送|Send message|Send/i.test(aria);
    }) || null;
  }

  function findStopButton() {
    const btns = Array.from(document.querySelectorAll('input-area-v2 button, chat-window button'));
    return btns.find((b) => {
      const icon = b.querySelector('mat-icon')?.getAttribute('fonticon') || b.querySelector('mat-icon')?.textContent?.trim();
      const aria = b.getAttribute('aria-label') || '';
      return icon === 'stop' || icon === 'stop_circle' || /停止回答|停止|Stop generating|Stop response/i.test(aria);
    }) || null;
  }

  function isGenerating() {
    if (findStopButton()) return true;
    const lastResp = Array.from(document.querySelectorAll('model-response')).pop();
    if (lastResp) {
      if (lastResp.querySelector('[aria-busy="true"], .response-streaming, mat-progress-bar')) return true;
    }
    return false;
  }

  function findPlusButton() {
    const btns = Array.from(document.querySelectorAll('input-area-v2 button, chat-window button'));
    return btns.find((b) => {
      const icon = b.querySelector('mat-icon')?.getAttribute('fonticon') || b.querySelector('mat-icon')?.textContent?.trim();
      const aria = b.getAttribute('aria-label') || '';
      return icon === 'plus' || /上传和工具|Upload|Add/i.test(aria);
    }) || null;
  }

  function closeOverlays() {
    const backdrop = document.querySelector('.cdk-overlay-backdrop');
    if (backdrop) backdrop.click();
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', code: 'Escape', keyCode: 27, bubbles: true }));
  }

  async function selectToolMode(mode) {
    const labelMap = {
      image: /制作图片|Create image/i,
      video: /制作视频|Create video/i,
      music: /制作音乐|Create music/i,
    };
    const re = labelMap[mode];
    if (!re) return false;
    const plusBtn = findPlusButton();
    if (!plusBtn) return false;
    plusBtn.click();
    await sleep(350);
    const items = Array.from(document.querySelectorAll('.cdk-overlay-container gem-menu-item, .cdk-overlay-container [role="menuitemcheckbox"]'));
    const target = items.find((el) => re.test((el.innerText || el.getAttribute('aria-label') || '').trim()));
    if (target) {
      const checked = target.getAttribute('aria-checked') === 'true';
      if (!checked) target.click();
      await sleep(250);
      return true;
    }
    closeOverlays();
    return false;
  }

  async function attachFilesToGemini(fileObjs) {
    const mediaFiles = [];
    const docFiles = [];
    for (const f of fileObjs) {
      if (/^(image|video)\//i.test(f.type)) mediaFiles.push(f);
      else docFiles.push(f);
    }

    const injectViaHiddenInputs = async () => {
      const plusBtn = findPlusButton();
      if (plusBtn) {
        plusBtn.click();
        await sleep(350);
      }
      const inputs = Array.from(document.querySelectorAll('input.hidden-file-input, input[type="file"]'));
      let matched = 0;

      if (mediaFiles.length > 0) {
        const mediaInput = inputs.find((inp) => /image\/\*|video\/\*/i.test(inp.accept || '')) || inputs[0];
        if (mediaInput) {
          const dt = new DataTransfer();
          mediaFiles.forEach((f) => dt.items.add(f));
          mediaInput.files = dt.files;
          mediaInput.dispatchEvent(new Event('change', { bubbles: true }));
          matched += mediaFiles.length;
        }
      }

      if (docFiles.length > 0) {
        const docInput = inputs.find((inp) => /\.pdf|\.txt/i.test(inp.accept || '')) || inputs[0];
        if (docInput) {
          const dt = new DataTransfer();
          docFiles.forEach((f) => dt.items.add(f));
          docInput.files = dt.files;
          docInput.dispatchEvent(new Event('change', { bubbles: true }));
          matched += docFiles.length;
        }
      }

      await sleep(200);
      closeOverlays();
      return matched;
    };

    const viaInput = await injectViaHiddenInputs();
    if (viaInput >= fileObjs.length) return;

    // 兜底：对图片直接走 paste 事件
    const box = getEditorBox();
    if (!box) throw new Error('未找到 Gemini 输入框');
    box.focus();
    const dt = new DataTransfer();
    fileObjs.forEach((f) => dt.items.add(f));
    box.dispatchEvent(new ClipboardEvent('paste', { bubbles: true, cancelable: true, clipboardData: dt }));
  }

  async function waitForUploadComplete(expectedCount, maxWaitMs = 120000) {
    const start = Date.now();
    let stableSince = 0;

    while (Date.now() - start < maxWaitMs) {
      const chips = document.querySelectorAll(
        '.text-input-field uploader-file-preview, .text-input-field gem-media-attachment'
      ).length;
      const busyNodes = document.querySelectorAll(
        '.text-input-field mat-progress-spinner, .text-input-field mat-progress-bar, .text-input-field [role="progressbar"], .text-input-field [aria-busy="true"], .text-input-field .uploading'
      ).length;
      const sendBtn = findSendButton();
      const sendReady = !!sendBtn && !sendBtn.disabled && sendBtn.getAttribute('aria-disabled') !== 'true';
      const uploadIdle = inflightUploads === 0 && (Date.now() - lastUploadDoneAt > 350 || lastUploadDoneAt === 0);

      if (chips >= expectedCount && busyNodes === 0 && uploadIdle && sendReady) {
        if (!stableSince) stableSince = Date.now();
        if (Date.now() - stableSince >= 650) {
          return true;
        }
      } else {
        stableSince = 0;
      }
      await sleep(250);
    }
    throw new Error('等待附件上传完成超时');
  }

  async function insertPromptText(promptText) {
    if (!promptText) return;
    const box = getEditorBox();
    if (!box) throw new Error('未找到 Gemini 输入框');
    const text = String(promptText);
    box.focus();

    if (box.tagName === 'TEXTAREA' || box.tagName === 'INPUT') {
      const proto = box.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
      const setter = Object.getOwnPropertyDescriptor(proto, 'value')?.set;
      if (setter) setter.call(box, text);
      else box.value = text;
      box.dispatchEvent(new Event('input', { bubbles: true }));
      box.dispatchEvent(new Event('change', { bubbles: true }));
      await sleep(250);
      return;
    }

    const expectedMinLen = Math.max(1, Math.floor(text.trim().length * 0.5));
    const getComposerLen = () =>
      (box.innerText || box.textContent || '').replace(/[\u200B-\u200D\uFEFF]/g, '').trim().length;
    const selectAllAndDelete = () => {
      try {
        box.focus();
        const sel = window.getSelection();
        if (sel) {
          const range = document.createRange();
          range.selectNodeContents(box);
          sel.removeAllRanges();
          sel.addRange(range);
        }
        document.execCommand('delete', false, null);
      } catch (_) {}
    };

    // Stage 1: Synthetic Clipboard Paste
    selectAllAndDelete();
    try {
      const dt = new DataTransfer();
      dt.setData('text/plain', text);
      box.dispatchEvent(new ClipboardEvent('paste', { bubbles: true, cancelable: true, clipboardData: dt }));
    } catch (_) {}
    await sleep(60);

    // Stage 2: execCommand('insertText') Fallback
    if (getComposerLen() < expectedMinLen) {
      selectAllAndDelete();
      try {
        document.execCommand('insertText', false, text);
      } catch (_) {}
      await sleep(60);
    }

    // Stage 3: TrustedHTML-Safe Paragraph DOM Construction + InputEvent Fallback
    if (getComposerLen() < expectedMinLen) {
      const pNodes = text.replace(/\r\n/g, '\n').split('\n').map((ln) => {
        const p = document.createElement('p');
        p.textContent = ln || '\u200B';
        return p;
      });
      box.replaceChildren(...pNodes);
      if (box.classList) box.classList.remove('ql-blank');
      try {
        box.dispatchEvent(new InputEvent('input', { bubbles: true, cancelable: true, inputType: 'insertFromPaste', data: text }));
      } catch (_) {
        box.dispatchEvent(new Event('input', { bubbles: true }));
      }
      box.dispatchEvent(new Event('change', { bubbles: true }));
    }

    // Settle wait so Angular/Quill send button unlocks reliably
    await sleep(250);
  }

  async function clickSendOnce() {
    for (let i = 0; i < 15; i++) {
      const btn = findSendButton();
      if (btn && !btn.disabled && btn.getAttribute('aria-disabled') !== 'true') {
        btn.click();
        return true;
      }
      await sleep(200);
    }
    throw new Error('发送按钮不可用或未就绪');
  }

  // -------------------------------------------------------------------------
  // 产物提取（图片 / 视频 / 音乐）
  // -------------------------------------------------------------------------
  function normalizeGoogleImageUrl(url) {
    if (!url) return url;
    if (/lh3\.googleusercontent\.com/i.test(url)) {
      if (/=[sw]\d+[^/?#]*$/i.test(url)) {
        return url.replace(/=[sw]\d+[^/?#]*$/i, '=s0');
      }
      if (!/=s0($|\?)/i.test(url)) {
        return url.includes('?') ? url.replace(/\?/, '=s0?') : url + '=s0';
      }
    }
    return url;
  }

  function extractMediaFromResponseEl(respEl, kind) {
    const out = [];
    const seen = new Set();
    const addCandidate = (url, mediaType, nameHint, el = null) => {
      if (!url || seen.has(url)) return;
      seen.add(url);
      out.push({ url, mediaType, nameHint, el });
    };
    if (!respEl) return out;

    if (kind === 'auto' || kind === 'image') {
      const imgs = Array.from(
        respEl.querySelectorAll('generated-image img, single-image img, img')
      ).filter((img) => {
        const src = img.currentSrc || img.src || '';
        const cls = String(img.className || '');
        if (!src) return false;
        if (/sparkle-image|mavatar-image|user-icon|avatar/i.test(cls)) return false;
        if (/gstatic\.com\/lamda\/images\/gemini_sparkle/i.test(src)) return false;
        if (!img.complete) return false;
        return img.naturalWidth >= 128 || /gg-dl|rd-gg-dl|work\.fife\.usercontent|^blob:|^data:image\//i.test(src);
      });
      imgs.forEach((img, idx) => {
        const rawUrl = img.currentSrc || img.src || '';
        addCandidate(normalizeGoogleImageUrl(rawUrl), 'image', `gemini_image_${idx}.png`, img);
      });
    }

    if (kind === 'auto' || kind === 'video') {
      const videos = Array.from(respEl.querySelectorAll('video, video source'));
      videos.forEach((v, idx) => {
        const src = v.currentSrc || v.src || v.getAttribute('src') || '';
        if (src) addCandidate(src, 'video', `gemini_video_${idx}.mp4`);
      });
    }

    if (kind === 'auto' || kind === 'music') {
      const audios = Array.from(respEl.querySelectorAll('audio, audio source'));
      audios.forEach((a, idx) => {
        const src = a.currentSrc || a.src || a.getAttribute('src') || '';
        if (src) addCandidate(src, 'music', `gemini_music_${idx}.mp3`);
      });
    }

    const links = Array.from(respEl.querySelectorAll('a[href]'));
    links.forEach((a, idx) => {
      const href = a.href || '';
      if (/contribution\.usercontent\.google\.com\/download|lh3\.googleusercontent\.com\/gg-dl/i.test(href)) {
        addCandidate(normalizeGoogleImageUrl(href), kind === 'auto' ? 'media' : kind, `gemini_artifact_${idx}`);
      }
    });
    return out;
  }

  function collectGeneratedMedia(kind, taskStartedAt, minRespIndex = 0, allowHistoryScan = true) {
    const resps = Array.from(document.querySelectorAll('model-response'));
    if (resps.length > minRespIndex) {
      if (allowHistoryScan) {
        for (let i = resps.length - 1; i >= minRespIndex; i--) {
          const found = extractMediaFromResponseEl(resps[i], kind);
          if (found.length > 0) return found;
        }
      } else {
        for (let i = resps.length - 1; i >= minRespIndex; i--) {
          const found = extractMediaFromResponseEl(resps[i], kind);
          if (found.length > 0) return found;
        }
      }
    }

    const out = [];
    const seen = new Set();
    for (const item of recentMediaUrls) {
      if (item.ts >= taskStartedAt - 15000 && !seen.has(item.url)) {
        seen.add(item.url);
        out.push({ url: normalizeGoogleImageUrl(item.url), mediaType: kind, nameHint: 'gemini_artifact' });
      }
    }
    return out;
  }

  async function extractImageViaCanvas(imgEl, targetPathHint = '') {
    if (!imgEl || !imgEl.naturalWidth || !imgEl.naturalHeight) {
      throw new Error('image element not loaded');
    }
    const canvas = document.createElement('canvas');
    canvas.width = imgEl.naturalWidth;
    canvas.height = imgEl.naturalHeight;
    const ctx = canvas.getContext('2d');
    ctx.drawImage(imgEl, 0, 0);
    const wantJpeg = /\.jpe?g$/i.test(String(targetPathHint || ''));
    const mime = wantJpeg ? 'image/jpeg' : 'image/png';
    const blob = await new Promise((res) => canvas.toBlob(res, mime, wantJpeg ? 0.95 : undefined));
    if (!blob) throw new Error('canvas.toBlob returned null');
    return { buf: await blob.arrayBuffer(), mime: blob.type || mime };
  }

  async function fetchMediaBytes(candidate, targetPathHint = '') {
    const url = typeof candidate === 'string' ? candidate : candidate.url;
    const el = typeof candidate === 'object' ? candidate.el : null;

    if (blobUrlCache.has(url)) {
      const cachedBlob = blobUrlCache.get(url);
      return { buf: await cachedBlob.arrayBuffer(), mime: cachedBlob.type || '' };
    }

    if (url.startsWith('blob:') || url.startsWith('data:')) {
      try {
        const pageFetch = (typeof unsafeWindow !== 'undefined' && typeof unsafeWindow.fetch === 'function')
          ? unsafeWindow.fetch.bind(unsafeWindow)
          : fetch;
        const resp = await pageFetch(url);
        if (!resp.ok) throw new Error(`blob/data fetch failed: ${resp.status}`);
        const mime = resp.headers.get('content-type') || '';
        const buf = await resp.arrayBuffer();
        return { buf, mime };
      } catch (err) {
        if (el && el.tagName === 'IMG') {
          return await extractImageViaCanvas(el, targetPathHint);
        }
        throw err;
      }
    }
    const res = await gmRequest({
      method: 'GET',
      url,
      responseType: 'arraybuffer',
      timeout: 120000,
    });
    let mime = '';
    const m = /content-type:\s*([^\r\n;]+)/i.exec(res.responseHeaders || '');
    if (m) mime = m[1].trim();
    return { buf: res.response, mime };
  }

  // -------------------------------------------------------------------------
  // 输入框手敲草稿礼貌避让锁（防吞字核心体验）
  // -------------------------------------------------------------------------
  let pendingDraftWakeup = null;
  const handledWakeupTaskIds = new Set();
  let draftCardHost = null;
  let draftCardRoot = null;

  function rememberHandledTaskId(taskId) {
    if (!taskId) return;
    handledWakeupTaskIds.add(String(taskId));
    if (handledWakeupTaskIds.size > 120) {
      const oldest = handledWakeupTaskIds.values().next().value;
      handledWakeupTaskIds.delete(oldest);
    }
  }

  function clearPendingDraftWakeup() {
    if (pendingDraftWakeup && pendingDraftWakeup.timerId) {
      clearInterval(pendingDraftWakeup.timerId);
    }
    pendingDraftWakeup = null;
    if (draftCardHost) {
      draftCardHost.remove();
      draftCardHost = null;
      draftCardRoot = null;
    }
  }

  async function waitForComposerClearedAfterSend(maxWaitMs = 3000) {
    const start = Date.now();
    while (Date.now() - start < maxWaitMs) {
      if (getComposerDraftText().trim().length === 0) return true;
      await sleep(120);
    }
    return false;
  }

  async function waitUntilGenerationSettled(cooldownMs = 3000, maxWaitMs = 180000) {
    const start = Date.now();
    while (Date.now() - start < maxWaitMs) {
      while (isGenerating() && Date.now() - start < maxWaitMs) {
        await sleep(300);
      }
      if (cooldownMs > 0) {
        await sleep(cooldownMs);
      }
      if (!isGenerating()) return true;
    }
    return !isGenerating();
  }

  function renderDraftAvoidanceCard(wakeup) {
    if (!document.body && !document.documentElement) return;
    if (!draftCardHost || !draftCardHost.isConnected) {
      draftCardHost = document.createElement('div');
      draftCardHost.id = 'pc-mcp-draft-avoidance-host';
      Object.assign(draftCardHost.style, {
        position: 'fixed',
        bottom: '50px',
        right: '16px',
        zIndex: '100005',
        maxWidth: '430px',
        width: 'calc(100vw - 32px)',
      });
      draftCardRoot = typeof draftCardHost.attachShadow === 'function'
        ? draftCardHost.attachShadow({ mode: 'closed' })
        : draftCardHost;
      (document.body || document.documentElement).appendChild(draftCardHost);
    }

    while (draftCardRoot.firstChild) draftCardRoot.removeChild(draftCardRoot.firstChild);

    const card = document.createElement('div');
    Object.assign(card.style, {
      background: 'linear-gradient(180deg, #1f1b16 0%, #18181b 100%)',
      color: '#f4f4f5',
      border: '1px solid #f59e0b',
      borderRadius: '12px',
      padding: '14px',
      boxShadow: '0 12px 34px rgba(0, 0, 0, 0.62)',
      fontFamily: 'system-ui, -apple-system, sans-serif',
      fontSize: '12px',
      lineHeight: '1.5',
    });

    const hdr = document.createElement('div');
    Object.assign(hdr.style, {
      fontWeight: '700',
      fontSize: '13px',
      color: '#fbbf24',
      marginBottom: '6px',
    });
    hdr.textContent = '📦 从端已汇报（检测到输入框有未发草稿，已暂停自动填入）';
    card.appendChild(hdr);

    const meta = (wakeup.task && wakeup.task.harness_meta) || {};
    if (meta.tag) {
      const badgeRow = document.createElement('div');
      Object.assign(badgeRow.style, {
        display: 'inline-flex',
        alignItems: 'center',
        gap: '6px',
        padding: '2px 8px',
        borderRadius: '999px',
        background: 'rgba(245, 158, 11, 0.16)',
        border: '1px solid rgba(251, 191, 36, 0.4)',
        color: '#fde68a',
        fontSize: '11px',
        marginBottom: '8px',
      });
      badgeRow.textContent = `🎯 工单 ${meta.tag}${meta.round ? ` · R${meta.round}` : ''}${meta.status ? ` · ${meta.status}` : ''}`;
      card.appendChild(badgeRow);
    }

    const preview = document.createElement('div');
    const cleanPrompt = String(wakeup.prompt || '').trim();
    preview.textContent = cleanPrompt.length > 220 ? cleanPrompt.slice(0, 220) + '…' : cleanPrompt;
    Object.assign(preview.style, {
      background: '#111214',
      border: '1px solid #27272a',
      borderRadius: '8px',
      padding: '8px 10px',
      marginBottom: '8px',
      color: '#d4d4d8',
      fontSize: '11.5px',
      maxHeight: '100px',
      overflowY: 'auto',
      whiteSpace: 'pre-wrap',
      wordBreak: 'break-word',
    });
    card.appendChild(preview);

    const liveHint = document.createElement('div');
    liveHint.textContent = '💡 绝不覆盖您的手敲草稿：若您直接发送或删空草稿，空闲冷却后将自动顺滑补发。';
    Object.assign(liveHint.style, {
      fontSize: '11px',
      color: '#a1a1aa',
      marginBottom: '10px',
    });
    wakeup.liveHintEl = liveHint;
    card.appendChild(liveHint);

    const btnCol = document.createElement('div');
    Object.assign(btnCol.style, {
      display: 'flex',
      flexWrap: 'wrap',
      gap: '6px',
    });

    const allBtns = [];
    const createActionBtn = (label, bg, border, fg, onClick) => {
      const b = document.createElement('button');
      b.textContent = label;
      Object.assign(b.style, {
        padding: '6px 10px',
        borderRadius: '7px',
        border,
        background: bg,
        color: fg,
        fontSize: '12px',
        fontWeight: '600',
        cursor: 'pointer',
      });
      b.addEventListener('click', async () => {
        if (wakeup.delivering) return;
        wakeup.delivering = true;
        allBtns.forEach((btn) => {
          btn.disabled = true;
          btn.style.opacity = '0.55';
        });
        try {
          await onClick();
        } catch (err) {
          const msg = String(err && err.message ? err.message : err);
          showToast('处理唤醒消息失败: ' + msg, 'error');
          wakeup.delivering = false;
          allBtns.forEach((btn) => {
            btn.disabled = false;
            btn.style.opacity = '1';
          });
        }
      });
      allBtns.push(b);
      btnCol.appendChild(b);
    };

    // 按钮 1：[⚡ 暂存草稿立即唤醒]
    createActionBtn('⚡ 暂存草稿立即唤醒', '#d97706', 'none', '#ffffff', async () => {
      const stashedDraft = getComposerDraftText();
      const targetTaskId = wakeup.taskId;
      const targetPrompt = wakeup.prompt;
      const targetSlot = wakeup.slot;
      const turnIdx = wakeup.task && wakeup.task.turn_index;

      rememberHandledTaskId(targetTaskId);
      clearPendingDraftWakeup();
      setPillStatus('暂存草稿并发送唤醒...', '#f59e0b');

      if (isGenerating()) {
        await waitUntilGenerationSettled(3000, 120000);
      }
      await clearComposerText();
      await insertPromptText(targetPrompt);
      await clickSendOnce();

      await completeTask(
        targetTaskId,
        'completed',
        { result: { mode: 'stash_draft_and_send', turn_index: turnIdx, restored_draft_chars: stashedDraft.length } },
        targetSlot
      ).catch(() => null);

      if (stashedDraft.trim().length > 0) {
        await waitForComposerClearedAfterSend(3000);
        await sleep(1500);
        await setComposerText(stashedDraft);
        showToast('⚡ 已立即发送从端唤醒，并已将您刚才手敲的草稿还原回输入框！', 'success', 4500);
      } else {
        showToast('⚡ 已立即发送从端唤醒消息！', 'success');
      }
      setPillStatus('唤醒已发 & 草稿已还原', '#10b981');
    });

    // 按钮 2：[📎 追加到草稿末尾]
    createActionBtn('📎 追加到草稿末尾', '#2563eb', 'none', '#ffffff', async () => {
      const curDraft = getComposerDraftText();
      const targetTaskId = wakeup.taskId;
      const targetPrompt = wakeup.prompt;
      const targetSlot = wakeup.slot;
      const turnIdx = wakeup.task && wakeup.task.turn_index;

      const merged = curDraft.trim().length > 0
        ? `${curDraft.replace(/\s+$/, '')}\n\n${targetPrompt}`
        : targetPrompt;

      rememberHandledTaskId(targetTaskId);
      clearPendingDraftWakeup();
      await setComposerText(merged);

      await completeTask(
        targetTaskId,
        'completed',
        { result: { mode: 'appended_to_draft', turn_index: turnIdx } },
        targetSlot
      ).catch(() => null);

      setPillStatus('已追加至草稿末尾', '#3b82f6');
      showToast('📎 已追加到当前草稿末尾（未自动点发送，您可检查后手动发送）。', 'info', 4000);
    });

    // 按钮 3：[✕ 忽略本次自动填入]
    createActionBtn('✕ 忽略本次自动填入', 'transparent', '1px solid #52525b', '#e4e4e7', async () => {
      const targetTaskId = wakeup.taskId;
      const targetSlot = wakeup.slot;
      const turnIdx = wakeup.task && wakeup.task.turn_index;

      rememberHandledTaskId(targetTaskId);
      clearPendingDraftWakeup();
      await completeTask(
        targetTaskId,
        'completed',
        { result: { mode: 'ignored_by_user', turn_index: turnIdx } },
        targetSlot
      ).catch(() => null);

      setPillStatus('已忽略本次填入', '#71717a');
      showToast('已忽略本次自动填入并结单。', 'info');
    });

    card.appendChild(btnCol);
    draftCardRoot.appendChild(card);
  }

  function deferWakeupForDraft(task, slot = activeSlot) {
    const taskId = String(task.task_id || task.id || '');
    if (pendingDraftWakeup && pendingDraftWakeup.taskId === taskId) {
      return;
    }
    if (pendingDraftWakeup) {
      // 若有新唤醒取代了旧挂起卡片，先把旧单平滑结清再替换新卡
      const prev = pendingDraftWakeup;
      clearPendingDraftWakeup();
      completeTask(prev.taskId, 'cancelled', { error: 'superseded_by_newer_wakeup' }, prev.slot).catch(() => null);
    }

    const wakeup = {
      taskId,
      slot: normalizeSlot(slot),
      task,
      prompt: String(task.prompt || ''),
      createdAt: Date.now(),
      wasGenerating: false,
      lastGenEndedAt: 0,
      emptyTicks: 0,
      delivering: false,
      liveHintEl: null,
      timerId: null,
    };
    pendingDraftWakeup = wakeup;

    // 先向后端温和回报 running 接管态（忽略不支持 running 更新的端点错误）
    completeTask(taskId, 'running', { result: { deferred_by_draft_lock: true } }, wakeup.slot).catch(() => null);
    setPillStatus('草稿避让挂起中...', '#f59e0b');
    renderDraftAvoidanceCard(wakeup);

    // 每 1000ms 轻量巡检：若用户自行发走草稿或清空了草稿，等生成冷却后自动顺滑补发！
    wakeup.timerId = setInterval(async () => {
      if (!pendingDraftWakeup || pendingDraftWakeup !== wakeup || wakeup.delivering) return;

      if (isGenerating()) {
        wakeup.wasGenerating = true;
        wakeup.lastGenEndedAt = Date.now();
        wakeup.emptyTicks = 0;
        if (wakeup.liveHintEl) {
          wakeup.liveHintEl.textContent = '⏳ 检测到当前正在生成回答，待本轮生成结束并冷却 3s 后将自动为您补发...';
          wakeup.liveHintEl.style.color = '#fcd34d';
        }
        return;
      }

      if (wakeup.wasGenerating) {
        wakeup.wasGenerating = false;
        wakeup.lastGenEndedAt = Date.now();
      }

      const sinceGenEnded = wakeup.lastGenEndedAt > 0 ? Date.now() - wakeup.lastGenEndedAt : Infinity;
      if (sinceGenEnded < 3000) {
        const remSec = Math.max(1, Math.ceil((3000 - sinceGenEnded) / 1000));
        if (wakeup.liveHintEl) {
          wakeup.liveHintEl.textContent = `⏳ 生成已结束，正在冷却确认空闲 (${remSec}s)...`;
          wakeup.liveHintEl.style.color = '#93c5fd';
        }
        return;
      }

      const curDraft = getComposerDraftText();
      if (curDraft.trim().length > 0) {
        wakeup.emptyTicks = 0;
        if (wakeup.liveHintEl) {
          wakeup.liveHintEl.textContent = '💡 绝不覆盖您的手敲草稿：若您直接发送或删空草稿，空闲冷却后将自动顺滑补发。';
          wakeup.liveHintEl.style.color = '#a1a1aa';
        }
        return;
      }

      wakeup.emptyTicks += 1;
      // 若刚经历完 3s 生成冷却则可立即补发；若是用户手动删空草稿，连续 2 次巡检为空再补发以防删字瞬间误触
      const neededTicks = wakeup.lastGenEndedAt > 0 ? 1 : 2;
      if (wakeup.emptyTicks < neededTicks) return;

      // 最终二次校验：确保既未在生成，且草稿依然为空
      if (isGenerating() || getComposerDraftText().trim().length > 0) return;

      wakeup.delivering = true;
      rememberHandledTaskId(wakeup.taskId);
      clearPendingDraftWakeup();
      try {
        setPillStatus('草稿已空闲，自动补发唤醒...', '#10b981');
        await insertPromptText(wakeup.prompt);
        await clickSendOnce();
        await completeTask(
          wakeup.taskId,
          'completed',
          { result: { mode: 'auto_delivered_after_draft_cleared', turn_index: wakeup.task.turn_index } },
          wakeup.slot
        ).catch(() => null);
        setPillStatus('已自动补发从端汇报', '#10b981');
        showToast('🚀 检测到输入框已空闲，已自动顺滑补发从端汇报！', 'success');
      } catch (err) {
        const msg = String(err && err.message ? err.message : err);
        setPillStatus('自动补发失败: ' + msg.slice(0, 18), '#ef4444');
        await completeTask(wakeup.taskId, 'failed', { error: msg }, wakeup.slot).catch(() => null);
      }
    }, 1000);
  }

  // -------------------------------------------------------------------------
  // 任务执行器（兼容 Solo 单兵全部任务 + Harness 主从避让唤醒）
  // -------------------------------------------------------------------------
  let taskRunning = false;

  async function runUploadMediaTask(task, slot = activeSlot) {
    const taskId = task.task_id || task.id;
    setPillStatus('等待回合结束...', '#f59e0b');
    const waitGenStart = Date.now();
    while (isGenerating() && Date.now() - waitGenStart < 120000) {
      await sleep(300);
    }
    await sleep((task.delay_sec || 2) * 1000);

    setPillStatus(`拉取 ${task.files.length} 个文件...`, '#3b82f6');
    const fileObjs = [];
    for (const spec of task.files) {
      const buf = await mcpDownloadBuffer(`/bridge/file/${encodeURIComponent(taskId)}/${spec.index}`, slot);
      fileObjs.push(new File([buf], spec.name, { type: spec.mime || 'application/octet-stream' }));
    }

    if (task.tool_mode && task.tool_mode !== 'none') {
      await selectToolMode(task.tool_mode);
    }

    setPillStatus('上传媒体到会话...', '#3b82f6');
    await attachFilesToGemini(fileObjs);
    await waitForUploadComplete(fileObjs.length, 150000);

    if (task.prompt) {
      await insertPromptText(task.prompt);
    }

    if (task.auto_send !== false) {
      setPillStatus('上传完成，自动发送...', '#10b981');
      await clickSendOnce();
    }

    await completeTask(
      taskId,
      'completed',
      { result: { uploaded_count: fileObjs.length, auto_send: task.auto_send !== false } },
      slot
    );
    setPillStatus('上传并发送完成', '#10b981');
  }

  async function runSaveMediaTask(task, slot = activeSlot) {
    const taskId = task.task_id || task.id;
    const taskStartedAt = Date.now();
    setPillStatus('等待回合停稳...', '#f59e0b');
    const waitStop0 = Date.now();
    while (isGenerating() && Date.now() - waitStop0 < 120000) {
      await sleep(300);
    }
    await sleep((task.delay_sec || 2) * 1000);

    let minRespIndex = 0;
    const hasTrigger = Boolean(task.trigger_prompt);
    if (hasTrigger) {
      setPillStatus('发起生成请求...', '#3b82f6');
      if (task.media_kind && task.media_kind !== 'auto') {
        await selectToolMode(task.media_kind);
      }
      await insertPromptText(task.trigger_prompt);
      const prevCount = document.querySelectorAll('model-response').length;
      minRespIndex = prevCount;
      await clickSendOnce();

      const startWait = Date.now();
      while (Date.now() - startWait < 30000) {
        if (isGenerating() || document.querySelectorAll('model-response').length > prevCount) break;
        await sleep(250);
      }
    }

    setPillStatus('等待生成产物就绪...', '#3b82f6');
    const deadline = Date.now() + (task.timeout_sec || 240) * 1000;
    let candidates = [];
    while (Date.now() < deadline) {
      if (!isGenerating()) {
        candidates = collectGeneratedMedia(task.media_kind || 'auto', taskStartedAt, minRespIndex, !hasTrigger);
        if (candidates.length > 0) {
          await sleep(800);
          candidates = collectGeneratedMedia(task.media_kind || 'auto', taskStartedAt, minRespIndex, !hasTrigger);
          break;
        }
      }
      await sleep(500);
    }

    if (candidates.length === 0) {
      throw new Error('未在当前回答中检测到可下载的图片/视频/音乐产物');
    }

    setPillStatus(`下载 ${candidates.length} 个产物落盘...`, '#3b82f6');
    const saved = [];
    for (let i = 0; i < candidates.length; i++) {
      const c = candidates[i];
      const { buf, mime } = await fetchMediaBytes(c, task.target_path || '');
      if (!buf || buf.byteLength === 0) continue;
      const up = await mcpUploadArtifact(taskId, i, c.nameHint, mime, buf, slot);
      if (up && up.saved) saved.push(up.saved);
    }

    if (saved.length === 0) {
      throw new Error('产物下载字节为空');
    }

    await completeTask(taskId, 'completed', { result: { saved_files: saved } }, slot);
    setPillStatus(`已保存 ${saved.length} 个文件`, '#10b981');
  }

  let continueChipEl = null;
  let activeContinueCancelled = false;

  function removeContinueChip() {
    if (continueChipEl) {
      continueChipEl.remove();
      continueChipEl = null;
    }
  }

  function showContinueChip(turnLabel, remainingSec, onCancel) {
    removeContinueChip();
    if (!document.body) return null;
    const chip = document.createElement('div');
    chip.id = 'pc-work-mcp-continue-chip';
    Object.assign(chip.style, {
      position: 'fixed',
      bottom: '44px',
      right: '16px',
      zIndex: '100000',
      display: 'inline-flex',
      alignItems: 'center',
      gap: '8px',
      padding: '6px 10px',
      borderRadius: '8px',
      background: '#18181b',
      color: '#fde68a',
      border: '1px solid #f59e0b',
      fontSize: '12px',
      fontFamily: 'system-ui, sans-serif',
      boxShadow: '0 4px 14px rgba(0,0,0,0.45)',
    });
    const txt = document.createElement('span');
    txt.textContent = `⏳ 唤醒倒计时 ${turnLabel} (${remainingSec}s)`;
    const btn = document.createElement('button');
    btn.textContent = '⏸ 暂停取消';
    Object.assign(btn.style, {
      padding: '3px 8px',
      borderRadius: '5px',
      border: 'none',
      background: '#dc2626',
      color: '#ffffff',
      fontSize: '11px',
      cursor: 'pointer',
    });
    btn.addEventListener('click', async () => {
      btn.disabled = true;
      btn.textContent = '已取消';
      await onCancel();
    });
    chip.appendChild(txt);
    chip.appendChild(btn);
    document.body.appendChild(chip);
    continueChipEl = chip;
    return txt;
  }

  const SESSION_KEY_REMOTE_SYNC_WAKEUP = 'pc_mcp_remote_sync_wakeup_v1';

  // 检查当前网页原生对话区域（排除油猴自身浮标/通知/面板）是否已包含指定工单 tag。
  // 当主人在外出时用手机打开【同一个 Gemini 会话】派单，家里电脑浏览器的 DOM 停留在出门前的旧轮次，
  // 此时网页原生聊天流中找不到新签发的 tag -> 触发自动 reload 同步云端最新对话后再填入汇报发送，防止基于旧轮次分叉！
  function pageConversationContainsTag(tag) {
    const needle = String(tag || '').trim();
    if (!needle || !document.body) return true;
    const mainRoot =
      document.querySelector('main') ||
      document.querySelector('chat-window') ||
      document.querySelector('[role="main"]');
    if (mainRoot && !String(mainRoot.id || '').startsWith('pc-')) {
      return String(mainRoot.innerText || mainRoot.textContent || '').includes(needle);
    }
    const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT, {
      acceptNode(node) {
        let el = node.parentElement;
        while (el) {
          const eid = String(el.id || '');
          if (eid.startsWith('pc-work-mcp-') || eid.startsWith('pc-mcp-')) {
            return NodeFilter.FILTER_REJECT;
          }
          el = el.parentElement;
        }
        return NodeFilter.FILTER_ACCEPT;
      },
    });
    let cur;
    while ((cur = walker.nextNode())) {
      if (cur.nodeValue && cur.nodeValue.includes(needle)) {
        return true;
      }
    }
    return false;
  }

  async function runContinueTurnTask(task, slot = activeSlot, opts = {}) {
    const taskId = String(task.task_id || task.id || '');
    const targetSlot = normalizeSlot(slot);
    const isHarnessTask =
      targetSlot === 'harness' || Boolean(task.harness_meta && Object.keys(task.harness_meta).length > 0);

    activeContinueCancelled = false;
    const meta = task.harness_meta || {};
    const turnLabel = meta.tag
      ? `${meta.tag}${meta.round ? `·R${meta.round}` : ''}`
      : `#${task.turn_index || 1}/${task.max_auto_turns || 5}`;

    setPillStatus(`唤醒等待停稳 ${turnLabel}...`, '#f59e0b');

    // 1) 等待当前模型生成彻底结束
    const waitGenStart = Date.now();
    while (isGenerating() && Date.now() - waitGenStart < 180000) {
      if (activeContinueCancelled) break;
      await sleep(300);
    }

    // 2) 生成后冷却窗口：主从唤醒默认保证至少 3000ms 冷却窗口；单兵续跑保留原配置步进与抖动
    const minCooldownSec = isHarnessTask ? 3 : 5;
    const defaultDelaySec = isHarnessTask ? 3 : 8;
    const defaultJitterSec = isHarnessTask ? 0 : 3;
    const baseDelay = Math.max(
      minCooldownSec,
      Number(task.delay_sec !== undefined && task.delay_sec !== null ? task.delay_sec : defaultDelaySec)
    );
    const jitterMax = Math.max(
      0,
      Number(task.jitter_max_sec !== undefined && task.jitter_max_sec !== null ? task.jitter_max_sec : defaultJitterSec)
    );
    const jitter = jitterMax > 0 ? Math.floor(Math.random() * (jitterMax + 1)) : 0;
    const totalWaitSec = baseDelay + jitter;

    const doCancel = async () => {
      activeContinueCancelled = true;
      if (targetSlot === 'solo') {
        try {
          await mcpJsonForSlot('solo', 'POST', '/bridge/task_plan', {
            action: 'stop',
            conversation_id: getConversationId(),
            tab_id: TAB_ID,
            reason: 'cancelled_by_user_chip',
          });
        } catch {}
      }
    };

    const txtEl = showContinueChip(turnLabel, totalWaitSec, doCancel);
    const waitDeadline = Date.now() + totalWaitSec * 1000;
    try {
      while (Date.now() < waitDeadline) {
        if (
          activeContinueCancelled ||
          (targetSlot === 'solo' && currentTaskPlan && currentTaskPlan.status === 'stopped')
        ) {
          await completeTask(taskId, 'cancelled', { error: 'cancelled_by_user' }, targetSlot);
          setPillStatus('已取消自动唤醒', '#71717a');
          return;
        }
        const rem = Math.max(1, Math.ceil((waitDeadline - Date.now()) / 1000));
        if (txtEl) txtEl.textContent = `⏳ 唤醒冷却 ${turnLabel} (${rem}s)`;
        setPillStatus(`唤醒 ${turnLabel} (${rem}s)`, '#3b82f6');
        await sleep(300);
      }

      if (activeContinueCancelled) {
        await completeTask(taskId, 'cancelled', { error: 'cancelled_by_user' }, targetSlot);
        setPillStatus('已取消自动唤醒', '#71717a');
        return;
      }

      // 冷却完再次确认未在生成；若恰巧在冷却期内又触发了生成，补等停稳并保证 3000ms 冷却！
      if (isGenerating()) {
        setPillStatus(`等待生成结束 ${turnLabel}...`, '#f59e0b');
        await waitUntilGenerationSettled(3000, 120000);
        if (activeContinueCancelled || isGenerating()) {
          throw new Error(activeContinueCancelled ? 'cancelled_by_user' : 'browser_still_generating');
        }
      }

      if (targetSlot === 'solo') {
        const latestPlanResp = await mcpJsonForSlot('solo', 'POST', '/bridge/task_plan', {
          action: 'get',
          conversation_id: getConversationId(),
          tab_id: TAB_ID,
        }).catch(() => null);
        if (
          latestPlanResp &&
          latestPlanResp.plan &&
          ['stopped', 'completed', 'paused'].includes(latestPlanResp.plan.status)
        ) {
          await completeTask(taskId, 'cancelled', { error: `plan_${latestPlanResp.plan.status}` }, targetSlot);
          setPillStatus('续跑已取消', '#71717a');
          return;
        }
      }

      // 3) 核心防吞字检查：读取 Gemini 输入框当前手敲草稿！
      const draftText = getComposerDraftText();
      if (draftText.trim().length > 0) {
        // 输入框非空：严禁清空或覆盖用户手敲草稿，转入礼貌避让锁挂起卡片！
        removeContinueChip();
        deferWakeupForDraft(task, targetSlot);
        return;
      }

      // 3.5) 跨设备远程会话自动刷新同步（人在外面用手机聊同一个会话时防旧 DOM 分叉）：
      // 若当前为主从工单唤醒、输入框无草稿、URL 已绑定具体会话，但本页聊天记录中尚无该工单 tag，
      // 说明派单轮次发生在手机/其他设备上，本机标签页 DOM 落后于云端最新历史 -> 暂存任务并自动刷新一次拉齐对话树！
      const currentCid = getConversationId();
      if (
        isHarnessTask &&
        !opts.afterRemoteReload &&
        meta.tag &&
        currentCid &&
        !pageConversationContainsTag(meta.tag)
      ) {
        try {
          sessionStorage.setItem(
            SESSION_KEY_REMOTE_SYNC_WAKEUP,
            JSON.stringify({
              task,
              targetSlot,
              cid: currentCid,
              savedAt: Date.now(),
            })
          );
          setPillStatus(`🔄 同步远端会话 ${meta.tag}...`, '#3b82f6');
          showToast(
            `🔄 检测到远端设备在当前会话派发了 ${meta.tag}，正在自动刷新同步最新对话记录后再填入汇报...`,
            'info',
            3000
          );
          await sleep(250);
          location.reload();
          return;
        } catch {
          // 若浏览器禁用 sessionStorage，则退回直接在当前页继续填入发送
        }
      }

      // 4) 发送前强校验当前 URL 会话 ID，防止冷却期或跳转后误贴到错误对话
      const expectedSendCid = String(
        task.target_conversation_id || (meta && meta.conversation_id) || ''
      ).trim();
      const actualSendCid = getConversationId();
      if (expectedSendCid && actualSendCid !== expectedSendCid) {
        await completeTask(
          taskId,
          'failed',
          {
            error: 'conversation_id_mismatch',
            expected_cid: expectedSendCid,
            actual_cid: actualSendCid || '',
          },
          targetSlot
        );
        setPillStatus('会话已切换，已阻止误发', '#ef4444');
        showToast(
          `已阻止自动发送 ${turnLabel}：当前会话 (${(actualSendCid || '未知').slice(0, 8)}) 与目标会话 (${expectedSendCid.slice(0, 8)}) 不一致。`,
          'warn',
          5000
        );
        return;
      }

      // 5) 输入框为空且会话校验通过：顺滑填入唤醒消息、点击发送并结单
      rememberHandledTaskId(taskId);
      setPillStatus(`自动填入唤醒 ${turnLabel}...`, '#10b981');
      await insertPromptText(task.prompt);
      await clickSendOnce();

      await completeTask(
        taskId,
        'completed',
        { result: { turn_index: task.turn_index, sent_chars: (task.prompt || '').length } },
        targetSlot
      );
      setPillStatus(`已唤醒 ${turnLabel}`, '#10b981');
    } finally {
      removeContinueChip();
    }
  }

  // -------------------------------------------------------------------------
  // 心跳同步 & 槽位秒切 & L1 应急催审 & 轮询 & URL 变更监听
  // -------------------------------------------------------------------------
  let lastReportedCid = null;
  let lastReportedGen = null;
  let lastSyncedCid = null;
  let lastObservedCidForMemory = getConversationId();
  let pendingFirstTurnSlotToRemember = null;
  let lastErrorMsg = '';
  let bridgeConnected = false;
  let activeHarness = null;
  let currentPolicy = null;
  let currentRulesStatus = null;
  let currentWorkspace = null;
  let currentTaskPlan = null;
  let activeApprovals = [];
  let activeIgnoreSuggestions = [];
  let refreshOpenModalIgnoredFn = null;
  let refreshOpenModalHarnessFn = null;

  const PROFILE_SHORT = {
    ask: '询问',
    deny: '已禁',
    readonly: '只读',
    media_only: '媒体',
    workspace: '工作区',
    full: '完全',
    custom: '自定',
  };

  const PROFILE_PRESETS = [
    { id: 'ask', label: '按需询问', caps: [] },
    { id: 'readonly', label: '仅只读', caps: ['read'] },
    { id: 'media_only', label: '仅媒体桥接', caps: ['read', 'bridge_read', 'bridge_save'] },
    { id: 'workspace', label: '工作区读写', caps: ['read', 'write', 'bridge_read', 'bridge_save'] },
    { id: 'full', label: '完全工作台', caps: ['read', 'write', 'exec', 'bridge_read', 'bridge_save'] },
    { id: 'deny', label: '全部禁止', caps: [] },
  ];

  const CAP_OPTIONS = [
    { id: 'read', label: '读取文件/图片/目录与推送下载' },
    { id: 'write', label: '写入/编辑工作区与任务计划' },
    { id: 'exec', label: '执行命令 (PS/Python/Bash)' },
    { id: 'bridge_read', label: '桥接上传本机媒体' },
    { id: 'bridge_save', label: '桥接保存网页生成媒体' },
  ];

  function resetSlotRuntimeState() {
    bridgeConnected = false;
    lastErrorMsg = '';
    currentRulesStatus = null;
    currentWorkspace = null;
    if (activeSlot !== 'harness') {
      activeHarness = null;
    }
    if (activeSlot !== 'solo') {
      currentPolicy = null;
      currentTaskPlan = null;
      activeApprovals = [];
      activeIgnoreSuggestions = [];
      syncApprovalCards();
    }
  }

  async function switchSlot(nextSlot, { manual = true, silentToast = false } = {}) {
    const target = normalizeSlot(nextSlot);
    const changed = target !== activeSlot;
    activeSlot = target;
    GM_setValue(KEY_ACTIVE_SLOT, target);

    const cid = getConversationId();
    if (manual && isSlotMemoryEnabled()) {
      if (cid) {
        rememberConversationSlot(cid, target);
        pendingFirstTurnSlotToRemember = null;
      } else {
        // 首轮尚未生成 /app/<cid>，待异步捕获到新会话 ID 后自动记入映射表
        pendingFirstTurnSlotToRemember = target;
      }
    }

    if (changed) {
      resetSlotRuntimeState();
      updatePill();
      if (!silentToast) {
        showToast(
          `已切换至 ${SLOT_META[target].panelTitle}${manual && cid && isSlotMemoryEnabled() ? '（已记住当前对话偏好）' : ''}`,
          target === 'harness' ? 'warn' : 'info',
          2400
        );
      }
    }
    await syncSession(true);
    await pollTasksOnce();
  }

  function toggleSlotQuick() {
    const next = activeSlot === 'solo' ? 'harness' : 'solo';
    return switchSlot(next, { manual: true });
  }

  async function triggerNudgeAudit(note = '') {
    if (activeSlot !== 'harness') {
      await switchSlot('harness', { manual: true, silentToast: true });
    }
    if (!getToken()) {
      showToast('请先配置 🎯 主从台 (:15673) 的本地 Token 后再催审。', 'warn');
      openConfigModal();
      return null;
    }
    const payload = {
      tab_id: TAB_ID,
      conversation_id: getConversationIdFromUrl() || lastSyncedCid || '',
      url: location.href,
    };
    const nudgeTargetTag =
      (activeHarness && (activeHarness.awaiting_approval_tag || activeHarness.tag)) ||
      (activeHarness && Array.isArray(activeHarness.active_tags) && activeHarness.active_tags[0]) ||
      '';
    if (nudgeTargetTag) {
      payload.tag = nudgeTargetTag;
    }
    if (note && String(note).trim()) {
      payload.note = String(note).trim();
    }
    try {
      setPillStatus('发送催审请求...', '#f59e0b');
      const resp = await mcpJsonForSlot('harness', 'POST', '/bridge/nudge_audit', payload);
      if (resp && Object.prototype.hasOwnProperty.call(resp, 'active_harness')) {
        activeHarness = resp.active_harness || null;
      }
      const tagLabel = (activeHarness && activeHarness.tag) || (resp && resp.task && resp.task.harness_meta && resp.task.harness_meta.tag) || '';
      setPillStatus('已入队催审唤醒', '#10b981');
      showToast(
        `🔔 已唤醒主控审计${tagLabel ? ` (${tagLabel})` : ''}！即将填入输入框（若您正输入草稿将自动避让）。`,
        'success',
        3800
      );
      setTimeout(() => pollTasksOnce(), 150);
      return resp;
    } catch (err) {
      const msg = String(err && err.message ? err.message : err);
      setPillStatus('催审失败: ' + msg.slice(0, 18), '#ef4444');
      showToast('🔔 唤醒主控审计失败: ' + msg, 'error', 4200);
      throw err;
    }
  }

  function handleBridgeMeta(resp) {
    if (!resp || typeof resp !== 'object') return;
    if (Object.prototype.hasOwnProperty.call(resp, 'rules_status')) {
      currentRulesStatus = resp.rules_status || null;
    }
    if (Object.prototype.hasOwnProperty.call(resp, 'workspace_binding')) {
      currentWorkspace = resp.workspace_binding || null;
    } else if (Object.prototype.hasOwnProperty.call(resp, 'workspace')) {
      currentWorkspace = resp.workspace || null;
    }
    if (activeSlot === 'harness') {
      if (Object.prototype.hasOwnProperty.call(resp, 'active_harness')) {
        activeHarness = resp.active_harness || null;
      }
      if (typeof refreshOpenModalHarnessFn === 'function') {
        refreshOpenModalHarnessFn();
      }
      return;
    }

    if (Object.prototype.hasOwnProperty.call(resp, 'effective_policy')) {
      currentPolicy = resp.effective_policy || null;
    }
    if (Object.prototype.hasOwnProperty.call(resp, 'task_plan')) {
      currentTaskPlan = resp.task_plan || null;
      if (currentTaskPlan && currentTaskPlan.status === 'stopped') {
        activeContinueCancelled = true;
      }
    }
    if (Array.isArray(resp.pending_approvals)) {
      activeApprovals = resp.pending_approvals;
    }
    if (Array.isArray(resp.pending_ignore_suggestions)) {
      activeIgnoreSuggestions = resp.pending_ignore_suggestions;
    }
    syncApprovalCards();
  }

  async function syncSession(force = false) {
    const slotAtCall = activeSlot;
    const token = getSlotToken(slotAtCall);
    if (!token) {
      if (slotAtCall === activeSlot) {
        bridgeConnected = false;
        if (slotAtCall === 'solo') {
          currentPolicy = null;
          activeApprovals = [];
          activeIgnoreSuggestions = [];
          syncApprovalCards();
        } else {
          activeHarness = null;
        }
        updatePill();
      }
      return;
    }

    const cid = getConversationId();
    if (cid) {
      lastSyncedCid = cid;
      if (pendingFirstTurnSlotToRemember && isSlotMemoryEnabled()) {
        rememberConversationSlot(cid, pendingFirstTurnSlotToRemember);
        pendingFirstTurnSlotToRemember = null;
      }
    }
    const gen = isGenerating();
    if (!force && cid === lastReportedCid && gen === lastReportedGen) {
      // 保持周期性心跳上报
    }
    lastReportedCid = cid;
    lastReportedGen = gen;

    const payload = {
      tab_id: TAB_ID,
      conversation_id: cid,
      url: location.href,
      title: document.title,
      is_generating: gen,
      focused: document.hasFocus(),
    };

    try {
      let resp;
      if (slotAtCall === 'harness') {
        try {
          resp = await mcpJsonForSlot('harness', 'POST', '/bridge/session', payload);
        } catch (err) {
          if (err && err.status === 404) {
            resp = await mcpJsonForSlot('harness', 'POST', '/bridge/heartbeat', payload);
          } else {
            throw err;
          }
        }
      } else {
        resp = await mcpJsonForSlot('solo', 'POST', '/bridge/heartbeat', payload);
      }
      if (slotAtCall !== activeSlot) return;
      bridgeConnected = true;
      lastErrorMsg = '';
      handleBridgeMeta(resp);
    } catch (err) {
      if (slotAtCall !== activeSlot) return;
      bridgeConnected = false;
      lastErrorMsg = String(err && err.message ? err.message : err);
    }
    updatePill();
  }

  // 兼容旧内部函数名
  const sendHeartbeat = syncSession;

  function normalizeActionsFromPoll(resp) {
    if (!resp || typeof resp !== 'object') return [];
    if (Array.isArray(resp.actions) && resp.actions.length > 0) {
      return resp.actions;
    }
    if (Array.isArray(resp.tasks) && resp.tasks.length > 0) {
      return resp.tasks.map((t) => ({
        action: t.kind || t.type || 'continue_turn',
        task: t,
      }));
    }
    return [];
  }

  async function pollTasksOnce() {
    const slotAtPoll = activeSlot;
    if (!getSlotToken(slotAtPoll)) return;
    const cid = getConversationId();
    if (cid) lastSyncedCid = cid;

    let resp;
    try {
      const qs = `tab_id=${encodeURIComponent(TAB_ID)}` + (cid ? `&conversation_id=${encodeURIComponent(cid)}` : '');
      resp = await mcpJsonForSlot(slotAtPoll, 'GET', `/bridge/tasks?${qs}`);
      if (slotAtPoll !== activeSlot) return;
      bridgeConnected = true;
      lastErrorMsg = '';
      handleBridgeMeta(resp);
      updatePill();
    } catch (err) {
      if (slotAtPoll !== activeSlot) return;
      bridgeConnected = false;
      lastErrorMsg = String(err && err.message ? err.message : err);
      updatePill();
      return;
    }

    if (taskRunning) return;
    const actions = normalizeActionsFromPoll(resp);
    if (actions.length === 0) return;

    const act = actions[0];
    if (act.action === 'open_conversation' && act.url) {
      setPillStatus(`打开会话 ${(act.conversation_id || '').slice(0, 8)}...`, '#3b82f6');
      try {
        GM_openInTab(act.url, { active: true, insert: true });
      } catch {
        location.href = act.url;
      }
      return;
    }

    const task = act.task;
    if (!task) return;
    const taskId = String(task.task_id || task.id || '');
    if (taskId && (handledWakeupTaskIds.has(taskId) || (pendingDraftWakeup && pendingDraftWakeup.taskId === taskId))) {
      return;
    }

    taskRunning = true;
    try {
      const kind = act.action || task.kind || task.type;
      if (kind === 'upload_media' || kind === 'upload_and_send') {
        await runUploadMediaTask(task, slotAtPoll);
      } else if (kind === 'save_media' || kind === 'download_latest_media') {
        await runSaveMediaTask(task, slotAtPoll);
      } else if (kind === 'continue_turn' || kind === 'worker_wake') {
        await runContinueTurnTask(task, slotAtPoll);
      }
    } catch (err) {
      const msg = String(err && err.message ? err.message : err);
      setPillStatus('任务失败: ' + msg.slice(0, 20), '#ef4444');
      try {
        await completeTask(taskId, 'failed', { error: msg }, slotAtPoll);
      } catch {}
    } finally {
      taskRunning = false;
      setTimeout(updatePill, 2500);
    }
  }

  function watchNavigation() {
    const win = typeof unsafeWindow !== 'undefined' ? unsafeWindow : window;
    const notify = () => {
      const cid = getConversationId();
      const gen = isGenerating();

      // 按会话记忆槽位：检测到对话切换时，自动切回该会话上次绑定的槽位并立即 syncSession！
      if (cid && cid !== lastObservedCidForMemory) {
        const prevCid = lastObservedCidForMemory;
        lastObservedCidForMemory = cid;
        if (pendingFirstTurnSlotToRemember && !prevCid && isSlotMemoryEnabled()) {
          rememberConversationSlot(cid, pendingFirstTurnSlotToRemember);
          pendingFirstTurnSlotToRemember = null;
        } else if (isSlotMemoryEnabled()) {
          const remembered = getRememberedSlotForConversation(cid);
          if (remembered && remembered !== activeSlot) {
            showToast(
              `🔄 已跟随对话记忆自动切换至 ${SLOT_META[remembered].panelTitle}`,
              remembered === 'harness' ? 'warn' : 'info',
              2400
            );
            switchSlot(remembered, { manual: false, silentToast: true });
            return;
          }
        }
      } else if (!cid && lastObservedCidForMemory) {
        lastObservedCidForMemory = null;
      }

      if (cid !== lastReportedCid || gen !== lastReportedGen) {
        syncSession(true);
      }
    };
    const wrapHistory = (fnName) => {
      const orig = win.history[fnName];
      if (typeof orig !== 'function') return;
      win.history[fnName] = function (...args) {
        const ret = orig.apply(this, args);
        setTimeout(notify, 50);
        return ret;
      };
    };
    wrapHistory('pushState');
    wrapHistory('replaceState');
    window.addEventListener('popstate', () => setTimeout(notify, 50));
    setInterval(notify, 400);
  }

  // -------------------------------------------------------------------------
  // 状态浮标胶囊（支持一键秒切槽位 + 主从实时工单徽章 + L1 催审快捷按钮）
  // -------------------------------------------------------------------------
  let pillEl = null;
  let slotBadgeEl = null;
  let statusAreaEl = null;
  let dotEl = null;
  let labelEl = null;
  let pillNudgeBtnEl = null;
  let customStatusText = '';
  let customStatusColor = '';

  function setPillStatus(text, color) {
    customStatusText = text || '';
    customStatusColor = color || '';
    updatePill();
    if (text) {
      setTimeout(() => {
        if (customStatusText === text) {
          customStatusText = '';
          customStatusColor = '';
          updatePill();
        }
      }, 6000);
    }
  }

  function formatActiveHarnessBadge(ah) {
    if (!ah || typeof ah !== 'object') return '';
    const st = String(ah.status || '').toLowerCase();
    if (ah.awaiting_approval_tag || st === 'awaiting_approval') {
      const urgentTag = ah.awaiting_approval_tag || ah.tag;
      return urgentTag ? `🎯 ${urgentTag} 待拍板` : '🎯 待拍板';
    }
    const totalInBatch = Number(ah.total_in_batch) || 0;
    const completedInBatch = Number(ah.completed_in_batch) || 0;
    const activeCount = Number(ah.active_count) || 0;
    if (totalInBatch > 1) {
      const batchLabel = ah.batch_id || '并行';
      return `🎯 ${batchLabel} (${completedInBatch}/${totalInBatch} 完成${activeCount ? ` · ${activeCount}运行中` : ''})`;
    }
    if (activeCount > 1) {
      return `🎯 并行 ${activeCount} 单运行中`;
    }
    if (!ah.tag) return '';
    const r = ah.round || 1;
    if (st === 'running' || st === 'queued') {
      return `🎯 ${ah.tag} · R${r}`;
    }
    if (st) {
      return `🎯 ${ah.tag} · R${r} (${st})`;
    }
    return `🎯 ${ah.tag} · R${r}`;
  }

  function updatePill() {
    if (!pillEl || !slotBadgeEl || !dotEl || !labelEl || !pillNudgeBtnEl) return;
    const meta = SLOT_META[activeSlot];
    const token = getToken();
    const cid = getConversationId();

    // 更新左侧槽位一键秒切徽章样式
    slotBadgeEl.textContent = meta.shortBadge;
    slotBadgeEl.style.background = meta.accentBg;
    slotBadgeEl.style.borderColor = meta.accentBorder;
    slotBadgeEl.style.color = activeSlot === 'harness' ? '#fde68a' : '#bfdbfe';

    // 更新右侧 L1 应急催审快捷按钮显隐
    if (activeSlot === 'harness') {
      pillNudgeBtnEl.style.display = 'inline-flex';
      const hasRunningTag = Boolean(
        activeHarness &&
        (activeHarness.tag ||
          activeHarness.batch_id ||
          Number(activeHarness.active_count) > 0 ||
          activeHarness.awaiting_approval_tag)
      );
      pillNudgeBtnEl.style.borderColor = hasRunningTag ? 'rgba(251, 191, 36, 0.65)' : 'rgba(255, 255, 255, 0.18)';
      pillNudgeBtnEl.style.color = hasRunningTag ? '#fde68a' : '#d4d4d8';
    } else {
      pillNudgeBtnEl.style.display = 'none';
    }

    if (!token) {
      dotEl.style.background = '#f59e0b';
      pillEl.style.borderColor = 'rgba(245, 158, 11, 0.5)';
      labelEl.textContent = '未设Token(点此配置)';
      return;
    }

    if (pendingDraftWakeup) {
      dotEl.style.background = '#f59e0b';
      pillEl.style.borderColor = '#f59e0b';
      labelEl.textContent = '📦 草稿避让挂起中';
      return;
    }

    if (activeSlot === 'solo' && activeApprovals.length > 0) {
      dotEl.style.background = '#f59e0b';
      pillEl.style.borderColor = '#f59e0b';
      labelEl.textContent = `⚠ 待审批: ${activeApprovals[0].tool_name}`;
      return;
    }

    pillEl.style.borderColor = activeSlot === 'harness'
      ? 'rgba(245, 158, 11, 0.34)'
      : 'rgba(59, 130, 246, 0.32)';

    if (customStatusText) {
      dotEl.style.background = customStatusColor || meta.accent;
      labelEl.textContent = customStatusText;
      return;
    }

    if (!bridgeConnected) {
      dotEl.style.background = '#ef4444';
      labelEl.textContent = lastErrorMsg ? '○ 离线(点此排查)' : '○ 连接中...';
      return;
    }

    if (activeSlot === 'harness') {
      const harnessBadge = formatActiveHarnessBadge(activeHarness);
      if (harnessBadge) {
        const st = String((activeHarness && activeHarness.status) || '').toLowerCase();
        const isUrgent = st === 'awaiting_approval' || Boolean(activeHarness && activeHarness.awaiting_approval_tag);
        dotEl.style.background = isUrgent ? '#f59e0b' : '#10b981';
        if (isUrgent) {
          pillEl.style.borderColor = '#f59e0b';
        }
        labelEl.textContent = harnessBadge;
      } else {
        dotEl.style.background = '#10b981';
        const baseText = cid ? `● ${cid.slice(0, 8)} · 待命` : '● 首轮待ID';
        const wsLabel =
          currentWorkspace && currentWorkspace.is_custom && currentWorkspace.label
            ? String(currentWorkspace.label).slice(0, 12)
            : '';
        labelEl.textContent = wsLabel ? `${baseText} · 📁${wsLabel}` : baseText;
      }
      return;
    }

    // solo 单兵工作台显示逻辑
    const prof = (currentPolicy && currentPolicy.profile) || '';
    const shortTier = PROFILE_SHORT[prof] || '';
    dotEl.style.background = prof === 'deny' ? '#ef4444' : (prof === 'ask' ? '#f59e0b' : '#10b981');
    const baseText = cid ? `● ${cid.slice(0, 8)}` : '● 首轮待ID';
    const wsLabel =
      currentWorkspace && currentWorkspace.is_custom && currentWorkspace.label
        ? String(currentWorkspace.label).slice(0, 12)
        : '';
    const parts = [baseText];
    if (shortTier) parts.push(shortTier);
    if (wsLabel) parts.push(`📁${wsLabel}`);
    if (currentTaskPlan && currentTaskPlan.status === 'active') {
      parts.push(`📋${currentTaskPlan.progress || ''}`);
    }
    labelEl.textContent = parts.join(' · ');
  }

  function ensurePill() {
    if (pillEl || !document.body) return;
    pillEl = document.createElement('div');
    pillEl.id = 'pc-mcp-dual-pill';
    Object.assign(pillEl.style, {
      position: 'fixed',
      bottom: '10px',
      right: '16px',
      zIndex: '99999',
      display: 'inline-flex',
      alignItems: 'center',
      gap: '6px',
      padding: '4px 6px',
      borderRadius: '999px',
      background: 'rgba(24, 24, 27, 0.90)',
      color: '#e4e4e7',
      border: '1px solid rgba(255,255,255,0.16)',
      fontSize: '12px',
      fontFamily: 'system-ui, -apple-system, sans-serif',
      boxShadow: '0 3px 14px rgba(0,0,0,0.42)',
      userSelect: 'none',
      backdropFilter: 'blur(6px)',
    });

    slotBadgeEl = document.createElement('button');
    slotBadgeEl.type = 'button';
    slotBadgeEl.title = '点击一键秒切槽位：🛠 Gemini-Windows-Mcp 单兵台(:15672) ↔ 🎯 Web2Pc-Harness 主从台(:15673)';
    Object.assign(slotBadgeEl.style, {
      padding: '2px 8px',
      borderRadius: '999px',
      border: '1px solid rgba(96, 165, 250, 0.55)',
      background: 'rgba(37, 99, 235, 0.22)',
      color: '#bfdbfe',
      fontSize: '11.5px',
      fontWeight: '700',
      cursor: 'pointer',
      lineHeight: '1.4',
    });
    slotBadgeEl.addEventListener('click', (e) => {
      e.stopPropagation();
      toggleSlotQuick();
    });

    statusAreaEl = document.createElement('div');
    statusAreaEl.title = '点击打开 Gemini Local MCP Bridge 双独立后端连接与权限设置面板';
    Object.assign(statusAreaEl.style, {
      display: 'inline-flex',
      alignItems: 'center',
      gap: '6px',
      padding: '1px 5px',
      cursor: 'pointer',
    });
    statusAreaEl.addEventListener('click', openConfigModal);

    dotEl = document.createElement('span');
    Object.assign(dotEl.style, {
      width: '8px',
      height: '8px',
      borderRadius: '50%',
      display: 'inline-block',
      background: '#9ca3af',
      flexShrink: '0',
    });

    labelEl = document.createElement('span');
    labelEl.textContent = 'MCP';

    statusAreaEl.appendChild(dotEl);
    statusAreaEl.appendChild(labelEl);

    pillNudgeBtnEl = document.createElement('button');
    pillNudgeBtnEl.type = 'button';
    pillNudgeBtnEl.textContent = '🔔 催审';
    pillNudgeBtnEl.title = 'L1 应急：通知主控本地修改已完工，立即触发客观增量 Diff 审计 (POST /bridge/nudge_audit)';
    Object.assign(pillNudgeBtnEl.style, {
      display: 'none',
      alignItems: 'center',
      padding: '2px 8px',
      borderRadius: '999px',
      border: '1px solid rgba(251, 191, 36, 0.55)',
      background: 'rgba(217, 119, 6, 0.20)',
      color: '#fde68a',
      fontSize: '11px',
      fontWeight: '600',
      cursor: 'pointer',
      lineHeight: '1.4',
    });
    pillNudgeBtnEl.addEventListener('click', async (e) => {
      e.stopPropagation();
      pillNudgeBtnEl.disabled = true;
      try {
        await triggerNudgeAudit();
      } catch {} finally {
        pillNudgeBtnEl.disabled = false;
      }
    });

    pillEl.appendChild(slotBadgeEl);
    pillEl.appendChild(statusAreaEl);
    pillEl.appendChild(pillNudgeBtnEl);
    document.body.appendChild(pillEl);
    updatePill();
  }

  // -------------------------------------------------------------------------
  // 本地桥接审批弹窗（Solo 单兵模式：Shadow DOM 隔离，100% 保留原有能力）
  // -------------------------------------------------------------------------
  let approvalHost = null;
  let approvalRoot = null;
  let approvalSig = '';
  let approvalTickTimer = null;
  const approvalDeadlines = new Map();

  async function submitApprovalDecision(approvalId, payload) {
    try {
      await mcpJsonForSlot('solo', 'POST', '/bridge/permissions/decision', {
        approval_id: approvalId,
        conversation_id: getConversationId(),
        tab_id: TAB_ID,
        ...payload,
      });
    } catch (err) {
      setPillStatus('审批提交失败: ' + String(err && err.message ? err.message : err).slice(0, 24), '#ef4444');
    }
    activeApprovals = activeApprovals.filter((a) => a.approval_id !== approvalId);
    syncApprovalCards();
    await syncSession(true);
  }

  async function submitIgnoreDecision(suggestionId, decision, dirs) {
    try {
      const snap = await mcpJsonForSlot('solo', 'POST', '/bridge/ignored_dirs/decision', {
        suggestion_id: suggestionId,
        decision,
        dirs,
      });
      if (decision === 'approve') {
        setPillStatus('已永久写入忽略目录', '#06b6d4');
      }
      if (typeof refreshOpenModalIgnoredFn === 'function' && snap) {
        refreshOpenModalIgnoredFn(snap);
      }
    } catch (err) {
      setPillStatus('保存忽略目录失败: ' + String(err && err.message ? err.message : err).slice(0, 24), '#ef4444');
    }
    activeIgnoreSuggestions = activeIgnoreSuggestions.filter((s) => s.suggestion_id !== suggestionId);
    syncApprovalCards();
    await syncSession(true);
  }

  function syncApprovalCards() {
    if (activeSlot !== 'solo') {
      if (approvalHost) {
        approvalHost.remove();
        approvalHost = null;
        approvalRoot = null;
      }
      approvalSig = '';
      if (approvalTickTimer) {
        clearInterval(approvalTickTimer);
        approvalTickTimer = null;
      }
      approvalDeadlines.clear();
      return;
    }

    const readySuggestions = !isGenerating() ? (activeIgnoreSuggestions || []) : [];
    const hasApprovals = activeApprovals && activeApprovals.length > 0;
    const hasSuggestions = readySuggestions.length > 0;

    if (!hasApprovals && !hasSuggestions) {
      if (approvalHost) {
        approvalHost.remove();
        approvalHost = null;
        approvalRoot = null;
      }
      approvalSig = '';
      if (approvalTickTimer) {
        clearInterval(approvalTickTimer);
        approvalTickTimer = null;
      }
      approvalDeadlines.clear();
      return;
    }

    const sig =
      (activeApprovals || []).map((a) => a.approval_id).join(',') +
      '|' +
      readySuggestions.map((s) => s.suggestion_id).join(',');
    if (sig === approvalSig && approvalHost && approvalHost.isConnected) {
      return;
    }
    approvalSig = sig;

    if (!approvalHost || !approvalHost.isConnected) {
      approvalHost = document.createElement('div');
      approvalHost.id = 'pc-work-mcp-approval-host';
      Object.assign(approvalHost.style, {
        position: 'fixed',
        bottom: '50px',
        right: '16px',
        zIndex: '100001',
        maxWidth: '410px',
      });
      approvalRoot = typeof approvalHost.attachShadow === 'function'
        ? approvalHost.attachShadow({ mode: 'closed' })
        : approvalHost;
      (document.body || document.documentElement).appendChild(approvalHost);
    }

    while (approvalRoot.firstChild) approvalRoot.removeChild(approvalRoot.firstChild);

    const wrap = document.createElement('div');
    Object.assign(wrap.style, {
      display: 'flex',
      flexDirection: 'column',
      gap: '10px',
      fontFamily: 'system-ui, -apple-system, sans-serif',
    });

    const countdownLabels = [];

    for (const apr of activeApprovals) {
      if (!approvalDeadlines.has(apr.approval_id)) {
        approvalDeadlines.set(apr.approval_id, Date.now() + (apr.remaining_sec || apr.timeout_sec || 45) * 1000);
      }

      const card = document.createElement('div');
      Object.assign(card.style, {
        background: '#18181b',
        color: '#f4f4f5',
        border: '1px solid #f59e0b',
        borderRadius: '12px',
        padding: '14px',
        boxShadow: '0 10px 30px rgba(0,0,0,0.55)',
        fontSize: '12px',
        lineHeight: '1.5',
      });

      const hdr = document.createElement('div');
      Object.assign(hdr.style, {
        display: 'flex',
        justifyContent: 'space-between',
        alignItems: 'center',
        marginBottom: '8px',
        fontWeight: '600',
        fontSize: '13px',
        color: '#fbbf24',
      });
      const hdrTitle = document.createElement('span');
      hdrTitle.textContent = apr.ambiguous ? '⚠ 多窗口来源歧义 · 本地审批' : '🔐 本窗口权限请求 · 本地桥审批';
      const hdrTimer = document.createElement('span');
      hdrTimer.style.fontSize = '12px';
      hdrTimer.style.color = '#fca5a5';
      const initRem = Math.max(0, Math.ceil((approvalDeadlines.get(apr.approval_id) - Date.now()) / 1000));
      hdrTimer.textContent = `${initRem}s`;
      countdownLabels.push({ id: apr.approval_id, el: hdrTimer });
      hdr.appendChild(hdrTitle);
      hdr.appendChild(hdrTimer);

      const meta = document.createElement('div');
      Object.assign(meta.style, {
        background: '#27272a',
        borderRadius: '8px',
        padding: '8px 10px',
        marginBottom: '10px',
        wordBreak: 'break-all',
      });
      const addMetaLine = (k, v, color = '#e4e4e7') => {
        const row = document.createElement('div');
        const ks = document.createElement('span');
        ks.textContent = k + ': ';
        ks.style.color = '#a1a1aa';
        const vs = document.createElement('span');
        vs.textContent = v;
        vs.style.color = color;
        row.appendChild(ks);
        row.appendChild(vs);
        meta.appendChild(row);
      };
      if (apr.ambiguous) {
        const cands = (apr.candidates || []).map((c) => `${c.title || '(无标题)'} [${(c.conversation_id || c.tab_id || '').slice(0, 8)}]`).join(' / ');
        addMetaLine('冲突窗口', cands || '多个活跃标签页', '#fcd34d');
      } else {
        addMetaLine('会话链接', apr.url || (apr.conversation_id ? `/app/${apr.conversation_id}` : '(首轮新对话待分配ID)'), '#93c5fd');
        if (apr.title) addMetaLine('窗口标题', apr.title);
      }
      addMetaLine('请求工具', apr.tool_name, '#ffffff');
      addMetaLine('所需权限', apr.capability_label || apr.capability, '#fde68a');
      if (apr.target_summary) addMetaLine('操作摘要', apr.target_summary, '#d4d4d8');

      let chkPersist = null;
      if (!apr.ambiguous) {
        const scopeRow = document.createElement('label');
        Object.assign(scopeRow.style, {
          display: 'flex',
          alignItems: 'center',
          gap: '6px',
          marginBottom: '10px',
          cursor: 'pointer',
          color: '#d4d4d8',
        });
        chkPersist = document.createElement('input');
        chkPersist.type = 'checkbox';
        chkPersist.checked = true;
        const scopeText = document.createElement('span');
        scopeText.textContent = '永久记住此会话链接的授权（不勾选则仅本次打开有效）';
        scopeRow.appendChild(chkPersist);
        scopeRow.appendChild(scopeText);
        card.appendChild(hdr);
        card.appendChild(meta);
        card.appendChild(scopeRow);
      } else {
        card.appendChild(hdr);
        card.appendChild(meta);
      }

      const btnGrid = document.createElement('div');
      Object.assign(btnGrid.style, { display: 'flex', flexWrap: 'wrap', gap: '6px' });

      const allBtns = [];
      const mkBtn = (text, bg, onClick) => {
        const b = document.createElement('button');
        b.textContent = text;
        Object.assign(b.style, {
          padding: '6px 10px',
          borderRadius: '6px',
          border: 'none',
          background: bg,
          color: '#ffffff',
          fontSize: '12px',
          cursor: 'pointer',
        });
        b.addEventListener('click', async () => {
          allBtns.forEach((x) => { x.disabled = true; x.style.opacity = '0.55'; });
          await onClick();
        });
        allBtns.push(b);
        btnGrid.appendChild(b);
      };

      const chosenScope = () => (chkPersist && !chkPersist.checked ? 'session' : 'persistent');

      mkBtn('仅允许本次', '#3f3f46', () => submitApprovalDecision(apr.approval_id, { decision: 'allow_once' }));
      if (!apr.ambiguous) {
        mkBtn(`增开「${apr.capability_label}」`, '#2563eb', () => submitApprovalDecision(apr.approval_id, {
          decision: 'allow_capability',
          capability: apr.capability,
          scope: chosenScope(),
        }));
        if (apr.capability !== 'exec') {
          mkBtn('设为工作区读写', '#059669', () => submitApprovalDecision(apr.approval_id, {
            decision: 'allow_profile',
            profile: 'workspace',
            scope: chosenScope(),
          }));
        }
        mkBtn('设为完全权限', '#7c3aed', () => submitApprovalDecision(apr.approval_id, {
          decision: 'allow_profile',
          profile: 'full',
          scope: chosenScope(),
        }));
      }
      mkBtn('拒绝', '#dc2626', () => submitApprovalDecision(apr.approval_id, { decision: 'deny' }));

      card.appendChild(btnGrid);
      wrap.appendChild(card);
    }

    for (const sug of readySuggestions) {
      const card = document.createElement('div');
      Object.assign(card.style, {
        background: '#18181b',
        color: '#f4f4f5',
        border: '1px solid #06b6d4',
        borderRadius: '12px',
        padding: '14px',
        boxShadow: '0 10px 30px rgba(0,0,0,0.55)',
        fontSize: '12px',
        lineHeight: '1.5',
      });

      const hdr = document.createElement('div');
      Object.assign(hdr.style, {
        fontWeight: '600',
        fontSize: '13px',
        color: '#22d3ee',
        marginBottom: '6px',
      });
      hdr.textContent = '🧹 工作区目录屏蔽建议 · 保存后永久写入 config.json';
      card.appendChild(hdr);

      if (sug.workspace_dir || sug.reason) {
        const sub = document.createElement('div');
        Object.assign(sub.style, {
          background: '#27272a',
          borderRadius: '8px',
          padding: '7px 9px',
          marginBottom: '8px',
          color: '#d4d4d8',
          fontSize: '11px',
          wordBreak: 'break-all',
          whiteSpace: 'pre-line',
        });
        const parts = [];
        if (sug.workspace_dir) parts.push(`工作区: ${sug.workspace_dir}`);
        if (sug.reason) parts.push(`原因: ${sug.reason}`);
        sub.textContent = parts.join('\n');
        card.appendChild(sub);
      }

      const dirChecks = [];
      const dirList = document.createElement('div');
      Object.assign(dirList.style, {
        display: 'flex',
        flexDirection: 'column',
        gap: '5px',
        marginBottom: '10px',
        maxHeight: '140px',
        overflowY: 'auto',
      });
      for (const d of (sug.dirs || [])) {
        const lbl = document.createElement('label');
        Object.assign(lbl.style, {
          display: 'flex',
          alignItems: 'center',
          gap: '6px',
          cursor: 'pointer',
          background: '#111214',
          padding: '5px 8px',
          borderRadius: '6px',
        });
        const chk = document.createElement('input');
        chk.type = 'checkbox';
        chk.checked = true;
        const txt = document.createElement('span');
        txt.textContent = d;
        txt.style.color = '#67e8f9';
        txt.style.fontFamily = 'monospace';
        lbl.appendChild(chk);
        lbl.appendChild(txt);
        dirList.appendChild(lbl);
        dirChecks.push({ dir: d, chk });
      }
      card.appendChild(dirList);

      const btnRow = document.createElement('div');
      Object.assign(btnRow.style, { display: 'flex', gap: '6px', flexWrap: 'wrap' });

      const btnApprove = document.createElement('button');
      btnApprove.textContent = '💾 保存选中项并永久生效';
      Object.assign(btnApprove.style, {
        padding: '6px 10px',
        borderRadius: '6px',
        border: 'none',
        background: '#0891b2',
        color: '#ffffff',
        fontSize: '12px',
        cursor: 'pointer',
      });

      const btnDismiss = document.createElement('button');
      btnDismiss.textContent = '忽略建议';
      Object.assign(btnDismiss.style, {
        padding: '6px 10px',
        borderRadius: '6px',
        border: '1px solid #52525b',
        background: 'transparent',
        color: '#e4e4e7',
        fontSize: '12px',
        cursor: 'pointer',
      });

      btnApprove.addEventListener('click', async () => {
        btnApprove.disabled = true;
        btnDismiss.disabled = true;
        const picked = dirChecks.filter((x) => x.chk.checked).map((x) => x.dir);
        if (picked.length === 0) {
          await submitIgnoreDecision(sug.suggestion_id, 'dismiss', []);
          return;
        }
        await submitIgnoreDecision(sug.suggestion_id, 'approve', picked);
      });
      btnDismiss.addEventListener('click', async () => {
        btnApprove.disabled = true;
        btnDismiss.disabled = true;
        await submitIgnoreDecision(sug.suggestion_id, 'dismiss', []);
      });

      btnRow.appendChild(btnApprove);
      btnRow.appendChild(btnDismiss);
      card.appendChild(btnRow);
      wrap.appendChild(card);
    }

    approvalRoot.appendChild(wrap);

    if (approvalTickTimer) clearInterval(approvalTickTimer);
    if (countdownLabels.length > 0) {
      approvalTickTimer = setInterval(() => {
        for (const item of countdownLabels) {
          const rem = Math.max(0, Math.ceil((approvalDeadlines.get(item.id) - Date.now()) / 1000));
          item.el.textContent = `${rem}s`;
        }
      }, 500);
    } else {
      approvalTickTimer = null;
    }
  }

  // -------------------------------------------------------------------------
  // 双槽位综合设置面板（纯 createElement，兼容 TrustedHTML）
  // -------------------------------------------------------------------------
  function openConfigModal() {
    const existing = document.getElementById('pc-work-mcp-modal');
    if (existing) existing.remove();

    const overlay = document.createElement('div');
    overlay.id = 'pc-work-mcp-modal';
    Object.assign(overlay.style, {
      position: 'fixed',
      inset: '0',
      zIndex: '100002',
      background: 'rgba(0,0,0,0.62)',
      display: 'flex',
      alignItems: 'center',
      justifyContent: 'center',
    });

    const card = document.createElement('div');
    Object.assign(card.style, {
      width: '590px',
      maxWidth: '94vw',
      maxHeight: '88vh',
      overflowY: 'auto',
      background: '#1e1f22',
      color: '#f4f4f5',
      border: '1px solid #3f3f46',
      borderRadius: '12px',
      padding: '18px',
      fontFamily: 'system-ui, -apple-system, sans-serif',
      boxShadow: '0 14px 36px rgba(0,0,0,0.6)',
    });

    const cid = getConversationId();
    const h3 = document.createElement('h3');
    h3.textContent = 'Gemini Local MCP Bridge v2.2 · 双独立后端桥接控制台';
    Object.assign(h3.style, { margin: '0 0 6px 0', fontSize: '16px' });

    const info = document.createElement('div');
    info.textContent = `当前会话: ${cid ? `https://gemini.google.com/app/${cid}` : '(首轮暂无链接 ID，将在首轮生成后自动捕获同步)'} | Tab: ${TAB_ID}`;
    Object.assign(info.style, { fontSize: '12px', color: '#93c5fd', marginBottom: '10px', wordBreak: 'break-all' });

    const repoBanner = document.createElement('div');
    Object.assign(repoBanner.style, {
      background: 'rgba(24, 24, 27, 0.95)',
      border: '1px solid #3f3f46',
      borderRadius: '8px',
      padding: '8px 10px',
      marginBottom: '10px',
      fontSize: '11.5px',
      lineHeight: '1.55',
      color: '#d4d4d8',
    });
    const repoNote = document.createElement('div');
    repoNote.textContent = '📌 架构边界说明：以下两个槽位对应两个功能定位不同、物理分立的独立开源项目（后端绝不合并，避免主控越权改代码及云端网关工具缓存串扰）：';
    Object.assign(repoNote.style, { marginBottom: '5px', color: '#e4e4e7' });
    const repoLinksRow = document.createElement('div');
    Object.assign(repoLinksRow.style, { display: 'flex', flexWrap: 'wrap', gap: '12px' });
    const mkRepoLink = (label, href, color) => {
      const a = document.createElement('a');
      a.href = href;
      a.target = '_blank';
      a.rel = 'noopener noreferrer';
      a.textContent = label;
      Object.assign(a.style, { color, textDecoration: 'underline', fontWeight: '600' });
      return a;
    };
    repoLinksRow.appendChild(mkRepoLink('🛠 单兵工作台底座：Gemini-Windows-Mcp (:15672) ↗', SOLO_REPO_URL, '#60a5fa'));
    repoLinksRow.appendChild(mkRepoLink('🎯 主从编排调度台：Web2Pc-Harness (:15673) ↗', HARNESS_REPO_URL, '#fbbf24'));
    repoBanner.appendChild(repoNote);
    repoBanner.appendChild(repoLinksRow);
    card.appendChild(repoBanner);

    // --- 顶栏：双槽位一键秒切器 & 按会话记忆开关 ---
    const slotSwitchBar = document.createElement('div');
    Object.assign(slotSwitchBar.style, {
      background: '#111214',
      border: '1px solid #2e2e34',
      borderRadius: '10px',
      padding: '10px',
      marginBottom: '12px',
    });

    const slotBtnsRow = document.createElement('div');
    Object.assign(slotBtnsRow.style, {
      display: 'grid',
      gridTemplateColumns: '1fr 1fr',
      gap: '8px',
      marginBottom: '8px',
    });

    const mkSlotTabBtn = (slotId) => {
      const m = SLOT_META[slotId];
      const b = document.createElement('button');
      b.type = 'button';
      b.textContent = m.panelTitle;
      Object.assign(b.style, {
        padding: '8px 12px',
        borderRadius: '8px',
        border: '1px solid #3f3f46',
        fontSize: '13px',
        fontWeight: '700',
        cursor: 'pointer',
        transition: 'all 0.15s ease',
      });
      return b;
    };

    const btnTabSolo = mkSlotTabBtn('solo');
    const btnTabHarness = mkSlotTabBtn('harness');
    slotBtnsRow.appendChild(btnTabSolo);
    slotBtnsRow.appendChild(btnTabHarness);

    const slotMemRow = document.createElement('div');
    Object.assign(slotMemRow.style, {
      display: 'flex',
      justifyContent: 'space-between',
      alignItems: 'center',
      gap: '8px',
      fontSize: '12px',
      color: '#d4d4d8',
    });
    const slotMemLbl = document.createElement('label');
    Object.assign(slotMemLbl.style, { display: 'flex', alignItems: 'center', gap: '6px', cursor: 'pointer' });
    const chkSlotMem = document.createElement('input');
    chkSlotMem.type = 'checkbox';
    chkSlotMem.checked = isSlotMemoryEnabled();
    const slotMemTxt = document.createElement('span');
    slotMemTxt.textContent = '按会话记忆槽位（切换对话自动切回对应后端，最多保留最近 80 个会话）';
    slotMemLbl.appendChild(chkSlotMem);
    slotMemLbl.appendChild(slotMemTxt);

    const btnClearSlotMem = document.createElement('button');
    btnClearSlotMem.type = 'button';
    btnClearSlotMem.textContent = '清空记忆';
    Object.assign(btnClearSlotMem.style, {
      padding: '3px 8px',
      borderRadius: '5px',
      border: '1px solid #52525b',
      background: 'transparent',
      color: '#a1a1aa',
      fontSize: '11px',
      cursor: 'pointer',
      whiteSpace: 'nowrap',
    });

    chkSlotMem.addEventListener('change', () => {
      setSlotMemoryEnabled(chkSlotMem.checked);
      if (chkSlotMem.checked && cid) {
        rememberConversationSlot(cid, activeSlot);
      }
      showToast(chkSlotMem.checked ? '已开启按会话自动记忆槽位' : '已关闭按会话记忆槽位', 'info', 2000);
    });
    btnClearSlotMem.addEventListener('click', () => {
      saveConvSlotEntries([]);
      showToast('已清空所有会话的槽位绑定记忆', 'info', 2000);
    });

    slotMemRow.appendChild(slotMemLbl);
    slotMemRow.appendChild(btnClearSlotMem);
    slotSwitchBar.appendChild(slotBtnsRow);
    slotSwitchBar.appendChild(slotMemRow);

    const makeSectionTitle = (title) => {
      const s = document.createElement('div');
      s.textContent = title;
      Object.assign(s.style, {
        fontSize: '13px',
        fontWeight: '600',
        color: '#e4e4e7',
        margin: '12px 0 6px 0',
        borderTop: '1px solid #2e2e34',
        paddingTop: '10px',
      });
      return s;
    };

    const mkSmallBtn = (label, bg, border = 'none', color = '#ffffff') => {
      const b = document.createElement('button');
      b.type = 'button';
      b.textContent = label;
      Object.assign(b.style, {
        padding: '5px 10px',
        borderRadius: '6px',
        border,
        background: bg,
        color,
        fontSize: '12px',
        cursor: 'pointer',
      });
      return b;
    };

    // --- 🎯 主从调度台实时状态与 L1 应急催审专区 ---
    const harnessSectionWrap = document.createElement('div');
    const harnessTitleEl = makeSectionTitle('🎯 主从调度台实时状态与 L1 应急催审 (:15673)');
    const harnessBox = document.createElement('div');
    Object.assign(harnessBox.style, {
      background: '#161410',
      border: '1px solid rgba(245, 158, 11, 0.45)',
      borderRadius: '10px',
      padding: '12px',
      marginBottom: '10px',
      fontSize: '12px',
    });

    const harnessLiveMsg = document.createElement('div');
    Object.assign(harnessLiveMsg.style, {
      color: '#fde68a',
      lineHeight: '1.55',
      marginBottom: '10px',
      whiteSpace: 'pre-wrap',
      wordBreak: 'break-word',
    });

    const inpNudgeNote = document.createElement('input');
    inpNudgeNote.type = 'text';
    inpNudgeNote.placeholder = '可选附言（如：我已在本地手动修好单测，请直接审计验收）';
    Object.assign(inpNudgeNote.style, {
      width: '100%',
      boxSizing: 'border-box',
      padding: '7px 8px',
      borderRadius: '6px',
      border: '1px solid #3f3f46',
      background: '#18181b',
      color: '#fafafa',
      fontSize: '12px',
      marginBottom: '8px',
    });

    const harnessBtnRow = document.createElement('div');
    Object.assign(harnessBtnRow.style, { display: 'flex', gap: '8px', flexWrap: 'wrap', alignItems: 'center' });
    const btnModalNudge = mkSmallBtn('🔔 唤醒主控审计', '#d97706');
    btnModalNudge.style.fontWeight = '700';
    btnModalNudge.style.padding = '7px 14px';
    const btnRefreshHarness = mkSmallBtn('🔄 刷新主从状态', '#27272a', '1px solid #52525b', '#e4e4e7');

    harnessBtnRow.appendChild(btnModalNudge);
    harnessBtnRow.appendChild(btnRefreshHarness);

    harnessBox.appendChild(harnessLiveMsg);
    harnessBox.appendChild(inpNudgeNote);
    harnessBox.appendChild(harnessBtnRow);
    harnessSectionWrap.appendChild(harnessTitleEl);
    harnessSectionWrap.appendChild(harnessBox);

    function renderHarnessStatusCard(bridgeSnap = null) {
      if (!getSlotToken('harness')) {
        harnessLiveMsg.textContent = '⚠️ 尚未填写 🎯 主从台 (:15673) 的本地 Token，请在下方连接配置区填入后保存测试。';
        harnessLiveMsg.style.color = '#fca5a5';
        return;
      }
      const ah = (bridgeSnap && bridgeSnap.active_harness !== undefined) ? bridgeSnap.active_harness : activeHarness;
      const connStr = bridgeConnected ? '✅ 在线' : (lastErrorMsg ? `❌ 离线 (${lastErrorMsg})` : '⏳ 连接中');
      const lines = [`桥接连接: ${connStr}`];
      if (bridgeSnap && typeof bridgeSnap.connected_tabs === 'number') {
        lines.push(`活跃浏览器标签页: ${bridgeSnap.connected_tabs}`);
      }
      const totalInBatch = ah ? (Number(ah.total_in_batch) || 0) : 0;
      const completedInBatch = ah ? (Number(ah.completed_in_batch) || 0) : 0;
      const activeCount = ah ? (Number(ah.active_count) || 0) : 0;
      const activeTags = ah && Array.isArray(ah.active_tags) ? ah.active_tags.filter(Boolean) : [];
      const hasBatchInfo = Boolean(
        ah && (ah.batch_id || totalInBatch > 0 || activeCount > 0 || activeTags.length > 0 || ah.awaiting_approval_tag)
      );
      if (ah && (ah.tag || hasBatchInfo)) {
        if (ah.tag) {
          lines.push(`当前活跃工单: ${ah.tag} · Round ${ah.round || 1} · 状态 [${ah.status || 'running'}]`);
        } else if (activeCount > 0) {
          lines.push(`当前活跃工单: 并行 ${activeCount} 单运行中`);
        }
        if (ah.title) lines.push(`工单标题: ${ah.title}`);
        if (ah.batch_id || totalInBatch > 0) {
          const batchParts = [];
          if (ah.batch_id) batchParts.push(`批次 ${ah.batch_id}`);
          if (totalInBatch > 0) batchParts.push(`${completedInBatch}/${totalInBatch} 完成`);
          if (activeCount > 0) batchParts.push(`${activeCount} 运行中`);
          lines.push(`并行进度: ${batchParts.join(' · ')}`);
        } else if (activeCount > 1) {
          lines.push(`并发运行数: ${activeCount}`);
        }
        if (activeTags.length > 0) {
          lines.push(`活跃工单列表: ${activeTags.join(', ')}`);
        }
        if (ah.awaiting_approval_tag) {
          lines.push(`⚠️ 待拍板工单: ${ah.awaiting_approval_tag}`);
        }
        harnessLiveMsg.style.color = (ah.awaiting_approval_tag || ah.status === 'awaiting_approval') ? '#fbbf24' : '#fde68a';
      } else {
        lines.push('当前活跃工单: 暂无运行中工单（空闲待命）');
        harnessLiveMsg.style.color = '#d4d4d8';
      }
      harnessLiveMsg.textContent = lines.join('\n');
    }
    refreshOpenModalHarnessFn = () => renderHarnessStatusCard();

    btnModalNudge.addEventListener('click', async () => {
      btnModalNudge.disabled = true;
      try {
        await triggerNudgeAudit(inpNudgeNote.value.trim());
        inpNudgeNote.value = '';
        renderHarnessStatusCard();
      } catch {} finally {
        btnModalNudge.disabled = false;
      }
    });

    btnRefreshHarness.addEventListener('click', async () => {
      btnRefreshHarness.disabled = true;
      try {
        await syncSession(true);
        const snap = await mcpJsonForSlot('harness', 'GET', '/bridge/status').catch(() => null);
        if (snap && snap.active_harness !== undefined) {
          activeHarness = snap.active_harness;
          updatePill();
        }
        renderHarnessStatusCard(snap);
      } finally {
        btnRefreshHarness.disabled = false;
      }
    });

    // --- 🛠 单兵工作台专属容器（在 solo 槽位完整展开，在 harness 槽位清爽收起） ---
    const soloOnlyWrap = document.createElement('div');
    const soloCollapsedHint = document.createElement('div');
    soloCollapsedHint.textContent =
      'ℹ️ 当前处于「🎯 主从台 (:15673)」模式：上方的工作区切换、规则注入、忽略目录与公网入口自检对当前主从槽位直接生效；仅「全局白名单目录」与「单兵本地桥读写/执行权限档位」属于「🛠 单兵台 (:15672)」专属，切回单兵槽位时自动展开。';
    Object.assign(soloCollapsedHint.style, {
      background: '#111214',
      border: '1px solid #27272a',
      borderRadius: '8px',
      padding: '10px',
      fontSize: '11.5px',
      color: '#a1a1aa',
      lineHeight: '1.5',
      marginBottom: '8px',
      display: 'none',
    });

    // --- Section 1: 当前会话权限管理 ---
    const permBox = document.createElement('div');
    const permStatusMsg = document.createElement('div');
    Object.assign(permStatusMsg.style, { fontSize: '12px', color: '#a1a1aa', marginBottom: '8px' });

    const presetRow = document.createElement('div');
    Object.assign(presetRow.style, { display: 'flex', flexWrap: 'wrap', gap: '6px', marginBottom: '10px' });

    const capBoxWrap = document.createElement('div');
    Object.assign(capBoxWrap.style, {
      display: 'grid',
      gridTemplateColumns: 'repeat(auto-fit, minmax(210px, 1fr))',
      gap: '6px',
      background: '#111214',
      padding: '10px',
      borderRadius: '8px',
      marginBottom: '10px',
    });

    const capChecks = new Map();
    let selectedProfile = (currentPolicy && currentPolicy.profile) || 'ask';
    const curCaps = new Set((currentPolicy && currentPolicy.capabilities) || []);

    const presetButtons = new Map();
    const refreshPresetHighlight = () => {
      for (const [pid, btn] of presetButtons.entries()) {
        const active = pid === selectedProfile;
        btn.style.background = active ? '#2563eb' : '#27272a';
        btn.style.borderColor = active ? '#60a5fa' : '#3f3f46';
      }
    };

    for (const preset of PROFILE_PRESETS) {
      const b = document.createElement('button');
      b.type = 'button';
      b.textContent = preset.label;
      Object.assign(b.style, {
        padding: '5px 10px',
        borderRadius: '6px',
        border: '1px solid #3f3f46',
        background: '#27272a',
        color: '#f4f4f5',
        fontSize: '12px',
        cursor: 'pointer',
      });
      b.addEventListener('click', () => {
        selectedProfile = preset.id;
        const pset = new Set(preset.caps);
        for (const [cidKey, chk] of capChecks.entries()) {
          chk.checked = pset.has(cidKey);
        }
        refreshPresetHighlight();
      });
      presetButtons.set(preset.id, b);
      presetRow.appendChild(b);
    }

    for (const opt of CAP_OPTIONS) {
      const lbl = document.createElement('label');
      Object.assign(lbl.style, { display: 'flex', alignItems: 'center', gap: '6px', fontSize: '12px', cursor: 'pointer' });
      const chk = document.createElement('input');
      chk.type = 'checkbox';
      chk.checked = curCaps.has(opt.id);
      chk.addEventListener('change', () => {
        selectedProfile = 'custom';
        refreshPresetHighlight();
      });
      const txt = document.createElement('span');
      txt.textContent = opt.label;
      lbl.appendChild(chk);
      lbl.appendChild(txt);
      capChecks.set(opt.id, chk);
      capBoxWrap.appendChild(lbl);
    }
    refreshPresetHighlight();

    const scopeRow = document.createElement('div');
    Object.assign(scopeRow.style, { display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: '8px', marginBottom: '8px' });
    const scopeLbl = document.createElement('label');
    Object.assign(scopeLbl.style, { display: 'flex', alignItems: 'center', gap: '6px', fontSize: '12px', color: '#d4d4d8', cursor: 'pointer' });
    const chkPersist = document.createElement('input');
    chkPersist.type = 'checkbox';
    chkPersist.checked = !(currentPolicy && currentPolicy.scope === 'session');
    const scopeTxt = document.createElement('span');
    scopeTxt.textContent = '永久记住当前会话链接权限（不勾选则仅本次打开生效）';
    scopeLbl.appendChild(chkPersist);
    scopeLbl.appendChild(scopeTxt);

    const btnApplyPerm = document.createElement('button');
    btnApplyPerm.type = 'button';
    btnApplyPerm.textContent = '保存当前会话权限';
    Object.assign(btnApplyPerm.style, {
      padding: '6px 12px',
      borderRadius: '6px',
      border: 'none',
      background: '#059669',
      color: '#ffffff',
      fontSize: '12px',
      cursor: 'pointer',
      whiteSpace: 'nowrap',
    });
    scopeRow.appendChild(scopeLbl);
    scopeRow.appendChild(btnApplyPerm);

    permBox.appendChild(permStatusMsg);
    permBox.appendChild(presetRow);
    permBox.appendChild(capBoxWrap);
    permBox.appendChild(scopeRow);

    // --- Section 2: 已保存会话列表 ---
    const savedListEl = document.createElement('div');
    Object.assign(savedListEl.style, {
      maxHeight: '160px',
      overflowY: 'auto',
      display: 'flex',
      flexDirection: 'column',
      gap: '6px',
      marginBottom: '8px',
    });

    // --- Section 2.5: 当前窗口工作区目录 ---
    const wsBox = document.createElement('div');
    Object.assign(wsBox.style, {
      background: '#111214',
      borderRadius: '8px',
      padding: '10px',
      marginBottom: '8px',
      fontSize: '12px',
    });

    const wsCurrentRow = document.createElement('div');
    Object.assign(wsCurrentRow.style, {
      display: 'flex',
      justifyContent: 'space-between',
      alignItems: 'center',
      gap: '8px',
      marginBottom: '8px',
    });
    const wsCurrentMsg = document.createElement('div');
    wsCurrentMsg.textContent = '正在读取工作区配置...';
    Object.assign(wsCurrentMsg.style, { color: '#a1a1aa', lineHeight: '1.5', wordBreak: 'break-all', whiteSpace: 'pre-line', flex: '1' });

    const btnResetDefaultWs = document.createElement('button');
    btnResetDefaultWs.type = 'button';
    btnResetDefaultWs.textContent = '恢复默认工作区';
    Object.assign(btnResetDefaultWs.style, {
      padding: '4px 9px',
      borderRadius: '5px',
      border: '1px solid #52525b',
      background: 'transparent',
      color: '#e4e4e7',
      fontSize: '11px',
      cursor: 'pointer',
      whiteSpace: 'nowrap',
      display: 'none',
    });
    wsCurrentRow.appendChild(wsCurrentMsg);
    wsCurrentRow.appendChild(btnResetDefaultWs);

    const savedWsListEl = document.createElement('div');
    Object.assign(savedWsListEl.style, {
      maxHeight: '130px',
      overflowY: 'auto',
      display: 'flex',
      flexDirection: 'column',
      gap: '5px',
      marginBottom: '8px',
    });

    const inpWsDir = document.createElement('input');
    inpWsDir.type = 'text';
    inpWsDir.placeholder = '输入或粘贴项目文件夹路径（支持 D:\\project 或 /d/project）';
    Object.assign(inpWsDir.style, {
      width: '100%',
      boxSizing: 'border-box',
      padding: '7px 8px',
      borderRadius: '6px',
      border: '1px solid #3f3f46',
      background: '#18181b',
      color: '#fafafa',
      fontSize: '12px',
      marginBottom: '8px',
    });

    const wsBtnRow = document.createElement('div');
    Object.assign(wsBtnRow.style, { display: 'flex', gap: '6px', flexWrap: 'wrap', alignItems: 'center', marginBottom: '8px' });
    const btnPickFolder = mkSmallBtn('📂 本机选文件夹并绑定', '#059669');
    const btnAddSavedWs = mkSmallBtn('仅保存目录', '#27272a', '1px solid #52525b', '#e4e4e7');
    const btnBindWs = mkSmallBtn('保存并绑定当前会话', '#2563eb');
    const wsPersistLbl = document.createElement('label');
    Object.assign(wsPersistLbl.style, {
      display: 'inline-flex',
      alignItems: 'center',
      gap: '5px',
      fontSize: '11.5px',
      color: '#d4d4d8',
      cursor: 'pointer',
      marginLeft: 'auto',
    });
    const chkWsPersist = document.createElement('input');
    chkWsPersist.type = 'checkbox';
    chkWsPersist.checked = !(currentWorkspace && currentWorkspace.is_custom && currentWorkspace.scope === 'session');
    const wsPersistTxt = document.createElement('span');
    wsPersistTxt.textContent = '永久记住本会话工作区绑定';
    wsPersistLbl.appendChild(chkWsPersist);
    wsPersistLbl.appendChild(wsPersistTxt);
    wsBtnRow.appendChild(btnPickFolder);
    wsBtnRow.appendChild(btnBindWs);
    wsBtnRow.appendChild(btnAddSavedWs);
    wsBtnRow.appendChild(wsPersistLbl);

    const rulesDivider = document.createElement('div');
    Object.assign(rulesDivider.style, {
      borderTop: '1px solid #27272a',
      paddingTop: '8px',
      display: 'flex',
      justifyContent: 'space-between',
      alignItems: 'flex-start',
      gap: '8px',
    });
    const rulesInfoMsg = document.createElement('div');
    rulesInfoMsg.textContent = '正在读取工作区规则状态...';
    Object.assign(rulesInfoMsg.style, { color: '#a1a1aa', lineHeight: '1.5', wordBreak: 'break-all', flex: '1', fontSize: '11px' });

    const btnForceReinject = mkSmallBtn('下轮强制重注规则', 'transparent', '1px solid #52525b', '#e4e4e7');
    btnForceReinject.style.fontSize = '11px';
    btnForceReinject.style.padding = '4px 8px';
    btnForceReinject.style.whiteSpace = 'nowrap';
    rulesDivider.appendChild(rulesInfoMsg);
    rulesDivider.appendChild(btnForceReinject);

    wsBox.appendChild(wsCurrentRow);
    wsBox.appendChild(savedWsListEl);
    wsBox.appendChild(inpWsDir);
    wsBox.appendChild(wsBtnRow);
    wsBox.appendChild(rulesDivider);

    const planDivider = document.createElement('div');
    Object.assign(planDivider.style, {
      borderTop: '1px solid #27272a',
      paddingTop: '8px',
      display: 'flex',
      justifyContent: 'space-between',
      alignItems: 'flex-start',
      gap: '8px',
    });
    const planInfoMsg = document.createElement('div');
    planInfoMsg.textContent = '任务计划: 当前会话暂无进行中计划';
    Object.assign(planInfoMsg.style, { color: '#71717a', lineHeight: '1.5', wordBreak: 'break-word', flex: '1', fontSize: '11px' });

    const btnStopPlan = mkSmallBtn('⏸ 停止自动续跑', 'transparent', '1px solid #dc2626', '#fca5a5');
    btnStopPlan.style.fontSize = '11px';
    btnStopPlan.style.padding = '4px 8px';
    btnStopPlan.style.whiteSpace = 'nowrap';
    btnStopPlan.style.display = 'none';
    planDivider.appendChild(planInfoMsg);
    planDivider.appendChild(btnStopPlan);
    wsBox.appendChild(planDivider);

    const geminiLinksDivider = document.createElement('div');
    Object.assign(geminiLinksDivider.style, {
      borderTop: '1px solid #27272a',
      paddingTop: '8px',
      display: 'flex',
      flexWrap: 'wrap',
      alignItems: 'center',
      gap: '6px',
    });
    const geminiLinksLbl = document.createElement('span');
    geminiLinksLbl.textContent = 'Gemini 官方设置:';
    Object.assign(geminiLinksLbl.style, { color: '#a1a1aa', fontSize: '11px', marginRight: '2px' });
    geminiLinksDivider.appendChild(geminiLinksLbl);

    const officialLinks = [
      ['全局指令 (saved-info)', 'https://gemini.google.com/saved-info'],
      ['关联应用 / MCP (connectors)', 'https://gemini.google.com/customize/connectors'],
      ['技能 (skills)', 'https://gemini.google.com/customize/skills'],
    ];
    for (const [label, href] of officialLinks) {
      const a = document.createElement('a');
      a.textContent = label;
      a.href = href;
      a.target = '_blank';
      a.rel = 'noopener noreferrer';
      Object.assign(a.style, {
        color: '#93c5fd',
        fontSize: '11px',
        textDecoration: 'none',
        padding: '2px 7px',
        borderRadius: '6px',
        border: '1px solid #3f3f46',
        background: '#18181b',
      });
      geminiLinksDivider.appendChild(a);
    }
    wsBox.appendChild(geminiLinksDivider);

    // --- Section 2.6: 全局白名单目录 ---
    const wlBox = document.createElement('div');
    Object.assign(wlBox.style, {
      background: '#111214',
      borderRadius: '8px',
      padding: '10px',
      marginBottom: '8px',
      fontSize: '12px',
    });
    const wlInfoMsg = document.createElement('div');
    wlInfoMsg.textContent =
      '填入此处的文件夹（如日记本、知识库）在所有未设为「禁止」的会话中均可直接自由读取/写入，无需每次开新对话重复授权，也不会触发工作区外弹窗（即时热生效）。';
    Object.assign(wlInfoMsg.style, { color: '#a1a1aa', lineHeight: '1.5', fontSize: '11px', marginBottom: '8px' });

    const wlListEl = document.createElement('div');
    Object.assign(wlListEl.style, {
      maxHeight: '140px',
      overflowY: 'auto',
      display: 'flex',
      flexDirection: 'column',
      gap: '5px',
      marginBottom: '8px',
    });

    const inpWlDir = document.createElement('input');
    inpWlDir.type = 'text';
    inpWlDir.placeholder = '输入或粘贴全局白名单文件夹路径（如 D:\\MyDiary，支持带引号复制路径）';
    Object.assign(inpWlDir.style, {
      width: '100%',
      boxSizing: 'border-box',
      padding: '7px 8px',
      borderRadius: '6px',
      border: '1px solid #3f3f46',
      background: '#18181b',
      color: '#fafafa',
      fontSize: '12px',
      marginBottom: '6px',
    });

    const wlOptsRow = document.createElement('div');
    Object.assign(wlOptsRow.style, {
      display: 'flex',
      flexWrap: 'wrap',
      gap: '12px',
      marginBottom: '8px',
      fontSize: '11px',
      color: '#d4d4d8',
    });

    const lblWlReadonly = document.createElement('label');
    Object.assign(lblWlReadonly.style, { display: 'flex', alignItems: 'center', gap: '5px', cursor: 'pointer' });
    const chkWlReadonly = document.createElement('input');
    chkWlReadonly.type = 'checkbox';
    const txtWlReadonly = document.createElement('span');
    txtWlReadonly.textContent = '仅只读（允许自由读取，禁止写入）';
    lblWlReadonly.appendChild(chkWlReadonly);
    lblWlReadonly.appendChild(txtWlReadonly);

    const lblWlExec = document.createElement('label');
    Object.assign(lblWlExec.style, { display: 'flex', alignItems: 'center', gap: '5px', cursor: 'pointer' });
    const chkWlExec = document.createElement('input');
    chkWlExec.type = 'checkbox';
    const txtWlExec = document.createElement('span');
    txtWlExec.textContent = '允许以该目录为 cwd 免批执行脚本';
    lblWlExec.appendChild(chkWlExec);
    lblWlExec.appendChild(txtWlExec);

    chkWlReadonly.addEventListener('change', () => {
      if (chkWlReadonly.checked) {
        chkWlExec.checked = false;
        chkWlExec.disabled = true;
      } else {
        chkWlExec.disabled = false;
      }
    });
    wlOptsRow.appendChild(lblWlReadonly);
    wlOptsRow.appendChild(lblWlExec);

    const wlBtnRow = document.createElement('div');
    Object.assign(wlBtnRow.style, { display: 'flex', gap: '6px', flexWrap: 'wrap' });
    const btnPickWlFolder = mkSmallBtn('📂 本机选文件夹加入白名单', '#059669');
    const btnAddWl = mkSmallBtn('➕ 添加路径到白名单', '#2563eb');
    wlBtnRow.appendChild(btnPickWlFolder);
    wlBtnRow.appendChild(btnAddWl);

    wlBox.appendChild(wlInfoMsg);
    wlBox.appendChild(wlListEl);
    wlBox.appendChild(inpWlDir);
    wlBox.appendChild(wlOptsRow);
    wlBox.appendChild(wlBtnRow);

    // --- Section 2.7: 忽略检索目录 ---
    const ignBox = document.createElement('div');
    Object.assign(ignBox.style, {
      background: '#111214',
      borderRadius: '8px',
      padding: '10px',
      marginBottom: '8px',
      fontSize: '12px',
    });

    const ignInfoMsg = document.createElement('div');
    ignInfoMsg.textContent =
      '此处填入目录名或通配符（如 logs、outbox、pc-work-mcp-v*，也可粘贴完整路径自动提取目录名），' +
      'list_dir / find_files / grep_search 默认跳过这些目录并永久写入 config.json。';
    Object.assign(ignInfoMsg.style, { color: '#a1a1aa', lineHeight: '1.5', fontSize: '11px', marginBottom: '6px' });

    const ignDefaultMsg = document.createElement('div');
    ignDefaultMsg.textContent = '内置默认屏蔽: .git, node_modules, __pycache__, .venv, .brave-agent-profile 等';
    Object.assign(ignDefaultMsg.style, { color: '#71717a', lineHeight: '1.4', fontSize: '11px', marginBottom: '8px' });

    const ignListEl = document.createElement('div');
    Object.assign(ignListEl.style, {
      maxHeight: '130px',
      overflowY: 'auto',
      display: 'flex',
      flexDirection: 'column',
      gap: '5px',
      marginBottom: '8px',
    });

    const inpIgnDir = document.createElement('input');
    inpIgnDir.type = 'text';
    inpIgnDir.placeholder = '输入目录名、通配符（如 pc-work-mcp-v*）或粘贴路径（支持逗号分隔多项）';
    Object.assign(inpIgnDir.style, {
      width: '100%',
      boxSizing: 'border-box',
      padding: '7px 8px',
      borderRadius: '6px',
      border: '1px solid #3f3f46',
      background: '#18181b',
      color: '#fafafa',
      fontSize: '12px',
      marginBottom: '8px',
    });

    const ignBtnRow = document.createElement('div');
    Object.assign(ignBtnRow.style, { display: 'flex', gap: '6px', flexWrap: 'wrap' });
    const btnPickIgnFolder = mkSmallBtn('📂 选目录加入忽略', '#059669');
    const btnAddIgn = mkSmallBtn('➕ 添加忽略规则', '#0891b2');
    ignBtnRow.appendChild(btnPickIgnFolder);
    ignBtnRow.appendChild(btnAddIgn);

    ignBox.appendChild(ignInfoMsg);
    ignBox.appendChild(ignDefaultMsg);
    ignBox.appendChild(ignListEl);
    ignBox.appendChild(inpIgnDir);
    ignBox.appendChild(ignBtnRow);

    // --- 公网入口外网双栈 TCP 自检区 ---
    const pubBox = document.createElement('div');
    Object.assign(pubBox.style, {
      border: '1px solid #3f3f46',
      borderRadius: '8px',
      padding: '10px',
      marginBottom: '12px',
      background: '#111214',
    });
    const pubTip = document.createElement('div');
    pubTip.textContent = '⚠️ 在设置 Google「关联应用 / MCP (connectors)」前，请先测试你的公网入口域名与端口是否真的能从外网连入本机（兼容国内纯 IPv6 宽带 / IPv4）。';
    Object.assign(pubTip.style, { fontSize: '11px', color: '#fde68a', marginBottom: '8px', lineHeight: '1.5' });

    const inpPubUrl = document.createElement('input');
    inpPubUrl.type = 'text';
    inpPubUrl.placeholder = '填写公网入口 URL（如 https://mcp.example.com:14769）';
    Object.assign(inpPubUrl.style, {
      width: '100%',
      boxSizing: 'border-box',
      padding: '7px 8px',
      borderRadius: '6px',
      border: '1px solid #3f3f46',
      background: '#18181b',
      color: '#fafafa',
      fontSize: '12px',
      marginBottom: '8px',
    });

    const pubBtnRow = document.createElement('div');
    Object.assign(pubBtnRow.style, { display: 'flex', gap: '6px', flexWrap: 'wrap', marginBottom: '8px' });
    const btnTestPub = mkSmallBtn('🌐 测试外网双栈 TCP 连通性', '#2563eb');
    const btnSaveAndTestPub = mkSmallBtn('💾 保存公网地址到 config 并测试', '#059669');
    pubBtnRow.appendChild(btnTestPub);
    pubBtnRow.appendChild(btnSaveAndTestPub);

    const pubStatusMsg = document.createElement('div');
    pubStatusMsg.textContent = '等待测试（未填写公网域名时仅本机/油猴可用，不影响本地服务启动）。';
    Object.assign(pubStatusMsg.style, {
      fontSize: '11px',
      color: '#a1a1aa',
      lineHeight: '1.5',
      whiteSpace: 'pre-wrap',
      wordBreak: 'break-word',
    });

    pubBox.appendChild(pubTip);
    pubBox.appendChild(inpPubUrl);
    pubBox.appendChild(pubBtnRow);
    pubBox.appendChild(pubStatusMsg);

    const commonSectionsWrap = document.createElement('div');
    commonSectionsWrap.appendChild(makeSectionTitle('当前窗口工作区目录（独立切换与规则同步）'));
    commonSectionsWrap.appendChild(wsBox);
    commonSectionsWrap.appendChild(makeSectionTitle('忽略检索目录（list_dir / find_files / grep_search 自动跳过）'));
    commonSectionsWrap.appendChild(ignBox);
    commonSectionsWrap.appendChild(makeSectionTitle('公网入口连通性自检（配置 Google MCP 前必测）'));
    commonSectionsWrap.appendChild(pubBox);

    soloOnlyWrap.appendChild(makeSectionTitle('全局白名单目录（跨所有非禁止会话免授权自由读写）'));
    soloOnlyWrap.appendChild(wlBox);
    soloOnlyWrap.appendChild(makeSectionTitle('当前窗口权限档位（基于本会话链接）'));
    soloOnlyWrap.appendChild(permBox);
    soloOnlyWrap.appendChild(makeSectionTitle('已授权的会话链接清单'));
    soloOnlyWrap.appendChild(savedListEl);

    function renderPublicCheckResult(resp) {
      if (!resp || !resp.check) return;
      const chk = resp.check;
      const st = chk.status || 'unknown';
      const fam = chk.families || {};
      const v6 = (fam.ipv6 && fam.ipv6.state) || '-';
      const v4 = (fam.ipv4 && fam.ipv4.state) || '-';
      const target = (chk.host && chk.port) ? `${chk.host}:${chk.port}` : (resp.public_base_url || '(未填写)');
      const savedNote = resp.saved ? '（已写入 config.json 并热更新）\n' : '';
      if (st === 'reachable') {
        const fams = (chk.reachable_families || []).join('/') || 'TCP';
        pubStatusMsg.textContent = `${savedNote}✅ 外网 TCP 可达：${target}\n可达协议栈: ${fams}（IPv6=${v6} | IPv4=${v4}）。现在可以放心配置 Google MCP！`;
        pubStatusMsg.style.color = '#34d399';
      } else if (st === 'unreachable') {
        pubStatusMsg.textContent =
          `${savedNote}❌ 外网不可达：${target}（IPv6=${v6} | IPv4=${v4}）\n` +
          `此时连接 Google MCP 会失败。请依次排查：\n` +
          `1) 管理员运行 admin\\add-firewall.ps1 放行端口；\n` +
          `2) 路由器转发 / lucky 反代是否已启用且绑定当前最新 IPv6 前缀；\n` +
          `3) 公网域名与端口号是否拼写正确。`;
        pubStatusMsg.style.color = '#f87171';
      } else if (st === 'empty') {
        pubStatusMsg.textContent = `${savedNote}ℹ️ ${chk.reason || '未填写公网入口 URL。'}`;
        pubStatusMsg.style.color = '#a1a1aa';
      } else if (st === 'skipped') {
        pubStatusMsg.textContent = `${savedNote}⚠️ ${target} 为本机/内网地址，已跳过外网探测；接入 Google MCP 需填写公网域名。`;
        pubStatusMsg.style.color = '#fde68a';
      } else {
        pubStatusMsg.textContent = `${savedNote}⚠️ 外部在线探测服务暂不可用（IPv6=${v6} | IPv4=${v4}），请稍后重试或用手机流量验证。`;
        pubStatusMsg.style.color = '#fde68a';
      }
    }

    async function runPublicConnectivityCheck(saveFirst) {
      btnTestPub.disabled = true;
      btnSaveAndTestPub.disabled = true;
      pubStatusMsg.textContent = '正在调用外部双栈 TCP 探针检测（约 2~6 秒）...';
      pubStatusMsg.style.color = '#93c5fd';
      try {
        const res = await mcpJsonForSlot(activeSlot, 'POST', '/bridge/check_public_url', {
          public_base_url: inpPubUrl.value.trim(),
          save: Boolean(saveFirst),
        });
        if (res && res.public_base_url && !inpPubUrl.value.trim()) {
          inpPubUrl.value = res.public_base_url;
        }
        renderPublicCheckResult(res);
      } catch (err) {
        pubStatusMsg.textContent = '公网连通性测试失败: ' + String(err && err.message ? err.message : err);
        pubStatusMsg.style.color = '#f87171';
      } finally {
        btnTestPub.disabled = false;
        btnSaveAndTestPub.disabled = false;
      }
    }

    btnTestPub.addEventListener('click', () => runPublicConnectivityCheck(false));
    btnSaveAndTestPub.addEventListener('click', () => runPublicConnectivityCheck(true));

    function renderTaskPlanInfo(plan) {
      currentTaskPlan = plan || null;
      if (!plan) {
        planInfoMsg.textContent = '任务计划: 当前会话暂无持久化计划（模型调 task_plan 后可显示进度与续跑次数）';
        planInfoMsg.style.color = '#71717a';
        btnStopPlan.style.display = 'none';
        return;
      }
      const st = plan.status || 'active';
      planInfoMsg.textContent =
        `计划 [${st}] (${plan.progress || '0/0'} · 续跑 ${plan.auto_turns_used || 0}/${plan.max_auto_turns || 5}): ` +
        `${plan.goal || ''}` +
        (plan.last_handoff ? `\n交接: ${plan.last_handoff}` : '');
      planInfoMsg.style.color = st === 'active' ? '#fde68a' : (st === 'completed' ? '#34d399' : '#a1a1aa');
      btnStopPlan.style.display = (st === 'active' || plan.pending_continue_task_id) ? 'inline-block' : 'none';
    }
    renderTaskPlanInfo(currentTaskPlan);

    btnStopPlan.addEventListener('click', async () => {
      activeContinueCancelled = true;
      await mcpJsonForSlot('solo', 'POST', '/bridge/task_plan', {
        action: 'stop',
        conversation_id: getConversationId(),
        tab_id: TAB_ID,
        reason: 'stopped_from_modal',
      }).catch(() => null);
      await syncSession(true);
      renderTaskPlanInfo(currentTaskPlan);
    });

    function renderRulesInfo(rs) {
      if (!rs) {
        rulesInfoMsg.textContent = '连接本地桥后可自动探测当前工作区的 AGENTS.md / GEMINI.md / .gemini/rules/*.md。';
        return;
      }
      currentRulesStatus = rs;
      const files = (rs.detected_files || []).map((f) => `${f.path}(${f.sha256_prefix})`).join(', ');
      const ses = rs.session || {};
      const remCalls = ses.remaining_calls_until_reinject;
      const callPart = remCalls !== null && remCalls !== undefined
        ? `${ses.calls_since_inject || 0}/${rs.reinject_every_calls || 20} 步`
        : `${ses.calls_since_inject || 0} 步`;
      const charPart = `${ses.output_chars_since_inject || 0}/${rs.reinject_every_output_chars || 96000} 字`;
      if (!files) {
        rulesInfoMsg.textContent = '规则注入: 当前工作区暂无 AGENTS.md / GEMINI.md / .gemini/rules/*.md（新建后下轮调工具自动注入）';
        rulesInfoMsg.style.color = '#71717a';
      } else {
        rulesInfoMsg.textContent = `规则文件: ${files} · 已注 ${ses.total_injections || 0} 次 · 重锚 ${callPart} / ${charPart}`;
        rulesInfoMsg.style.color = '#d4d4d8';
      }
    }
    if (currentRulesStatus) renderRulesInfo(currentRulesStatus);

    function renderWorkspacePanel(wsSnap) {
      if (!wsSnap) return;
      const liveTab = (wsSnap.live_tabs || []).find((t) => t.tab_id === TAB_ID);
      const eff = (liveTab && liveTab.workspace_binding) || currentWorkspace || {
        workspace_dir: wsSnap.server_default_workspace,
        is_custom: false,
        scope: 'default',
      };
      currentWorkspace = eff;
      const effDir = eff.workspace_dir || wsSnap.server_default_workspace || '';
      const isCustom = Boolean(eff.is_custom);
      wsCurrentMsg.textContent =
        `当前生效工作区: ${effDir}\n` +
        (isCustom
          ? `模式: 会话独立绑定（${eff.scope === 'session' ? '仅本次打开' : '永久记住'} · 与默认工作区逻辑完全一致）`
          : `模式: 跟随服务端默认工作区 (${wsSnap.server_default_workspace || ''})`);
      wsCurrentMsg.style.color = isCustom ? '#93c5fd' : '#d4d4d8';
      btnResetDefaultWs.style.display = isCustom ? 'inline-block' : 'none';

      while (savedWsListEl.firstChild) savedWsListEl.removeChild(savedWsListEl.firstChild);
      const savedList = wsSnap.saved_workspaces || [];
      if (savedList.length === 0) {
        const emptyWs = document.createElement('div');
        emptyWs.textContent = '暂无已保存的切换工作区目录，可点击下方按钮从本机挑选或粘贴路径保存。';
        emptyWs.style.color = '#71717a';
        emptyWs.style.fontSize = '11px';
        savedWsListEl.appendChild(emptyWs);
        return;
      }

      for (const item of savedList) {
        const row = document.createElement('div');
        const isActive = effDir && item.path && effDir.toLowerCase() === item.path.toLowerCase();
        Object.assign(row.style, {
          display: 'flex',
          justifyContent: 'space-between',
          alignItems: 'center',
          gap: '6px',
          background: isActive ? '#172554' : '#18181b',
          border: isActive ? '1px solid #3b82f6' : '1px solid #27272a',
          padding: '6px 8px',
          borderRadius: '6px',
        });
        const left = document.createElement('div');
        left.style.overflow = 'hidden';
        left.style.flex = '1';
        const nameLine = document.createElement('div');
        nameLine.textContent =
          `📁 ${item.label || item.path}` +
          (isActive ? ' [当前绑定]' : '') +
          (item.exists === false ? ' [目录不存在]' : '');
        nameLine.style.color = isActive ? '#bfdbfe' : '#e4e4e7';
        nameLine.style.fontWeight = isActive ? '600' : '400';
        const pathLine = document.createElement('div');
        pathLine.textContent = item.path;
        pathLine.style.color = '#a1a1aa';
        pathLine.style.fontSize = '11px';
        pathLine.style.whiteSpace = 'nowrap';
        pathLine.style.overflow = 'hidden';
        pathLine.style.textOverflow = 'ellipsis';
        left.appendChild(nameLine);
        left.appendChild(pathLine);

        const acts = document.createElement('div');
        acts.style.display = 'flex';
        acts.style.gap = '4px';
        acts.style.flexShrink = '0';

        if (!isActive) {
          const btnUse = mkSmallBtn('切换', '#2563eb');
          btnUse.style.padding = '3px 8px';
          btnUse.style.fontSize = '11px';
          btnUse.addEventListener('click', async () => {
            try {
              await mcpJsonForSlot(activeSlot, 'POST', '/bridge/workspaces', {
                action: 'bind',
                conversation_id: getConversationId(),
                tab_id: TAB_ID,
                workspace_dir: item.path,
                scope: chkWsPersist.checked ? 'persistent' : 'session',
                url: location.href,
                title: document.title,
                save_to_list: false,
              });
              await syncSession(true);
              await refreshPermissionsPanel();
            } catch (err) {
              wsCurrentMsg.textContent = '切换工作区失败: ' + String(err && err.message ? err.message : err);
              wsCurrentMsg.style.color = '#f87171';
            }
          });
          acts.appendChild(btnUse);
        }

        const btnRem = mkSmallBtn('移除', 'transparent', '1px solid #52525b', '#fca5a5');
        btnRem.style.padding = '3px 8px';
        btnRem.style.fontSize = '11px';
        btnRem.addEventListener('click', async () => {
          await mcpJsonForSlot(activeSlot, 'POST', '/bridge/workspaces', {
            action: 'remove_saved',
            workspace_dir: item.path,
          });
          await refreshPermissionsPanel();
        });
        acts.appendChild(btnRem);

        row.appendChild(left);
        row.appendChild(acts);
        savedWsListEl.appendChild(row);
      }
    }

    function renderWhitelistPanel(wlSnap) {
      if (!wlSnap) return;
      while (wlListEl.firstChild) wlListEl.removeChild(wlListEl.firstChild);
      const entries = wlSnap.entries || [];
      if (entries.length === 0) {
        const emptyWl = document.createElement('div');
        emptyWl.textContent = '暂无全局白名单目录（可选择或粘贴本机日记本/笔记库路径，跨所有会话免弹窗自由读写）。';
        emptyWl.style.color = '#71717a';
        emptyWl.style.fontSize = '11px';
        wlListEl.appendChild(emptyWl);
        return;
      }

      for (const item of entries) {
        const isRo = item.mode === 'readonly';
        const allowExec = !isRo && Boolean(item.allow_exec);
        const row = document.createElement('div');
        Object.assign(row.style, {
          display: 'flex',
          justifyContent: 'space-between',
          alignItems: 'center',
          gap: '6px',
          background: '#18181b',
          border: '1px solid #27272a',
          padding: '6px 8px',
          borderRadius: '6px',
        });

        const left = document.createElement('div');
        left.style.overflow = 'hidden';
        left.style.flex = '1';
        const nameLine = document.createElement('div');
        nameLine.textContent =
          `🌐 ${item.label || item.path}` +
          (isRo ? ' [仅只读]' : ' [自由读写]') +
          (allowExec ? ' [命令免批]' : '') +
          (item.exists === false ? ' [目录不存在]' : '');
        nameLine.style.color = item.exists === false ? '#fca5a5' : (isRo ? '#93c5fd' : '#86efac');
        nameLine.style.fontWeight = '600';
        const pathLine = document.createElement('div');
        pathLine.textContent = item.path;
        pathLine.style.color = '#a1a1aa';
        pathLine.style.fontSize = '11px';
        pathLine.style.whiteSpace = 'nowrap';
        pathLine.style.overflow = 'hidden';
        pathLine.style.textOverflow = 'ellipsis';
        left.appendChild(nameLine);
        left.appendChild(pathLine);

        const acts = document.createElement('div');
        acts.style.display = 'flex';
        acts.style.gap = '4px';
        acts.style.flexShrink = '0';

        const btnMode = mkSmallBtn(isRo ? '切读写' : '切只读', 'transparent', '1px solid #52525b', '#e4e4e7');
        btnMode.style.padding = '3px 7px';
        btnMode.style.fontSize = '11px';
        btnMode.addEventListener('click', async () => {
          try {
            const res = await mcpJsonForSlot('solo', 'POST', '/bridge/whitelist', {
              action: 'update',
              path: item.path,
              mode: isRo ? 'readwrite' : 'readonly',
            });
            renderWhitelistPanel(res);
          } catch (err) {
            wlInfoMsg.textContent = '切换模式失败: ' + String(err && err.message ? err.message : err);
            wlInfoMsg.style.color = '#f87171';
          }
        });
        acts.appendChild(btnMode);

        if (!isRo) {
          const btnExec = mkSmallBtn(
            allowExec ? '命令已免批' : '命令免批',
            allowExec ? '#78350f' : 'transparent',
            allowExec ? '1px solid #f59e0b' : '1px solid #52525b',
            allowExec ? '#fde68a' : '#d4d4d8',
          );
          btnExec.style.padding = '3px 7px';
          btnExec.style.fontSize = '11px';
          btnExec.title = '允许 cwd 设为该白名单目录的脚本在「按需询问」下免弹窗执行';
          btnExec.addEventListener('click', async () => {
            try {
              const res = await mcpJsonForSlot('solo', 'POST', '/bridge/whitelist', {
                action: 'update',
                path: item.path,
                allow_exec: !allowExec,
              });
              renderWhitelistPanel(res);
            } catch (err) {
              wlInfoMsg.textContent = '更新命令权限失败: ' + String(err && err.message ? err.message : err);
              wlInfoMsg.style.color = '#f87171';
            }
          });
          acts.appendChild(btnExec);
        }

        const btnRem = mkSmallBtn('移除', 'transparent', '1px solid #52525b', '#fca5a5');
        btnRem.style.padding = '3px 7px';
        btnRem.style.fontSize = '11px';
        btnRem.addEventListener('click', async () => {
          try {
            const res = await mcpJsonForSlot('solo', 'POST', '/bridge/whitelist', {
              action: 'remove',
              path: item.path,
            });
            renderWhitelistPanel(res);
          } catch (err) {
            wlInfoMsg.textContent = '移除失败: ' + String(err && err.message ? err.message : err);
            wlInfoMsg.style.color = '#f87171';
          }
        });
        acts.appendChild(btnRem);

        row.appendChild(left);
        row.appendChild(acts);
        wlListEl.appendChild(row);
      }
    }

    function renderIgnoredDirsPanel(ignSnap) {
      if (!ignSnap) return;
      if (Array.isArray(ignSnap.default_ignored) && ignSnap.default_ignored.length > 0) {
        ignDefaultMsg.textContent = `内置默认屏蔽 (${ignSnap.default_ignored.length}): ${ignSnap.default_ignored.join(', ')}`;
      }
      while (ignListEl.firstChild) ignListEl.removeChild(ignListEl.firstChild);
      const dirs = ignSnap.ignored_dirs || [];
      if (dirs.length === 0) {
        const emptyIgn = document.createElement('div');
        emptyIgn.textContent = '暂无自定义忽略目录（可在下方添加，或在模型发现根目录杂乱后通过弹窗一键保存）。';
        emptyIgn.style.color = '#71717a';
        emptyIgn.style.fontSize = '11px';
        ignListEl.appendChild(emptyIgn);
        return;
      }
      for (const dirName of dirs) {
        const row = document.createElement('div');
        Object.assign(row.style, {
          display: 'flex',
          justifyContent: 'space-between',
          alignItems: 'center',
          gap: '8px',
          background: '#18181b',
          border: '1px solid #27272a',
          padding: '5px 8px',
          borderRadius: '6px',
        });
        const lbl = document.createElement('span');
        lbl.textContent = `🚫 ${dirName}`;
        lbl.style.color = '#67e8f9';
        lbl.style.fontFamily = 'monospace';
        lbl.style.fontSize = '12px';
        const btnRem = mkSmallBtn('移除', 'transparent', '1px solid #52525b', '#fca5a5');
        btnRem.style.padding = '2px 8px';
        btnRem.style.fontSize = '11px';
        btnRem.addEventListener('click', async () => {
          try {
            const res = await mcpJsonForSlot(activeSlot, 'POST', '/bridge/ignored_dirs', {
              action: 'remove',
              dir: dirName,
            });
            renderIgnoredDirsPanel(res);
          } catch (err) {
            ignInfoMsg.textContent = '移除忽略目录失败: ' + String(err && err.message ? err.message : err);
            ignInfoMsg.style.color = '#f87171';
          }
        });
        row.appendChild(lbl);
        row.appendChild(btnRem);
        ignListEl.appendChild(row);
      }
    }
    refreshOpenModalIgnoredFn = renderIgnoredDirsPanel;

    async function refreshPermissionsPanel() {
      if (activeSlot !== 'solo') {
        if (!getSlotToken('harness')) {
          renderHarnessStatusCard(null);
          wsCurrentMsg.textContent = '请先在下方填写 🎯 主从台 (:15673) 的本地 Token 后保存测试。';
          wsCurrentMsg.style.color = '#fca5a5';
          rulesInfoMsg.textContent = '连接本地桥后可自动探测当前工作区的规则文件。';
          rulesInfoMsg.style.color = '#71717a';
          return;
        }
        const [snap, wsSnap, rulesSnap, ignSnap, pubResp] = await Promise.all([
          mcpJsonForSlot('harness', 'GET', '/bridge/status').catch(() => null),
          mcpJsonForSlot('harness', 'GET', '/bridge/workspaces').catch(() => null),
          mcpJsonForSlot('harness', 'GET', '/bridge/rules').catch(() => null),
          mcpJsonForSlot('harness', 'GET', '/bridge/ignored_dirs').catch(() => null),
          mcpJsonForSlot('harness', 'GET', '/bridge/public_url').catch(() => null),
        ]);
        renderHarnessStatusCard(snap);
        if (pubResp && typeof pubResp.public_base_url === 'string') {
          inpPubUrl.value = pubResp.public_base_url;
        }
        if (wsSnap) {
          renderWorkspacePanel(wsSnap);
        }
        if (ignSnap) {
          renderIgnoredDirsPanel(ignSnap);
        }
        if (rulesSnap && rulesSnap.tab_rules && rulesSnap.tab_rules[TAB_ID]) {
          renderRulesInfo(rulesSnap.tab_rules[TAB_ID]);
        } else if (currentRulesStatus) {
          renderRulesInfo(currentRulesStatus);
        }
        return;
      }
      if (!getSlotToken('solo')) {
        permStatusMsg.textContent = '请先在下方填写 🛠 单兵台 (:15672) 的 auth.token 后保存测试。';
        return;
      }
      try {
        const [snap, rulesSnap, wsSnap, wlSnap, ignSnap, planResp, pubResp] = await Promise.all([
          mcpJsonForSlot('solo', 'GET', '/bridge/permissions'),
          mcpJsonForSlot('solo', 'GET', '/bridge/rules').catch(() => null),
          mcpJsonForSlot('solo', 'GET', '/bridge/workspaces').catch(() => null),
          mcpJsonForSlot('solo', 'GET', '/bridge/whitelist').catch(() => null),
          mcpJsonForSlot('solo', 'GET', '/bridge/ignored_dirs').catch(() => null),
          mcpJsonForSlot('solo', 'POST', '/bridge/task_plan', {
            action: 'get',
            conversation_id: getConversationId(),
            tab_id: TAB_ID,
          }).catch(() => null),
          mcpJsonForSlot('solo', 'GET', '/bridge/public_url').catch(() => null),
        ]);
        if (pubResp && typeof pubResp.public_base_url === 'string') {
          inpPubUrl.value = pubResp.public_base_url;
        }
        if (planResp) {
          renderTaskPlanInfo(planResp.plan || null);
        }
        if (wsSnap) {
          renderWorkspacePanel(wsSnap);
        }
        if (wlSnap) {
          renderWhitelistPanel(wlSnap);
        }
        if (ignSnap) {
          renderIgnoredDirsPanel(ignSnap);
        }
        if (rulesSnap && rulesSnap.tab_rules && rulesSnap.tab_rules[TAB_ID]) {
          renderRulesInfo(rulesSnap.tab_rules[TAB_ID]);
        } else if (currentRulesStatus) {
          renderRulesInfo(currentRulesStatus);
        }
        const activePol = (snap.live_tabs || []).find((t) => t.tab_id === TAB_ID)?.policy || currentPolicy;
        if (activePol) {
          currentPolicy = activePol;
          selectedProfile = activePol.profile || 'ask';
          const cset = new Set(activePol.capabilities || []);
          for (const [k, chk] of capChecks.entries()) chk.checked = cset.has(k);
          chkPersist.checked = activePol.scope !== 'session';
          refreshPresetHighlight();
          permStatusMsg.textContent = `当前档位：${activePol.profile_label || activePol.profile}（由本地桥掌控，不由 Agent 或 Google 掌管）`;
        }

        while (savedListEl.firstChild) savedListEl.removeChild(savedListEl.firstChild);
        const allItems = [
          ...(snap.session_conversations || []),
          ...(snap.persistent_conversations || []),
        ];
        if (allItems.length === 0) {
          const empty = document.createElement('div');
          empty.textContent = '暂无已保存的独立会话授权记录（所有新会话均先按默认策略）。';
          empty.style.fontSize = '12px';
          empty.style.color = '#71717a';
          savedListEl.appendChild(empty);
        } else {
          for (const item of allItems) {
            const row = document.createElement('div');
            Object.assign(row.style, {
              display: 'flex',
              justifyContent: 'space-between',
              alignItems: 'center',
              gap: '8px',
              background: '#111214',
              padding: '7px 10px',
              borderRadius: '6px',
              fontSize: '12px',
            });
            const left = document.createElement('div');
            left.style.overflow = 'hidden';
            const titleLine = document.createElement('div');
            titleLine.textContent = `${item.title || item.conversation_id} [${(item.conversation_id || '').slice(0, 8)}]`;
            titleLine.style.color = '#e4e4e7';
            titleLine.style.whiteSpace = 'nowrap';
            titleLine.style.overflow = 'hidden';
            titleLine.style.textOverflow = 'ellipsis';
            const subLine = document.createElement('div');
            subLine.textContent = `${PROFILE_SHORT[item.profile] || item.profile} (${item.scope === 'session' ? '本次会话' : '永久'}) · ${(item.capabilities || []).join(', ') || '无'}`;
            subLine.style.color = '#a1a1aa';
            subLine.style.fontSize = '11px';
            left.appendChild(titleLine);
            left.appendChild(subLine);

            const delBtn = document.createElement('button');
            delBtn.type = 'button';
            delBtn.textContent = '撤销';
            Object.assign(delBtn.style, {
              padding: '4px 8px',
              borderRadius: '5px',
              border: '1px solid #52525b',
              background: 'transparent',
              color: '#fca5a5',
              fontSize: '11px',
              cursor: 'pointer',
              flexShrink: '0',
            });
            delBtn.addEventListener('click', async () => {
              await mcpJsonForSlot('solo', 'POST', '/bridge/permissions', {
                action: 'delete',
                conversation_id: item.conversation_id,
              });
              await syncSession(true);
              await refreshPermissionsPanel();
            });
            row.appendChild(left);
            row.appendChild(delBtn);
            savedListEl.appendChild(row);
          }
        }
      } catch (err) {
        permStatusMsg.textContent = '读取会话权限列表失败: ' + String(err && err.message ? err.message : err);
      }
    }

    btnApplyPerm.addEventListener('click', async () => {
      const checkedCaps = [];
      for (const [k, chk] of capChecks.entries()) {
        if (chk.checked) checkedCaps.push(k);
      }
      const payload = {
        action: 'set',
        conversation_id: getConversationId(),
        tab_id: TAB_ID,
        url: location.href,
        title: document.title,
        scope: chkPersist.checked ? 'persistent' : 'session',
      };
      if (selectedProfile === 'ask' || selectedProfile === 'deny') {
        payload.profile = selectedProfile;
      } else if (selectedProfile !== 'custom') {
        payload.profile = selectedProfile;
      } else {
        payload.capabilities = checkedCaps;
      }
      try {
        await mcpJsonForSlot('solo', 'POST', '/bridge/permissions', payload);
        await syncSession(true);
        await refreshPermissionsPanel();
        permStatusMsg.style.color = '#34d399';
      } catch (err) {
        permStatusMsg.textContent = '保存失败: ' + String(err && err.message ? err.message : err);
        permStatusMsg.style.color = '#f87171';
      }
    });

    // --- Section 3: 双槽位独立本地桥连接配置（同时可编辑保存） ---
    const makeField = (labelText, value, type = 'text', placeholder = '') => {
      const wrap = document.createElement('div');
      wrap.style.marginBottom = '8px';
      const lbl = document.createElement('label');
      lbl.textContent = labelText;
      Object.assign(lbl.style, { display: 'block', fontSize: '11.5px', marginBottom: '4px', color: '#d4d4d8' });
      const inp = document.createElement('input');
      inp.type = type;
      inp.value = value;
      inp.placeholder = placeholder;
      Object.assign(inp.style, {
        width: '100%',
        boxSizing: 'border-box',
        padding: '7px 8px',
        borderRadius: '6px',
        border: '1px solid #52525b',
        background: '#111214',
        color: '#fafafa',
        fontSize: '12.5px',
      });
      wrap.appendChild(lbl);
      wrap.appendChild(inp);
      return { wrap, inp };
    };

    const dualConnGrid = document.createElement('div');
    Object.assign(dualConnGrid.style, {
      display: 'grid',
      gridTemplateColumns: 'repeat(auto-fit, minmax(245px, 1fr))',
      gap: '10px',
      marginBottom: '10px',
    });

    const soloConnCard = document.createElement('div');
    Object.assign(soloConnCard.style, {
      background: '#14171f',
      border: '1px solid rgba(59, 130, 246, 0.4)',
      borderRadius: '8px',
      padding: '10px',
    });
    const soloConnTitle = document.createElement('div');
    soloConnTitle.textContent = '🛠 槽位 1 · Gemini-Windows-Mcp 单兵台 (:15672)';
    Object.assign(soloConnTitle.style, { fontSize: '12px', fontWeight: '700', color: '#93c5fd', marginBottom: '8px' });
    const fSoloUrl = makeField('本地地址', getSlotBaseUrl('solo'), 'text', DEFAULT_SOLO_URL);
    const fSoloTok = makeField('本地鉴权 Token', getSlotToken('solo'), 'password', 'pcmcp_...');
    soloConnCard.appendChild(soloConnTitle);
    soloConnCard.appendChild(fSoloUrl.wrap);
    soloConnCard.appendChild(fSoloTok.wrap);

    const harnessConnCard = document.createElement('div');
    Object.assign(harnessConnCard.style, {
      background: '#191611',
      border: '1px solid rgba(245, 158, 11, 0.45)',
      borderRadius: '8px',
      padding: '10px',
    });
    const harnessConnTitle = document.createElement('div');
    harnessConnTitle.textContent = '🎯 槽位 2 · Web2Pc-Harness 主从台 (:15673)';
    Object.assign(harnessConnTitle.style, { fontSize: '12px', fontWeight: '700', color: '#fcd34d', marginBottom: '8px' });
    const fHarnessUrl = makeField('本地地址', getSlotBaseUrl('harness'), 'text', DEFAULT_HARNESS_URL);
    const fHarnessTok = makeField('本地鉴权 Token', getSlotToken('harness'), 'password', 'pch_...');
    harnessConnCard.appendChild(harnessConnTitle);
    harnessConnCard.appendChild(fHarnessUrl.wrap);
    harnessConnCard.appendChild(fHarnessTok.wrap);

    dualConnGrid.appendChild(soloConnCard);
    dualConnGrid.appendChild(harnessConnCard);

    const msg = document.createElement('div');
    Object.assign(msg.style, { fontSize: '12px', minHeight: '18px', marginBottom: '10px', color: '#a1a1aa' });
    if (lastErrorMsg) msg.textContent = '上次错误: ' + lastErrorMsg;

    const refreshModalSlotUI = () => {
      const isHarness = activeSlot === 'harness';
      btnTabSolo.style.background = !isHarness ? '#1d4ed8' : '#27272a';
      btnTabSolo.style.borderColor = !isHarness ? '#60a5fa' : '#3f3f46';
      btnTabSolo.style.color = !isHarness ? '#ffffff' : '#a1a1aa';

      btnTabHarness.style.background = isHarness ? '#b45309' : '#27272a';
      btnTabHarness.style.borderColor = isHarness ? '#fbbf24' : '#3f3f46';
      btnTabHarness.style.color = isHarness ? '#ffffff' : '#a1a1aa';

      harnessSectionWrap.style.display = isHarness ? 'block' : 'none';
      planDivider.style.display = isHarness ? 'none' : 'flex';
      soloOnlyWrap.style.display = isHarness ? 'none' : 'block';
      soloCollapsedHint.style.display = isHarness ? 'block' : 'none';
    };

    btnTabSolo.addEventListener('click', async () => {
      setSlotConfig('solo', fSoloUrl.inp.value, fSoloTok.inp.value);
      setSlotConfig('harness', fHarnessUrl.inp.value, fHarnessTok.inp.value);
      inpPubUrl.value = '';
      pubStatusMsg.textContent = '等待测试（未填写公网域名时仅本机/油猴可用，不影响本地服务启动）。';
      pubStatusMsg.style.color = '#a1a1aa';
      await switchSlot('solo', { manual: true });
      refreshModalSlotUI();
      await refreshPermissionsPanel();
    });

    btnTabHarness.addEventListener('click', async () => {
      setSlotConfig('solo', fSoloUrl.inp.value, fSoloTok.inp.value);
      setSlotConfig('harness', fHarnessUrl.inp.value, fHarnessTok.inp.value);
      inpPubUrl.value = '';
      pubStatusMsg.textContent = '等待测试（未填写公网域名时仅本机/油猴可用，不影响本地服务启动）。';
      pubStatusMsg.style.color = '#a1a1aa';
      await switchSlot('harness', { manual: true });
      refreshModalSlotUI();
      await refreshPermissionsPanel();
    });

    const btnRow = document.createElement('div');
    Object.assign(btnRow.style, { display: 'flex', justifyContent: 'flex-end', gap: '8px' });

    const btnClose = document.createElement('button');
    btnClose.type = 'button';
    btnClose.textContent = '关闭';
    Object.assign(btnClose.style, {
      padding: '7px 14px',
      borderRadius: '6px',
      border: '1px solid #52525b',
      background: 'transparent',
      color: '#e4e4e7',
      cursor: 'pointer',
    });

    const btnSave = document.createElement('button');
    btnSave.type = 'button';
    btnSave.textContent = '保存双槽位连接设置并测试当前槽位';
    Object.assign(btnSave.style, {
      padding: '7px 14px',
      borderRadius: '6px',
      border: 'none',
      background: '#2563eb',
      color: '#ffffff',
      cursor: 'pointer',
      fontWeight: '600',
    });
    btnSave.addEventListener('click', async () => {
      setSlotConfig('solo', fSoloUrl.inp.value || DEFAULT_SOLO_URL, fSoloTok.inp.value);
      setSlotConfig('harness', fHarnessUrl.inp.value || DEFAULT_HARNESS_URL, fHarnessTok.inp.value);
      msg.textContent = `正在测试 ${SLOT_META[activeSlot].panelTitle} 连接...`;
      msg.style.color = '#93c5fd';
      await syncSession(true);
      msg.textContent = bridgeConnected
        ? `✅ ${SLOT_META[activeSlot].panelTitle} 连接成功！已实时同步状态。`
        : `❌ 连接失败: ${lastErrorMsg}`;
      msg.style.color = bridgeConnected ? '#34d399' : '#f87171';
      await refreshPermissionsPanel();
    });

    btnRow.appendChild(btnClose);
    btnRow.appendChild(btnSave);

    btnPickFolder.addEventListener('click', async () => {
      btnPickFolder.disabled = true;
      btnPickFolder.textContent = '请在系统弹窗选择文件夹...';
      try {
        const res = await mcpJsonForSlot(activeSlot, 'POST', '/bridge/workspaces', {
          action: 'pick_folder',
          conversation_id: getConversationId(),
          tab_id: TAB_ID,
          bind: true,
          scope: chkWsPersist.checked ? 'persistent' : 'session',
          url: location.href,
          title: document.title,
          initial_dir: (currentWorkspace && currentWorkspace.workspace_dir) || '',
        });
        if (res && !res.cancelled) {
          await syncSession(true);
          await refreshPermissionsPanel();
        }
      } catch (err) {
        wsCurrentMsg.textContent = '弹窗选目录失败: ' + String(err && err.message ? err.message : err);
        wsCurrentMsg.style.color = '#f87171';
      } finally {
        btnPickFolder.disabled = false;
        btnPickFolder.textContent = '📂 本机选文件夹并绑定';
      }
    });

    btnAddSavedWs.addEventListener('click', async () => {
      try {
        const dir = inpWsDir.value.trim();
        if (!dir) throw new Error('请输入要保存的文件夹路径');
        await mcpJsonForSlot(activeSlot, 'POST', '/bridge/workspaces', {
          action: 'add_saved',
          workspace_dir: dir,
        });
        inpWsDir.value = '';
        await refreshPermissionsPanel();
      } catch (err) {
        wsCurrentMsg.textContent = '保存目录失败: ' + String(err && err.message ? err.message : err);
        wsCurrentMsg.style.color = '#f87171';
      }
    });

    btnBindWs.addEventListener('click', async () => {
      try {
        const dir = inpWsDir.value.trim();
        if (!dir) throw new Error('请输入要绑定到当前会话的文件夹路径');
        await mcpJsonForSlot(activeSlot, 'POST', '/bridge/workspaces', {
          action: 'bind',
          conversation_id: getConversationId(),
          tab_id: TAB_ID,
          workspace_dir: dir,
          scope: chkWsPersist.checked ? 'persistent' : 'session',
          url: location.href,
          title: document.title,
          save_to_list: true,
        });
        inpWsDir.value = '';
        await syncSession(true);
        await refreshPermissionsPanel();
      } catch (err) {
        wsCurrentMsg.textContent = '绑定工作区失败: ' + String(err && err.message ? err.message : err);
        wsCurrentMsg.style.color = '#f87171';
      }
    });

    btnResetDefaultWs.addEventListener('click', async () => {
      try {
        await mcpJsonForSlot(activeSlot, 'POST', '/bridge/workspaces', {
          action: 'unbind',
          conversation_id: getConversationId(),
          tab_id: TAB_ID,
        });
        await syncSession(true);
        await refreshPermissionsPanel();
      } catch (err) {
        wsCurrentMsg.textContent = '恢复默认工作区失败: ' + String(err && err.message ? err.message : err);
        wsCurrentMsg.style.color = '#f87171';
      }
    });

    btnForceReinject.addEventListener('click', async () => {
      try {
        await mcpJsonForSlot(activeSlot, 'POST', '/bridge/rules', {
          action: 'reset_session',
          conversation_id: getConversationId(),
          tab_id: TAB_ID,
        });
        await syncSession(true);
        await refreshPermissionsPanel();
      } catch (err) {
        rulesInfoMsg.textContent = '重置重注状态失败: ' + String(err && err.message ? err.message : err);
        rulesInfoMsg.style.color = '#f87171';
      }
    });

    btnPickWlFolder.addEventListener('click', async () => {
      btnPickWlFolder.disabled = true;
      btnPickWlFolder.textContent = '请在系统弹窗选择文件夹...';
      try {
        const res = await mcpJsonForSlot('solo', 'POST', '/bridge/whitelist', {
          action: 'pick_folder',
          mode: chkWlReadonly.checked ? 'readonly' : 'readwrite',
          allow_exec: !chkWlReadonly.checked && chkWlExec.checked,
          initial_dir: (currentWorkspace && currentWorkspace.workspace_dir) || '',
        });
        if (res && !res.cancelled) {
          renderWhitelistPanel(res);
          wlInfoMsg.textContent = '✅ 已添加到全局白名单（即时对所有非禁止会话生效）。';
          wlInfoMsg.style.color = '#34d399';
        }
      } catch (err) {
        wlInfoMsg.textContent = '弹窗加入白名单失败: ' + String(err && err.message ? err.message : err);
        wlInfoMsg.style.color = '#f87171';
      } finally {
        btnPickWlFolder.disabled = false;
        btnPickWlFolder.textContent = '📂 本机选文件夹加入白名单';
      }
    });

    btnAddWl.addEventListener('click', async () => {
      try {
        const dir = inpWlDir.value.trim();
        if (!dir) throw new Error('请输入要加入全局白名单的文件夹路径');
        const res = await mcpJsonForSlot('solo', 'POST', '/bridge/whitelist', {
          action: 'add',
          path: dir,
          mode: chkWlReadonly.checked ? 'readonly' : 'readwrite',
          allow_exec: !chkWlReadonly.checked && chkWlExec.checked,
        });
        inpWlDir.value = '';
        renderWhitelistPanel(res);
        wlInfoMsg.textContent = '✅ 已添加到全局白名单（即时对所有非禁止会话生效）。';
        wlInfoMsg.style.color = '#34d399';
      } catch (err) {
        wlInfoMsg.textContent = '添加全局白名单失败: ' + String(err && err.message ? err.message : err);
        wlInfoMsg.style.color = '#f87171';
      }
    });

    btnPickIgnFolder.addEventListener('click', async () => {
      btnPickIgnFolder.disabled = true;
      btnPickIgnFolder.textContent = '请在系统弹窗选择文件夹...';
      try {
        const res = await mcpJsonForSlot(activeSlot, 'POST', '/bridge/ignored_dirs', { action: 'pick_folder' });
        if (res && !res.cancelled) {
          renderIgnoredDirsPanel(res);
          ignInfoMsg.textContent = `✅ 已将 ${(res.added || []).join(', ')} 永久写入 config.json 的 ignored_dirs。`;
          ignInfoMsg.style.color = '#34d399';
        }
      } catch (err) {
        ignInfoMsg.textContent = '弹窗加入忽略目录失败: ' + String(err && err.message ? err.message : err);
        ignInfoMsg.style.color = '#f87171';
      } finally {
        btnPickIgnFolder.disabled = false;
        btnPickIgnFolder.textContent = '📂 选目录加入忽略';
      }
    });

    btnAddIgn.addEventListener('click', async () => {
      try {
        const raw = inpIgnDir.value.trim();
        if (!raw) throw new Error('请输入目录名、通配符或目录路径');
        const parts = raw.split(/[,\n，]+/).map((s) => s.trim()).filter(Boolean);
        const res = await mcpJsonForSlot(activeSlot, 'POST', '/bridge/ignored_dirs', {
          action: 'add',
          dirs: parts,
        });
        inpIgnDir.value = '';
        renderIgnoredDirsPanel(res);
        ignInfoMsg.textContent = '✅ 已更新并永久保存 workspace.ignored_dirs（即时生效）。';
        ignInfoMsg.style.color = '#34d399';
      } catch (err) {
        ignInfoMsg.textContent = '添加忽略目录失败: ' + String(err && err.message ? err.message : err);
        ignInfoMsg.style.color = '#f87171';
      }
    });

    const closeModal = () => {
      refreshOpenModalIgnoredFn = null;
      refreshOpenModalHarnessFn = null;
      overlay.remove();
    };
    btnClose.addEventListener('click', closeModal);

    card.appendChild(h3);
    card.appendChild(info);
    card.appendChild(slotSwitchBar);
    card.appendChild(harnessSectionWrap);
    card.appendChild(commonSectionsWrap);
    card.appendChild(soloCollapsedHint);
    card.appendChild(soloOnlyWrap);
    card.appendChild(makeSectionTitle('双槽位本地连接配置（Solo :15672 & Harness :15673 独立保存）'));
    card.appendChild(dualConnGrid);
    card.appendChild(msg);
    card.appendChild(btnRow);
    overlay.appendChild(card);
    overlay.addEventListener('click', (e) => {
      if (e.target === overlay) closeModal();
    });
    document.body.appendChild(overlay);

    refreshModalSlotUI();
    refreshPermissionsPanel();
  }

  // -------------------------------------------------------------------------
  // 启动入口与初始按会话记忆恢复
  // -------------------------------------------------------------------------
  const initialCid = getConversationId();
  if (initialCid && isSlotMemoryEnabled()) {
    const initialRemembered = getRememberedSlotForConversation(initialCid);
    if (initialRemembered && initialRemembered !== activeSlot) {
      activeSlot = initialRemembered;
      GM_setValue(KEY_ACTIVE_SLOT, initialRemembered);
    }
  }

  hookNetwork();
  ensurePill();
  watchNavigation();

  if (typeof GM_registerMenuCommand === 'function') {
    GM_registerMenuCommand('🔀 一键切换槽位 (🛠 单兵 :15672 ↔ 🎯 主从 :15673)', toggleSlotQuick);
    GM_registerMenuCommand('🔔 [主从] 唤醒主控审计 (POST /bridge/nudge_audit)', () => {
      triggerNudgeAudit().catch(() => {});
    });
    GM_registerMenuCommand('🔐 打开 Gemini Local MCP Bridge 控制台', openConfigModal);
    GM_registerMenuCommand('🔄 立即同步当前会话 ID', () => syncSession(true));
  }

  syncSession(true);
  setInterval(() => syncSession(false), 2000);
  setInterval(pollTasksOnce, 900);

  // 恢复因「跨设备手机远程派单」触发自动 reload 同步后暂存的唤醒单
  (async function resumePendingRemoteSyncWakeup() {
    let raw = null;
    try {
      raw = sessionStorage.getItem(SESSION_KEY_REMOTE_SYNC_WAKEUP);
      if (raw) sessionStorage.removeItem(SESSION_KEY_REMOTE_SYNC_WAKEUP);
    } catch {
      return;
    }
    if (!raw) return;
    try {
      const saved = JSON.parse(raw);
      if (!saved || !saved.task || Date.now() - Number(saved.savedAt || 0) > 90000) {
        return;
      }
      const waitStart = Date.now();
      while (Date.now() - waitStart < 25000) {
        if (getEditorBox() && !isGenerating()) break;
        await sleep(400);
      }
      await sleep(1200);
      const expectedReloadCid = String(
        saved.cid || (saved.task && saved.task.target_conversation_id) || ''
      ).trim();
      const actualReloadCid = getConversationId();
      if (expectedReloadCid && actualReloadCid !== expectedReloadCid) {
        const tid = String(saved.task.task_id || saved.task.id || '');
        if (tid) {
          await completeTask(
            tid,
            'failed',
            {
              error: 'conversation_id_mismatch_after_reload',
              expected_cid: expectedReloadCid,
              actual_cid: actualReloadCid || '',
            },
            saved.targetSlot || 'harness'
          ).catch(() => {});
        }
        setPillStatus('重载后会话不匹配，已中止', '#ef4444');
        showToast(
          `重载恢复中止：当前会话 (${(actualReloadCid || '未知').slice(0, 8)}) 与目标会话 (${expectedReloadCid.slice(0, 8)}) 不一致，未发送汇报。`,
          'warn',
          5000
        );
        return;
      }
      if (taskRunning) return;
      taskRunning = true;
      try {
        await runContinueTurnTask(saved.task, saved.targetSlot || 'harness', { afterRemoteReload: true });
      } catch (err) {
        const msg = String(err && err.message ? err.message : err);
        const tid = String(saved.task.task_id || saved.task.id || '');
        if (tid) {
          await completeTask(tid, 'failed', { error: msg }, saved.targetSlot || 'harness').catch(() => {});
        }
      } finally {
        taskRunning = false;
        setTimeout(updatePill, 2000);
      }
    } catch {}
  })();
})();
