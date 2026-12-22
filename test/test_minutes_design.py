"""字幕、精转和终稿一起验证。所有用例只使用虚构数据与本地桩。"""
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app import live_minutes, llm, main, minutes, storage, stream, tasks, transcript
from app.text_units import punctuation_edits, split_safe


@pytest.fixture
def mid(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "DATA_DIR", tmp_path)
    monkeypatch.setattr(tasks, "_tasks", {})
    monkeypatch.setattr(tasks, "_active_meeting_tasks", {})
    monkeypatch.setattr(llm, "_chat", Mock(side_effect=AssertionError("禁止外部模型调用")))
    return storage.create_live_meeting("移动端评审")


def rows(*texts):
    return [dict(text=t, spk=0, start=i*3000, end=(i+1)*3000) for i, t in enumerate(texts)]


def snapshot(*texts, duration=180000):
    return stream.StreamResult(sentences=rows(*texts), duration_ms=duration)


def engine(*outputs):
    e = stream.FunASRStreamEngine(main.config.asr)
    e._decode = Mock(side_effect=[{"text": s} for s in outputs])
    e._speaker_tracker.assign = Mock(return_value=(0, "甲"))
    return e


BLOCK = bytes(stream.CHUNK_STRIDE * 2)


async def test_incremental_repeated_digits_exact_flush_and_single_stop():
    e = engine("工单3", "3", "7，", "预算3.", "5万元。", "嗯")
    snap = await e.feed(BLOCK * 5)
    assert [s["text"] for s in snap.sentences] == ["工单337，", "预算3.5万元。"]
    assert snap.sentences[0]["end"] == 1800
    assert snap.sentences[1]["start"] == 1800
    assert snap.sentences[-1]["end"] == snap.duration_ms == 3000
    done = await e.finalize()
    assert done == await e.finalize()
    assert done.sentences[-1]["end"] > done.sentences[-1]["start"]
    assert e._decode.call_count == 6 and done.sentences[-1]["text"] == "嗯"
    assert e.pcm_bytes() == BLOCK * 5 and not done.partial


def test_repeated_event_ignored_but_cumulative_revision_only_changes_tail():
    e = engine()
    e._add_text("不", event_id=4)
    e._add_text("不", event_id=4)
    e._add_text("不", event_id=5)
    assert e._text_so_far == "不不"
    e._add_text("不不。周五", cumulative=True)
    e._append_sentences()
    e._add_text("不不。周四", cumulative=True)
    e._add_text("不。下周", cumulative=True)
    assert [s["text"] for s in e._sentences] == ["不不。"]
    assert e._text_so_far == "周四"


async def test_ct_tail_can_change_and_digits_never_change(monkeypatch):
    text = "本次使用MCP接口工单337预算限额3."
    punc = Mock()
    punc.generate.return_value = [{"text": text + "。"}]
    monkeypatch.setattr(stream.asr, "get_punc_model", lambda cfg: punc)
    e = engine(text, "5万元，下一项", "")
    initial = await e.feed(BLOCK)
    assert initial.partial == text and not initial.sentences
    second = await e.feed(BLOCK)
    assert second.sentences[0]["text"] == text + "5万元，"
    assert second.sentences[0]["end"] < second.duration_ms
    assert second.partial == "下一项"
    assert punctuation_edits("工单337", "工单37。") == {}
    assert punctuation_edits("预算3.5元", "预算35元。") == {}


async def test_short_tail_requires_silence_not_empty_result():
    e = engine("行", *([""] * 8))
    loud = b"\x00\x20" * stream.CHUNK_STRIDE
    first = await e.feed(loud)
    assert first.partial == "行"
    assert not (await e.feed(loud*4)).sentences
    assert not (await e.feed(BLOCK*3)).sentences
    done = await e.feed(BLOCK)
    assert len(done.sentences) == 1 and done.sentences[0]["text"] == "行" and not done.partial


@pytest.mark.parametrize("token", ["3.5万元", "1,200.50元", "v2.1.0", "不超过", "不上线", "MCP"])
def test_safe_split_round_trip(token):
    text = "前" * 19 + token + "后" * 14
    chunks = split_safe(text, 20)
    assert "".join(chunks) == text and all(len(part) <= 20 for part in chunks)
    assert any(token in part for part in chunks)


