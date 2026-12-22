let ws = null;
let mediaStream = null;
let audioCtx = null;
let proc = null;
let meetingId = null;
let timerInterval = null;
let startTime = 0;
let sentSamples = 0;
const recordedMs = () => Math.floor(sentSamples / 16);
let stopFallbackTimer = null;  // B6: stop 后等不到 final 的兜底跳转

// 断线续录与代次状态：断线不跳走，自动重连，服务端宽限期内复用同一引擎无缝续录
let sessionGen = 0;            // 每次启停采集递增，隔离旧设备回调和异步授权
let stopping = false;          // 用户点了停止：其后的 onclose 是正常收尾
let paused = false;            // 本机已停止收音，连接和会议保持不变
let resuming = false;          // 设备重新打开前仍处于暂停状态
let stopNavigateUrl = null;    // 若用户通过返回列表触发停止，收尾后跳回该地址（L08）
let disconnected = false;      // 当前处于断线重连中
let disconnectAt = 0;
let reconnectAttempts = 0;
let reconnectTimer = null;
let pendingStop = false;       // 断线中点了停止：重连成功后补发 stop
const RECONNECT_DELAYS_S = [1, 2, 4, 8, 16, 30];
const RECONNECT_MAX_MS = 10 * 60 * 1000;  // 与服务端宽限期对齐
const origTitle = document.title;

// { id, ts, text, status: 'pending'|'sending'|'synced'|'failed', error }
const liveNotesQueue = [];
let nextNoteSeq = 1;
const yajiBridge = window.yajiBridge || {
  platform: 'web',
  hasNativeAudio: !!(window.__tingjiNativeAudio && window.webkit && window.webkit.messageHandlers && window.webkit.messageHandlers.tingjiAudio),
  postAudio(payload) {
    try { window.webkit.messageHandlers.tingjiAudio.postMessage(payload); } catch {}
  },
};
const hasNativeAudio = !!yajiBridge.hasNativeAudio;
const LIVE_MODE_STORAGE_KEY = "yaji.live.captureMode";
const savedCaptureMode = (() => {
  try {
    const v = localStorage.getItem(LIVE_MODE_STORAGE_KEY);
    return (v === "both" || v === "system" || v === "mic") ? v : null;
  } catch { return null; }
})();
let captureMode = hasNativeAudio ? (savedCaptureMode || "both") : "mic";
let usingNativeCapture = false;
const liveSegments = new Map();
let liveSentenceCount = 0;
let partialRevision = 0;
let hasSentAudio = false;
let unreadLines = 0;
let lastSavedTitle = "";
let titleHintTimer = null;
let liveSpeakerNames = {};
let liveSpeakerDefaults = {};
const LIVE_SPK_COLOR_COUNT = 7;

const $ = (id) => document.getElementById(id);

function isRecordingActive() {
  return !!(meetingId && !stopping && $("live-stop") && !$("live-stop").classList.contains("hidden"));
}

function setModeButtonsDisabled(disabled) {
  document.querySelectorAll(".live-mode-btn").forEach(b => { b.disabled = disabled; });
  const trig = $("live-mode-trigger");
  if (trig) trig.disabled = disabled;
}

if (hasNativeAudio && $("live-mode-bar")) {
  $("live-mode-bar").classList.remove("hidden");
  const applyModeUi = (mode) => {
    document.querySelectorAll(".live-mode-btn").forEach(b => {
      const active = (b.dataset.mode || "both") === mode;
      b.classList.toggle("active", active);
      b.setAttribute("aria-checked", String(active));
      if (active) {
        const trig = $("live-mode-trigger");
        if (trig) trig.textContent = (b.dataset.label || b.textContent.trim()) + " ▾";
      }
    });
  };
  applyModeUi(captureMode);
  document.querySelectorAll(".live-mode-btn").forEach(btn => {
    btn.addEventListener("click", () => {
      if (btn.disabled) return;
      captureMode = btn.dataset.mode || "both";
      try { localStorage.setItem(LIVE_MODE_STORAGE_KEY, captureMode); } catch {}
      applyModeUi(captureMode);
      closeAllPopovers(false);
    });
  });
}

if ($("live-perm-btn")) {
  $("live-perm-btn").addEventListener("click", () => {
    if (hasNativeAudio) {
      yajiBridge.postAudio({ action: "openScreenPermission" });
    }
  });
}

function showPermBanner(msg, showBtn) {
  const bar = $("live-perm-banner");
  if (!bar) return;
  if (!msg) { bar.classList.add("hidden"); return; }
  $("live-perm-text").textContent = msg;
  $("live-perm-btn").classList.toggle("hidden", !showBtn);
  bar.classList.remove("hidden");
}

function showLiveError(msg) {
  const bar = $("live-error-banner");
  const txt = $("live-error-text");
  if (!bar || !txt) return;
  if (!msg) { bar.classList.add("hidden"); return; }
  txt.textContent = msg;
  bar.classList.remove("hidden");
}

function clearLiveError() {
  showLiveError("");
}

if ($("live-error-close")) {
  $("live-error-close").addEventListener("click", clearLiveError);
}

function updateMeters(sysPeak, micPeak) {
  const eq = $("live-eq");
  if (eq) {
    const bars = eq.querySelectorAll("span");
    const p1 = Math.max(4, Math.min(14, Math.round(4 + (sysPeak || 0) * 32)));
    const p2 = Math.max(5, Math.min(14, Math.round(5 + Math.max(sysPeak || 0, micPeak || 0) * 36)));
    const p3 = Math.max(4, Math.min(14, Math.round(4 + (micPeak || 0) * 32)));
    if (bars[0]) bars[0].style.height = `${p1}px`;
    if (bars[1]) bars[1].style.height = `${p2}px`;
    if (bars[2]) bars[2].style.height = `${p3}px`;
  }
}

