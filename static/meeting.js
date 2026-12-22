// 听记 · 详情页逻辑（从 meeting.html 内联脚本拆出）

const pathParts = location.pathname.split('/');
const meetingId = pathParts[pathParts.length - 1];
const audioPlayer = document.getElementById('audio-player');
let speakerNames = {};
let allSentences = [];
let allSpkCount = 0;
let currentProcessed = '';
let currentSummary = '';
let currentSummaryJson = null;
let templates = [];
let meetingTemplate = '';
let currentStatus = '';
let meetingContext = '';
let activeLine = null;
let lastIdx = -1;
let lastCompareScrollIdx = -1;
let _compareSegs = [];  // §7: 对照视图的时间区间段（曾挂在 window.__tingjiCompareSegs，改文件级 let）

// v0.7: 个人笔记（3.2）与议题时间轴（3.3）
let meetingNotes = [];          // 全部笔记（后端 notes.json 原样）
let notesBySentence = {};       // 原句 idx -> [note, ...]，渲染角标用
let currentTopics = null;       // {segments: [{topic,start,end,phase}], manual}
let notesPanelOpen = false;     // 「我的笔记」折叠区
let topicsEditMode = false;     // 议题时间轴编辑态（点段改属性而非跳转）
const TOPIC_PHASES = ['背景', '提出问题', '讨论', '结论', '行动', '闲聊'];
const TOPIC_PHASE_CLASS = { '背景': 'ph-bg', '提出问题': 'ph-ask', '讨论': 'ph-discuss', '结论': 'ph-decide', '行动': 'ph-act', '闲聊': 'ph-chat' };

// P3: timeupdate ~4Hz，每帧都 querySelectorAll 在长会议里是稳定大列表的重复开销。
// 在 renderAll 重建 DOM 后缓存一次，renderAll 开头失效。
let _transcriptLines = null;
let _compareRawLines = null;
let _compareProcBlocks = null;
let _procSegs = null;
function invalidateDomCache() {
  _transcriptLines = _compareRawLines = _compareProcBlocks = _procSegs = null;
}
function transcriptLines() {
  return _transcriptLines || (_transcriptLines = document.querySelectorAll('#transcript .transcript-line'));
}

function fmtTs(ms) {
  const s = Math.floor(ms / 1000);
  const m = Math.floor(s / 60);
  const sec = s % 60;
  return `${m}:${String(sec).padStart(2,'0')}`;
}
// v0.7: 秒 → m:ss 文本（纪要 ts chip / 议题段标签用）
function fmtSec(sec) { return fmtTs((Number(sec) || 0) * 1000); }
// m:ss / h:mm:ss → 秒；解析失败返回 null（议题边界输入框用）
function parseClockSec(str) {
  const m = String(str || '').trim().match(/^(?:(\d{1,3}):)?(\d{1,2}):(\d{2})$/);
  if (!m) return null;
  const h = m[1] !== undefined ? parseInt(m[1], 10) : 0;
  return h * 3600 + parseInt(m[2], 10) * 60 + parseInt(m[3], 10);
}
let meetingLoaded = false;
let missingTranscript = false;
let audioAvailable = false;
let pendingReloadAfterEdit = false;
let copyFeedbackTimer = null;

function setAudioAvailable(ok) {
  audioAvailable = !!ok;
  const unavail = document.getElementById('audio-unavailable');
  const rate = document.getElementById('playback-rate');
  const skip = document.getElementById('skip-silence');
  if (audioPlayer) audioPlayer.classList.toggle('hidden', !audioAvailable);
  if (unavail) unavail.classList.toggle('hidden', audioAvailable);
  if (rate) rate.disabled = !audioAvailable;
  if (skip) skip.disabled = !audioAvailable;
}

audioPlayer.addEventListener('error', () => setAudioAvailable(false));
audioPlayer.addEventListener('loadedmetadata', () => setAudioAvailable(true));
audioPlayer.addEventListener('canplay', () => setAudioAvailable(true));

function seekToSec(sec) {
  if (!audioAvailable) return;
  const v = Number(sec);
  if (isFinite(v) && v >= 0) {
    try { audioPlayer.currentTime = v; } catch (e) {}
  }
}
function topicAt(sec) {
  const segs = (currentTopics && currentTopics.segments) || [];
  for (const s of segs) {
    if (sec >= s.start && sec < s.end) return s;
  }
  return null;
}
// 宽屏双栏判断（与 meeting.css @media (min-width: 920px) 对齐）
let activeSpeakerFilter = null; // null = 全部，数字 = 仅看该说话人

function isDualPaneMode() {
  const bodyEl = document.getElementById('meeting-body');
  return window.innerWidth >= 920 && bodyEl && !bodyEl.classList.contains('compare-full');
}

function syncLayoutMode() {
  const wide = window.innerWidth >= 920;
  document.body.classList.toggle('is-dual-pane', wide);
  const bodyEl = document.getElementById('meeting-body');
  if (!bodyEl) return;
  const activeTabBtn = document.querySelector('.tab-btn.active');
  const activeTab = activeTabBtn ? activeTabBtn.dataset.tab : 'summary';
  bodyEl.classList.toggle('compare-full', document.getElementById('tab-compare').classList.contains('active'));
  // 从窄屏切到宽屏时，若当前停在 raw tab，自动切回 summary 作为左栏
  if (wide && activeTab === 'raw') {
    const sumBtn = document.querySelector('.tab-btn[data-tab="summary"]');
    if (sumBtn) sumBtn.click();
  }
  updateTitleOverflow();
  const q = document.getElementById('search-input')?.value;
  if (q && q.trim()) doSearch(q);
}

window.addEventListener('resize', syncLayoutMode);

// D13: 统一清理所有旧高亮，保证原文任意时刻仅有一句处于 active
function setActiveTranscriptLine(idx, shouldScroll) {
  document.querySelectorAll('#transcript .transcript-line.active').forEach(el => el.classList.remove('active'));
  const line = document.querySelector(`#transcript .transcript-line[data-idx="${idx}"]`);
  if (!line) {
    activeLine = null;
    lastIdx = -1;
    return;
  }
  line.classList.add('active');
  activeLine = line;
  lastIdx = idx;
  if (shouldScroll) line.scrollIntoView({ behavior: 'smooth', block: 'center' });
}

// 跳到原句：宽屏双栏保留左栏纪要不动，直接高亮滚动右栏原文；窄屏才切原文 tab
function jumpToSentence(idx, seek) {
  if (seek && allSentences[idx]) seekToSec(allSentences[idx].start / 1000);
  if (activeSpeakerFilter !== null && allSentences[idx] && Number(allSentences[idx].spk) !== activeSpeakerFilter) {
    setSpeakerFilter(null);
  }
  if (!isDualPaneMode()) {
    const rawTab = document.querySelector('.tab-btn[data-tab="raw"]');
    if (rawTab && !document.getElementById('tab-raw').classList.contains('active')) rawTab.click();
  }
  setActiveTranscriptLine(idx, true);
}
// fmtDate / escapeHtml / statusLabel 见 static/common.js
// 颜色走 CSS var(--spk-N)，这里只需一个取模基数（与 style.css/meeting.css 的 spk-0..6 对齐）。
const SPK_MOD = 7;
function spkClass(spk) { return `spk-${Number(spk) % SPK_MOD}`; }
function spkLabel(spk) {
  return speakerNames[String(spk)] || speakerNames[spk] || `说话人${spk}`;
}
function applySpeakerNamesToMd(md) {
  if (!md) return md;
  return md.replace(/说话人\s*(\d+)/g, (m, n) => speakerNames[n] ? speakerNames[n] : `说话人${n}`);
}
// markdown 来源不可信（LLM 输出 / 用户输入的说话人名），先转义再解析，禁掉 inline HTML，
// 再 sanitize 链接协议（见 common.js:sanitizeMdHtml）
function renderMd(md) {
  md = applySpeakerNamesToMd(md);
  if (!md) return '<p class="empty-state">（暂无内容）</p>';
  return sanitizeMdHtml(marked.parse(escapeHtml(md)));
}
function applySpkToText(s) {
  return String(s).replace(/说话人\s*(\d+)/g, (m, n) => speakerNames[n] ? speakerNames[n] : m);
}
// v0.7 (3.1): 纪要条目时间戳 chip，点击回跳音频现场；title 顺带显示所属议题（3.3 联动）
function tsChipTitle(sec) {
  const t = topicAt(sec);
  const label = fmtSec(sec);
  return t ? `跳到 ${label}（议题：${t.topic}）` : `跳到 ${label}`;
}
function tsChipHtml(sec) {
  return `<button type="button" class="ts-chip" data-sec="${sec}" title="${escapeHtml(tsChipTitle(sec))}">${fmtSec(sec)}</button>`;
}
function summaryItemHtml(x) {
  if (x && typeof x === 'object') {
    const chips = (x.ts || []).map(tsChipHtml).join('');
    return escapeHtml(applySpkToText(x.text || '')) + (chips ? ' ' + chips : '');
  }
  return escapeHtml(applySpkToText(String(x)));
}
// 结构化条目 ↔ 编辑框一行的互转：行尾 [m:ss] 即时间戳，保住编辑往返不丢
function summaryItemToLine(it) {
  if (it && typeof it === 'object') {
    return it.text + (it.ts || []).map(t => ` [${fmtSec(t)}]`).join('');
  }
  return String(it);
}
function summaryLineToItem(line) {
  const ts = [];
  let text = String(line).trim();
  let m;
  while ((m = text.match(/\s*\[(\d{1,3}):(\d{2})(?::(\d{2}))?\]$/))) {
    const h = m[3] !== undefined ? parseInt(m[1], 10) : 0;
    const mm = m[3] !== undefined ? parseInt(m[2], 10) : parseInt(m[1], 10);
    const ss = m[3] !== undefined ? parseInt(m[3], 10) : parseInt(m[2], 10);
    ts.unshift(h * 3600 + mm * 60 + ss);
    text = text.slice(0, m.index).trim();
  }
  return ts.length ? { text, ts } : { text };
}
function needsMinutesReview(item) {
  return Boolean(item?.review) || (item?.text || '').startsWith('待核对（');
}

document.getElementById('sum-review-btn')?.addEventListener('click', () => {
  const section = document.querySelector('#summary-md .sec-review');
  if (!section) return;
  section.tabIndex = -1;
  section.focus({ preventScroll: true });
  section.scrollIntoView({ block: 'center' });
});

function renderSummaryJson(d) {
  if (!d) return '<p class="empty-state">（暂无总结）</p>';
  const section = (title, items, cls) => {
    if (!items || !items.length) return '';
    const lis = items.map(x => `<li>${summaryItemHtml(x)}</li>`).join('');
    return `<div class="sum-section ${cls}"><h4>${title}</h4><ul>${lis}</ul></div>`;
  };
  let html = '<div class="sum-cards">';
  if (d.summary) {
    html += `<div class="sum-overview-card"><div class="sum-overview-label">核心概览</div><p class="sum-overview">${escapeHtml(applySpkToText(d.summary))}</p></div>`;
  }
  html += section('核心要点', d.key_points, 'sec-keypoints');
  html += section('关键决议', d.decisions, 'sec-decisions');
  html += section('待办事项', d.action_items, 'sec-actions');
  const questions = Array.isArray(d.open_questions) ? d.open_questions : [];
  html += section('待讨论问题', questions.filter(q => !needsMinutesReview(q)), 'sec-questions');
  html += section('纪要待核对', questions.filter(needsMinutesReview), 'sec-review');
  html += '</div>';
  return (d.summary || (d.key_points && d.key_points.length) || (d.decisions && d.decisions.length) || (d.action_items && d.action_items.length) || (d.open_questions && d.open_questions.length))
    ? html : '<p class="empty-state">（暂无总结）</p>';
}

function hasSummaryContent() {
  if (currentSummaryJson) {
    const d = currentSummaryJson;
    if (d.summary || (d.key_points && d.key_points.length) || (d.decisions && d.decisions.length) ||
        (d.action_items && d.action_items.length) || (d.open_questions && d.open_questions.length)) {
      return true;
    }
  }
  return !!(currentSummary && currentSummary.trim());
}

// P0-13 / D05: 默认「复制纪要」严格仅含 AI 纪要，绝不夹带个人笔记，也不回退复制原文逐字稿
function buildCopyMinutesText(includeNotes = false) {
  if (!hasSummaryContent()) return '';
  const title = document.getElementById('m-title').textContent || '会议纪要';
  const lines = [`# ${title}`];
  if (currentSummaryJson) {
    if (currentSummaryJson.summary) {
      lines.push('', '## 核心概览', applySpkToText(currentSummaryJson.summary));
    }
    const fmtList = (heading, arr, prefix) => {
      if (!arr || !arr.length) return;
      lines.push('', `## ${heading}`);
      for (const item of arr) {
        const text = typeof item === 'string' ? item : (item.text || '');
        if (text) lines.push(`${prefix}${applySpkToText(text)}`);
      }
    };
    fmtList('核心要点', currentSummaryJson.key_points, '- ');
    fmtList('关键决议', currentSummaryJson.decisions, '- ');
    fmtList('待办事项', currentSummaryJson.action_items, '- [ ] ');
    fmtList('待讨论问题', currentSummaryJson.open_questions, '- ');
  } else if (currentSummary && currentSummary.trim()) {
    lines.push('', applySpeakerNamesToMd(currentSummary));
  }
  if (includeNotes && meetingNotes.length) {
    lines.push('', '## 个人笔记');
    for (const n of meetingNotes) lines.push(`- ${n.text}`);
  }
  return lines.join('\n').trim();
}

