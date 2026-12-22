import asyncio
import copy
import logging
import time
import uuid
from datetime import datetime
from typing import Optional

from app import asr, audio, live_checkpoint, live_minutes, llm, minute_batches, minutes, storage, stream, transcript

log = logging.getLogger(__name__)

_tasks: dict[str, dict] = {}
# 每场会议当前主整理/管线任务归属，防止重复并发任务互相覆盖终态（P0-08）
_active_meeting_tasks: dict[str, str] = {}
_parallel_topic_tasks: set[str] = set()
# P1: 这把锁只护 ASR 模型单例（asr.transcribe 不能并发，会破坏模型内部 cache/state）。
# convert(ffmpeg)/polish/summarize(LLM) 都不需要它——放开后多文件批处理时，文件 N
# 的 convert 可与文件 N-1 的 ASR 并行，吞吐显著提升。锁只在 _run_asr 内部获取。
_asr_lock = asyncio.Lock()
# 并发 ffmpeg 上限：批处理一次传几十个文件时，避免同时 spawn 几十个 ffmpeg 进程。
_CONVERT_SEM = asyncio.Semaphore(3)

# B8: 常驻进程里每个 register_task 都往 _tasks 塞且从不清理，跑几周/几百个会议后
# 内存堆几百个 task dict（各带 ≤300 logs）。设上限，注册时清理最旧的终态 task。
_MAX_TASKS = 256
_TERMINAL_STATUSES = {"done", "error", "asr_done"}

CONVERT_END = 5
ASR_FAKE_END = 50
ASR_REAL_END = 55
SUMMARY_END = 72
POLISH_START = 75
POLISH_END = 99
TOPICS_END = 100

# B10: 进度条 ETA 用的 ASR 实时率（每秒音频耗多少秒识别）。写死 0.25 是 GPU 实测值，
# 在 CPU/Mac 上严重低估（实测 RTF≈4.7），进度条会"假完成"。按 device 给不同 RTF。
_rtf_cache: float | None = None


def _asr_rtf() -> float:
    global _rtf_cache
    if _rtf_cache is not None:
        return _rtf_cache
    try:
        import torch
        if torch.cuda.is_available():
            rtf = 0.025
        elif getattr(torch.backends, "mps", None) and torch.backends.mps.is_available():
            rtf = 0.25
        else:
            rtf = 4.7
    except Exception:
        rtf = 0.25
    _rtf_cache = rtf
    return rtf


def estimate_total_seconds(duration_ms: int) -> float:
    return duration_ms / 1000 * _asr_rtf()


def _prune_tasks() -> None:
    """Keep _tasks bounded. Evicts oldest terminal tasks first; never drops a
    busy (in-flight) task unless there are more than _MAX_TASKS busy at once."""
    if len(_tasks) <= _MAX_TASKS:
        return
    for tid in list(_tasks.keys()):  # dict keeps insertion order
        if len(_tasks) <= _MAX_TASKS:
            break
        if _tasks[tid].get("status") in _TERMINAL_STATUSES:
            del _tasks[tid]
    while len(_tasks) > _MAX_TASKS:  # still over: too many busy, drop oldest
        del _tasks[next(iter(_tasks))]


def register_task(meeting_id: str) -> dict:
    task_id = uuid.uuid4().hex
    state = {
        "task_id": task_id,
        "meeting_id": meeting_id,
        "status": "pending",
        "progress": 0,
        "step": "",
        "error": None,
        "started_at": 0.0,
        "estimated_total_s": 0.0,
        "logs": [],
    }
    _tasks[task_id] = state
    _prune_tasks()
    return state


def latest_task_id(meeting_id: str) -> Optional[str]:
    """Most recently registered task for a meeting (a meeting may accumulate
    several tasks across resume/retry — the newest one is the live one)."""
    for tid, st in reversed(list(_tasks.items())):
        if st["meeting_id"] == meeting_id:
            return tid
    return None


def get_active_task(meeting_id: str, statuses: Optional[set[str]] = None) -> Optional[dict]:
    """Return the latest in-flight task for a meeting if one is still running."""
    for st in reversed(list(_tasks.values())):
        if st["meeting_id"] != meeting_id:
            continue
        cur = st.get("status")
        if statuses is not None:
            if cur in statuses:
                return st
        elif cur not in _TERMINAL_STATUSES:
            return st
    return None


def claim_meeting_task(meeting_id: str, task_id: str) -> None:
    previous = _active_meeting_tasks.get(meeting_id)
    if previous and previous != task_id and previous in _tasks:
        _tasks[previous]["superseded"] = True
    _active_meeting_tasks[meeting_id] = task_id


def release_meeting_task(meeting_id: str, task_id: str) -> None:
    if _active_meeting_tasks.get(meeting_id) == task_id:
        _active_meeting_tasks.pop(meeting_id, None)


