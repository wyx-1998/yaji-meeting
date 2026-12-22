"""External AI / MCP domain service layer for 伢记 (yaji-meeting).

Provides progressive, token-friendly read queries and safe light-write
operations over local meeting storage (reusing app.storage and app.llm).
Works completely offline without requiring the HTTP server on port 8000.
"""

from __future__ import annotations

import os
import re
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Optional

from app import config as cfg_mod
from app import llm, storage

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class MCPServiceError(Exception):
    """Expected user/tool-level error returned cleanly via MCP isError=True."""


def resolve_config_path(explicit: Optional[str] = None) -> Path:
    raw = explicit or os.environ.get("YAJI_CONFIG") or os.environ.get("TINGJI_CONFIG")
    if raw:
        return Path(raw).expanduser().resolve()
    return (PROJECT_ROOT / "config.yaml").resolve()


def load_runtime_policy(config_path: Optional[Path] = None) -> tuple[cfg_mod.MCPConfig, Path]:
    """Load current MCP policy and sync storage.DATA_DIR from config.yaml.

    Called before each MCP tool invocation so settings toggled in the web UI
    (data_dir, expose_notes, allow_write) take effect immediately without
    restarting the external AI client.
    """
    cpath = resolve_config_path(str(config_path) if config_path else None)
    if cpath.exists():
        try:
            cfg = cfg_mod.load_config(str(cpath))
            data_dir = Path(cfg.storage.data_dir).expanduser()
            if not data_dir.is_absolute():
                data_dir = (cpath.parent / data_dir).resolve()
            storage.set_data_dir(str(data_dir))
            return cfg.mcp, data_dir
        except Exception:
            pass
    return cfg_mod.MCPConfig(), storage.get_data_dir()


def _fmt_clock(sec: float) -> str:
    s = max(0, int(round(sec)))
    h, rem = divmod(s, 3600)
    m, ss = divmod(rem, 60)
    return f"{h:d}:{m:02d}:{ss:02d}" if h > 0 else f"{m:d}:{ss:02d}"


def _fmt_duration(ms: int) -> str:
    if not ms or ms <= 0:
        return "--"
    sec = int(ms // 1000)
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h}小时{m}分{s}秒"
    if m > 0:
        return f"{m}分{s}秒"
    return f"{s}秒"


def _spk_label(spk: Any, names: dict) -> str:
    key = str(spk)
    return names.get(key) or names.get(spk) or f"说话人{key}"


def _apply_speaker_names(text: str, names: dict) -> str:
    if not text or not names:
        return text
    return re.sub(
        r"说话人\s*(\d+)",
        lambda m: names.get(m.group(1)) or f"说话人{m.group(1)}",
        text,
    )


def _apply_names_to_summary_json(sj: Optional[dict], names: dict) -> Optional[dict]:
    if not isinstance(sj, dict):
        return None

    def _map_items(items):
        out = []
        for it in (items or []):
            if isinstance(it, dict):
                row = {"text": _apply_speaker_names(str(it.get("text") or ""), names)}
                if it.get("ts"):
                    row["ts"] = list(it["ts"])
                out.append(row)
            elif isinstance(it, str) and it.strip():
                out.append({"text": _apply_speaker_names(it.strip(), names)})
        return out

    out = {
        "summary": _apply_speaker_names(str(sj.get("summary") or ""), names),
        "decisions": _map_items(sj.get("decisions")),
        "action_items": _map_items(sj.get("action_items")),
        "open_questions": _map_items(sj.get("open_questions")),
    }
    kp = _map_items(sj.get("key_points"))
    if kp:
        out["key_points"] = kp
    return out