let detailSegments = [];
function viewingSegments() {
  return document.getElementById('tab-segments').classList.contains('active');
}

function updateCopyMinutesButtons() {
  const ready = meetingLoaded && hasSummaryContent();
  const btn = document.getElementById('copy-minutes-btn');
  const withNotesBtn = document.getElementById('copy-minutes-with-notes-btn');
  if (btn) {
    const segments = viewingSegments();
    btn.disabled = segments ? !detailSegments.some(row => row.status === 'ready') : !ready;
    if (!copyFeedbackTimer) btn.textContent = segments ? '复制小结' : '复制纪要';
    btn.title = segments ? '按时间顺序复制已生成的小结' : ready ? '一键复制结构化纪要（不含个人笔记）' : '尚未生成 AI 纪要';
  }
  if (withNotesBtn) {
    withNotesBtn.disabled = !ready;
    withNotesBtn.textContent = meetingNotes.length
      ? `复制纪要（含 ${meetingNotes.length} 条个人笔记）`
      : '复制纪要（含个人笔记）';
  }
}

const copyMinutesBtn = document.getElementById('copy-minutes-btn');
if (copyMinutesBtn) {
  copyMinutesBtn.addEventListener('click', async () => {
    const segments = viewingSegments();
    const text = segments ? detailSegments.filter(row => row.status === 'ready').map(row =>
      segmentRange(row) + '  ' + row.topic + '\n' + row.points.map(p => '- ' + p).join('\n')
    ).join('\n\n') : buildCopyMinutesText(false);
    if (!text) return;
    const ok = await copyTextReliable(text);
    if (!ok) {
      showToast('复制失败：请检查剪贴板权限', 'error');
      return;
    }
    if (copyFeedbackTimer) clearTimeout(copyFeedbackTimer);
    copyMinutesBtn.textContent = '✓ 已复制';
    copyMinutesBtn.classList.add('copied');
    showToast(segments ? '已复制分段小结' : '已复制纪要（不含个人笔记）', 'ok');
    copyFeedbackTimer = setTimeout(() => {
      copyMinutesBtn.textContent = viewingSegments() ? '复制小结' : '复制纪要';
      copyMinutesBtn.classList.remove('copied');
      copyFeedbackTimer = null;
    }, 1800);
  });
}

const copyMinutesWithNotesBtn = document.getElementById('copy-minutes-with-notes-btn');
if (copyMinutesWithNotesBtn) {
  copyMinutesWithNotesBtn.addEventListener('click', async () => {
    const text = buildCopyMinutesText(true);
    if (!text) return;
    const ok = await copyTextReliable(text);
    showToast(ok ? '已复制纪要（含个人笔记）' : '复制失败：请检查剪贴板权限', ok ? 'ok' : 'error');
  });
}

const titleEl = document.getElementById('m-title');
const titleExpandBtn = document.getElementById('m-title-expand');
const titleFull = document.getElementById('m-title-full');
let renamingTitle = false;

function setMeetingTitle(title) {
  titleEl.textContent = title;
  titleEl.title = `${title}（点击修改会议标题）`;
  titleEl.setAttribute('aria-label', `${title}，修改会议标题`);
  document.title = `${title} · 伢记`;
  titleFull.textContent = title;
  updateTitleOverflow();
}

async function renameCurrentMeeting(id) {
  if (!meetingLoaded || renamingTitle) return;
  renamingTitle = true;
  try {
    const title = await renameMeetingDialog(id, titleEl.textContent);
    if (title) {
      setMeetingTitle(title);
      showToast('已修改会议标题', 'ok');
    }
  } finally {
    renamingTitle = false;
  }
}

// D16: 窄窗长标题溢出时提供展开查看全名入口
function showFullTitle(open) {
  titleFull.classList.toggle('hidden', !open);
  titleExpandBtn.setAttribute('aria-expanded', String(open));
}

function updateTitleOverflow() {
  const overflow = meetingLoaded && titleEl.scrollWidth > titleEl.clientWidth + 2;
  titleExpandBtn.classList.toggle('hidden', !overflow);
  if (!overflow) showFullTitle(false);
}
titleExpandBtn.addEventListener('click', () => showFullTitle(titleFull.classList.contains('hidden')));
document.addEventListener('keydown', e => {
  if (e.key === 'Escape') showFullTitle(false);
});

// 时间轴折叠控制（窄边栏默认收起省空间，宽屏默认展开）
const timelinesBox = document.getElementById('timelines-box');
const timelinesToggleBtn = document.getElementById('timelines-toggle-btn');
function setTimelinesCollapsed(collapsed) {
  if (!timelinesBox || !timelinesToggleBtn) return;
  timelinesBox.classList.toggle('collapsed', collapsed);
  timelinesToggleBtn.textContent = collapsed ? '展开时间轴' : '收起时间轴';
}
if (timelinesToggleBtn) {
  setTimelinesCollapsed(window.innerWidth < 720);
  timelinesToggleBtn.addEventListener('click', () => {
    setTimelinesCollapsed(!timelinesBox.classList.contains('collapsed'));
  });
}

// D07: Tab 切换同步 aria-selected + 左右方向键支持
document.getElementById('compare-open').addEventListener('click', () => {
  document.getElementById('tab-processed').classList.remove('active');
  document.getElementById('tab-compare').classList.add('active');
  syncLayoutMode();
  document.getElementById('compare-close').focus();
});
document.getElementById('compare-close').addEventListener('click', () => {
  document.querySelector('[data-tab="processed"]').click();
  document.getElementById('compare-open').focus();
});

const tabBtns = Array.from(document.querySelectorAll('.tab-btn'));
tabBtns.forEach(btn => {
  btn.addEventListener('click', async () => {
    if (editingTab && editDirty && !await confirmDialog('当前编辑尚未保存，切换后将丢弃修改，继续？')) return;
    if (editingTab) { editingTab = null; editDirty = false; renderAll(); }
    tabBtns.forEach(b => {
      const on = b === btn;
      b.classList.toggle('active', on);
      b.setAttribute('aria-selected', String(on));
    });
    document.querySelectorAll('.panel').forEach(p => p.classList.remove('active'));
    document.getElementById(`tab-${btn.dataset.tab}`).classList.add('active');
    if (btn.dataset.tab === 'segments') loadSegments();
    else clearTimeout(segmentPoll);
    updateCopyMinutesButtons();
    syncLayoutMode();
    document.querySelectorAll('#transcript .transcript-line.active').forEach(el => el.classList.remove('active'));
    activeLine = null;
    lastIdx = -1;
    doSearch(document.getElementById('search-input').value);
  });
  btn.addEventListener('keydown', (e) => {
    if (e.key !== 'ArrowLeft' && e.key !== 'ArrowRight') return;
    const visibleTabs = tabBtns.filter(b => b.offsetParent !== null);
    const idx = visibleTabs.indexOf(btn);
    if (idx < 0) return;
    e.preventDefault();
    const next = visibleTabs[(idx + (e.key === 'ArrowRight' ? 1 : -1) + visibleTabs.length) % visibleTabs.length];
    if (next) { next.focus(); next.click(); }
  });
});

// D09: 未保存编辑时拦截顶栏返回与跳转设置
async function confirmLeaveIfDirty() {
  if (editingTab && editDirty) {
    return await confirmDialog('当前编辑尚未保存，离开将丢弃修改，确定继续？', {
      okText: '放弃并离开',
      cancelText: '继续编辑',
      danger: true,
    });
  }
  return true;
}

const meetingBackLink = document.getElementById('meeting-back-link');
if (meetingBackLink) {
  meetingBackLink.addEventListener('click', async (e) => {
    if (!(editingTab && editDirty)) return;
    e.preventDefault();
    if (await confirmLeaveIfDirty()) location.href = meetingBackLink.getAttribute('href') || '/';
  });
}

// P1-20: 统一递归 setTimeout 任务轮询（校验 r.ok，避免 setInterval 重叠请求）
function pollTaskUntilDone(taskId, onProgress, terminalStatuses) {
  return new Promise((resolve, reject) => {
    let failCount = 0;
    const step = async () => {
      try {
        const r = await fetch(`/api/tasks/${taskId}`);
        if (!r.ok) throw new Error(`HTTP ${r.status}`);
        const s = await r.json();
        failCount = 0;
        if (onProgress) onProgress(s);
        if (terminalStatuses.includes(s.status)) { resolve(s); return; }
        if (s.status === 'error') { reject(new Error(s.error || '处理失败')); return; }
      } catch (e) {
        failCount++;
        if (failCount >= 5) { reject(e); return; }
      }
      setTimeout(step, 2000);
    };
    setTimeout(step, 1200);
  });
}

document.getElementById('export-btn').addEventListener('click', () => {
  const fmt = document.getElementById('export-format').value;
  location.href = `/api/meetings/${meetingId}/export?format=${fmt}`;
});
async function savePrePolish(payload) {
  try {
    await fetch(`/api/meetings/${meetingId}/context`, {
      method: 'PUT', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(payload)
    });
  } catch (e) { /* 静默，整理时再存一次 */ }
}
async function runPolish() {
  const buttons = document.querySelectorAll('#retry-btn, .start-polish-btn');
  for (const btn of buttons) {
    btn.disabled = true;
    btn.textContent = '正在生成纪要…';
  }
  try {
    const r = await fetch(`/api/meetings/${meetingId}/retry-llm`, { method: 'POST' });
    if (!r.ok) throw new Error('提交失败');
    // 手动整理和自动整理共用一次轮询，纪要可读时就更新页面。
    currentStatus = 'llm_summarizing';
    pollStatusIfProcessing();
  } catch (e) {
    await alertDialog('整理失败: ' + e.message);
    location.reload();
  }
}
document.getElementById('retry-btn').addEventListener('click', () => {
  // 首次整理和重新整理都先弹确认框（模板 + 会议背景），用户确认后再跑
  openPolishSetup();
});

// === 卡死任务手动恢复 ===
const resumeBtn = document.getElementById('resume-btn');
let resumeMinutesAvailable = false;
resumeBtn.addEventListener('click', async () => {
  resumeBtn.disabled = true;
  try {
    const r = await fetch(`/api/meetings/${meetingId}/resume`, { method: 'POST' });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(d.detail || '恢复失败');
    if (d.reason === 'already_running') {
      await alertDialog('任务其实仍在运行中，无需恢复。可打开「日志」查看最新进度。');
    } else if (d.action === 'mark_error') {
      await alertDialog('实时录音已中断，会议被标记为失败。');
      location.reload();
    } else if (d.action === 'retry_llm' && d.task_id) {
      currentStatus = isProcessingStatus(d.status) ? d.status : 'llm_summarizing';
      resumeBtn.classList.add('hidden');
      resumeMinutesAvailable = false;
      document.getElementById('retry-btn').classList.add('hidden');
      const pending = document.querySelector('#summary-md .continue-minutes');
      if (pending) pending.parentElement.textContent = '正在继续整理会议纪要…';
      pollStatusIfProcessing();
    } else if ((d.action === 'run_pipeline' || d.action === 'recover_live') && d.task_id) {
      resumeBtn.textContent = '恢复中…';
      await pollTaskUntilDone(d.task_id, s => { resumeBtn.textContent = `恢复中… ${s.progress || 0}%`; }, ['done', 'asr_done']);
      location.reload();
    } else {
      await alertDialog('当前状态无需恢复（' + (d.reason || 'no_action') + '）。');
    }
  } catch (e) {
    await alertDialog('恢复失败: ' + e.message);
    location.reload();
  } finally {
    resumeBtn.disabled = false;
    resumeBtn.textContent = '恢复任务';
  }
});

// 假整理告警可关闭：关闭状态落盘，重新整理产生新告警时会再次弹出
document.getElementById('polish-warning-close').addEventListener('click', async () => {
  try {
    await fetch(`/api/meetings/${meetingId}/dismiss-polish-warning`, { method: 'POST' });
  } catch (e) {
    // 网络失败也先隐藏；下次加载按服务端状态重新渲染
  }
  document.getElementById('polish-warning').classList.add('hidden');
});
const polishSetupModal = document.getElementById('polish-setup-modal');
function closePolishSetup() {
  closeModal(polishSetupModal);
}
async function openPolishSetup() {
  const title = document.getElementById('polish-setup-title');
  if (title) title.textContent = currentStatus === 'asr_done' ? '开始整理' : '重新整理';
  if (!templates.length) {
    try {
      const td = await fetch('/api/settings/templates').then(r => r.json());
      templates = td.templates || [];
    } catch (e) {}
  }
  const sel = document.getElementById('modal-template-select');
  if (sel) {
    sel.innerHTML = templates.map(t => `<option value="${t.id}">${escapeHtml(t.name)}</option>`).join('');
    sel.value = meetingTemplate || 'general';
  }
  const ctx = document.getElementById('modal-meeting-context');
  if (ctx) ctx.value = meetingContext;
  openModal(polishSetupModal, { focus: '#modal-template-select', onEsc: closePolishSetup });
}
document.getElementById('polish-setup-cancel').addEventListener('click', closePolishSetup);
polishSetupModal.addEventListener('click', e => { if (e.target === polishSetupModal) closePolishSetup(); });
document.getElementById('polish-setup-confirm').addEventListener('click', async () => {
  const sel = document.getElementById('modal-template-select');
  const ctx = document.getElementById('modal-meeting-context');
  const payload = {};
  if (sel) payload.template = sel.value;
  if (ctx) payload.meeting_context = ctx.value;
  await savePrePolish(payload);
  closePolishSetup();
  runPolish();
});
document.getElementById('settings-btn').addEventListener('click', async () => {
  if (await confirmLeaveIfDirty()) location.href = '/?settings=1';
});