def is_current_meeting_task(meeting_id: str, task_id: str) -> bool:
    owner = _active_meeting_tasks.get(meeting_id)
    return (owner is None or owner == task_id) and not _tasks.get(task_id, {}).get("superseded")


def get_progress(task_id: str) -> Optional[dict]:
    state = _tasks.get(task_id)
    if state is None:
        return None
    return {
        "status": state["status"],
        "progress": state["progress"],
        "step": state["step"],
        "error": state["error"],
    }


def update(task_id: str, **fields) -> None:
    if task_id in _tasks:
        _tasks[task_id].update(fields)


def append_log(meeting_id: str, level: str, msg: str) -> None:
    entry = {"ts": time.time(), "level": level, "msg": msg}
    try:
        storage.append_log_line(meeting_id, entry)
    except Exception:
        pass
    matched = [st for st in _tasks.values() if st["meeting_id"] == meeting_id]
    for st in matched:
        st["logs"].append(entry)
        if len(st["logs"]) > 300:
            st["logs"] = st["logs"][-300:]


def get_logs(meeting_id: str) -> dict:
    tid = latest_task_id(meeting_id)
    if tid is not None:
        st = _tasks[tid]
        return {"status": st["status"], "progress": st["progress"], "step": st["step"], "logs": st["logs"]}
    meta = storage.get_meeting(meeting_id)
    status = meta["meta"]["status"] if meta else "unknown"
    logs = storage.read_log_lines(meeting_id)
    progress = 100 if status == "done" else (ASR_REAL_END if status == "asr_done" else 0)
    return {"status": status, "progress": progress, "step": "", "logs": logs}


def _log_cb(meeting_id: str):
    def cb(level, msg):
        append_log(meeting_id, level, msg)
    return cb


def _resolve_template_hint(tpl_id: str, purpose: str = "summarize") -> str:
    if not tpl_id:
        return ""
    for t in storage.load_templates() or llm.DEFAULT_TEMPLATES:
        if t.get("id") == tpl_id:
            return llm.template_prompt_block(t, purpose=purpose)
    return ""


def advance_asr_progress(task_id: str, elapsed_s: float) -> None:
    state = _tasks.get(task_id)
    if not state or state.get("estimated_total_s", 0) <= 0:
        return
    ratio = min(elapsed_s / state["estimated_total_s"], 1.0)
    fake_progress = CONVERT_END + int((ASR_FAKE_END - CONVERT_END) * ratio)
    state["progress"] = max(state["progress"], fake_progress)


def _fmt_dur(sec: float) -> str:
    sec = int(round(sec))
    if sec < 60:
        return f"{sec}s"
    m, s = divmod(sec, 60)
    return f"{m}m{s}s"


def _record_timing(meeting_id: str, stage: str, elapsed: float) -> None:
    storage.merge_meta_dict(meeting_id, "timings", {stage: round(elapsed, 1)})


def _log_stage_summary(meeting_id: str, title: str, *stages) -> None:
    data = storage.get_meeting(meeting_id)
    timings = (data.get("meta") or {}).get("timings") or {} if data else {}
    parts = [f"{label} {_fmt_dur(timings.get(key, 0))}" for key, label in stages]
    total = sum(timings.get(k, 0) for k, _ in stages)
    append_log(meeting_id, "info", f"{title}: {' · '.join(parts)} · 共 {_fmt_dur(total)}")


async def run_pipeline(meeting_id: str, cfg, task_id: Optional[str] = None) -> None:
    # P1: 锁不再包住整条 pipeline（见 _asr_lock 注释）。convert/ASR 顺序执行本就不重叠，
    # 但去掉外层锁后，多个会议的 pipeline 可交错：文件 N 的 convert 能与文件 N-1 的 ASR 并行。
    if task_id is None:
        task_id = latest_task_id(meeting_id) or register_task(meeting_id)["task_id"]
    try:
        await _convert_audio(task_id, meeting_id, cfg)
        await _run_asr(task_id, meeting_id, cfg)
        storage.update_meta(meeting_id, status="asr_done")
        update(task_id, status="asr_done", progress=ASR_REAL_END, step="识别完成，待整理")
        _log_stage_summary(meeting_id, "识别阶段完成", ("convert", "转换"), ("asr", "识别"))
    except Exception as e:
        storage.update_meta(meeting_id, status="error", error=str(e))
        update(task_id, status="error", error=str(e), step="失败")


