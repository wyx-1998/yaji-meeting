const dropzone = document.getElementById('dropzone');
const fileInput = document.getElementById('file-input');
const submitBtn = document.getElementById('submit-btn');
const errorEl = document.getElementById('error');
const historyList = document.getElementById('history');
const queueEl = document.getElementById('queue');

// U1: 批量上传队列。每个 item = {file, title, status, taskId, meetingId, el}
// status: queued | uploading | processing | done | error
let queue = [];

dropzone.addEventListener('click', () => fileInput.click());
// U2: 键盘可达 —— div 模拟按钮，Enter/Space 触发文件选择
dropzone.addEventListener('keydown', e => {
  if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); fileInput.click(); }
});
dropzone.addEventListener('dragover', e => { e.preventDefault(); dropzone.classList.add('dragover'); });
dropzone.addEventListener('dragleave', () => dropzone.classList.remove('dragover'));
dropzone.addEventListener('drop', e => {
  e.preventDefault();
  dropzone.classList.remove('dragover');
  if (e.dataTransfer.files.length) addFiles(e.dataTransfer.files);
});
fileInput.addEventListener('change', () => { if (fileInput.files.length) addFiles(fileInput.files); fileInput.value = ''; });

function defaultTitle(name) {
  return (name.replace(/\.[^.]+$/, '').slice(0, 60) || name).trim() || name;
}

function addFiles(fileList) {
  let added = 0;
  for (const f of fileList) {
    // dedupe by name+size
    if (queue.some(q => q.file.name === f.name && q.file.size === f.size)) continue;
    queue.push({ file: f, title: defaultTitle(f.name), status: 'queued', taskId: null, meetingId: null, el: null });
    added++;
  }
  errorEl.classList.add('hidden');
  renderQueue();
  updateSubmit();
}

function renderQueue() {
  queueEl.innerHTML = '';
  queue.forEach((item, i) => queueEl.appendChild(buildQueueRow(item, i)));
  queueEl.classList.toggle('hidden', queue.length === 0);
}

function buildQueueRow(item, i) {
  const li = document.createElement('li');
  li.className = `queue-item q-${item.status}`;
  const locked = item.status !== 'queued' && item.status !== 'error';
  const sizeMb = (item.file.size / 1024 / 1024).toFixed(1);
  li.innerHTML = `
    <div class="q-main">
      <span class="q-name" title="${escapeHtml(item.file.name)}">${escapeHtml(item.file.name)} <span class="q-size">${sizeMb} MB</span></span>
      <input class="q-title" type="text" maxlength="120" value="${escapeHtml(item.title)}" ${locked ? 'disabled' : ''} aria-label="会议标题">
    </div>
    <div class="q-side">
      <span class="q-status"></span>
      <a class="q-open mini hidden" href="#">打开</a>
      ${item.status === 'queued' ? '<button class="mini q-remove" type="button">移除</button>' : ''}
      ${item.status === 'error' ? '<button class="mini q-retry" type="button">重试</button>' : ''}
    </div>`;
  const titleInput = li.querySelector('.q-title');
  titleInput.addEventListener('input', () => { item.title = titleInput.value; });
  const removeBtn = li.querySelector('.q-remove');
  if (removeBtn) removeBtn.addEventListener('click', () => {
    queue = queue.filter(q => q !== item);
    renderQueue();
    updateSubmit();
  });
  const retryBtn = li.querySelector('.q-retry');
  if (retryBtn) retryBtn.addEventListener('click', () => {
    item.status = 'queued';
    renderQueue();
    updateSubmit();
  });
  item.el = li;
  setRowStatus(item);
  return li;
}

function setRowStatus(item) {
  if (!item.el) return;
  const s = item.el.querySelector('.q-status');
  const open = item.el.querySelector('.q-open');
  const side = item.el.querySelector('.q-side');
  const map = {
    queued: () => { s.textContent = '待开始'; s.className = 'q-status q-tag'; },
    uploading: () => { s.textContent = '上传中…'; s.className = 'q-status q-tag q-tag-busy'; },
    processing: (pct, step) => { s.textContent = (step || '处理中') + (pct != null ? ` ${pct}%` : ''); s.className = 'q-status q-tag q-tag-busy'; },
    done: () => { s.textContent = '完成，可校对'; s.className = 'q-status q-tag q-tag-ok'; },
    error: (_pct, _step, msg) => { s.textContent = '失败：' + (msg || '上传或处理失败'); s.className = 'q-status q-tag q-tag-err'; },
  };
  (map[item.status] || map.queued)(item._pct, item._step, item._msg);
  if (item.meetingId && (item.status === 'done' || item.status === 'processing')) {
    open.href = `/m/${item.meetingId}`;
    open.classList.remove('hidden');
  } else {
    open.classList.add('hidden');
  }
  if (side) {
    side.querySelectorAll('.q-remove, .q-retry').forEach(b => b.remove());
    if (item.status === 'queued' || item.status === 'error') {
      if (item.status === 'error') {
        const retryBtn = document.createElement('button');
        retryBtn.className = 'mini q-retry';
        retryBtn.type = 'button';
        retryBtn.textContent = '重试';
        retryBtn.addEventListener('click', () => {
          item.status = 'queued';
          item._msg = '';
          setRowStatus(item);
          const ti = item.el.querySelector('.q-title');
          if (ti) ti.disabled = false;
          updateSubmit();
        });
        side.appendChild(retryBtn);
      }
      const removeBtn = document.createElement('button');
      removeBtn.className = 'mini q-remove';
      removeBtn.type = 'button';
      removeBtn.textContent = '移除';
      removeBtn.addEventListener('click', () => {
        queue = queue.filter(q => q !== item);
        renderQueue();
        updateSubmit();
      });
      side.appendChild(removeBtn);
    }
  }
  item.el.className = `queue-item q-${item.status}`;
}

function updateSubmit() {
  const anyQueued = queue.some(q => q.status === 'queued');
  const anyBusy = queue.some(q => q.status === 'uploading' || q.status === 'processing');
  const anyError = queue.some(q => q.status === 'error');
  if (anyQueued) {
    submitBtn.disabled = false;
    submitBtn.textContent = '开始转录';
  } else if (anyBusy) {
    submitBtn.disabled = true;
    submitBtn.textContent = '处理中…';
  } else if (anyError) {
    submitBtn.disabled = false;
    submitBtn.textContent = '重试失败项';
  } else if (queue.length) {
    submitBtn.disabled = true;
    submitBtn.textContent = '已完成';
  } else {
    submitBtn.disabled = true;
    submitBtn.textContent = '开始转录';
  }
}

submitBtn.addEventListener('click', startUploadAll);

async function startUploadAll() {
  errorEl.classList.add('hidden');
  let items = queue.filter(q => q.status === 'queued');
  if (!items.length) {
    items = queue.filter(q => q.status === 'error');
    items.forEach(it => { it.status = 'queued'; it._msg = ''; });
  }
  if (!items.length) return;
  for (const item of items) {
    item.status = 'uploading'; setRowStatus(item);
    item.el.querySelector('.q-title').disabled = true;
  }
  updateSubmit();
  await Promise.all(items.map(uploadOne));
  updateSubmit();
}