let reviewCursor = -1;
function updateReview(stale) {
  const count = allSentences.filter(s => s.review).length;
  const parts = [];
  if (count) parts.push('实时稿和会后稿有 ' + count + ' 句存在差异。');
  if (stale) parts.push('原文或会议信息已更新，当前纪要仍为上一版。核对后可重新整理。');
  document.getElementById('review-text').textContent = parts.join(' ');
  document.getElementById('transcript-review').classList.toggle('hidden', !parts.length);
  const btn = document.getElementById('review-next');
  btn.classList.toggle('hidden', !count);
  btn.onclick = () => {
    const candidates = allSentences.map((s, i) => s.review ? i : -1).filter(i => i >= 0);
    reviewCursor = candidates.find(i => i > reviewCursor) ?? candidates[0];
    if (reviewCursor != null) jumpToSentence(reviewCursor, true);
    btn.textContent = count > 1 ? '下一处' : '回听原话';
  };
}

function reviewLabel(review) {
  return '待核对 · ' + review.reasons.join('、') +
    (review.other ? '　' + review.source + '「' + review.other + '」' : '');
}

function renderRaw(container, sentences, clickable) {
  container.innerHTML = '';
  if (!sentences || !sentences.length) {
    container.innerHTML = '<p class="empty-state">（暂无转录结果）</p>';
    return;
  }
  for (let i = 0; i < sentences.length; i++) {
    const s = sentences[i];
    const div = document.createElement('div');
    div.className = 'transcript-line';
    div.dataset.start = s.start;
    div.dataset.end = s.end;
    div.dataset.idx = i;
    div.title = '单击跳转定位 · 双击编辑';
    // CSS 接管颜色：不再写 inline style
    const nCnt = (notesBySentence[i] || []).length;
    const noteBtn = nCnt
      ? `<button type="button" class="note-btn has-notes" data-idx="${i}" title="查看/添加笔记（现有 ${nCnt} 条）">✎ ${nCnt}</button>`
      : `<button type="button" class="note-btn" data-idx="${i}" title="给这句写笔记">✎</button>`;
    div.innerHTML = `<span class="ts">[${fmtTs(s.start)}]</span><span class="spk ${spkClass(s.spk)}">${escapeHtml(spkLabel(s.spk))}</span><span class="text">${escapeHtml(s.text)}</span>${noteBtn}`;
    if (s.review) {
      const badge = document.createElement('button');
      badge.type = 'button';
      badge.className = 'transcript-check';
      badge.textContent = reviewLabel(s.review) + '　核对并更正';
      badge.onclick = ev => { ev.stopPropagation(); editSentence(i); };
      div.appendChild(badge);
    }
    container.appendChild(div);
  }
  // v0.7: 事件委托替代每行绑 click/dblclick（长会议数百行时也不再重复重绑），
  // 同时承接句子点击定位 / 双击编辑 / 笔记按钮三个入口。
  container.onclick = (e) => {
    const nb = e.target.closest('.note-btn');
    if (nb) { openNoteModal(Number(nb.dataset.idx)); return; }
    if (!clickable) return;
    const line = e.target.closest('.transcript-line');
    if (!line) return;
    const idx = Number(line.dataset.idx);
    const s = sentences[idx];
    setActiveTranscriptLine(idx, false);
    if (s) seekToSec(s.start / 1000);
  };
  container.ondblclick = (e) => {
    if (e.target.closest('.note-btn')) return;  // 双击笔记按钮不当成编辑句子
    const line = e.target.closest('.transcript-line');
    if (line) editSentence(Number(line.dataset.idx));
  };
}

audioPlayer.addEventListener('timeupdate', () => {
  const ms = audioPlayer.currentTime * 1000;
  highlightTimelineSpeaker(ms);
  highlightTopic(ms);
  if (isDualPaneMode() || document.getElementById('tab-raw').classList.contains('active')) {
    highlightSentence(ms);
  }
  if (document.getElementById('tab-compare').classList.contains('active')) {
    highlightCompare(ms);
  } else if (document.getElementById('tab-processed').classList.contains('active')) {
    highlightProcSegment(ms);
  }
  maybeSkipSilence();
});

// === U8: 校对增强 — 倍速 + 跳句间静音 ===
const rateSel = document.getElementById('playback-rate');
const skipSilenceEl = document.getElementById('skip-silence');
if (rateSel) rateSel.addEventListener('change', () => { audioPlayer.playbackRate = Number(rateSel.value); });
let lastSkipTs = -1;
function maybeSkipSilence() {
  if (!skipSilenceEl || !skipSilenceEl.checked || !allSentences.length) return;
  const ms = audioPlayer.currentTime * 1000;
  const tol = 200;
  // 已经在某句区间内（含前后容忍），不跳
  const inside = allSentences.some(s => s.start - tol <= ms && ms <= (s.end || s.start) + 200);
  if (inside) return;
  // 在句间空隙：找下一句起点；空隙 >400ms 才跳，避免微跳
  const next = allSentences.find(s => s.start > ms + 300);
  if (!next || next.start - ms <= 400) return;
  // 节流：同一位置附近不连续触发
  if (lastSkipTs > 0 && Math.abs(audioPlayer.currentTime - lastSkipTs) < 0.25) return;
  lastSkipTs = audioPlayer.currentTime;
  audioPlayer.currentTime = next.start / 1000;
}

function highlightSentence(ms) {
  const lines = transcriptLines();
  if (!lines.length || !allSentences.length) return;
  let idx = (lastIdx >= 0 && allSentences[lastIdx] && ms >= allSentences[lastIdx].start) ? lastIdx : 0;
  while (idx + 1 < allSentences.length && allSentences[idx + 1].start <= ms) idx++;
  while (idx > 0 && allSentences[idx].start > ms) idx--;
  const line = lines[idx];
  if (!line || activeLine === line) { lastIdx = idx; return; }
  setActiveTranscriptLine(idx, true);
}

function highlightCompare(ms) {
  const lines = _compareRawLines || (_compareRawLines = document.querySelectorAll('#compare-raw-body .compare-raw-line'));
  const procBlocks = _compareProcBlocks || (_compareProcBlocks = document.querySelectorAll('#compare-processed-body .compare-proc-block'));
  const segs = _compareSegs || [];
  if (!lines.length || !allSentences.length || !procBlocks.length) return;

  // 二分找当前播放到的原句
  let lo = 0, hi = allSentences.length - 1;
  while (lo < hi) {
    const mid = (lo + hi + 1) >> 1;
    if (allSentences[mid].start <= ms) lo = mid; else hi = mid - 1;
  }
  const currentIdx = lo;
  const targetLine = lines[currentIdx];
  if (!targetLine) return;

  // 按时间区间找当前整理段
  let segIdx = -1;
  for (let i = 0; i < segs.length; i++) {
    if (ms >= segs[i].start && ms < segs[i].end) { segIdx = i; break; }
  }

  lines.forEach(l => l.classList.remove('compare-play-active'));
  targetLine.classList.add('compare-play-active');
  procBlocks.forEach(b => b.classList.remove('compare-play-active'));
  if (segIdx >= 0 && procBlocks[segIdx]) procBlocks[segIdx].classList.add('compare-play-active');

  // 柔和滚动：每 ~5 句滚一次；右栏用 nearest 避免大幅跳动
  if (currentIdx !== lastCompareScrollIdx && Math.abs(currentIdx - (lastCompareScrollIdx || 0)) >= 5) {
    targetLine.scrollIntoView({ behavior: 'smooth', block: 'center' });
    lastCompareScrollIdx = currentIdx;
    if (segIdx >= 0 && procBlocks[segIdx]) {
      procBlocks[segIdx].scrollIntoView({ behavior: 'smooth', block: 'nearest' });
    }
  }
}

function highlightProcSegment(ms) {
  const segs = _procSegs || (_procSegs = document.querySelectorAll('#processed-md .proc-seg[data-start]:not([data-start=""])'));
  if (!segs.length) return;
  let target = null;
  for (const seg of segs) {
    const s = Number(seg.dataset.start);
    if (!isNaN(s) && s <= ms) target = seg;
    else if (!isNaN(s)) break;
  }
  if (!target || activeLine === target) return;
  if (activeLine) activeLine.classList.remove('active');
  target.classList.add('active');
  activeLine = target;
  target.scrollIntoView({ behavior: 'smooth', block: 'center' });
}

function buildSpeakerTurns(sentences) {
  const turns = [];
  let cur = null;
  for (const s of sentences) {
    if (!cur || String(cur.spk) !== String(s.spk)) {
      cur = { spk: String(s.spk), start: s.start };
      turns.push(cur);
    }
  }
  return turns;
}