function updateLiveActionButtons() {
  const pauseBtn = $("live-pause");
  const active = isRecordingActive();
  pauseBtn.classList.toggle("hidden", !active);
  pauseBtn.disabled = !active || resuming || disconnected || ws?.readyState !== WebSocket.OPEN;
  pauseBtn.classList.toggle("resume", paused);
  pauseBtn.querySelector("span").textContent = paused ? "继续" : "暂停";
  pauseBtn.title = paused ? "继续录音" : "暂停录音";
  pauseBtn.setAttribute("aria-label", pauseBtn.title);
  $("live-rec-active").classList.toggle("paused", paused);
  const hasMinutes = [...liveSegments.values()].some(row => row.status === "ready");
  const hasLines = liveSentenceCount > 0;
  const copyMin = $("live-copy-minutes-btn");
  const copyMinNotes = $("live-copy-minutes-notes-btn");
  const copyLines = $("live-copy-btn");
  const refreshBtn = $("live-refresh-minutes-btn");
  if (copyMin) copyMin.disabled = !hasMinutes;
  if (copyMinNotes) {
    copyMinNotes.disabled = !hasMinutes && !liveNotesQueue.length;
    copyMinNotes.textContent = liveNotesQueue.length
      ? `复制实时纪要（含 ${liveNotesQueue.length} 条速记）`
      : "复制实时纪要（含速记）";
  }
  if (copyLines) copyLines.disabled = !hasLines;
  if (refreshBtn) refreshBtn.disabled = !(ws && ws.readyState === WebSocket.OPEN && !disconnected && isRecordingActive());
}

// 原生 macOS 采集器回调（100ms 一次 16kHz Int16 PCM Base64 + 双路电平）
window.__onNativeAudioStarted = (mode, attemptId) => {
  // P0-04: 校验代次与状态，阻断停录后迟到的旧启动回调复活界面
  if (!usingNativeCapture || stopping || !meetingId) return;
  if (attemptId !== undefined && attemptId !== null && Number(attemptId) !== sessionGen) return;
  const label = mode === "both" ? "双路内录中（会议+麦）" : (mode === "system" ? "系统声音内录中" : "麦克风录音中");
  captureStarted(label);
};

function captureStarted(label) {
  if (paused) {
    if (!resuming || disconnected || ws?.readyState !== WebSocket.OPEN) {
      releaseCapture();
      return;
    }
    // 同一连接按序处理，继续指令排在第一帧音频之前。
    ws.send(JSON.stringify({ action: "resume" }));
    paused = false;
    resuming = false;
    document.title = origTitle;
  }
  showPermBanner("", false);
  clearLiveError();
  $("live-start").classList.add("hidden");
  $("live-stop").classList.remove("hidden");
  $("live-stop").disabled = false;
  const recAct = $("live-rec-active");
  if (recAct) {
    recAct.classList.remove("hidden");
    recAct.classList.remove("disconnected");
  }
  setModeButtonsDisabled(true);
  if (!startTime) startTime = Date.now();
  if (!timerInterval) timerInterval = setInterval(updateTimer, 1000);
  updateTimer();
  setStatus(label);
  updateLiveActionButtons();
}

window.__onNativeAudioChunk = (b64, sysPeak, micPeak, attemptId) => {
  if (!usingNativeCapture || paused || stopping) return;
  if (attemptId !== undefined && attemptId !== null && Number(attemptId) !== sessionGen) return;
  const sp = Number(sysPeak || 0);
  const mp = Number(micPeak || 0);
  updateMeters(sp, mp);
  if (disconnected || !ws || ws.readyState !== WebSocket.OPEN) return;
  try {
    ws.send(JSON.stringify({
      action: "audio_levels",
      mode: captureMode,
      sys: Math.round(sp * 1000) / 1000,
      mic: Math.round(mp * 1000) / 1000,
    }));
  } catch {}
  const bin = atob(b64);
  const bytes = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
  hasSentAudio = true;
  ws.send(bytes.buffer);
  sentSamples += bytes.byteLength / 2;
};

window.__onNativeAudioError = (msg, needsScreenPerm, attemptId) => {
  if (!usingNativeCapture || stopping) return;
  if (attemptId !== undefined && attemptId !== null && Number(attemptId) !== sessionGen) return;
  captureFailed(msg, needsScreenPerm);
};

function captureFailed(msg, needsScreenPerm = false) {
  if (needsScreenPerm) showPermBanner(msg, true);
  else showLiveError(msg);
  if (paused) {
    // 续录失败时保留原会话，仍可点继续重试，或者直接停止保存。
    sessionGen += 1;
    resuming = false;
    releaseCapture();
    setStatus("已暂停 · 请重试或停止保存", "warn");
    updateLiveActionButtons();
    return;
  }
  setStatus("音频采集未就绪", "err");
  cleanupAudio(false);
  $("live-start").disabled = false;
  $("live-start").classList.remove("hidden");
  $("live-stop").classList.add("hidden");
  setModeButtonsDisabled(false);
  const unstarted = !hasSentAudio && liveSentenceCount === 0;
  if (ws) {
    const oldWs = ws;
    ws = null;
    try {
      if (unstarted && oldWs.readyState === WebSocket.OPEN) {
        oldWs.send(JSON.stringify({ action: "abort" }));
      }
      oldWs.close();
    } catch {}
  }
  if (unstarted) meetingId = null;
  updateLiveActionButtons();
}