async function uploadOne(item) {
  const fd = new FormData();
  fd.append('audio', item.file);
  fd.append('title', (item.title || defaultTitle(item.file.name)).trim() || item.file.name);
  try {
    const r = await fetch('/api/upload', { method: 'POST', body: fd });
    if (!r.ok) {
      const err = await r.json().catch(() => ({ detail: r.statusText }));
      throw new Error(err.detail || '上传失败');
    }
    const { task_id, meeting_id } = await r.json();
    item.taskId = task_id;
    item.meetingId = meeting_id;
    item.status = 'processing';
    setRowStatus(item);
    pollTask(item);
    loadHistory();
  } catch (e) {
    item.status = 'error'; item._msg = e.message;
    setRowStatus(item);
    item.el.querySelector('.q-title').disabled = false;
    showError(`${item.file.name}：${e.message}`);
  }
}

function pollTask(item) {
  const timer = setInterval(async () => {
    try {
      const r = await fetch(`/api/tasks/${item.taskId}`);
      if (!r.ok) throw new Error('任务查询失败');
      const s = await r.json();
      item._pct = s.progress; item._step = s.step || statusLabel(s.status);
      if (s.status === 'done' || s.status === 'asr_done') {
        clearInterval(timer);
        item.status = 'done'; item._pct = 100;
        setRowStatus(item);
        updateSubmit();
        loadHistory();  // 完成后刷新首页历史列表
      } else if (s.status === 'error') {
        clearInterval(timer);
        item.status = 'error'; item._msg = s.error || '处理失败';
        setRowStatus(item);
        item.el.querySelector('.q-title').disabled = false;
        updateSubmit();
      } else {
        setRowStatus(item);
      }
    } catch (e) {
      // B2: 网络瞬断不致命——保留行，标错并允许重试
      clearInterval(timer);
      item.status = 'error'; item._msg = '网络中断，可重试';
      setRowStatus(item);
      item.el.querySelector('.q-title').disabled = false;
      updateSubmit();
    }
  }, 2000);
}

function showError(msg) {
  errorEl.textContent = msg;
  errorEl.classList.remove('hidden');
}

let allMeetings = [];
let historyLoadedOnce = false;
let historyLoadError = '';
const activeTags = new Set();
let historyTimer = null;
let historyRequest = 0;
let historyPollFails = 0;

function scheduleHistoryPoll() {
  clearTimeout(historyTimer);
  if (document.hidden || !allMeetings.some(m => isProcessingStatus(m.status))) return;
  const delay = Math.min(3000 * (2 ** historyPollFails), 30000);
  historyTimer = setTimeout(() => loadHistory({ progressOnly: true }), delay);
}

// 轮询只更新处理进度，保留行节点、焦点和正在编辑的标题与标签。
function updateHistoryProgress(data) {
  const byId = new Map(data.map(m => [m.id, m]));
  const rows = new Map([...historyList.querySelectorAll('li[data-id]')].map(li => [li.dataset.id, li]));
  for (const m of allMeetings) {
    const latest = byId.get(m.id);
    if (!latest) continue;
    if (!isProcessingStatus(m.status) && m.status === latest.status) continue;
    for (const key of ['status', 'duration_ms', 'spk_count', 'summary_ready', 'live_minutes_draft', 'live_saving', 'live_paused', 'live_text_missing', 'live_disconnected', 'refinement_warning', 'checkpoint_failed', 'live_interrupted', 'recording_gaps', 'polish_progress', 'failed_stage', 'minutes_progress', 'minutes_review_count', 'polish_retry', 'summary_stale']) {
      m[key] = latest[key];
    }
    const row = rows.get(m.id);
    if (row) updateRowStatus(row, m);
  }
  // 其他窗口删除正在处理的会议后，避免对已移除的行持续轮询。
  if (allMeetings.some(m => !byId.has(m.id))) {
    allMeetings = allMeetings.filter(m => byId.has(m.id));
    renderTagFilter();
    renderHistory();
  }
}

async function loadHistory({ progressOnly = false } = {}) {
  clearTimeout(historyTimer);
  const request = ++historyRequest;
  if (!historyLoadedOnce) {
    historyList.innerHTML = '<li class="empty">正在加载会议列表…</li>';
  }
  try {
    const r = await fetch('/api/meetings', { cache: 'no-store', signal: AbortSignal.timeout?.(15000) });
    const data = await r.json().catch(() => null);
    if (request !== historyRequest) return;
    if (!r.ok || !Array.isArray(data)) {
      const detail = (data && data.detail) ? data.detail : `HTTP ${r.status}`;
      throw new Error(detail);
    }
    historyPollFails = 0;
    if (progressOnly) {
      updateHistoryProgress(data);
      return;
    }
    allMeetings = data;
    historyLoadedOnce = true;
    historyLoadError = '';
    renderTagFilter();
    renderHistory();
  } catch (e) {
    if (request !== historyRequest) return;
    if (progressOnly) {
      historyPollFails = Math.min(historyPollFails + 1, 4);
      if (historyPollFails === 2) showToast('进度更新暂时中断，正在重试', 'error');
      return;
    }
    historyLoadError = e.message || '网络异常';
    if (!historyLoadedOnce || !allMeetings.length) {
      historyList.innerHTML = `<li class="empty"><span>会议列表加载失败（${escapeHtml(historyLoadError)}）</span><button id="history-retry-btn" class="mini primary" type="button">重新加载</button></li>`;
      const rb = document.getElementById('history-retry-btn');
      if (rb) rb.addEventListener('click', loadHistory);
    } else {
      showToast('刷新会议列表失败：' + historyLoadError, 'error');
    }
  } finally {
    if (request === historyRequest) scheduleHistoryPoll();
  }
}

function allTagList() {
  const s = new Set();
  for (const m of allMeetings) (m.tags || []).forEach(t => s.add(t));
  return [...s].sort((a, b) => a.localeCompare(b, 'zh'));
}

function renderTagFilter(restoreTagFocus) {
  const bar = document.getElementById('tag-filter');
  const tags = allTagList();
  if (!tags.length) { bar.classList.add('hidden'); bar.innerHTML = ''; return; }
  bar.classList.remove('hidden');
  let html = '<span class="tf-label">按标签筛选</span>';
  const allActive = activeTags.size === 0;
  html += `<button class="tag-chip${allActive ? ' active' : ''}" type="button" aria-pressed="${allActive}" data-tag="">全部</button>`;
  for (const t of tags) {
    const on = activeTags.has(t);
    html += `<button class="tag-chip${on ? ' active' : ''}" type="button" aria-pressed="${on}" data-tag="${escapeHtml(t)}">${escapeHtml(t)}</button>`;
  }
  bar.innerHTML = html;
  bar.querySelectorAll('.tag-chip').forEach(c => {
    c.addEventListener('click', () => {
      const t = c.dataset.tag;
      if (t === '') activeTags.clear();
      else if (activeTags.has(t)) activeTags.delete(t);
      else activeTags.add(t);
      renderTagFilter(t);
      renderHistory();
    });
  });
  if (restoreTagFocus !== undefined) {
    const target = [...bar.querySelectorAll('.tag-chip')].find(b => b.dataset.tag === restoreTagFocus);
    if (target) target.focus();
  }
}