function renderProcessedSegments(md, sentences) {
  if (!md) return '<p class="empty-state">（暂无整理版）</p>';
  const turns = buildSpeakerTurns(sentences || []);
  const spkPtr = {};
  const parts = md.split(/^## /m);
  let html = '';
  for (let i = 0; i < parts.length; i++) {
    let block = parts[i];
    if (!block.trim()) continue;
    const m = block.match(/^说话人\s*(\d+)/);
    let start = '';
    let pair = '';
    if (m) {
      const spk = m[1];
      const idx = spkPtr[spk] || 0;
      let count = 0;
      let tStart = '', tEnd = '';
      for (const t of turns) {
        if (t.spk === spk) {
          if (count === idx) { tStart = t.start; start = t.start; break; }
          count++;
        }
      }
      pair = `${spk}-${idx}`;
      spkPtr[spk] = idx + 1;
      block = '## ' + block;
    }
    block = applySpeakerNamesToMd(block);
    html += `<div class="proc-seg" data-start="${start}" data-pair="${pair}">${sanitizeMdHtml(marked.parse(escapeHtml(block)))}</div>`;
  }
  return html;
}

// 对照视图：左原文逐句，右整理段；按时间区间关联（精确），hover 只高亮不跳，点击定位音频
function renderCompare(md, sentences) {
  if (!sentences || !sentences.length) {
    return { rawHtml: '<p class="empty-state">（暂无原句）</p>', procHtml: '', segs: [] };
  }
  // 左：原文逐句（带时间区间）
  const rawHtml = sentences.map((s, i) =>
    `<div class="compare-raw-line" data-idx="${i}" data-start="${s.start}" data-end="${s.end}">` +
    `<span class="ts">[${fmtTs(s.start)}]</span>` +
    `<span class="spk ${spkClass(s.spk)}">${escapeHtml(spkLabel(s.spk))}</span>` +
    `<span>${escapeHtml(s.text)}</span></div>`
  ).join('');

  // 右：整理段，按"说话人第 N 次发言"映射到原文时间区间
  let procHtml = '';
  const segs = [];
  if (md) {
    const turns = buildSpeakerTurns(sentences);
    const last = sentences[sentences.length - 1];
    const lastEnd = (last && (last.end || last.start)) || 0;
    const starts = [];
    const blocks = [];
    let turnPtr = 0;
    const fallbackStart = turns.length ? turns[turns.length - 1].start : 0;
    for (const part of md.split(/^## /m)) {
      if (!part.trim()) continue;
      const m = part.match(/^(?:说话人|speaker)\s*(\d+)/i);
      if (!m) continue;
      // 按 md 段顺序依次对应原文 turn 时间（单调递增，不重叠）
      const st = turnPtr < turns.length ? turns[turnPtr].start : fallbackStart;
      turnPtr++;
      starts.push(st);
      blocks.push('## ' + part);
    }
    for (let i = 0; i < blocks.length; i++) {
      const end = i + 1 < starts.length ? starts[i + 1] : lastEnd;
      segs.push({ start: starts[i], end });
      procHtml += `<div class="compare-proc-block" data-start="${starts[i]}" data-end="${end}">${sanitizeMdHtml(marked.parse(escapeHtml(applySpeakerNamesToMd(blocks[i]))))}</div>`;
    }
  } else {
    procHtml = '<p class="empty-state">（暂无整理版）</p>';
  }
  _compareSegs = segs;
  lastCompareScrollIdx = -1;
  return { rawHtml, procHtml, segs };
}

// hover 跨栏高亮（按时间区间，只高亮不滚动，避免乱跳）；点击定位音频
// P6: 用事件委托（每栏一个 mouseover/mouseout/click）替代每行绑 3 个监听器，
// 长会议数百行时不再随 renderAll 反复重绑 O(n) 监听器。
function setupCompareHover(sentences, segs) {
  const rawCol = document.getElementById('compare-raw-body');
  const procCol = document.getElementById('compare-processed-body');
  if (!segs || !segs.length) return;
  const clearHover = () => {
    rawCol.querySelectorAll('.compare-link-active').forEach(l => l.classList.remove('compare-link-active'));
    procCol.querySelectorAll('.compare-link-active').forEach(b => b.classList.remove('compare-link-active'));
  };
  const leaving = (container) => (e) => {
    const el = e.target.closest('.compare-raw-line, .compare-proc-block');
    if (el && (!e.relatedTarget || !el.contains(e.relatedTarget))) clearHover();
  };
  rawCol.onmouseover = (e) => {
    const line = e.target.closest('.compare-raw-line'); if (!line) return;
    const sent = sentences[Number(line.dataset.idx)]; if (!sent) return;
    clearHover(); line.classList.add('compare-link-active');
    procCol.querySelectorAll('.compare-proc-block').forEach((b, i) => {
      const seg = segs[i];
      if (seg && sent.start >= seg.start && sent.start < seg.end) b.classList.add('compare-link-active');
    });
  };
  rawCol.onmouseout = leaving(rawCol);
  rawCol.onclick = (e) => {
    const line = e.target.closest('.compare-raw-line'); if (!line) return;
    const sent = sentences[Number(line.dataset.idx)];
    if (sent) audioPlayer.currentTime = sent.start / 1000;
  };
  procCol.onmouseover = (e) => {
    const block = e.target.closest('.compare-proc-block'); if (!block) return;
    const blocks = Array.from(procCol.querySelectorAll('.compare-proc-block'));
    const seg = segs[blocks.indexOf(block)]; if (!seg) return;
    clearHover(); block.classList.add('compare-link-active');
    rawCol.querySelectorAll('.compare-raw-line').forEach((line, idx) => {
      const s = sentences[idx];
      if (s && s.start >= seg.start && s.start < seg.end) line.classList.add('compare-link-active');
    });
  };
  procCol.onmouseout = leaving(procCol);
  procCol.onclick = (e) => {
    const block = e.target.closest('.compare-proc-block'); if (!block) return;
    const blocks = Array.from(procCol.querySelectorAll('.compare-proc-block'));
    const seg = segs[blocks.indexOf(block)];
    if (seg) audioPlayer.currentTime = seg.start / 1000;
  };
}

function renderAll() {
  invalidateDomCache();  // P3: 即将重建 DOM，缓存作废，渲染后重填
  renderSpeakersBar(allSpkCount);
  renderTimeline();
  renderTopicTimeline();
  renderRaw(document.getElementById('transcript'), allSentences, true);
  const procEl = document.getElementById('processed-md');
  if (missingTranscript) {
    procEl.textContent = '录音已保存，暂无可整理的逐字稿。';
  } else if (!currentProcessed && currentStatus === 'asr_done') {
    procEl.innerHTML = `<div class="empty-cta"><p class="empty-state">原文已识别完成，如果检查没有问题，就可以开始整理会议纪要了</p><button class="primary start-polish-btn">开始整理</button></div>`;
    procEl.querySelector('.start-polish-btn').addEventListener('click', openPolishSetup);
  } else {
    procEl.innerHTML = renderProcessedSegments(currentProcessed, allSentences);
  }
  const sumEl = document.getElementById('summary-md');
  if (missingTranscript && !hasSummaryContent()) {
    sumEl.textContent = '暂时没有可用的字幕，请在右上角更多操作中重试二次识别。';
  } else if (resumeMinutesAvailable && !hasSummaryContent()) {
    sumEl.innerHTML = '<div class="empty-cta"><p class="empty-state">原文已保存，可从上次中断的地方继续整理。</p><button class="primary continue-minutes">继续整理</button></div>';
    sumEl.querySelector('.continue-minutes').addEventListener('click', () => resumeBtn.click());
  } else if (!currentSummaryJson && !currentSummary && currentStatus === 'asr_done') {
    sumEl.innerHTML = `<div class="empty-cta"><p class="empty-state">语音转写已完成，点击一键生成结构化 AI 会议纪要、决议与待办</p><button class="primary start-polish-btn">一键生成 AI 纪要</button></div>`;
    sumEl.querySelector('.start-polish-btn').addEventListener('click', openPolishSetup);
  } else {
    if (!hasSummaryContent() && isProcessingStatus(currentStatus)) {
      sumEl.innerHTML = '<p class="empty-state">' + (currentStatus === 'live_recording'
        ? '结束录制后生成 AI 纪要。讨论过程请查看「实时纪要」。'
        : '正在处理会议内容，AI 纪要生成后将自动显示。') + '</p>';
    } else {
      sumEl.innerHTML = currentSummaryJson ? renderSummaryJson(currentSummaryJson) : renderMd(currentSummary);
    }
  }
  renderNotesSection();
  applySpeakerFilterToTranscript();
  syncLayoutMode();
  // 对照视图：左原文逐句，右整理段独立；hover 跨栏关键词定位
  const cmp = renderCompare(currentProcessed, allSentences);
  document.getElementById('compare-raw-body').innerHTML = cmp.rawHtml;
  document.getElementById('compare-processed-body').innerHTML = cmp.procHtml;
  setupCompareHover(allSentences, cmp.segs);
  // P3: 重建完毕，填缓存供 timeupdate 高频查询复用
  _transcriptLines = document.querySelectorAll('#transcript .transcript-line');
  _compareRawLines = document.querySelectorAll('#compare-raw-body .compare-raw-line');
  _compareProcBlocks = document.querySelectorAll('#compare-processed-body .compare-proc-block');
  _procSegs = document.querySelectorAll('#processed-md .proc-seg[data-start]:not([data-start=""])');
  activeLine = null;
  lastIdx = -1;
  updateEditButtons();
  updateCopyMinutesButtons();
  updateTitleOverflow();
}

// === 整理版 / 总结 二次编辑 ===
let editingTab = null;   // 'processed' | 'summary' | null
let editDirty = false;

function updateEditButtons() {
  const reviewBtn = document.getElementById('sum-review-btn');
  const pending = Array.isArray(currentSummaryJson?.open_questions)
    ? currentSummaryJson.open_questions.filter(needsMinutesReview).length : 0;
  if (reviewBtn) {
    reviewBtn.classList.toggle('hidden', !pending);
    reviewBtn.textContent = '查看 ' + pending + ' 项待核对';
  }
  const procTools = document.getElementById('proc-tools');
  const sumTools = document.getElementById('sum-tools');
  if (procTools) procTools.classList.toggle('hidden', !currentProcessed || editingTab === 'processed');
  if (sumTools) sumTools.classList.toggle('hidden', (!currentSummary && !currentSummaryJson) || editingTab === 'summary');
}

async function cancelEdit() {
  if (editDirty && !await confirmDialog('有未保存的修改，确定放弃？')) return;
  editingTab = null;
  editDirty = false;
  renderAll();
}

// --- 整理版编辑 ---
document.getElementById('proc-edit-btn').addEventListener('click', () => {
  editingTab = 'processed';
  editDirty = false;
  document.getElementById('proc-tools').classList.add('hidden');
  const el = document.getElementById('processed-md');
  el.innerHTML = `
    <textarea id="proc-edit-text" class="md-editor" rows="22" aria-label="整理版 markdown"></textarea>
    <div class="md-edit-bar">
      <span id="proc-edit-hint" class="md-edit-hint"></span>
      <button id="proc-edit-cancel" type="button">取消</button>
      <button id="proc-edit-save" type="button" class="primary">保存</button>
    </div>`;
  const ta = document.getElementById('proc-edit-text');
  ta.value = currentProcessed;
  ta.addEventListener('input', () => { editDirty = true; });
  document.getElementById('proc-edit-cancel').addEventListener('click', cancelEdit);
  document.getElementById('proc-edit-save').addEventListener('click', async () => {
    const hint = document.getElementById('proc-edit-hint');
    const saveBtn = document.getElementById('proc-edit-save');
    saveBtn.disabled = true;
    hint.textContent = '';
    try {
      const r = await fetch(`/api/meetings/${meetingId}/processed`, {
        method: 'PUT', headers: {'Content-Type':'application/json'},
        body: JSON.stringify({ text: ta.value })
      });
      if (!r.ok) {
        const err = await r.json().catch(() => ({}));
        throw new Error(err.detail || '保存失败');
      }
      currentProcessed = ta.value;
      editingTab = null;
      editDirty = false;
      renderAll();
    } catch (e) {
      hint.textContent = '保存失败: ' + e.message;
    } finally {
      saveBtn.disabled = false;
    }
  });
  ta.focus();
});

// --- 总结编辑 ---
document.getElementById('sum-edit-btn').addEventListener('click', () => {
  editingTab = 'summary';
  editDirty = false;
  document.getElementById('sum-tools').classList.add('hidden');
  const el = document.getElementById('summary-md');
  const editBar = `
    <div class="md-edit-bar">
      <span id="sum-edit-hint" class="md-edit-hint"></span>
      <button id="sum-edit-cancel" type="button">取消</button>
      <button id="sum-edit-save" type="button" class="primary">保存</button>
    </div>`;
  if (currentSummaryJson) {
    el.innerHTML = `
      <div class="sum-edit">
        <label class="sum-edit-field">概述<textarea id="sum-edit-summary" class="md-editor" rows="3"></textarea></label>
        <label class="sum-edit-field">核心要点（一行一条，行尾可带 [m:ss] 时间戳）<textarea id="sum-edit-keypoints" class="md-editor" rows="4"></textarea></label>
        <label class="sum-edit-field">决议（一行一条，行尾可带 [m:ss] 时间戳）<textarea id="sum-edit-decisions" class="md-editor" rows="4"></textarea></label>
        <label class="sum-edit-field">待办（一行一条，行尾可带 [m:ss] 时间戳）<textarea id="sum-edit-actions" class="md-editor" rows="4"></textarea></label>
        <label class="sum-edit-field">待讨论（一行一条，行尾可带 [m:ss] 时间戳）<textarea id="sum-edit-open" class="md-editor" rows="3"></textarea></label>
      </div>${editBar}`;
    document.getElementById('sum-edit-summary').value = currentSummaryJson.summary || '';
    document.getElementById('sum-edit-keypoints').value = (currentSummaryJson.key_points || []).map(summaryItemToLine).join('\n');
    document.getElementById('sum-edit-decisions').value = (currentSummaryJson.decisions || []).map(summaryItemToLine).join('\n');
    document.getElementById('sum-edit-actions').value = (currentSummaryJson.action_items || []).map(summaryItemToLine).join('\n');
    document.getElementById('sum-edit-open').value = (currentSummaryJson.open_questions || []).map(summaryItemToLine).join('\n');
  } else {
    el.innerHTML = `<textarea id="sum-edit-text" class="md-editor" rows="18" aria-label="总结 markdown"></textarea>${editBar}`;
    document.getElementById('sum-edit-text').value = currentSummary;
  }
  el.querySelectorAll('textarea').forEach(t => t.addEventListener('input', () => { editDirty = true; }));
  document.getElementById('sum-edit-cancel').addEventListener('click', cancelEdit);
  document.getElementById('sum-edit-save').addEventListener('click', async () => {
    const hint = document.getElementById('sum-edit-hint');
    const saveBtn = document.getElementById('sum-edit-save');
    let payload;
    if (currentSummaryJson) {
      const splitItems = id => document.getElementById(id).value.split('\n').map(s => s.trim()).filter(Boolean).map(summaryLineToItem);
      payload = { summary_json: {
        ...currentSummaryJson,
        summary: document.getElementById('sum-edit-summary').value.trim(),
        key_points: splitItems('sum-edit-keypoints'),
        decisions: splitItems('sum-edit-decisions'),
        action_items: splitItems('sum-edit-actions'),
        open_questions: splitItems('sum-edit-open'),
      }};
    } else {
      payload = { text: document.getElementById('sum-edit-text').value };
    }
    saveBtn.disabled = true;
    hint.textContent = '';
    try {
      const r = await fetch(`/api/meetings/${meetingId}/summary`, {
        method: 'PUT', headers: {'Content-Type':'application/json'},
        body: JSON.stringify(payload)
      });
      if (!r.ok) {
        const err = await r.json().catch(() => ({}));
        throw new Error(err.detail || '保存失败');
      }
      editingTab = null;
      editDirty = false;
      await load();
    } catch (e) {
      hint.textContent = '保存失败: ' + e.message;
    } finally {
      saveBtn.disabled = false;
    }
  });
  const first = el.querySelector('textarea');
  if (first) first.focus();
});

function applySpeakerFilterToTranscript() {
  const lines = document.querySelectorAll('#transcript .transcript-line');
  let visibleCount = 0;
  for (const line of lines) {
    const idx = Number(line.dataset.idx);
    const s = allSentences[idx];
    const hide = activeSpeakerFilter !== null && s && Number(s.spk) !== activeSpeakerFilter;
    line.classList.toggle('spk-filtered-out', hide);
    if (!hide) visibleCount++;
  }
  document.querySelectorAll('#speakers-bar .spk-chip').forEach(ch => {
    const on = activeSpeakerFilter !== null && Number(ch.dataset.spk) === activeSpeakerFilter;
    ch.classList.toggle('filter-active', on);
    const fb = ch.querySelector('.spk-filter-btn');
    if (fb) fb.setAttribute('aria-pressed', String(on));
  });
  const badge = document.getElementById('spk-filter-badge');
  const paneHead = document.querySelector('#tab-raw .pane-header');
  if (badge) {
    if (activeSpeakerFilter !== null) {
      badge.textContent = `只看：${spkLabel(activeSpeakerFilter)}（${visibleCount} 句）×`;
      badge.classList.remove('hidden');
      if (paneHead) paneHead.classList.add('has-filter');
    } else {
      badge.classList.add('hidden');
      if (paneHead) paneHead.classList.remove('has-filter');
    }
  }
}

function setSpeakerFilter(spk) {
  activeSpeakerFilter = (activeSpeakerFilter === spk) ? null : spk;
  applySpeakerFilterToTranscript();
  // D07: 窄窗下选中说话人筛选后若停在非原文 Tab，自动切到原文并显示筛选条
  if (activeSpeakerFilter !== null && !isDualPaneMode()) {
    const rawTab = document.querySelector('.tab-btn[data-tab="raw"]');
    if (rawTab && !document.getElementById('tab-raw').classList.contains('active')) rawTab.click();
  }
  const q = document.getElementById('search-input')?.value;
  if (q && q.trim()) doSearch(q);
}

const spkFilterBadge = document.getElementById('spk-filter-badge');
if (spkFilterBadge) {
  spkFilterBadge.addEventListener('click', () => setSpeakerFilter(null));
}

function renderSpeakersBar(count) {
  const bar = document.getElementById('speakers-bar');
  if (!count) {
    bar.innerHTML = '';
    bar.classList.add('hidden');
    const mergeBtn = document.getElementById('merge-speakers-btn');
    if (mergeBtn) mergeBtn.classList.add('hidden');
    return;
  }
  bar.classList.remove('hidden');
  bar.innerHTML = `<span class="label">说话人（${count}）</span>`;
  for (let i = 0; i < count; i++) {
    const chip = document.createElement('span');
    const on = activeSpeakerFilter === i;
    const name = spkLabel(i);
    chip.className = `spk-chip ${spkClass(i)}${on ? ' filter-active' : ''}`;
    chip.dataset.spk = i;
    chip.innerHTML =
      `<button type="button" class="spk-filter-btn" aria-pressed="${on}" title="点击筛选只看 ${escapeHtml(name)} 的发言">${escapeHtml(name)}</button>` +
      `<button type="button" class="spk-edit-btn" title="重命名 ${escapeHtml(name)}" aria-label="重命名 ${escapeHtml(name)}">✎</button>`;
    chip.querySelector('.spk-filter-btn').addEventListener('click', () => {
      if (mergeMode) { onMergeChipClick(i, chip); return; }
      setSpeakerFilter(i);
    });
    chip.querySelector('.spk-edit-btn').addEventListener('click', (e) => {
      e.stopPropagation();
      if (mergeMode) { onMergeChipClick(i, chip); return; }
      editSpeaker(i);
    });
    bar.appendChild(chip);
  }
  // 合并按钮：≥2 个说话人才有意义
  const mergeBtn = document.getElementById('merge-speakers-btn');
  if (mergeBtn) mergeBtn.classList.toggle('hidden', count < 2);
}

function renderTimeline() {
  const el = document.getElementById('speaker-timeline');
  if (!el) return;
  if (!allSentences.length) { el.innerHTML = ''; return; }
  const dur = {}, firstIdx = {};
  for (let i = 0; i < allSentences.length; i++) {
    const s = allSentences[i];
    const spk = Number(s.spk);
    dur[spk] = (dur[spk] || 0) + Math.max(100, (s.end || s.start) - s.start);
    if (!(spk in firstIdx)) firstIdx[spk] = i;
  }
  const spks = Object.keys(dur).map(Number).sort((a, b) => a - b);
  const total = spks.reduce((a, s) => a + dur[s], 0) || 1;
  el.innerHTML = spks.map(spk => {
    const pct = (dur[spk] / total) * 100;
    const compact = pct < 9 || spks.length > 8;
    const labelHtml = compact ? '' : `<span>${escapeHtml(spkLabel(spk))} ${pct.toFixed(0)}%</span>`;
    return `<div class="tl-seg${compact ? ' tl-compact' : ''}" data-spk="${spk}" role="button" tabindex="0" style="flex:${dur[spk]};background:var(--tl-bg-${spk % 7})" title="${escapeHtml(spkLabel(spk))} · 发言 ${pct.toFixed(0)}%，点击定位">${labelHtml}</div>`;
  }).join('');
  el.querySelectorAll('.tl-seg').forEach(seg => {
    const go = () => {
      const spk = Number(seg.dataset.spk);
      const idx = firstIdx[spk] ?? 0;
      jumpToSentence(idx, true);
    };
    seg.addEventListener('click', go);
    seg.addEventListener('keydown', e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); go(); } });
  });
}

