// 听记 · 前端公共工具函数（无构建步骤，直接挂全局，各页面在对应 JS 前引入）

// S2: 可选 LAN 访问令牌。首次以 ?token=xxx 打开时存入 localStorage 并清掉 URL 上的
// token；之后所有 fetch 自动带 X-Tingji-Token 头（服务端开 lan_token 时校验，本机免登录）。
(function () {
  try {
    const p = new URLSearchParams(location.search);
    const t = p.get('token');
    if (t) {
      localStorage.setItem('tingji_lan_token', t);
      p.delete('token');
      const qs = p.toString();
      history.replaceState(null, '', location.pathname + (qs ? '?' + qs : ''));
    }
  } catch (e) { /* localStorage 不可用时忽略 */ }
  const tok = (() => { try { return localStorage.getItem('tingji_lan_token'); } catch (e) { return null; } })();
  if (tok) {
    const _fetch = window.fetch;
    window.fetch = function (input, init) {
      init = init || {};
      const headers = new Headers(init.headers || {});
      if (!headers.has('X-Tingji-Token')) headers.set('X-Tingji-Token', tok);
      init.headers = headers;
      return _fetch.call(this, input, init);
    };
    window.__tingjiLanToken = tok;  // 供 live.js 给 WS URL 拼令牌
  }
})();

