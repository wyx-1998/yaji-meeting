"""分段纪要和中断恢复回归测试。使用合成的语音帧，禁止调用真实模型。"""
import asyncio
import threading
import time
import wave
from types import SimpleNamespace
from unittest import mock

import pytest
from fastapi.testclient import TestClient

from app import live_checkpoint, live_minutes, llm, main, storage, stream, tasks


@pytest.fixture
def mid(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "DATA_DIR", tmp_path)
    monkeypatch.setattr(tasks, "_tasks", {})
    monkeypatch.setattr(llm, "_chat", mock.Mock(side_effect=AssertionError("未提供模型桩")))
    return storage.create_live_meeting("测试会议")


def snap(ms, *texts):
    return stream.StreamResult(duration_ms=ms, sentences=[
        {"start": i * 1000, "end": (i + 1) * 1000, "spk": 0, "text": text}
        for i, text in enumerate(texts)])


def test_recording_clock_not_word_length(mid):
    eng = stream.FunASRStreamEngine(main.config.asr)
    eng._speaker_tracker.assign = mock.Mock(return_value=(1, "发言人"))
    eng._audio.extend(bytes(32000 * 3))
    eng._text_so_far = "一。很长的一段话。"
    eng._append_sentences()
    assert len(eng.snapshot().sentences) == 2
    assert eng.snapshot().sentences[-1]["end"] == 3000
    eng.pad_silence(16000 * 7)
    eng._audio.extend(bytes(32000))
    eng._text_so_far = "好的。"
    eng._append_sentences()
    assert eng.snapshot().sentences[-1]["start"] == 10000
    assert eng.snapshot().sentences[-1]["end"] == 11000


def test_incremental_checkpoint_and_recover(mid):
    engine = stream.FunASRStreamEngine(main.config.asr)
    cp = live_checkpoint.Checkpoint(mid)
    assert not cp.due(4999) and cp.due(5000)
    engine._audio.extend(b"\x01\x00" * 80000)
    cp.write(engine, snap(5000, "甲"))
    engine._audio.extend(b"\x02\x00" * 80000)
    cp.write(engine, snap(10000, "甲", "乙"))
    path = storage.meeting_dir(mid) / live_checkpoint.PCM
    assert path.read_bytes() == engine.pcm_bytes()
    with path.open("ab") as f:
        f.write(b"\x03")
    live_checkpoint.recover_interrupted()
    data = storage.get_meeting(mid)
    assert data["meta"]["live_interrupted"]
    assert data["meta"]["status"] == "asr_running"
    assert data["meta"]["duration_ms"] == 10000
    assert data["raw"]["text"] == "甲乙"
    assert not path.exists()
    with wave.open(str(storage.meeting_dir(mid) / "audio_live.wav"), "rb") as wav:
        assert wav.readframes(160001) == engine.pcm_bytes()
    assert not live_checkpoint.recover(mid)


def test_recovery_does_not_truncate_existing_wav(mid):
    storage.save_live_audio(mid, bytes(64000))
    (storage.meeting_dir(mid) / live_checkpoint.PCM).write_bytes(bytes(32000))
    assert live_checkpoint.recover(mid)
    assert storage.get_meeting_meta(mid)["duration_ms"] == 2000


def test_checkpoint_failure_retry_writes_no_duplicate(mid, monkeypatch):
    cp = live_checkpoint.Checkpoint(mid)
    eng = SimpleNamespace(pcm_bytes=lambda: bytes(32000))
    with mock.patch.object(storage, "save_json", side_effect=OSError("磁盘空间不足")):
        cp.write(eng, snap(1000, "甲"))
        assert cp.failed
    cp.write(eng, snap(1000, "甲"))
    assert not cp.failed
    assert (storage.meeting_dir(mid) / live_checkpoint.PCM).stat().st_size == 32000


def test_segments_skip_silence_and_keep_tail(mid):
    timeline = live_minutes.Timeline(mid)
    assert timeline.capture(snap(180000), {}) == []
    assert timeline.capture(snap(359999, "原计划"), {}) == []
    first, = timeline.capture(snap(360000, "原计划"), {"0": "小王"})
    assert first["start_ms"] == 180000 and first["end_ms"] == 360000
    last, = timeline.capture(snap(361000, "原计划", "改期"), {}, force=True)
    assert last["end_ms"] == 361000 and last["start_ms"] == 360000
    assert "source" not in last
    assert [r["points"] for r in live_minutes.load(mid)] == [["小王：原计划"], ["改期"]]
    assert first["kind"] == last["kind"] == "quote" and not timeline.waiting
    assert not storage.get_meeting(mid)["summary_json"]