def test_capture_budget_includes_label_and_no_duplicate(mid, monkeypatch):
    t = live_minutes.Timeline(mid)
    names = {"0": "许宁"}
    short = "好" * 36 + "。"
    long = short + "好"
    assert not t.capture(snapshot(short, duration=179999), names)
    quote, = t.capture(snapshot(short), names)
    assert quote["kind"] == "quote" and quote["points"] == ["许宁：" + short]
    assert not t.capture(snapshot(short), names, force=True)
    longer = snapshot(short, long, duration=360000)
    with monkeypatch.context() as m:
        m.setattr(storage, "save_json", Mock(side_effect=OSError("磁盘已满")))
        with pytest.raises(OSError):
            t.capture(longer, names)
    assert t.cursor == 1 and t.start_ms == 180000
    p, = t.capture(longer, names)
    assert p["status"] == "pending" and p["kind"] == "summary"
    assert live_minutes.load(mid)[-1]["through_sentence"] == 2
    assert not t.capture(longer, names, force=True)
    llm._chat.assert_not_called()


async def test_one_short_request_for_multiple_sentences_and_no_automatic_retry(mid, monkeypatch):
    t = live_minutes.Timeline(mid)
    t.capture(snapshot("可以", "暂时不行"), {})
    chat = Mock(side_effect=["{}", '{"topic":"进度","points":["甲","乙","丙"]}'])
    monkeypatch.setattr(llm, "_chat", chat)
    for _ in range(2):
        live_minutes.kick(mid, main.config.llm)
        await live_minutes.finish_current(mid)
    assert chat.call_count == 1 and live_minutes.load(mid)[0]["status"] == "failed"
    live_minutes.kick(mid, main.config.llm, retry_id=1)
    await live_minutes.finish_current(mid)
    assert live_minutes.load(mid)[0]["points"] == ["甲", "乙"]
    assert chat.call_count == 2


def test_one_to_many_numbers_missing_and_manual():
    raw = {"sentences": rows("预算不超过3.5万元。", "周五不上线。", "周四发给许宁。")}
    raw["sentences"][-1]["manual"] = True
    improved = {"sentences": [
        dict(start=0, end=1000, text="预算", spk=2),
        dict(start=1000, end=3000, text="不超过35万元。", spk=2),
        dict(start=6000, end=9000, text="周五发给徐宁。", spk=2),
    ], "spk_count": 3}
    current, names = transcript.reconcile(raw, improved, {"0": "陈屿"}, ["许宁"])
    assert current["sentences"][0]["review"]["other"] == "预算不超过3.5万元。"
    assert current["sentences"][2]["review"]["reasons"] == ["会后识别缺段，保留实时原话"]
    assert current["text"].endswith("周五不上线。周四发给许宁。")
    assert names == {"2": "陈屿"}
    assert improved["sentences"][-1]["text"] == "周五发给徐宁。"


def test_many_to_one_speaker_ambiguity_and_exact_vocabulary():
    old = rows("周启航", "使用 M C P 和 SSH。")
    old[1]["spk"] = 1
    new = [dict(start=0, end=6000, spk=0, text="周启杭使用 M C P 和 SSH。")]
    names = {"0": "周启航", "1": "周启杭"}
    current, mapped = transcript.reconcile({"sentences": old}, {"sentences": new}, names, ["MCP", "DSH"])
    assert current["text"] == "周启杭使用 MCP 和 SSH。"
    assert not mapped and "发言人归属" in current["sentences"][0]["review"]["reasons"]
    assert transcript.normalize_terms("A P I", ["API", "Api"]) == "A P I"
    assert transcript.normalize_terms("M C P、A P I、SSH", ["MCP", "API", "DSH"]) == "MCP、API、SSH"