function highlightTimelineSpeaker(ms) {
  const segs = document.querySelectorAll('#speaker-timeline .tl-seg');
  if (!segs.length || !allSentences.length) return;
  let idx = 0;
  for (let i = 0; i < allSentences.length; i++) {
    if (allSentences[i].start <= ms) idx = i; else break;
  }
  const cur = allSentences[idx] ? Number(allSentences[idx].spk) : -1;
  segs.forEach(seg => seg.classList.toggle('speaking', Number(seg.dataset.spk) === cur));
}

// === v0.7 (3.2) 个人笔记层：独立存储，锚定原句 idx，重新整理不丢 ===

function rebuildNotesIndex() {
  notesBySentence = {};
  for (const n of meetingNotes) {
    const a = n.anchor;
    if (a && a.type === 'sentence') {
      (notesBySentence[a.idx] = notesBySentence[a.idx] || []).push(n);
    }
  }
}

async function refreshNotes() {
  const rawPanel = document.getElementById('tab-raw');
  const prevScroll = rawPanel ? rawPanel.scrollTop : 0;
  const prevActiveIdx = lastIdx;
  try {
    const d = await fetch(`/api/meetings/${meetingId}/notes`).then(r => r.json());
    meetingNotes = d.notes || [];
  } catch (e) { /* 网络瞬断时保留旧数据 */ }
  rebuildNotesIndex();
  renderRaw(document.getElementById('transcript'), allSentences, true);
  _transcriptLines = document.querySelectorAll('#transcript .transcript-line');
  // D06: 写/删笔记重绘原文后立即恢复说话人筛选、高亮与滚动位置
  applySpeakerFilterToTranscript();
  if (prevActiveIdx >= 0) setActiveTranscriptLine(prevActiveIdx, false);
  if (rawPanel) rawPanel.scrollTop = prevScroll;
  renderNotesSection();
  updateCopyMinutesButtons();
  doSearch(document.getElementById('search-input').value);
}

function noteSortKey(n) {
  const a = n.anchor;
  if (a && a.type === 'sentence' && allSentences[a.idx]) return allSentences[a.idx].start;
  return Number.MAX_SAFE_INTEGER;  // 自由笔记排在锚定笔记之后
}

function renderNotesSection() {
  const wrap = document.getElementById('notes-section');
  if (!wrap) return;
  const showable = meetingNotes.length > 0 || ['asr_done', 'done'].includes(currentStatus);
  wrap.classList.toggle('hidden', !showable);
  if (!showable) return;
  document.getElementById('notes-count').textContent = meetingNotes.length ? `（${meetingNotes.length}）` : '';
  const toggleBtn = document.getElementById('notes-toggle');
  toggleBtn.setAttribute('aria-expanded', String(notesPanelOpen));
  toggleBtn.querySelector('.notes-caret').textContent = notesPanelOpen ? '▾' : '▸';
  const list = document.getElementById('notes-list');
  list.classList.toggle('hidden', !notesPanelOpen);
  if (!notesPanelOpen) return;
  const sorted = [...meetingNotes].sort((a, b) => noteSortKey(a) - noteSortKey(b));
  list.innerHTML = sorted.map(n => {
    const a = n.anchor;
    let loc = '<span class="note-free-tag">全局</span>';
    if (a && a.type === 'sentence' && allSentences[a.idx]) {
      const s = allSentences[a.idx];
      loc = `<button type="button" class="ts-chip" data-sec="${s.start / 1000}" data-idx="${a.idx}" title="跳到锚定的原句">${fmtTs(s.start)}</button>`;
    }
    const star = n.important ? '<span class="important-star" title="AI 纪要重点">★</span>' : '';
    return `<div class="note-item" data-id="${escapeHtml(n.id)}">${loc}<span class="note-text">${star}${escapeHtml(n.text)}</span><span class="note-ops"><button type="button" class="mini" data-act="edit">改</button><button type="button" class="mini" data-act="del">删</button></span></div>`;
  }).join('') || '<p class="notes-empty">还没有笔记。在「原文」里把鼠标移到某句上点 ✎ 写锚定笔记，或点右上「＋ 写笔记」写全局笔记。笔记独立保存，重新整理不会丢。</p>';
}

// 笔记区交互（折叠/新增/跳转/编辑/删除）走一个委托
document.getElementById('notes-section').addEventListener('click', async (e) => {
  if (e.target.closest('#note-add-free')) { openNoteModal(null); return; }
  if (e.target.closest('#notes-toggle')) { notesPanelOpen = !notesPanelOpen; renderNotesSection(); return; }
  const chip = e.target.closest('.ts-chip');
  if (chip) {
    e.stopPropagation();  // tab-summary 层还有一个 chip 委托，别重复处理
    const idx = Number(chip.dataset.idx);
    if (chip.dataset.idx !== undefined && allSentences[idx]) jumpToSentence(idx, true);
    else seekToSec(chip.dataset.sec);
    return;
  }
  const op = e.target.closest('.note-ops [data-act]');
  if (!op) return;
  const item = op.closest('.note-item');
  const note = meetingNotes.find(n => n.id === item.dataset.id);
  if (!note) return;
  if (op.dataset.act === 'edit') {
    openNoteModal(null, note);
  } else if (op.dataset.act === 'del') {
    if (!await confirmDialog('删除这条笔记？')) return;
    try {
      const r = await fetch(`/api/meetings/${meetingId}/notes/${encodeURIComponent(note.id)}`, { method: 'DELETE' });
      if (!r.ok) throw new Error('删除失败');
      await refreshNotes();
    } catch (err) { await alertDialog('删除失败: ' + err.message); }
  }
});

const noteModal = document.getElementById('note-modal');
let noteModalCtx = null;  // {mode: 'create'|'edit', idx, note}
function openNoteModal(idx, note) {
  noteModalCtx = { mode: note ? 'edit' : 'create', idx: note ? null : idx, note: note || null };
  document.getElementById('note-modal-title').textContent = note ? '编辑笔记' : '写笔记';
  const anchorEl = document.getElementById('note-modal-anchor');
  const a = note && note.anchor;
  const ai = note ? (a && a.type === 'sentence' ? a.idx : null) : idx;
  if (ai != null && allSentences[ai]) {
    anchorEl.textContent = `锚定原句 [${fmtTs(allSentences[ai].start)}]：${allSentences[ai].text.slice(0, 50)}`;
  } else {
    anchorEl.textContent = '全局笔记（不锚定具体句子）';
  }
  document.getElementById('note-text').value = note ? note.text : '';
  document.getElementById('note-important').checked = !!note?.important;
  document.getElementById('note-delete').classList.toggle('hidden', !note);
  document.getElementById('note-hint').textContent = '';
  openModal(noteModal, { focus: '#note-text' });
}
document.getElementById('note-cancel').addEventListener('click', () => closeModal(noteModal));
noteModal.addEventListener('click', e => { if (e.target === noteModal) closeModal(noteModal); });
document.getElementById('note-save').addEventListener('click', async () => {
  const hint = document.getElementById('note-hint');
  const saveBtn = document.getElementById('note-save');
  const text = document.getElementById('note-text').value.trim();
  if (!text) { hint.textContent = '笔记内容不能为空'; return; }
  saveBtn.disabled = true;
  hint.textContent = '';
  try {
    let r;
    const important = document.getElementById('note-important').checked;
    if (noteModalCtx.mode === 'edit') {
      r = await fetch(`/api/meetings/${meetingId}/notes/${encodeURIComponent(noteModalCtx.note.id)}`, {
        method: 'PUT', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({ text, important })
      });
    } else {
      const body = { text, important };
      if (noteModalCtx.idx != null) body.anchor = { type: 'sentence', idx: noteModalCtx.idx };
      r = await fetch(`/api/meetings/${meetingId}/notes`, {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify(body)
      });
    }
    if (!r.ok) {
      const err = await r.json().catch(() => ({}));
      throw new Error(err.detail || '保存失败');
    }
    closeModal(noteModal);
    await refreshNotes();
  } catch (e2) {
    hint.textContent = '保存失败: ' + e2.message;
  } finally {
    saveBtn.disabled = false;
  }
});
document.getElementById('note-delete').addEventListener('click', async () => {
  if (!noteModalCtx || noteModalCtx.mode !== 'edit') return;
  if (!await confirmDialog('删除这条笔记？')) return;
  try {
    const r = await fetch(`/api/meetings/${meetingId}/notes/${encodeURIComponent(noteModalCtx.note.id)}`, { method: 'DELETE' });
    if (!r.ok) throw new Error('删除失败');
    closeModal(noteModal);
    await refreshNotes();
  } catch (e) { await alertDialog('删除失败: ' + e.message); }
});

