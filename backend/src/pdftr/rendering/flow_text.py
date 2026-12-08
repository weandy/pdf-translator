"""逐段阅读、链接与导出共用的可见码点协议。"""

import hashlib
import json
import re
from bisect import bisect_right
from dataclasses import dataclass
from typing import Literal

TEXT_PROTOCOL = "flow-text-v1"
FlowSide = Literal["source", "target"]

WHITESPACE_PATTERN = r"[\u0009-\u000D\u001C-\u0020\u0085\u00A0\u1680\u2000-\u200A\u2028\u2029\u202F\u205F\u3000\uFEFF]"
WHITESPACE = re.compile(WHITESPACE_PATTERN)
FORMULA = re.compile(r"<(m[0-9]+)/>")
RICH_TOKEN = re.compile(r"<(?:m[0-9]+/|/?(?:b|i|sup|sub))>")

_W = WHITESPACE_PATTERN
_D = "[0-9０-９]"
_SEP = "[.．\\-–]"
_ZH = "(?:附图|附表|算法|方案|图|表)"
_EN = (
    "(?:[Ff][Ii][Gg](?:[Uu][Rr][Ee])?|[Tt][Aa][Bb](?:[Ll][Ee])?|"
    "[Aa][Ll][Gg](?:[Oo][Rr][Ii][Tt][Hh][Mm])?|[Ss][Cc][Hh][Ee][Mm][Ee])"
)
_ARABIC = rf"(?:[A-Za-z]{_SEP}?)?{_D}+(?:{_SEP}{_D}+)*(?:[A-Za-z]|\([A-Za-z]\)|（[A-Za-z]）)?"
_ROMAN = "(?=[IVXLCDM])M{0,3}(?:CM|CD|D?C{0,3})(?:XC|XL|L?X{0,3})(?:IX|IV|V?I{0,3})"
CAPTION_NO = re.compile(
    rf"^{_W}*(?:{_ZH}{_W}*|{_EN}(?:[.．]{_W}*|{_W}+|(?=(?:[A-Za-z]{_SEP}?)?{_D})))"
    rf"(?:{_ARABIC}|{_ROMAN})(?![A-Za-z0-9０-９_]|{_SEP}{_D})[.:：．。]?"
)


@dataclass(frozen=True, slots=True)
class VisibleStream:
    compact: str
    formula_boundaries: tuple[int, ...]
    positions: tuple[int, ...] = ()  # 需要回写文本时，记录每个可见码点在富文本中的索引。

    def valid_range(self, start: int, end: int) -> bool:
        i = bisect_right(self.formula_boundaries, start)
        return 0 <= start < end <= len(self.compact) and (
            i == len(self.formula_boundaries) or end <= self.formula_boundaries[i]
        )


def compact_text(text: str) -> str:
    return WHITESPACE.sub("", text)


def visible_stream(raw_text: str, *, positions: bool = False) -> VisibleStream:
    """小写白名单标签与公式均无宽度，实体和组合字符按原始 Unicode 码点保留。"""
    pieces: list[str] = []
    boundaries: list[int] = []
    offsets: list[int] = []
    start = count = 0
    for match in RICH_TOKEN.finditer(raw_text):
        leaf = raw_text[start : match.start()]
        piece = compact_text(leaf)
        pieces.append(piece)
        count += len(piece)
        if positions:
            offsets.extend(start + i for i, ch in enumerate(leaf) if not WHITESPACE.fullmatch(ch))
        if match[0].endswith("/>") and (not boundaries or boundaries[-1] != count):
            boundaries.append(count)
        start = match.end()
    leaf = raw_text[start:]
    pieces.append(compact_text(leaf))
    if positions:
        offsets.extend(start + i for i, ch in enumerate(leaf) if not WHITESPACE.fullmatch(ch))
    return VisibleStream("".join(pieces), tuple(boundaries), tuple(offsets))


def caption_number(raw_text: str) -> str:
    prefix = FORMULA.split(raw_text, maxsplit=1)[0]
    match = CAPTION_NO.match(RICH_TOKEN.sub("", prefix))
    return match[0] if match else ""


def compute_render_key(job_id: str, content_version: int, node_id: str, side: FlowSide, raw_text: str) -> str:
    payload = json.dumps(
        [TEXT_PROTOCOL, job_id, content_version, node_id, side, raw_text], separators=(",", ":"), ensure_ascii=False
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]
