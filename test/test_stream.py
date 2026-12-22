import asyncio
import threading
from unittest import mock

from app import stream
from app.config import ASRConfig
from app.text_units import punctuation_edits


def _engine() -> stream.FunASRStreamEngine:
    return stream.FunASRStreamEngine(
        ASRConfig(cache_dir="models", hub="ms", batch_size_s=300,
                  batch_size_threshold_s=60, hotword="")
    )


def test_feed_decodes_and_punctuates():
    eng = _engine()
    eng._decode = mock.Mock(return_value={"text": "你好世界"})
    eng._punctuate = mock.Mock()
    pcm = b"\x00\x00" * stream.CHUNK_STRIDE
    res = asyncio.run(eng.feed(pcm))
    assert eng._decode.called
    assert eng._punctuate.called
    assert res.duration_ms == len(pcm) // 2 * 1000 // stream.SAMPLE_RATE


async def test_english_capitalization_keeps_original_words_and_commits_captions(monkeypatch):
    """标点模型会给句首英文加空格、改大小写，字幕必须按原文分句。"""
    eng = _engine()
    eng._speaker_tracker.assign = mock.Mock(return_value=(0, "我"))
    first, second, tail = "skill先同步到本机", "MCP配置保留", "下一步再试"
    eng._decode = mock.Mock(side_effect=[{"text": first}, {"text": second + tail}])
    punc = mock.Mock()
    punc.generate.return_value = [{"text": " Skill先同步到本机。 Mcp配置保留，下一步再试。"}]
    monkeypatch.setattr(stream.asr, "get_punc_model", lambda cfg: punc)
    pcm = bytes(stream.CHUNK_STRIDE * 2)
    assert (await eng.feed(pcm)).partial == first
    result = await eng.feed(pcm)
    assert [s["text"] for s in result.sentences] == [first + "。", second + "，"]
    assert result.partial == tail
    assert result.sentences[0]["end"] == 600
    assert result.sentences[-1]["end"] == result.partial_start_ms < result.duration_ms
    for changed in ("Skill已同步。API配置保留", "Skills先同步到本机。Mcp配置保留",
                    "Skill先同步到本机。Mcp配置删除"):
        assert punctuation_edits(first + second, changed) == {}


async def test_continuous_speech_survives_invalid_punctuation(monkeypatch):
    """反复拒绝改字的标点结果时仍要出新句，不能只截短屏幕上显示的文字。"""
    eng = _engine()
    eng._speaker_tracker.assign = mock.Mock(return_value=(0, "我"))
    eng._terms = ("星河项目组",)
    text = ("先核对本轮数据" * 6 + "星河项目组本周预算不超过3.5万元后续再核对MCP接口和版本v2.1.0") * 12
    parts = [text[i:i+4] for i in range(0, len(text), 4)]
    eng._decode = mock.Mock(side_effect=[{"text": s} for s in [*parts, ""]])
    punc = mock.Mock()
    punc.generate.return_value = [{"text": "改错了，改成三十万元。"}]
    monkeypatch.setattr(stream.asr, "get_punc_model", lambda cfg: punc)
    pcm = bytes(stream.CHUNK_STRIDE * 2)
    for i in range(len(parts)):
        result = await eng.feed(pcm)
        assert len(result.partial) < 75
        assert "".join(s["text"] for s in result.sentences) + result.partial == text[:4*(i+1)]
    assert len(result.sentences) > 10
    done = await eng.finalize()
    assert done == await eng.finalize() and not done.partial
    lines = [s["text"] for s in done.sentences]
    assert "".join(lines) == text
    for token in ("星河项目组", "3.5万元", "不超过", "MCP", "v2.1.0"):
        assert sum(line.count(token) for line in lines) == text.count(token)
    assert [s["start"] for s in done.sentences] == [0] + [s["end"] for s in done.sentences[:-1]]
    assert done.sentences[-1]["end"] == done.duration_ms
    assert eng.pcm_bytes() == pcm * len(parts)


def test_punctuate_runs_off_the_event_loop():
    """_punctuate drives the ct-punc model (seconds on first load) — it must
    run in a worker thread, never on the FastAPI event loop."""
    eng = _engine()
    eng._decode = mock.Mock(return_value={"text": "x" * 30})
    threads = []

    def fake_punctuate():
        threads.append(threading.current_thread())

    eng._punctuate = fake_punctuate
    pcm = b"\x00\x00" * stream.CHUNK_STRIDE
    asyncio.run(eng.feed(pcm))
    assert threads, "punctuate was not called"
    assert all(t is not threading.main_thread() for t in threads)


def test_finalize_flushes_and_punctuates_off_loop():
    eng = _engine()
    eng._decode = mock.Mock(return_value={"text": ""})
    eng._punctuate = mock.Mock()
    eng._text_so_far = "剩余文本"
    res = asyncio.run(eng.finalize())
    assert eng._decode.call_count >= 1
    assert eng._punctuate.called
    # trailing text is locked as a final sentence, not lost
    assert any(s["text"] == "剩余文本" for s in res.sentences)


def test_pause_seals_partial_and_resets_decoder_only_once():
    eng = _engine()
    eng._decode = mock.Mock(side_effect=[
        {"text": "暂停前", "event_id": 1}, {"text": "的尾句"},
        {"text": "继续后", "event_id": 1}, {"text": "的首句"},
    ])
    eng._speaker_tracker.assign = mock.Mock(return_value=(0, "我"))
    before = b"\x01\x00" * (stream.CHUNK_STRIDE + 1600)
    after = b"\x02\x00" * stream.CHUNK_STRIDE
    assert asyncio.run(eng.feed(before)).partial == "暂停前"
    eng._cache["first"] = True
    paused = asyncio.run(eng.flush_for_pause())
    assert not paused.partial and not eng._cache
    assert paused.sentences[0]["text"] == "暂停前的尾句"
    assert paused.duration_ms == 700
    assert asyncio.run(eng.flush_for_pause()) == paused
    assert asyncio.run(eng.feed(after)).partial == "继续后"
    stopped = asyncio.run(eng.flush_for_pause())
    assert stopped == asyncio.run(eng.finalize())
    assert eng._decode.call_count == 4
    assert [(s["start"], s["end"], s["text"]) for s in stopped.sentences] == [
        (0, 700, "暂停前的尾句"), (700, 1300, "继续后的首句")]
    assert eng.pcm_bytes() == before + after


def _cfg_with_engine(engine_name):
    cfg = mock.Mock()
    cfg.asr = ASRConfig(cache_dir="models", hub="ms", batch_size_s=300,
                       batch_size_threshold_s=60, hotword="",
                       stream_engine=engine_name)
    return cfg


def test_make_engine_funasr():
    eng = stream.make_engine(_cfg_with_engine("funasr"))
    assert isinstance(eng, stream.FunASRStreamEngine)


def test_make_engine_sidecar_falls_back_to_funasr():
    # B11: enhanced mode is a long-term goal and disabled; even if config.yaml
    # sets stream_engine=sidecar, make_engine must NOT use SidecarStreamEngine
    # (keeps the disabled gate consistent with /api/realtime/info).
    eng = stream.make_engine(_cfg_with_engine("sidecar"))
    assert isinstance(eng, stream.FunASRStreamEngine)
    assert not isinstance(eng, stream.SidecarStreamEngine)