// 总结 tab 的纪要时间戳 chip（含笔记区之外 summary-md 里的）
document.getElementById('tab-summary').addEventListener('click', e => {
  const chip = e.target.closest('.ts-chip');
  if (!chip) return;
  const idx = Number(chip.dataset.idx);
  if (chip.dataset.idx !== undefined && allSentences[idx]) { jumpToSentence(idx, true); return; }
  const seconds = Number(chip.dataset.sec);
  if (allSentences.length && Number.isFinite(seconds)) jumpToSentence(findSentenceIdxAt(seconds), false);
  seekToSec(seconds);
});

// === v0.7 (3.3) 议题时间轴：LLM 给初值，人可校正（编辑态点段改属性） ===

function findSentenceIdxAt(sec) {
  let idx = 0;
  for (let i = 0; i < allSentences.length; i++) {
    if (allSentences[i].start <= sec * 1000) idx = i; else break;
  }
  return idx;
}

function topicSegTitle(s) {
  const first = allSentences.find(x => x.start >= s.start * 1000 && x.start < s.end * 1000);
  const preview = first ? `\n首句：${first.text.slice(0, 50)}` : '';
  return `${s.topic} · ${s.phase} · ${fmtSec(s.start)}-${fmtSec(s.end)}${preview}`;
}

function renderTopicTimeline() {
  // 议题异步返回时只更新跳转提示，保留「一键生成」按钮、文本选区和未提交的编辑。
  for (const chip of document.querySelectorAll('#summary-md .ts-chip')) {
    chip.title = tsChipTitle(Number(chip.dataset.sec));
  }
  const wrap = document.getElementById('topic-timeline-wrap');
  const bar = document.getElementById('topic-timeline');
  if (!wrap || !bar) return;
  const segs = (currentTopics && currentTopics.segments) || [];
  wrap.classList.toggle('hidden', allSentences.length === 0);
  document.getElementById('topic-generate-btn').classList.toggle('hidden', segs.length > 0 || isProcessingStatus(currentStatus));
  document.getElementById('topic-tools').classList.toggle('hidden', segs.length === 0);
  document.getElementById('topic-edit-btn').textContent = topicsEditMode ? '完成' : '编辑';
  bar.classList.toggle('edit-mode', topicsEditMode);
  bar.innerHTML = segs.map((s, i) => {
    const dur = Math.max(1, s.end - s.start);
    return `<div class="topic-seg ${TOPIC_PHASE_CLASS[s.phase] || 'ph-discuss'}" data-i="${i}" role="button" tabindex="0" style="flex:${dur}" title="${escapeHtml(topicSegTitle(s))}"><span class="topic-seg-name">${escapeHtml(s.topic)}</span></div>`;
  }).join('');
}

function highlightTopic(ms) {
  const els = document.querySelectorAll('#topic-timeline .topic-seg');
  if (!els.length) return;
  const sec = ms / 1000;
  let cur = -1;
  ((currentTopics && currentTopics.segments) || []).forEach((s, i) => {
    if (sec >= s.start && sec < s.end) cur = i;
  });
  els.forEach((el, i) => el.classList.toggle('playing', i === cur));
}

async function refreshTopics() {
  try {
    const d = await fetch(`/api/meetings/${meetingId}/topics`).then(r => r.json());
    currentTopics = (d && Array.isArray(d.segments) && d.segments.length) ? d : null;
  } catch (e) { /* 网络瞬断时保留旧数据 */ }
  renderTopicTimeline();
}

const topicBar = document.getElementById('topic-timeline');
topicBar.addEventListener('click', e => {
  const seg = e.target.closest('.topic-seg');
  if (!seg) return;
  const s = ((currentTopics && currentTopics.segments) || [])[Number(seg.dataset.i)];
  if (!s) return;
  if (topicsEditMode) { openTopicModal(Number(seg.dataset.i)); return; }
  seekToSec(s.start);
  jumpToSentence(findSentenceIdxAt(s.start), false);
});
topicBar.addEventListener('keydown', e => {
  if (e.key !== 'Enter' && e.key !== ' ') return;
  const seg = e.target.closest('.topic-seg');
  if (seg) { e.preventDefault(); seg.click(); }
});

document.getElementById('topic-edit-btn').addEventListener('click', () => {
  topicsEditMode = !topicsEditMode;
  renderTopicTimeline();
});

async function runTopicGeneration(isRegen) {
  let force = false;
  if (isRegen && currentTopics && currentTopics.manual) {
    if (!await confirmDialog('议题时间轴被手动改过，重新生成会覆盖手动修改，继续？')) return;
    force = true;
  }
  const progBtn = document.getElementById(isRegen && (currentTopics || {}).segments ? 'topic-regen-btn' : 'topic-generate-btn');
  const oldText = progBtn.textContent;
  const btns = [document.getElementById('topic-generate-btn'), document.getElementById('topic-regen-btn')];
  btns.forEach(b => { if (b) b.disabled = true; });
  try {
    const r = await fetch(`/api/meetings/${meetingId}/topics/generate${force ? '?force=1' : ''}`, { method: 'POST' });
    if (!r.ok) {
      const err = await r.json().catch(() => ({}));
      throw new Error(err.detail || '提交失败');
    }
    const { task_id } = await r.json();
    await pollTaskUntilDone(task_id, s => { progBtn.textContent = `生成中… ${s.progress || 0}%`; }, ['done']);
    await refreshTopics();
  } catch (e) {
    await alertDialog('议题时间轴生成失败: ' + e.message);
  } finally {
    btns.forEach(b => { if (b) b.disabled = false; });
    progBtn.textContent = oldText;
  }
}
document.getElementById('topic-regen-btn').addEventListener('click', () => runTopicGeneration(true));
document.getElementById('topic-generate-btn').addEventListener('click', () => runTopicGeneration(false));

const topicModal = document.getElementById('topic-modal');
let topicModalIdx = -1;
function openTopicModal(i) {
  const segs = (currentTopics && currentTopics.segments) || [];
  const s = segs[i];
  if (!s) return;
  topicModalIdx = i;
  document.getElementById('topic-modal-name').value = s.topic;
  const sel = document.getElementById('topic-modal-phase');
  sel.innerHTML = TOPIC_PHASES.map(p => `<option value="${p}">${p}</option>`).join('');
  sel.value = TOPIC_PHASES.includes(s.phase) ? s.phase : '讨论';
  const endInput = document.getElementById('topic-modal-end');
  endInput.value = fmtSec(s.end);
  endInput.disabled = i >= segs.length - 1;  // 末段以会议结尾收边，不给改
  endInput.parentElement.title = i >= segs.length - 1 ? '最后一段的结束时间固定为会议结尾' : '';
  document.getElementById('topic-modal-delete').classList.toggle('hidden', segs.length <= 1);
  document.getElementById('topic-modal-hint').textContent = '';
  openModal(topicModal, { focus: '#topic-modal-name' });
}
document.getElementById('topic-modal-cancel').addEventListener('click', () => closeModal(topicModal));
topicModal.addEventListener('click', e => { if (e.target === topicModal) closeModal(topicModal); });

async function saveTopicSegments(segs) {
  const hint = document.getElementById('topic-modal-hint');
  try {
    const r = await fetch(`/api/meetings/${meetingId}/topics`, {
      method: 'PUT', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ segments: segs })
    });
    const d = await r.json();
    if (!r.ok) throw new Error(d.detail || '保存失败');
    currentTopics = d.topics;
    topicsEditMode = segs.length > 0 ? topicsEditMode : false;
    closeModal(topicModal);
    renderTopicTimeline();
    return true;
  } catch (e) {
    hint.textContent = '保存失败: ' + e.message;
    return false;
  }
}

document.getElementById('topic-modal-save').addEventListener('click', async () => {
  const hint = document.getElementById('topic-modal-hint');
  const segs = JSON.parse(JSON.stringify((currentTopics || {}).segments || []));
  const s = segs[topicModalIdx];
  if (!s) return;
  const name = document.getElementById('topic-modal-name').value.trim();
  if (!name) { hint.textContent = '议题名不能为空'; return; }
  s.topic = name.slice(0, 40);
  s.phase = document.getElementById('topic-modal-phase').value;
  if (topicModalIdx < segs.length - 1) {
    const end = parseClockSec(document.getElementById('topic-modal-end').value);
    if (end === null) { hint.textContent = '结束时间格式：m:ss（如 12:34）'; return; }
    // 边界至少留 1 秒，保证本段与下一段都还有效
    const minEnd = s.start + 1;
    const maxEnd = segs[topicModalIdx + 1].end - 1;
    if (end < minEnd || end > maxEnd) {
      hint.textContent = `结束时间需在 ${fmtSec(minEnd)} 和 ${fmtSec(maxEnd)} 之间`;
      return;
    }
    s.end = end;
    segs[topicModalIdx + 1].start = end;
  }
  await saveTopicSegments(segs);
});

document.getElementById('topic-modal-delete').addEventListener('click', async () => {
  const segs = JSON.parse(JSON.stringify((currentTopics || {}).segments || []));
  if (segs.length <= 1 || topicModalIdx < 0) return;
  if (!await confirmDialog(`删除「${segs[topicModalIdx].topic}」？该段时间会并入相邻段。`)) return;
  if (topicModalIdx === 0) {
    segs[1].start = segs[0].start;  // 删首段：时间并入后一段
    segs.shift();
  } else {
    segs[topicModalIdx - 1].end = segs[topicModalIdx].end;  // 并入前一段
    segs.splice(topicModalIdx, 1);
  }
  await saveTopicSegments(segs);
});

async function editSpeaker(spk) {
  const fallback = `说话人${spk}`;
  const cur = speakerNames[String(spk)] || fallback;
  const name = await promptDialog(`给「${cur}」起个真实名字（留空恢复默认）:`, cur === fallback ? '' : cur);
  if (name === null) return;
  const trimmed = name.trim();
  if (trimmed && trimmed !== fallback) {
    speakerNames[String(spk)] = trimmed;
  } else {
    delete speakerNames[String(spk)];
  }
  try {
    await fetch(`/api/meetings/${meetingId}/speakers`, {
      method: 'PUT', headers: {'Content-Type':'application/json'},
      body: JSON.stringify({ names: speakerNames })
    });
  } catch (e) { await alertDialog('保存失败: ' + e.message); }
  renderAll();
  doSearch(document.getElementById('search-input').value);
}

// === P0.3 说话人合并（纯 meta 重映射，不动音频） ===
let mergeMode = false;
let mergeSource = null;  // 要被并入的说话人 id
const mergeHintEl = document.getElementById('merge-hint');
const mergeCancelBtn = document.getElementById('merge-cancel-btn');
document.getElementById('merge-speakers-btn').addEventListener('click', () => {
  if (mergeMode) { cancelMerge(); return; }
  mergeMode = true; mergeSource = null;
  document.getElementById('speakers-bar').classList.add('merge-active');
  mergeCancelBtn.classList.remove('hidden');
  setMergeHint('点要被并入的说话人（它的所有句子会归到另一个）');
});
mergeCancelBtn.addEventListener('click', cancelMerge);
document.addEventListener('keydown', e => { if (e.key === 'Escape' && mergeMode) cancelMerge(); });
function setMergeHint(t) {
  mergeHintEl.textContent = t;
  mergeHintEl.classList.toggle('hidden', !t);
}
function cancelMerge() {
  mergeMode = false; mergeSource = null;
  document.getElementById('speakers-bar').classList.remove('merge-active');
  document.querySelectorAll('#speakers-bar .spk-chip.merge-src').forEach(c => c.classList.remove('merge-src'));
  mergeCancelBtn.classList.add('hidden');
  setMergeHint('');
}
async function onMergeChipClick(i, chip) {
  if (mergeSource === null) {
    mergeSource = i;
    document.querySelectorAll('#speakers-bar .spk-chip').forEach(c => c.classList.remove('merge-src'));
    chip.classList.add('merge-src');
    setMergeHint(`已选「${spkLabel(i)}」作为被并入方，再点要保留的说话人（可再点「${spkLabel(i)}」取消）`);
    return;
  }
  if (i === mergeSource) { cancelMerge(); return; }
  const src = mergeSource, tgt = i;
  cancelMerge();
  if (!await confirmDialog(`把「${spkLabel(src)}」并入「${spkLabel(tgt)}」？前者所有句子会归到后者，可在详情页继续校对。`)) return;
  try {
    const r = await fetch(`/api/meetings/${meetingId}/speakers/remap`, {
      method: 'POST', headers: {'Content-Type':'application/json'},
      body: JSON.stringify({ map: { [src]: tgt } })
    });
    const d = await r.json().catch(() => ({}));
    if (d && d.ok) { load(); }
    else { await alertDialog('合并失败：' + (d?.detail || '未知错误')); }
  } catch (e) { await alertDialog('合并失败：' + e.message); }
}

