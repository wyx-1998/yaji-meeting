import asyncio
import errno
import json
import logging
import os
import platform
import re
import secrets
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
import uuid
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path

os.environ.setdefault("NUMBA_THREADING_LAYER", "workqueue")

import yaml

from fastapi import (
    BackgroundTasks, FastAPI, File, Form, HTTPException, UploadFile,
    WebSocket, WebSocketDisconnect,
)
from fastapi.responses import FileResponse, HTMLResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.responses import JSONResponse

from app import asr, audio, live_checkpoint, live_minutes, llm, storage, stream, tasks
from app.config import APIConfig, Config, LLMConfig, OllamaConfig, load_config
from app.dns_hosts import install_if_present as install_dns_hosts

log = logging.getLogger(__name__)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)

# Optional DNS override: read dns_hosts.txt if present (helps on machines
# where mDNSResponder can't resolve modelscope.cn but direct IP access works).
if install_dns_hosts():
    log.info("dns_hosts.txt loaded")

BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = BASE_DIR / "static"

_ENV_CONFIG = os.environ.get("YAJI_CONFIG", "").strip()
CONFIG_PATH = Path(_ENV_CONFIG).expanduser().resolve() if _ENV_CONFIG else Path("config.yaml")
_EXAMPLE_CONFIG_PATH = BASE_DIR / "config.yaml.example"
if CONFIG_PATH.exists():
    config: Config = load_config(str(CONFIG_PATH))
elif _EXAMPLE_CONFIG_PATH.exists():
    config = load_config(str(_EXAMPLE_CONFIG_PATH))
else:
    config = None
if config is not None:
    storage.set_data_dir(config.storage.data_dir)

# Capture the port/host actually bound by uvicorn at startup. config.server
# may be mutated later by /api/settings/server; this stays the source of truth
# for "what's running right now".
_RUNNING_PORT = config.server.port if config else 8000
_RUNNING_HOST = config.server.host if config else "0.0.0.0"

# Active pipeline statuses — idle watcher won't unload while any is in flight.
_BUSY_STATUSES = {"pending", "converting", "asr_running", "live_recording",
                  "llm_polishing", "llm_summarizing", "llm_topics"}


def _idle_unload_seconds() -> int:
    """Idle threshold before ASR model unload. 0 = disabled."""
    if config is None:
        return 30 * 60
    return max(int(getattr(config.asr, "idle_unload_minutes", 30)), 0) * 60


# How often the idle watcher wakes. Module constant (not a config knob) so the
# integration test can shorten it; 60s is the production cadence.
_WATCHER_TICK_S = 60


async def _idle_watcher():
    """Unload the FunASR model when idle, to free RAM while resident.

    Re-reads the threshold each tick so live config changes (via
    /api/settings/server) take effect without restart.
    """
    log.info("idle watcher started (tick=%ds, re-reads threshold each tick)", _WATCHER_TICK_S)
    while True:
        await asyncio.sleep(_WATCHER_TICK_S)
        threshold = _idle_unload_seconds()
        if threshold <= 0:
            continue
        _idle_check(threshold)


def _idle_check(threshold_s: int) -> bool:
    """One pass of the idle-unload decision. Returns True if unloaded."""
    if not asr.is_loaded() or asr.is_busy():
        return False
    if asr.is_stream_loaded() and asr.is_stream_busy():
        return False
    # Don't unload while a pipeline task is queued or running — the model
    # may be needed any moment.
    if any(st.get("status") in _BUSY_STATUSES for st in tasks._tasks.values()):
        return False
    idle = time.time() - max(asr.last_used_at(), asr.last_stream_used_at())
    if idle >= threshold_s:
        log.info("idle %.0fs ≥ %ds, unloading ASR model", idle, threshold_s)
        return asr.unload_model()
    return False


async def _auto_resume_interrupted_meetings() -> None:
    """Recover meetings left in mid-flight states (e.g. asr_running / llm_*)
    after a process restart, so they never stay permanently stuck."""
    try:
        await asyncio.sleep(2.5)
        if config is None or os.environ.get("PYTEST_CURRENT_TEST"):
            return
        for meta in storage.list_meetings():
            mid = meta.get("id")
            status = meta.get("status")
            if not mid or status not in {"pending", "converting", "asr_running", "llm_polishing", "llm_summarizing", "llm_topics"}:
                continue
            if any(st.get("meeting_id") == mid and st.get("status") in _BUSY_STATUSES for st in tasks._tasks.values()):
                continue
            live_wav_ready = (storage.meeting_dir(mid) / "audio_live.wav").exists()
            live_refinable = meta.get("live_refined") is False and live_wav_ready
            if status in {"pending", "converting", "asr_running"}:
                action = tasks.recover_live if live_refinable else tasks.run_pipeline
                state = tasks.register_task(mid)
                log.info("auto-resuming interrupted meeting %s (status=%s, action=%s)", mid, status, action.__name__)
                asyncio.create_task(action(mid, config, state["task_id"]))
            else:
                log.info("auto-resuming interrupted LLM stage for %s (status=%s)", mid, status)
                tid = tasks.register_task(mid)["task_id"]
                asyncio.create_task(tasks.resume_llm(mid, config, task_id=tid))
    except asyncio.CancelledError:
        return
    except Exception as e:
        log.warning("startup auto-resume failed: %s", e)


@asynccontextmanager
async def lifespan(app):
    if config is not None and getattr(config.server, "lan_token", False):
        tok = _lan_token()
        if tok:
            log.info("LAN 访问令牌已启用：局域网浏览器请带令牌访问，如 http://<本机IP>:%s/?token=%s",
                     _RUNNING_PORT, tok)
    await asyncio.to_thread(live_checkpoint.recover_interrupted)
    watcher = asyncio.create_task(_idle_watcher())
    resumer = asyncio.create_task(_auto_resume_interrupted_meetings())
    try:
        yield
    finally:
        watcher.cancel()
        resumer.cancel()
        for t in (watcher, resumer):
            try:
                await t
            except asyncio.CancelledError:
                pass