let historyKeyword = '';
const historySearchInput = document.getElementById('history-search');
const historySearchClear = document.getElementById('history-search-clear');
function syncSearchClearBtn() {
  if (historySearchClear && historySearchInput) {
    historySearchClear.classList.toggle('hidden', !historySearchInput.value);
  }
}
if (historySearchInput) {
  historySearchInput.addEventListener('input', () => {
    historyKeyword = historySearchInput.value.trim().toLowerCase();
    syncSearchClearBtn();
    renderHistory();
  });
  historySearchInput.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && historySearchInput.value) {
      e.preventDefault();
      e.stopPropagation();
      historySearchInput.value = '';
      historyKeyword = '';
      syncSearchClearBtn();
      renderHistory();
    }
  });
}
if (historySearchClear && historySearchInput) {
  historySearchClear.addEventListener('click', () => {
    historySearchInput.value = '';
    historyKeyword = '';
    syncSearchClearBtn();
    renderHistory();
    historySearchInput.focus();
  });
}

function renderHistory() {
  let items = activeTags.size === 0
    ? allMeetings
    : allMeetings.filter(m => (m.tags || []).some(t => activeTags.has(t)));
  if (historyKeyword) {
    items = items.filter(m =>
      (m.title || '').toLowerCase().includes(historyKeyword) ||
      (m.tags || []).some(t => t.toLowerCase().includes(historyKeyword))
    );
  }
  historyList.innerHTML = '';
  if (!allMeetings.length) {
    historyList.innerHTML = '<li class="empty">暂无会议记录，点击上方「开始实时记录」或拖入录音开始</li>';
    return;
  }
  if (!items.length) {
    historyList.innerHTML = '<li class="empty">没有匹配的会议记录</li>';
    return;
  }
  for (const m of items) historyList.appendChild(buildRow(m));
}

function updateRowStatus(row, m) {
  const { label, detail, style } = meetingStatus(m);
  const badge = row.querySelector('.status-badge');
  const note = row.querySelector('.history-progress');
  if (badge.textContent !== label) badge.textContent = label;
  badge.className = `badge status-badge status-${style}`;
  if (note.textContent !== detail) note.textContent = detail;
  note.classList.toggle('hidden', !detail);
  const resume = row.querySelector('[data-act="resume"]');
  resume.classList.toggle('hidden', !canResumeMinutes(m));
  resume.textContent = m.polish_retry && m.status === 'done' ? '补齐整理版' : '继续整理';
  const duration = row.querySelector('.duration');
  const speakers = row.querySelector('.speaker-count');
  const nextDuration = fmtDuration(m.duration_ms);
  const nextSpeakers = `${m.spk_count || 0} 人`;
  if (duration.textContent !== nextDuration) duration.textContent = nextDuration;
  if (speakers.textContent !== nextSpeakers) speakers.textContent = nextSpeakers;
}

function buildRow(m) {
  const li = document.createElement('li');
  li.dataset.id = m.id;
  li.tabIndex = 0;             // U2: 历史行键盘可达
  li.setAttribute('role', 'link');
  li.setAttribute('aria-label', `打开会议 ${m.title}`);
  const tags = m.tags || [];
  const tagsHtml = tags.map(t =>
    `<button class="tag-chip sm" type="button" data-tag="${escapeHtml(t)}">${escapeHtml(t)}</button>`).join('');
  const sourceBadge = m.source === 'live' ? '<span class="source-badge">实时</span>' : '';
  li.innerHTML = `
    <div class="hmain">
      <div class="hmain-title-row">
        <a class="title" href="/m/${encodeURIComponent(m.id)}" title="${escapeHtml(m.title)}">${escapeHtml(m.title)}</a>
        ${sourceBadge}
      </div>
      <div class="meta">${fmtDate(m.created_at)}<span class="sep">·</span><span class="duration"></span><span class="sep">·</span><span class="speaker-count"></span></div>
      <div class="htags ${tags.length ? '' : 'hidden'}">${tagsHtml}</div>
    </div>
    <div class="hside">
      <div class="history-status" aria-live="polite" aria-atomic="true">
        <span class="status-badge"></span>
        <span class="history-progress"></span>
      </div>
      <div class="hactions">
        <button class="mini hact hidden" type="button" data-act="resume">继续整理</button>
        <button class="mini hact" type="button" data-act="rename">改名</button>
        <button class="mini hact" type="button" data-act="tags">标签</button>
        <button class="mini hact hact-del" type="button" data-act="delete">删除</button>
      </div>
    </div>
  `;
  updateRowStatus(li, m);
  li.addEventListener('click', (e) => {
    if (e.target.closest('button, a')) return;
    location.href = `/m/${m.id}`;
  });
  li.addEventListener('keydown', e => {
    // H03: 仅焦点落在行本身时回车进详情；行内操作按钮/标签自行处理回车
    if (e.target !== li) return;
    if (e.key === 'Enter') { e.preventDefault(); location.href = `/m/${m.id}`; }
  });
  li.querySelectorAll('.htags .tag-chip').forEach(c => {
    c.addEventListener('click', e => {
      e.stopPropagation();
      const t = c.dataset.tag;
      if (activeTags.has(t)) activeTags.delete(t); else activeTags.add(t);
      renderTagFilter();
      renderHistory();
    });
  });
  li.querySelectorAll('.hact').forEach(b => {
    b.addEventListener('click', e => {
      e.stopPropagation();
      const act = b.dataset.act;
      if (act === 'resume') resumeMinutes(m, b);
      else if (act === 'rename') openRename(m);
      else if (act === 'tags') openTags(m);
      else if (act === 'delete') openDelete(m);
    });
  });
  return li;
}

async function resumeMinutes(m, button) {
  button.disabled = true;
  try {
    const response = await fetch('/api/meetings/' + encodeURIComponent(m.id) + '/resume', { method: 'POST' });
    const data = await response.json();
    if (!response.ok || (!data.ok && data.reason !== 'already_running')) {
      throw new Error(data.detail || '任务状态已变更，请刷新会议列表');
    }
    await loadHistory();
  } catch (err) {
    showToast(err.message || '恢复失败，请稍后重试', 'error');
  } finally {
    button.disabled = false;
  }
}

async function openRename(m) {
  const title = await renameMeetingDialog(m.id, m.title);
  if (!title) return;
  // 上传任务结束时列表可能已重新加载，按 ID 更新最新的行。
  const current = allMeetings.find(item => item.id === m.id);
  if (current) {
    current.title = title;
    renderHistory();
  }
}

// --- 通用对话框（标签 / 删除 / 回收站）：统一走 common.js 模态栈（H04/H05） ---
const dlgModal = document.getElementById('dlg-modal');
const dlgTitle = document.getElementById('dlg-title');
const dlgBody = document.getElementById('dlg-body');
const dlgActions = document.getElementById('dlg-actions');

let dlgDirty = false;  // 弹窗内是否改过数据：取消/关闭时不刷新列表，保存过才刷
function closeDlg() {
  closeModal(dlgModal);
  dlgBody.innerHTML = '';
  dlgActions.innerHTML = '';
  if (dlgDirty) {
    dlgDirty = false;
    renderTagFilter();
    renderHistory();
  }
}
dlgModal.addEventListener('click', e => { if (e.target === dlgModal) closeDlg(); });