def _compute_participants(sentences: list[dict], names: dict, spk_count: int) -> list[dict]:
    stats: dict[str, dict] = {}
    for s in sentences:
        spk = str(s.get("spk", 0))
        start_ms = int(s.get("start") or 0)
        end_ms = int(s.get("end") or start_ms)
        dur = max(0, end_ms - start_ms)
        row = stats.get(spk)
        if row is None:
            row = {
                "spk_id": int(spk) if spk.isdigit() else spk,
                "name": _spk_label(spk, names),
                "sentence_count": 0,
                "duration_ms": 0,
                "first_ts_sec": round(start_ms / 1000.0, 1),
                "first_ts_text": _fmt_clock(start_ms / 1000.0),
            }
            stats[spk] = row
        row["sentence_count"] += 1
        row["duration_ms"] += dur

    # Ensure named speakers or spk_count range are still represented even if 0 sentences
    for i in range(max(0, int(spk_count or 0))):
        k = str(i)
        if k not in stats:
            stats[k] = {
                "spk_id": i,
                "name": _spk_label(i, names),
                "sentence_count": 0,
                "duration_ms": 0,
                "first_ts_sec": None,
                "first_ts_text": "--",
            }

    total_dur = sum(r["duration_ms"] for r in stats.values()) or 1
    out = []
    for row in stats.values():
        row["duration_text"] = _fmt_duration(row["duration_ms"])
        row["share_pct"] = round(row["duration_ms"] * 100.0 / total_dur, 1) if row["duration_ms"] > 0 else 0.0
        out.append(row)
    out.sort(key=lambda r: (-r["duration_ms"], -r["sentence_count"], str(r["spk_id"])))
    return out


def _require_meeting(meeting_id: str) -> dict:
    mid = (meeting_id or "").strip()
    if not storage.is_valid_meeting_id(mid):
        raise MCPServiceError(f"无效的会议 ID：{meeting_id}")
    data = storage.get_meeting(mid)
    if data is None:
        raise MCPServiceError(f"未找到会议：{mid}")
    return data


def _matches_speaker_filter(spk: Any, names: dict, speaker_filter: str) -> bool:
    q = speaker_filter.strip().lower()
    if not q:
        return True
    spk_str = str(spk).lower()
    label = _spk_label(spk, names).lower()
    default_label = f"说话人{spk_str}"
    return q == spk_str or q in label or q in default_label


def _parse_date_bound(val: Optional[str]) -> Optional[str]:
    if not val:
        return None
    s = val.strip()
    if not s:
        return None
    if not re.match(r"^\d{4}-\d{2}-\d{2}", s):
        raise MCPServiceError(f"日期格式应为 YYYY-MM-DD，收到：{val}")
    return s[:10]


# ---------------------------------------------------------------------------
# Read Tools
# ---------------------------------------------------------------------------

def list_meetings(
    *,
    keyword: Optional[str] = None,
    tag: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    status: Optional[str] = None,
    limit: int = 20,
) -> dict:
    """List local meetings with lightweight metadata for discovery."""
    kw = (keyword or "").strip().lower()
    tag_f = (tag or "").strip().lower()
    st_f = (status or "").strip().lower()
    d_from = _parse_date_bound(date_from)
    d_to = _parse_date_bound(date_to)
    cap = max(1, min(int(limit or 20), 100))

    items = storage.list_meetings()
    matched = []
    for m in items:
        mid = m.get("id", "")
        title = str(m.get("title") or "")
        tags = m.get("tags") or []
        created = str(m.get("created_at") or "")
        created_day = created[:10]
        names = m.get("speaker_names") or {}

        if kw:
            hay = " ".join([
                title,
                " ".join(str(t) for t in tags),
                " ".join(str(v) for v in names.values()),
            ]).lower()
            if kw not in hay:
                continue
        if tag_f and not any(str(t).lower() == tag_f for t in tags):
            continue
        if st_f and str(m.get("status") or "").lower() != st_f:
            continue
        if d_from and created_day and created_day < d_from:
            continue
        if d_to and created_day and created_day > d_to:
            continue

        mdir = storage.meeting_dir(mid)
        spk_count = int(m.get("spk_count") or 0)
        speakers = [_spk_label(i, names) for i in range(spk_count)] if spk_count > 0 else list(names.values())
        notes = storage.load_notes(mid)
        matched.append({
            "id": mid,
            "title": title,
            "created_at": created,
            "duration_ms": int(m.get("duration_ms") or 0),
            "duration_text": _fmt_duration(int(m.get("duration_ms") or 0)),
            "status": m.get("status"),
            "source": m.get("source") or "upload",
            "tags": tags,
            "spk_count": spk_count,
            "speakers": speakers,
            "has_summary": storage.has_final_summary(m),
            "summary_stale": bool(m.get("summary_stale")),
            "has_processed": (mdir / "processed.md").exists(),
            "has_topics": (mdir / "topics.json").exists(),
            "notes_count": len(notes),
        })

    return {
        "total": len(matched),
        "returned": min(len(matched), cap),
        "meetings": matched[:cap],
    }