async def _convert_audio(task_id, meeting_id, cfg) -> None:
    storage.update_meta(meeting_id, status="converting")
    update(task_id, status="converting", progress=0, step="音频转换")
    append_log(meeting_id, "info", "音频转换: 转为 16kHz wav ...")
    mdir = storage.meeting_dir(meeting_id)
    meta = storage.get_meeting(meeting_id)["meta"]
    src = mdir / meta["audio_file"]
    dst = mdir / "audio_wav.wav"
    loop = asyncio.get_running_loop()
    # P1: ffmpeg/ffprobe 是阻塞 subprocess，必须丢到线程池执行——否则会卡住整个事件
    # 循环。解锁后多 pipeline 并发时尤其致命：一个 convert 会冻住所有 HTTP/WS 与别的
    # pipeline 的 ASR await。同时用 _CONVERT_SEM 限制并发 ffmpeg 数量。
    t0 = time.time()
    async with _CONVERT_SEM:
        await loop.run_in_executor(None, audio.convert_to_wav, str(src), str(dst))
    convert_s = time.time() - t0
    duration_ms = await loop.run_in_executor(None, audio.get_duration_ms, str(dst))
    append_log(meeting_id, "info", f"音频转换完成: 时长 {duration_ms/1000:.0f}s（耗时 {convert_s:.1f}s）")
    storage.update_meta(
        meeting_id,
        audio_wav="audio_wav.wav",
        duration_ms=duration_ms,
    )
    _record_timing(meeting_id, "convert", convert_s)
    update(task_id, progress=CONVERT_END, started_at=time.time(),
           estimated_total_s=estimate_total_seconds(duration_ms))


async def _run_asr(task_id, meeting_id, cfg) -> None:
    storage.update_meta(meeting_id, status="asr_running")
    update(task_id, status="asr_running", step="语音识别")
    mdir = storage.meeting_dir(meeting_id)
    wav = str(mdir / "audio_wav.wav")
    loop = asyncio.get_running_loop()
    # P1: 模型单例互斥。排队等待时给个"排队"提示（不跑 fake ticker，避免空等时进度虚增）；
    # 拿到锁后才真正开始识别并计时。
    if asr.is_busy():
        update(task_id, step="排队等待识别")
        append_log(meeting_id, "info", "前面有任务正在识别，排队中…")
    async with _asr_lock:
        update(task_id, step="语音识别")
        stop_fake = asyncio.Event()

        async def fake_ticker():
            start = time.time()
            while not stop_fake.is_set():
                await asyncio.sleep(2)
                advance_asr_progress(task_id, time.time() - start)

        ticker = asyncio.create_task(fake_ticker())
        t0 = time.time()
        try:
            raw = await loop.run_in_executor(None, asr.transcribe, wav, cfg.asr, _log_cb(meeting_id))
        finally:
            stop_fake.set()
            await ticker
    asr_s = time.time() - t0
    storage.save_json(meeting_id, transcript.REFINED, raw)
    if raw.get("sentences"):
        raw, _ = transcript.reconcile({}, raw, {}, stream.load_hotwords() or [])
    storage.save_raw(meeting_id, raw)
    storage.update_meta(meeting_id, spk_count=raw.get("spk_count", 0))
    _record_timing(meeting_id, "asr", asr_s)
    update(task_id, progress=ASR_REAL_END)