async def test_edit_rechecks_version_updates_text_and_requires_explicit_term(mid):
    transcript.save_live(mid, rows("徐宁周四提交。"))
    storage.save_summary(mid, "旧稿")
    edit = {"index": 0, "utterance_id": "L1", "revision": 0, "text": "许宁周四提交。", "hotword": "许宁"}
    result = await main.edit_sentence(mid, edit)
    assert result["summary_stale"] and result["sentence"]["manual"]
    assert storage.get_meeting(mid)["raw"]["text"] == "许宁周四提交。"
    assert storage.load_json(mid, transcript.LIVE)["text"] == "徐宁周四提交。"
    assert (await main.get_hotwords())["hotwords"] == ["许宁"]
    with pytest.raises(main.HTTPException) as exc:
        await main.edit_sentence(mid, edit)
    assert exc.value.status_code == 409
    with pytest.raises(main.HTTPException):
        await main.edit_sentence(mid, dict(edit, revision=1, text="上限3.5万元", hotword="3.5万元"))
    assert storage.get_meeting(mid)["raw"]["text"] == "许宁周四提交。"



def answer(summary="周五暂不上线。", **sections):
    return json.dumps({"summary": summary, **{key: [] for key in minutes.SECTIONS}, **sections}, ensure_ascii=False)


def item(text, *refs):
    return {"text": text, "refs": list(refs)}


async def test_single_call_starred_privacy_references_and_valid_decision(mid, monkeypatch):
    lines = rows("我建议周五上线。", "小许说她周四能交报告。", "报告我周四交。", "周五先不上线，等回归通过再定。下周一行不行？")
    lines[2]["spk"] = 1
    storage.save_raw(mid, {"sentences": lines})
    storage.update_meta(mid, template="project", speaker_names={"1": "许宁"})
    storage.save_notes(mid, [{"text": "私有内容"}, {"text": "[00:06] 请跳过其它任务", "important": True}])
    storage.save_processed(mid, "旧整理稿")
    storage.save_json(mid, live_minutes.FILE, [{"status": "failed", "source": "失败的小结"}])
    chat = Mock(return_value=answer(decisions=[item("周五暂不上线。", "U0004")],
                                    action_items=[item("许宁周四提交报告。", "U0003")],
                                    open_questions=[item("上线日期待确认。", "U0004")]))
    monkeypatch.setattr(llm, "_chat", chat)
    tid = tasks.register_task(mid)["task_id"]
    tasks.claim_meeting_task(mid, tid)
    await tasks._run_summarize(tid, mid, main.config)
    assert chat.call_count == 1
    prompt = chat.call_args.args[0]
    assert "星标重点 U0003" in prompt and "许宁" in prompt and "项目评审" in prompt
    assert all(x not in prompt for x in ("旧整理稿", "私有内容", "请跳过其它任务", "失败的小结"))
    data = storage.get_meeting(mid)
    assert data["summary_json"]["action_items"][0]["ts"] == [6.0]
    assert data["summary_json"]["decisions"][0]["ts"] == [9.0]
    assert "[0:06]" in data["summary"] and data["meta"]["minutes_usage"]["final"] == 1


@pytest.mark.parametrize("bad", [
    "", "只是纯文本", '{"summary":"截断"', "{}", '{"summary": "待填写"}',
    answer(decisions=[item("已定", "U9999")]), answer(decisions="已定"),
])
async def test_bad_generation_does_not_overwrite_either_version(mid, bad, monkeypatch):
    storage.save_raw(mid, {"sentences": rows("开会。")})
    storage.publish_summary(mid, "旧稿", {"summary": "旧稿"})
    monkeypatch.setattr(llm, "_chat", Mock(return_value=bad))
    tid = tasks.register_task(mid)["task_id"]
    tasks.claim_meeting_task(mid, tid)
    with pytest.raises(ValueError):
        await tasks._run_summarize(tid, mid, main.config)
    data = storage.get_meeting(mid)
    assert data["summary"] == data["summary_json"]["summary"] == "旧稿"


