"""字幕断句和长文本分段共用的不可拆区间。"""
import re

MARKS = "。！？.?!,，;；、：:"
_PROTECTED = re.compile(
    r"[+-]?(?:\d{1,3}(?:[,，]\d{3})+|\d+)(?:\.\d+)*(?:\s*(?:万|亿|千)?(?:元|美元|个|家|年|月|日|号|天|%|％|吨|公里|小时|分钟|秒|[a-zA-Z]+))?"
    r"|[a-zA-Z][a-zA-Z0-9]*(?:[._/-][a-zA-Z0-9]+)*"
    r"|(?:周|星期)[一二三四五六日天]"
)


_PHRASE = re.compile(
    r"(?:[A-Z] ){1,7}[A-Z](?![A-Za-z])"
    r"|(?:不超过|不得|不要|不能|取消|没有|暂不|尚未|不|未|别|如果|除非)[^\s，。！？,!?]{1,2}"
)


def protected_edges(text, terms=()):
    """位置 i 表示 text[:i] 和 text[i:] 之间的边界。"""
    edges = set()
    # 否定与数值可以重叠，比如“不超过3.5万元”。
    for pattern in (_PROTECTED, _PHRASE):
        for match in pattern.finditer(text):
            edges.update(range(match.start() + 1, match.end()))
    for term in terms:
        if len(term) < 2:
            continue
        for match in re.finditer(re.escape(term), text, re.I):
            edges.update(range(match.start() + 1, match.end()))
    return edges


def split_safe(text, limit):
    if len(text) <= limit:
        return [text] if text else []
    edges = protected_edges(text)
    chunks = []
    start = 0
    while start + limit < len(text):
        stop = start + limit
        safe = [i for i in range(stop, start, -1) if i not in edges]
        # 无分隔符的超长单词仍须服从硬预算。
        end = next((i for i in safe if i >= start + limit // 2 and
                    text[i-1] in MARKS + "\n "), safe[0] if safe else stop)
        chunks.append(text[start:end])
        start = end
    chunks.append(text[start:])
    return chunks


def punctuation_edits(raw, candidate):
    """只取插入的标点。ct-punc 会调整英文句首大小写和空格，原文仍逐字保留。"""
    edits = {}
    i = 0
    for ch in candidate:
        if ch.isspace():
            continue
        while i < len(raw) and raw[i].isspace():
            i += 1
        if i < len(raw) and (raw[i] == ch or (
                raw[i].isascii() and ch.isascii() and raw[i].lower() == ch.lower())):
            i += 1
        elif ch in MARKS and i:
            edits[i] = ch
        else:
            return {}
    return {} if raw[i:].strip() else edits