function defaultLiveTitle() {
  const d = new Date();
  const pad = (n) => String(n).padStart(2, "0");
  return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())} 会议`;
}

if ($("live-title") && !$("live-title").value.trim()) {
  $("live-title").value = defaultLiveTitle();
}

// L03 / P1-19: 会中改名实时同步到后端，失焦/回车保存并反馈状态
function setTitleSaveHint(text, isErr) {
  const el = $("live-title-save-hint");
  if (!el) return;
  if (titleHintTimer) { clearTimeout(titleHintTimer); titleHintTimer = null; }
  if (!text) { el.classList.add("hidden"); return; }
  el.textContent = text;
  el.style.color = isErr ? "var(--danger)" : "";
  el.classList.remove("hidden");
  if (!isErr && text !== "保存中…") {
    titleHintTimer = setTimeout(() => { el.classList.add("hidden"); }, 1800);
  }
}

async function syncMeetingTitle() {
  if (!meetingId) return true;
  const input = $("live-title");
  if (!input) return true;
  let v = input.value.trim();
  if (!v) {
    v = defaultLiveTitle();
    input.value = v;
  }
  if (v === lastSavedTitle) return true;
  setTitleSaveHint("保存中…", false);
  try {
    const r = await fetch(`/api/meetings/${meetingId}/title`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ title: v }),
    });
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    lastSavedTitle = v;
    setTitleSaveHint("已保存", false);
    return true;
  } catch (e) {
    setTitleSaveHint("标题未保存", true);
    return false;
  }
}

if ($("live-title")) {
  $("live-title").addEventListener("blur", () => { syncMeetingTitle(); });
  $("live-title").addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.isComposing) {
      e.preventDefault();
      $("live-title").blur();
    }
  });
}

// L05 / P0-06: 速记严格追踪 pending / sending / synced / failed，503 绝不伪装成功
async function syncPendingLiveNotes(onlyId) {
  if (!meetingId) return;
  for (const item of liveNotesQueue) {
    if (onlyId != null && item.id !== onlyId) continue;
    if (item.status === "synced" || item.status === "sending") continue;
    item.status = "sending";
    item.error = "";
    renderLiveNotes();
    const prefix = item.ts ? `[${item.ts}] ` : "";
    const payloadText = prefix.length + item.text.length <= 2000 ? prefix + item.text : item.text;
    try {
      const path = "/api/meetings/" + meetingId + "/notes" + (item.remoteId ? "/" + item.remoteId : "");
      const r = await fetch(path, {
        method: item.remoteId ? "PUT" : "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ text: payloadText, anchor: null, important: item.important }),
      });
      if (!r.ok) {
        const err = await r.json().catch(() => ({}));
        throw new Error(err.detail || `HTTP ${r.status}`);
      }
      item.remoteId = (await r.json()).note.id;
      item.status = "synced";
      item.error = "";
    } catch (e) {
      item.status = "failed";
      item.error = e.message || "保存失败";
    }
    renderLiveNotes();
  }
}

function renderLiveNotes() {
  const box = $("live-notes-list");
  if (!box) return;
  if (!liveNotesQueue.length) {
    box.classList.add("hidden");
    box.innerHTML = "";
    updateLiveActionButtons();
    return;
  }
  box.classList.remove("hidden");
  box.innerHTML = liveNotesQueue.map(n => {
    const failed = n.status === "failed";
    const stateLabel = failed
      ? `未同步`
      : (n.status === "sending" ? "保存中…" : (n.status === "pending" && !meetingId ? "开录后同步" : ""));
    const retryBtn = failed
      ? `<button class="mini note-retry" type="button" data-note-retry="${n.id}">重试</button>`
      : "";
    return `<div class="live-note-chip${failed ? " is-failed" : ""}" title="${escapeHtml(n.error || "")}">` +
      `<button class="note-star" type="button" aria-pressed="${n.important}" data-mark="${n.id}" aria-label="标记重点，供会后 AI 纪要参考" title="星标用于定位附近发言，笔记内容不发送给模型" ${n.status === "sending" ? "disabled" : ""}>${n.important ? "★" : "☆"}</button>` +
      `<span class="ts">${escapeHtml(n.ts || "速记")}</span>` +
      `<span class="note-body">${escapeHtml(n.text)}</span>` +
      `${stateLabel ? `<span class="note-state">${escapeHtml(stateLabel)}</span>` : ""}` +
      `${retryBtn}</div>`;
  }).join("");
  box.querySelectorAll("[data-mark]").forEach(btn => {
    btn.addEventListener("click", () => {
      const item = liveNotesQueue.find(n => n.id === Number(btn.dataset.mark));
      item.important = !item.important;
      item.status = "pending";
      renderLiveNotes();
      syncPendingLiveNotes(item.id);
    });
  });
  box.querySelectorAll("[data-note-retry]").forEach(btn => {
    btn.addEventListener("click", () => syncPendingLiveNotes(Number(btn.dataset.noteRetry)));
  });
  box.scrollTop = box.scrollHeight;
  updateLiveActionButtons();
}

function setImportant(on) {
  $("note-important").setAttribute("aria-pressed", String(on));
  $("note-important").textContent = on ? "★" : "☆";
  $("live-note-input").placeholder = on ? "重点速记，提醒 AI 关注这段发言…" : "个人速记，点星标记重点…";
}
$("note-important").addEventListener("click", () => {
  setImportant($("note-important").getAttribute("aria-pressed") !== "true");
  $("live-note-input").focus();
});

function addLiveNote() {
  const input = $("live-note-input");
  if (!input) return;
  const text = input.value.trim();
  if (!text) return;
  if (text.length > 2000) {
    showToast("单条速记最多 2000 字", "error");
    return;
  }
  const ts = startTime ? formatTimer(recordedMs()) : "";
  const important = $("note-important").getAttribute("aria-pressed") === "true";
  liveNotesQueue.push({ id: nextNoteSeq++, ts, text, important, status: "pending", error: "" });
  setImportant(false);
  input.value = "";
  renderLiveNotes();
  syncPendingLiveNotes();
}

if ($("live-note-add")) $("live-note-add").addEventListener("click", addLiveNote);
if ($("live-note-input")) {
  $("live-note-input").addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.isComposing) {
      e.preventDefault();
      addLiveNote();
    }
  });
}

// L01: 实时字幕复制，使用可靠剪贴板写入 + 菜单外 toast 提示
if ($("live-copy-btn")) {
  $("live-copy-btn").addEventListener("click", async () => {
    const lines = [...document.querySelectorAll("#live-lines .live-line:not(.live-placeholder):not(.live-partial)")].map(li => {
      const ts = li.querySelector(".live-ts")?.textContent || "";
      const spk = li.querySelector(".live-spk")?.textContent || "";
      const tx = li.querySelector(".live-text")?.textContent || "";
      const prefix = [ts, spk ? `${spk}:` : ""].filter(Boolean).join(" ");
      return prefix ? `${prefix} ${tx}` : tx;
    }).filter(Boolean);
    const out = lines.join("\n");
    if (!out) return;
    const ok = await copyTextReliable(out);
    showToast(ok ? "已复制实时字幕" : "复制失败：请检查剪贴板权限", ok ? "ok" : "error");
  });
}

// === L12 / P1-08: 窄栏上下分割线拖拽调高（Pointer Capture + 键盘方向键 + 宽屏防残留） ===
(function initLiveSplitter() {
  const splitter = $("live-splitter");
  const panes = $("live-panes");
  const topPane = $("live-pane-minutes");
  if (!splitter || !panes || !topPane) return;

  const KEY = "tingji_live_split_pct";
  let currentPct = 54;
  const applyPct = (pct, persist = false) => {
    currentPct = Math.round(Math.max(22, Math.min(78, pct)));
    topPane.style.flex = `0 0 ${currentPct}%`;
    splitter.setAttribute("aria-valuenow", String(currentPct));
    if (persist) {
      try { localStorage.setItem(KEY, String(currentPct)); } catch {}
    }
  };
  try {
    const saved = parseFloat(localStorage.getItem(KEY) || "");
    if (!isNaN(saved) && saved >= 22 && saved <= 78) applyPct(saved, false);
  } catch {}

  let dragging = false;
  let activePointerId = null;
  const endDrag = () => {
    if (!dragging) return;
    dragging = false;
    if (activePointerId !== null && splitter.hasPointerCapture && splitter.hasPointerCapture(activePointerId)) {
      try { splitter.releasePointerCapture(activePointerId); } catch {}
    }
    activePointerId = null;
    splitter.classList.remove("dragging");
    document.body.style.cursor = "";
  };

  splitter.addEventListener("pointerdown", (e) => {
    if (window.innerWidth > 780) return;
    dragging = true;
    activePointerId = e.pointerId;
    if (splitter.setPointerCapture) {
      try { splitter.setPointerCapture(e.pointerId); } catch {}
    }
    splitter.classList.add("dragging");
    document.body.style.cursor = "row-resize";
    e.preventDefault();
  });
  splitter.addEventListener("pointermove", (e) => {
    if (!dragging || window.innerWidth > 780) return;
    const rect = panes.getBoundingClientRect();
    if (rect.height <= 0) return;
    const pct = ((e.clientY - rect.top) / rect.height) * 100;
    applyPct(pct, true);
  });
  splitter.addEventListener("pointerup", endDrag);
  splitter.addEventListener("pointercancel", endDrag);
  window.addEventListener("blur", endDrag);
  window.addEventListener("resize", () => {
    if (window.innerWidth > 780) {
      endDrag();
      if (document.activeElement === splitter) splitter.blur();
    }
  });
  splitter.addEventListener("dblclick", () => {
    applyPct(54, false);
    try { localStorage.removeItem(KEY); } catch {}
  });
  splitter.addEventListener("keydown", (e) => {
    if (window.innerWidth > 780) return;
    if (e.key === "ArrowUp") { e.preventDefault(); applyPct(currentPct - 4, true); }
    else if (e.key === "ArrowDown") { e.preventDefault(); applyPct(currentPct + 4, true); }
    else if (e.key === "Home") { e.preventDefault(); applyPct(22, true); }
    else if (e.key === "End") { e.preventDefault(); applyPct(78, true); }
  });
})();

// L09: 智能跟底滚动（回看历史时不强制拉回，提供「回到最新」角标）
function isLinesNearBottom() {
  const box = $("live-lines-scroll");
  if (!box) return true;
  return (box.scrollHeight - box.scrollTop - box.clientHeight) < 48;
}

function updateJumpBottomBtn() {
  const btn = $("live-scroll-bottom-btn");
  if (!btn) return;
  if (unreadLines > 0) {
    btn.textContent = `↓ 回到最新 (${unreadLines})`;
    btn.classList.remove("hidden");
  } else {
    btn.classList.add("hidden");
  }
}

function scrollLinesToBottom(force = false) {
  const box = $("live-lines-scroll");
  if (!box) return;
  if (force) {
    box.scrollTop = box.scrollHeight;
    unreadLines = 0;
    updateJumpBottomBtn();
  }
}

if ($("live-lines-scroll")) {
  $("live-lines-scroll").addEventListener("scroll", () => {
    if (isLinesNearBottom() && unreadLines > 0) {
      unreadLines = 0;
      updateJumpBottomBtn();
    }
  });
}
if ($("live-scroll-bottom-btn")) {
  $("live-scroll-bottom-btn").addEventListener("click", () => scrollLinesToBottom(true));
}

const intervalSelect = $("segment-interval");
try {
  const saved = localStorage.getItem("yaji.live.interval");
  if (["0", "1", "3", "5"].includes(saved)) intervalSelect.value = saved;
} catch {}
intervalSelect.addEventListener("change", () => {
  try { localStorage.setItem("yaji.live.interval", intervalSelect.value); } catch {}
  if (!disconnected && ws?.readyState === WebSocket.OPEN) {
    ws.send(JSON.stringify({ action: "interval", interval: Number(intervalSelect.value) }));
  }
});

function setLiveMinutesMeta(text, isUpdating = false) {
  const badge = $("live-minutes-badge");
  badge.textContent = text;
  badge.title = text;
  badge.classList.toggle("updating", !!isUpdating);
}

function renderLiveSegments(rows) {
  for (const row of rows) liveSegments.set(row.id, row);
  const all = [...liveSegments.values()].sort((a, b) => b.id - a.id);
  if (!all.length) return;
  const body = $("live-minutes-body");
  const scroll = $("live-minutes-scroll");
  const prev = scroll.scrollHeight;
  const offset = scroll.scrollTop;
  body.innerHTML = all.map(row => segmentMarkup(row)).join("");
  if (offset > 30) scroll.scrollTop = offset + scroll.scrollHeight - prev;
  const ready = all.filter(row => row.status === "ready").length;
  const busy = all.some(row => row.status === "generating");
  setLiveMinutesMeta(busy ? "正在小结…" : ready + " 段可查看", busy);
  updateLiveActionButtons();
}

$("live-minutes-body").addEventListener("click", ev => {
  const btn = ev.target.closest("[data-start]");
  if (!btn) return;
  const lines = [...document.querySelectorAll("#live-lines li[data-start]")];
  const target = lines.find(el => Number(el.dataset.start) >= Number(btn.dataset.start)) || lines.at(-1);
  if (!target) return;
  target.scrollIntoView({ block: "center" });
  target.classList.add("segment-target");
  setTimeout(() => target.classList.remove("segment-target"), 1600);
});

function buildLiveMinutesMarkdown(includeNotes = false) {
  const ready = [...liveSegments.values()].filter(row => row.status === "ready").sort((a, b) => a.id - b.id);
  if (!ready.length && (!includeNotes || !liveNotesQueue.length)) return "";
  const title = ($("live-title")?.value || defaultLiveTitle()).trim();
  const lines = ["# " + title + "（实时纪要）"];
  for (const row of ready) {
    lines.push("", "## " + segmentRange(row) + "  " + row.topic, ...row.points.map(text => "- " + text));
  }
  if (includeNotes && liveNotesQueue.length) {
    lines.push("", "## 会中速记");
    for (const n of liveNotesQueue) lines.push(`- ${n.ts ? `[${n.ts}] ` : ""}${n.text}`);
  }
  return lines.join("\n").trim();
}

if ($("live-refresh-minutes-btn")) {
  $("live-refresh-minutes-btn").addEventListener("click", () => {
    if (!ws || ws.readyState !== WebSocket.OPEN) {
      showToast("请先开始记录", "error");
      return;
    }
    ws.send(JSON.stringify({ action: "refresh_minutes" }));
  });
}

if ($("live-copy-minutes-btn")) {
  $("live-copy-minutes-btn").addEventListener("click", async () => {
    const md = buildLiveMinutesMarkdown(false);
    if (!md) return;
    const ok = await copyTextReliable(md);
    showToast(ok ? "已复制实时纪要（不含速记）" : "复制失败：请检查剪贴板权限", ok ? "ok" : "error");
  });
}

if ($("live-copy-minutes-notes-btn")) {
  $("live-copy-minutes-notes-btn").addEventListener("click", async () => {
    const md = buildLiveMinutesMarkdown(true);
    if (!md) return;
    const ok = await copyTextReliable(md);
    showToast(ok ? "已复制实时纪要（含速记）" : "复制失败：请检查剪贴板权限", ok ? "ok" : "error");
  });
}

function setStatus(msg, tone) {
  const el = $("live-status-line");
  if (!el) return;
  el.textContent = msg;
  el.title = msg;
  el.classList.toggle("is-warn", tone === "warn");
  el.classList.toggle("is-err", tone === "err");
}

function formatTimer(ms) {
  const totalSec = Math.max(0, Math.floor((Number(ms) || 0) / 1000));
  const m = String(Math.floor(totalSec / 60)).padStart(2, "0");
  const s = String(totalSec % 60).padStart(2, "0");
  return `${m}:${s}`;
}

function updateTimer() {
  if (!startTime) return;
  $("live-timer").textContent = formatTimer(recordedMs());
  const range = $("recording-range");
  range.classList.toggle("hidden", paused || stopping);
  if (paused || stopping) return;
  const lastEnd = [...liveSegments.values()].at(-1)?.end_ms || 0;
  range.textContent = disconnected ? "已断线 · 当前未录制" : segmentClock(lastEnd) + " – " + segmentClock(recordedMs()) + "　正在记录";
}

function resolveLiveSpeakerLabel(spkKey, fallback) {
  if (!spkKey && spkKey !== "0") return "";
  if (liveSpeakerNames[spkKey]) return liveSpeakerNames[spkKey];
  if (fallback) return fallback;
  if (liveSpeakerDefaults[spkKey]) return liveSpeakerDefaults[spkKey];
  return spkKey === "0" ? "我" : `发言人 ${spkKey}`;
}

function refreshLiveSpeakerBadges() {
  document.querySelectorAll("#live-lines .live-spk[data-spk]").forEach(btn => {
    const k = btn.dataset.spk;
    btn.textContent = resolveLiveSpeakerLabel(k, "");
  });
}

async function renameLiveSpeaker(spkKey) {
  const cur = resolveLiveSpeakerLabel(spkKey, "");
  const val = await promptDialog(`为「${cur}」设置真实姓名（留空恢复默认）`, cur, {
    title: "修改发言人名称",
    okText: "保存",
  });
  if (val === null) return;
  const trimmed = val.trim().slice(0, 30);
  if (trimmed) liveSpeakerNames[spkKey] = trimmed;
  else delete liveSpeakerNames[spkKey];
  refreshLiveSpeakerBadges();
  if (ws && ws.readyState === WebSocket.OPEN) {
    try {
      ws.send(JSON.stringify({ action: "rename_speaker", spk: Number(spkKey), name: trimmed }));
    } catch {}
  } else if (meetingId) {
    try {
      await fetch(`/api/meetings/${meetingId}/speakers`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ names: liveSpeakerNames }),
      });
    } catch {}
  }
}

function appendSentence(s) {
  const ul = $("live-lines");
  const stickBottom = isLinesNearBottom();
  const placeholder = ul.querySelector(".live-placeholder");
  if (placeholder) placeholder.remove();

  const li = document.createElement("li");
  li.className = "live-line";
  li.dataset.start = String(Number(s.start) || 0);
  // P1-06: 优先用服务端原句 start 毫秒，重连恢复时时间轴不漂移
  const tsStr = (typeof s.start === "number" && isFinite(s.start))
    ? formatTimer(s.start)
    : (startTime ? formatTimer(recordedMs()) : "");
  const hasSpk = s.spk !== undefined && s.spk !== null && (s.spk_label || s.spk !== 0 || Object.keys(liveSpeakerDefaults).length > 0);
  let spkHtml = "";
  if (hasSpk) {
    const spkNum = Math.max(0, Number(s.spk) || 0);
    const spkKey = String(spkNum);
    if (s.spk_label && !liveSpeakerNames[spkKey]) {
      liveSpeakerDefaults[spkKey] = String(s.spk_label);
    }
    const label = resolveLiveSpeakerLabel(spkKey, s.spk_label || "");
    const colorIdx = spkNum % LIVE_SPK_COLOR_COUNT;
    const isSelf = spkNum === 0 && label === "我";
    spkHtml = `<button type="button" class="live-spk${isSelf ? " is-self" : ""}" data-spk="${escapeHtml(spkKey)}" style="--spk-color: var(--spk-${colorIdx})" title="点击修改发言人名称">${escapeHtml(label)}</button>`;
  }
  li.innerHTML = `${tsStr ? `<span class="live-ts">${tsStr}</span>` : ""}${spkHtml}<span class="live-text">${escapeHtml(s.text)}</span>`;
  const spkBtn = li.querySelector(".live-spk");
  if (spkBtn) {
    spkBtn.addEventListener("click", () => renameLiveSpeaker(spkBtn.dataset.spk));
  }
  ul.appendChild(li);
  if (stickBottom) {
    scrollLinesToBottom(true);
  } else {
    unreadLines += 1;
    updateJumpBottomBtn();
  }
  liveSentenceCount += 1;
  const cnt = $("live-lines-count");
  if (cnt) {
    cnt.textContent = String(liveSentenceCount);
    cnt.classList.remove("hidden");
  }
  updateLiveActionButtons();
}

function updatePartial(text) {
  const ul = $("live-lines");
  const stickBottom = isLinesNearBottom();
  let partial = ul.querySelector(".live-partial");
  if (!partial) {
    const placeholder = ul.querySelector(".live-placeholder");
    if (placeholder) placeholder.remove();
    partial = document.createElement("li");
    partial.className = "live-line live-partial";
    partial.innerHTML = `<span class="live-text"></span>`;
    ul.appendChild(partial);
  }
  partial.querySelector(".live-text").textContent = text;
  if (stickBottom) scrollLinesToBottom(true);
}

function clearPartial() {
  const partial = $("live-lines").querySelector(".live-partial");
  if (partial) partial.remove();
}

function wsUrl() {
  const proto = location.protocol === "https:" ? "wss:" : "ws:";
  const url = new URL(`${proto}//${location.host}/ws/realtime/${meetingId}`);
  if (window.__tingjiLanToken) url.searchParams.set("token", window.__tingjiLanToken);
  if (paused) url.searchParams.set("paused", "1");
  return url.href;
}