let tagLibrary = [];
let tagUsageCounts = {};

async function fetchTagLibrary() {
  try {
    const r = await fetch('/api/tags');
    if (r.ok) {
      const d = await r.json();
      if (Array.isArray(d.tags)) tagLibrary = d.tags;
      if (d.counts && typeof d.counts === 'object') tagUsageCounts = d.counts;
    }
  } catch {}
}

function sortedLibraryTags() {
  const counts = {};
  for (const m of allMeetings) {
    for (const t of (m.tags || [])) counts[t] = (counts[t] || 0) + 1;
  }
  for (const [k, v] of Object.entries(tagUsageCounts || {})) {
    if (counts[k] === undefined) counts[k] = v;
  }
  const list = tagLibrary.slice();
  list.sort((a, b) => {
    const diff = (counts[b] || 0) - (counts[a] || 0);
    return diff !== 0 ? diff : a.localeCompare(b, 'zh');
  });
  return { list, counts };
}

function openTags(m) {
  dlgTitle.textContent = '管理标签';
  dlgBody.innerHTML = `
    <div class="dlg-tag-sec">
      <div class="dlg-tag-sec-label">当前会议已选</div>
      <div id="dlg-tags" class="dlg-tags"></div>
    </div>
    <div class="dlg-add">
      <input id="dlg-input" type="text" placeholder="搜索已有标签，或输入新建后回车" maxlength="20" autocomplete="off">
      <button id="dlg-add-btn" class="mini" type="button" disabled>添加</button>
    </div>
    <div class="dlg-tag-lib">
      <div class="dlg-tag-lib-head">
        <span class="dlg-tag-sec-label" id="dlg-lib-title">可选标签（单击选中，高频优先）</span>
        <button id="dlg-lib-manage" class="dlg-tag-manage-btn" type="button">整理</button>
      </div>
      <div id="dlg-tag-pool" class="dlg-tag-pool"></div>
    </div>`;
  dlgActions.innerHTML = '<button id="dlg-cancel" type="button">关闭</button>';
  document.getElementById('dlg-cancel').addEventListener('click', closeDlg);

  const input = document.getElementById('dlg-input');
  const addBtn = document.getElementById('dlg-add-btn');
  const manageBtn = document.getElementById('dlg-lib-manage');
  const libTitle = document.getElementById('dlg-lib-title');
  let manageMode = false;
  let busy = false;

  const updateActionBtn = () => {
    const v = input.value.trim();
    const cur = m.tags || [];
    if (!v) {
      addBtn.textContent = '添加';
      addBtn.disabled = true;
      addBtn.classList.remove('primary');
      return;
    }
    if (cur.includes(v)) {
      addBtn.textContent = '已选';
      addBtn.disabled = true;
      addBtn.classList.remove('primary');
      return;
    }
    addBtn.disabled = false;
    if (tagLibrary.includes(v)) {
      addBtn.textContent = '选中';
      addBtn.classList.remove('primary');
    } else {
      addBtn.textContent = '新建';
      addBtn.classList.add('primary');
    }
  };

  const toggleMeetingTag = async (tag) => {
    if (busy) return;
    busy = true;
    try {
      const cur = (m.tags || []).slice();
      const next = cur.includes(tag) ? cur.filter(s => s !== tag) : [...cur, tag];
      await saveTags(m, next);
      if (next.includes(tag) && !tagLibrary.includes(tag)) {
        tagLibrary.push(tag);
      }
      renderAll();
    } finally {
      busy = false;
    }
  };

  const removeFromLibrary = async (tag) => {
    if (busy) return;
    busy = true;
    try {
      const r = await fetch(`/api/tags?name=${encodeURIComponent(tag)}`, { method: 'DELETE' });
      if (r.ok) {
        const d = await r.json();
        if (Array.isArray(d.tags)) tagLibrary = d.tags;
        else tagLibrary = tagLibrary.filter(t => t !== tag);
        if (d.counts) tagUsageCounts = d.counts;
      }
      renderAll();
    } finally {
      busy = false;
    }
  };

  const renderAll = () => {
    const cur = m.tags || [];
    const box = document.getElementById('dlg-tags');
    if (box) {
      box.innerHTML = cur.length
        ? cur.map(t => `<button class="tag-chip sm removable" type="button" data-tag="${escapeHtml(t)}" title="点击移除">${escapeHtml(t)}<span class="x" aria-hidden="true">×</span></button>`).join('')
        : '<span class="he-empty">暂无标签，可从下方点选或输入新建</span>';
      box.querySelectorAll('button.removable').forEach(btn => {
        btn.addEventListener('click', () => toggleMeetingTag(btn.dataset.tag));
      });
    }

    const pool = document.getElementById('dlg-tag-pool');
    if (pool) {
      const kw = input.value.trim().toLowerCase();
      const { list, counts } = sortedLibraryTags();
      const filtered = kw ? list.filter(t => t.toLowerCase().includes(kw)) : list;
      if (filtered.length) {
        pool.innerHTML = filtered.map(t => {
          const selected = cur.includes(t);
          const cnt = counts[t] || 0;
          if (manageMode) {
            return `<button class="tag-chip sm pool manage-del" type="button" data-tag="${escapeHtml(t)}" title="从标签库删除「${escapeHtml(t)}」">${escapeHtml(t)}<span class="x" aria-hidden="true">×</span></button>`;
          }
          const check = selected ? '<span class="tag-check" aria-hidden="true">✓</span>' : '';
          const cntHtml = cnt > 0 ? `<span class="tag-cnt">${cnt}</span>` : '';
          return `<button class="tag-chip sm pool${selected ? ' active' : ''}" type="button" aria-pressed="${selected}" data-tag="${escapeHtml(t)}">${check}${escapeHtml(t)}${cntHtml}</button>`;
        }).join('');
        pool.querySelectorAll('button.pool').forEach(btn => {
          btn.addEventListener('click', () => {
            const t = btn.dataset.tag;
            if (manageMode) removeFromLibrary(t);
            else toggleMeetingTag(t);
          });
        });
      } else if (kw) {
        pool.innerHTML = `<span class="he-empty">标签库中暂无「${escapeHtml(input.value.trim())}」，按回车或点击「新建」即可创建并添加到本会议</span>`;
      } else {
        pool.innerHTML = '<span class="he-empty">标签库为空，可在上方输入新建</span>';
      }
    }

    manageBtn.textContent = manageMode ? '完成' : '整理';
    manageBtn.classList.toggle('active', manageMode);
    libTitle.textContent = manageMode
      ? '整理标签库（点击移除不再需要的备选标签）'
      : '可选标签（单击选中，高频优先）';
    updateActionBtn();
  };

  const submitInput = async () => {
    const v = input.value.trim();
    if (!v || busy) return;
    if ((m.tags || []).includes(v)) {
      input.value = '';
      renderAll();
      return;
    }
    await toggleMeetingTag(v);
    input.value = '';
    renderAll();
    input.focus();
  };

  addBtn.addEventListener('click', submitInput);
  input.addEventListener('input', renderAll);
  input.addEventListener('keydown', e => {
    if (e.key === 'Enter') {
      e.preventDefault();
      submitInput();
    }
  });
  manageBtn.addEventListener('click', () => {
    manageMode = !manageMode;
    renderAll();
  });

  // 先用缓存 + 已有会议标签立即渲染，再异步拉取持久标签库同步
  if (!tagLibrary.length) {
    tagLibrary = allTagList();
  }
  renderAll();
  openModal(dlgModal, { focus: '#dlg-input', onEsc: closeDlg });
  fetchTagLibrary().then(() => {
    if (!dlgModal.classList.contains('hidden')) renderAll();
  });
}