def search_meetings(
    *,
    query: str,
    scope: str = "all",
    speaker: Optional[str] = None,
    limit: int = 20,
) -> dict:
    """Full-text search across meetings (summary, processed text, raw transcript)."""
    q = (query or "").strip()
    if not q:
        raise MCPServiceError("搜索关键词 query 不能为空")
    q_low = q.lower()
    sc = (scope or "all").strip().lower()
    if sc not in ("all", "summary", "transcript", "processed"):
        raise MCPServiceError("scope 必须为 all / summary / transcript / processed")
    spk_f = (speaker or "").strip()
    cap = max(1, min(int(limit or 20), 50))

    results = []
    for meta in storage.list_meetings():
        if len(results) >= cap:
            break
        mid = meta.get("id", "")
        data = storage.get_meeting(mid)
        if not data:
            continue
        names = meta.get("speaker_names") or {}
        title = str(meta.get("title") or "")
        created = str(meta.get("created_at") or "")

        if sc in ("all", "summary") and not spk_f:
            sum_md = _apply_speaker_names(data.get("summary") or "", names)
            if sum_md and q_low in sum_md.lower():
                pos = sum_md.lower().find(q_low)
                snippet = sum_md[max(0, pos - 60): min(len(sum_md), pos + 140)].strip()
                results.append({
                    "meeting_id": mid,
                    "title": title,
                    "created_at": created,
                    "source_type": "summary",
                    "ts_sec": None,
                    "ts_text": None,
                    "speaker": None,
                    "snippet": snippet,
                })
                if len(results) >= cap:
                    break

        if sc in ("all", "processed") and not spk_f:
            proc_md = _apply_speaker_names(data.get("processed") or "", names)
            if proc_md and q_low in proc_md.lower():
                pos = proc_md.lower().find(q_low)
                snippet = proc_md[max(0, pos - 60): min(len(proc_md), pos + 140)].strip()
                results.append({
                    "meeting_id": mid,
                    "title": title,
                    "created_at": created,
                    "source_type": "processed",
                    "ts_sec": None,
                    "ts_text": None,
                    "speaker": None,
                    "snippet": snippet,
                })
                if len(results) >= cap:
                    break

        if sc in ("all", "transcript"):
            sents = (data.get("raw") or {}).get("sentences") or []
            per_meeting_hits = 0
            for idx, s in enumerate(sents):
                if spk_f and not _matches_speaker_filter(s.get("spk", 0), names, spk_f):
                    continue
                txt = str(s.get("text") or "")
                if q_low in txt.lower():
                    start_sec = round((s.get("start") or 0) / 1000.0, 1)
                    results.append({
                        "meeting_id": mid,
                        "title": title,
                        "created_at": created,
                        "source_type": "transcript",
                        "sentence_idx": idx,
                        "ts_sec": start_sec,
                        "ts_text": _fmt_clock(start_sec),
                        "speaker": _spk_label(s.get("spk", 0), names),
                        "snippet": txt,
                    })
                    per_meeting_hits += 1
                    if len(results) >= cap or per_meeting_hits >= 5:
                        break

    return {
        "query": q,
        "scope": sc,
        "total_matches": len(results),
        "results": results,
    }