function pauseCapture() {
  sessionGen += 1;
  paused = true;
  resuming = false;
  releaseCapture();
  document.title = "已暂停 · " + origTitle;
  setStatus("已暂停 · 当前未录音");
  updateTimer();
  updateLiveActionButtons();
}

function togglePause() {
  if (!isRecordingActive() || resuming || disconnected || ws?.readyState !== WebSocket.OPEN) return;
  if (paused) {
    resuming = true;
    clearLiveError();
    updateLiveActionButtons();
    startCapture(++sessionGen);
  } else {
    // 先关设备，再通知服务端确认尾句并暂存。无需等待识别完成才能停止收音。
    pauseCapture();
    ws.send(JSON.stringify({ action: "pause" }));
  }
}

function attachWsHandlers(sock) {
  sock.onmessage = (ev) => {
    if (sock !== ws) return;
    let d;
    try { d = JSON.parse(ev.data); } catch (e) { return; }
    if (d.type === "status") {
      if (!paused && !stopping) setStatus(d.message || "正在准备…");
    } else if (d.type === "ready") {
      disconnected = false;
      reconnectAttempts = 0;
      if (!paused) document.title = origTitle;
      const recAct = $("live-rec-active");
      if (recAct) recAct.classList.remove("disconnected");
      if (!paused && !stopping) setStatus("正在实时记录 · 请说话");
      updateLiveActionButtons();
    } else if (d.type === "recording_state") {
      // 快速连按时可能迟到，回执不得自行开麦或回拨已续录的时钟。
      if (paused && d.paused && !stopping && Number.isFinite(d.duration_ms)) {
        sentSamples = Math.max(sentSamples, d.duration_ms * 16);
        updateTimer();
      }
    } else if (d.type === "sentence") {
      if (d.seq && d.seq <= liveSentenceCount) return;
      clearPartial();
      appendSentence(d);
    } else if (d.type === "partial") {
      if (d.partial_rev != null && d.partial_rev <= partialRevision) return;
      if (d.partial_rev != null) partialRevision = d.partial_rev;
      if (d.text) updatePartial(d.text);
      else clearPartial();
    } else if (d.type === "live_segments") {
      renderLiveSegments(d.segments || []);
    } else if (d.type === "checkpoint") {
      $("checkpoint-warning").classList.toggle("hidden", !d.failed);
    } else if (d.type === "live_minutes_status") {
      setLiveMinutesMeta(d.message || "");
    } else if (d.type === "speakers") {
      liveSpeakerNames = Object.assign({}, d.names || {});
      refreshLiveSpeakerBadges();
    } else if (d.type === "resumed") {
      disconnected = false;
      reconnectAttempts = 0;
      document.title = origTitle;
      clearLiveError();
      const recAct = $("live-rec-active");
      if (recAct) recAct.classList.remove("disconnected");
      sentSamples = (d.duration_ms || 0) * 16;
      if (!stopping && (paused || d.paused)) {
        pauseCapture();
        if (!d.paused) ws.send(JSON.stringify({ action: "pause" }));
      } else if (!stopping) {
        updateTimer();
        setStatus("已重连，继续实时记录…");
      }
      liveSpeakerNames = Object.assign({}, d.speaker_names || {});
      liveSpeakerDefaults = {};
      const ul = $("live-lines");
      ul.innerHTML = "";
      liveSentenceCount = 0;
      unreadLines = 0;
      updateJumpBottomBtn();
      (d.sentences || []).forEach(appendSentence);
      partialRevision = d.partial_rev || 0;
      if (d.partial) updatePartial(d.partial);
      renderLiveSegments(d.segments || []);
      $("checkpoint-warning").classList.toggle("hidden", !d.checkpoint_failed);
      ws.send(JSON.stringify({ action: "interval", interval: Number(intervalSelect.value) }));
      updateLiveActionButtons();
      syncPendingLiveNotes();
      if (pendingStop) {
        pendingStop = false;
        ws.send(JSON.stringify({ action: "stop" }));
        setStatus("正在保存录音…");
        scheduleStopFallback();
      }
    } else if (d.type === "final") {
      if (stopFallbackTimer) { clearTimeout(stopFallbackTimer); stopFallbackTimer = null; }
      setStatus("保存完成，正在跳转…");
      location.href = stopNavigateUrl || `/m/${d.meeting_id}`;
    } else if (d.type === "error") {
      if (disconnected && d.code === "live_busy") {
        setStatus("旧连接尚未释放，正在重连 · 当前未录制", "warn");
        sock.close();
        return;
      }
      // L11: 错误独立展示在错误横幅，不被「正在停止并保存…」覆盖
      showLiveError(d.message || "实时服务返回错误");
      if ($("live-stop").classList.contains("hidden")) {
        setStatus("启动失败", "err");
        $("live-start").disabled = false;
        cleanupAudio(false);
        setModeButtonsDisabled(false);
        updateLiveActionButtons();
      } else {
        stop();
      }
    }
  };

  sock.onerror = () => { /* onclose 紧跟着触发，统一在那里处理 */ };

  sock.onclose = () => {
    if (sock !== ws) return;
    updateLiveActionButtons();
    if (pendingStop) { scheduleReconnect(); return; }
    if (stopping) return;
    if (meetingId && !$("live-stop").classList.contains("hidden")) {
      // P0-05: 若在重连握手成功（onopen）但尚未收到 resumed 前再次断开，继续调度下一轮退避重连
      if (disconnected) {
        scheduleReconnect();
      } else {
        enterReconnect();
      }
      return;
    }
    setStatus("连接已断开", "warn");
    cleanupAudio(false);
    $("live-start").disabled = false;
    setModeButtonsDisabled(false);
  };
}

