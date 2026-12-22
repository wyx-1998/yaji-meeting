import json
import logging
import os
import re
import shutil
import threading
import time
import uuid
import wave
from datetime import datetime
from functools import lru_cache
from pathlib import Path

log = logging.getLogger(__name__)

DATA_DIR = Path("data")

_meta_locks_guard = threading.Lock()
_meta_locks: dict[str, threading.RLock] = {}
_tag_lib_lock = threading.Lock()

DEFAULT_TAGS = ["周会", "需求评审", "项目对齐", "客户沟通", "复盘"]


def _meta_lock(meeting_id: str) -> threading.RLock:
    with _meta_locks_guard:
        lk = _meta_locks.get(meeting_id)
        if lk is None:
            lk = threading.RLock()
            _meta_locks[meeting_id] = lk
        return lk


def _replace_with_retry(src: Path, dst: Path, retries: int = 8, delay: float = 0.05) -> None:
    """Replace dst with src, retrying transient Windows PermissionError locks."""
    for attempt in range(retries):
        try:
            src.replace(dst)
            return
        except PermissionError:
            if attempt >= retries - 1:
                raise
            time.sleep(delay * (attempt + 1))


def _rename_with_retry(src: Path, dst: Path, retries: int = 8, delay: float = 0.05) -> None:
    """Rename path, retrying transient Windows file-lock PermissionError."""
    for attempt in range(retries):
        try:
            src.rename(dst)
            return
        except PermissionError:
            if attempt >= retries - 1:
                raise
            time.sleep(delay * (attempt + 1))


def _rmtree_with_retry(target: Path, retries: int = 8, delay: float = 0.05) -> None:
    """Remove directory tree, retrying transient Windows Defender / handle locks."""
    for attempt in range(retries):
        try:
            shutil.rmtree(target)
            return
        except PermissionError:
            if attempt >= retries - 1:
                raise
            time.sleep(delay * (attempt + 1))


def _atomic_write_text(path: Path, text: str) -> None:
    """Atomic text write with unique temp name to avoid cross-thread tmp clobber."""
    tmp = path.parent / f".{path.name}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        tmp.write_text(text, encoding="utf-8", newline="\n")
        _replace_with_retry(tmp, path)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass
        raise

# Meeting ids are system-generated as {YYYYMMDD}-{HHMMSS}-{slug}; anything else
# (notably ".", "..", "/") must never reach the filesystem layer.
_VALID_ID = re.compile(r"^\d{8}-\d{6}-[\w一-龥-]+$")


def is_valid_meeting_id(meeting_id: str) -> bool:
    return bool(_VALID_ID.match(meeting_id or ""))


def set_data_dir(path: str) -> Path:
    global DATA_DIR
    DATA_DIR = Path(path).expanduser().resolve()
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    return DATA_DIR


def get_data_dir() -> Path:
    return DATA_DIR



def _slugify(title: str) -> str:
    s = re.sub(r"[^\w一-龥\-]", "-", title.strip())
    s = re.sub(r"-+", "-", s).strip("-")
    return s[:40] or "untitled"


def _write_meta(mdir: Path, meta: dict) -> None:
    """Atomic write (unique tmp + rename) so a crash or concurrent write can't
    leave a half-written meta.json that would break the whole meeting list."""
    _atomic_write_text(mdir / "meta.json", json.dumps(meta, ensure_ascii=False, indent=2))


def _read_meta(mdir: Path) -> dict | None:
    f = mdir / "meta.json"
    if not f.exists():
        return None
    try:
        return json.loads(f.read_text(encoding="utf-8"))
    except Exception:
        return None


def _read_json(p: Path):
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None


def _read_text(p: Path):
    if not p.exists():
        return None
    return p.read_text(encoding="utf-8")