async function saveTags(m, tags) {
  const r = await fetch(`/api/meetings/${m.id}/tags`, {
    method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ tags })
  });
  const d = await r.json();
  if (r.ok) {
    m.tags = d.tags;
    dlgDirty = true;
    renderTagFilter();
  }
}

async function openDelete(m) {
  let trashPath = '';
  try { trashPath = (await fetch('/api/settings').then(r => r.json())).trash_dir || ''; } catch {}
  dlgTitle.textContent = '删除会议';
  dlgBody.innerHTML = `
    <p>确定删除「<b>${escapeHtml(m.title)}</b>」？请选择删除方式：</p>
    <div class="dlg-del-options">
      <label>
        <input type="radio" name="delmode" value="keep" checked>
        <b>移到回收站（保留文件）</b>
        <span class="hint">从列表移除，会议文件移到回收站，可自行取回：<code>${escapeHtml(trashPath)}</code></span>
      </label>
      <label>
        <input type="radio" name="delmode" value="full">
        <b>完全删除</b>
        <span class="hint">永久删除全部文件，不可恢复。</span>
      </label>
    </div>`;
  dlgActions.innerHTML = '<button id="dlg-cancel" type="button">取消</button><button id="dlg-del" type="button" class="danger">删除</button>';
  document.getElementById('dlg-cancel').addEventListener('click', closeDlg);
  const delBtn = document.getElementById('dlg-del');
  delBtn.addEventListener('click', async () => {
    delBtn.disabled = true;
    try {
      const mode = document.querySelector('input[name=delmode]:checked').value;
      const url = `/api/meetings/${m.id}` + (mode === 'keep' ? '?keep=1' : '');
      const r = await fetch(url, { method: 'DELETE' });
      if (r.ok) {
        allMeetings = allMeetings.filter(x => x.id !== m.id);
        dlgDirty = true;
        closeDlg();
      } else {
        const err = await r.json().catch(() => ({}));
        await alertDialog('删除失败：' + (err.detail || `HTTP ${r.status}`));
      }
    } finally {
      delBtn.disabled = false;
    }
  });
  openModal(dlgModal, { focus: '#dlg-cancel', onEsc: closeDlg });
}

// --- 回收站 ---
document.getElementById('trash-btn').addEventListener('click', openTrash);

async function openTrash() {
  dlgTitle.textContent = '回收站';
  dlgBody.innerHTML = '<p class="he-empty">加载中…</p>';
  dlgActions.innerHTML = '<button id="dlg-cancel" type="button">关闭</button>';
  document.getElementById('dlg-cancel').addEventListener('click', closeDlg);
  openModal(dlgModal, { focus: '#dlg-cancel', onEsc: closeDlg });
  await renderTrashList();
}

async function renderTrashList() {
  try {
    const r = await fetch('/api/trash');
    const d = await r.json();
    const items = d.items || [];
    let html = '';
    if (d.trash_dir) html += `<p class="trash-dir">回收站目录：<code>${escapeHtml(d.trash_dir)}</code></p>`;
    if (!items.length) {
      html += '<p class="he-empty">回收站是空的</p>';
    } else {
      html += '<ul class="trash-list">' + items.map(it => `
        <li class="trash-item" data-name="${escapeHtml(it.name)}">
          <div class="hmain">
            <span class="title">${escapeHtml(it.title)}</span>
            <div class="meta">${fmtDate(it.created_at)}<span class="sep">·</span>${statusLabel(it.status)}</div>
          </div>
          <div class="hactions">
            <button class="mini" data-act="restore" type="button">恢复</button>
            <button class="mini hact-del" data-act="del" type="button">彻底删除</button>
          </div>
        </li>`).join('') + '</ul>';
    }
    dlgBody.innerHTML = html;
    dlgBody.querySelectorAll('.trash-item button').forEach(b => {
      b.addEventListener('click', () => {
        const name = b.closest('.trash-item').dataset.name;
        if (b.dataset.act === 'restore') restoreTrash(name);
        else deleteTrash(name);
      });
    });
  } catch (e) {
    dlgBody.innerHTML = `<p class="he-empty">加载失败：${escapeHtml(e.message)}</p>`;
  }
}

async function restoreTrash(name) {
  const r = await fetch(`/api/trash/${encodeURIComponent(name)}/restore`, { method: 'POST' });
  if (r.ok) {
    await renderTrashList();
    loadHistory();
  } else {
    const d = await r.json().catch(() => ({}));
    await alertDialog('恢复失败：' + (d.detail || '未知错误'));
  }
}

let _trashDeleting = false;
async function deleteTrash(name) {
  if (_trashDeleting) return;
  if (!await confirmDialog('彻底删除后无法恢复，确定删除？', { okText: '彻底删除', danger: true })) return;
  _trashDeleting = true;
  try {
    const r = await fetch(`/api/trash/${encodeURIComponent(name)}`, { method: 'DELETE' });
    if (r.ok) {
      await renderTrashList();
    } else {
      const d = await r.json().catch(() => ({}));
      await alertDialog('删除失败：' + (d.detail || '未知错误'));
    }
  } finally {
    _trashDeleting = false;
  }
}

// fmtDate / statusLabel / escapeHtml 见 static/common.js

function fmtDuration(ms) {
  if (!ms) return '--';
  const s = Math.floor(ms / 1000);
  const m = Math.floor(s / 60);
  const sec = s % 60;
  return `${m}:${String(sec).padStart(2,'0')}`;
}

// === settings modal: directory browser + LLM config ===
const settingsBtn = document.getElementById('settings-btn');
const settingsModal = document.getElementById('settings-modal');
let browsePath = '';
let previousDir = null;
let dataDir = '';  // §7: 曾挂 window.__tingjiDataDir，改文件级 let

function closeSettings() {
  closeModal(settingsModal);
}
settingsBtn.addEventListener('click', openSettings);
document.getElementById('settings-close-btn').addEventListener('click', closeSettings);
const settingsCloseTop = document.getElementById('settings-close-top');
if (settingsCloseTop) settingsCloseTop.addEventListener('click', closeSettings);
settingsModal.addEventListener('click', e => { if (e.target === settingsModal) closeSettings(); });

document.querySelectorAll('.stab').forEach(btn => {
  btn.addEventListener('click', () => {
    document.querySelectorAll('.stab').forEach(b => b.classList.remove('active'));
    document.querySelectorAll('.spanel').forEach(p => p.classList.remove('active'));
    btn.classList.add('active');
    btn.scrollIntoView({ behavior: 'smooth', block: 'nearest', inline: 'nearest' });
    document.querySelector(`.spanel[data-spanel="${btn.dataset.stab}"]`).classList.add('active');
    if (btn.dataset.stab === 'dir') loadDir(dataDir || '');
    if (btn.dataset.stab === 'llm') loadLLM();
    if (btn.dataset.stab === 'hotwords') loadHotwords();
    if (btn.dataset.stab === 'templates') loadTemplates();
    if (btn.dataset.stab === 'mcp') loadMcp();
    if (btn.dataset.stab === 'server') { loadAsrStatus(); loadServer(); }
  });
});