def test_manual_input_split_and_no_empty_refresh(mid):
    timeline = live_minutes.Timeline(mid, 0)
    text = "需求讨论" * 2400
    result = snap(1200000, text)
    assert not timeline.capture(result, {})
    timeline.capture(result, {}, force=True)
    assert not timeline.capture(result, {}, force=True)
    chunks = live_minutes.load(mid)
    assert all(len(r["source"]) <= live_minutes.MAX_INPUT for r in chunks)
    assert "".join(r["source"] for r in chunks) == text
    assert chunks[-1]["end_ms"] == 1200000


async def test_timeout_does_not_block_new_chunk_or_replace_final(mid, monkeypatch):
    requests = []
    def fake_chat(prompt, cfg, **options):
        requests.append(prompt)
        assert options["timeout"] == 90
        if len(requests) == 1:
            raise TimeoutError()
        return '{"topic":"测试","points":["完成评估"]}'
    monkeypatch.setattr(llm, "_chat", fake_chat)
    storage.save_summary(mid, "已确认的终稿")
    tl = live_minutes.Timeline(mid, 1)
    session = {"timeline": tl}
    tl.capture(snap(60000, "第一批" * 20), {})
    assert live_minutes.kick(mid, main.config.llm, session)
    await live_minutes.finish_current(mid)
    assert live_minutes.load(mid)[0]["points"] == ["第一批" * 20]
    assert len(requests) == 1
    assert live_minutes.load(mid)[0]["status"] == "failed"
    tl.capture(snap(120000, "第一批" * 20, "第二批" * 20), {})
    live_minutes.kick(mid, main.config.llm, session)
    await live_minutes.finish_current(mid)
    assert "第一批" not in requests[1] and "第二批" in requests[1]
    assert len(requests) == 2
    assert live_minutes.kick(mid, main.config.llm, retry_id=1)
    await live_minutes.finish_current(mid)
    assert len(requests) == 3
    assert all(row["status"] == "ready" for row in live_minutes.load(mid))
    assert storage.get_meeting(mid)["summary"] == "已确认的终稿"


async def test_slow_model_keeps_concurrent_tail(mid, monkeypatch):
    started = threading.Event()
    release = threading.Event()
    def lag(*args):
        started.set()
        assert release.wait(3)
        return {"topic": "本段", "points": ["测试"]}
    monkeypatch.setattr(llm, "summarize_segment", lag)
    tl = live_minutes.Timeline(mid, 1)
    sess = {"timeline": tl}
    tl.capture(snap(60000, "原定" * 21), {})
    live_minutes.kick(mid, main.config.llm, sess)
    assert await asyncio.to_thread(started.wait, 3)
    assert not live_minutes.kick(mid, main.config.llm, sess)
    sess["closed"] = True
    tl.capture(snap(61000, "原定" * 21, "取消" * 21), {}, force=True)
    release.set()
    await live_minutes.finish_current(mid)
    rows = live_minutes.load(mid)
    assert [r["status"] for r in rows] == ["ready", "pending"]
    assert rows[1]["source"] == "取消" * 21


async def test_offline_error_uses_streaming_transcript_and_only_starred_notes(mid, monkeypatch):
    storage.save_notes(mid, [{"text": "个人不公开"}, {"text": "星标重点", "important": True}])
    storage.save_raw(mid, {"sentences": snap(1000, "最新安排").sentences})
    storage.save_processed(mid, "旧稿")
    monkeypatch.setattr(tasks, "estimate_total_seconds", lambda ms: 0)
    monkeypatch.setattr(tasks.asr, "transcribe", mock.Mock(side_effect=TypeError("torch.float32")))
    monkeypatch.setattr(tasks, "_run_topics", mock.AsyncMock())
    monkeypatch.setattr(tasks, "_run_polish", mock.AsyncMock())
    chat = mock.Mock(return_value='{"summary":"会后正式纪要","key_points":[],"decisions":[],"action_items":[],"open_questions":[]}')
    monkeypatch.setattr(llm, "_chat", chat)
    await tasks._refine_live(mid, "audio_live.wav", 1000, main.config, None)
    prompt = chat.call_args.args[0]
    assert "星标重点" in prompt and "个人不公开" not in prompt
    assert "最新安排" in prompt and "旧稿" not in prompt
    data = storage.get_meeting(mid)
    assert data["meta"]["status"] == "done"
    assert data["meta"]["refinement_warning"] and not data["meta"]["live_refined"]
    assert "会后正式纪要" in data["summary"]