function enterReconnect() {
  if (disconnected) return;
  disconnected = true;
  if (resuming) pauseCapture();
  disconnectAt = Date.now();
  reconnectAttempts = 0;
  document.title = "⚠ 已断线（未录制） - 伢记";
  const recAct = $("live-rec-active");
  if (recAct) recAct.classList.add("disconnected");
  // L11: 把最关键的「已断线·当前未录制」前置，窄窗绝不截断核心警告
  setStatus("已断线 · 当前未录制，自动重连中…", "warn");
  updateLiveActionButtons();
  scheduleReconnect();
}

function scheduleReconnect() {
  if (!disconnected || (stopping && !pendingStop)) return;
  if (reconnectTimer) { clearTimeout(reconnectTimer); reconnectTimer = null; }
  if (Date.now() - disconnectAt > RECONNECT_MAX_MS) {
    setStatus("重连超时，正在前往详情页查看保存状态…", "warn");
    cleanupAudio(false);
    location.href = `/m/${meetingId}`;
    return;
  }
  const d = RECONNECT_DELAYS_S[Math.min(reconnectAttempts, RECONNECT_DELAYS_S.length - 1)];
  reconnectAttempts++;
  reconnectTimer = setTimeout(tryReconnect, d * 1000);
}

function tryReconnect() {
  reconnectTimer = null;
  if (!disconnected) return;
  const nws = new WebSocket(wsUrl());
  nws.onopen = () => {
    if (!disconnected) { try { nws.close(); } catch {} return; }
    ws = nws;
    attachWsHandlers(ws);      // 后续动作等 resumed / ready / final 消息驱动
  };
  nws.onclose = () => { if (disconnected && ws !== nws) scheduleReconnect(); };
}