async def _run_polish(task_id, meeting_id, cfg, *, retry_failed=False) -> None:
    storage.update_meta(meeting_id, status="llm_polishing")
    update(task_id, status="llm_polishing", step="正在整理逐字稿", progress=POLISH_START)
    data = storage.get_meeting(meeting_id)
    if not data["raw"]:
        raise RuntimeError("raw.json missing, cannot polish")
    sentences = data["raw"]["sentences"]
    meta = data.get("meta") or {}
    ctx = meta.get("meeting_context") or ""
    hint = _resolve_template_hint(meta.get("template") or "", purpose="polish")

    def on_chunks(completed, total, retained):
        if not is_current_meeting_task(meeting_id, task_id):
            return
        counts = {"completed": completed, "total": total, "retained": retained}
        storage.update_meta(meeting_id, polish_progress=counts)
        step = f"逐字稿整理中 {completed}/{total}"
        if retained:
            step += f" · {retained} 段保留原文"
        progress = POLISH_START + completed * (POLISH_END - POLISH_START) // max(total, 1)
        update(task_id, step=step, progress=progress)

    quality = {}
    t0 = time.time()
    ckpt = storage.meeting_dir(meeting_id) / ".polish_cache.json"
    model = cfg.llm
    provider = model.api if model.mode == "api" else model.ollama
    signature = minute_batches.digest(sentences, ctx, hint, str(model.polish_chunk_minutes), str(model.mode),
                                      str(llm._model_name(model)), str(getattr(provider, "base_url", "")),
                                      str(getattr(model, "temperature", "")), llm.POLISH_PROMPT)
    if retry_failed:
        previous = data.get("processed") or ""
        parts = previous.split("\n\n---\n\n")
        if (meta.get("polish_retry") != minute_batches.digest(signature, previous)
                or len(parts) != len(llm.chunk_sentences(sentences, model.polish_chunk_minutes))):
            raise ValueError("原文、整理版或设置已变化，已保留当前内容，请重新整理")
        # 只把成功段作为初值。相同原文和模板下无需再次请求成功的片段。
        storage.save_json(meeting_id, ckpt.name, {"total": len(parts), "signature": signature,
                          "chunks": {str(i): part for i, part in enumerate(parts) if " [整理失败]" not in part}})

    usage = {"stage": "polish"}
    with llm.measure_usage(usage):
        md = await asyncio.to_thread(
            llm.polish, sentences, cfg.llm, on_log=_log_cb(meeting_id),
            meeting_context=ctx, template_hint=hint, on_quality=quality.update,
            checkpoint_path=ckpt, on_chunks=on_chunks, signature=signature,
        )
    if not is_current_meeting_task(meeting_id, task_id):
        return
    with storage._meta_lock(meeting_id):
        current = storage.get_meeting(meeting_id)
        if (not current or current["raw"] != data["raw"] or current["processed"] != data["processed"]
                or not is_current_meeting_task(meeting_id, task_id)):
            append_log(meeting_id, "warn", "生成期间原文或整理版已修改，保留当前内容")
            return
        storage.save_processed(meeting_id, md)
        retry = minute_batches.digest(signature, md) if " [整理失败]" in md else None
        storage.update_meta(meeting_id, polish_usage=usage, polish_retry=retry)
    try:
        ckpt.unlink(missing_ok=True)
    except Exception:
        pass
    if quality.get("flagged"):
        msg = (f"整理稿与原文几乎一致（{quality['flagged']}/{quality['total']} 段相似度 "
               f"{quality['similarity']:.0%}），模型疑似未实际整理。"
               "建议：到「设置」更换更强的模型（如 API 模式）后，点「重新整理」重试。")
        # 新告警要重新弹出：上一次用户点过关闭不代表这次也看过
        storage.update_meta(meeting_id, polish_warning=msg, polish_warning_dismissed=False)
    elif "flagged" in quality:
        storage.update_meta(meeting_id, polish_warning=None, polish_warning_dismissed=False)
    _record_timing(meeting_id, "polish", time.time() - t0)
    update(task_id, progress=POLISH_END)


def _minutes_input(meeting_id, data):
    if not data:
        raise ValueError("会议不存在")
    meta = data["meta"]
    sentences = (data.get("raw") or {}).get("sentences") or []
    if not sentences:
        raise ValueError("缺少有效原文，已保留上次纪要")
    template = meta.get("template") or "general"
    return {
        "sentences": sentences,
        "names": meta.get("speaker_names") or {},
        "template": template,
        "meeting_context": meta.get("meeting_context") or "",
        "template_hint": _resolve_template_hint(template),
        "starred": minutes.starred_indices(storage.load_notes(meeting_id), sentences),
    }


