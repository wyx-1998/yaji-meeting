"""长会纪要使用虚构文本与本地模型替身，测试期间禁止外部调用。"""
import copy
import json
import re
from unittest.mock import Mock

import pytest

from app import llm, main, minute_batches as batches, minutes, storage, tasks, transcript


def source(n=100):
    return [dict(text=f"上一轮的交付进展详见记录。第{i+1}项尚未确认，还需要一起核实细节。",
                 start=i*3300, end=i*3300+2500, spk=i//4, utterance_id=f"R{i+1}", revision=0) for i in range(n)]


def answer(refs, text="交付进展仍需核实。"):
    return json.dumps(dict(summary=text, key_points=[], decisions=[], action_items=[],
                           open_questions=[{"text": text, "refs": refs}]), ensure_ascii=False)


def facts(prompt):
    first = re.search(r"主体 (G\d+)", prompt)[1]
    quote = re.search(rf"^{first} .*?(第\d+项尚未确认)", prompt, re.M)[1]
    return json.dumps({"facts": [{"text": "交付进展需核实。", "refs": [first+"#"+quote]}]},
                      ensure_ascii=False)


def test_grouping_preserves_words_speaker_flags_and_manual_indices():
    rows = source(12)
    rows[3]["manual"] = True
    rows[6]["review"] = {"reasons": ["数字、单位或时间"]}
    rows[8]["text"] = "讨论数据流程。" * 100
    groups, legend = batches.group_rows(rows, {"0": "许宁"}, {1})
    assert "许宁" in legend
    assert "".join(p for g in groups for _, _, p in g.parts) == "".join(s["text"] for s in rows)
    assert all(len({rows[i]["spk"] for i, _, _ in g.parts}) == 1 for g in groups)
    assert [i for g in groups for i, tag, _ in g.parts if tag] == [1, 6]
    assert all(len(g.parts) == 1 for g in groups if any(i in [1, 3] for i, _, _ in g.parts))
    assert transcript.segment_cuts(rows, [dict(status="ready", stop=3), dict(status="ready", stop=99)]) == [rows[2]["end"]]


def test_quote_match_keeps_numbers_negation_and_both_sides_of_boundary():
    first = batches.Group("S1", [(0, "", "预算不能超过3.5万元，"), (1, "", "先检查接口，")])
    other = batches.Group("S1", [(2, "", "就是完成第一轮联调。")])
    lookup = {"G1": first, "G2": other}
    assert batches._source_ids("G1", "检查接口就是就是完成第一轮联调", lookup) == [1, 2]
    assert not batches._source_ids("G1", "预算能超过3.5万元", lookup)
    assert not batches._source_ids("G1", "预算不能超过35万元", lookup)
    other.who = "S2"
    assert not batches._source_ids("G1", "检查接口就是完成第一轮联调", lookup)


def test_one_call_when_grouped_whole_fits():
    rows = source(55)
    cb = Mock(return_value=answer(["G1#第2项尚未确认"]))
    stats = {}
    result = batches.generate(rows, {}, "", "", "", [], 6000, cb, stats)
    assert cb.call_count == 1 and stats["batches"] == 0
    assert result["open_questions"][0]["ts"] == [3.3]
    assert result["open_questions"][0]["refs"] == ["U0002"]
    assert rows[-1]["text"] in cb.call_args.args[0]


def test_failing_batch_can_resume_without_repeating_success_or_losing_end():
    rows = source()
    cache, stats, sent = {}, {}, []
    def checkpoint(op, key, value):
        if op == "write":
            cache[key] = value
        return cache.get(key)

    def request(prompt, final):
        assert len(prompt) <= 2400
        if final:
            assert "U0001" in prompt
            return answer(["U0001"])
        sent.append(prompt)
        if len(sent) == 2:
            raise TimeoutError("第二段超时")
        return facts(prompt)

    def run():
        return batches.generate(rows, {}, "", "", "", [], 2400, request, stats,
                                checkpoint=checkpoint, profile="模型甲")
    with pytest.raises(TimeoutError):
        run()
    assert len(cache) == 1 and stats["final"] == 0
    result = run()
    assert sent.count(sent[0]) == 1 and sent[1] == sent[2] and stats["reused"] == 1
    assert rows[-1]["text"] in sent[-1] and result["open_questions"][0]["refs"] == ["U0001"]
    rows[0]["revision"] = 1
    run()
    assert stats["reused"] == stats["parts"] - 1 and stats["batches"] == 1


def test_references_cannot_escape_extraction():
    def request(prompt, final):
        return answer(["U0099"]) if final else facts(prompt)
    with pytest.raises(ValueError, match="未提供"):
        batches.generate(source(), {}, "", "", "", [], 2400, request, {})


def test_legacy_numbers_and_positive_phrases():
    assert minutes._values("说话人 0 收费十万块钱，税率百分之六。") == minutes._values("费用100,000元，税率6%。")
    assert minutes._values("10 万元") == minutes._values("十万元")
    assert minutes._values("3.5万元") != minutes._values("35万元")
    rows = [{"text": "我周四交报告。"}, {"text": "没毛病。"}]
    assert not minutes._doubt("action_items", "说话人 0 周四交报告。", rows, {})
    assert not minutes._last_limits({"U0001": {"text": "哪些不能满足。"}})


def test_one_disputed_amount_cannot_remove_unrelated_summary_or_task():
    data = dict(summary="周五发布延期。预算为35万元。", key_points=[],
                decisions=[dict(text="预算为35万元。", refs=["U0002"])],
                action_items=[dict(text="我周四交报告。", refs=["U0001"])], open_questions=[])
    rows = [dict(text="我周四交报告。", spk=0), dict(text="预算不超过3.5万元。", spk=1),
            dict(text="周五发布延期。", spk=1)]
    parsed = minutes.parse(json.dumps(data), rows, {}, {0, 1, 2})
    assert parsed["summary"] == "周五发布延期。" and parsed["action_items"]
    assert not parsed["decisions"] and parsed["open_questions"]


def test_explicit_connection_limits():
    cfg = copy.deepcopy(main.config.llm)
    cfg.mode = "api"
    cfg.api.model = "deepseek-v4-flash"
    cfg.minutes_input_chars = 0
    assert llm.minutes_budget(cfg) == 16000
    cfg.minutes_input_chars = 5100
    assert llm.minutes_budget(cfg) == 5100
    cfg.minutes_context_tokens = 8192
    assert 0 < llm.minutes_budget(cfg) < 5100


async def test_resume_existing_summary_skips_model_after_polish_error(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "DATA_DIR", tmp_path)
    mid = storage.create_live_meeting("已生成")
    storage.save_raw(mid, {"sentences": source(2)})
    storage.save_summary(mid, "已经整理")
    storage.update_meta(mid, status="error", failed_stage="llm_polishing")
    from unittest.mock import AsyncMock
    final = AsyncMock()
    monkeypatch.setattr(tasks, "_run_summarize", final)
    monkeypatch.setattr(tasks, "_run_topics", AsyncMock())
    monkeypatch.setattr(tasks, "_run_polish", AsyncMock())
    await tasks.resume_llm(mid, main.config, tasks.register_task(mid)["task_id"])
    final.assert_not_awaited()
    assert storage.get_meeting_meta(mid)["status"] == "done"


async def test_failure_preserves_old_summary_and_resume_uses_only_cached_success(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "DATA_DIR", tmp_path)
    mid = storage.create_live_meeting("长会")
    storage.update_meta(mid,status="asr_done")
    storage.save_raw(mid, {"sentences": source(150)})
    storage.save_summary(mid, "人工校对过的旧稿")
    cfg = copy.deepcopy(main.config)
    cfg.llm.minutes_input_chars = 2400
    from unittest.mock import AsyncMock
    monkeypatch.setattr(tasks, "_run_topics", AsyncMock())
    monkeypatch.setattr(tasks, "_run_polish", AsyncMock())
    history = []
    def chat(prompt, *args, **kwargs):
        history.append(prompt)
        if len(history) == 2:
            raise TimeoutError("超时")
        return facts(prompt) if "主体 G" in prompt else answer(["U0001"])
    monkeypatch.setattr(llm, "_chat", chat)
    await tasks.retry_llm(mid, cfg)
    before = storage.get_meeting(mid)
    assert before["summary"] == "人工校对过的旧稿"
    assert before["meta"]["failed_stage"] == "llm_summarizing"
    assert before["meta"]["minutes_progress"]["completed"] == 1
    assert len(storage.load_json(mid, ".minutes-cache.json")) == 1
    await tasks.retry_llm(mid, cfg)
    done = storage.get_meeting(mid)
    assert done["meta"]["status"] == "done" and done["meta"]["minutes_usage"]["reused"] == 1
    assert history.count(history[0]) == 1 and done["summary_json"]["summary"] == "交付进展仍需核实。"
    assert not storage.load_json(mid, ".minutes-cache.json")


def test_owner_is_not_assigned_when_source_is_tentative():
    rows = [dict(text="产品由小许负责。"), dict(text="技术可能小赵跟进。")]
    claim = "产品由小许负责，技术由小赵负责。"
    draft = dict(summary="已同意试点。"+claim, decisions=[dict(text=claim, refs=["U0001","U0002"])],
                 key_points=[], action_items=[], open_questions=[])
    result = minutes.parse(json.dumps(draft), rows, {}, {0,1})
    assert result["summary"] == "已同意试点。"
    assert not result["decisions"] and result["open_questions"][0]["review"]


def test_explicit_input_rejection_halves_only_the_failed_portion():
    history = []
    def request(prompt, final):
        if final:
            return answer(["U0001"])
        a, b = map(int, re.search(r"主体 G(\d+) 至 G(\d+)", prompt).groups())
        history.append((a, b))
        if len(history) == 2:
            raise batches.InputTooLong("本批超限")
        return facts(prompt)

    stats = {}
    res = batches.generate(source(130), {}, "", "", "", [], 3000, request, stats)
    assert res["summary"] and len(history) > 3
    assert history[2][0] == history[1][0] and history[3][1] == history[1][1]
    assert history[2][1] + 1 == history[3][0]
    assert history.count(history[0]) == 1 and stats["final"] == 1


def test_multi_level_reduction_keeps_each_source_visible_and_stays_bounded():
    rows = source(280)
    seen = []
    def request(prompt, final):
        assert len(prompt) <= 2300
        if final:
            return answer(["U0001"])
        if "主体 G" in prompt:
            a, b = map(int, re.search(r"主体 G(\d+) 至 G(\d+)", prompt).groups())
            seen.extend(range(a, b+1))
            return json.dumps({"facts":[{"text":"跟进事项","refs":[f"G{g}#第{(g-1)*4+1}项尚未确认"]}
                                        for g in range(a,b+1)]}, ensure_ascii=False)
        refs = re.findall(r"^F\d+", prompt, re.M)
        return json.dumps({"facts":[{"text":"核实进度","refs":[refs[0], refs[-1]]}]},ensure_ascii=False)

    stats = {}
    answer_doc = batches.generate(rows, {}, "", "", "", [], 2300, request, stats)
    assert seen == list(range(1,stats["groups"]+1))
    assert stats["reductions"] > 0 and answer_doc["open_questions"][0]["refs"] == ["U0001"]


def test_cache_version_does_not_match_after_model_or_template_changes():
    cache, stats = {}, {}
    def checkpoint(op, key, value):
        if op == "write":
            cache[key] = value
        return cache.get(key)
    for model, hint in [("model-1","周会"),("model-1","访谈"),("model-2","访谈")]:
        batches.generate(source(110), {}, "", "", hint, [], 2500,
                         lambda p,final: answer(["U0001"]) if final else facts(p), stats,
                         checkpoint=checkpoint, profile=model)
        assert stats["reused"] == 0


def test_tentative_and_confirmed_actions_are_processed_independently():
    rows = [{"text":"这个图我会发给你们。", "start": 11310}, {"text":"你们也可以试试。", "start": 12000}]
    data = dict(summary="还需要讨论。",key_points=[],
                decisions=[dict(text="架构图将发送给与会人员。",refs=["U0001"])],
                action_items=[dict(text="参会人负责试用。",refs=["U0002"])],open_questions=[])
    parsed=minutes.parse(json.dumps(data), rows, {}, {0,1}, compact=True)
    assert [x["refs"] for x in parsed["action_items"]] == [["U0001"]]
    assert not parsed["decisions"] and parsed["open_questions"][0]["refs"] == ["U0002"]


def test_presentation_in_meeting_and_later_delivery_are_distinct():
    rows = [dict(text="你先展示一下现有方案。", start=1000, end=3000),
            dict(text="我共享一下屏幕。", start=4000, end=6000)]
    draft=dict(summary="介绍了现有方案。", key_points=[], decisions=[], open_questions=[],
               action_items=[dict(text="展示现有方案。", refs=["U0001"])])
    assert not minutes.parse(json.dumps(draft), rows, {}, {0, 1})["action_items"]
    rows[0]["text"] = "请你下周展示一下现有方案。"
    assert minutes.parse(json.dumps(draft), rows, {}, {0, 1})["action_items"]


def test_preserve_direct_request_when_deadline_disputed():
    rows = [dict(text="月底前确认。",review={"reasons":["否定或范围"]}),dict(text="请大家先提交报告。")]
    draft=dict(summary="需要跟进。", key_points=[], decisions=[],open_questions=[],
               action_items=[dict(text="请大家先提交报告，月底前确认。",refs=["U0001","U0002"])])
    data=minutes.parse(json.dumps(draft), rows, {}, {0,1})
    assert data["action_items"][0]["refs"] == ["U0002"]
    assert "月底" not in data["action_items"][0]["text"]
    assert data["open_questions"][0]["review"]


async def test_repair_only_missing_polish_without_rewriting_final(monkeypatch, tmp_path):
    from unittest.mock import AsyncMock
    monkeypatch.setattr(storage, "DATA_DIR", tmp_path)
    mid = storage.create_live_meeting("恢复逐字稿")
    storage.save_raw(mid, {"sentences":[dict(start=i*60000,end=i*60000+4000,text=str(i),spk=0) for i in range(3)]})
    storage.save_summary(mid, "保留正式纪要")
    cfg=copy.deepcopy(main.config)
    cfg.llm.polish_chunk_minutes=1
    cfg.llm.mode="ollama"
    mock=Mock(side_effect=["第一段", TimeoutError("暂时不可用"), "第三段", "补回第二段"])
    monkeypatch.setattr(llm,"_chat",mock)
    monkeypatch.setattr(tasks,"_run_topics",AsyncMock())
    monkeypatch.setattr(tasks,"_run_summarize",AsyncMock())
    await tasks.retry_llm(mid,cfg,reuse_summary=True)
    assert mock.call_count==3 and storage.get_meeting_meta(mid)["polish_retry"]
    await tasks.resume_llm(mid,cfg,tasks.register_task(mid)["task_id"])
    restored=storage.get_meeting(mid)
    assert mock.call_count==4 and not restored["meta"]["polish_retry"]
    assert restored["summary"]=="保留正式纪要"
    assert restored["processed"]=="第一段\n\n---\n\n补回第二段\n\n---\n\n第三段"
    assert tasks._run_topics.await_count==1 and not tasks._run_summarize.await_count