function resetSessionForNewStart(isFreshAfterPrev) {
  paused = false;
  resuming = false;
  document.title = origTitle;
  clearLiveError();
  showPermBanner("", false);
  setTitleSaveHint("", false);
  setLiveMinutesMeta("等待发言");
  liveSegments.clear();
  $("checkpoint-warning").classList.add("hidden");
  liveSentenceCount = 0;
  partialRevision = 0;
  hasSentAudio = false;
  unreadLines = 0;
  liveSpeakerNames = {};
  liveSpeakerDefaults = {};
  updateJumpBottomBtn();
  startTime = 0;
  sentSamples = 0;
  $("live-timer").textContent = "00:00";
  $("recording-range").classList.add("hidden");
  const ul = $("live-lines");
  if (ul) ul.innerHTML = '<li class="live-placeholder compact">正在准备实时字幕…</li>';
  const body = $("live-minutes-body");
  if (body) body.innerHTML = '<div class="live-placeholder compact">按时间段记录讨论过程，结束后统一生成 AI 纪要。</div>';
  const cnt = $("live-lines-count");
  if (cnt) { cnt.textContent = "0"; cnt.classList.add("hidden"); }
  // 若是同一页面上一次失败/结束后的全新开录，清理旧会话已同步速记；首次开录前的速记保留待同步
  if (isFreshAfterPrev) {
    liveNotesQueue.length = 0;
    renderLiveNotes();
  }
  updateLiveActionButtons();
}