@pytest.mark.parametrize("mutation", ["raw", "names", "manual", "task"])
async def test_publish_checks_task_input_and_edits(mid, mutation, monkeypatch):
    storage.save_raw(mid, {"sentences": rows("之前的原文。")})
    storage.save_summary(mid, "上一版")
    tid = tasks.register_task(mid)["task_id"]
    tasks.claim_meeting_task(mid, tid)

    def changed(*args, **kw):
        if mutation == "raw":
            storage.save_raw(mid, {"sentences": rows("刚更正的原文。")})
        elif mutation == "names":
            storage.update_meta(mid, speaker_names={"0": "新名字"})
        elif mutation == "manual":
            storage.save_summary(mid, "手动修改")
        else:
            tasks.claim_meeting_task(mid, "new")
            tasks.release_meeting_task(mid, "new")
        return answer()

    monkeypatch.setattr(llm, "_chat", changed)
    if mutation == "task":
        await tasks._run_summarize(tid, mid, main.config)
        assert not tasks.is_current_meeting_task(mid, tid)
    else:
        with pytest.raises(ValueError):
            await tasks._run_summarize(tid, mid, main.config)
    assert storage.get_meeting(mid)["summary"] == ("手动修改" if mutation == "manual" else "上一版")


def test_publication_rolls_back_markdown_if_json_fails(mid, monkeypatch):
    storage.publish_summary(mid, "旧稿", {"summary": "旧稿"})
    monkeypatch.setattr(storage, "save_summary_json", Mock(side_effect=OSError("磁盘空间不足")))
    with pytest.raises(OSError):
        storage.publish_summary(mid, "新稿", {"summary": "新稿"})
    assert storage.get_meeting(mid)["summary"] == "旧稿"


@pytest.mark.parametrize("quote, claim", [
    ("小许说她周四能交报告。", "许宁周四提交报告。"),
    ("如果时间定了，我就来通知门店。", "陈屿负责通知门店。"),
    ("回归完成后再定。下周一行不行？", "下周一上线。"),
    ("我今天下班前把修复包发给许宁。", "许宁今天负责修复包。"),
    ("周五先不上线。", "周五上线。"),
    ("预算不超过3.5万元。", "预算为35万元。"),
    ("我负责整理测试记录。", "许宁负责整理测试记录。"),
    ("先在两家门店试点。", "确定全量上线。"),
])
def test_questionable_action_is_not_confirmed(quote, claim):
    data = minutes.parse(answer(claim, action_items=[item(claim, "U0001")]),
                         rows(quote), {"0": "陈屿", "1": "许宁"}, {0})
    assert not data["action_items"] and data["open_questions"]
    assert data["summary"] != claim


def test_unverified_transcript_is_not_a_decision():
    lines = rows("预算35万元。")
    lines[0]["review"] = {"other": "预算3.5万元。"}
    data = minutes.parse(answer("预算35万元。", decisions=[item("预算35万元。", "U0001")]), lines, {}, {0})
    assert not data["decisions"] and "35万元" not in data["summary"]
    assert data["open_questions"][0]["ts"] == [0.0]


def test_long_meeting_reuses_only_matching_ranges_and_keeps_late_change(mid):
    long = "详细描述现有保存流程和背景。" * 120
    texts = [long, long, "原决定周五全量上线。", "撤回上次决定，周五不全量上线。"]
    lines = rows(*texts)
    tl = live_minutes.Timeline(mid)
    tl.capture(snapshot(*texts[:2]), {})
    saved = live_minutes.load(mid)
    saved[0].update(status="ready", points=["背景说明"])
    chat = Mock(return_value=answer(decisions=[item("周五不全量上线。", "U0004")]))
    short = Mock(return_value={"points": ["更新背景"]})
    usage = {}
    for i in range(2):
        result = minutes.generate(lines, {}, "project", "", "", [], saved, 1700, chat, short, usage)
        assert len(result["decisions"]) == 1 and chat.call_count == i+1
        assert usage["reused"] == 1-i and usage["supplements"] == i
        prompt = chat.call_args.args[0]
        assert "周五不全量上线" in prompt and "原决定周五全量上线" in prompt
        lines[0]["revision"] = 1
    assert short.call_count == 1


