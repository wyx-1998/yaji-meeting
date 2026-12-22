"""录音增量保存。仅在服务启动且尚未接受连接时接管上次中断的会话。"""
import logging
import os
import time
import wave

from app import live_minutes, storage, stream, transcript

log = logging.getLogger(__name__)
INTERVAL_MS = 5000
PCM = ".live.pcm"
TRANSCRIPT = ".live-transcript.json"


class Checkpoint:
    def __init__(self, mid):
        self.mid = mid
        self.offset = 0
        self.failed = False
        self.retry_at = 0.0

    def due(self, duration_ms):
        return (duration_ms - self.offset * 500 // stream.SAMPLE_RATE >= INTERVAL_MS
                and time.monotonic() >= self.retry_at)

    def write(self, engine, snap):
        """按偏移写入。上次若磁盘写满，重试只覆盖未确认的尾部。"""
        folder = storage.meeting_dir(self.mid)
        path = folder / PCM
        try:
            tail = engine.pcm_since(self.offset) if hasattr(engine, "pcm_since") else engine.pcm_bytes()[self.offset:]
            if tail:
                with path.open("r+b" if self.offset else "wb") as f:
                    f.seek(self.offset)
                    f.write(tail)
                    f.flush()
                    os.fsync(f.fileno())
                self.offset += len(tail)
            storage.save_json(self.mid, TRANSCRIPT, {
                "sentences": snap.sentences, "audio_bytes": self.offset,
                "partial_unconfirmed": snap.partial, "partial_start_ms": snap.partial_start_ms,
            })
            storage.update_meta(self.mid, duration_ms=self.offset * 500 // stream.SAMPLE_RATE,
                                checkpoint_failed=False)
            self.failed = False
        except Exception:
            if not self.failed:
                log.exception("录音暂存失败，将重试")
                try:
                    storage.update_meta(self.mid, checkpoint_failed=True)
                except OSError:
                    pass
            self.failed = True
            self.retry_at = time.monotonic() + 10


def clear(mid):
    for name in (PCM, TRANSCRIPT):
        try:
            (storage.meeting_dir(mid) / name).unlink(missing_ok=True)
        except OSError:
            log.warning("无法清理录音暂存文件 %s", name)


def recover(mid, *, retry=False):
    """保留完整的正式 WAV，处理崩溃时仅写入半个采样的情况。"""
    meta = storage.get_meeting_meta(mid)
    if not meta or meta.get("status") != ("error" if retry else "live_recording"):
        return False
    folder = storage.meeting_dir(mid)
    pcm = folder / PCM
    wav = folder / "audio_live.wav"
    frames = 0
    if wav.exists():
        with wave.open(str(wav), "rb") as f:
            frames = f.getnframes()
    available = pcm.stat().st_size // 2 if pcm.exists() else 0
    if available > frames:
        storage.save_live_audio(mid, pcm.read_bytes()[:available * 2], stream.SAMPLE_RATE)
        frames = available
    if not frames:
        storage.update_meta(mid, status="error", live_disconnected=False, live_saving=False, live_paused=False,
                            error="录制意外中断，没有可恢复的录音")
        return False
    saved = storage.load_json(mid, TRANSCRIPT) or {}
    sents = saved.get("sentences") or []
    if sents and not ((storage.get_meeting(mid).get("raw") or {}).get("sentences")):
        transcript.save_live(mid, sents)
    if sents:
        try:
            snap = stream.StreamResult(sentences=sents, duration_ms=frames * 1000 // stream.SAMPLE_RATE)
            live_minutes.recover_tail(mid, snap, meta.get("speaker_names") or {})
        except Exception:
            log.exception("尾段小结恢复失败，继续恢复完整录音")
    storage.update_meta(mid, audio_file=wav.name, audio_wav=wav.name, live_refined=False,
                        status="asr_running", duration_ms=frames * 1000 // stream.SAMPLE_RATE,
                        live_interrupted=True, live_disconnected=False, live_saving=False, live_paused=False,
                        checkpoint_failed=False, error=None)
    clear(mid)
    return True


def recover_interrupted():
    for meta in storage.list_meetings():
        mid = meta.get("id")
        if meta.get("status") != "live_recording" or not storage.is_valid_meeting_id(mid):
            continue
        try:
            recover(mid)
        except Exception:
            log.exception("恢复中断录音失败，保留原始暂存数据")
            storage.update_meta(mid, status="error", live_saving=False, live_disconnected=False, live_paused=False,
                                error="录音暂存文件恢复失败，请检查磁盘空间后重试")