function escapeHtml(s) {
  return String(s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}

// marked.parse 输出的 XSS 加固。约定：所有 marked.parse 的输入都先 escapeHtml，
// 这会消灭一切原始 <tag>，所以 marked 只能产出它自己那几种标签（a/em/code/…），
// 不可能注入 <script> 或 on* 事件属性。唯一残留的攻击面是 markdown 链接/图片
// URL 里的危险协议，如 `[x](javascript:alert(1))` → `<a href="javascript:…">`。
// 这里在 marked 输出后用 DOMParser（text/html 不执行脚本/不加载图片）把
// href/src 里的 javascript:/vbscript:/data: 协议删掉。控制字符（浏览器解析
// URL 前会剥掉 \t\r\n）也一并剥除后再判定，避免 `java\tscript:` 绕过。
function sanitizeMdHtml(html) {
  try {
    const doc = new DOMParser().parseFromString(html, 'text/html');
    doc.querySelectorAll('a[href], img[src]').forEach(el => {
      const attr = el.tagName === 'A' ? 'href' : 'src';
      if (!el.hasAttribute(attr)) return;
      const v = el.getAttribute(attr).replace(/[\t\r\n]/g, '').trim();
      if (/^(javascript|vbscript|data):/i.test(v)) el.removeAttribute(attr);
    });
    return doc.body.innerHTML;
  } catch (e) {
    return html;
  }
}

function fmtDate(iso) {
  if (!iso) return '--';
  const d = new Date(iso);
  if (isNaN(d)) return iso;
  const pad = n => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

function statusLabel(s) {
  return {
    pending: '排队中', converting: '正在转换音频', asr_running: '正在转写', asr_done: '待整理',
    live_recording: '实时中', llm_polishing: '逐字稿整理中', llm_summarizing: '正在生成纪要',
    llm_topics: '正在整理议题', done: '已完成', error: '失败',
  }[s] || s;
}

function canResumeMinutes(m) {
  if (m.status === 'done' && m.polish_retry && !m.summary_stale) return true;
  return m.status === 'error' && !m.live_text_missing &&
    ['llm_summarizing', 'llm_topics', 'llm_polishing'].includes(m.failed_stage);
}

// 进度分母是全部分段，分子包含已保留原文的段，不将当前请求计为已处理。
function meetingStatus(m) {
  if (m.status === 'live_recording') {
    if (m.live_saving) return { label: '正在保存录音', detail: '', style: 'pending' };
    if (m.live_disconnected) return { label: '录制中断', detail: '等待重连，当前未录制', style: 'error' };
    if (m.live_paused) return { label: '录音已暂停', detail: m.checkpoint_failed ? '录音暂存失败' : '', style: 'pending' };
    return { label: '录制中', detail: m.checkpoint_failed ? '录音暂存失败' : '', style: 'live_recording' };
  }
  const polishing = m.status === 'llm_polishing';
  const ready = (polishing || m.status === 'llm_topics') && m.summary_ready && !m.live_minutes_draft;
  const p = m.polish_progress;
  let label = statusLabel(m.status);
  if (polishing && p?.total > 0) label += ` ${p.completed}/${p.total}`;
  const notes = ready ? [label] : [];
  if (m.live_text_missing) return { label: '录音已保存', detail: '转写失败，请重试识别', style: 'error' };
  const mp = m.minutes_progress;
  if (canResumeMinutes(m)) {
    if (m.status === 'done') {
      return { label: '纪要已生成', detail: (p?.retained || 1) + ' 段整理版待重试', style: 'pending' };
    }
    if (m.summary_ready && m.failed_stage !== 'llm_summarizing') {
      return { label: '纪要已生成', detail: m.failed_stage === 'llm_polishing' ? '整理版待重试' : '议题待重试', style: 'pending' };
    }
    const detail = mp?.stage === 'extract' && mp.completed < mp.total
      ? '第 ' + (mp.completed + 1) + '/' + mp.total + ' 段纪要待重试'
      : (mp?.stage === 'merge' ? '纪要合并待重试' : '纪要生成失败');
    return { label: m.refinement_warning ? '已保存实时字幕' : '转写已完成', detail, style: 'pending' };
  }
  if (m.status === 'llm_summarizing' && mp) {
    const detail = mp.stage === 'extract' ? '纪要已整理 ' + mp.completed + '/' + mp.total + ' 段'
      : (mp.stage === 'merge' ? '正在合并纪要' : '正在生成纪要');
    return { label: m.refinement_warning ? '已保存实时字幕' : '转写已完成', detail, style: 'pending' };
  }
  if ((ready || m.status === 'done') && m.minutes_review_count > 0) {
    notes.push(m.minutes_review_count + ' 项待核对');
    if (m.status === 'done') label = '纪要已生成';
  }
  if (m.refinement_warning) notes.push('使用实时字幕');
  if (m.live_interrupted) notes.push('已恢复中断前录音');
  else if (m.recording_gaps?.length) notes.push('录制曾中断');
  if ((polishing || m.status === 'done') && p?.retained > 0) {
    notes.push(`${p.retained} 段保留原文`);
  }
  return {
    label: ready ? '纪要已生成' : label,
    detail: notes.join(' · '),
    style: ready ? 'done' : m.status,
  };
}

// §7: "处理中"状态集合收敛到一处（app.js / meeting.js 原各声明一份且内容不一，
// app.js 那份还漏了 live_recording）。
const PROCESSING_STATUSES = ['pending', 'converting', 'asr_running', 'live_recording', 'llm_polishing', 'llm_summarizing', 'llm_topics'];
function isProcessingStatus(s) { return PROCESSING_STATUSES.includes(s); }

// === U3/U4：统一的模态栈焦点管理 + 惰性背景 + 消息对话框 + 剪贴板工具 ===
// 各页在底部放一个 #msg-modal；common.js 统一管模态栈、Tab 循环、Esc 只关顶层。
const _modalStack = [];

function _setBackgroundInert(on) {
  const roots = document.querySelectorAll('body > header, body > main, body > .home-scroll, body > .audio-bar');
  roots.forEach(node => {
    if (on) {
      node.setAttribute('inert', '');
      node.setAttribute('aria-hidden', 'true');
    } else {
      node.removeAttribute('inert');
      node.removeAttribute('aria-hidden');
    }
  });
}

function _modalFocusables(el) {
  return Array.from(el.querySelectorAll(
    'input:not([disabled]),textarea:not([disabled]),select:not([disabled]),button:not([disabled]),a[href],[tabindex]:not([tabindex="-1"])'
  )).filter(e => e.offsetParent !== null);
}

function openModal(el, opts) {
  if (!el) return;
  opts = opts || {};
  const existingIdx = _modalStack.findIndex(item => item.el === el);
  if (existingIdx >= 0) {
    _modalStack.splice(existingIdx, 1);
  }
  const entry = {
    el,
    lastFocus: document.activeElement,
    onEsc: typeof opts.onEsc === 'function' ? opts.onEsc : null,
  };
  _modalStack.push(entry);

  el.setAttribute('role', 'dialog');
  el.setAttribute('aria-modal', 'true');
  el.classList.remove('hidden');
  el.setAttribute('aria-hidden', 'false');
  _setBackgroundInert(true);

  if (el._modalTrap) el.removeEventListener('keydown', el._modalTrap);
  const trap = (e) => {
    if (e.key !== 'Tab') return;
    const f = _modalFocusables(el);
    if (!f.length) return;
    const first = f[0], last = f[f.length - 1];
    if (e.shiftKey && (document.activeElement === first || !el.contains(document.activeElement))) {
      e.preventDefault();
      last.focus();
    } else if (!e.shiftKey && (document.activeElement === last || !el.contains(document.activeElement))) {
      e.preventDefault();
      first.focus();
    }
  };
  el._modalTrap = trap;
  el.addEventListener('keydown', trap);
  setTimeout(() => {
    const t = opts.focus ? el.querySelector(opts.focus) : null;
    const target = t || _modalFocusables(el)[0] || el;
    if (target && target.focus) target.focus();
  }, 0);
}

function closeModal(el) {
  if (!el) return;
  const idx = _modalStack.findIndex(item => item.el === el);
  const entry = idx >= 0 ? _modalStack.splice(idx, 1)[0] : null;
  el.classList.add('hidden');
  el.setAttribute('aria-hidden', 'true');
  if (el._modalTrap) {
    el.removeEventListener('keydown', el._modalTrap);
    el._modalTrap = null;
  }
  if (_modalStack.length === 0) {
    _setBackgroundInert(false);
    const lf = entry && entry.lastFocus;
    if (lf && lf.focus && document.contains(lf)) {
      try { lf.focus(); } catch (e) {}
    }
  } else {
    const lf = entry && entry.lastFocus;
    const top = _modalStack[_modalStack.length - 1].el;
    if (lf && lf.focus && top.contains(lf)) {
      try { lf.focus(); } catch (e) {}
    } else {
      const f = _modalFocusables(top)[0];
      if (f && f.focus) { try { f.focus(); } catch (e) {} }
    }
  }
}

let _lastOpenedPopoverTrigger = null;
function closeAllPopovers(restoreFocus) {
  let closedAny = false;
  document.querySelectorAll('.chrome-popover').forEach(m => {
    if (!m.classList.contains('hidden')) {
      m.classList.add('hidden');
      closedAny = true;
    }
  });
  document.querySelectorAll('[data-menu-toggle]').forEach(b => b.setAttribute('aria-expanded', 'false'));
  if (closedAny && restoreFocus && _lastOpenedPopoverTrigger && _lastOpenedPopoverTrigger.focus) {
    try { _lastOpenedPopoverTrigger.focus(); } catch (e) {}
  }
  if (closedAny) _lastOpenedPopoverTrigger = null;
  return closedAny;
}

document.addEventListener('keydown', (e) => {
  if (e.key !== 'Escape') return;
  if (_modalStack.length > 0) {
    e.preventDefault();
    e.stopImmediatePropagation();
    const top = _modalStack[_modalStack.length - 1];
    if (top.onEsc) top.onEsc();
    else closeModal(top.el);
    return;
  }
  if (closeAllPopovers(true)) {
    e.preventDefault();
    e.stopImmediatePropagation();
  }
}, true);

// 统一可靠剪贴板写入 + 页面级非阻断 toast（解决菜单关闭后看不到提示与假成功）
async function copyTextReliable(text) {
  if (!text) return false;
  if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch (e) { /* fall back to execCommand */ }
  }
  try {
    const ta = document.createElement('textarea');
    ta.value = text;
    ta.setAttribute('readonly', '');
    ta.style.cssText = 'position:fixed;top:-9999px;left:-9999px;opacity:0;';
    document.body.appendChild(ta);
    ta.select();
    const ok = document.execCommand('copy');
    ta.remove();
    return !!ok;
  } catch (e) {
    return false;
  }
}

let _toastTimer = null;
function showToast(message, kind) {
  let el = document.getElementById('yaji-toast');
  if (!el) {
    el = document.createElement('div');
    el.id = 'yaji-toast';
    el.className = 'yaji-toast hidden';
    el.setAttribute('role', 'status');
    el.setAttribute('aria-live', 'polite');
    document.body.appendChild(el);
  }
  el.textContent = message;
  el.className = 'yaji-toast' + (kind ? ` yaji-toast-${kind}` : '');
  if (_toastTimer) clearTimeout(_toastTimer);
  _toastTimer = setTimeout(() => {
    el.classList.add('hidden');
    _toastTimer = null;
  }, 2400);
}

function _msgEl() { return document.getElementById('msg-modal'); }

// 用法：await alertDialog('消息'); / const ok = await confirmDialog('确定？');
// / const v = await promptDialog('起名', '默认值');（取消返回 null）
function alertDialog(message, opts) {
  opts = opts || {};
  return new Promise(resolve => {
    const m = _msgEl();
    if (!m) { window.alert(message); return resolve(true); }
    document.getElementById('msg-title').textContent = opts.title || '提示';
    document.getElementById('msg-body').innerHTML = `<p>${escapeHtml(message)}</p>`;
    const actions = document.getElementById('msg-actions');
    actions.innerHTML = `<button class="primary" type="button" id="msg-ok">${escapeHtml(opts.okText || '好的')}</button>`;
    let settled = false;
    const done = () => { if (settled) return; settled = true; actions.innerHTML = ''; closeModal(m); resolve(true); };
    openModal(m, { focus: '#msg-ok', onEsc: done });
    document.getElementById('msg-ok').onclick = done;
    m.onclick = (e) => { if (e.target === m) done(); };
  });
}

function confirmDialog(message, opts) {
  opts = opts || {};
  return new Promise(resolve => {
    const m = _msgEl();
    if (!m) { return resolve(window.confirm(message)); }
    document.getElementById('msg-title').textContent = opts.title || '请确认';
    document.getElementById('msg-body').innerHTML = `<p>${escapeHtml(message)}</p>`;
    const actions = document.getElementById('msg-actions');
    const okCls = opts.danger ? 'danger' : 'primary';
    actions.innerHTML = `<button type="button" id="msg-cancel">${escapeHtml(opts.cancelText || '取消')}</button><button class="${okCls}" type="button" id="msg-ok">${escapeHtml(opts.okText || '确定')}</button>`;
    let settled = false;
    const done = (val) => { if (settled) return; settled = true; actions.innerHTML = ''; closeModal(m); resolve(val); };
    // H05: 破坏性确认默认聚焦「取消」，防回车误删；Esc 只关顶层确认并返回 false
    openModal(m, { focus: opts.danger ? '#msg-cancel' : '#msg-ok', onEsc: () => done(false) });
    document.getElementById('msg-ok').onclick = () => done(true);
    document.getElementById('msg-cancel').onclick = () => done(false);
    m.onclick = (e) => { if (e.target === m) done(false); };
  });
}

function promptDialog(message, defaultValue, opts) {
  opts = opts || {};
  return new Promise(resolve => {
    const m = _msgEl();
    if (!m) {
      const value = window.prompt(message, defaultValue || '');
      if (value === null || !opts.onSubmit) return resolve(value);
      return resolve(opts.onSubmit(value).catch(e => { window.alert(e.message); return null; }));
    }
    document.getElementById('msg-title').textContent = opts.title || '请输入';
    document.getElementById('msg-body').innerHTML = `
      <label for="msg-input" class="hint">${escapeHtml(message)}</label>
      <input id="msg-input" type="text" maxlength="120" style="margin-top:8px">
      <div id="msg-error" class="error hidden" role="alert"></div>`;
    const actions = document.getElementById('msg-actions');
    actions.innerHTML = `<button type="button" id="msg-cancel">取消</button><button class="primary" type="button" id="msg-ok">${escapeHtml(opts.okText || '确定')}</button>`;
    const input = document.getElementById('msg-input');
    const ok = document.getElementById('msg-ok');
    const cancel = document.getElementById('msg-cancel');
    const error = document.getElementById('msg-error');
    input.value = defaultValue || '';
    let settled = false;
    const done = (val) => { if (settled) return; settled = true; actions.innerHTML = ''; closeModal(m); resolve(val); };
    const dismiss = () => { if (!ok.disabled) done(null); };
    openModal(m, { focus: '#msg-input', onEsc: dismiss });
    if (opts.select) input.select();
    ok.onclick = async () => {
      if (settled || ok.disabled) return;
      if (!opts.onSubmit) return done(input.value);
      // 等待写入成功后再关弹窗，失败时保留输入供重试。
      ok.disabled = cancel.disabled = input.readOnly = true;
      ok.textContent = '保存中…';
      error.classList.add('hidden');
      try {
        done(await opts.onSubmit(input.value));
      } catch (e) {
        ok.disabled = cancel.disabled = input.readOnly = false;
        ok.textContent = opts.okText || '确定';
        error.textContent = e.message || '保存失败，请重试';
        error.classList.remove('hidden');
        input.focus();
      }
    };
    cancel.onclick = dismiss;
    m.onclick = (e) => { if (e.target === m) dismiss(); };
    input.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' && !e.isComposing && e.keyCode !== 229) { e.preventDefault(); ok.click(); }
    });
  });
}