async function openSettings() {
  openModal(settingsModal, { focus: '.stab.active', onEsc: closeSettings });
  try {
    const s = await fetch('/api/settings').then(r => r.json());
    dataDir = s.data_dir || '';
  } catch {
    dataDir = '';
  }
  const active = document.querySelector('.stab.active');
  if (active) active.click();
}

// --- data directory browser ---
async function loadDir(path) {
  try {
    const r = await fetch('/api/browse?path=' + encodeURIComponent(path));
    const d = await r.json();
    browsePath = d.path;
    document.getElementById('dir-current').textContent = d.path;
    const wEl = document.getElementById('dir-writable');
    if (!d.exists) { wEl.textContent = '错误: ' + (d.error || '路径不存在'); wEl.style.color = '#b91c1c'; }
    else if (!d.writable) { wEl.textContent = '警告: 不可写'; wEl.style.color = '#b91c1c'; }
    else { wEl.textContent = '可写'; wEl.style.color = '#15803d'; }
    const list = document.getElementById('dir-list');
    list.innerHTML = '';
    if (d.parent !== null && d.parent !== undefined) {
      const li = document.createElement('li');
      li.className = 'dir-item dir-up';
      li.textContent = '.. (返回上级)';
      li.addEventListener('click', () => loadDir(d.parent));
      list.appendChild(li);
    }
    for (const dir of d.dirs) {
      const li = document.createElement('li');
      li.className = 'dir-item';
      li.textContent = dir.name;
      li.addEventListener('click', () => loadDir(dir.path));
      list.appendChild(li);
    }
  } catch (e) {
    document.getElementById('dir-writable').textContent = '加载失败: ' + e.message;
  }
}
document.getElementById('dir-up-btn').addEventListener('click', async () => {
  const r = await fetch('/api/browse?path=' + encodeURIComponent(browsePath));
  const d = await r.json();
  if (d.parent !== null && d.parent !== undefined) loadDir(d.parent);
});
document.getElementById('dir-goto').addEventListener('click', () => {
  const v = document.getElementById('data-dir-input').value.trim();
  if (v) loadDir(v);
});
document.getElementById('dir-select-btn').addEventListener('click', saveDirFromBrowse);
async function saveDirFromBrowse() {
  const r = await fetch('/api/settings', {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({data_dir: browsePath})});
  const d = await r.json();
  const res = document.getElementById('dir-result');
  if (r.ok) {
    previousDir = d.previous_dir;
    res.textContent = '已保存: ' + d.data_dir;
    document.getElementById('dir-migrate-btn').classList.toggle('hidden', !(d.previous_dir && d.previous_dir !== d.data_dir));
    loadHistory();
  } else res.textContent = '错误: ' + (d.detail || '保存失败');
}
document.getElementById('dir-migrate-btn').addEventListener('click', async () => {
  if (!previousDir) return;
  document.getElementById('dir-result').textContent = '迁移中...';
  const r = await fetch('/api/settings/migrate', {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({from_dir: previousDir})});
  const d = await r.json();
  if (r.ok) {
    document.getElementById('dir-result').textContent = `迁移完成: ${d.count} 个会议（${d.to_dir}）`;
    document.getElementById('dir-migrate-btn').classList.add('hidden');
    loadHistory();
  } else document.getElementById('dir-result').textContent = '错误: ' + (d.detail || '迁移失败');
});

// --- LLM config ---
async function loadLLM() {
  try {
    const r = await fetch('/api/settings/llm');
    const d = await r.json();
    const modeRadio = document.querySelector(`input[name=llm-mode][value="${d.mode}"]`);
    if (modeRadio) modeRadio.checked = true;
    toggleLLMFields();
    document.getElementById('ollama-url').value = d.ollama.base_url;
    document.getElementById('ollama-model').innerHTML = `<option>${escapeHtml(d.ollama.model)}</option>`;
    document.getElementById('ollama-think').checked = !!d.ollama.think;
    document.getElementById('api-url').value = d.api.base_url;
    document.getElementById('api-model').value = d.api.model;
    document.getElementById('api-key').placeholder = d.api.has_key ? '已设置，留空不改' : '输入 api_key';
    document.getElementById('api-key').value = '';
    document.getElementById('llm-result').textContent = '';
  } catch (e) { document.getElementById('llm-result').textContent = '加载失败: ' + e.message; }
}
function toggleLLMFields() {
  const mode = document.querySelector('input[name=llm-mode]:checked').value;
  document.getElementById('llm-ollama').classList.toggle('hidden', mode !== 'ollama');
  document.getElementById('llm-api').classList.toggle('hidden', mode !== 'api');
}
document.querySelectorAll('input[name=llm-mode]').forEach(r => r.addEventListener('change', toggleLLMFields));
document.getElementById('ollama-refresh').addEventListener('click', async () => {
  const url = document.getElementById('ollama-url').value;
  document.getElementById('llm-result').textContent = '刷新模型列表...';
  const r = await fetch('/api/settings/llm/models?base_url=' + encodeURIComponent(url));
  const d = await r.json();
  const sel = document.getElementById('ollama-model');
  const cur = sel.value;
  sel.innerHTML = (d.models || []).map(m => `<option>${escapeHtml(m)}</option>`).join('');
  if (d.models && d.models.includes(cur)) sel.value = cur;
  document.getElementById('llm-result').textContent = d.error ? ('刷新失败: ' + d.error) : (`找到 ${d.models.length} 个模型`);
});
document.getElementById('ollama-test').addEventListener('click', () => testLLM('ollama'));
document.getElementById('api-test').addEventListener('click', () => testLLM('api'));
async function testLLM(mode) {
  document.getElementById('llm-result').textContent = '测试中...';
  try {
    const r = await fetch('/api/settings/llm/test', {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(buildLLMPayload(mode, mode === 'api'))});
    const d = await r.json();
    document.getElementById('llm-result').textContent = d.ok ? ('连接正常: ' + (d.reply || '').slice(0, 80)) : ('失败: ' + (d.error || '未知错误'));
  } catch (e) { document.getElementById('llm-result').textContent = '失败: ' + e.message; }
}
function buildLLMPayload(mode, withKey) {
  const payload = {
    mode,
    api: { base_url: document.getElementById('api-url').value.trim(), model: document.getElementById('api-model').value.trim() },
    ollama: { base_url: document.getElementById('ollama-url').value.trim(), model: document.getElementById('ollama-model').value, think: document.getElementById('ollama-think').checked }
  };
  if (withKey) {
    const k = document.getElementById('api-key').value;
    if (k) payload.api.api_key = k;
  }
  return payload;
}
document.getElementById('llm-save-btn').addEventListener('click', async () => {
  const mode = document.querySelector('input[name=llm-mode]:checked').value;
  const r = await fetch('/api/settings/llm', {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(buildLLMPayload(mode, true))});
  const d = await r.json();
  document.getElementById('llm-result').textContent = r.ok ? '已保存' : ('错误: ' + (d.detail || '保存失败'));
});