async def _run_summarize(task_id, meeting_id, cfg) -> None:
    storage.update_meta(meeting_id, status="llm_summarizing", polish_progress=None,
                        minutes_progress=None, failed_stage=None, error=None)
    update(task_id, status="llm_summarizing", step="正在生成纪要", progress=ASR_REAL_END)
    data = storage.get_meeting(meeting_id)
    inputs = _minutes_input(meeting_id, data)
    stats = {}
    completed = []
    model = copy.deepcopy(cfg.llm)
    segments = live_minutes.load(meeting_id)
    live = storage.load_json(meeting_id, transcript.LIVE) or {}
    cuts = transcript.segment_cuts(live.get("sentences", []), segments)

    def checkpoint(op, key, value):
        if not is_current_meeting_task(meeting_id, task_id):
            raise RuntimeError("已由新任务接管")
        return storage.minutes_checkpoint(meeting_id, op, key, value)

    def report(stage, done, total):
        if not is_current_meeting_task(meeting_id, task_id):
            raise RuntimeError("已由新任务接管")
        label = {"merge": "正在合并纪要", "final": "正在生成整场纪要",
                 "extract": f"纪要已整理 {done}/{total} 段"}[stage]
        storage.update_meta(meeting_id, minutes_progress=dict(stage=stage, completed=done, total=total))
        update(task_id, step=label, progress=ASR_REAL_END + 13 * done // total)

    t0 = time.time()
    try:
        result = await asyncio.to_thread(llm.summarize, "", model, **inputs, segments=segments,
                                         stats=stats, completed=completed, checkpoint=checkpoint,
                                         on_progress=report, cuts=cuts)
    finally:
        append_log(meeting_id, "info", f"终稿请求统计 {stats}")
        if completed and _active_meeting_tasks.get(meeting_id) == task_id:
            try:
                live_minutes.accept_supplements(meeting_id, completed)
            except OSError:
                append_log(meeting_id, "warn", "分段小结未能回填，仍保留终稿生成结果")
    if not result or (isinstance(result, dict) and not llm.has_summary_content(result)):
        raise ValueError("模型未返回有效的正式纪要，请重试")
    with storage._meta_lock(meeting_id):
        if _active_meeting_tasks.get(meeting_id) != task_id:
            return
        current = storage.get_meeting(meeting_id)
        if inputs != _minutes_input(meeting_id, current) or cfg.llm != model:
            raise ValueError("发言、身份或会议设置已更新，请用最新内容重新生成纪要")
        if any(data.get(k) != current.get(k) for k in ("summary", "summary_json")):
            raise ValueError("生成期间纪要已编辑，保留了你的修改")
        structured = result if isinstance(result, dict) else None
        storage.publish_summary(meeting_id, llm.summary_to_md(result) if structured else result, structured)
        pending = sum(1 for row in (structured or {}).get("open_questions", []) if isinstance(row, dict) and row.get("review"))
        storage.update_meta(meeting_id, live_minutes_draft=False, summary_stale=False,
                            minutes_usage=stats, minutes_progress=None, minutes_review_count=pending,
                            status="llm_topics", error=None, failed_stage=None)
        try:
            storage.minutes_checkpoint(meeting_id, "clear")
        except OSError:
            append_log(meeting_id, "warn", "纪要已保存，未能清理分段缓存")
    _record_timing(meeting_id, "summarize", time.time() - t0)
    update(task_id, status="llm_topics", step="纪要已生成，正在整理议题", progress=SUMMARY_END)


async def _run_topics(task_id, meeting_id, cfg, force: bool = False) -> None:
    """生成议题时间轴，可在纪要之后、与纪要并行或单独触发。
    失败只记 warn 不影响纪要与 done 状态。已有分段（无论手动还是上次已生成）
    在非 force 重试/续跑时跳过，避免浪费 LLM 调用。"""
    data = storage.get_meeting(meeting_id)
    if not data:
        return
    sentences = (data.get("raw") or {}).get("sentences") or []
    if not sentences:
        return
    existing = storage.load_topics(meeting_id)
    if existing and not force:
        if existing.get("manual"):
            append_log(meeting_id, "info", "议题时间轴已有手动修改，跳过自动生成（如需覆盖请在详情页点「重新生成」）")
            return
        if existing.get("segments"):
            append_log(meeting_id, "info", f"议题时间轴已存在（{len(existing['segments'])} 段），跳过重复生成")
            return
    cur_status = (data.get("meta") or {}).get("status")
    parallel_mode = (task_id in _parallel_topic_tasks) or cur_status in ("llm_polishing", "llm_summarizing")
    if not parallel_mode:
        storage.update_meta(meeting_id, status="llm_topics")
        update(task_id, status="llm_topics", step="生成议题时间轴", progress=SUMMARY_END)
    t0 = time.time()
    usage = {"stage": "topics"}
    with llm.measure_usage(usage):
        segs = await asyncio.to_thread(llm.segment_topics, sentences, cfg.llm, _log_cb(meeting_id))
    if is_current_meeting_task(meeting_id, task_id):
        storage.update_meta(meeting_id, topics_usage=usage)
    _record_timing(meeting_id, "topics", time.time() - t0)
    if segs:
        if not is_current_meeting_task(meeting_id, task_id):
            return
        latest = storage.get_meeting(meeting_id)
        if not latest or latest.get("raw") != data.get("raw"):
            append_log(meeting_id, "warn", "发言内容已变化，跳过旧议题结果")
            return
        # 落盘前再查一次 manual，防止并行期间用户刚手动编辑保存被覆盖（P0-09）
        latest_existing = storage.load_topics(meeting_id)
        if latest_existing and latest_existing.get("manual") and not force:
            append_log(meeting_id, "info", "议题时间轴在生成期间被手动修改，保留用户手动版本")
            if not parallel_mode:
                update(task_id, progress=TOPICS_END)
            return
        storage.save_topics(meeting_id, {
            "segments": segs, "manual": False,
            "generated_at": datetime.now().isoformat(timespec="seconds"),
        })
        append_log(meeting_id, "info", f"议题时间轴生成完成：共 {len(segs)} 段议题")
        if not parallel_mode:
            update(task_id, progress=TOPICS_END)
    else:
        append_log(meeting_id, "warn", "议题时间轴生成失败（模型未返回有效分段），可在详情页重试或手动编辑")
        if not parallel_mode:
            update(task_id, progress=TOPICS_END)


async def resume_llm(meeting_id: str, cfg, task_id: str) -> str:
    """仅恢复中断任务时复用终版，主动重新整理仍生成新纪要。"""
    meta = storage.get_meeting_meta(meeting_id) or {}
    if meta.get("status") == "done" and meta.get("polish_retry"):
        return await retry_llm(meeting_id, cfg, task_id, reuse_summary=True, retry_polish=True)
    stage = meta.get("failed_stage") or meta.get("status")
    if stage in ("llm_polishing", "llm_topics") and storage.has_final_summary(meta) and not meta.get("summary_stale"):
        append_log(meeting_id, "info", "保留已生成的终版纪要，继续处理未完成的部分")
        return await retry_llm(meeting_id, cfg, task_id, reuse_summary=True)
    return await retry_llm(meeting_id, cfg, task_id)


async def retry_llm(meeting_id: str, cfg, task_id: Optional[str] = None, *,
                    reuse_summary: bool = False, retry_polish: bool = False) -> str:
    if task_id is None:
        task_id = register_task(meeting_id)["task_id"]
    claim_meeting_task(meeting_id, task_id)
    _parallel_topic_tasks.add(task_id)
    # 优先级优化：先出「终版 AI 纪要」，再补「议题时间轴」与「分段逐字稿润色」，
    # 避免长会议 7-15 段逐字稿润色阻塞用户查看终版纪要；内网/本机模型严格串行防排队雪崩。
    try:
        if live_minutes.running(meeting_id) and not reuse_summary:
            storage.update_meta(meeting_id, status="llm_summarizing")
            update(task_id, status="llm_summarizing", step="等待当前小结完成")
        async def _safe_topics():
            try:
                await _run_topics(task_id, meeting_id, cfg)
            except Exception as e:
                # 议题分段是渐进增强：失败不拖垮整理结果
                append_log(meeting_id, "warn", f"议题时间轴生成出错（不影响纪要）：{e}")

        await live_minutes.finish_current(meeting_id)
        serial = llm.is_serial_llm(getattr(cfg, "llm", None) if cfg is not None else None)
        if reuse_summary or serial:
            if reuse_summary:
                update(task_id, status="llm_topics", step="纪要已生成，正在检查议题", progress=SUMMARY_END)
            else:
                await _run_summarize(task_id, meeting_id, cfg)
            if not is_current_meeting_task(meeting_id, task_id):
                update(task_id, status="done", progress=100, step="已被更新任务替代")
                return task_id
            if not retry_polish:
                await _safe_topics()
        else:
            await asyncio.gather(_run_summarize(task_id, meeting_id, cfg), _safe_topics())
        if not is_current_meeting_task(meeting_id, task_id):
            update(task_id, status="done", progress=100, step="已被更新任务替代")
            return task_id
        # 先发布终稿，长时间逐字稿润色前优先补最近收尾片段。
        if not retry_polish and live_minutes.kick(meeting_id, getattr(cfg, "llm", None), newest_only=True):
            await live_minutes.finish_current(meeting_id)
        if retry_polish:
            await _run_polish(task_id, meeting_id, cfg, retry_failed=True)
        else:
            await _run_polish(task_id, meeting_id, cfg)

        if not is_current_meeting_task(meeting_id, task_id):
            update(task_id, status="done", progress=100, step="已被更新任务替代")
            return task_id
        storage.update_meta(meeting_id, status="done", error=None, live_minutes_draft=False, failed_stage=None)
        update(task_id, status="done", progress=100, step="完成")
        _log_stage_summary(meeting_id, "整理完成",
                           ("convert", "转换"), ("asr", "识别"), ("summarize", "总结"), ("polish", "整理"))
    except Exception as e:
        if is_current_meeting_task(meeting_id, task_id):
            stage = (storage.get_meeting_meta(meeting_id) or {}).get("status")
            storage.update_meta(meeting_id, status="error", failed_stage=stage, error=str(e))
        update(task_id, status="error", error=str(e))
    finally:
        _parallel_topic_tasks.discard(task_id)
        release_meeting_task(meeting_id, task_id)
        if not retry_polish and is_current_meeting_task(meeting_id, task_id):
            live_minutes.kick(meeting_id, getattr(cfg, "llm", None))
    return task_id


async def generate_topics(meeting_id: str, cfg, task_id: Optional[str] = None, force: bool = False) -> str:
    """单独触发议题生成（详情页「生成议题时间轴 / 重新生成」）。
    不改变会议本身的终态与错误信息：跑完恢复原 status/error，失败只标记 task。"""
    if task_id is None:
        task_id = register_task(meeting_id)["task_id"]
    data = storage.get_meeting(meeting_id)
    prev_meta = (data.get("meta") or {}) if data else {}
    prev_status = prev_meta.get("status")
    prev_error = prev_meta.get("error")
    restore = prev_status if prev_status in ("done", "asr_done", "error") else "done"
    restore_error = prev_error if restore == "error" else None
    try:
        await _run_topics(task_id, meeting_id, cfg, force=force)
        storage.update_meta(meeting_id, status=restore, error=restore_error)
        update(task_id, status="done", progress=100, step="完成")
    except Exception as e:
        storage.update_meta(meeting_id, status=restore, error=restore_error)
        update(task_id, status="error", error=str(e))
    return task_id


async def finalize_live(meeting_id: str, result: dict, pcm: bytes, sample_rate: int, cfg,
                        task_id: Optional[str] = None) -> None:
    """Live stream stopped: persist audio + streaming transcript immediately,
    then upgrade with an offline second pass in the background.

    The offline pass cold-loads the model (minutes on first run) and can stall
    for a long time on a wedged GPU — the user must see their transcript and a
    settled status the moment the meeting ends, not when the offline pass
    finishes. If the refinement fails or times out, the streaming-quality
    fallback stays on disk and the meeting still lands on asr_done.
    """
    t0 = time.time()
    fname = await asyncio.to_thread(storage.save_live_audio, meeting_id, pcm, sample_rate)
    duration_ms = (len(pcm) // 2) * 1000 // sample_rate

    # 会中说话人是临时分组，二次识别前暂不推断参会人数。
    sentences = result.get("sentences") or []
    transcript.save_live(meeting_id, sentences)
    storage.update_meta(
        meeting_id,
        status="asr_done",
        audio_file=fname,
        audio_wav=fname,
        duration_ms=duration_ms,
        spk_count=0,
        live_refined=False, live_saving=False, live_disconnected=False, checkpoint_failed=False,
    )
    live_checkpoint.clear(meeting_id)
    _record_timing(meeting_id, "live", time.time() - t0)
    append_log(meeting_id, "info",
               f"实时记录已保存（{duration_ms / 1000:.0f}s，流式 {len(sentences)} 句），正在后台进行二次识别…")

    refine = asyncio.create_task(_refine_live(meeting_id, fname, duration_ms, cfg, task_id))
    _live_refine_tasks.add(refine)
    refine.add_done_callback(_live_refine_tasks.discard)


# Strong refs to in-flight refinement tasks: asyncio keeps only weakrefs to
# tasks, so a GC pass could silently collect a refinement that still runs.
_live_refine_tasks: set = set()

# Bounds for the refinement wait. Generous on purpose: cold model load plus
# slow devices are legit; the timeout only catches pathological native stalls.
_REFINE_TIMEOUT_FLOOR = 2700.0   # 45min: cold load ~4min + slow-device margin
_REFINE_TIMEOUT_CAP = 7200.0     # 2h: even CPU gets there; beyond that it's hung


async def _use_streaming_fallback(mid, cfg, tid, reason):
    data = storage.get_meeting(mid)
    if not data:
        return
    has_text = bool((data.get("raw") or {}).get("sentences"))
    storage.update_meta(mid, status="asr_done", live_refined=False,
                        refinement_warning=reason, error=None if has_text else reason, live_text_missing=not has_text)
    if getattr(cfg, "llm", None) is not None and has_text:
        append_log(mid, "warn", "改用已保存的实时字幕生成纪要，可稍后重试二次识别")
        await retry_llm(mid, cfg, task_id=tid)
    else:
        update(tid, status="error", error=reason, step=reason)


async def _refine_live(meeting_id: str, fname: str, duration_ms: int, cfg,
                       task_id: Optional[str]) -> None:
    """Offline second pass on the saved live wav; upgrades raw.json in place.

    While it runs the meeting shows 识别中 (asr_running) and the fallback
    transcript is already visible; on success the page auto-reloads into the
    refined transcript (poll hits the asr_done terminal). A native GPU stall
    cannot be interrupted in-process — the wait_for timeout only bounds how
    long we leave the status on asr_running; the fallback data is already
    safe either way.
    """
    if task_id is None:
        task_id = register_task(meeting_id)["task_id"]
    update(task_id, status="asr_running", step="实时二次识别")
    storage.update_meta(meeting_id, status="asr_running")
    mdir = storage.meeting_dir(meeting_id)
    wav_path = str(mdir / fname)
    loop = asyncio.get_running_loop()
    # Generous on purpose: cold model load + slow devices are legit; the
    # timeout only catches pathological native stalls.
    timeout = min(max(_REFINE_TIMEOUT_FLOOR, estimate_total_seconds(duration_ms) * 4),
                  _REFINE_TIMEOUT_CAP)
    t0 = time.time()
    try:
        if asr.is_busy():
            update(task_id, step="排队等待二次识别")
            append_log(meeting_id, "info", "前面有任务正在识别，二次识别排队中…")
        async with _asr_lock:
            update(task_id, step="实时二次识别")
            raw = await asyncio.wait_for(
                loop.run_in_executor(None, asr.transcribe, wav_path, cfg.asr, _log_cb(meeting_id)),
                timeout=timeout,
            )
    except asyncio.TimeoutError:
        asr.clear_busy()  # worker thread never comes back; reset the phantom flag
        append_log(meeting_id, "error",
                   f"实时离线二次识别超时（>{timeout:.0f}s），已保留实时识别结果；可点「恢复任务」重试")
        await _use_streaming_fallback(meeting_id, cfg, task_id, "二次识别超时")
        return
    except Exception as e:
        log.exception("实时离线二次识别失败")
        append_log(meeting_id, "warn", f"实时离线二次识别失败：{e}，已保留实时识别结果")
        await _use_streaming_fallback(meeting_id, cfg, task_id, "二次识别失败")
        return

    try:
        existing_data = storage.get_meeting(meeting_id)
        if existing_data is None:
            update(task_id, status="done", progress=100, step="会议已删除")
            return
        existing_sents = (existing_data.get("raw") or {}).get("sentences") or []
        if latest_task_id(meeting_id) not in (None, task_id):
            update(task_id, status="done", step="已被新任务替代")
            return
        names = existing_data["meta"].get("speaker_names") or {}
        refined_sents = [s for s in (raw or {}).get("sentences") or [] if (s.get("text") or "").strip()]
        if refined_sents:
            storage.save_json(meeting_id, transcript.REFINED, raw)
            effective, names = transcript.reconcile(existing_data.get("raw") or {}, raw, names,
                                                     stream.load_hotwords() or [])
            effective_sents = effective["sentences"]
            spk_count = effective["spk_count"]
            storage.save_raw(meeting_id, effective)
            transcript.remap_notes(meeting_id, existing_sents, effective_sents)
            append_log(meeting_id, "info",
                       f"二次识别完成：{len(refined_sents)} 句，{spk_count} 位说话人"
                       f"（耗时 {time.time() - t0:.0f}s）")
        else:
            # 离线二次识别意外返回空句，而实时流式已有内容：绝不用空结果覆盖兜底转写（P0-10）
            effective_sents = existing_sents
            spk_count = (existing_data.get("meta") or {}).get("spk_count", 0)
            append_log(meeting_id, "warn",
                       f"二次识别未检出语音，已保留实时识别兜底稿（{len(existing_sents)} 句）")
        storage.update_meta(meeting_id, status="asr_done", speaker_names=names,
                            spk_count=spk_count, live_refined=True, live_text_missing=not effective_sents, error=None,
                            summary_stale=storage.has_final_summary(existing_data["meta"]),
                            refinement_warning="二次识别未检出语音" if existing_sents and not refined_sents else None)
        _record_timing(meeting_id, "live_asr", time.time() - t0)
    except Exception as e:
        append_log(meeting_id, "warn", f"二次识别结果保存失败：{e}，已保留实时识别结果")
        update(task_id, status="error", error=str(e), step="保存失败")
        storage.update_meta(meeting_id, status="asr_done")
        return

    # 会后无缝衔接：有有效发言且配置了 LLM 时，自动衔接生成终版纪要与议题时间轴
    if getattr(cfg, "llm", None) is not None and effective_sents:
        append_log(meeting_id, "info", "自动衔接生成终版会议纪要与议题时间轴…")
        await retry_llm(meeting_id, cfg, task_id=task_id)
    else:
        update(task_id, status="asr_done", progress=ASR_REAL_END, step="识别完成，待整理")


async def recover_live(meeting_id: str, cfg, task_id: Optional[str] = None) -> str:
    """Re-run the offline second pass for a live meeting whose wav was saved
    but whose refinement never completed (service restart / native stall).

    Wraps run_pipeline so meta.live_refined gets set; without that flag the
    meeting would keep matching the "needs refinement" resume branch on every
    cron pass and re-queue itself forever.
    """
    if task_id is None:
        task_id = register_task(meeting_id)["task_id"]
    meta = storage.get_meeting_meta(meeting_id) or {}
    if (storage.meeting_dir(meeting_id) / "audio_live.wav").exists():
        await _refine_live(meeting_id, "audio_live.wav", meta.get("duration_ms") or 0, cfg, task_id)
        return task_id
    await run_pipeline(meeting_id, cfg, task_id)
    data = storage.get_meeting(meeting_id)
    if data and (data.get("meta") or {}).get("status") == "asr_done":
        storage.update_meta(meeting_id, live_refined=True, error=None)
        if getattr(cfg, "llm", None) is not None and ((data.get("raw") or {}).get("sentences") or []):
            append_log(meeting_id, "info", "恢复识别完成，自动衔接生成终版会议纪要…")
            await retry_llm(meeting_id, cfg, task_id=task_id)
    return task_id