def _alloc_meeting_dir(title: str) -> tuple[str, Path]:
    """Allocate a unique meeting directory even when two meetings share the
    same second and title."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    base = f"{ts}-{_slugify(title)}"
    candidate = base
    for _ in range(16):
        mdir = DATA_DIR / candidate
        try:
            mdir.mkdir(parents=False, exist_ok=False)
            return candidate, mdir
        except FileExistsError:
            candidate = f"{base}-{uuid.uuid4().hex[:4]}"
    candidate = f"{base}-{uuid.uuid4().hex[:8]}"
    mdir = DATA_DIR / candidate
    mdir.mkdir(parents=True, exist_ok=True)
    return candidate, mdir


def create_meeting(title: str, audio_path: str, ext: str) -> str:
    meeting_id, mdir = _alloc_meeting_dir(title)
    dst = mdir / f"audio.{ext}"
    shutil.copyfile(audio_path, dst)
    meta = {
        "id": meeting_id,
        "title": title,
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "audio_file": f"audio.{ext}",
        "audio_wav": None,
        "duration_ms": 0,
        "status": "pending",
        "spk_count": 0,
        "error": None,
        "polish_warning": None,
        "tags": [],
        "source": "upload",
    }
    _write_meta(mdir, meta)
    return meeting_id


def create_live_meeting(title: str) -> str:
    """Create a meeting with no input audio for live streaming."""
    meeting_id, mdir = _alloc_meeting_dir(title)
    meta = {
        "id": meeting_id,
        "title": title,
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "audio_file": None,
        "audio_wav": None,
        "duration_ms": 0,
        "status": "live_recording",
        "spk_count": 0,
        "error": None,
        "polish_warning": None,
        "tags": [],
        "source": "live",
    }
    _write_meta(mdir, meta)
    return meeting_id


def save_live_audio(meeting_id: str, pcm: bytes, sample_rate: int = 16000, *,
                    allow_empty_overwrite: bool = False) -> str:
    """Atomically write PCM int16 mono to a wav file, protecting existing non-empty
    audio from being wiped by an empty late-reconnect finalize."""
    mdir = DATA_DIR / meeting_id
    fname = "audio_live.wav"
    path = mdir / fname
    if not pcm and not allow_empty_overwrite and path.exists():
        try:
            if path.stat().st_size > 44:
                log.warning("skipping empty live audio overwrite for %s (existing size=%d)",
                            meeting_id, path.stat().st_size)
                return fname
        except OSError:
            pass
    tmp = mdir / f".{fname}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        with wave.open(str(tmp), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(sample_rate)
            w.writeframes(pcm)
        _replace_with_retry(tmp, path)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass
        raise
    return fname


def list_meetings() -> list[dict]:
    if not DATA_DIR.exists():
        return []
    items = []
    for d in DATA_DIR.iterdir():
        if not d.is_dir():
            continue
        meta = _read_meta(d)
        if meta:
            items.append(meta)
    items.sort(key=lambda m: m["created_at"], reverse=True)
    return items


def get_meeting_meta(meeting_id: str) -> dict | None:
    if not is_valid_meeting_id(meeting_id):
        return None
    return _read_meta(DATA_DIR / meeting_id)


def get_meeting(meeting_id: str) -> dict | None:
    if not is_valid_meeting_id(meeting_id):
        return None
    with _meta_lock(meeting_id):
        return _meeting_snapshot(meeting_id)


def _meeting_snapshot(meeting_id):
    meta = get_meeting_meta(meeting_id)
    if not meta:
        return None
    mdir = DATA_DIR / meeting_id
    return {
        "meta": meta,
        "raw": _read_json(mdir / "raw.json"),
        "processed": _read_text(mdir / "processed.md"),
        **_published_summary(mdir),
    }


def load_json(meeting_id: str, name: str):
    return _read_json(meeting_dir(meeting_id) / name)


def save_json(meeting_id: str, name: str, value) -> None:
    _atomic_write_text(meeting_dir(meeting_id) / name, json.dumps(value, ensure_ascii=False))


def minutes_checkpoint(mid, op, key=None, value=None):
    """每场只存已成功提取的事实。键由该批实际输入和模型配置计算，不保存密钥和完整提示。"""
    path = meeting_dir(mid) / ".minutes-cache.json"
    with _meta_lock(mid):
        if op == "clear":
            path.unlink(missing_ok=True)
            return
        cache = _read_json(path)
        if not isinstance(cache, dict):
            cache = {}
        if op == "read":
            return cache.get(key)
        if op != "write":
            raise ValueError("未知的纪要暂存操作")
        cache[key] = value
        save_json(mid, path.name, cache)


def save_raw(meeting_id: str, raw: dict) -> None:
    _atomic_write_text(
        DATA_DIR / meeting_id / "raw.json",
        json.dumps(raw, ensure_ascii=False, indent=2),
    )


def save_processed(meeting_id: str, md: str) -> None:
    _atomic_write_text(DATA_DIR / meeting_id / "processed.md", md)


@lru_cache(maxsize=512)
def _legacy_retained_count(path: Path, mtime_ns: int) -> int:
    # 旧版每位说话人都可能带失败标记，同一分段只计一次。缓存数字，不缓存正文。
    text = _read_text(path) or ""
    if " [整理失败]" not in text:
        return 0
    return sum(bool(re.search(r"^## 说话人 .+ \[整理失败\]$", part, re.M))
               for part in text.split("\n\n---\n\n"))


def legacy_retained_count(meeting_id: str) -> int:
    if not is_valid_meeting_id(meeting_id):
        return 0
    path = DATA_DIR / meeting_id / "processed.md"
    try:
        return _legacy_retained_count(path, path.stat().st_mtime_ns)
    except (OSError, UnicodeError):
        return 0


def save_summary(meeting_id: str, md: str) -> None:
    _atomic_write_text(DATA_DIR / meeting_id / "summary.md", md)


_PREVIOUS_SUMMARY = ".summary.previous.json"


def _published_summary(folder):
    # 进程在替换两个兼容文件之间退出时，旧稿仍是唯一公开版本。
    previous = _read_json(folder / _PREVIOUS_SUMMARY)
    if isinstance(previous, dict) and "summary" in previous and "summary_json" in previous:
        return {"summary": previous["summary"], "summary_json": previous["summary_json"]}
    return {"summary": _read_text(folder / "summary.md"), "summary_json": _read_json(folder / "summary.json")}


def publish_summary(meeting_id, markdown, structured):
    """这两个文件是一份纪要。移除上版快照才提交，异常退出后仍可读取上版。"""
    with _meta_lock(meeting_id):
        folder = meeting_dir(meeting_id)
        marker = folder / _PREVIOUS_SUMMARY
        previous = _published_summary(folder)
        save_json(meeting_id, _PREVIOUS_SUMMARY, previous)
        try:
            save_summary(meeting_id, markdown)
            save_summary_json(meeting_id, structured)
            marker.unlink()
        except Exception:
            # 兼容直接打开 Markdown 的读者。磁盘不可写时保留快照供应用读取。
            try:
                if previous["summary"] is None:
                    (folder / "summary.md").unlink(missing_ok=True)
                else:
                    save_summary(meeting_id, previous["summary"])
                save_summary_json(meeting_id, previous["summary_json"])
                marker.unlink(missing_ok=True)
            except OSError:
                log.warning("纪要文件未能恢复，继续从上版快照读取")
            raise


def has_final_summary(meta: dict) -> bool:
    """只核对纪要文件，避免首页轮询时加载音频或整篇逐字稿。"""
    mid = meta.get("id")
    if not is_valid_meeting_id(mid) or meta.get("live_minutes_draft"):
        return False
    try:
        with _meta_lock(mid):
            data = _published_summary(DATA_DIR / mid)
        if (data["summary"] or "").strip():
            return True
        structured = data["summary_json"]
        return isinstance(structured, dict) and any(structured.get(k) for k in (
            "summary", "key_points", "decisions", "action_items", "open_questions"))
    except (OSError, UnicodeError):
        return False


def save_summary_json(meeting_id: str, data) -> None:
    f = DATA_DIR / meeting_id / "summary.json"
    if data is None:
        if f.exists():
            f.unlink()
        return
    _atomic_write_text(f, json.dumps(data, ensure_ascii=False, indent=2))


# --- v0.7 个人笔记层（3.2）: notes.json，独立于纪要本体，重新整理不覆盖 ---

def load_notes(meeting_id: str) -> list:
    if not is_valid_meeting_id(meeting_id):
        return []
    data = _read_json(DATA_DIR / meeting_id / "notes.json")
    return data if isinstance(data, list) else []


def save_notes(meeting_id: str, notes: list) -> None:
    _atomic_write_text(
        DATA_DIR / meeting_id / "notes.json",
        json.dumps(notes, ensure_ascii=False, indent=2),
    )


# --- v0.7 议题时间轴（3.3）: topics.json，{"segments": [...], "manual": bool} ---

def load_topics(meeting_id: str) -> dict | None:
    if not is_valid_meeting_id(meeting_id):
        return None
    data = _read_json(DATA_DIR / meeting_id / "topics.json")
    if not isinstance(data, dict) or not isinstance(data.get("segments"), list):
        return None
    return data


def save_topics(meeting_id: str, data: dict) -> None:
    _atomic_write_text(
        DATA_DIR / meeting_id / "topics.json",
        json.dumps(data, ensure_ascii=False, indent=2),
    )


def append_log_line(meeting_id: str, entry: dict) -> None:
    f = DATA_DIR / meeting_id / "log.jsonl"
    with f.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")


def read_log_lines(meeting_id: str) -> list:
    f = DATA_DIR / meeting_id / "log.jsonl"
    if not f.exists():
        return []
    out = []
    for line in f.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except Exception:
            pass
    return out


def load_templates() -> list:
    return _read_json(DATA_DIR / "templates.json") or []


def save_templates(templates: list) -> None:
    _atomic_write_text(
        DATA_DIR / "templates.json",
        json.dumps(templates, ensure_ascii=False, indent=2),
    )


def _normalize_tags(raw) -> list[str]:
    out: list[str] = []
    if not isinstance(raw, list):
        return out
    for item in raw:
        s = str(item or "").strip()[:20]
        if s and s not in out:
            out.append(s)
    return out


def load_tag_library() -> list[str]:
    """Load persistent tag library from data/tags.json.

    On first access when tags.json does not exist yet, seed it with existing
    meeting tags plus DEFAULT_TAGS so users immediately get selectable presets
    and keep any historical tags they already created.
    """
    with _tag_lib_lock:
        path = DATA_DIR / "tags.json"
        if path.exists():
            data = _read_json(path)
            if isinstance(data, list):
                return _normalize_tags(data)
        seed: list[str] = []
        for m in list_meetings():
            for t in (m.get("tags") or []):
                s = str(t or "").strip()[:20]
                if s and s not in seed:
                    seed.append(s)
        for t in DEFAULT_TAGS:
            if t not in seed:
                seed.append(t)
        try:
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            _atomic_write_text(path, json.dumps(seed, ensure_ascii=False, indent=2))
        except Exception:
            pass
        return seed


def save_tag_library(tags: list[str]) -> list[str]:
    cleaned = _normalize_tags(tags)
    with _tag_lib_lock:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        _atomic_write_text(
            DATA_DIR / "tags.json",
            json.dumps(cleaned, ensure_ascii=False, indent=2),
        )
    return cleaned


def add_tags_to_library(new_tags: list[str]) -> list[str]:
    additions = _normalize_tags(new_tags)
    if not additions:
        return load_tag_library()
    cur = load_tag_library()
    changed = False
    for t in additions:
        if t not in cur:
            cur.append(t)
            changed = True
    if changed:
        return save_tag_library(cur)
    return cur


def remove_tag_from_library(tag: str) -> list[str]:
    target = str(tag or "").strip()[:20]
    cur = load_tag_library()
    if not target or target not in cur:
        return cur
    updated = [t for t in cur if t != target]
    return save_tag_library(updated)


def tag_usage_counts() -> dict[str, int]:
    counts: dict[str, int] = {}
    for m in list_meetings():
        for t in (m.get("tags") or []):
            s = str(t or "").strip()[:20]
            if s:
                counts[s] = counts.get(s, 0) + 1
    return counts


def update_meta(meeting_id: str, **fields) -> None:
    with _meta_lock(meeting_id):
        mdir = DATA_DIR / meeting_id
        meta = _read_meta(mdir)
        if meta is None:
            return
        meta.update(fields)
        _write_meta(mdir, meta)


def merge_meta_dict(meeting_id: str, key: str, updates: dict) -> None:
    """Atomically merge keys into a dict field inside meta.json (e.g. timings)."""
    with _meta_lock(meeting_id):
        mdir = DATA_DIR / meeting_id
        meta = _read_meta(mdir)
        if meta is None:
            return
        cur = dict(meta.get(key) or {})
        cur.update(updates)
        meta[key] = cur
        _write_meta(mdir, meta)


def delete_meeting(meeting_id: str) -> None:
    if not is_valid_meeting_id(meeting_id):
        return
    mdir = DATA_DIR / meeting_id
    if mdir.exists():
        _rmtree_with_retry(mdir)


def trash_dir() -> Path:
    return DATA_DIR / "回收站"


# Trashed entries are meeting dirs, optionally suffixed ".N" on name collision.
_VALID_TRASH_NAME = re.compile(r"^\d{8}-\d{6}-[\w一-龥-]+(\.\d+)?$")


def list_trash() -> list[dict]:
    td = trash_dir()
    if not td.exists():
        return []
    items = []
    for d in td.iterdir():
        if not d.is_dir() or not _VALID_TRASH_NAME.match(d.name):
            continue
        meta = _read_meta(d) or {}
        items.append({
            "name": d.name,
            "id": meta.get("id", d.name),
            "title": meta.get("title", d.name),
            "created_at": meta.get("created_at", ""),
            "status": meta.get("status", ""),
        })
    items.sort(key=lambda m: m["created_at"], reverse=True)
    return items


def restore_from_trash(name: str) -> bool:
    """Move a trashed meeting back to the data dir.

    Collision-suffixed trash names ("<id>.1") restore to the original meeting
    id; returns False if the trash entry is missing or the id is taken.
    """
    if not _VALID_TRASH_NAME.match(name or ""):
        return False
    src = trash_dir() / name
    base = re.sub(r"\.\d+$", "", name)  # meeting ids never contain dots
    dst = DATA_DIR / base
    if not src.is_dir() or dst.exists():
        return False
    _rename_with_retry(src, dst)  # same filesystem: atomic, 9p-safe
    return True


def delete_from_trash(name: str) -> bool:
    if not _VALID_TRASH_NAME.match(name or ""):
        return False
    target = trash_dir() / name
    if not target.is_dir():
        return False
    _rmtree_with_retry(target)
    return True


def move_to_trash(meeting_id: str) -> Path | None:
    if not is_valid_meeting_id(meeting_id):
        return None
    mdir = DATA_DIR / meeting_id
    if not mdir.exists():
        return None
    td = trash_dir()
    td.mkdir(parents=True, exist_ok=True)
    target = td / meeting_id
    i = 1
    while target.exists():
        target = td / f"{meeting_id}.{i}"
        i += 1
    # rename within DATA_DIR (same filesystem): atomic, no copymode, 9p-safe
    _rename_with_retry(mdir, target)
    return target


def meeting_dir(meeting_id: str) -> Path:
    return DATA_DIR / meeting_id