async function start() {
  if (!window.isSecureContext) {
    showPermBanner("当前地址不是安全上下文，浏览器不会授予麦克风权限。请使用 http://localhost:8000 访问，或在 config.yaml 中启用 HTTPS。", false);
    setStatus("需要安全上下文（localhost 或 HTTPS）", "err");
    $("live-start").disabled = false;
    return;
  }

  const hadPrevMeeting = !!meetingId;
  sessionGen += 1;
  const myGen = sessionGen;
  resetSessionForNewStart(hadPrevMeeting);

  let title = $("live-title").value.trim();
  if (!title) {
    title = defaultLiveTitle();
    $("live-title").value = title;
  }
  $("live-start").disabled = true;
  setModeButtonsDisabled(true);
  setStatus("创建会议…");

  try {
    const r = await fetch("/api/live/start", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ title, interval: Number(intervalSelect.value) }),
    });
    const data = await r.json().catch(() => null);
    if (!r.ok || !data || !data.meeting_id) {
      throw new Error((data && data.detail) || `HTTP ${r.status}`);
    }
    meetingId = data.meeting_id;
    lastSavedTitle = title;
    syncPendingLiveNotes();
  } catch (e) {
    showLiveError("创建会议失败：" + (e.message || "服务暂不可用"));
    setStatus("创建会议失败", "err");
    $("live-start").disabled = false;
    setModeButtonsDisabled(false);
    return;
  }

  stopping = false;
  stopNavigateUrl = null;
  disconnected = false;
  pendingStop = false;
  ws = new WebSocket(wsUrl());
  attachWsHandlers(ws);

  ws.onopen = () => startCapture(myGen);
}

// 重新收音只打开设备，沿用本场会议的连接、时钟、速记和字幕。
function startCapture(myGen) {
  openCapture(myGen).catch(err => {
    if (myGen !== sessionGen || stopping) return;
    captureFailed("无法启用麦克风，请检查设备和麦克风权限。" + (err.message || ""));
  });
}