def get_meeting_overview(
    *,
    meeting_id: str,
    include_notes: bool = False,
    policy: Optional[cfg_mod.MCPConfig] = None,
) -> dict:
    """Return full structured overview of a single meeting (minutes, participants, topics)."""
    pol = policy or cfg_mod.MCPConfig()
    data = _require_meeting(meeting_id)
    meta = data.get("meta") or {}
    names = meta.get("speaker_names") or {}
    sentences = (data.get("raw") or {}).get("sentences") or []
    topics_raw = storage.load_topics(meeting_id) or {"segments": [], "manual": False}
    notes = storage.load_notes(meeting_id)

    participants = _compute_participants(sentences, names, int(meta.get("spk_count") or 0))
    summary_json = _apply_names_to_summary_json(data.get("summary_json"), names)
    summary_md = _apply_speaker_names(data.get("summary") or "", names)

    topic_segs = []
    for seg in (topics_raw.get("segments") or []):
        st = float(seg.get("start") or 0)
        en = float(seg.get("end") or st)
        topic_segs.append({
            "topic": seg.get("topic") or "",
            "phase": seg.get("phase") or "讨论",
            "start_sec": round(st, 1),
            "end_sec": round(en, 1),
            "start_text": _fmt_clock(st),
            "end_text": _fmt_clock(en),
        })

    out: dict[str, Any] = {
        "meta": {
            "id": meta.get("id", meeting_id),
            "title": meta.get("title") or "",
            "created_at": meta.get("created_at") or "",
            "duration_ms": int(meta.get("duration_ms") or 0),
            "duration_text": _fmt_duration(int(meta.get("duration_ms") or 0)),
            "status": meta.get("status"),
            "source": meta.get("source") or "upload",
            "tags": meta.get("tags") or [],
            "meeting_context": meta.get("meeting_context") or "",
            "template": meta.get("template") or "",
            "live_minutes_draft": bool(meta.get("live_minutes_draft")),
            "summary_stale": bool(meta.get("summary_stale")),
            "spk_count": int(meta.get("spk_count") or 0),
        },
        "participants": participants,
        "summary": {
            "structured": summary_json,
            "markdown": summary_md,
        },
        "topics": {
            "manual": bool(topics_raw.get("manual")),
            "segments": topic_segs,
        },
        "stats": {
            "sentence_count": len(sentences),
            "has_processed": bool(data.get("processed")),
            "notes_count": len(notes),
        },
    }

    if include_notes:
        if pol.expose_notes:
            out["notes"] = _format_notes(notes, sentences)
        else:
            out["notes"] = None
            out["notes_blocked_reason"] = (
                "个人笔记默认对外部 AI 隐藏。请在「伢记 → 设置 → AI 接入」开启「允许外部 AI 读取个人笔记」后再试。"
            )
    return out


def _format_notes(notes: list[dict], sentences: list[dict]) -> list[dict]:
    out = []
    for n in notes:
        anchor = n.get("anchor")
        anchor_ts = None
        anchor_text = None
        if isinstance(anchor, dict) and anchor.get("type") == "sentence":
            idx = anchor.get("idx")
            if isinstance(idx, int) and 0 <= idx < len(sentences):
                s = sentences[idx]
                anchor_ts = _fmt_clock((s.get("start") or 0) / 1000.0)
                anchor_text = str(s.get("text") or "")[:80]
        out.append({
            "id": n.get("id"),
            "text": n.get("text") or "",
            "anchor": anchor,
            "anchor_ts": anchor_ts,
            "anchor_text": anchor_text,
            "created_at": n.get("created_at") or "",
            "updated_at": n.get("updated_at") or "",
        })
    return out