// --- hotwords ---
async function loadHotwords() {
  try {
    const d = await fetch('/api/settings/hotwords').then(r => r.json());
    document.getElementById('hotwords-text').value = (d.hotwords || []).join('\n');
    document.getElementById('hotwords-result').textContent = '';
  } catch (e) { document.getElementById('hotwords-result').textContent = '加载失败: ' + e.message; }
}
document.getElementById('hotwords-save-btn').addEventListener('click', async () => {
  const words = document.getElementById('hotwords-text').value.split('\n').map(s => s.trim()).filter(Boolean);
  try {
    const r = await fetch('/api/settings/hotwords', {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({hotwords: words})});
    const d = await r.json();
    if (r.ok) {
      let msg = `已保存 ${d.count} 个热词`;
      if (d.duplicates) msg += `（自动去重 ${d.duplicates} 个重复）`;
      document.getElementById('hotwords-result').textContent = msg;
    } else {
      document.getElementById('hotwords-result').textContent = '错误: ' + (d.detail || '保存失败');
    }
  } catch (e) { document.getElementById('hotwords-result').textContent = '保存失败: ' + e.message; }
});

// --- 总结模板（列表 + 字段编辑） ---
let tplList = [];
let tplIdx = 0;
const TPL_FIELDS = ['name','background','terms','direction','content','framework'];
function blankTpl() { return {id:'', name:'新模板', background:'',terms:'',direction:'',content:'',framework:''}; }
async function loadTemplates() {
  const res = document.getElementById('templates-result');
  try {
    const d = await fetch('/api/settings/templates').then(r => r.json());
    tplList = d.templates || [];
    if (!tplList.length) tplList = [blankTpl()];
    tplIdx = 0;
    renderTplSelect();
    loadTplFields();
    res.textContent = '';
  } catch (e) { res.textContent = '加载失败: ' + e.message; }
}
function renderTplSelect() {
  const sel = document.getElementById('tpl-select');
  sel.innerHTML = '';
  tplList.forEach((t, i) => {
    const o = document.createElement('option');
    o.value = i;
    o.textContent = t.name || '(未命名)';
    if (i === tplIdx) o.selected = true;
    sel.appendChild(o);
  });
}
function loadTplFields() {
  const t = tplList[tplIdx] || {};
  TPL_FIELDS.forEach(f => { const el = document.getElementById('tpl-' + f); if (el) el.value = t[f] || ''; });
}
function saveTplFieldsToList() {
  const t = tplList[tplIdx]; if (!t) return;
  TPL_FIELDS.forEach(f => { const el = document.getElementById('tpl-' + f); if (el) t[f] = el.value; });
}
document.getElementById('tpl-select').addEventListener('change', e => {
  saveTplFieldsToList();
  tplIdx = Number(e.target.value);
  loadTplFields();
});
document.getElementById('tpl-new-btn').addEventListener('click', () => {
  saveTplFieldsToList();
  tplList.push(blankTpl());
  tplIdx = tplList.length - 1;
  renderTplSelect();
  loadTplFields();
  document.getElementById('tpl-name').focus();
});
document.getElementById('tpl-del-btn').addEventListener('click', async () => {
  if (!tplList.length) return;
  if (!await confirmDialog('删除当前模板？')) return;
  tplList.splice(tplIdx, 1);
  if (!tplList.length) tplList.push(blankTpl());
  tplIdx = Math.min(tplIdx, tplList.length - 1);
  renderTplSelect();
  loadTplFields();
});
document.getElementById('templates-save-btn').addEventListener('click', async () => {
  saveTplFieldsToList();
  const res = document.getElementById('templates-result');
  try {
    const r = await fetch('/api/settings/templates', {method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify({templates: tplList})});
    const d = await r.json();
    if (r.ok) {
      tplList = d.templates || tplList;
      tplIdx = Math.min(tplIdx, tplList.length - 1);
      renderTplSelect();
      loadTplFields();
      res.textContent = `已保存 ${tplList.length} 个模板`;
    } else {
      res.textContent = '错误: ' + (d.detail || '保存失败');
    }
  } catch (e) { res.textContent = '保存失败: ' + e.message; }
});

// --- onboarding banner ---
async function loadOnboard() {
  try {
    const d = await fetch('/api/settings').then(r => r.json());
    if (d.onboarded) return;  // already accepted / configured a dir
    const bar = document.getElementById('onboard-bar');
    bar.innerHTML = `<span>会议数据将存到 <code>${escapeHtml(d.data_dir)}</code>。</span><button id="ob-config" class="mini">更改位置</button><button id="ob-default" class="mini">就用这个</button>`;
    bar.classList.remove('hidden');
    document.getElementById('ob-config').addEventListener('click', () => settingsBtn.click());
    document.getElementById('ob-default').addEventListener('click', async () => {
      try { await fetch('/api/settings/onboard', { method: 'POST' }); } catch {}
      bar.classList.add('hidden');
    });
  } catch {}
}

// --- AI 接入 (本地 stdio MCP) ---
let _mcpData = null;
let _mcpFmt = 'json';

function renderMcpSnippet() {
  const pre = document.getElementById('mcp-snippet');
  if (!pre || !_mcpData) return;
  pre.textContent = _mcpFmt === 'toml' ? (_mcpData.toml_snippet || '') : (_mcpData.json_snippet || '');
  document.querySelectorAll('.mcp-fmt-btn').forEach(b => {
    b.classList.toggle('active', b.dataset.fmt === _mcpFmt);
  });
}

async function loadMcp() {
  const res = document.getElementById('mcp-result');
  const pre = document.getElementById('mcp-snippet');
  const hint = document.getElementById('mcp-tools-hint');
  if (res) res.textContent = '';
  try {
    const r = await fetch('/api/settings/mcp');
    const d = await r.json();
    if (!r.ok) throw new Error(d.detail || `HTTP ${r.status}`);
    _mcpData = d;
    const expEl = document.getElementById('mcp-expose-notes');
    const wrEl = document.getElementById('mcp-allow-write');
    if (expEl) expEl.checked = !!d.expose_notes;
    if (wrEl) wrEl.checked = !!d.allow_write;
    renderMcpSnippet();
    if (hint && Array.isArray(d.tools)) {
      const readCnt = d.tools.filter(t => t.mode === 'read').length;
      const writeCnt = d.tools.filter(t => t.mode === 'write').length;
      hint.textContent = `已提供 ${readCnt} 个读取工具 + ${writeCnt} 个轻度写回工具 + 4 类会议资源（数据目录：${d.data_dir}）`;
    }
  } catch (e) {
    if (pre) pre.textContent = '加载失败：' + e.message;
  }
}

document.querySelectorAll('.mcp-fmt-btn').forEach(btn => {
  btn.addEventListener('click', () => {
    _mcpFmt = btn.dataset.fmt || 'json';
    renderMcpSnippet();
  });
});