async function openCapture(myGen) {
  if (myGen !== sessionGen || stopping || disconnected) return;
  showPermBanner("", false);
  if (hasNativeAudio) {
    usingNativeCapture = true;
    const sysStartHint = yajiBridge.platform === "win"
      ? "正在启动系统音频内录（WASAPI）…"
      : "正在启动系统音频内录（首次需授权）…";
    setStatus(captureMode === "mic" ? "正在启动麦克风…" : sysStartHint);
    yajiBridge.postAudio({
      action: "start",
      mode: captureMode,
      attemptId: myGen,
    });
    return;
  }

  usingNativeCapture = false;
  setStatus("连接成功，正在请求麦克风…");
  const stream = await navigator.mediaDevices.getUserMedia({
    audio: { sampleRate: 16000, channelCount: 1, echoCancellation: true },
  });
  // P0-05: 若等待授权期间已停录或连接断开，立刻释放麦克风轨，防止后台空转泄漏
  if (myGen !== sessionGen || stopping || disconnected || !ws || ws.readyState !== WebSocket.OPEN) {
    stream.getTracks().forEach(t => t.stop());
    return;
  }
  mediaStream = stream;

  // 兼容 macOS WKWebView/Safari：按真实采样率实时线性重采样到 16000Hz Int16 PCM
  audioCtx = new (window.AudioContext || window.webkitAudioContext)({ sampleRate: 16000 });
  if (audioCtx.state === "suspended") {
    await audioCtx.resume();
  }
  if (myGen !== sessionGen || stopping || disconnected || !audioCtx) return;
  const inputRate = audioCtx.sampleRate || 16000;
  const targetRate = 16000;
  const src = audioCtx.createMediaStreamSource(mediaStream);
  proc = audioCtx.createScriptProcessor(4096, 1, 1);
  let lastMeterAt = 0;
  proc.onaudioprocess = (e) => {
    if (myGen !== sessionGen || paused || stopping || disconnected || !ws || ws.readyState !== WebSocket.OPEN) return;
    const floats = e.inputBuffer.getChannelData(0);

    const now = Date.now();
    if (now - lastMeterAt > 250) {
      lastMeterAt = now;
      let peak = 0;
      for (let i = 0; i < floats.length; i += 16) {
        const v = Math.abs(floats[i]);
        if (v > peak) peak = v;
      }
      updateMeters(peak, peak);
    }

    let pcmFloat = floats;
    if (inputRate !== targetRate) {
      const ratio = inputRate / targetRate;
      const outLen = Math.max(1, Math.floor(floats.length / ratio));
      pcmFloat = new Float32Array(outLen);
      for (let i = 0; i < outLen; i++) {
        const pos = i * ratio;
        const idx = Math.floor(pos);
        const frac = pos - idx;
        const s0 = floats[idx] || 0;
        const s1 = floats[Math.min(idx + 1, floats.length - 1)] || s0;
        pcmFloat[i] = s0 + (s1 - s0) * frac;
      }
    }

    const out = new Int16Array(pcmFloat.length);
    for (let i = 0; i < pcmFloat.length; i++) {
      out[i] = Math.max(-32768, Math.min(32767, Math.round(pcmFloat[i] * 32768)));
    }
    hasSentAudio = true;
    ws.send(out.buffer);
    sentSamples += out.length;
  };
  src.connect(proc);
  proc.connect(audioCtx.destination);

  captureStarted(inputRate !== targetRate ? `已连接（${inputRate}Hz→16kHz）` : "麦克风录音中");
}

function releaseCapture() {
  if (usingNativeCapture && hasNativeAudio) {
    yajiBridge.postAudio({ action: "stop" });
    usingNativeCapture = false;
  }
  if (proc) { proc.onaudioprocess = null; proc.disconnect(); proc = null; }
  if (audioCtx) { audioCtx.close(); audioCtx = null; }
  if (mediaStream) { mediaStream.getTracks().forEach(t => t.stop()); mediaStream = null; }
  if (timerInterval) { clearInterval(timerInterval); timerInterval = null; }
  updateMeters(0, 0);
}

function cleanupAudio(keepModeLocked) {
  releaseCapture();
  $("live-pause").classList.add("hidden");
  const recAct = $("live-rec-active");
  if (recAct) {
    recAct.classList.add("hidden");
    recAct.classList.remove("disconnected");
  }
  if (!keepModeLocked) setModeButtonsDisabled(false);
}

async function stop(navigateAfterUrl) {
  if (stopping) return;
  stopping = true;
  sessionGen += 1;
  releaseCapture();
  updateTimer();
  if (navigateAfterUrl) stopNavigateUrl = navigateAfterUrl;
  // L11: 保存期间锁定收音来源切换
  setModeButtonsDisabled(true);
  $("live-stop").disabled = true;
  setStatus("正在停止并保存…");
  updateLiveActionButtons();

  // 交付录音前确认排队中的速记，避免最后一次星标和停录请求顺序反转。
  await Promise.race([
    Promise.all([syncMeetingTitle(), syncPendingLiveNotes()]),
    new Promise(resolve => setTimeout(resolve, 1500))
  ]);
  const deadline = performance.now() + 1200;
  while (liveNotesQueue.some(note => note.status === "sending") && performance.now() < deadline) {
    await new Promise(resolve => setTimeout(resolve, 40));
  }
  if (!disconnected && ws && ws.readyState === WebSocket.OPEN) {
    ws.send(JSON.stringify({ action: "stop" }));
  } else {
    if (!disconnected) enterReconnect();
    pendingStop = true;
    if (reconnectTimer) { clearTimeout(reconnectTimer); reconnectTimer = null; }
    if (!ws || ws.readyState !== WebSocket.OPEN) tryReconnect();
  }
  cleanupAudio(true);

  if (!pendingStop) scheduleStopFallback();
}

function scheduleStopFallback() {
  // B6: 若服务端不回 type:'final'（崩了/超时），8s 后跳目标页，避免永久卡住
  if (stopFallbackTimer) clearTimeout(stopFallbackTimer);
  stopFallbackTimer = setTimeout(() => {
    stopFallbackTimer = null;
    location.href = stopNavigateUrl || (meetingId ? `/m/${meetingId}` : "/");
  }, 8000);
}

// L08: 录音中点击左上角返回列表时先二次确认，防止误触直接终止采集
const backLink = $("live-back-link");
if (backLink) {
  backLink.addEventListener("click", async (e) => {
    if (!isRecordingActive()) return;
    e.preventDefault();
    const ok = await confirmDialog("返回会议列表将结束本次实时记录并保存已录内容，确定继续？", {
      title: paused ? "录音已暂停" : "正在实时记录",
      okText: "停止并返回",
      cancelText: paused ? "保持暂停" : "继续记录",
      danger: true,
    });
    if (ok) stop("/");
  });
}

window.addEventListener("beforeunload", () => {
  if (!stopping && !disconnected && ws && ws.readyState === WebSocket.OPEN) {
    ws.send(JSON.stringify({ action: "stop" }));
  }
  cleanupAudio(true);
});

$("live-start").addEventListener("click", start);
$("live-pause").addEventListener("click", togglePause);
$("live-stop").addEventListener("click", () => stop());
updateLiveActionButtons();

// Issue #1: 桌面小组件/托盘点击「开始实时记录」进入 /live?autostart=1 时自动直接开录
window.__yajiIsLiveRecording = () => isRecordingActive();
window.__yajiTriggerAutoStart = () => {
  if (isRecordingActive() || ($("live-start") && $("live-start").disabled)) {
    return "already_recording";
  }
  start();
  return "started";
};

(function maybeAutoStartFromWidget() {
  const params = new URLSearchParams(location.search);
  if (params.get("autostart") !== "1") return;
  try {
    params.delete("autostart");
    const qs = params.toString();
    history.replaceState(null, "", location.pathname + (qs ? "?" + qs : "") + location.hash);
  } catch {}
  setTimeout(() => {
    if (!isRecordingActive() && $("live-start") && !$("live-start").disabled) {
      start();
    }
  }, 60);
})();