def get_meeting_notes(
    *,
    meeting_id: str,
    policy: Optional[cfg_mod.MCPConfig] = None,
) -> dict:
    """Explicitly read personal notes for a meeting (gated by mcp.expose_notes)."""
    pol = policy or cfg_mod.MCPConfig()
    data = _require_meeting(meeting_id)
    if not pol.expose_notes:
        raise MCPServiceError(
            "当前配置未开启外部 AI 读取个人笔记权限。请在「伢记 → 设置 → AI 接入」开启「允许外部 AI 读取个人笔记」。"
        )
    meta = data.get("meta") or {}
    sentences = (data.get("raw") or {}).get("sentences") or []
    notes = storage.load_notes(meeting_id)
    return {
        "meeting_id": meeting_id,
        "title": meta.get("title") or "",
        "total": len(notes),
        "notes": _format_notes(notes, sentences),
    }


def get_meeting_transcript(
    *,
    meeting_id: str,
    view: str = "raw",
    speaker: Optional[str] = None,
    start_sec: Optional[float] = None,
    end_sec: Optional[float] = None,
    keyword: Optional[str] = None,
    offset: int = 0,
    limit: int = 100,
) -> dict:
    """Read raw transcript sentences or polished markdown with filtering & pagination."""
    data = _require_meeting(meeting_id)
    meta = data.get("meta") or {}
    names = meta.get("speaker_names") or {}
    title = meta.get("title") or ""
    v = (view or "raw").strip().lower()
    if v not in ("raw", "processed"):
        raise MCPServiceError("view 必须为 raw 或 processed")

    off = max(0, int(offset or 0))
    kw = (keyword or "").strip().lower()

    if v == "processed":
        proc = _apply_speaker_names(data.get("processed") or "", names)
        if not proc:
            return {
                "meeting_id": meeting_id,
                "title": title,
                "view": "processed",
                "total_chars": 0,
                "offset": 0,
                "has_more": False,
                "content": "",
            }
        # Split by speaker sections when filtering by speaker or keyword
        if speaker or kw:
            sections = [sec.strip() for sec in re.split(r"(?=^## )", proc, flags=re.M) if sec.strip()]
            spk_q = (speaker or "").strip().lower()
            kept = []
            for sec in sections:
                if spk_q and spk_q not in sec.splitlines()[0].lower():
                    continue
                if kw and kw not in sec.lower():
                    continue
                kept.append(sec)
            proc = "\n\n".join(kept)
        char_limit = max(500, min(int(limit or 12000), 30000))
        if limit <= 500:
            # Default sentence limit (100) shouldn't truncate processed markdown to 100 chars
            char_limit = 12000
        sliced = proc[off: off + char_limit]
        return {
            "meeting_id": meeting_id,
            "title": title,
            "view": "processed",
            "total_chars": len(proc),
            "offset": off,
            "has_more": off + len(sliced) < len(proc),
            "content": sliced,
        }

    # view == "raw"
    sents = (data.get("raw") or {}).get("sentences") or []
    spk_f = (speaker or "").strip()
    st_ms = int(float(start_sec) * 1000) if start_sec is not None else None
    en_ms = int(float(end_sec) * 1000) if end_sec is not None else None
    cap = max(1, min(int(limit or 100), 500))

    filtered = []
    for idx, s in enumerate(sents):
        s_start = int(s.get("start") or 0)
        s_end = int(s.get("end") or s_start)
        if st_ms is not None and s_end < st_ms:
            continue
        if en_ms is not None and s_start > en_ms:
            continue
        if spk_f and not _matches_speaker_filter(s.get("spk", 0), names, spk_f):
            continue
        txt = str(s.get("text") or "")
        if kw and kw not in txt.lower():
            continue
        filtered.append({
            "idx": idx,
            "start_sec": round(s_start / 1000.0, 1),
            "end_sec": round(s_end / 1000.0, 1),
            "ts": _fmt_clock(s_start / 1000.0),
            "spk_id": s.get("spk", 0),
            "speaker": _spk_label(s.get("spk", 0), names),
            "text": txt,
        })

    page = filtered[off: off + cap]
    return {
        "meeting_id": meeting_id,
        "title": title,
        "view": "raw",
        "total": len(filtered),
        "offset": off,
        "limit": cap,
        "has_more": off + len(page) < len(filtered),
        "sentences": page,
    }