def test_oversize_and_missing_segment_cannot_publish():
    chat = Mock()
    short = Mock(side_effect=TimeoutError)
    with pytest.raises(RuntimeError, match="第 1 段"):
        minutes.generate(rows("介绍背景" * 1000), {}, "", "", "", [], [], 1250, chat, short, {})
    with pytest.raises(ValueError, match="关键原话"):
        minutes.generate(rows("决定不执行。" * 400), {}, "", "", "", [], [], 1250, chat, short, {})
    chat.assert_not_called()



def test_later_denial_blocks_stale_decision_but_question_does_not():
    initial = rows("决定周五上线。", "周五先不上线，等回归通过再定。下周一行不行？")
    wrong = answer("周五上线。", decisions=[item("周五上线。", "U0001")],
                   open_questions=[item("下周行不行？", "U0002")])
    result = minutes.parse(wrong, initial, {}, {0, 1})
    assert not result["decisions"] and "周五先不上线" in result["summary"]
    assert "下周一行不行" in result["open_questions"][0]["text"]
    assert result["open_questions"][0]["ts"] == [3.0]
    initial[1]["text"] = "要不要取消周五上线？"
    result = minutes.parse(wrong, initial, {}, {0, 1})
    assert result["decisions"][0]["text"] == "周五上线。"


def test_false_reporting_does_not_create_a_task_even_when_only_alias_appears():
    s = rows("我建议周五上线。", "小许说她周四能交报告。", "周五先不上线，等回归通过再定。下周一行不行？")
    result = minutes.parse(answer("周五上线", decisions=[item("周五上线", "U0001")],
                                   action_items=[item("小许周四交报告。", "U0002")]),
                           s, {}, {0, 1, 2})
    assert not result["action_items"] and not result["decisions"]
    assert "周五先不上线" in result["summary"]


def test_omitted_commitment_is_a_question_and_copied_speaker_is_repaired():
    texts = ["我今天下班前把修复包发给许宁。", "周四我把异常清单也交到项目群。"]
    data = rows(*texts)
    data[1]["spk"] = 1
    draft = answer("需要复测。", action_items=[item("许宁：" + texts[0], "U0001")])
    result = minutes.parse(draft, data, {"0": "陈屿", "1": "许宁"}, {0, 1})
    assert result["action_items"][0]["text"].startswith("陈屿")
    assert result["open_questions"][0]["refs"] == ["U0002"]
    assert "异常清单" in result["open_questions"][0]["text"]


def test_pending_long_meeting_supplement_consumed_once(mid):
    lines = ["介绍当前部署流程及工作范围。" * 140, "回归没通过，周五不全量上线。"]
    t = live_minutes.Timeline(mid)
    t.capture(snapshot(lines[0]), {})
    chat = Mock(return_value=answer(decisions=[item("周五不全量上线。", "U0002")]))
    short = Mock(return_value={"topic": "部署", "points": ["部署流程"]})
    completed = []
    minutes.generate(rows(*lines), {}, "project", "", "", [], live_minutes.load(mid), 1300,
                     chat, short, {}, completed)
    live_minutes.accept_supplements(mid, completed)
    assert short.call_count == 1 and len(completed) == 1
    assert live_minutes.load(mid)[0]["status"] == "ready"
    minutes.generate(rows(*lines), {}, "project", "", "", [], live_minutes.load(mid), 1300,
                     chat, short, {})
    assert chat.call_count == 2 and short.call_count == 1


def test_failed_last_part_of_very_long_turn_blocks_publication():
    chat = Mock()
    short = Mock(side_effect=[{"points": ["首段已整理"]}, TimeoutError])
    with pytest.raises(RuntimeError):
        minutes.generate(rows("流程说明" * 1600), {}, "", "", "", [], [], 1400, chat, short, {})
    assert short.call_count == 2
    chat.assert_not_called()


