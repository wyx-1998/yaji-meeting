"""按已确认发言组织轻量小结，复用前核对同一段发言及说话人。"""
import hashlib
import json

from app.text_units import split_safe

MAX_INPUT = 3600
QUOTE_LIMIT = 40


def speaker(sentence, names):
    return str(names.get(str(sentence.get("spk"))) or sentence.get("spk_label") or "").strip()


def line(sentence, names):
    text = (sentence.get("text") or "").strip()
    name = speaker(sentence, names)
    return f"{name}：{text}" if name and text else text


def fingerprint(sentences, names):
    # 离线时间校正不改变要点。发言文本、身份、顺序、人工版本有变则失效。
    keys = [(line(s, names), s.get("spk"), s.get("revision", 0), bool(s.get("review"))) for s in sentences]
    return hashlib.sha256(json.dumps(keys, ensure_ascii=False).encode()).hexdigest()


def batches(sentences, names, start=0, stop=None):
    """生成左闭右开的原句范围。跨片的超长单句不单独缓存成整句。"""
    first = start
    lines = []
    size = 0
    stop = len(sentences) if stop is None else stop
    for i in range(start, stop):
        text = line(sentences[i], names)
        if not text:
            continue
        if lines and size + 1 + len(text) > MAX_INPUT:
            yield first, i, "\n".join(lines), True
            first, lines, size = i, [], 0
        if len(text) > MAX_INPUT:
            for part in split_safe(text, MAX_INPUT):
                yield i, i + 1, part, False
            first = i + 1
        else:
            size += len(text) + bool(lines)
            lines.append(text)
    if lines:
        yield first, stop, "\n".join(lines), True