def get_meeting_action_items(
    *,
    days: Optional[int] = None,
    tag: Optional[str] = None,
    limit: int = 20,
) -> dict:
    """Aggregate action items, decisions, and open questions across recent meetings."""
    tag_f = (tag or "").strip().lower()
    cap = max(1, min(int(limit or 20), 50))
    cutoff = None
    if days is not None and int(days) > 0:
        cutoff = (datetime.now() - timedelta(days=int(days))).strftime("%Y-%m-%d")

    groups = []
    for meta in storage.list_meetings():
        if len(groups) >= cap:
            break
        created_day = str(meta.get("created_at") or "")[:10]
        if cutoff and created_day and created_day < cutoff:
            continue
        tags = meta.get("tags") or []
        if tag_f and not any(str(t).lower() == tag_f for t in tags):
            continue
        mid = meta.get("id", "")
        data = storage.get_meeting(mid)
        if not data or not data.get("summary_json"):
            continue
        names = meta.get("speaker_names") or {}
        sj = _apply_names_to_summary_json(data.get("summary_json"), names) or {}
        actions = sj.get("action_items") or []
        decisions = sj.get("decisions") or []
        questions = sj.get("open_questions") or []
        if not actions and not decisions and not questions:
            continue
        groups.append({
            "meeting_id": mid,
            "title": meta.get("title") or "",
            "created_at": meta.get("created_at") or "",
            "tags": tags,
            "action_items": actions,
            "decisions": decisions,
            "open_questions": questions,
        })

    return {
        "meetings_count": len(groups),
        "items": groups,
    }


# ---------------------------------------------------------------------------
# Light Write Tools (gated by mcp.allow_write)
# ---------------------------------------------------------------------------

def _require_write_allowed(policy: Optional[cfg_mod.MCPConfig]) -> None:
    pol = policy or cfg_mod.MCPConfig()
    if not pol.allow_write:
        raise MCPServiceError(
            "当前配置未开启外部 AI 写回权限。请在「伢记 → 设置 → AI 接入」开启「允许外部 AI 轻度写回」。"
        )


def update_meeting_tags(
    *,
    meeting_id: str,
    tags: list[str],
    mode: str = "add",
    policy: Optional[cfg_mod.MCPConfig] = None,
) -> dict:
    """Add, remove, or replace tags on a meeting."""
    _require_write_allowed(policy)
    data = _require_meeting(meeting_id)
    if not isinstance(tags, list):
        raise MCPServiceError("tags 必须为字符串数组")
    m = (mode or "add").strip().lower()
    if m not in ("add", "remove", "replace"):
        raise MCPServiceError("mode 必须为 add / remove / replace")

    cleaned_in = []
    for t in tags:
        s = str(t or "").strip()[:20]
        if s and s not in cleaned_in:
            cleaned_in.append(s)

    existing = list((data.get("meta") or {}).get("tags") or [])
    if m == "replace":
        final = cleaned_in
    elif m == "add":
        final = list(existing)
        for s in cleaned_in:
            if s not in final:
                final.append(s)
    else:
        drop = set(cleaned_in)
        final = [s for s in existing if s not in drop]

    final = final[:20]
    storage.update_meta(meeting_id, tags=final)
    if final:
        storage.add_tags_to_library(final)
    return {"ok": True, "meeting_id": meeting_id, "tags": final}