let editingIdx = -1;
const editModal = document.getElementById('edit-modal');
const editText = document.getElementById('edit-text');
const editHint = document.getElementById('edit-hint');
const wordCheck = document.getElementById('edit-add-hotword');
const wordInput = document.getElementById('edit-word');
const wordField = document.getElementById('word-field');
let editingSource;
function suggestWord() {
  const before = editingSource.text;
  const after = editText.value;
  const selected = after.slice(editText.selectionStart, editText.selectionEnd).trim();
  if (selected && selected.length <= 24) return selected;
  let i = 0, j = 0;
  while (i < before.length && before[i] === after[i]) i++;
  while (i+j < Math.min(before.length, after.length) &&
         before[before.length-1-j] === after[after.length-1-j]) j++;
  const candidate = after.slice(i, after.length-j).trim();
  return candidate.length >= 2 && candidate.length <= 24 && candidate !== after ? candidate : '';
}
wordCheck.onchange = () => {
  wordField.classList.toggle('hidden', !wordCheck.checked);
  if (wordCheck.checked) {
    wordInput.value = suggestWord();
    wordInput.focus();
  }
};
editText.onselect = () => {
  if (wordCheck.checked && editText.selectionEnd > editText.selectionStart) wordInput.value = suggestWord();
};
function editSentence(idx) {
  if (!allSentences[idx]) return;
  editingIdx = idx;
  editingSource = allSentences[idx];
  editText.value = editingSource.text;
  wordField.classList.add('hidden');
  wordInput.value = '';
  const review = document.getElementById('edit-review');
  review.classList.toggle('hidden', !editingSource.review);
  review.textContent = editingSource.review ? reviewLabel(editingSource.review) + '。保存即确认下方原话。' : '';
  // P0.3: 说话人下拉（含"新建"用于拆分）
  const sel = document.getElementById('edit-speaker');
  sel.innerHTML = '';
  for (let i = 0; i < Math.max(allSpkCount, editingSource.spk + 1); i++) {
    const o = document.createElement('option');
    o.value = i; o.textContent = spkLabel(i);
    sel.appendChild(o);
  }
  const newOpt = document.createElement('option');
  newOpt.value = 'new'; newOpt.textContent = '➕ 新建说话人（拆分）';
  sel.appendChild(newOpt);
  sel.value = String(allSentences[idx].spk);
  document.getElementById('edit-add-hotword').checked = false;
  editHint.textContent = '';
  editHint.style.color = '';
  openModal(editModal, { focus: '#edit-text', onEsc: () => closeModal(editModal) });
}
document.getElementById('edit-cancel').addEventListener('click', () => closeModal(editModal));
editModal.addEventListener('click', e => { if (e.target === editModal) closeModal(editModal); });
document.getElementById('edit-save').addEventListener('click', async () => {
  if (editingIdx < 0) return;
  const text = editText.value.trim();
  if (!text) { editHint.textContent = '内容不能为空'; editHint.style.color = 'var(--seal)'; return; }
  const sel = document.getElementById('edit-speaker');
  const speakerChanged = sel && (sel.value === 'new' || Number(sel.value) !== editingSource.spk);
  try {
    const r = await fetch(`/api/meetings/${meetingId}/sentence`, {
      method: 'PUT', headers: {'Content-Type':'application/json'},
      body: JSON.stringify({ index: editingIdx, text, previous: editingSource.text,
        utterance_id: editingSource.utterance_id ?? null, revision: editingSource.revision ?? 0,
        speaker: speakerChanged ? (sel.value === 'new' ? 'new' : Number(sel.value)) : undefined,
        hotword: wordCheck.checked ? wordInput.value.trim() : undefined })
    });
    if (!r.ok) {
      const err = await r.json().catch(() => ({}));
      throw new Error(err.detail || '保存失败');
    }
    const saved = await r.json();
    allSentences[editingIdx] = saved.sentence;
    updateReview(saved.summary_stale);
    let msg = wordCheck.checked
      ? (saved.word_saved ? '已保存原话和常用词' : '原话已保存，常用词写入失败')
      : '已保存';
    if (speakerChanged) msg += '，已调整说话人';
    editHint.style.color = 'var(--moss)';
    editHint.textContent = msg;
    setTimeout(() => {
      closeModal(editModal);
      if (speakerChanged) {
        load();  // 说话人变了要重拉全部（spk_count/名字/对照都变）
      } else {
        allSentences[editingIdx].text = text;
        renderAll();  // B5: 编辑单句后原文 DOM + 对照视图都要用新文本重渲
        doSearch(document.getElementById('search-input').value);
      }
    }, 700);
  } catch (e) {
    editHint.style.color = 'var(--seal)';
    editHint.textContent = '保存失败: ' + e.message;
  }
});

// === in-page search ===
let searchHits = [];
let searchIdx = -1;
let searchTimer = null;

// D03: 宽屏双栏同时搜索左栏与右侧常驻原文，并跳过已过滤/隐藏节点与控件文案
function activeSearchRoots() {
  const roots = [];
  const active = document.querySelector('.panel.active');
  if (active) roots.push(active);
  if (isDualPaneMode()) {
    const raw = document.getElementById('tab-raw');
    if (raw && !roots.includes(raw)) roots.push(raw);
  }
  return roots.length ? roots : [document.body];
}
function clearSearchMarks() {
  document.querySelectorAll('mark.search-hit').forEach(m => {
    const parent = m.parentNode;
    parent.replaceChild(document.createTextNode(m.textContent), m);
    parent.normalize();
  });
  searchHits = [];
  searchIdx = -1;
}
function highlightInElement(root, query) {
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, {
    acceptNode(node) {
      const p = node.parentElement;
      if (!p) return NodeFilter.FILTER_REJECT;
      const tag = p.nodeName;
      if (tag === 'SCRIPT' || tag === 'STYLE' || tag === 'MARK' || tag === 'TEXTAREA' || tag === 'INPUT' || tag === 'BUTTON' || tag === 'SELECT') {
        return NodeFilter.FILTER_REJECT;
      }
      if (p.closest('.hidden, .spk-filtered-out, .md-tools, .pane-header, .md-edit-bar, .notes-head, .live-draft-banner')) {
        return NodeFilter.FILTER_REJECT;
      }
      if (p.offsetParent === null) return NodeFilter.FILTER_REJECT;
      return node.nodeValue && node.nodeValue.trim() ? NodeFilter.FILTER_ACCEPT : NodeFilter.FILTER_REJECT;
    }
  });
  const nodes = [];
  while (walker.nextNode()) nodes.push(walker.currentNode);
  const q = query.toLowerCase();
  for (const node of nodes) {
    const text = node.nodeValue;
    const lower = text.toLowerCase();
    let pos = 0, idx, found = false;
    const frag = document.createDocumentFragment();
    while ((idx = lower.indexOf(q, pos)) !== -1) {
      found = true;
      if (idx > pos) frag.appendChild(document.createTextNode(text.slice(pos, idx)));
      const mark = document.createElement('mark');
      mark.className = 'search-hit';
      mark.textContent = text.slice(idx, idx + q.length);
      frag.appendChild(mark);
      searchHits.push(mark);
      pos = idx + q.length;
    }
    if (found) {
      if (pos < text.length) frag.appendChild(document.createTextNode(text.slice(pos)));
      node.parentNode.replaceChild(frag, node);
    }
  }
}
function updateSearchCount(hasQuery) {
  const el = document.getElementById('search-count');
  const prevBtn = document.getElementById('search-prev');
  const nextBtn = document.getElementById('search-next');
  const hasHits = searchHits.length > 0;
  el.textContent = hasHits ? `${searchIdx + 1}/${searchHits.length}` : (hasQuery ? '0/0' : '');
  if (prevBtn) prevBtn.disabled = !hasHits;
  if (nextBtn) nextBtn.disabled = !hasHits;
}
function showCurrentHit() {
  document.querySelectorAll('mark.search-hit.current').forEach(m => m.classList.remove('current'));
  if (searchIdx >= 0 && searchHits[searchIdx]) {
    searchHits[searchIdx].classList.add('current');
    searchHits[searchIdx].scrollIntoView({ behavior: 'smooth', block: 'center' });
  }
}
function doSearch(query) {
  clearSearchMarks();
  const q = (query || '').trim();
  if (q) {
    for (const root of activeSearchRoots()) highlightInElement(root, q);
    searchIdx = searchHits.length ? 0 : -1;
  }
  showCurrentHit();
  updateSearchCount(!!q);
}
function nextHit() {
  if (!searchHits.length) return;
  searchIdx = (searchIdx + 1) % searchHits.length;
  showCurrentHit();
  updateSearchCount(true);
}
function prevHit() {
  if (!searchHits.length) return;
  searchIdx = (searchIdx - 1 + searchHits.length) % searchHits.length;
  showCurrentHit();
  updateSearchCount(true);
}
document.getElementById('search-input').addEventListener('input', e => {
  clearTimeout(searchTimer);
  searchTimer = setTimeout(() => doSearch(e.target.value), 250);
});
document.getElementById('search-input').addEventListener('keydown', e => {
  if (e.key === 'Enter') {
    e.preventDefault();
    if (e.shiftKey) prevHit(); else nextHit();
  } else if (e.key === 'Escape') {
    e.target.value = '';
    doSearch('');
  }
});
document.getElementById('search-next').addEventListener('click', nextHit);
document.getElementById('search-prev').addEventListener('click', prevHit);

// === live log viewer ===
// B3: 用递归 setTimeout（每次 await 完再排下一次）替代 setInterval，避免单次
// fetch>间隔时多次重叠竞态写 innerHTML；连续失败 N 次停掉并提示「连接丢失」。
const LOG_POLL_MS = 1500;
const LOG_MAX_FAILS = 5;
let logTimer = null;
let logFailCount = 0;
const logModal = document.getElementById('log-modal');
const logBody = document.getElementById('log-body');
const logStepText = document.getElementById('log-step-text');
const logPct = document.getElementById('log-pct');
const logFill = document.getElementById('log-progress-fill');
const logElapsed = document.getElementById('log-elapsed');
const logStaleness = document.getElementById('log-staleness');
document.getElementById('log-btn').addEventListener('click', async () => {
  openModal(logModal, { focus: '#log-close-btn', onEsc: closeLog });
  logFailCount = 0;
  await refreshLog();
  scheduleLog();
});
document.getElementById('log-close-btn').addEventListener('click', closeLog);
logModal.addEventListener('click', e => { if (e.target === logModal) closeLog(); });
function closeLog() {
  closeModal(logModal);
  stopLogPoll();
}
function stopLogPoll() {
  if (logTimer) { clearTimeout(logTimer); logTimer = null; }
}
function scheduleLog() {
  stopLogPoll();
  logTimer = setTimeout(async () => {
    logTimer = null;
    if (logModal.classList.contains('hidden')) return;
    const action = await refreshLog();  // 'continue' | 'terminal' | 'fail'
    if (action === 'fail') {
      logFailCount++;
      if (logFailCount >= LOG_MAX_FAILS) {
        logStaleness.textContent = '⚠ 连接丢失，已停止刷新，关掉重开可重试';
        logStaleness.style.color = '#ff8b8b';
        return;
      }
    } else if (action === 'terminal') {
      return;
    } else {
      logFailCount = 0;
    }
    scheduleLog();
  }, LOG_POLL_MS);
}
function fmtElapsed(sec) {
  if (sec < 60) return sec + 's';
  const m = Math.floor(sec / 60), s = sec % 60;
  return `${m}m${s}s`;
}
function fmtTotalTimings(timings) {
  if (!timings) return '';
  const total = ['convert','asr','polish','summarize'].reduce((a, k) => a + (timings[k] || 0), 0);
  if (!total) return '';
  const sec = Math.round(total);
  if (sec < 60) return `处理 ${sec}s`;
  const m = Math.floor(sec / 60), s = sec % 60;
  return `处理 ${m}m${s}s`;
}
// 返回 'continue' | 'terminal' | 'fail'，供 scheduleLog 决定是否继续。
async function refreshLog() {
  try {
    const r = await fetch(`/api/meetings/${meetingId}/logs`);
    if (!r.ok) return 'fail';
    const d = await r.json();
    const logs = d.logs || [];
    const pct = d.progress || 0;
    logFill.style.width = pct + '%';
    logPct.textContent = pct + '%';
    logStepText.textContent = d.step || statusLabel(d.status);
    logBody.innerHTML = logs.map(l => {
      const cls = l.level === 'error' ? 'log-err' : (l.level === 'warn' ? 'log-warn' : '');
      let ts = '';
      if (l.ts) {
        const t = new Date(l.ts * 1000);
        const p = n => String(n).padStart(2, '0');
        ts = `${p(t.getHours())}:${p(t.getMinutes())}:${p(t.getSeconds())}`;
      }
      return `<span class="${cls}">[${ts}] ${escapeHtml(l.msg)}</span>`;
    }).join('\n');
    logBody.scrollTop = logBody.scrollHeight;
    const now = Math.floor(Date.now() / 1000);
    if (logs.length && logs[0].ts) {
      logElapsed.textContent = '已用 ' + fmtElapsed(Math.round(Math.max(0, now - logs[0].ts)));
    } else {
      logElapsed.textContent = '';
    }
    const processing = isProcessingStatus(d.status);
    if (logs.length && processing) {
      const since = Math.round(Math.max(0, now - logs[logs.length - 1].ts));
      if (since >= 15) {
        logStaleness.textContent = `⚠ ${since}s 无新日志`;
        logStaleness.style.color = '#ff8b8b';
        resumeBtn.classList.remove('hidden');
      } else {
        logStaleness.textContent = `${since}s 前更新`;
        logStaleness.style.color = '';
        if (currentStatus !== 'error') resumeBtn.classList.add('hidden');
      }
    } else {
      logStaleness.textContent = '';
      logStaleness.style.color = '';
    }
    if (['done', 'error', 'asr_done'].includes(d.status)) return 'terminal';
    return 'continue';
  } catch (e) {
    return 'fail';
  }
}

