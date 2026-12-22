"""实时稿与精转稿按录音时间对齐。仅生成本场有效稿，不改写识别原件。"""
from collections import defaultdict
import re
import unicodedata

from app import storage

LIVE = "raw_live.json"
REFINED = "raw_refined.json"
_ABBR = re.compile(r"(?<![a-zA-Z0-9])(?:[A-Za-z][ \t]+){1,9}[A-Za-z](?![a-zA-Z0-9])")
_ENGLISH = re.compile(r"[A-Za-z][A-Za-z0-9._-]*")
_QUANTITY = re.compile(
    r"(?:[-+]?\d+(?:[,，]\d{3})*(?:\.\d+)*|[零〇一二两三四五六七八九十百千万亿点]+(?=[元个家万亿年月日号人台天份%]))"
    r"(?:万|千|亿)?(?:美元|元|家|个|台|人|次|年|月|日|号|天|分钟|小时|%|吨|公里)?"
    r"|(?:周|星期)[一二三四五六日天]|今天|明天|后天|下班前"
)
_POLARITY = re.compile(r"不超过|至少|至多|不得|取消|否决|撤回|暂停|暂缓|推迟|改为|仅限|只有|不|未|没有|别")


def prepare(sentences, prefix):
    return [dict(s, utterance_id=s.get("utterance_id") or f"{prefix}{i+1}",
                 revision=s.get("revision", 0)) for i, s in enumerate(sentences)]


def save_live(mid, sentences):
    raw = {"text": "".join(s["text"] for s in sentences),
           "sentences": prepare(sentences, "L"), "spk_count": 0}
    storage.save_json(mid, LIVE, raw)
    storage.save_raw(mid, raw)


def normalize_terms(text, terms):
    """词库中拼写唯一且确为分隔字母时才规范，绝不靠相似读音替换。"""
    candidates = defaultdict(set)
    for term in terms:
        if re.fullmatch("[a-zA-Z]{2,10}", term):
            candidates[term.lower()].add(term)

    def match(m):
        forms = candidates["".join(m[0].split()).lower()]
        return next(iter(forms)) if len(forms) == 1 else m[0]
    return _ABBR.sub(match, text)


def _risks(before, after, terms):
    def values(s):
        s = unicodedata.normalize("NFKC", s)
        return (
            [n.replace(",", "") for n in _QUANTITY.findall(s)],
            _POLARITY.findall(s),
            [w.lower().rstrip(".") for w in _ENGLISH.findall(s)],
            sorted(t for t in terms if len(t) >= 2 and t in s),
        )
    labels = ("数字、单位或时间", "否定或范围", "英文术语", "人名或常用词")
    return [key for key, a, b in zip(labels, values(before), values(after)) if a != b]


def _interval(s):
    start = s.get("start") or 0
    return start, max(start + 1, s.get("end") or 0)


def segment_cuts(live, segments):
    """小结只提示分批边界，用实时原句的录音结束位置，跳过索引已失效的旧记录。"""
    return sorted({live[stop-1]["end"] for seg in segments
                   if seg.get("status") == "ready" and isinstance(stop := seg.get("stop"), int)
                   and 0 < stop <= len(live) and isinstance(live[stop-1].get("end"), int)})


def _align(old, new):
    """扫描两条时间线，以较短句过半重叠为边。合并连通的拆句和并句。"""
    parent = list(range(len(old) + len(new)))

    def root(k):
        while parent[k] != k:
            parent[k] = parent[parent[k]]
            k = parent[k]
        return k

    cursor = 0
    for i, prior in enumerate(old):
        start, end = _interval(prior)
        while cursor < len(new) and _interval(new[cursor])[1] <= start:
            cursor += 1
        for j in range(cursor, len(new)):
            a, b = _interval(new[j])
            if a >= end:
                break
            overlap = min(b, end) - max(a, start)
            if 2 * overlap >= min(end-start, b-a):
                parent[root(len(old)+j)] = root(i)
    groups = defaultdict(lambda: ([], []))
    for i, row in enumerate(old):
        groups[root(i)][0].append(row)
    for j, row in enumerate(new):
        groups[root(len(old)+j)][1].append(row)
    return list(groups.values())


def reconcile(current, refined, names, terms):
    old = prepare(current.get("sentences") or [], "L")
    new = prepare([s for s in refined["sentences"] if (s.get("text") or "").strip()], "R")
    for row in new:
        normalized = normalize_terms(row["text"], terms)
        if normalized != row["text"]:
            row.update(text=normalized, normalized=True)
    terms = set(terms) | {v for v in names.values() if isinstance(v, str)}
    pairs = _align(old, new)
    forward, reverse = defaultdict(set), defaultdict(set)
    for left, right in pairs:
        for a in left:
            for b in right:
                forward[a.get("spk")].add(b.get("spk"))
                reverse[b.get("spk")].add(a.get("spk"))
    # 两次聚类的编号独立。仅双向唯一对应时传递名字。
    mapping = {}
    resulting_names = {}
    for original, targets in forward.items():
        if len(targets) == 1:
            target = next(iter(targets))
            if original is not None and target is not None and len(reverse[target]) == 1:
                mapping[original] = target
                if names.get(str(original)):
                    resulting_names[str(target)] = names[str(original)]
    count = max([refined.get("spk_count") or 0] + [s.get("spk", 0)+1 for s in new])
    effective = []
    for left, right in pairs:
        manual = any(s.get("manual") or s.get("speaker_manual") for s in left)
        keep = manual or not right
        a = "".join(s["text"] for s in left)
        b = "".join(s["text"] for s in right)
        reasons = []
        if not right:
            reasons = ["会后识别缺段，保留实时原话"]
        elif manual:
            if len(left) != 1 or len(right) != 1:
                reasons = ["人工更正与会后断句无法逐句对应，保留更正"]
        elif left:
            reasons = _risks(normalize_terms(a, terms), b, terms)
            if any(names.get(str(s.get("spk"))) and s.get("spk") not in mapping for s in left):
                reasons.append("发言人归属")
        for row in left if keep else right:
            if keep:
                original = row.get("spk", 0)
                if original not in mapping:
                    mapping[original] = count
                    count += 1
                    if names.get(str(original)):
                        resulting_names[str(mapping[original])] = names[str(original)]
                row["spk"] = mapping[original]
            if reasons:
                row["review"] = {"reasons": reasons, "other": b if keep else a,
                                 "source": "会后识别" if keep else "实时原话"}
            effective.append(row)
    effective.sort(key=lambda s: _interval(s))
    raw = dict(refined, sentences=effective, text="".join(s["text"] for s in effective), spk_count=count)
    return raw, resulting_names



def remap_notes(mid, old, new):
    """精转拆并句后按原录音重定位。无法唯一匹配时保留笔记，解除错误的句号关联。"""
    notes = storage.load_notes(mid)
    changed = False
    for note in notes:
        index = (note.get("anchor") or {}).get("idx")
        if not isinstance(index, int) or not 0 <= index < len(old):
            continue
        start, end = _interval(old[index])
        matches = []
        for i, row in enumerate(new):
            a, b = _interval(row)
            if min(end, b) > max(start, a):
                matches.append((min(end, b)-max(start, a), i))
        matches.sort(reverse=True)
        if matches and (len(matches) == 1 or matches[0][0] > matches[1][0]):
            note["anchor"] = {"type": "sentence", "idx": matches[0][1]}
        else:
            note["anchor"] = None
        changed = True
    if changed:
        storage.save_notes(mid, notes)