app = FastAPI(title="FunASR Meeting Transcription", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


# --- S2: 可选 LAN 访问令牌（防止局域网他人随意访问） ------------------------
def _is_loopback(host: str) -> bool:
    h = (host or "").lower()
    return h in ("127.0.0.1", "::1", "::ffff:127.0.0.1", "localhost") or h.startswith("127.")


def _lan_token() -> str | None:
    """Load (or lazily create) the LAN access token under the data dir."""
    try:
        f = storage.get_data_dir() / ".lan_token"
        if f.exists():
            t = f.read_text(encoding="utf-8").strip()
            if t:
                return t
        t = secrets.token_urlsafe(16)
        f.write_text(t, encoding="utf-8")
        return t
    except Exception as e:
        log.warning("lan token load failed: %s", e)
        return None


@app.middleware("http")
async def _lan_token_guard(request, call_next):
    """When server.lan_token is on, non-loopback /api/* and /ws/* require the
    token (X-Tingji-Token header or ?token=). Local (loopback) use is unaffected.
    Closes S2: anyone on the LAN could otherwise list dirs / migrate (rmtree)."""
    if getattr(config.server, "lan_token", False) if config else False:
        host = request.client.host if request.client else ""
        path = request.url.path
        if not _is_loopback(host) and (path.startswith("/api/") or path.startswith("/ws/")):
            tok = _lan_token()
            provided = request.headers.get("x-tingji-token") or request.query_params.get("token")
            if tok and provided != tok:
                return JSONResponse({"detail": "需要访问令牌（LAN 令牌）"}, status_code=401)
    return await call_next(request)


ALLOWED_AUDIO_EXTS = {"wav", "mp3", "m4a", "aac", "flac", "ogg", "opus", "webm"}

# docx export media type (P1.1: 整理版 / 纪要 → .docx)
_DOCX_MEDIA = ("application/vnd.openxmlformats-officedocument."
               "wordprocessingml.document")

# S3/P2: 上传体积上限 + 流式落盘。原来 await audio.read() 把整个文件读进内存再写盘，
# 几小时高码率录音（数百 MB~GB）会直接 OOM。这里分块流写临时文件，并在超 2GB 时友好报错。
MAX_UPLOAD_BYTES = 2 * 1024 * 1024 * 1024  # 2 GB
_UPLOAD_CHUNK = 1024 * 1024                 # 1 MB


class _UploadTooLarge(Exception):
    pass


async def _stream_upload_to_file(src: UploadFile, dst: Path) -> int:
    """Stream an UploadFile to disk in chunks. Returns total bytes written.
    Raises _UploadTooLarge if the running total exceeds MAX_UPLOAD_BYTES."""
    total = 0
    try:
        with dst.open("wb") as f:
            while True:
                chunk = await src.read(_UPLOAD_CHUNK)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_UPLOAD_BYTES:
                    raise _UploadTooLarge()
                f.write(chunk)
    except Exception:
        dst.unlink(missing_ok=True)
        raise
    return total


@app.get("/", response_class=HTMLResponse)
async def index():
    return HTMLResponse(
        (STATIC_DIR / "index.html").read_text(encoding="utf-8"),
        headers={"cache-control": "no-cache, no-store, must-revalidate"},
    )


@app.get("/m/{meeting_id}", response_class=HTMLResponse)
async def meeting_page(meeting_id: str):
    if storage.get_meeting(meeting_id) is None:
        raise HTTPException(404)
    return HTMLResponse(
        (STATIC_DIR / "meeting.html").read_text(encoding="utf-8"),
        headers={"cache-control": "no-cache, no-store, must-revalidate"},
    )


@app.post("/api/upload")
async def upload(
    background_tasks: BackgroundTasks,
    audio: UploadFile = File(...),
    title: str = Form(...),
):
    ext = (audio.filename or "").rsplit(".", 1)[-1].lower()
    if ext not in ALLOWED_AUDIO_EXTS:
        raise HTTPException(415, detail=f"不支持的音频格式：.{ext or '未知'}（仅支持 wav / mp3 / m4a / aac / flac / ogg / opus）")
    uploads_dir = storage.DATA_DIR / "uploads"
    uploads_dir.mkdir(parents=True, exist_ok=True)
    tmp_path = uploads_dir / f"upload_{time.time()}.{ext}"
    try:
        await _stream_upload_to_file(audio, tmp_path)
    except _UploadTooLarge:
        raise HTTPException(413, detail=f"文件过大（超过 {MAX_UPLOAD_BYTES // (1024**3)}GB 上限），请裁剪或压缩后再上传")
    meeting_id = storage.create_meeting(title=title, audio_path=str(tmp_path), ext=ext)
    tmp_path.unlink(missing_ok=True)
    state = tasks.register_task(meeting_id)
    background_tasks.add_task(tasks.run_pipeline, meeting_id, config, state["task_id"])
    return {"task_id": state["task_id"], "meeting_id": meeting_id}


@app.get("/api/tasks/{task_id}")
async def task_status(task_id: str):
    state = tasks.get_progress(task_id)
    if state is None:
        raise HTTPException(404)
    return state


def _meeting_status(meta: dict) -> dict:
    if meta.get("status") == "error":
        # 兼容安装升级前，完成精转但在生成终稿前被字符预算拦下的记录。
        if meta.get("live_refined") and not meta.get("failed_stage") and "终稿输入预算" in (meta.get("error") or ""):
            meta["failed_stage"] = "llm_summarizing"
        meta["summary_ready"] = storage.has_final_summary(meta)
    if meta.get("status") in ("llm_polishing", "llm_topics"):
        meta["summary_ready"] = storage.has_final_summary(meta)
    elif meta.get("status") == "done" and not meta.get("polish_progress"):
        retained = storage.legacy_retained_count(meta.get("id"))
        if retained:
            meta["polish_progress"] = {"retained": retained}
    return meta


@app.get("/api/meetings")
async def list_meetings():
    return [_meeting_status(meta) for meta in storage.list_meetings()]


@app.get("/api/info")
async def server_info():
    return _collect_server_info()


@app.get("/api/settings")
async def get_settings():
    return {
        "data_dir": str(storage.get_data_dir()),
        "trash_dir": str(storage.trash_dir()),
        "onboarded": bool(config.storage.onboarded) if config else False,
    }


@app.post("/api/settings")
async def set_settings(payload: dict):
    new_dir = (payload.get("data_dir") or "").strip()
    if not new_dir:
        raise HTTPException(400, "请选择数据目录")
    try:
        p = Path(new_dir).expanduser().resolve()
        p.mkdir(parents=True, exist_ok=True)
        (p / ".write_test").write_text("ok", encoding="utf-8")
        (p / ".write_test").unlink()
    except Exception as e:
        raise HTTPException(400, f"该目录不可写：{e}")
    previous = str(storage.get_data_dir())
    if config is not None:
        config.storage.onboarded = True
    _persist_storage(data_dir=str(p), onboarded=True)
    storage.set_data_dir(str(p))
    return {"data_dir": str(p), "previous_dir": previous}


@app.post("/api/settings/onboard")
async def mark_onboarded():
    """User accepted the current data dir ("就用这个") — stop showing the banner."""
    if config is None:
        raise HTTPException(500, "config not loaded")
    config.storage.onboarded = True
    _persist_storage(onboarded=True)
    return {"ok": True}


def _copytree_files_only(src: Path, dst: Path) -> None:
    """Copy src -> dst recursively using copyfile only (no metadata ops).

    shutil.copytree runs copystat on directories at the end, which fails with
    EPERM on drvfs/9p mounts (/mnt/x in WSL). This hand-rolled version only
    mkdir + copyfile, so it's safe across ext4 / 9p / NTFS.
    """
    dst.mkdir(parents=True, exist_ok=True)
    for item in src.iterdir():
        if item.is_dir():
            _copytree_files_only(item, dst / item.name)
        elif item.is_file():
            shutil.copyfile(str(item), str(dst / item.name))


@app.post("/api/settings/migrate")
async def migrate_data(payload: dict):
    from_dir = (payload.get("from_dir") or "").strip()
    if not from_dir:
        raise HTTPException(400, "请指定来源目录")
    src = Path(from_dir).expanduser().resolve()
    if not src.exists():
        raise HTTPException(400, f"来源目录不存在：{from_dir}")
    dst = storage.get_data_dir()
    moved, errors = [], []
    for item in src.iterdir():
        if not (item.is_dir() and (item / "meta.json").exists()):
            continue
        target = dst / item.name
        if target.exists():
            errors.append(f"{item.name}: target exists, skipped")
            continue
        try:
            _copytree_files_only(item, target)
            shutil.rmtree(str(item))
            moved.append(item.name)
        except Exception as e:
            errors.append(f"{item.name}: {e}")
    return {"moved": moved, "count": len(moved), "to_dir": str(dst), "errors": errors}


def _update_config_yaml(mutator):
    """§7: 四个 _persist_* 的公共骨架——读 config.yaml → mutator(raw) 原地改 → safe_dump 回写。
    减少重复与写穿风险；返回是否真的写了（config.yaml 不存在时跳过）。"""
    p = Path(CONFIG_PATH)
    if not p.exists():
        return
    raw = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    mutator(raw)
    storage._atomic_write_text(p, yaml.safe_dump(raw, allow_unicode=True, sort_keys=False))


def _persist_storage(data_dir: str | None = None, onboarded: bool | None = None) -> None:
    def m(raw):
        sec = raw.setdefault("storage", {})
        if data_dir is not None:
            sec["data_dir"] = data_dir
        if onboarded is not None:
            sec["onboarded"] = onboarded
    _update_config_yaml(m)


@app.get("/api/settings/llm")
async def get_llm_settings():
    if config is None:
        return {}
    return {
        "mode": config.llm.mode,
        "api": {"base_url": config.llm.api.base_url, "model": config.llm.api.model, "has_key": bool(config.llm.api.api_key)},
        "ollama": {"base_url": config.llm.ollama.base_url, "model": config.llm.ollama.model,
                   "think": config.llm.ollama.think},
    }


@app.post("/api/settings/llm")
async def set_llm_settings(payload: dict):
    if config is None:
        raise HTTPException(500, "config not loaded")
    mode = payload.get("mode", config.llm.mode)
    if mode not in ("api", "ollama"):
        raise HTTPException(400, "mode must be api or ollama")
    api = payload.get("api") or {}
    ollama = payload.get("ollama") or {}
    config.llm.mode = mode
    if api.get("base_url") is not None:
        config.llm.api.base_url = api["base_url"]
    if api.get("model"):
        config.llm.api.model = api["model"]
    if api.get("api_key"):
        config.llm.api.api_key = api["api_key"]
    if ollama.get("base_url") is not None:
        config.llm.ollama.base_url = ollama["base_url"]
    if ollama.get("model"):
        config.llm.ollama.model = ollama["model"]
    if ollama.get("think") is not None:
        config.llm.ollama.think = bool(ollama["think"])
    _persist_llm_config()
    return {"ok": True}


@app.post("/api/settings/llm/test")
async def test_llm_settings(payload: dict):
    cur = config.llm if config else None
    mode = payload.get("mode", cur.mode if cur else "ollama")
    if mode not in ("api", "ollama"):
        raise HTTPException(400, "mode must be api or ollama")
    api = payload.get("api") or {}
    ollama = payload.get("ollama") or {}
    cfg = LLMConfig(
        mode=mode,
        api=APIConfig(
            base_url=api.get("base_url") or (cur.api.base_url if cur else ""),
            api_key=api.get("api_key") or (cur.api.api_key if cur else ""),
            model=api.get("model") or (cur.api.model if cur else ""),
        ),
        ollama=OllamaConfig(
            base_url=ollama.get("base_url") or (cur.ollama.base_url if cur else ""),
            model=ollama.get("model") or (cur.ollama.model if cur else ""),
            api_key=(cur.ollama.api_key if cur else "ollama"),
            think=bool(ollama.get("think", cur.ollama.think if cur else False)),
        ),
        polish_chunk_minutes=cur.polish_chunk_minutes if cur else 6,
        temperature=cur.temperature if cur else 0.3,
        max_retries=cur.max_retries if cur else 2,
    )
    ok, reply = llm.test_connection(cfg)
    return {"ok": ok, "reply": reply if ok else None, "error": None if ok else reply}


@app.get("/api/settings/llm/models")
async def list_llm_models(base_url: str = "http://localhost:11434/v1"):
    tags_url = base_url.rstrip("/")
    if tags_url.endswith("/v1"):
        tags_url = tags_url[:-3]
    tags_url = tags_url + "/api/tags"
    try:
        req = urllib.request.Request(tags_url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        models = [m.get("name") for m in data.get("models", []) if m.get("name")]
        return {"models": models}
    except Exception as e:
        return {"models": [], "error": str(e)}


def _persist_llm_config() -> None:
    def m(raw):
        raw.setdefault("llm", {})
        raw["llm"]["mode"] = config.llm.mode
        raw["llm"]["api"] = {
            "base_url": config.llm.api.base_url,
            "api_key": config.llm.api.api_key,
            "model": config.llm.api.model,
        }
        raw["llm"]["ollama"] = {
            "base_url": config.llm.ollama.base_url,
            "model": config.llm.ollama.model,
            "api_key": config.llm.ollama.api_key,
            "think": config.llm.ollama.think,
        }
    _update_config_yaml(m)


@app.get("/api/browse")
async def browse_dir(path: str = ""):
    """List subdirectories of a server-side path (for the directory picker UI)."""
    base = Path(path).expanduser() if path else Path.home()
    try:
        base = base.resolve()
    except Exception:
        return {"path": path, "parent": None, "dirs": [], "exists": False, "writable": False, "error": "invalid path"}
    parent = str(base.parent) if str(base.parent) != str(base) else None
    dirs, error, exists = [], None, base.exists()
    if not exists:
        error = f"path not exist: {base}"
    else:
        try:
            for item in sorted(base.iterdir(), key=lambda x: x.name.lower()):
                if item.is_dir() and not item.name.startswith("."):
                    dirs.append({"name": item.name, "path": str(item)})
        except PermissionError:
            error = "permission denied"
        except Exception as e:
            error = str(e)
    writable = False
    if exists:
        try:
            probe = base / ".write_probe"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink()
            writable = True
        except Exception:
            pass
    return {"path": str(base), "parent": parent, "dirs": dirs, "exists": exists, "writable": writable, "error": error}


def _detect_platform() -> dict:
    sysname = platform.system()
    is_wsl = False
    if sysname == "Linux":
        try:
            if "microsoft" in Path("/proc/version").read_text().lower():
                is_wsl = True
        except Exception:
            pass
    if sysname == "Darwin":
        label = "macOS"
    elif sysname == "Windows":
        label = "Windows"
    elif is_wsl:
        label = "Windows (WSL)"
    else:
        label = "Linux"
    return {
        "system": sysname,
        "is_wsl": is_wsl,
        "home_dir": os.path.expanduser("~"),
        "platform_label": label,
    }


def _server_ssl_enabled() -> bool:
    if config is None:
        return False
    ssl = getattr(config.server, "ssl", None)
    return bool(getattr(ssl, "enabled", False)) if ssl else False


def _collect_server_info() -> dict:
    host = _RUNNING_HOST
    port = _RUNNING_PORT
    ips = _lan_ipv4s()
    scheme = "https" if _server_ssl_enabled() else "http"
    urls = []
    if host in ("0.0.0.0", "::", ""):
        for ip in ips:
            urls.append(f"{scheme}://{ip}:{port}")
        urls.append(f"{scheme}://127.0.0.1:{port}")
    else:
        urls.append(f"{scheme}://{host}:{port}")
    return {
        "hostname": socket.gethostname(),
        "port": port,
        "bind_host": host,
        "urls": urls,
        "lan_ips": ips,
        **_detect_platform(),
    }


def _lan_ipv4s() -> list[str]:
    """Return non-loopback IPv4 addresses reachable on the LAN."""
    seen: set[str] = set()
    out: list[str] = []
    try:
        hostname = socket.gethostname()
        for info in socket.getaddrinfo(hostname, None, socket.AF_INET):
            ip = info[4][0]
            if ip.startswith("127.") or ip in seen:
                continue
            seen.add(ip)
            out.append(ip)
    except Exception:
        pass
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(0.5)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        if not ip.startswith("127.") and ip not in seen:
            out.insert(0, ip)
            seen.add(ip)
    except Exception:
        pass
    return out


def _running_port() -> int:
    return _RUNNING_PORT


def _who_uses_port(port: int) -> str | None:
    try:
        if os.name == "nt":
            out = subprocess.run(
                ["netstat", "-ano", "-p", "TCP"],
                capture_output=True, text=True, timeout=3,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
            )
            suffix = f":{port}"
            matches = []
            for ln in out.stdout.splitlines():
                parts = ln.split()
                if len(parts) >= 5 and parts[1].endswith(suffix) and parts[3].upper() == "LISTENING":
                    matches.append(f"TCP {parts[1]} LISTENING PID={parts[4]}")
            return "\n".join(matches[:5]) if matches else None
        out = subprocess.run(
            ["lsof", "-iTCP:%d" % port, "-sTCP:LISTEN", "-n", "-P"],
            capture_output=True, text=True, timeout=3,
        )
        lines = [l for l in out.stdout.splitlines()[1:] if l.strip()]
        return "\n".join(lines[:5]) if lines else None
    except Exception:
        return None


@app.get("/api/asr/status")
async def asr_status():
    s = asr.status()
    last = s["last_used_at"]
    idle = (time.time() - last) if last else 0.0
    return {
        **s,
        "idle_seconds": round(idle, 0),
        "idle_unload_minutes": int(getattr(config.asr, "idle_unload_minutes", 30)) if config else 30,
    }


@app.post("/api/asr/unload")
async def asr_unload():
    if asr.is_busy():
        raise HTTPException(409, "识别进行中，无法卸载")
    if any(st.get("status") in _BUSY_STATUSES for st in tasks._tasks.values()):
        raise HTTPException(409, "有任务排队/进行中，无法卸载")
    freed = asr.unload_model()
    return {"unloaded": freed, "status": asr.status()}


@app.get("/api/settings/server")
async def get_server_settings():
    host = config.server.host if config else "0.0.0.0"
    port = config.server.port if config else 8000
    ssl_cfg = getattr(config.server, "ssl", None) if config else None
    ssl_out = {
        "enabled": bool(getattr(ssl_cfg, "enabled", False)),
        "cert": getattr(ssl_cfg, "cert", "certs/cert.pem"),
        "key": getattr(ssl_cfg, "key", "certs/key.pem"),
        "auto_generate": getattr(ssl_cfg, "auto_generate", True),
    } if ssl_cfg else {
        "enabled": False, "cert": "certs/cert.pem", "key": "certs/key.pem", "auto_generate": True,
    }
    return {
        "host": host, "port": port,
        "running_port": _running_port(),
        "idle_unload_minutes": int(getattr(config.asr, "idle_unload_minutes", 30)) if config else 30,
        "ssl": ssl_out,
        "restart_required": False,
    }


@app.post("/api/settings/server/check")
async def check_server_port(payload: dict):
    try:
        port = int(payload.get("port"))
    except (TypeError, ValueError):
        raise HTTPException(400, "端口需为整数")
    if not (1 <= port <= 65535):
        raise HTTPException(400, "端口须在 1-65535")
    # Same port as the running server = us holding it.
    if port == _running_port():
        return {"ok": True, "port": port, "self": True}
    # ponytail: always probe 0.0.0.0 — it's the strictest bind (covers every
    # interface), so "free on 0.0.0.0" means free anywhere the server might
    # listen. Also sidesteps a bogus host string (e.g. a stale "undefined")
    # being mistaken for an occupied port.
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("0.0.0.0", port))
        return {"ok": True, "port": port, "self": False}
    except OSError as e:
        if e.errno in (errno.EACCES, errno.EPERM):
            return {"ok": False, "port": port, "self": False, "permission": True}
        return {"ok": False, "port": port, "self": False, "who": _who_uses_port(port)}


@app.post("/api/settings/server")
async def set_server_settings(payload: dict):
    if config is None:
        raise HTTPException(500, "config not loaded")
    try:
        port = int(payload.get("port"))
    except (TypeError, ValueError):
        raise HTTPException(400, "端口需为整数")
    if not (1 <= port <= 65535):
        raise HTTPException(400, "端口须在 1-65535")
    host = (payload.get("host") or config.server.host).strip() or "0.0.0.0"
    idle_min = payload.get("idle_unload_minutes")
    config.server.host = host
    config.server.port = port
    if idle_min is not None:
        try:
            config.asr.idle_unload_minutes = max(int(idle_min), 0)
        except (TypeError, ValueError):
            pass
    ssl_changed = False
    ssl_payload = payload.get("ssl")
    if ssl_payload is not None:
        ssl_cfg = getattr(config.server, "ssl", None)
        if ssl_cfg is None:
            from app.config import SSLConfig
            config.server.ssl = SSLConfig()
            ssl_cfg = config.server.ssl
        new_enabled = ssl_payload.get("enabled")
        if new_enabled is not None:
            ssl_cfg.enabled = bool(new_enabled)
            ssl_changed = True
        if ssl_payload.get("cert") is not None:
            ssl_cfg.cert = str(ssl_payload["cert"])
            ssl_changed = True
        if ssl_payload.get("key") is not None:
            ssl_cfg.key = str(ssl_payload["key"])
            ssl_changed = True
        if ssl_payload.get("auto_generate") is not None:
            ssl_cfg.auto_generate = bool(ssl_payload["auto_generate"])
            ssl_changed = True
    _persist_server_config(
        host, port, config.asr.idle_unload_minutes,
        ssl=getattr(config.server, "ssl", None),
    )
    restart_required = (port != _running_port()) or ssl_changed
    return {
        "ok": True, "host": host, "port": port,
        "running_port": _running_port(),
        "restart_required": restart_required,
    }


def _mcp_python_path(project_dir: Path) -> str:
    for cand in (
        project_dir / ".venv" / "bin" / "python",
        project_dir / ".venv" / "Scripts" / "python.exe",
        project_dir / "python" / "python.exe",
    ):
        if cand.exists():
            return str(cand)
    return sys.executable


def _persist_mcp_config(expose_notes: bool, allow_write: bool) -> None:
    def m(raw):
        sec = raw.setdefault("mcp", {})
        sec["expose_notes"] = bool(expose_notes)
        sec["allow_write"] = bool(allow_write)
    _update_config_yaml(m)


@app.get("/api/settings/mcp")
async def get_mcp_settings():
    from app.config import MCPConfig
    from app.mcp_server import TOOL_DEFINITIONS

    mcp_cfg = getattr(config, "mcp", None) if config else None
    if mcp_cfg is None:
        mcp_cfg = MCPConfig()
    project_dir = Path(__file__).resolve().parent.parent
    cpath = Path(CONFIG_PATH).resolve()
    py_path = _mcp_python_path(project_dir)
    entry = {
        "command": py_path,
        "args": ["-m", "app.mcp_server"],
        "cwd": str(project_dir),
        "env": {"YAJI_CONFIG": str(cpath)},
    }
    json_snippet = json.dumps({"mcpServers": {"yaji-meeting": entry}}, ensure_ascii=False, indent=2)

    def _toml_esc(s: str) -> str:
        return s.replace("\\", "\\\\").replace('"', '\\"')

    toml_snippet = (
        "[mcp_servers.yaji-meeting]\n"
        f'command = "{_toml_esc(py_path)}"\n'
        'args = ["-m", "app.mcp_server"]\n'
        f'cwd = "{_toml_esc(str(project_dir))}"\n'
        "\n[mcp_servers.yaji-meeting.env]\n"
        f'YAJI_CONFIG = "{_toml_esc(str(cpath))}"'
    )
    tools = [
        {
            "name": t["name"],
            "mode": "read" if (t.get("annotations") or {}).get("readOnlyHint") else "write",
            "description": t["description"],
        }
        for t in TOOL_DEFINITIONS
    ]
    return {
        "expose_notes": bool(mcp_cfg.expose_notes),
        "allow_write": bool(mcp_cfg.allow_write),
        "python_path": py_path,
        "project_dir": str(project_dir),
        "config_path": str(cpath),
        "data_dir": str(storage.get_data_dir()),
        "json_snippet": json_snippet,
        "toml_snippet": toml_snippet,
        "tools": tools,
    }


@app.post("/api/settings/mcp")
async def set_mcp_settings(payload: dict):
    from app.config import MCPConfig

    if config is None:
        raise HTTPException(500, "config not loaded")
    if getattr(config, "mcp", None) is None:
        config.mcp = MCPConfig()
    if "expose_notes" in payload:
        config.mcp.expose_notes = bool(payload["expose_notes"])
    if "allow_write" in payload:
        config.mcp.allow_write = bool(payload["allow_write"])
    _persist_mcp_config(config.mcp.expose_notes, config.mcp.allow_write)
    return {
        "ok": True,
        "expose_notes": config.mcp.expose_notes,
        "allow_write": config.mcp.allow_write,
    }


def _persist_server_config(host: str, port: int, idle_min: int, ssl=None) -> None:
    def m(raw):
        raw.setdefault("server", {})["host"] = host
        raw["server"]["port"] = port
        raw.setdefault("asr", {})["idle_unload_minutes"] = idle_min
        if ssl is not None:
            raw["server"]["ssl"] = {
                "enabled": bool(ssl.enabled),
                "cert": str(ssl.cert),
                "key": str(ssl.key),
                "auto_generate": bool(ssl.auto_generate),
            }
    _update_config_yaml(m)


@app.get("/api/meetings/{meeting_id}")
async def get_meeting(meeting_id: str, meta_only: bool = False):
    # 详情页轮询时只读进度，长会议无需每隔几秒重传整篇逐字稿。
    if meta_only:
        meta = storage.get_meeting_meta(meeting_id)
        if not meta:
            raise HTTPException(404)
        return {"meta": _meeting_status(meta)}
    data = storage.get_meeting(meeting_id)
    if data is None:
        raise HTTPException(404)
    _meeting_status(data["meta"])
    return data


@app.get("/api/meetings/{meeting_id}/audio")
async def get_audio(meeting_id: str):
    data = storage.get_meeting(meeting_id)
    if data is None:
        raise HTTPException(404)
    audio_file = (data.get("meta") or {}).get("audio_file")
    if not audio_file:
        raise HTTPException(404)
    audio_path = storage.meeting_dir(meeting_id) / audio_file
    if not audio_path.exists():
        raise HTTPException(404)
    return FileResponse(audio_path)


@app.get("/api/meetings/{meeting_id}/logs")
async def meeting_logs(meeting_id: str):
    if storage.get_meeting(meeting_id) is None:
        raise HTTPException(404)
    return tasks.get_logs(meeting_id)


@app.get("/api/meetings/{meeting_id}/export")
async def export(
    meeting_id: str,
    format: str = "md",
    speakers: bool = True,
    timestamps: bool = True,
    notes: bool = True,
):
    """Export a meeting. Formats: md/txt/srt (原文系) + docx (整理版) +
    minutes / minutes_docx (纪要). txt/srt 支持 speakers=/timestamps= 关闭说话人/时间戳；
    minutes 系支持 notes=false 去掉「个人笔记」一节。"""
    data = storage.get_meeting(meeting_id)
    if data is None:
        raise HTTPException(404)
    mdir = storage.meeting_dir(meeting_id)
    names = (data.get("meta") or {}).get("speaker_names") or {}
    title = (data.get("meta") or {}).get("title") or "会议"

    if format == "md":
        processed_path = mdir / "processed.md"
        if not processed_path.exists():
            raise HTTPException(400, "会议尚未整理，无 md 可导出（请先用 txt/srt 或完成整理）")
        text = _apply_speaker_names_to_md(processed_path.read_text(encoding="utf-8"), names)
        path = mdir / "export.md"
        path.write_text(text, encoding="utf-8", newline="\n")
        return FileResponse(path, media_type="text/markdown", filename=path.name)

    if format == "txt":
        text = _to_plain_text(data["raw"], names, include_speakers=speakers,
                              include_timestamps=timestamps)
        path = mdir / "export.txt"
        path.write_text(text, encoding="utf-8", newline="\n")
        return FileResponse(path, media_type="text/plain", filename=path.name)

    if format == "srt":
        text = _to_srt(data["raw"], names, include_speakers=speakers)
        path = mdir / "export.srt"
        path.write_text(text, encoding="utf-8", newline="\n")
        return FileResponse(path, media_type="application/x-subrip", filename=path.name)

    if format == "docx":
        processed_path = mdir / "processed.md"
        if not processed_path.exists():
            raise HTTPException(400, "会议尚未整理，无 docx 可导出（请先完成整理）")
        md_text = _apply_speaker_names_to_md(processed_path.read_text(encoding="utf-8"), names)
        blob = _md_to_docx_bytes(md_text, title)
        return Response(blob, media_type=_DOCX_MEDIA,
                        headers={"Content-Disposition": f'attachment; filename="export.docx"'})

    if format in ("minutes", "minutes_docx"):
        md_text = _minutes_md(data, names, include_notes=notes)
        if not md_text.strip("#").strip():
            raise HTTPException(400, "会议尚无纪要，请先「开始整理」生成总结")
        if format == "minutes":
            path = mdir / "export-minutes.md"
            path.write_text(md_text, encoding="utf-8", newline="\n")
            return FileResponse(path, media_type="text/markdown", filename=path.name)
        blob = _md_to_docx_bytes(md_text, f"{title} · 纪要")
        return Response(blob, media_type=_DOCX_MEDIA,
                        headers={"Content-Disposition": f'attachment; filename="export-minutes.docx"'})

    raise HTTPException(400, "format must be md/txt/srt/docx/minutes/minutes_docx")


@app.post("/api/meetings/{meeting_id}/retry-llm")
async def retry_llm(meeting_id: str, background_tasks: BackgroundTasks):
    meta = storage.get_meeting_meta(meeting_id)
    if not meta:
        raise HTTPException(404)
    if meta["status"] == "live_recording":
        raise HTTPException(409, "请先结束录制")
    if meta.get("live_text_missing"):
        raise HTTPException(409, "暂无可用字幕，请先重试二次识别")
    return _start_retry_llm(background_tasks, meeting_id)


def _start_retry_llm(background_tasks: BackgroundTasks, meeting_id: str, *, resume_stage: str | None = None) -> dict:
    """Register a task and run the LLM pipeline in the background.

    Running it inside the request handler meant a client disconnect cancelled
    the whole multi-minute polish+summarize and left meta stuck in
    llm_polishing/llm_summarizing.
    """
    active = tasks.get_active_task(
        meeting_id, {"llm_polishing", "llm_summarizing", "llm_topics"}
    )
    if active is not None:
        return {"task_id": active["task_id"], "reused": True}
    tid = tasks.register_task(meeting_id)["task_id"]
    tasks.update(tid, status=resume_stage or "llm_summarizing", step="恢复任务" if resume_stage else "准备生成纪要")
    background_tasks.add_task(tasks.resume_llm if resume_stage else tasks.retry_llm, meeting_id, config, tid)
    return {"task_id": tid}


@app.post("/api/meetings/{meeting_id}/resume")
async def resume_meeting(meeting_id: str, background_tasks: BackgroundTasks):
    """Resume a stuck meeting task. Called by the hourly cron watcher."""
    data = storage.get_meeting(meeting_id)
    if data is None:
        raise HTTPException(404)
    meta = data.get("meta") or {}
    status = meta.get("status")

    # Already running in memory?
    if any(st.get("meeting_id") == meeting_id and st.get("status") in _BUSY_STATUSES for st in tasks._tasks.values()):
        return {"ok": False, "reason": "already_running", "status": status}

    live_wav_ready = (storage.meeting_dir(meeting_id) / "audio_live.wav").exists()
    live_refinable = meta.get("live_refined") is False and live_wav_ready

    if status == "done" and meta.get("polish_retry"):
        if meta.get("summary_stale"):
            raise HTTPException(409, "原文已修改，请重新整理")
        task = _start_retry_llm(background_tasks, meeting_id, resume_stage="llm_polishing")
        return {"ok": True, "action": "retry_llm", "status": "llm_polishing", **task}

    if status == "error" and (storage.meeting_dir(meeting_id) / live_checkpoint.PCM).exists():
        try:
            if not await asyncio.to_thread(live_checkpoint.recover, meeting_id, retry=True):
                raise HTTPException(409, "没有可恢复的音频")
        except HTTPException:
            raise
        except Exception:
            log.exception("恢复录音失败")
            raise HTTPException(409, "恢复暂存录音失败，请检查磁盘空间")
        live_refinable = True
        status = "asr_running"

    if status in {"pending", "converting", "asr_running"}:
        action = tasks.recover_live if live_refinable else tasks.run_pipeline
        state = tasks.register_task(meeting_id)
        background_tasks.add_task(action, meeting_id, config, state["task_id"])
        return {"ok": True, "action": "recover_live" if live_refinable else "run_pipeline",
                "task_id": state["task_id"], "status": status}

    if status in {"llm_polishing", "llm_summarizing", "llm_topics"}:
        task = _start_retry_llm(background_tasks, meeting_id, resume_stage=status)
        return {"ok": True, "action": "retry_llm", "status": status, **task}

    if status == "error":
        stage = meta.get("failed_stage")
        if stage in {"llm_summarizing", "llm_polishing", "llm_topics"} and (data.get("raw") or {}).get("sentences"):
            task = _start_retry_llm(background_tasks, meeting_id, resume_stage=stage)
            return {"ok": True, "action": "retry_llm", "status": stage, **task}
        if live_refinable:
            state = tasks.register_task(meeting_id)
            background_tasks.add_task(tasks.recover_live, meeting_id, config, state["task_id"])
            return {"ok": True, "action": "recover_live", "task_id": state["task_id"], "status": status}
        err = (meta.get("error") or "").lower()
        # ASR-stage errors can be retried by re-running the pipeline.
        if any(k in err for k in ("convert", "asr", "识别", "音频")):
            state = tasks.register_task(meeting_id)
            background_tasks.add_task(tasks.run_pipeline, meeting_id, config, state["task_id"])
            return {"ok": True, "action": "run_pipeline", "task_id": state["task_id"], "status": status}
        # Otherwise retry LLM.
        task = _start_retry_llm(background_tasks, meeting_id)
        return {"ok": True, "action": "retry_llm", "status": status, **task}

    if status == "live_recording":
        if live_wav_ready:
            # The disconnect handler already persisted the wav and then the
            # service died (or the refinement wedged): recover from disk
            # instead of reporting the recording as lost.
            if not meta.get("audio_file"):
                storage.update_meta(meeting_id, audio_file="audio_live.wav",
                                    audio_wav="audio_live.wav")
            state = tasks.register_task(meeting_id)
            background_tasks.add_task(tasks.recover_live, meeting_id, config, state["task_id"])
            return {"ok": True, "action": "recover_live", "task_id": state["task_id"], "status": status}
        # Service restarted mid-recording: the PCM buffer lived only in memory
        # and is unrecoverable. Mark the meeting failed instead of leaving it
        # stuck in live_recording forever.
        storage.update_meta(meeting_id, status="error",
                            error="实时录音因服务重启中断，录音未能保存")
        return {"ok": True, "action": "mark_error", "status": "error"}

    if status in {"asr_done", "done"} and (live_refinable or (live_wav_ready and meta.get("refinement_warning"))):
        # Refinement failed or was interrupted while the fallback transcript
        # was already saved — offer a clean re-run of the offline pass.
        state = tasks.register_task(meeting_id)
        background_tasks.add_task(tasks.recover_live, meeting_id, config, state["task_id"])
        return {"ok": True, "action": "recover_live", "task_id": state["task_id"], "status": status}

    return {"ok": False, "reason": "no_action", "status": status}


@app.post("/api/meetings/{meeting_id}/dismiss-polish-warning")
async def dismiss_polish_warning(meeting_id: str):
    """Dismiss the fake-polish banner. Persisted on meta so it stays hidden
    across reloads; a new flagged polish run resets the flag and re-shows."""
    if storage.get_meeting(meeting_id) is None:
        raise HTTPException(404)
    storage.update_meta(meeting_id, polish_warning_dismissed=True)
    return {"ok": True}


@app.put("/api/meetings/{meeting_id}/speakers")
async def rename_speakers(meeting_id: str, payload: dict):
    if storage.get_meeting(meeting_id) is None:
        raise HTTPException(404)
    names = payload.get("names", {})
    if not isinstance(names, dict):
        raise HTTPException(400, "说话人名格式错误")
    if any(not isinstance(value, str) for value in names.values()):
        raise HTTPException(400, "说话人姓名应为文本")
    meta = storage.get_meeting_meta(meeting_id)
    if names != (meta.get("speaker_names") or {}):
        storage.update_meta(meeting_id, speaker_names=names, summary_stale=storage.has_final_summary(meta))
    return {"ok": True, "speaker_names": names}


@app.post("/api/meetings/{meeting_id}/speakers/remap")
async def remap_speakers(meeting_id: str, payload: dict):
    """P0.3 说话人合并/拆分（纯 meta 重映射，不动音频、不重跑 ASR）。
    payload:
      map: {old_spk_str: new_spk_str}      — 把某说话人 id 整体合并到另一个（合并）
      sentences: {idx_str: spk_str}        — 改单句的说话人（拆分/重分配）
    两者可同时给。应用后把 spk id 重排成连续 0..k-1，并同步 speaker_names、
    processed.md 里的「说话人 N」引用与 meta.spk_count。"""
    data = storage.get_meeting(meeting_id)
    if data is None:
        raise HTTPException(404)
    return _apply_speaker_changes(meeting_id, data, payload)


def _apply_speaker_changes(meeting_id, data, payload):
    """在同一份已校验的原文上改归属和文字，避免第二次按旧序号写入。"""
    raw = data.get("raw")
    if not raw or not raw.get("sentences"):
        raise HTTPException(400, "尚无识别结果，无法调整说话人")
    sentences = raw["sentences"]
    spk_map = payload.get("map") or {}
    sent_overrides = payload.get("sentences") or {}
    if not isinstance(spk_map, dict) or not isinstance(sent_overrides, dict):
        raise HTTPException(400, "map / sentences 需为对象")

    def _to_int(v):
        try:
            return int(v)
        except (TypeError, ValueError):
            raise HTTPException(400, "说话人编号需为整数")

    # 1. 单句覆盖（拆分 / 重分配）
    original = [s["spk"] for s in sentences]
    orig_distinct = sorted(set(original))
    for k, v in sent_overrides.items():
        idx = _to_int(k)
        if idx < 0 or idx >= len(sentences):
            raise HTTPException(400, "句子序号超出范围")
        sentences[idx]["spk"] = max(_to_int(v), 0)
    # 2. id 级整体重映射（合并）
    mp = {_to_int(a): _to_int(b) for a, b in spk_map.items()} if spk_map else {}
    if mp:
        for s in sentences:
            if s["spk"] in mp:
                s["spk"] = mp[s["spk"]]
    # 3. 重排成连续 0..k-1（保证前端 speakers bar 的 0..count-1 假设成立）
    distinct = sorted({s["spk"] for s in sentences})
    norm = {old: i for i, old in enumerate(distinct)}
    for i, s in enumerate(sentences):
        if original[i] != s["spk"] or str(i) in sent_overrides or original[i] in mp:
            s["speaker_manual"] = True
            s["revision"] = s.get("revision", 0) + 1
        s["spk"] = norm[s["spk"]]
        s.pop("spk_label", None)
    # original id → 最终归一化 id（经合并链 + 重排），用于 processed.md 引用更新
    def _final_id(o):
        cur, seen = o, set()
        while cur in mp and cur not in seen:
            seen.add(cur)
            cur = mp[cur]
        return norm.get(cur, cur)
    full_map = {o: _final_id(o) for o in orig_distinct}
    # 4. speaker_names 跟着重排
    old_names = (data.get("meta") or {}).get("speaker_names") or {}
    new_names = {}
    for old in orig_distinct:
        nm = old_names.get(str(old)) or old_names.get(old)
        new = full_map[old]
        if nm and str(new) not in new_names:
            new_names[str(new)] = nm
    # 5. processed.md 里的「说话人 N」引用一并更新（用 original→final 全量映射）
    processed = data.get("processed") or ""
    if processed:
        processed = re.sub(
            r"说话人\s*(\d+)",
            lambda m: "说话人 " + str(full_map.get(int(m.group(1)), int(m.group(1)))),
            processed,
        )
    raw["spk_count"] = len(distinct)
    storage.save_raw(meeting_id, raw)
    if processed:
        storage.save_processed(meeting_id, processed)
    storage.update_meta(meeting_id, spk_count=len(distinct), speaker_names=new_names,
                        summary_stale=storage.has_final_summary(data["meta"]))
    return {"ok": True, "spk_count": len(distinct), "speaker_names": new_names}


@app.put("/api/meetings/{meeting_id}/title")
async def rename_meeting(meeting_id: str, payload: dict):
    if storage.get_meeting(meeting_id) is None:
        raise HTTPException(404)
    title = (payload.get("title") or "").strip()
    if not title:
        raise HTTPException(400, "标题不能为空")
    if len(title) > 120:
        raise HTTPException(400, "标题过长（最多 120 字）")
    storage.update_meta(meeting_id, title=title)
    return {"ok": True, "title": title}


@app.get("/api/tags")
async def get_tag_library():
    return {
        "tags": storage.load_tag_library(),
        "counts": storage.tag_usage_counts(),
    }


@app.post("/api/tags")
async def create_library_tag(payload: dict):
    tag = str((payload or {}).get("tag") or "").strip()[:20]
    if not tag:
        raise HTTPException(400, "标签不能为空")
    tags = storage.add_tags_to_library([tag])
    return {"ok": True, "tag": tag, "tags": tags, "counts": storage.tag_usage_counts()}


@app.delete("/api/tags")
async def delete_library_tag(name: str = ""):
    tag = str(name or "").strip()[:20]
    if not tag:
        raise HTTPException(400, "标签不能为空")
    tags = storage.remove_tag_from_library(tag)
    return {"ok": True, "removed": tag, "tags": tags, "counts": storage.tag_usage_counts()}


@app.put("/api/meetings/{meeting_id}/tags")
async def set_tags(meeting_id: str, payload: dict):
    if storage.get_meeting(meeting_id) is None:
        raise HTTPException(404)
    raw = payload.get("tags")
    if not isinstance(raw, list):
        raise HTTPException(400, "tags 格式错误")
    tags = []
    for t in raw:
        t = str(t).strip()[:20]
        if t and t not in tags:
            tags.append(t)
    storage.update_meta(meeting_id, tags=tags)
    if tags:
        storage.add_tags_to_library(tags)
    return {"ok": True, "tags": tags}


@app.put("/api/meetings/{meeting_id}/context")
async def set_meeting_context(meeting_id: str, payload: dict):
    if storage.get_meeting(meeting_id) is None:
        raise HTTPException(404)
    fields = {}
    if "meeting_context" in payload:
        ctx = payload["meeting_context"]
        if not isinstance(ctx, str):
            raise HTTPException(400, "背景说明需为文本")
        fields["meeting_context"] = ctx
    if "template" in payload:
        tpl = payload["template"]
        if not isinstance(tpl, str):
            raise HTTPException(400, "模板格式错误")
        fields["template"] = tpl
    if fields:
        meta = storage.get_meeting_meta(meeting_id)
        if any(meta.get(k, "") != v for k, v in fields.items()):
            storage.update_meta(meeting_id, summary_stale=storage.has_final_summary(meta), **fields)
    return {"ok": True, **fields}


@app.put("/api/meetings/{meeting_id}/sentence")
async def edit_sentence(meeting_id: str, payload: dict):
    if storage.get_meeting(meeting_id) is None:
        raise HTTPException(404)
    idx = payload.get("index")
    try:
        idx = int(idx)
    except (TypeError, ValueError):
        raise HTTPException(400, "句子序号格式错误")
    text = payload.get("text")
    if not isinstance(text, str) or not text.strip():
        raise HTTPException(400, "句子内容不能为空")
    text = text.strip()
    data = storage.get_meeting(meeting_id)
    if data is None or data.get("raw") is None:
        raise HTTPException(404, "尚无识别结果，无法编辑")
    sentences = data["raw"].get("sentences") or []
    if idx < 0 or idx >= len(sentences):
        raise HTTPException(400, "句子序号超出范围")
    row = sentences[idx]
    if (("utterance_id" in payload and payload["utterance_id"] != row.get("utterance_id"))
            or ("revision" in payload and payload["revision"] != row.get("revision", 0))
            or ("previous" in payload and payload["previous"] != row["text"])):
        raise HTTPException(409, "这句原话已变化，请刷新后重新核对")
    term = payload.get("hotword")
    if term is not None:
        if (not isinstance(term, str) or term not in text or not 2 <= len(term) <= 24
                or not re.fullmatch(r"[\w+ .-]+", term)
                or not re.search(r"[A-Za-z\u4e00-\u9fff]", term)
                or re.fullmatch(r"[\d一二两三四五六七八九十百千万亿零点.]+(?:元|个|家|天|日|号|年|月)?", term)):
            raise HTTPException(400, "请从更正后的原话中选取 2 至 24 字的人名或术语，金额和整句不加入词库")
    changed = text != row["text"] or bool(row.get("review"))
    if changed:
        history = row.setdefault("corrections", [])
        history.append({"text": row["text"], "revision": row.get("revision", 0),
                        "review": row.pop("review", None)})
        row.setdefault("utterance_id", "E" + uuid.uuid4().hex[:12])
        row.update(text=text, manual=True, revision=row.get("revision", 0)+1)
        data["raw"]["text"] = "".join(s["text"] for s in sentences)
    if "speaker" in payload:
        new_spk = payload["speaker"]
        if new_spk == "new":
            new_spk = max(s.get("spk", 0) for s in sentences)+1
        if type(new_spk) is not int or new_spk < 0:
            raise HTTPException(400, "说话人编号格式错误")
        _apply_speaker_changes(meeting_id, data, {"sentences": {str(idx): new_spk}})
    elif changed:
        storage.save_raw(meeting_id, data["raw"])
        storage.update_meta(meeting_id, summary_stale=storage.has_final_summary(data["meta"]))
    saved = False
    if term:
        try:
            words = (await get_hotwords())["hotwords"]
            if term not in words:
                storage._atomic_write_text(_hotwords_path(), "\n".join(words + [term]))
            saved = True
        except OSError:
            log.warning("词库保存失败，原话已保留")
    return {"ok": True, "index": idx, "text": text, "sentence": row, "word_saved": saved,
            "summary_stale": bool(storage.get_meeting_meta(meeting_id).get("summary_stale"))}


def _hotwords_path() -> Path:
    return storage.get_data_dir() / "hotwords.txt"


@app.get("/api/settings/hotwords")
async def get_hotwords():
    p = _hotwords_path()
    if not p.exists():
        return {"hotwords": []}
    words = [w.strip() for w in p.read_text(encoding="utf-8").splitlines() if w.strip()]
    return {"hotwords": words}


@app.post("/api/settings/hotwords")
async def set_hotwords(payload: dict):
    words = payload.get("hotwords") or []
    if not isinstance(words, list):
        raise HTTPException(400, "热词格式错误")
    non_empty = [str(w).strip() for w in words if str(w).strip()]
    seen, cleaned = set(), []
    for w in non_empty:
        if w not in seen:
            seen.add(w)
            cleaned.append(w)
    p = _hotwords_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    storage._atomic_write_text(p, "\n".join(cleaned))
    return {"ok": True, "count": len(cleaned), "duplicates": len(non_empty) - len(cleaned)}


@app.get("/api/settings/templates")
async def get_templates():
    items = storage.load_templates()
    if not items:
        items = [dict(t) for t in llm.DEFAULT_TEMPLATES]
        storage.save_templates(items)
    return {"templates": items}


@app.put("/api/settings/templates")
async def set_templates(payload: dict):
    items = payload.get("templates") or []
    if not isinstance(items, list):
        raise HTTPException(400, "模板格式错误")
    fields = ("background", "terms", "direction", "content", "framework")
    cleaned = []
    for it in items:
        if not isinstance(it, dict):
            continue
        name = str(it.get("name", "")).strip()
        if not name:
            continue
        tid = str(it.get("id", "")).strip()
        if not tid:
            tid = "c-" + (re.sub(r"[^\w一-龥]+", "-", name).strip("-").lower() or "t")
        row = {"id": tid, "name": name}
        for f in fields:
            row[f] = str(it.get(f, "")).strip()
        cleaned.append(row)
    storage.save_templates(cleaned)
    return {"ok": True, "templates": cleaned}


@app.delete("/api/meetings/{meeting_id}")
async def delete_meeting(meeting_id: str, keep: bool = False):
    if storage.get_meeting(meeting_id) is None:
        raise HTTPException(404)
    sess = _live_sessions.get(meeting_id)
    if sess is not None:
        if sess.get("grace_task") is None or sess.get("closed"):
            raise HTTPException(409, "该会议正在实时记录中，请先结束记录再删除")
        # 宽限期暂存态允许用户主动删除：先取消宽限收尾并关闭引擎
        gt = sess.get("grace_task")
        if gt is not None:
            gt.cancel()
        sess["closed"] = True
        _live_sessions.pop(meeting_id, None)
        try:
            await sess["engine"].close()
        except Exception:
            pass
    if keep:
        moved = storage.move_to_trash(meeting_id)
        return {"ok": True, "trashed": True, "trash_path": str(moved)}
    storage.delete_meeting(meeting_id)
    return {"ok": True, "trashed": False}


# --- Trash (回收站) management ---------------------------------------------

@app.get("/api/trash")
async def list_trash():
    return {"items": storage.list_trash(), "trash_dir": str(storage.trash_dir())}


@app.post("/api/trash/{name}/restore")
async def restore_trash(name: str):
    if not storage.restore_from_trash(name):
        raise HTTPException(400, "恢复失败：回收站中不存在该会议，或数据目录已有同名会议")
    return {"ok": True, "name": name}


@app.delete("/api/trash/{name}")
async def delete_trash(name: str):
    if not storage.delete_from_trash(name):
        raise HTTPException(404, "回收站中不存在该会议")
    return {"ok": True, "name": name}


# --- Manual editing of polished text / summary ------------------------------

@app.put("/api/meetings/{meeting_id}/processed")
async def edit_processed(meeting_id: str, payload: dict):
    if storage.get_meeting(meeting_id) is None:
        raise HTTPException(404)
    text = payload.get("text")
    if not isinstance(text, str) or not text.strip():
        raise HTTPException(400, "整理版内容不能为空")
    with storage._meta_lock(meeting_id):
        storage.save_processed(meeting_id, text)
        storage.update_meta(meeting_id, polish_retry=None)
    return {"ok": True}


_SUMMARY_KEYS = ("summary", "decisions", "action_items", "open_questions")


@app.put("/api/meetings/{meeting_id}/summary")
async def edit_summary(meeting_id: str, payload: dict):
    if storage.get_meeting(meeting_id) is None:
        raise HTTPException(404)
    sj = payload.get("summary_json")
    if isinstance(sj, dict):
        # 与 LLM 输出同一条规范化路径：字符串条目与 {text, ts} 对象都合法
        cleaned = llm.clean_summary_json(sj)
        if not llm.has_summary_content(cleaned):
            raise HTTPException(400, "总结内容不能为空")
        storage.publish_summary(meeting_id, llm.summary_to_md(cleaned), cleaned)
        storage.update_meta(meeting_id, minutes_review_count=sum(
            x["text"].startswith("待核对") for x in cleaned.get("open_questions", [])))
        return {"ok": True, "structured": True}
    text = payload.get("text")
    if not isinstance(text, str) or not text.strip():
        raise HTTPException(400, "总结内容不能为空")
    storage.publish_summary(meeting_id, text, None)
    storage.update_meta(meeting_id, minutes_review_count=0)
    return {"ok": True, "structured": False}


# --- v0.7 个人笔记层（3.2）: 独立存储，重新整理不覆盖 -------------------------

def _validate_note_payload(payload: dict, data: dict) -> tuple[str, dict | None]:
    text = (payload.get("text") or "").strip()
    if not text:
        raise HTTPException(400, "笔记内容不能为空")
    if len(text) > 2000:
        raise HTTPException(400, "笔记内容过长（最多 2000 字）")
    anchor = payload.get("anchor")
    if anchor is not None:
        if not isinstance(anchor, dict) or anchor.get("type") != "sentence":
            raise HTTPException(400, "anchor 需为 {type: 'sentence', idx: 整数}")
        idx = anchor.get("idx")
        if isinstance(idx, bool) or not isinstance(idx, int):
            raise HTTPException(400, "anchor.idx 需为整数")
        sentences = (data.get("raw") or {}).get("sentences") or []
        if idx < 0 or idx >= len(sentences):
            raise HTTPException(400, "anchor.idx 超出原句范围")
        anchor = {"type": "sentence", "idx": idx}
    return text, anchor


@app.get("/api/meetings/{meeting_id}/notes")
async def get_notes(meeting_id: str):
    if storage.get_meeting(meeting_id) is None:
        raise HTTPException(404)
    return {"notes": storage.load_notes(meeting_id)}


@app.post("/api/meetings/{meeting_id}/notes")
async def create_note(meeting_id: str, payload: dict):
    data = storage.get_meeting(meeting_id)
    if data is None:
        raise HTTPException(404)
    text, anchor = _validate_note_payload(payload, data)
    now = datetime.now().isoformat(timespec="seconds")
    note = {"id": uuid.uuid4().hex[:12], "anchor": anchor, "text": text,
            "created_at": now, "updated_at": now}
    note["important"] = payload.get("important") is True
    notes = storage.load_notes(meeting_id)
    notes.append(note)
    storage.save_notes(meeting_id, notes)
    return {"ok": True, "note": note}


@app.put("/api/meetings/{meeting_id}/notes/{note_id}")
async def update_note(meeting_id: str, note_id: str, payload: dict):
    data = storage.get_meeting(meeting_id)
    if data is None:
        raise HTTPException(404)
    notes = storage.load_notes(meeting_id)
    note = next((n for n in notes if n.get("id") == note_id), None)
    if note is None:
        raise HTTPException(404, "笔记不存在")
    text, anchor = _validate_note_payload(payload, data)
    note["text"] = text
    if "important" in payload:
        note["important"] = payload["important"] is True
    # 锚点不传则保持原值（编辑场景通常只改文字）
    if anchor is not None or "anchor" in payload:
        note["anchor"] = anchor
    note["updated_at"] = datetime.now().isoformat(timespec="seconds")
    storage.save_notes(meeting_id, notes)
    return {"ok": True, "note": note}


@app.delete("/api/meetings/{meeting_id}/notes/{note_id}")
async def delete_note(meeting_id: str, note_id: str):
    if storage.get_meeting(meeting_id) is None:
        raise HTTPException(404)
    notes = storage.load_notes(meeting_id)
    remaining = [n for n in notes if n.get("id") != note_id]
    if len(remaining) == len(notes):
        raise HTTPException(404, "笔记不存在")
    storage.save_notes(meeting_id, remaining)
    return {"ok": True}


# --- v0.7 议题时间轴（3.3）: LLM 给初值，人可校正，手动修改不被覆盖 ----------

@app.get("/api/meetings/{meeting_id}/topics")
async def get_topics(meeting_id: str):
    if storage.get_meeting(meeting_id) is None:
        raise HTTPException(404)
    return storage.load_topics(meeting_id) or {"segments": [], "manual": False}


@app.put("/api/meetings/{meeting_id}/topics")
async def put_topics(meeting_id: str, payload: dict):
    """手动保存议题分段（改名/改阶段/调边界/删段后整表回传）。落盘即标记 manual，
    之后重新整理不会再自动覆盖。"""
    if storage.get_meeting(meeting_id) is None:
        raise HTTPException(404)
    raw = payload.get("segments")
    if not isinstance(raw, list) or not raw:
        raise HTTPException(400, "segments 需为非空数组")
    data = storage.get_meeting(meeting_id)
    sentences = (data.get("raw") or {}).get("sentences") or []
    duration_s = max((s.get("end") or s.get("start") or 0) for s in sentences) / 1000 if sentences else 0
    cleaned = []
    for s in raw:
        if not isinstance(s, dict):
            continue
        topic = str(s.get("topic") or "").strip()[:40]
        try:
            st, en = float(s.get("start")), float(s.get("end"))
        except (TypeError, ValueError):
            continue
        if not topic or en - st < 1:
            continue
        if duration_s > 0:
            st, en = max(0.0, st), min(en, duration_s)
        phase = s.get("phase") if s.get("phase") in llm.TOPIC_PHASES else "讨论"
        cleaned.append({"topic": topic, "start": round(st, 1), "end": round(en, 1), "phase": phase})
    if not cleaned:
        raise HTTPException(400, "没有合法的议题段")
    cleaned.sort(key=lambda x: x["start"])
    existing = storage.load_topics(meeting_id) or {}
    out = {"segments": cleaned, "manual": True,
           "generated_at": existing.get("generated_at") or datetime.now().isoformat(timespec="seconds")}
    storage.save_topics(meeting_id, out)
    return {"ok": True, "topics": out}


@app.post("/api/meetings/{meeting_id}/topics/generate")
async def generate_topics_handler(meeting_id: str, background_tasks: BackgroundTasks, force: bool = False):
    data = storage.get_meeting(meeting_id)
    if data is None:
        raise HTTPException(404)
    if not ((data.get("raw") or {}).get("sentences") or []):
        raise HTTPException(400, "尚无识别结果，无法生成议题时间轴")
    existing = storage.load_topics(meeting_id)
    if existing and existing.get("manual") and not force:
        raise HTTPException(409, "议题时间轴已被手动编辑，重新生成会覆盖手动修改（可带 force=1 确认）")
    state = tasks.register_task(meeting_id)
    background_tasks.add_task(tasks.generate_topics, meeting_id, config, state["task_id"], force)
    return {"task_id": state["task_id"]}


def _fmt_ts(ms: int) -> str:
    s = ms / 1000
    h, rem = divmod(int(s), 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


def _spk_label(spk, names: dict) -> str:
    return names.get(str(spk)) or names.get(spk) or f"说话人{spk}"


def _to_plain_text(raw: dict, names: dict | None = None,
                   include_speakers: bool = True, include_timestamps: bool = True) -> str:
    names = names or {}
    if not raw:
        return ""
    lines = []
    for s in raw.get("sentences", []):
        parts = []
        if include_timestamps:
            parts.append(f"[{_fmt_ts(s['start'])}]")
        if include_speakers:
            parts.append(_spk_label(s['spk'], names))
        parts.append(s['text'])
        lines.append("  ".join(p for p in parts if p))
    return "\n".join(lines)


def _to_srt(raw: dict, names: dict | None = None,
            include_speakers: bool = True) -> str:
    names = names or {}
    if not raw:
        return ""
    lines = []
    for i, s in enumerate(raw.get("sentences", []), 1):
        lines.append(str(i))
        lines.append(f"{_srt_ts(s['start'])} --> {_srt_ts(s['end'])}")
        body = s['text']
        if include_speakers:
            body = f"[{_spk_label(s['spk'], names)}] {body}"
        lines.append(body)
        lines.append("")
    return "\n".join(lines)


def _srt_ts(ms: int) -> str:
    h, rem = divmod(ms, 3600_000)
    m, rem = divmod(rem, 60_000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def _apply_speaker_names_to_md(md: str, names: dict) -> str:
    if not md or not names:
        return md
    return re.sub(r"说话人\s*(\d+)", lambda m: _spk_label(int(m.group(1)), names), md)


def _minutes_md(data: dict, names: dict, include_notes: bool = True) -> str:
    """Export the structured minutes (纪要) as standalone markdown. Prefers the
    structured summary_json (概述/决议/待办/待讨论, 条目可带 [m:ss] 时间戳);
    falls back to summary.md. 可选在末尾附「个人笔记」一节（锚定句带时间戳）。"""
    sj = data.get("summary_json")
    if sj:
        md = llm.summary_to_md(sj)
    else:
        md = data.get("summary") or ""
    md = _apply_speaker_names_to_md(md, names)
    title = (data.get("meta") or {}).get("title") or "会议纪要"
    md = f"# {title}\n\n{md}".rstrip()
    if include_notes:
        meeting_id = (data.get("meta") or {}).get("id") or ""
        note_list = storage.load_notes(meeting_id) if meeting_id else []
        if note_list:
            sentences = (data.get("raw") or {}).get("sentences") or []
            lines = []
            for n in sorted(note_list, key=lambda x: x.get("created_at", "")):
                ts = ""
                a = n.get("anchor") or {}
                if a.get("type") == "sentence" and 0 <= a.get("idx", -1) < len(sentences):
                    ts = f"[{llm.fmt_clock(sentences[a['idx']]['start'] / 1000)}] "
                lines.append(f"- {ts}{n.get('text', '')}")
            md += "\n\n## 个人笔记\n\n" + "\n".join(lines)
    return md.rstrip() + "\n"


def _md_to_docx_bytes(md_text: str, title: str) -> bytes:
    """Render a (simple, our-own-flavour) markdown string into a .docx.
    Handles # / ## headings, paragraphs, '- ' / '- [ ] ' bullets, and ignores
    '---' chunk separators. python-docx is a required dependency."""
    import io
    from docx import Document
    doc = Document()
    doc.add_heading(title, level=0)
    for raw in md_text.split("\n"):
        line = raw.rstrip()
        if not line.strip() or line.strip() == "---":
            continue
        if line.startswith("### "):
            doc.add_heading(line[4:].strip(), level=3)
        elif line.startswith("## "):
            doc.add_heading(line[3:].strip(), level=2)
        elif line.startswith("# "):
            doc.add_heading(line[2:].strip(), level=1)
        elif line.startswith("- [ ] "):
            doc.add_paragraph(line[6:].strip(), style="List Bullet")
        elif line.startswith("- "):
            doc.add_paragraph(line[2:].strip(), style="List Bullet")
        else:
            doc.add_paragraph(line.strip())
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


# ---------------------------------------------------------------------------
# Realtime streaming endpoints
# ---------------------------------------------------------------------------


@app.get("/live", response_class=HTMLResponse)
async def live_page():
    live_html = STATIC_DIR / "live.html"
    if not live_html.exists():
        raise HTTPException(404, "实时页面未找到")
    return HTMLResponse(
        live_html.read_text(encoding="utf-8"),
        headers={"cache-control": "no-cache, no-store, must-revalidate"},
    )


@app.post("/api/live/start")
async def live_start(payload: dict):
    if config is None:
        raise HTTPException(500, "config not loaded")
    title = (payload.get("title") or "").strip() or "实时会议"
    minutes = payload.get("interval", 3)
    if type(minutes) is not int or minutes not in live_minutes.INTERVALS:
        raise HTTPException(400, "请选择 1、3、5 分钟或手动生成")
    meeting_id = storage.create_live_meeting(title)
    storage.update_meta(meeting_id, segment_interval=minutes)
    return {"meeting_id": meeting_id}


# Parked live sessions: on a mid-meeting disconnect the engine is kept in
# memory for a grace window instead of finalizing immediately, so a client
# reconnect seamlessly resumes the same recording. 机器睡眠 / 标签页挂起 /
# 网络抖动造成的会中断线，不再丢后续内容（2026-09-15 真实事故：断开 54s 后
# 才被心跳超时感知，断线后的 5-10 分钟内容完全没有到达服务器）。
_LIVE_GRACE_S = 600          # 重连宽限期：超时未重连自动落盘收尾
_LIVE_PAD_CAP_S = 600        # 断线空档补静音上限（时间轴对齐用）
_live_sessions: dict[str, dict] = {}
_live_session_locks: dict[str, asyncio.Lock] = {}


def _get_live_lock(meeting_id: str) -> asyncio.Lock:
    lk = _live_session_locks.get(meeting_id)
    if lk is None:
        lk = asyncio.Lock()
        _live_session_locks[meeting_id] = lk
    return lk


@app.get("/api/meetings/{meeting_id}/live-segments")
async def get_live_segments(meeting_id: str):
    if not storage.get_meeting_meta(meeting_id):
        raise HTTPException(404)
    return {"segments": live_minutes.public(live_minutes.load(meeting_id)),
            "running": live_minutes.running(meeting_id)}


@app.post("/api/meetings/{meeting_id}/live-segments/{segment_id}/retry")
async def retry_live_segment(meeting_id: str, segment_id: int):
    meta = storage.get_meeting_meta(meeting_id)
    if not meta or not any(row["id"] == segment_id and row.get("source")
                           for row in live_minutes.load(meeting_id)):
        raise HTTPException(404, "没有需要补充的片段")
    if meta["status"] in _BUSY_STATUSES or not live_minutes.kick(meeting_id, config.llm, retry_id=segment_id):
        raise HTTPException(409, "已有任务正在处理，请稍后再试")
    return {"ok": True}


async def _capture_segments(mid, sess, snap, *, force=False):
    timeline = sess.get("timeline")
    if timeline is None or (not force and time.monotonic() < timeline.disk_retry_at):
        return
    try:
        new = timeline.capture(snap, sess.get("speaker_names") or {}, force=force)
        if sess.get("closed"):
            return
        if new:
            await sess["send"]({"type": "live_segments", "segments": new})
        elif force:
            await sess["send"]({"type": "live_minutes_status", "message": "暂无新增完整发言"})
        if timeline.waiting:
            live_minutes.kick(mid, config.llm, sess)
    except Exception:
        log.exception("片段暂存失败，继续录音")
        timeline.disk_retry_at = time.monotonic() + 10
        if not sess.get("closed"):
            await sess["send"]({"type": "live_minutes_status", "message": "小结暂存失败，继续录音"})


async def _publish_live_result(meeting_id, sess, result, *, checkpoint=False):
    """正常进音和暂停收尾共用字幕游标，不额外触发整场或分段生成。"""
    engine, seen, send = sess["engine"], sess["seen"], sess["send"]
    # P1-06: 先发确定句再发尾部 partial，避免新句清空同帧最新未确认尾字
    spk_names = sess.get("speaker_names") or {}
    for seq, s in enumerate(result.sentences[seen:], seen + 1):
        out_s = dict(s)
        spk_key = str(out_s.get("spk", ""))
        if spk_key in spk_names and spk_names[spk_key]:
            out_s["spk_label"] = spk_names[spk_key]
        await send({"type": "sentence", "seq": seq, **out_s})
    if result.partial != sess.get("last_partial", "") or (result.partial and len(result.sentences) != seen):
        sess["last_partial"] = result.partial
        sess["partial_rev"] = sess.get("partial_rev", 0) + 1
        await send({"type": "partial", "text": result.partial,
                     "partial_rev": sess["partial_rev"], "start_ms": result.partial_start_ms})
    sess["seen"] = len(result.sentences)
    cp = sess.get("checkpoint")
    if cp and (checkpoint or cp.due(result.duration_ms)):
        was_failed = cp.failed
        await asyncio.to_thread(cp.write, engine, result)
        if cp.failed != was_failed:
            await send({"type": "checkpoint", "failed": cp.failed})
    await _capture_segments(meeting_id, sess, result)


async def _set_live_paused(mid, sess, paused):
    if paused == sess.get("paused", False):
        return
    sess["paused"] = paused
    storage.update_meta(mid, live_paused=paused)
    tasks.update(sess["task_id"], step="录音已暂停" if paused else "实时记录中")
    if paused:
        result = await sess["engine"].flush_for_pause()
        await _publish_live_result(mid, sess, result, checkpoint=True)


async def _save_recording(mid, sess):
    engine = sess["engine"]
    sess["closed"] = True
    storage.update_meta(mid, live_saving=True, live_disconnected=False, live_paused=False)
    try:
        snap = await asyncio.wait_for(engine.finalize(), timeout=10.0)
    except Exception:
        log.exception("尾句识别未完成，优先保存音频与已确认字幕")
        snap = engine.snapshot()
    # 先写最后一次增量，即使正式文件替换失败，仍可从暂存恢复。
    cp = sess.get("checkpoint")
    if cp:
        await asyncio.to_thread(cp.write, engine, snap)
    await _capture_segments(mid, sess, snap, force=True)
    await tasks.finalize_live(mid, stream.result_to_dict(snap), engine.pcm_bytes(),
                              stream.SAMPLE_RATE, config, task_id=sess["task_id"])
    return snap


async def _live_grace_finalize(meeting_id: str) -> None:
    """断线宽限期到点仍未重连：按现有流程落盘兜底稿 + 后台二次识别。"""
    try:
        await asyncio.sleep(_LIVE_GRACE_S)
    except asyncio.CancelledError:
        return  # 宽限期内已重连
    async with _get_live_lock(meeting_id):
        sess = _live_sessions.get(meeting_id)
        if sess is None or sess.get("closed") or sess.get("grace_task") is not asyncio.current_task():
            return
        sess["closed"] = True
        engine = sess["engine"]
        tid = sess["task_id"]
    tasks.append_log(meeting_id, "warn", "重连超时，正在保存已收到的内容，断线期间未录制")
    try:
        await _save_recording(meeting_id, sess)
    except Exception as e:
        log.warning("grace finalize failed: %s", e)
        storage.update_meta(meeting_id, status="error", error=str(e))
        tasks.update(tid, status="error", error=str(e), step="保存失败")
    finally:
        async with _get_live_lock(meeting_id):
            if _live_sessions.get(meeting_id) is sess:
                _live_sessions.pop(meeting_id, None)
        try:
            await engine.close()
        except Exception:
            pass


@app.websocket("/ws/realtime/{meeting_id}")
async def realtime_ws(ws: WebSocket, meeting_id: str):
    # P0-15: WebSocket 不经过 @app.middleware("http")，启用 lan_token 时显式鉴权
    if getattr(config.server, "lan_token", False) if config else False:
        host = ws.client.host if ws.client else ""
        if not _is_loopback(host):
            tok = _lan_token()
            provided = ws.headers.get("x-tingji-token") or ws.query_params.get("token")
            if tok and provided != tok:
                await ws.close(code=4401)
                return

    data = storage.get_meeting(meeting_id)
    if data is None:
        await ws.close(code=4404)
        return
    await ws.accept()
    if config is None:
        await ws.send_text(json.dumps({"type": "error", "message": "config not loaded"}, ensure_ascii=False))
        await ws.close()
        return

    async def _send(obj: dict):
        try:
            await ws.send_text(json.dumps(obj, ensure_ascii=False))
        except Exception:
            pass

    sess = _live_sessions.get(meeting_id)
    if sess is not None and sess.get("grace_task") is None:
        # 断线检测有滞后（心跳超时 + 积压音频解码）：客户端重连可能比服务端
        # 发现断线更早。给旧连接最多 10s 转入暂存态或完成收尾；真的是两个实时
        # 页同时开着也只是多等几秒再拒绝，不影响正确性。
        for _ in range(200):
            await asyncio.sleep(0.05)
            if sess.get("grace_task") is not None or _live_sessions.get(meeting_id) is not sess:
                break

    need_start_engine = False
    async with _get_live_lock(meeting_id):
        sess = _live_sessions.get(meeting_id)
        if sess is not None and sess.get("grace_task") is not None and not sess.get("closed"):
            # 宽限期内重连：复用同一个引擎，无缝续录。
            sess["grace_task"].cancel()
            sess["grace_task"] = None
            engine = sess["engine"]
            live_task_id = sess["task_id"]
            gap_s = max(0, time.time() - (sess.get("disconnect_at") or sess["last_feed_at"]))
            # 暂停命令可能随旧连接丢失。重连可申明暂停，但不能隐式恢复采集。
            paused = sess.get("paused", False) or ws.query_params.get("paused") == "1"
            if not paused and gap_s > 3:
                await asyncio.to_thread(engine.pad_silence, int(min(gap_s, _LIVE_PAD_CAP_S) * stream.SAMPLE_RATE))
            snap = engine.snapshot()
            sess["seen"] = len(snap.sentences)
            sess["last_partial"] = snap.partial
            gaps = (storage.get_meeting_meta(meeting_id) or {}).get("recording_gaps") or []
            if gaps and gaps[-1].get("end_ms") is None:
                if paused:
                    gaps.pop()
                else:
                    gaps[-1].update(end_ms=snap.duration_ms, seconds=round(gap_s, 1))
            storage.update_meta(meeting_id, live_disconnected=False, recording_gaps=gaps)
            sess["last_feed_at"] = time.time()
            sess["send"] = _send
            resumed_payload = {
                "type": "resumed",
                "paused": paused,
                "sentences": snap.sentences,
                "partial": snap.partial,
                "partial_rev": sess.get("partial_rev", 0),
                "duration_ms": snap.duration_ms,
                "speaker_names": dict(sess.get("speaker_names") or {}),
                "segments": live_minutes.public(live_minutes.load(meeting_id)),
                "checkpoint_failed": bool(sess.get("checkpoint") and sess["checkpoint"].failed),
            }
            resumed_gap_s = gap_s
        elif sess is not None:
            # 已有活跃连接（或正在收尾）持有该会议，拒绝第二个，防止覆盖录音。
            await _send({"type": "error", "code": "live_busy", "message": "该会议正在记录中（另一个实时页持有连接）"})
            await ws.close()
            return
        else:
            # P0-01: 等待旧会话退出后必须在锁内重读最新 meta.status！
            # 若旧会话刚落盘收尾，status 已变为 asr_done/done，绝不能再开新引擎覆写 WAV。
            fresh_data = storage.get_meeting(meeting_id)
            if fresh_data is None:
                await _send({"type": "error", "message": "会议不存在"})
                await ws.close()
                return
            status = (fresh_data.get("meta") or {}).get("status")
            if status != "live_recording":
                final_sents = ((fresh_data.get("raw") or {}).get("sentences")) or []
                await _send({"type": "final", "meeting_id": meeting_id, "sentences": final_sents})
                await ws.close()
                return
            engine = stream.make_engine(config)
            storage.update_meta(meeting_id, status="live_recording", live_paused=False)
            tasks.append_log(meeting_id, "info", "实时记录开始")
            live_task_id = tasks.register_task(meeting_id)["task_id"]
            tasks.update(live_task_id, status="live_recording", step="实时记录中")
            now_ts = time.time()
            sess = {
                "engine": engine,
                "task_id": live_task_id,
                "seen": 0,
                "paused": False,
                "started_at": now_ts,
                "last_feed_at": now_ts,
                "grace_task": None,
                "send": _send,
                "closed": False,
                "checkpoint": live_checkpoint.Checkpoint(meeting_id),
                "timeline": live_minutes.Timeline(meeting_id, fresh_data["meta"].get("segment_interval", 3)),
                "speaker_names": dict((fresh_data.get("meta") or {}).get("speaker_names") or {}),
            }
            _live_sessions[meeting_id] = sess
            need_start_engine = True
            resumed_payload = None

    parked = False
    aborted_empty = False
    try:
        if resumed_payload is not None:
            await _send(resumed_payload)
            if resumed_payload["paused"]:
                await _set_live_paused(meeting_id, sess, True)
                tasks.append_log(meeting_id, "info", "实时连接已恢复，录音仍暂停")
            else:
                tasks.append_log(meeting_id, "info", f"实时连接已恢复，继续记录（中断约 {resumed_gap_s:.0f}s）")
        if need_start_engine:
            await _send({"type": "status", "message": "正在预热本地实时语音引擎（约 2 秒）…"})
            await engine.start(stream.load_hotwords(), config.asr.stream_language or None)
            await _send({"type": "ready"})

        while True:
            msg = await ws.receive()
            if msg["type"] == "websocket.disconnect":
                raise WebSocketDisconnect(msg.get("code", 1006))
            chunk = msg.get("bytes") or msg.get("text")
            if chunk is None:
                continue
            if isinstance(chunk, str):
                try:
                    cmd = json.loads(chunk)
                except Exception:
                    continue
                if cmd.get("action") == "stop":
                    break
                if cmd.get("action") == "abort":
                    if len(engine.pcm_bytes()) == 0 and not engine.snapshot().sentences and not storage.load_notes(meeting_id):
                        aborted_empty = True
                    break
                if cmd.get("action") in ("pause", "resume"):
                    paused = cmd["action"] == "pause"
                    await _set_live_paused(meeting_id, sess, paused)
                    await _send({"type": "recording_state", "paused": paused,
                                 "duration_ms": engine.snapshot().duration_ms})
                elif cmd.get("action") == "refresh_minutes":
                    await _capture_segments(meeting_id, sess, engine.snapshot(), force=True)
                elif cmd.get("action") == "interval":
                    minutes = cmd.get("interval")
                    if type(minutes) is int and minutes in live_minutes.INTERVALS:
                        sess["timeline"].interval = minutes
                        storage.update_meta(meeting_id, segment_interval=minutes)
                elif cmd.get("action") == "audio_levels" and not sess.get("paused"):
                    rec_fn = getattr(engine, "record_audio_levels", None)
                    if callable(rec_fn):
                        rec_fn(
                            str(cmd.get("mode") or "unknown"),
                            float(cmd.get("sys") or 0.0),
                            float(cmd.get("mic") or 0.0),
                        )
                elif cmd.get("action") == "rename_speaker":
                    spk_key = str(cmd.get("spk") if cmd.get("spk") is not None else "").strip()
                    new_name = str(cmd.get("name") or "").strip()[:30]
                    if spk_key:
                        names = dict(sess.get("speaker_names") or {})
                        if new_name:
                            names[spk_key] = new_name
                        else:
                            names.pop(spk_key, None)
                        sess["speaker_names"] = names
                        storage.update_meta(meeting_id, speaker_names=names)
                        await _send({"type": "speakers", "names": names})
                continue
            if sess.get("paused"):
                continue
            result = await engine.feed(chunk)
            sess["last_feed_at"] = time.time()
            asr.mark_stream_used()
            await _publish_live_result(meeting_id, sess, result)

        sess["closed"] = True
        if aborted_empty:
            storage.delete_meeting(meeting_id)
            tasks.update(live_task_id, status="done", progress=100, step="未采集音频已取消")
            await _send({"type": "aborted", "meeting_id": meeting_id})
            await ws.close()
        else:
            final = await _save_recording(meeting_id, sess)
            await _send({"type": "final", "meeting_id": meeting_id,
                         "sentences": final.sentences})
            await ws.close()  # 干净收尾；客户端收到 final 即跳转，但避免裸断 TCP
    except WebSocketDisconnect as exc:
        if sess.get("closed"):
            return
        if not sess.get("paused") and engine.snapshot().duration_ms == 0 and not engine.snapshot().sentences and not storage.load_notes(meeting_id):
            # 未收到任何音频/字幕/速记（常见于权限未授予或刚点开就离开）：
            # 直接清理空壳目录，不进 10 分钟宽限期，也不在历史列表留一堆「实时中」幽灵条。
            sess["closed"] = True
            storage.delete_meeting(meeting_id)
            tasks.update(live_task_id, status="done", progress=100, step="未采集音频已清理")
        else:
            # 断线不等于散会：暂存引擎进宽限期，客户端重连即无缝续录；
            # 超时由 _live_grace_finalize 按现有流程落盘收尾。
            parked = True
            sess["disconnect_at"] = time.time()
            snap = engine.snapshot()
            cp = sess.get("checkpoint")
            if cp:
                cp.write(engine, snap)
            meta = storage.get_meeting_meta(meeting_id) or {}
            gaps = meta.get("recording_gaps") or []
            if not sess.get("paused"):
                gaps.append({"start_ms": snap.duration_ms, "end_ms": None,
                             "at": datetime.now().isoformat(timespec="seconds"), "code": exc.code})
            storage.update_meta(meeting_id, live_disconnected=True, recording_gaps=gaps,
                                checkpoint_failed=bool(cp and cp.failed))
            tasks.append_log(meeting_id, "warn",
                             f"实时连接断开（{exc.code}），等待重连（{_LIVE_GRACE_S // 60} 分钟宽限，超时自动保存）")
            sess["grace_task"] = asyncio.create_task(_live_grace_finalize(meeting_id))
    except Exception as e:
        log.exception("realtime ws error")
        if sess.get("checkpoint") and not sess.get("closed"):
            sess["checkpoint"].write(engine, engine.snapshot())
        sess["closed"] = True
        storage.update_meta(meeting_id, status="error", live_paused=False, error=str(e))
        tasks.update(live_task_id, status="error", error=str(e), step="失败")
        await _send({"type": "error", "message": str(e)})
        try:
            await ws.close()
        except Exception:
            pass
    finally:
        if not parked:
            sess["closed"] = True
            # 收尾路径（stop / 异常）在这里统一注销。注销晚于 finalize 是为了
            # 挡住收尾窗口内的迟到重连：那时注册表里的会话还在且无宽限任务，
            # 锁内重读 meta.status 会看到已终态并直接返回 final。
            async with _get_live_lock(meeting_id):
                if _live_sessions.get(meeting_id) is sess:
                    _live_sessions.pop(meeting_id, None)
            try:
                await engine.close()
            except Exception:
                pass


@app.get("/api/realtime/info")
async def realtime_info():
    """Return availability of standard vs enhanced realtime engines.

    Enhanced mode (GPU sidecar) is shelved for now: it needs WSL/Linux + NVIDIA
    GPU + a separate vLLM sidecar, too heavy for the product's local-first
    positioning. The frontend no longer renders the enhanced option (v0.7).
    """
    standard_ready = True
    has_gpu = False
    try:
        import torch
        has_gpu = torch.cuda.is_available()
    except Exception:
        pass
    return {
        "standard": {"available": True, "ready": standard_ready},
        "enhanced": {
            "available": False,
            "ready": False,
            "reason": "not_available",
            "has_gpu": has_gpu,
            "message": "暂不提供",
        },
        "current": "funasr",
    }


@app.post("/api/settings/asr")
async def set_asr_settings(payload: dict):
    if config is None:
        raise HTTPException(500, "config not loaded")
    engine = payload.get("stream_engine")
    if engine is not None:
        engine = str(engine).lower()
        if engine not in ("funasr", "sidecar"):
            raise HTTPException(400, "stream_engine must be funasr or sidecar")
        if engine == "sidecar":
            # Enhanced mode is shelved; frontend doesn't render the option and
            # the backend enforces the same gate for direct API calls.
            raise HTTPException(400, "增强模式（GPU sidecar）暂不提供，请使用标准模式")
        config.asr.stream_engine = engine
    if "stream_language" in payload:
        config.asr.stream_language = str(payload["stream_language"])
    if "sidecar_url" in payload:
        config.asr.sidecar_url = str(payload["sidecar_url"])
    _persist_asr_config()
    return {"ok": True, "stream_engine": config.asr.stream_engine}


def _persist_asr_config() -> None:
    def m(raw):
        sec = raw.setdefault("asr", {})
        sec["stream_engine"] = config.asr.stream_engine
        sec["stream_language"] = config.asr.stream_language
        sec["sidecar_url"] = config.asr.sidecar_url
    _update_config_yaml(m)