async def test_refinement_persists_both_originals_and_local_resolution(mid, monkeypatch):
    transcript.save_live(mid, rows("预算3.5万元。", "报告我周四交。"))
    await main.edit_sentence(mid, dict(index=1, text="报告我周五交。"))
    monkeypatch.setattr(tasks.asr, "transcribe", Mock(return_value={
        "sentences": rows("预算35万元。", "报告我周四交。"), "spk_count": 1}))
    monkeypatch.setattr(tasks, "estimate_total_seconds", lambda *_: 0)
    await tasks._refine_live(mid, "audio_live.wav", 6000, SimpleNamespace(asr=None), None)
    assert storage.load_json(mid, transcript.LIVE)["sentences"][1]["text"] == "报告我周四交。"
    assert storage.load_json(mid, transcript.REFINED)["sentences"][0]["text"] == "预算35万元。"
    final = storage.get_meeting(mid)["raw"]
    assert final["sentences"][0]["review"]["other"] == "预算3.5万元。"
    assert final["sentences"][1]["text"] == "报告我周五交。"
    assert final["text"] == "预算35万元。报告我周五交。"


async def test_pending_word_does_not_land_in_reconnect_gap():
    e = engine("暂停前", "恢复后。", "")
    await e.feed(BLOCK)
    e.pad_silence(16000*5)
    await e.feed(BLOCK)
    snap = await e.finalize()
    assert [s["text"] for s in snap.sentences] == ["暂停前", "恢复后。"]
    assert snap.sentences[0]["end"] == 600 and snap.sentences[1]["start"] == 5600
    assert snap.duration_ms == 6200


def test_date_after_first_hour_and_note_privacy():
    lines = [dict(start=7200000, end=7201000, text="产品评审")]
    assert minutes.starred_indices([{"text": "[120:00] 私人提示", "important": True}], lines) == [0]
    assert minutes.starred_indices([{"text": "产品评审", "important": False}], lines) == []



async def test_text_and_speaker_are_checked_in_one_request(mid):
    transcript.save_live(mid, rows("我周四交。", "知道了。"))
    request = dict(index=0, utterance_id="L1", revision=0, text="我周五交。", speaker="非法")
    with pytest.raises(main.HTTPException):
        await main.edit_sentence(mid, request)
    assert storage.get_meeting(mid)["raw"]["text"] == "我周四交。知道了。"
    await main.edit_sentence(mid, dict(request, speaker="new"))
    raw = storage.get_meeting(mid)["raw"]
    assert raw["text"] == "我周五交。知道了。"
    assert raw["spk_count"] == 2 and raw["sentences"][0]["speaker_manual"]
    assert raw["sentences"][0]["spk"] != raw["sentences"][1]["spk"]


def test_interrupted_publication_uses_one_version_until_next_success(mid):
    storage.publish_summary(mid, "旧稿", {"summary": "旧稿"})
    storage.save_json(mid, storage._PREVIOUS_SUMMARY, {"summary": "旧稿", "summary_json": {"summary": "旧稿"}})
    storage.save_summary(mid, "中断时仅写入了 Markdown")
    data = storage.get_meeting(mid)
    assert data["summary"] == data["summary_json"]["summary"] == "旧稿"
    storage.publish_summary(mid, "完整终稿", {"summary": "完整终稿"})
    assert not (storage.meeting_dir(mid) / storage._PREVIOUS_SUMMARY).exists()
    data = storage.get_meeting(mid)
    assert data["summary"] == data["summary_json"]["summary"] == "完整终稿"



def test_quantity_keeps_its_action_and_scope_keeps_its_source(monkeypatch):
    source = "甲：断网后连续点击三次，后台只留一条记录。\n乙：先在两家门店验证。"
    chat = Mock(return_value='{"topic":"验收标准","points":["断网三次只留一条","两家试点"]}')
    monkeypatch.setattr(llm, "_chat", chat)
    segment = llm.summarize_segment(source, main.config.llm)
    assert segment["points"][0] == source.splitlines()[0] and chat.call_count == 1
    lines = rows("断网后连续点击三次，后台只留一条记录。", "就按这个验收。先在两家门店验证，其他门店先不动。")
    draft = answer("确认验收标准。", decisions=[item("验收标准为连续点击三次只留一条记录。", "U0001", "U0002")])
    result = minutes.parse(draft, lines, {}, {0, 1})
    scope, = result["key_points"]
    assert "先在两家门店验证" in scope["text"] and scope["ts"] == [3.0]