// 首页与详情页都传接口返回的原始 ID，中文路径只在请求时编码一次。
function renameMeetingDialog(id, currentTitle) {
  return promptDialog('会议标题（最多 120 字）', currentTitle, {
    title: '重命名会议', okText: '保存', select: true,
    async onSubmit(value) {
      const title = value.trim();
      if (!title) throw new Error('标题不能为空');
      if (title === currentTitle) return null;
      const r = await fetch(`/api/meetings/${encodeURIComponent(id)}/title`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ title }),
        signal: AbortSignal.timeout?.(15000),
      });
      const data = await r.json().catch(() => ({}));
      if (r.status === 404) throw new Error('找不到这场会议，请刷新后重试');
      if (!r.ok || !data.title) throw new Error(data.detail || '标题保存失败，请重试');
      return data.title;
    },
  });
}

// === 跨平台原生无壳融合顶栏与音频桥接（macOS WKWebView / Windows WebView2 共用） ===
(function initYajiNativeBridge() {
  const hasWebKitWin = !!(window.webkit && window.webkit.messageHandlers && window.webkit.messageHandlers.tingjiWindow);
  const hasWebKitAudio = !!(window.webkit && window.webkit.messageHandlers && window.webkit.messageHandlers.tingjiAudio);
  const hasWebView2 = !!(window.chrome && window.chrome.webview && typeof window.chrome.webview.postMessage === 'function');

  const isNativeWindow = !!(window.__tingjiFrameless && (hasWebKitWin || hasWebView2));
  const hasNativeAudio = !!(window.__tingjiNativeAudio && (hasWebKitAudio || hasWebView2));
  const platform = window.__yajiPlatform || (hasWebView2 ? 'win' : (hasWebKitWin || hasWebKitAudio ? 'mac' : 'web'));

  function postWindow(action, extra) {
    if (!isNativeWindow) return;
    const payload = Object.assign({ action }, extra || {});
    try {
      if (hasWebKitWin) {
        window.webkit.messageHandlers.tingjiWindow.postMessage(payload);
      } else if (hasWebView2) {
        window.chrome.webview.postMessage(Object.assign({ channel: 'window' }, payload));
      }
    } catch (e) {}
  }

  function postAudio(payload) {
    if (!hasNativeAudio || !payload) return;
    try {
      if (hasWebKitAudio) {
        window.webkit.messageHandlers.tingjiAudio.postMessage(payload);
      } else if (hasWebView2) {
        window.chrome.webview.postMessage(Object.assign({ channel: 'audio' }, payload));
      }
    } catch (e) {}
  }

  window.yajiBridge = {
    platform,
    isNativeWindow,
    hasNativeAudio,
    postWindow,
    postAudio,
  };

  function markBodyPlatform() {
    if (!isNativeWindow || !document.body) return;
    document.body.classList.add('tingji-native');
    document.body.classList.add(platform === 'win' ? 'yaji-win' : 'yaji-mac');
  }
  markBodyPlatform();

  function injectWinCaptionControls() {
    if (!isNativeWindow || platform !== 'win') return;
    document.querySelectorAll('.top-chrome .chrome-right').forEach((right) => {
      if (right.querySelector('.win-caption-group')) return;
      const group = document.createElement('div');
      group.className = 'win-caption-group native-only';
      group.setAttribute('role', 'group');
      group.setAttribute('aria-label', '窗口控制');
      group.innerHTML =
        '<span class="win-caption-sep" aria-hidden="true"></span>' +
        '<button class="chrome-icon-btn win-cap-btn" data-win-action="minimize" type="button" title="最小化" aria-label="最小化">' +
          '<svg width="11" height="11" viewBox="0 0 12 12" fill="none" stroke="currentColor" stroke-width="1.4"><line x1="2" y1="6" x2="10" y2="6"/></svg>' +
        '</button>' +
        '<button class="chrome-icon-btn win-cap-btn" data-win-action="toggleMaximize" type="button" title="最大化" aria-label="最大化">' +
          '<svg class="win-ico-max" width="11" height="11" viewBox="0 0 12 12" fill="none" stroke="currentColor" stroke-width="1.3"><rect x="2.2" y="2.2" width="7.6" height="7.6" rx="1"/></svg>' +
          '<svg class="win-ico-restore hidden" width="11" height="11" viewBox="0 0 12 12" fill="none" stroke="currentColor" stroke-width="1.3"><rect x="2" y="3.8" width="6.2" height="6.2" rx="0.8"/><path d="M4.2 3.8V2.5A0.8 0.8 0 0 1 5 1.7h4.5a0.8 0.8 0 0 1 0.8 0.8V7a0.8 0.8 0 0 1-0.8 0.8H8.2"/></svg>' +
        '</button>' +
        '<button class="chrome-icon-btn win-cap-btn win-cap-close" data-win-action="close" type="button" title="关闭窗口" aria-label="关闭窗口">' +
          '<svg width="11" height="11" viewBox="0 0 12 12" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round"><line x1="2.5" y1="2.5" x2="9.5" y2="9.5"/><line x1="9.5" y1="2.5" x2="2.5" y2="9.5"/></svg>' +
        '</button>';
      right.appendChild(group);
    });
  }

  function applyWindowState(st) {
    if (!st) return;
    const modeBtn = document.querySelector('[data-win-action="toggleMode"]');
    if (modeBtn) {
      const isComp = st.mode === 'companion';
      modeBtn.title = isComp ? '展开宽屏复盘' : '收窄为右侧伴生栏';
      modeBtn.classList.toggle('active', !isComp);
    }
    const pinBtn = document.querySelector('[data-win-action="togglePin"]');
    if (pinBtn) {
      pinBtn.title = st.pinned ? '已置顶（点击取消）' : '窗口置顶';
      pinBtn.classList.toggle('active', !!st.pinned);
    }
    const maxBtn = document.querySelector('[data-win-action="toggleMaximize"]');
    if (maxBtn) {
      const isMax = !!st.maximized;
      maxBtn.title = isMax ? '还原窗口' : '最大化';
      maxBtn.setAttribute('aria-label', isMax ? '还原窗口' : '最大化');
      const icoMax = maxBtn.querySelector('.win-ico-max');
      const icoRes = maxBtn.querySelector('.win-ico-restore');
      if (icoMax) icoMax.classList.toggle('hidden', isMax);
      if (icoRes) icoRes.classList.toggle('hidden', !isMax);
    }
  }

  window.__onTingjiWindowState = applyWindowState;

  document.addEventListener('DOMContentLoaded', () => {
    markBodyPlatform();
    injectWinCaptionControls();
    if (isNativeWindow) {
      if (window.__tingjiWindowState) applyWindowState(window.__tingjiWindowState);
      postWindow('syncState');
    }

    // macOS 只把空白区范围同步给原生窗口，由窗口直接处理鼠标按下和双击。
    if (window.__yajiNativeDrag && hasWebKitWin) {
      const bar = document.querySelector('.top-chrome');
      const right = bar?.querySelector('.chrome-right');
      const brand = bar?.querySelector('.brand');
      if (right) {
        const update = () => postWindow('dragRegion', {
          left: Math.max(80, brand?.getBoundingClientRect().right || 0),
          right: right.getBoundingClientRect().left,
          width: window.innerWidth
        });
        const resize = new ResizeObserver(update);
        [bar, right, brand].filter(Boolean).forEach(el => resize.observe(el));
        update();
      }
    }
    // Windows 及旧版 macOS 窗口保留消息桥接。
    document.querySelectorAll('.top-chrome').forEach(bar => {
      if (window.__yajiNativeDrag && hasWebKitWin) return;
      bar.addEventListener('mousedown', (e) => {
        if (!isNativeWindow || e.button !== 0 || e.detail > 1) return;
        if (e.target.closest('button, a, input, select, .chrome-menu, .chrome-popover')) return;
        postWindow('startDrag');
      });
      bar.addEventListener('dblclick', (e) => {
        if (!isNativeWindow) return;
        if (e.target.closest('button, a, input, select, .chrome-menu, .chrome-popover')) return;
        postWindow('doubleClickTitlebar');
      });
    });

    // 原生窗口按钮（宽屏切换 / 置顶 / Windows 最小化·最大化·关闭）
    document.querySelectorAll('[data-win-action]').forEach(btn => {
      btn.addEventListener('click', (e) => {
        e.stopPropagation();
        closeAllPopovers(false);
        postWindow(btn.dataset.winAction);
      });
    });

    // 通用 ··· 下拉菜单切换、aria-expanded 同步与点击外部关闭
    document.querySelectorAll('[data-menu-toggle]').forEach(btn => {
      btn.setAttribute('aria-expanded', 'false');
      if (btn.dataset.menuToggle) btn.setAttribute('aria-controls', btn.dataset.menuToggle);
      btn.addEventListener('click', (e) => {
        e.stopPropagation();
        const menu = document.getElementById(btn.dataset.menuToggle);
        if (!menu) return;
        const willOpen = menu.classList.contains('hidden');
        closeAllPopovers(false);
        if (willOpen) {
          menu.classList.remove('hidden');
          btn.setAttribute('aria-expanded', 'true');
          _lastOpenedPopoverTrigger = btn;
        }
      });
    });
    document.addEventListener('click', (e) => {
      if (e.target.closest('.chrome-pop-item') || e.target.closest('#export-btn')) {
        closeAllPopovers(false);
        return;
      }
      if (!e.target.closest('.chrome-popover') && !e.target.closest('[data-menu-toggle]')) {
        closeAllPopovers(false);
      }
    });
  });
})();