def rename_meeting_speaker(
    *,
    meeting_id: str,
    spk_id: Any,
    name: str,
    policy: Optional[cfg_mod.MCPConfig] = None,
) -> dict:
    """Rename a speaker ID (e.g. 0 -> '张三'), or pass empty string to reset."""
    _require_write_allowed(policy)
    data = _require_meeting(meeting_id)
    try:
        spk_int = int(spk_id)
        if spk_int < 0:
            raise ValueError()
    except (TypeError, ValueError):
        raise MCPServiceError(f"无效的说话人编号 spk_id：{spk_id}")

    key = str(spk_int)
    clean_name = str(name or "").strip()[:40]
    names = dict((data.get("meta") or {}).get("speaker_names") or {})
    if clean_name and clean_name != f"说话人{key}":
        names[key] = clean_name
    else:
        names.pop(key, None)
    storage.update_meta(meeting_id, speaker_names=names)
    return {
        "ok": True,
        "meeting_id": meeting_id,
        "spk_id": spk_int,
        "name": _spk_label(spk_int, names),
        "speaker_names": names,
    }


def add_meeting_note(
    *,
    meeting_id: str,
    text: str,
    sentence_idx: Optional[int] = None,
    policy: Optional[cfg_mod.MCPConfig] = None,
) -> dict:
    """Append a personal note to a meeting (optionally anchored to a sentence index)."""
    _require_write_allowed(policy)
    data = _require_meeting(meeting_id)
    body = str(text or "").strip()
    if not body:
        raise MCPServiceError("笔记内容 text 不能为空")
    if len(body) > 2000:
        raise MCPServiceError("笔记内容过长（最多 2000 字）")

    anchor = None
    if sentence_idx is not None:
        if isinstance(sentence_idx, bool) or not isinstance(sentence_idx, int):
            raise MCPServiceError("sentence_idx 必须为整数")
        sents = (data.get("raw") or {}).get("sentences") or []
        if sentence_idx < 0 or sentence_idx >= len(sents):
            raise MCPServiceError(f"sentence_idx 超出原句范围（0..{max(0, len(sents) - 1)}）")
        anchor = {"type": "sentence", "idx": sentence_idx}

    now = datetime.now().isoformat(timespec="seconds")
    note = {
        "id": uuid.uuid4().hex[:12],
        "anchor": anchor,
        "text": body,
        "created_at": now,
        "updated_at": now,
    }
    notes = storage.load_notes(meeting_id)
    notes.append(note)
    storage.save_notes(meeting_id, notes)
    return {"ok": True, "meeting_id": meeting_id, "note": note}


# ---------------------------------------------------------------------------
# MCP Resources Helper
# ---------------------------------------------------------------------------

def render_transcript_plain(meeting_id: str) -> str:
    data = _require_meeting(meeting_id)
    meta = data.get("meta") or {}
    names = meta.get("speaker_names") or {}
    sents = (data.get("raw") or {}).get("sentences") or []
    lines = [f"# {meta.get('title') or meeting_id}（原文逐字稿）", ""]
    for s in sents:
        ts = _fmt_clock((s.get("start") or 0) / 1000.0)
        lines.append(f"[{ts}] {_spk_label(s.get('spk', 0), names)}：{s.get('text') or ''}")
    return "\n".join(lines).strip()


def render_summary_markdown(meeting_id: str) -> str:
    data = _require_meeting(meeting_id)
    meta = data.get("meta") or {}
    names = meta.get("speaker_names") or {}
    title = meta.get("title") or meeting_id
    sj = _apply_names_to_summary_json(data.get("summary_json"), names)
    if sj and llm.has_summary_content(sj):
        return f"# {title}\n\n" + llm.summary_to_md(sj)
    md = _apply_speaker_names(data.get("summary") or "", names)
    return f"# {title}\n\n{md}" if md else f"# {title}\n\n（该会议尚未生成 AI 纪要）"