// B4 / P1-05 / P0-11: 轮询处理中会议状态；若用户在编辑草稿时不强行 reload，改用非破坏性刷新横幅
const STATUS_POLL_MS = 2500;
let statusTimer = null;
let statusPollFails = 0;
let liveMinutesDraft = false;

const liveDraftRefreshBtn = document.getElementById('live-draft-refresh');
if (liveDraftRefreshBtn) {
  liveDraftRefreshBtn.addEventListener('click', async () => {
    if (await confirmLeaveIfDirty()) location.reload();
  });
}

function updateLiveDraftBanner() {
  const banner = document.getElementById('live-draft-banner');
  const txt = document.getElementById('live-draft-text');
  if (!banner || !txt) return;
  if (pendingReloadAfterEdit) {
    banner.classList.remove('hidden', 'is-warn');
    txt.textContent = '终版纪要已生成！请先保存或取消当前编辑，再点击右侧按钮刷新查看。';
    if (liveDraftRefreshBtn) liveDraftRefreshBtn.classList.remove('hidden');
    return;
  }
  const show = !!(liveMinutesDraft && hasSummaryContent());
  banner.classList.toggle('hidden', !show);
  if (liveDraftRefreshBtn) liveDraftRefreshBtn.classList.add('hidden');
  if (!show) return;
  const isProc = isProcessingStatus(currentStatus);
  banner.classList.toggle('is-warn', !isProc);
  if (isProc) {
    const stageMap = {
      asr_running: '后台正在离线二次精转（说话人分离），完成后将自动生成终版纪要…',
      llm_polishing: '后台正在润色逐字稿与切分议题时间轴，完成后自动更新为终版纪要…',
      llm_summarizing: '后台正在生成终版会议纪要，马上自动刷新…',
      llm_topics: '后台正在整理议题时间轴…',
    };
    txt.textContent = '当前展示会中实时纪要（初版）· ' + (stageMap[currentStatus] || '后台正在自动生成终版纪要…');
  } else if (currentStatus === 'error') {
    txt.textContent = '当前展示会中实时纪要（初版）· 后台终版整理出错，可在右上角「··· → 开始整理 / 恢复任务」重试。';
  } else {
    txt.textContent = '当前展示会中实时纪要（初版）· 如需终版润色纪要，可在右上角「··· → 开始整理」重新生成。';
  }
}

let segmentPoll;
let segmentLoad = 0;
const segmentList = document.getElementById('segment-list');
async function loadSegments() {
  const sequence = ++segmentLoad;
  clearTimeout(segmentPoll);
  try {
    const res = await fetch('/api/meetings/' + meetingId + '/live-segments', { cache: 'no-store' });
    if (!res.ok) throw new Error();
    const data = await res.json();
    if (sequence !== segmentLoad || !document.getElementById('tab-segments').classList.contains('active')) return;
    detailSegments = data.segments;
    updateCopyMinutesButtons();
    const canRetry = !data.running && !isProcessingStatus(currentStatus);
    const html = data.segments.map(row => segmentMarkup(row, canRetry)).join('');
    const empty = currentStatus === 'live_recording' ? '正在记录，首段小结生成后会出现在这里。'
      : '本场会议没有保存分段小结。';
    const content = html || '<p class="empty-state">' + empty + '</p>';
    if (content !== segmentList.dataset.rendered) {
      segmentList.innerHTML = content;
      segmentList.dataset.rendered = content;
      doSearch(document.getElementById('search-input').value);
    }
    if (data.running || currentStatus === 'live_recording' || (isProcessingStatus(currentStatus) && data.segments.some(r => r.status !== 'ready'))) segmentPoll = setTimeout(loadSegments, 4000);
  } catch {
    if (sequence === segmentLoad) {
      segmentList.textContent = '暂时无法读取实时纪要，请重新打开此页签。';
      delete segmentList.dataset.rendered;
    }
  }
}
segmentList.addEventListener('click', async e => {
  const mark = e.target.closest('[data-start]');
  if (mark) {
    const sec = Number(mark.dataset.start) / 1000;
    seekToSec(sec);
    if (allSentences.length) jumpToSentence(findSentenceIdxAt(sec), false);
    return;
  }
  const button = e.target.closest('[data-retry]');
  if (!button) return;
  button.disabled = true;
  try {
    const resp = await fetch('/api/meetings/' + meetingId + '/live-segments/' + button.dataset.retry + '/retry', { method: 'POST' });
    if (!resp.ok) throw new Error((await resp.json()).detail);
    await loadSegments();
  } catch (err) {
    showToast(err.message || '补生成失败，请稍后重试', 'error');
  } finally {
    button.disabled = false;
  }
});

function updateMeetingMeta(meta) {
  const warning = document.getElementById('recording-warning');
  const notices = [];
  if (meta.live_interrupted) notices.push('录制意外中断，已恢复上次暂存的录音。');
  if (meta.live_text_missing) notices.push('录音已保存，未能恢复文字，请重试识别。');
  else if (meta.refinement_warning) notices.push(meta.refinement_warning + '，当前使用实时字幕，可在更多操作中重试识别。');
  const gaps = meta.recording_gaps || [];
  if (meta.status === 'live_recording' && meta.live_disconnected) {
    notices.push('连接中断，当前未录制。正在等待重连。');
  } else if (gaps.length) {
    notices.push('录制中断记录：' + gaps.map(g => segmentClock(g.start_ms) +
      (g.end_ms == null ? ' 后未恢复' : '（约 ' + g.seconds + ' 秒）')).join('、'));
  }
  if (meta.status === 'error' && meta.error) notices.push(meta.error);
  warning.textContent = notices.join(' ');
  warning.classList.toggle('hidden', !notices.length);
  const duration = meta.duration_ms
    ? `${Math.floor(meta.duration_ms / 60000)}分${Math.floor((meta.duration_ms % 60000) / 1000)}秒`
    : '--';
  const { label, detail } = meetingStatus(meta);
  const fields = [fmtDate(meta.created_at), duration, `${meta.spk_count || 0} 人`, label, detail, fmtTotalTimings(meta.timings)];
  const line = fields.filter(Boolean).join(' · ');
  const el = document.getElementById('m-meta');
  if (el.textContent !== line) el.textContent = line;
}

function pollStatusIfProcessing() {
  if (statusTimer) clearTimeout(statusTimer);
  updateLiveDraftBanner();
  if (!isProcessingStatus(currentStatus)) return;
  const delay = statusPollFails > 0 ? Math.min(STATUS_POLL_MS * (2 ** statusPollFails), 20000) : STATUS_POLL_MS;
  statusTimer = setTimeout(async () => {
    statusTimer = null;
    try {
      const r = await fetch(`/api/meetings/${meetingId}?meta_only=true`, {
        cache: 'no-store', signal: AbortSignal.timeout?.(15000),
      });
      if (!r.ok) {
        statusPollFails = Math.min(statusPollFails + 1, 5);
        pollStatusIfProcessing();
        return;
      }
      statusPollFails = 0;
      const data = await r.json();
      // 输入或保存标题期间不消费状态变化，避免终版到达时刷新丢失改名。
      if (renamingTitle) {
        pollStatusIfProcessing();
        return;
      }
      const st = (data.meta || {}).status;
      const wasDraft = liveMinutesDraft;
      liveMinutesDraft = !!(data.meta && data.meta.live_minutes_draft);
      const newSummary = data.meta?.summary_ready && (!hasSummaryContent() || currentStatus === 'llm_summarizing');
      if ((wasDraft && !liveMinutesDraft) || newSummary) {
        if (editingTab) {
          pendingReloadAfterEdit = true;
          updateLiveDraftBanner();
        } else {
          location.reload();
          return;
        }
      }
      if (st) {
        currentStatus = st;
        updateMeetingMeta(data.meta);
        updateLiveDraftBanner();
      }
      if (!isProcessingStatus(st)) {
        if (editingTab) {
          pendingReloadAfterEdit = true;
          updateLiveDraftBanner();
          return;
        }
        location.reload();
        return;
      }
    } catch (e) {
      statusPollFails = Math.min(statusPollFails + 1, 5);
    }
    pollStatusIfProcessing();
  }, delay);
}

async function load() {
  const bodyEl = document.getElementById('meeting-body');
  if (bodyEl) bodyEl.setAttribute('aria-busy', 'true');
  meetingLoaded = false;
  titleEl.disabled = true;
  updateCopyMinutesButtons();
  try {
    const r = await fetch(`/api/meetings/${meetingId}`);
    if (!r.ok) { await alertDialog('会议不存在'); location.href = '/'; return; }
    const data = await r.json();
    const meta = data.meta;
    speakerNames = meta.speaker_names || {};
    meetingContext = meta.meeting_context || '';
    allSentences = (data.raw && data.raw.sentences) || [];
    allSpkCount = meta.spk_count || 0;
    currentProcessed = data.processed || '';
    currentSummary = data.summary || '';
    currentSummaryJson = data.summary_json || null;
    updateReview(meta.summary_stale);
    meetingTemplate = meta.template || '';
    document.querySelector('[data-tab="segments"]').classList.toggle('hidden', meta.source !== 'live');

    // D10: 仅当会议存在音频文件时挂载 audio src，避免无音频会议触发 404
    const hasAudio = !!(meta.audio_wav || meta.audio_file);
    if (hasAudio) {
      const targetSrc = `/api/meetings/${meetingId}/audio`;
      if (!audioPlayer.getAttribute('src')) audioPlayer.src = targetSrc;
      setAudioAvailable(true);
    } else {
      audioPlayer.removeAttribute('src');
      setAudioAvailable(false);
    }

    updateMeetingMeta(meta);
    const pwEl = document.getElementById('polish-warning');
    const pwText = document.getElementById('polish-warning-text');
    if (meta.polish_warning && !meta.polish_warning_dismissed) {
      pwText.textContent = meta.polish_warning;
      pwEl.classList.remove('hidden');
    } else {
      pwEl.classList.add('hidden');
    }
    currentStatus = meta.status;
    resumeMinutesAvailable = canResumeMinutes(meta);
    missingTranscript = !!meta.live_text_missing;
    liveMinutesDraft = !!meta.live_minutes_draft;
    meetingLoaded = true;
    setMeetingTitle(meta.title);
    titleEl.onclick = () => renameCurrentMeeting(meta.id);
    titleEl.disabled = false;
    updateLiveDraftBanner();
    const retryBtn = document.getElementById('retry-btn');
    const processing = PROCESSING_STATUSES;
    if (!processing.includes(meta.status) && !missingTranscript && (!resumeMinutesAvailable || meta.status === 'done')) {
      retryBtn.classList.remove('hidden');
      retryBtn.textContent = meta.status === 'asr_done' ? '开始整理'
        : (meta.status === 'done' ? '重新整理' : '重试 LLM');
    }
    if (resumeMinutesAvailable || meta.status === 'error' || (!isProcessingStatus(meta.status) && (meta.live_refined === false || meta.refinement_warning))) {
      resumeBtn.classList.remove('hidden');
      if (resumeMinutesAvailable) resumeBtn.textContent = meta.status === 'done' ? '补齐整理版' : '继续整理';
      else if (meta.refinement_warning) resumeBtn.textContent = '重试二次识别';
    }
    if (bodyEl) bodyEl.removeAttribute('aria-busy');
    // D14: 主数据到达后立即渲染，不再被慢接口 /templates、/notes、/topics 阻塞首屏
    renderAll();
    pollStatusIfProcessing();

    // 后台并行补齐笔记、议题与模板，互不阻塞首屏阅读与复制
    Promise.allSettled([
      fetch(`/api/meetings/${meetingId}/notes`).then(x => x.ok ? x.json() : null),
      fetch(`/api/meetings/${meetingId}/topics`).then(x => x.ok ? x.json() : null),
      fetch('/api/settings/templates').then(x => x.ok ? x.json() : null),
    ]).then(([notesRes, topicsRes, tplRes]) => {
      if (notesRes.status === 'fulfilled' && notesRes.value) {
        meetingNotes = notesRes.value.notes || [];
        rebuildNotesIndex();
        renderRaw(document.getElementById('transcript'), allSentences, true);
        _transcriptLines = document.querySelectorAll('#transcript .transcript-line');
        applySpeakerFilterToTranscript();
        renderNotesSection();
        updateCopyMinutesButtons();
      }
      if (topicsRes.status === 'fulfilled' && topicsRes.value) {
        const topicsD = topicsRes.value;
        currentTopics = (topicsD && Array.isArray(topicsD.segments) && topicsD.segments.length) ? topicsD : null;
        renderTopicTimeline();
      }
      if (tplRes.status === 'fulfilled' && tplRes.value) {
        templates = tplRes.value.templates || [];
      }
    });
  } catch (e) {
    if (bodyEl) bodyEl.removeAttribute('aria-busy');
    await alertDialog('加载失败: ' + e.message);
  }
}

load();