def test_missing_part_cannot_become_final(mid, monkeypatch):
    responses = mock.Mock(side_effect=['{"summary":"暂定"}', TimeoutError("末段超时")])
    monkeypatch.setattr(llm, "_chat_retry", responses)
    monkeypatch.setattr(llm, "is_serial_llm", lambda cfg: True)
    with pytest.raises(RuntimeError, match="第 2 段"):
        llm.summarize("开会" * 4100, main.config.llm)
    assert responses.call_count == 2


def test_segments_api_and_note_flags(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "DATA_DIR", tmp_path)
    with TestClient(main.app) as client:
        assert client.post("/api/live/start", json={"interval": 2}).status_code == 400
        mid = client.post("/api/live/start", json={"interval": 5}).json()["meeting_id"]
        assert storage.get_meeting_meta(mid)["segment_interval"] == 5
        path = f"/api/meetings/{mid}"
        note = client.post(path + "/notes", json={"text": "计划"}).json()["note"]
        assert note["important"] is False
        res = client.put(path + "/notes/" + note["id"], json={"text": "计划", "important": True})
        assert res.json()["note"]["important"] is True
        assert client.post(path + "/retry-llm").status_code == 409
        live_minutes.Timeline(mid).capture(snap(180000, "文本"), {})
        segments = client.get(path + "/live-segments").json()["segments"]
        assert len(segments) == 1 and "source" not in segments[0]
        assert client.post(path + "/live-segments/1/retry").status_code == 404


async def test_tail_generated_after_final_before_long_polish(mid, monkeypatch):
    order = []
    tl = live_minutes.Timeline(mid)
    tl.capture(snap(2000, "原定周三", "改为周四"), {}, force=True)
    storage.save_raw(mid, {"sentences": snap(2000, "原定周三", "改为周四").sentences})

    def final(*args, **kwargs):
        order.append("正式纪要")
        return {"summary": "周四"}

    def segment(*args):
        order.append("尾段")
        assert storage.has_final_summary(storage.get_meeting_meta(mid))
        return {"topic": "时间调整", "points": ["调整到周四"]}

    async def polish(*args):
        order.append("润色")

    monkeypatch.setattr(llm, "summarize", final)
    monkeypatch.setattr(llm, "summarize_segment", segment)
    monkeypatch.setattr(tasks, "_run_topics", mock.AsyncMock())
    monkeypatch.setattr(tasks, "_run_polish", polish)
    await tasks.retry_llm(mid, main.config)
    await live_minutes.finish_current(mid)
    assert order == ["正式纪要", "尾段", "润色"]
    assert live_minutes.load(mid)[0]["status"] == "ready"
    assert storage.get_meeting(mid)["summary_json"]["summary"] == "周四"


def test_crash_only_queues_unsummarized_tail(mid):
    first = live_minutes.Timeline(mid, 1)
    first.capture(snap(60000, "原计划"), {})
    cp = live_checkpoint.Checkpoint(mid)
    cp.write(SimpleNamespace(pcm_bytes=lambda: bytes(65000 * 32)), snap(65000, "原计划", "取消"))
    assert live_checkpoint.recover(mid)
    rows = live_minutes.load(mid)
    assert [x["points"][0] for x in rows] == ["原计划", "取消"]
    assert rows[1]["start_ms"] == 60000 and rows[1]["end_ms"] == 65000


async def test_asr_failure_no_transcript_never_fabricates_summary(mid, monkeypatch):
    monkeypatch.setattr(tasks, "estimate_total_seconds", lambda ms: 0)
    monkeypatch.setattr(tasks.asr, "transcribe", mock.Mock(side_effect=TimeoutError()))
    storage.save_live_audio(mid, bytes(32000))
    await tasks._refine_live(mid, "audio_live.wav", 1000, main.config, None)
    assert storage.get_meeting_meta(mid)["live_text_missing"]
    llm._chat.assert_not_called()
    assert (storage.meeting_dir(mid) / "audio_live.wav").exists()
