import asyncio
import json
import logging
from collections import deque
from dataclasses import dataclass, field
from typing import Callable, Optional

import numpy as np

from app import asr
from app.text_units import MARKS, protected_edges, punctuation_edits
from app.config import ASRConfig, Config

log = logging.getLogger(__name__)

SAMPLE_RATE = 16000
STRIDE_SAMPLES = 960          # 60ms @ 16kHz
CHUNK_SIZE = [0, 10, 5]       # 600ms display interval + 300ms lookahead
CHUNK_STRIDE = CHUNK_SIZE[1] * STRIDE_SAMPLES  # 9600 samples = 600ms
PUNC_STEP = 15  # 每新增一批文字再预测标点
MAX_PARTIAL_CHARS = 60  # 连续没有可用标点时尝试切分，避开词内边界


@dataclass
class StreamResult:
    sentences: list[dict] = field(default_factory=list)
    partial: str = ""
    partial_start_ms: int = 0
    duration_ms: int = 0


class OnlineSpeakerTracker:
    """Two-layer realtime speaker attribution for live subtitles:

    Layer 1 (zero-latency channel dominance):
      Uses real-time (sys_peak, mic_peak) energy hints sent from native macOS /
      Windows dual-channel capturers to cleanly separate self ("我", spk=0) from
      remote meeting participants ("对方" / "发言人 N", spk>=1).

    Layer 2 (online CAM++ cosine clustering):
      Extracts 192-dim L2-normalized speaker embeddings via local models/campp
      on speech segments >= 0.7s to separate multiple remote or offline speakers
      into spk=1, 2, 3... with short-utterance inheritance to prevent jitter.
    """

    def __init__(
        self,
        cfg: Optional[ASRConfig] = None,
        *,
        sim_threshold: float = 0.58,
        min_embed_s: float = 0.7,
        max_speakers: int = 12,
        embedder: Optional[Callable[[np.ndarray], Optional[np.ndarray]]] = None,
    ):
        self.cfg = cfg
        self.sim_threshold = sim_threshold
        self.min_embed_samples = int(SAMPLE_RATE * min_embed_s)
        self.max_speakers = max_speakers
        self._custom_embedder = embedder

        self._levels: deque[tuple[int, str, float, float]] = deque(maxlen=3000)
        self._centroids: dict[int, tuple[np.ndarray, int]] = {}  # spk_id -> (unit_vec, weight)
        self._next_spk_id = 1
        self._last_mode = "unknown"
        self._last_remote_spk = 1
        self._last_any_spk = 1
        self._spk_failed = False

    def record_levels(self, t_ms: int, mode: str, sys_peak: float, mic_peak: float) -> None:
        m = (mode or "unknown").lower()
        if m in ("both", "system", "mic"):
            self._last_mode = m
        self._levels.append((int(t_ms), self._last_mode, float(sys_peak or 0.0), float(mic_peak or 0.0)))

    def _detect_channel(self, start_ms: int, end_ms: int) -> tuple[str, str]:
        """Return (mode, source) where source is 'me' | 'remote' | 'unknown'."""
        if not self._levels:
            return self._last_mode, "unknown"
        lo = start_ms - 350
        hi = end_ms + 350
        window = [x for x in self._levels if lo <= x[0] <= hi]
        if not window:
            # Fallback to last ~1.5s of level frames when timestamps drift
            latest_t = self._levels[-1][0]
            window = [x for x in self._levels if x[0] >= latest_t - 1500]
        if not window:
            return self._last_mode, "unknown"

        mode = window[-1][1]
        sys_vals = [x[2] for x in window]
        mic_vals = [x[3] for x in window]
        # Top-half mean highlights active speech bursts over inter-word silence
        sys_vals.sort(reverse=True)
        mic_vals.sort(reverse=True)
        k = max(1, len(sys_vals) // 2)
        sys_lvl = sum(sys_vals[:k]) / k
        mic_lvl = sum(mic_vals[:k]) / k

        if mode == "both":
            if mic_lvl >= 0.015 and mic_lvl > sys_lvl * 1.15:
                return mode, "me"
            if sys_lvl >= 0.010:
                return mode, "remote"
            if mic_lvl >= 0.010:
                return mode, "me"
            return mode, "unknown"
        if mode == "system":
            return mode, "remote"
        if mode == "mic":
            return mode, "mic"
        return mode, "unknown"

    @staticmethod
    def _trim_silence(audio: np.ndarray) -> np.ndarray:
        if len(audio) < 3200:
            return audio
        win = 800  # 50ms
        n_frames = len(audio) // win
        if n_frames <= 0:
            return audio
        reshaped = audio[: n_frames * win].reshape(n_frames, win)
        rms = np.sqrt(np.mean(reshaped * reshaped, axis=1))
        active = np.where(rms > 0.008)[0]
        if len(active) == 0:
            return audio
        s = max(0, int(active[0]) * win - win)
        e = min(len(audio), int(active[-1] + 1) * win + win)
        trimmed = audio[s:e]
        return trimmed if len(trimmed) >= 3200 else audio

    def _extract_embedding(self, audio: np.ndarray) -> Optional[np.ndarray]:
        if len(audio) < self.min_embed_samples:
            return None
        rms = float(np.sqrt(np.mean(audio * audio)))
        if rms < 0.004:
            return None
        if self._custom_embedder is not None:
            vec = self._custom_embedder(audio)
        else:
            if self._spk_failed or self.cfg is None:
                return None
            try:
                model = asr.get_spk_model(self.cfg)
                if model is None:
                    return None
                res = model.generate(input=audio)
                if not res or not isinstance(res, list) or not isinstance(res[0], dict):
                    return None
                emb = res[0].get("spk_embedding")
                if emb is None:
                    return None
                if hasattr(emb, "detach"):
                    vec = emb.detach().cpu().numpy().reshape(-1).astype(np.float32)
                else:
                    vec = np.asarray(emb, dtype=np.float32).reshape(-1)
            except Exception as e:
                log.warning("online CAM++ embedding skipped: %s", e)
                self._spk_failed = True
                return None
        if vec is None or vec.size == 0:
            return None
        norm = float(np.linalg.norm(vec))
        if norm <= 1e-6 or not np.isfinite(norm):
            return None
        return (vec / norm).astype(np.float32)

    def _cluster_speaker(self, audio: np.ndarray) -> int:
        emb = self._extract_embedding(audio)
        if emb is None:
            return self._last_remote_spk

        best_spk = None
        best_sim = -1.0
        for spk_id, (centroid, _w) in self._centroids.items():
            sim = float(np.dot(emb, centroid))
            if sim > best_sim:
                best_sim = sim
                best_spk = spk_id

        if best_spk is not None and best_sim >= self.sim_threshold:
            centroid, weight = self._centroids[best_spk]
            w = min(weight, 20)
            updated = centroid * w + emb
            n = float(np.linalg.norm(updated))
            if n > 1e-6:
                self._centroids[best_spk] = ((updated / n).astype(np.float32), w + 1)
            self._last_remote_spk = best_spk
            return best_spk

        if len(self._centroids) >= self.max_speakers and best_spk is not None:
            self._last_remote_spk = best_spk
            return best_spk

        spk_id = self._next_spk_id
        self._next_spk_id += 1
        self._centroids[spk_id] = (emb, 1)
        self._last_remote_spk = spk_id
        return spk_id

    def assign(self, pcm_segment: bytes, start_ms: int, end_ms: int) -> tuple[int, str]:
        """Assign (spk_id, default_label) for a completed live sentence."""
        mode, source = self._detect_channel(start_ms, end_ms)

        if source == "me":
            self._last_any_spk = 0
            return 0, "我"

        pcm_even = pcm_segment[: len(pcm_segment) & ~1]
        if pcm_even:
            audio = np.frombuffer(pcm_even, dtype=np.int16).astype(np.float32) / 32768.0
            # Keep at most last 8 seconds to bound embedding latency
            if len(audio) > SAMPLE_RATE * 8:
                audio = audio[-SAMPLE_RATE * 8 :]
            audio = self._trim_silence(audio)
        else:
            audio = np.zeros(0, dtype=np.float32)

        if source == "unknown" and mode == "both" and len(audio) < self.min_embed_samples:
            spk = self._last_any_spk
            return spk, ("我" if spk == 0 else f"发言人 {spk}")

        spk = self._cluster_speaker(audio)
        self._last_any_spk = spk
        if mode == "both" and len(self._centroids) == 0:
            # No CAM++ available yet: clear 2-party fallback
            return 1, "对方"
        return spk, f"发言人 {spk}"


class StreamEngine:
    """Abstract realtime streaming engine."""

    async def start(self, hotwords: Optional[list[str]], language: Optional[str]) -> None:
        raise NotImplementedError

    async def feed(self, pcm: bytes) -> StreamResult:
        raise NotImplementedError

    def record_audio_levels(self, mode: str, sys_peak: float, mic_peak: float) -> None:
        pass

    async def flush_for_pause(self) -> StreamResult:
        """收起当前语音段，不结束整场录音。"""
        return self.snapshot()

    async def finalize(self) -> StreamResult:
        raise NotImplementedError

    def snapshot(self) -> StreamResult:
        raise NotImplementedError

    def pcm_bytes(self) -> bytes:
        """Return all PCM received so far (int16 mono)."""
        raise NotImplementedError

    def pcm_since(self, offset: int) -> bytes:
        """只复制上次暂存之后的音频，避免每几秒复制长会全部数据。"""
        if hasattr(self, "_audio"):
            return bytes(memoryview(self._audio)[offset:])
        return self.pcm_bytes()[offset:]

    def pad_silence(self, samples: int) -> None:
        """Append zero PCM to the recording buffer without decoding it.
        Used to fill a reconnect gap so offline timestamps stay aligned
        with wall-clock time."""
        raise NotImplementedError

    async def close(self) -> None:
        pass


class FunASRStreamEngine(StreamEngine):
    """In-process FunASR SDK streaming (paraformer-zh-streaming only).

    Speaker diarization and accurate timestamps are produced in a second
    offline pass after the live session stops, because the streaming VAD/speaker
    APIs in FunASR have incompatible chunk_size signatures for a simple realtime
    loop. This engine gives the user fast realtime partial text; final quality
    comes from the offline ASR pass on the saved wav.
    """

    def __init__(self, cfg: ASRConfig):
        self.cfg = cfg
        self._model = None
        self._cache: dict = {}
        self._audio = bytearray()          # all PCM received
        self._chunk_buf = bytearray()      # PCM waiting to reach CHUNK_STRIDE
        self._sentences: list[dict] = []
        self._partial = ""
        self._partial_start_ms = 0
        self._text_so_far = ""
        self._committed_raw = ""
        self._char_ends = []
        self._edits = {}
        self._events = set()
        self._terms = ()
        self._pending_mark = ""
        self._quiet_blocks = 0
        self._finalized = False
        self._segment_flushed = False
        self._last_punc_len = 0
        self._last_sentence_audio_byte = 0
        self._speaker_tracker = OnlineSpeakerTracker(cfg)
        self._closed = False
        self._busy_acquired = False
        self._hotword_str: Optional[str] = None

    def record_audio_levels(self, mode: str, sys_peak: float, mic_peak: float) -> None:
        self._speaker_tracker.record_levels(self.duration_ms(), mode, sys_peak, mic_peak)

    async def start(self, hotwords: Optional[list[str]], language: Optional[str]) -> None:
        asr.acquire_stream_busy()
        self._busy_acquired = True
        if hotwords:
            self._terms = tuple(hotwords)
            # FunASR streaming expects space-separated characters.
            self._hotword_str = "\n".join(" ".join(list(w)) for w in hotwords)
        # 提前加载并预热首帧（MPS 首次编译 ~1s），避免用户开口后等待
        try:
            await asyncio.to_thread(self._warmup)
        except Exception:
            await self.close()
            raise

    def _warmup(self):
        model = self._load_model()
        try:
            dummy = np.zeros(CHUNK_STRIDE, dtype=np.float32)
            model.generate(
                input=dummy,
                cache={},
                is_final=False,
                chunk_size=CHUNK_SIZE,
                encoder_chunk_look_back=4,
                decoder_chunk_look_back=1,
            )
        except Exception as e:
            log.warning("streaming warmup skipped: %s", e)

    def _load_model(self):
        if self._model is None:
            self._model = asr.get_stream_model(self.cfg)
        return self._model

    def _pcm_to_float(self, pcm: bytes) -> np.ndarray:
        # 奇数长度的脏帧不应炸掉整场实时会话：丢掉末尾多余的字节即可
        pcm = pcm[: len(pcm) & ~1]
        arr = np.frombuffer(pcm, dtype=np.int16).astype(np.float32)
        return arr / 32768.0

    def _decode(self, chunk: bytes, is_final: bool = False) -> dict:
        model = self._load_model()
        audio = self._pcm_to_float(chunk)
        if len(audio) == 0:
            return {}
        kwargs = {
            "input": audio,
            "cache": self._cache,
            "is_final": is_final,
            "chunk_size": CHUNK_SIZE,
            "encoder_chunk_look_back": 4,
            "decoder_chunk_look_back": 1,
        }
        if self._hotword_str:
            kwargs["hotword"] = self._hotword_str
        try:
            res = model.generate(**kwargs)
        except Exception as e:
            log.warning("streaming decode error: %s", e)
            return {}
        if not res:
            return {}
        first = res[0] if isinstance(res, list) else res
        return first if isinstance(first, dict) else {}

    def _decoded_byte(self):
        return (len(self._audio) - len(self._chunk_buf)) & ~1

    def _add_text(self, text: str, *, event_id=None, cumulative=False) -> None:
        """Paraformer 返回增量。其它适配器必须明确声明累计返回和事件编号。"""
        if event_id is not None:
            if event_id in self._events:
                return
            self._events.add(event_id)
        if cumulative:
            if not text.startswith(self._committed_raw):
                return
            tail = text[len(self._committed_raw):]
            common = 0
            for a, b in zip(self._text_so_far, tail):
                if a != b:
                    break
                common += 1
            self._text_so_far = tail[:common]
            del self._char_ends[common:]
            self._last_punc_len = 0
            text = tail[common:]
        if not text:
            return
        start = self._char_ends[-1] if self._char_ends else self._last_sentence_audio_byte
        span = max(0, self._decoded_byte() - start) // 2
        self._char_ends.extend(start + 2 * (span * i // len(text)) for i in range(1, len(text)+1))
        self._pending_mark = ""
        self._text_so_far += text

    def _punctuate(self) -> None:
        raw = self._text_so_far
        self._edits = {}
        if len(raw) < self._last_punc_len + PUNC_STEP:
            return
        self._last_punc_len = len(raw)
        try:
            res = asr.get_punc_model(self.cfg).generate(input=raw)
            if res and isinstance(res[0], dict):
                self._edits = punctuation_edits(raw, res[0].get("text") or "")
        except Exception as e:
            log.warning("streaming punctuation failed: %s", e)

    def _sentence_ends(self, raw, protected):
        """优先按有效标点切分。长时间没有可用标点时只确认前段，不虚构标点。"""
        pos = 0
        for end, ch in enumerate(raw, 1):
            added = self._edits.get(end, "")
            if ch not in MARKS and not added:
                continue
            if end in protected or (end < len(raw) and raw[end] in MARKS):
                continue
            # 自动尾标点、可能跨块的小数点和弱停顿必须等右侧内容。
            if end == len(raw) and (added or ch not in "。！？!?"):
                continue
            if added and end < len(raw) and raw[end].isdigit() and ch.isdigit():
                continue
            pos = end
            yield end

        # 保留一批新字供下次预测。数字、英文、词库短语跨过切点时等到词尾。
        while len(raw) - pos >= MAX_PARTIAL_CHARS:
            end = pos + MAX_PARTIAL_CHARS - PUNC_STEP
            while end < len(raw) and (end in protected or raw[end] in MARKS):
                end += 1
            if len(raw) - end < PUNC_STEP:
                break
            pos = end
            yield end

    def _append_sentences(self, flush=False) -> None:
        raw = self._text_so_far
        if not raw:
            return
        if len(self._char_ends) != len(raw):
            self._text_so_far = ""
            self._char_ends.clear()
            self._add_text(raw)
        protected = protected_edges(raw, self._terms)
        if self._edits.get(len(raw)):
            self._pending_mark = self._edits[len(raw)]
        elif flush and self._pending_mark:
            self._edits[len(raw)] = self._pending_mark
        ends = list(self._sentence_ends(raw, protected))
        if flush and (not ends or ends[-1] != len(raw)):
            ends.append(len(raw))
        pos = 0
        for end in ends:
            text = raw[pos:end].strip()
            if not text.strip(MARKS):
                continue
            added = self._edits.get(end, "")
            if added and raw[end-1] not in MARKS and end not in protected:
                text += added
            start_byte = self._last_sentence_audio_byte
            end_byte = max(start_byte, self._char_ends[end-1])
            # 整块停录才吐出的前瞻字属于最后一块录音。时间可与上句重叠，不能延长录音。
            lookahead = flush and end_byte == start_byte and end_byte > 0
            if lookahead:
                last_start = self._sentences[-1]["start"] if self._sentences else 0
                start_byte = max(last_start * SAMPLE_RATE // 500, end_byte - 2 * CHUNK_STRIDE)
            start_ms = start_byte * 500 // SAMPLE_RATE
            end_ms = end_byte * 500 // SAMPLE_RATE
            spk, label = self._speaker_tracker.assign(bytes(self._audio[start_byte:end_byte]), start_ms, end_ms)
            self._sentences.append({
                "utterance_id": f"L{len(self._sentences)+1}", "revision": 0,
                "text": text, "start": start_ms, "end": end_ms, "spk": spk, "spk_label": label,
            })
            if lookahead:
                self._sentences[-1]["timing"] = "lookahead"
            self._last_sentence_audio_byte = end_byte
            pos = end
        if pos or flush:
            self._committed_raw += raw if flush else raw[:pos]
            self._text_so_far = "" if flush else raw[pos:]
            del self._char_ends[:len(raw) if flush else pos]
            self._last_punc_len = max(0, self._last_punc_len - pos)
        self._edits = {}

    def _update_partial(self) -> None:
        self._partial = self._text_so_far
        self._partial_start_ms = self._last_sentence_audio_byte * 500 // SAMPLE_RATE

    def duration_ms(self) -> int:
        return len(self._audio) // 2 * 1000 // SAMPLE_RATE

    def _consume(self, block, final):
        result = self._decode(block, is_final=final)
        text = result.get("text") or ""
        self._add_text(text, event_id=result.get("event_id"), cumulative=result.get("mode") == "cumulative")
        # 空返回也可能是解码器仍有前瞻。只在连续 4 个低能量块后确认短尾。
        quiet = not final and not text and np.max(np.abs(self._pcm_to_float(block))) < 0.004
        self._quiet_blocks = self._quiet_blocks + 1 if quiet else 0
        flush = final or self._quiet_blocks >= 4
        if text or flush or result.get("mode") == "cumulative":
            if flush and len(self._text_so_far) != self._last_punc_len:
                self._last_punc_len = 0
            self._punctuate()
            self._append_sentences(flush)
            if flush:
                self._last_sentence_audio_byte = self._decoded_byte()
            self._update_partial()

    async def feed(self, pcm: bytes) -> StreamResult:
        if self._finalized:
            return self.snapshot()
        asr.mark_stream_used()
        self._segment_flushed = False
        self._audio.extend(pcm)
        self._chunk_buf.extend(pcm)
        while len(self._chunk_buf) >= CHUNK_STRIDE * 2:
            block = bytes(self._chunk_buf[: CHUNK_STRIDE * 2])
            del self._chunk_buf[: CHUNK_STRIDE * 2]
            await asyncio.to_thread(self._consume, block, False)
        return self.snapshot()

    async def flush_for_pause(self) -> StreamResult:
        if self._finalized or self._segment_flushed:
            return self.snapshot()
        # 补零只刷新解码器的前瞻，不延长录音。暂停后直接停止也只收尾一次。
        if self._audio or self._text_so_far:
            block = bytes(self._chunk_buf) or b"\x00\x00" * 160
            self._chunk_buf.clear()
            await asyncio.to_thread(self._consume, block, True)
        # 续录从同一采样位置开始新语音段，保留已确认句子和发言人聚类。
        self._cache = {}
        self._events.clear()
        self._committed_raw = ""
        self._pending_mark = ""
        self._quiet_blocks = 0
        self._last_punc_len = 0
        self._segment_flushed = True
        return self.snapshot()

    async def finalize(self) -> StreamResult:
        result = await self.flush_for_pause()
        self._finalized = True
        return result

    def snapshot(self) -> StreamResult:
        return StreamResult(
            sentences=list(self._sentences),
            partial=self._partial,
            partial_start_ms=self._partial_start_ms,
            duration_ms=self.duration_ms(),
        )

    def pcm_bytes(self) -> bytes:
        return bytes(self._audio)

    def pad_silence(self, samples: int) -> None:
        if samples > 0:
            if self._text_so_far:
                self._append_sentences(flush=True)
                self._update_partial()
            self._audio.extend(b"\x00\x00" * samples)
            self._last_sentence_audio_byte = len(self._audio)

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._busy_acquired:
            self._busy_acquired = False
            asr.release_stream_busy()


class SidecarStreamEngine(StreamEngine):
    """Proxy to Fun-ASR-Nano vLLM sidecar (Plan A, WSL+GPU only).

    Protocol (serve_realtime_ws.py):
        START -> {"event":"started"}
        HOTWORDS:word1,word2 -> {"event":"hotwords_set"}
        LANGUAGE:zh -> {"event":"language_set"}
        <PCM int16 16kHz mono chunks> -> {"sentences":[...],"partial":"..."}
        STOP -> {"sentences":[...],"is_final":true}
    """

    def __init__(self, cfg: ASRConfig):
        self.url = cfg.sidecar_url
        self._audio = bytearray()
        self._sentences: list[dict] = []
        self._partial = ""
        self._partial_start_ms = 0
        self._ws = None
        self._reader_task = None
        self._closed = False
        self._busy_acquired = False

    async def start(self, hotwords: Optional[list[str]], language: Optional[str]) -> None:
        asr.acquire_stream_busy()
        self._busy_acquired = True
        import websockets
        try:
            self._ws = await websockets.connect(self.url, max_size=10 * 1024 * 1024)
        except Exception as e:
            if self._busy_acquired:
                self._busy_acquired = False
                asr.release_stream_busy()
            raise RuntimeError(f"无法连接到增强模式引擎（{self.url}）：{e}") from e
        await self._ws.send("START")
        # drain initial ack
        ack = await asyncio.wait_for(self._ws.recv(), timeout=5)
        log.debug("sidecar ack: %s", ack)
        if hotwords:
            await self._ws.send("HOTWORDS:" + ",".join(hotwords))
        if language:
            await self._ws.send("LANGUAGE:" + language)
        self._reader_task = asyncio.create_task(self._pump())

    async def _pump(self) -> None:
        """Background reader: merge sidecar sentences/partial into local state."""
        if self._ws is None:
            return
        try:
            async for msg in self._ws:
                if isinstance(msg, bytes):
                    continue
                try:
                    data = json.loads(msg)
                except Exception:
                    continue
                new_sentences = data.get("sentences") or []
                # Merge by (text, start, end) to avoid duplicates on retransmissions.
                for s in new_sentences:
                    item = {
                        "text": s.get("text", ""),
                        "start": int(s.get("start", 0)),
                        "end": int(s.get("end", 0)),
                        "spk": int(s.get("spk", 0)),
                    }
                    if not any(
                        item["text"] == ex["text"]
                        and item["start"] == ex["start"]
                        and item["end"] == ex["end"]
                        for ex in self._sentences
                    ):
                        self._sentences.append(item)
                if "partial" in data:
                    self._partial = data.get("partial", "")
                    self._partial_start_ms = data.get("partial_start_ms", self.duration_ms())
        except Exception as e:
            log.warning("sidecar pump ended: %s", e)

    async def feed(self, pcm: bytes) -> StreamResult:
        asr.mark_stream_used()
        self._audio.extend(pcm)
        if self._ws is not None:
            await self._ws.send(pcm)
        return self.snapshot()

    async def finalize(self) -> StreamResult:
        if self._ws is not None:
            await self._ws.send("STOP")
            # Wait a short moment for final messages to arrive.
            try:
                await asyncio.wait_for(self._ws.recv(), timeout=5)
            except Exception:
                pass
        if self._reader_task is not None:
            self._reader_task.cancel()
            try:
                await self._reader_task
            except asyncio.CancelledError:
                pass
        return self.snapshot()

    def snapshot(self) -> StreamResult:
        return StreamResult(
            sentences=list(self._sentences),
            partial=self._partial,
            partial_start_ms=self._partial_start_ms,
            duration_ms=self.duration_ms(),
        )

    def duration_ms(self) -> int:
        return len(self._audio) // 2 * 1000 // SAMPLE_RATE

    def pcm_bytes(self) -> bytes:
        return bytes(self._audio)

    def pad_silence(self, samples: int) -> None:
        if samples > 0:
            self._audio.extend(b"\x00\x00" * samples)

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._reader_task is not None:
            self._reader_task.cancel()
            try:
                await self._reader_task
            except asyncio.CancelledError:
                pass
        if self._ws is not None:
            try:
                await self._ws.close()
            except Exception:
                pass
        if self._busy_acquired:
            self._busy_acquired = False
            asr.release_stream_busy()


def load_hotwords() -> Optional[list[str]]:
    """Return user hotwords as plain phrases (not space-split)."""
    try:
        from app import storage
        p = storage.get_data_dir() / "hotwords.txt"
        if not p.exists():
            return None
        lines = [l.strip() for l in p.read_text(encoding="utf-8").splitlines() if l.strip()]
        return lines if lines else None
    except Exception as e:
        log.warning("load hotwords failed: %s", e)
        return None


def make_engine(cfg: Config) -> StreamEngine:
    engine = (getattr(cfg.asr, "stream_engine", None) or "funasr").lower()
    if engine == "sidecar":
        # 增强模式（GPU sidecar）是远期目标，已禁用：即使 config.yaml 手动设了
        # stream_engine: sidecar，也回退到标准引擎，与 /api/realtime/info 报告的
        # "enhanced 不可用"保持一致（审核 B11：原实现会让后端真用 sidecar 而前端灰着）。
        log.warning("stream_engine=sidecar ignored (enhanced mode is a long-term goal, disabled); using funasr")
        return FunASRStreamEngine(cfg.asr)
    return FunASRStreamEngine(cfg.asr)


def result_to_dict(result: StreamResult) -> dict:
    return {
        "sentences": result.sentences,
        "partial": result.partial,
        "partial_start_ms": result.partial_start_ms,
        "duration_ms": result.duration_ms,
    }