// 实时页和详情页共用同一份按录音时间排列的片段。
function segmentClock(ms) {
  const secs = Math.max(0, Math.floor(ms / 1000));
  const two = v => String(v).padStart(2, '0');
  const hours = Math.floor(secs / 3600);
  return (hours ? hours + ':' : '') + two(Math.floor(secs / 60) % 60) + ':' + two(secs % 60);
}

function segmentRange(row) {
  return segmentClock(row.start_ms) + ' – ' + segmentClock(row.end_ms);
}

function segmentMarkup(row, canRetry = false) {
  const ready = row.status === 'ready';
  const title = ready ? row.topic : row.status === 'generating' ? '正在生成小结…'
    : row.status === 'failed' ? '小结暂未生成，已保留字幕' : '等待生成小结';
  const retry = !ready && canRetry ? '<button type="button" class="mini" data-retry="' + Number(row.id) + '">补生成</button>' : '';
  const items = row.points?.length ? '<ul>' + row.points.map(p => '<li>' + escapeHtml(p) + '</li>').join('') + '</ul>' : '';
  return '<section class="segment-row"><div class="segment-heading">' +
    '<button type="button" class="segment-time" title="定位这段发言" data-start="' + Number(row.start_ms) + '">' +
    segmentRange(row) + '</button><strong>' + escapeHtml(title) + '</strong>' + retry + '</div>' + items + '</section>';
}