const mcpSaveBtn = document.getElementById('mcp-save-btn');
if (mcpSaveBtn) {
  mcpSaveBtn.addEventListener('click', async () => {
    const res = document.getElementById('mcp-result');
    const expose_notes = !!document.getElementById('mcp-expose-notes')?.checked;
    const allow_write = !!document.getElementById('mcp-allow-write')?.checked;
    try {
      const r = await fetch('/api/settings/mcp', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ expose_notes, allow_write }),
      });
      const d = await r.json().catch(() => ({}));
      if (r.ok) {
        res.style.color = 'var(--ok)';
        res.textContent = '已保存，外部 AI 下次调用 MCP 工具时立即生效（无需重启客户端）';
      } else {
        res.style.color = 'var(--danger)';
        res.textContent = '保存失败：' + (d.detail || `HTTP ${r.status}`);
      }
    } catch (e) {
      res.style.color = 'var(--danger)';
      res.textContent = '保存失败：' + e.message;
    }
  });
}

const mcpCopyBtn = document.getElementById('mcp-copy-btn');
if (mcpCopyBtn) {
  mcpCopyBtn.addEventListener('click', async () => {
    const text = document.getElementById('mcp-snippet')?.textContent || '';
    if (!text || text.startsWith('加载')) return;
    const ok = await copyTextReliable(text);
    showToast(ok ? '已复制 MCP 配置片段' : '复制失败：请手动全选复制', ok ? 'ok' : 'error');
  });
}

// --- ASR 模型状态 + 端口/服务 ---
async function loadAsrStatus() {
  const line = document.getElementById('asr-status-line');
  const res = document.getElementById('asr-result');
  res.textContent = '';
  try {
    const r = await fetch('/api/asr/status');
    const s = await r.json();
    if (!r.ok || s.loaded === undefined) {
      line.textContent = '无法读取模型状态，请重启服务后再试。';
      return;
    }
    const state = s.busy ? '正在识别' : (s.loaded ? '已加载，空闲中' : '未加载（首次识别时自动加载）');
    const rss = (s.rss_mb != null) ? `${s.rss_mb} MB` : '—';
    const last = s.last_used_at ? new Date(s.last_used_at * 1000).toLocaleString('zh-CN') : '—';
    const idle = s.last_used_at ? `${Math.round(s.idle_seconds / 60)} 分钟` : '—';
    line.innerHTML = `状态：<b>${state}</b> · 占用内存：${rss} · 最近使用：${last} · 已空闲：${idle}` +
      (s.loaded ? ` · 空闲 ${s.idle_unload_minutes} 分钟后自动释放` : '');
  } catch (e) { line.textContent = '加载失败：' + e.message; }
}
document.getElementById('asr-refresh-btn').addEventListener('click', loadAsrStatus);
document.getElementById('asr-unload-btn').addEventListener('click', async () => {
  const res = document.getElementById('asr-result');
  res.textContent = '释放中…';
  try {
    const r = await fetch('/api/asr/unload', { method: 'POST' });
    const d = await r.json();
    if (r.ok) {
      res.style.color = '#15803d';
      res.textContent = d.unloaded ? '已释放，模型从内存中移出' : '模型本来就没加载，无需释放';
      loadAsrStatus();
    } else {
      res.style.color = '#b91c1c';
      res.textContent = '无法释放：' + (d.detail || '未知错误');
    }
  } catch (e) { res.style.color = '#b91c1c'; res.textContent = '失败：' + e.message; }
});

async function loadServer() {
  const res = document.getElementById('srv-result');
  try {
    const r = await fetch('/api/settings/server');
    const d = await r.json();
    if (!r.ok || d.host === undefined) {
      // Stale server (endpoint missing) — fall back to defaults, never "undefined".
      document.getElementById('srv-host').value = '0.0.0.0';
      document.getElementById('srv-port').value = 8000;
      document.getElementById('srv-idle').value = 30;
      res.style.color = '#b91c1c';
      res.textContent = '服务版本过旧，请重启服务后重新打开设置。';
      return;
    }
    document.getElementById('srv-host').value = d.host;
    document.getElementById('srv-port').value = d.port;
    document.getElementById('srv-idle').value = d.idle_unload_minutes;
    res.style.color = '';
    res.textContent = (d.port !== d.running_port)
      ? `当前实际运行端口是 ${d.running_port}，改动需重启服务才生效。`
      : '';
  } catch (e) { res.textContent = '加载失败：' + e.message; }
}
document.getElementById('srv-check-btn').addEventListener('click', async () => {
  const res = document.getElementById('srv-result');
  const port = parseInt(document.getElementById('srv-port').value, 10);
  const host = document.getElementById('srv-host').value.trim();
  if (!port || port < 1 || port > 65535) {
    res.style.color = '#b91c1c';
    res.textContent = '端口须在 1–65535 之间。';
    return;
  }
  res.style.color = '';
  res.textContent = '检测中…';
  try {
    const r = await fetch('/api/settings/server/check', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ port, host }),
    });
    const d = await r.json();
    if (!r.ok || d.ok === undefined) {
      res.style.color = '#b91c1c';
      res.textContent = '检测失败：服务版本过旧，请重启服务。';
      return;
    }
    if (d.ok) {
      res.style.color = '#15803d';
      res.textContent = d.self
        ? `端口 ${port}：当前服务正在使用，保存后无需重启。`
        : `端口 ${port}：空闲，可以使用。`;
    } else if (d.permission) {
      res.style.color = '#b91c1c';
      res.textContent = `端口 ${port}：是系统保留端口（小于 1024），请换一个更大的端口。`;
    } else {
      res.style.color = '#b91c1c';
      let msg = `端口 ${port}：已被其他程序占用，请换一个端口试试。`;
      if (d.who) msg += '\n' + d.who;
      res.textContent = msg;
    }
  } catch (e) { res.style.color = '#b91c1c'; res.textContent = '检测失败：' + e.message; }
});
document.getElementById('srv-save-btn').addEventListener('click', async () => {
  const res = document.getElementById('srv-result');
  const port = parseInt(document.getElementById('srv-port').value, 10);
  const host = document.getElementById('srv-host').value.trim() || '0.0.0.0';
  const idle = parseInt(document.getElementById('srv-idle').value, 10);
  if (!port || port < 1 || port > 65535) {
    res.style.color = '#b91c1c';
    res.textContent = '端口须在 1–65535 之间。';
    return;
  }
  try {
    const r = await fetch('/api/settings/server', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ port, host, idle_unload_minutes: idle }),
    });
    const d = await r.json();
    if (r.ok) {
      res.style.color = '#15803d';
      res.textContent = d.restart_required
        ? `已保存。端口或监听地址的改动需重启服务才生效（当前仍运行在 ${d.running_port}）。`
        : '已保存。';
      loadAsrStatus();
    } else {
      res.style.color = '#b91c1c';
      res.textContent = '保存失败：' + (d.detail || '未知错误');
    }
  } catch (e) { res.style.color = '#b91c1c'; res.textContent = '保存失败：' + e.message; }
});

loadHistory();
// 返回时若浏览器复用了旧页面，重新读取在详情页修改过的标题。
window.addEventListener('pageshow', e => { if (e.persisted) loadHistory(); });
document.addEventListener('visibilitychange', () => {
  if (document.hidden) clearTimeout(historyTimer);
  else if (historyLoadedOnce) loadHistory({ progressOnly: true });
});
loadOnboard();
if (new URLSearchParams(location.search).get('settings') === '1') {
  openSettings();
  history.replaceState(null, '', '/');
}
