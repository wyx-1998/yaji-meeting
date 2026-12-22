"""会中只按录音时间切段。采集、模型调用、会后终稿各自推进。"""
import asyncio
import logging
import time

from app import llm, storage
from app.segments import MAX_INPUT, QUOTE_LIMIT, batches, fingerprint

log = logging.getLogger(__name__)
FILE = "live_segments.json"
INTERVALS = (0, 1, 3, 5)
_jobs = {}


def load(mid):
    return storage.load_json(mid, FILE) or []


def public(rows):
    return [{k: v for k, v in row.items() if k not in ("source", "attempts", "through_sentence", "fingerprint", "first", "stop")} for row in rows]


def _save(mid, rows):
    storage.save_json(mid, FILE, rows)


class Timeline:
    """按已确认句子的游标切段；失败的模型请求不回退游标，不重复投喂后续请求。"""
    def __init__(self, mid, interval=3):
        self.mid = mid
        self.interval = interval
        self.cursor = 0
        self.start_ms = 0
        self.retry_at = 0
        self.disk_retry_at = 0
        self.waiting = False

    def capture(self, snap, names, *, force=False):
        now = snap.duration_ms
        period = self.interval * 60000
        if not force and (not period or now < self.start_ms + period):
            return []
        if self.cursor == len(snap.sentences):
            if period:
                self.start_ms += (now - self.start_ms) // period * period
            return []
        # 以确认时的录音位置为边界。单句跨界时只归入一次，停录时接收引擎最后吐出的尾句。
        rows = load(self.mid)
        new = []
        parts = list(batches(snap.sentences, names, self.cursor))
        size = sum(len(source) for _, _, source, _ in parts)
        start, used = self.start_ms, 0
        for first, stop, source, whole in parts:
            used += len(source)
            end_ms = self.start_ms + (now - self.start_ms) * used // size
            row = {"id": len(rows) + len(new) + 1, "start_ms": start, "end_ms": end_ms,
                   "first": first, "stop": stop, "attempts": 0}
            if whole:
                row["fingerprint"] = fingerprint(snap.sentences[first:stop], names)
            if whole and stop == first + 1 and len(source) <= QUOTE_LIMIT:
                row.update(kind="quote", status="ready", topic="原话", points=[source])
            else:
                row.update(kind="summary", status="pending", source=source)
            new.append(row)
            start = end_ms
        if new:
            # 与本批所有片段一起原子保存。进程中断后只补尚未切段的字幕。
            new[-1]["through_sentence"] = len(snap.sentences)
            _save(self.mid, rows + new)
            self.waiting = any(r["status"] == "pending" for r in rows + new)
        self.start_ms = now
        self.cursor = len(snap.sentences)
        return public(new)


def recover_tail(mid, snap, names):
    rows = load(mid)
    timeline = Timeline(mid)
    if rows:
        timeline.cursor = rows[-1].get("through_sentence", 0)
        timeline.start_ms = rows[-1]["end_ms"]
    if timeline.cursor < len(snap.sentences) and timeline.start_ms <= snap.duration_ms:
        timeline.capture(snap, names, force=True)


def accept_supplements(mid, completed):
    """终稿已补过的待生成片段可直接展示，防止停录后再次请求。"""
    rows = load(mid)
    updates = {(i, key): result for i, key, result in completed}
    changed = False
    for row in rows:
        result = updates.get((row["id"], row.get("fingerprint")))
        if result and row["status"] == "pending":
            row.update(result, status="ready", attempts=row.get("attempts", 0)+1, via="supplement")
            row.pop("source", None)
            changed = True
    if changed:
        _save(mid, rows)


def running(mid):
    return mid in _jobs and not _jobs[mid].done()


def kick(mid, cfg, session=None, retry_id=None, *, newest_only=False):
    """每场最多一个模型请求。只自动处理新片段，失败后由用户选择是否补生成。"""
    if not cfg or running(mid):
        return False
    if session and (session.get("closed") or time.monotonic() < session["timeline"].retry_at):
        return False
    if not session and not (storage.meeting_dir(mid) / FILE).exists():
        return False

    async def send(row):
        if session and not session.get("closed") and session.get("send"):
            await session["send"]({"type": "live_segments", "segments": public([row])})

    async def worker():
        try:
            while True:
                if session and session.get("closed"):
                    return
                rows = load(mid)
                if retry_id is not None:
                    row = next((r for r in rows if r["id"] == retry_id and r.get("source")), None)
                else:
                    todo = [r for r in rows if r.get("source") and r["status"] == "pending"]
                    row = min(todo, key=lambda r: (r["attempts"], -r["id"]), default=None)
                if row is None:
                    if session:
                        session["timeline"].waiting = False
                    return
                await send(dict(row, status="generating"))
                try:
                    started = time.monotonic()
                    usage = {}
                    with llm.measure_usage(usage):
                        result = await asyncio.to_thread(llm.summarize_segment, row["source"], cfg)
                    if not result:
                        raise ValueError("分段小结内容为空")
                except Exception as exc:
                    result = None
                    log.warning("实时纪要第 %d 段未生成 (%s)", row["id"], type(exc).__name__)
                # 请求期间可能新增了别的片段。重读文件，永远不回写整份旧快照。
                rows = load(mid)
                current = next((r for r in rows if r["id"] == row["id"]), None)
                if not current or current.get("source") != row["source"]:
                    return
                current["attempts"] += 1
                current.setdefault("usage", []).append(usage)
                if result:
                    current.update(result, status="ready")
                    current.pop("source")
                else:
                    current.update(status="failed", points=[current["source"]])
                _save(mid, rows)
                log.info("第 %d 段实时小结 %s，输入 %d 字，耗时 %.1fs",
                         current["id"], current["status"], len(row["source"]), time.monotonic() - started)
                await send(current)
                if retry_id is not None or newest_only:
                    return
                if not any(r.get("status") == "pending" for r in rows):
                    if session:
                        session["timeline"].waiting = False
                    return
                await asyncio.sleep(1)
        except Exception:
            if session:
                session["timeline"].retry_at = time.monotonic() + 60
            log.exception("分段小结队列异常，保留未完成片段")
        finally:
            _jobs.pop(mid, None)

    _jobs[mid] = asyncio.create_task(worker())
    return True


async def finish_current(mid):
    """停录立即保存音频。等已有请求退出后再交给终稿，避免线程取消后继续占用模型。"""
    job = _jobs.get(mid)
    if job:
        await asyncio.shield(job)
