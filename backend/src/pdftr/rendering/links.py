"""PDF 里的链接（引用跳转、图表与章节跳转、网址）在译文中的位置。

去字背景页会把译文块里的链接一起删掉（实测 ResNet 288 个只剩 27 个），双语对照拼页更是一个不剩。
译文的位置和原文不同，不能把链接框原样放回：先取每个链接覆盖的原文字（如“[22,”里的 22、网址），
在这一块的译文里找到对应文字，再在它实际画出来的位置加链接（网页阅读器同样按这段文字加链接）。

匹配都在“紧凑文本”上做：去掉公式占位符、格式标签与所有空白（排版器把空格变成字距，不画出来）。
"""

import re
from bisect import bisect_left
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path
from urllib.parse import urlsplit

import pymupdf
from pydantic import BaseModel

from pdftr.domain.geometry import Rect
from pdftr.domain.ir import Block, Document
from pdftr.domain.reflow import FlowContent, TextNode, valid_box
from pdftr.pdf_geometry import named_destination_point, rect_coords
from pdftr.rendering.flow_text import (
    RICH_TOKEN,
    WHITESPACE,
    WHITESPACE_PATTERN,
    FlowSide,
    compact_text,
    compute_render_key,
    visible_stream,
)

VERSION = 15
_COMPACT_TOKEN = re.compile(rf"<m[0-9]+/>|<(/?)(sup)>|</?(?:sub|b|i)>|{WHITESPACE_PATTERN}|[\s\S]")
_EDGE = " \t\n[]()（）【】,，;；:：.–—-−∗*†‡\u200b\ufeff"
_NUMBER_ID = r"\d+(?:[.\-–]\d+)*[a-z]?"
_NUMBER = re.compile(_NUMBER_ID, re.I)
_EQUATION_ANCHOR = re.compile(r"[（(](\d+(?:\.\d+)*[a-z]?)[）)]")
_ET_AL = re.compile(r"([A-Z][A-Za-z'’\-]+(?:\s+[A-Z][A-Za-z'’\-]+)*)\s+et\s+al\.?")
_SUBFIGURE = re.compile(r"(\d+(?:[.-]\d+)*)[（(]([A-Za-z])[）)]")
_URI_HOST = re.compile(r"https?://([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)/[^/?#]", re.I)
_URI_END = re.compile(r"[.,;:!?)}\]]*(?:$|[\s。，、；：！？）】])")
_REF_LABELS = {
    "table tab": "表",
    "figure fig": "图",
    "section sec sect subsection subsubsection chapter": "节 章",
    "algorithm alg": "算法",
    "equation eq": "公式 方程 式",
    "appendix app": "附录",
    "theorem thm": "定理",
    "lemma": "引理",
    "proposition prop": "命题",
    "definition def": "定义",
    "corollary cor": "推论",
    "example ex": "例",
}
_REF_NAMES = {
    name: english.split()[0] for english, chinese in _REF_LABELS.items() for name in (english + " " + chinese).split()
}
_REF_WORDS = "|".join(name for name in _REF_NAMES if name.isascii())
_REF_PREFIX = re.compile(
    rf"(?:(?a:\b(?P<en>{_REF_WORDS})s?\.?)|(?P<zh>{'|'.join(n for n in _REF_NAMES if not n.isascii())}))"
    r"\s*(?:[（(]\s*)?$",
    re.I,
)
_REF_SUFFIX = re.compile(r"\s*[章节]")
_REF_CLOSE = re.compile(r"\s*[)）]")
_REF_NUMBER_TAIL = re.compile(r"[A-Za-z0-9]|[.–-]\d")
_SQUARE_BRACKETS = re.compile(r"[\[\]［］]")
_PARENTHESES = re.compile(r"[()（）]")
_REFERENCE_ID = rf"{_NUMBER_ID}|[A-Z](?:\.\d+)*"
_REF_SERIES = re.compile(
    rf"(?<![\d.])(?:[（(]?\s*(?:{_REFERENCE_ID})\s*[）)]?(?:\s*[,，、]\s*|\s+(?:and|or|to)\s+|\s*[和与及至–—]\s*))+$",
    re.I,
)
_SUBFIGURE_LETTER = re.compile(r"[a-z](?![A-Za-z0-9])", re.I)
_REF_ANCHOR = re.compile(rf"({_REF_WORDS})s?\.?[（(]?({_REFERENCE_ID})", re.I)
_LABELS = "图表节式算法附录定理引理推论定义章例"  # 中文译文里图表、章节编号前面的字
SKIP_DESTS = ("page",)  # 页码跳转：编号很短，译文里容易配错，不加
_FOOTNOTE_DESTS = frozenset({"Hfootnote", "footnote"})  # 脚注仅在 <sup> 上标区间内精准匹配 1-2 位编号
_CITE_DEST = re.compile(r"^(?:cite|cit|bib|ref)", re.I)  # LaTeX 的 cite.xxx，出版社排版的 CIT0032、bib12 等
_CITE_ID = r"\d+(?:[-–−]\d+)?"
_CITE_NUMBERS = rf"\s*{_CITE_ID}(?:\s*[,，、]\s*{_CITE_ID})*\s*"
_SQUARE_CITE = rf"\[{_CITE_NUMBERS}\]|［{_CITE_NUMBERS}］"
_SOURCE_CITE_GROUP = re.compile(rf"{_SQUARE_CITE}|\({_CITE_NUMBERS}\)|（{_CITE_NUMBERS}）")
# 同一组还可能带图表定位（如 [18, Fig. 3]），只匹配开头的文献编号。
_SQUARE_CITE_PREFIX = re.compile(rf"[\[［]{_CITE_NUMBERS}(?=(?:[,，、;；][^\[\]［］]*)?[\]］])")
_CITE_PREFIX = re.compile(
    r"(?:参考文献|文献(?:第)?|(?<![A-Za-z])refs?\.?)"
    r"[\s:：#]*"
    r"(?:\d+[a-z]?(?:[\s,，、;；\-–—~]|和|与|及|至|and)+)*$",
    re.I,
)
WHOLE_BLOCK = 0.6  # 链接框占块面积超过这个比例，视为整块都是链接（封面上的按钮、标题链接）


class PdfLink(BaseModel):
    page: int  # 原文链接所在页，重定位后仍保留给原文侧使用
    rect: Rect
    uri: str = ""
    dest_page: int | None = None
    dest_x: float = 0.0  # 目标位置横坐标（MuPDF 左上原点坐标系），供 insert_link 直接使用
    dest_y: float = 0.0  # 目标位置纵坐标（MuPDF 左上原点坐标系，与 dest_top 同口径，供 insert_link 直接使用）
    dest_top: float = 0.0  # 目标位置离页面顶部的距离（MuPDF 左上原点坐标系，网页阅读器滚动与 PDF 导出共用）
    anchor: str = ""  # 原文里链接覆盖的文字
    kind: str = ""  # 命名跳转的类型（cite、figure、section…），没有时为空
    block_id: str | None = None  # 落在哪个译文块里；None 表示在译文块外，原位置不变
    source_block_id: str | None = None  # 同页全量原文块，后续译文重定位不改写。
    annotation_order: int = 0
    anchor_count: int = 0
    anchor_index: int | None = None
    prefix: str = ""
    suffix: str = ""
    whole: bool = False  # 链接覆盖了整块：译文里找不到对应文字时，给整块译文加链接
    text: str = ""  # 译文里对应的紧凑文字；找不到时为空，译文里不加这个链接
    nth: int = 0  # 是这一块紧凑译文里第几处 text（从 0 起）

    def translated_page(self, block_pages: Mapping[str, int]) -> int:
        return self.page if self.block_id is None else block_pages.get(self.block_id, self.page)


def compact(text: str) -> str:
    return compact_text(RICH_TOKEN.sub("", text))


def _prepare_text(text: str) -> tuple[str, list[tuple[int, int]], str, list[int]]:
    """上标区间使用紧凑坐标；offsets 将紧凑坐标映射回保留词间空白的文本。"""
    out: list[str] = []
    spaced: list[str] = []
    offsets: list[int] = []
    sup_ranges: list[tuple[int, int]] = []
    depth = 0
    sup_start: int | None = None
    for match in _COMPACT_TOKEN.finditer(text):
        token = match[0]
        if match[2] == "sup":
            if match[1]:
                if depth > 0:
                    depth -= 1
                    if depth == 0 and sup_start is not None:
                        if len(out) > sup_start:
                            sup_ranges.append((sup_start, len(out)))
                        sup_start = None
            else:
                if depth == 0:
                    sup_start = len(out)
                depth += 1
        elif WHITESPACE.fullmatch(token) or token.startswith("<m"):
            spaced.append(" ")
        elif token.startswith("<") and token.endswith(">"):
            continue
        else:
            offsets.append(len(spaced))
            spaced.append(token)
            out.append(token)
    if depth > 0 and sup_start is not None and len(out) > sup_start:
        sup_ranges.append((sup_start, len(out)))
    return "".join(out), sup_ranges, "".join(spaced), offsets


_Box = tuple[float, float, float, float]
_TextLine = tuple[_Box, list[tuple[_Box, str, bool]]]


def _overlaps(a: _Box, b: _Box) -> bool:
    return a[0] < b[2] and a[1] < b[3] and a[2] > b[0] and a[3] > b[1]


def _char_overlap(area: _Box, box: _Box) -> tuple[bool, float, float]:
    """扁框自适应垂直重叠：保护 1pt 高上标注释框，同时剔除正常高链接框擦到的邻行字符。"""
    if not _overlaps(area, box):
        return False, 0.0, 0.0
    v_ov = min(area[3], box[3]) - max(area[1], box[1])
    if v_ov <= 0:
        return False, 0.0, 0.0
    rect_h = area[3] - area[1]
    char_h = box[3] - box[1]
    if rect_h <= 0 or char_h <= 0:
        return True, 1.0, v_ov
    min_h = min(char_h, rect_h)
    if v_ov < 0.35 * min_h:
        return False, 0.0, 0.0
    if rect_h >= 0.5 * char_h and v_ov < 0.35 * char_h:
        return False, 0.0, 0.0
    return True, v_ov / min_h, v_ov


def _covers_char_x(area: _Box, box: _Box) -> bool:
    """过滤正常宽框擦到的邻字，同时保留刻意只覆盖部分字宽的窄框。"""
    overlap = min(area[2], box[2]) - max(area[0], box[0])
    return overlap >= min(0.2 * (box[2] - box[0]), 0.45 * (area[2] - area[0]))


def _overlap_area(a: pymupdf.Rect, b: Rect) -> float:
    """链接框与文字块的交集面积；长 URL 跨出块边界时仍可找到主要所属块。"""
    return max(0.0, min(a.x1, b.x1) - max(a.x0, b.x0)) * max(0.0, min(a.y1, b.y1) - max(a.y0, b.y0))


def _text_lines(textpage: pymupdf.TextPage, rotation: pymupdf.Matrix | None = None) -> list[_TextLine]:
    """保留 PDF 原始行序与字符框；一次跨越 MuPDF 边界，后续链接只比较数值。"""
    lines: list[_TextLine] = []
    for block in textpage.extractRAWDICT()["blocks"]:
        if block["type"] != 0:
            continue
        for line in block["lines"]:
            chars = [
                (
                    rect_coords(pymupdf.Rect(char["bbox"]) * rotation) if rotation is not None else char["bbox"],
                    char["c"],
                    bool(span["flags"] & pymupdf.TEXT_FONT_SUPERSCRIPT),
                )
                for span in line["spans"]
                for char in span["chars"]
            ]
            if not chars:
                continue
            # 用实际字符框的并集过滤，避免行框与字形框略有差异时漏掉边缘字符。
            bounds = (
                min(box[0] for box, _, _ in chars),
                min(box[1] for box, _, _ in chars),
                max(box[2] for box, _, _ in chars),
                max(box[3] for box, _, _ in chars),
            )
            lines.append((bounds, chars))
    return lines


def _link_anchor(lines: list[_TextLine], rect: pymupdf.Rect) -> str:
    """按自适应垂直重叠选字，并在单行链接框跨视觉行擦边时只保留重叠率最高的主视觉行。"""
    area = (rect.x0, rect.y0, rect.x1, rect.y1)
    rect_h = area[3] - area[1]
    rows: list[tuple[str, float, float, float, float]] = []  # (text, y0, y1, avg_ratio, max_v_ov)
    for bounds, chars in lines:
        if not _overlaps(area, bounds):
            continue
        hits: list[tuple[_Box, str, float, float]] = []
        for box, ch, _ in chars:
            ok, ratio, v_ov = _char_overlap(area, box)
            if ok and _covers_char_x(area, box):
                hits.append((box, ch, ratio, v_ov))
        if not hits:
            continue
        text = "".join(ch for _, ch, _, _ in hits)
        if not text:
            continue
        visible = [h for h in hits if not h[1].isspace()] or hits
        y0 = min(b[1] for b, _, _, _ in visible)
        y1 = max(b[3] for b, _, _, _ in visible)
        avg_ratio = sum(r for _, _, r, _ in visible) / len(visible)
        max_v_ov = max(v for _, _, _, v in visible)
        rows.append((text, y0, y1, avg_ratio, max_v_ov))
    if not rows:
        return ""
    if len(rows) == 1:
        return rows[0][0].strip()

    # 将垂直中心接近的原始行（如同视觉行里的正文与上标）归为同一视觉行组。
    groups: list[list[tuple[str, float, float, float, float]]] = []
    for row in rows:
        _, y0, y1, _, _ = row
        cy, h = (y0 + y1) / 2, max(y1 - y0, 1e-6)
        for group in groups:
            gy0 = min(item[1] for item in group)
            gy1 = max(item[2] for item in group)
            gcy, gh = (gy0 + gy1) / 2, max(gy1 - gy0, 1e-6)
            # 首字下沉或浮动大字的字体框很高，不能用它把邻行锚点并到一起。
            if abs(cy - gcy) < 0.6 * min(max(h, gh), 2 * min(h, gh)):
                group.append(row)
                break
        else:
            groups.append([row])

    if len(groups) == 1:
        return "\n".join(item[0] for item in groups[0]).strip()

    stats = [
        (
            sum(item[3] for item in group) / len(group),
            max(item[4] for item in group),
            max(item[2] for item in group) - min(item[1] for item in group),
            group,
        )
        for group in groups
    ]
    best_ratio, _, best_h, best_group = max(stats, key=lambda s: (s[0], s[1]))
    if rect_h <= 1.6 * max(best_h, 1e-6):
        chosen = [best_group]
    else:
        chosen = [group for ratio, _, _, group in stats if ratio >= 0.6 * best_ratio]
    return "\n".join(item[0] for group in chosen for item in group).strip()


def _source_numbered_citation(
    lines: list[_TextLine], rect: pymupdf.Rect, number: str, *, square_only: bool = False
) -> bool:
    """只用注释框实际覆盖的数字判断，括号和逗号可以在框外。"""
    area = (rect.x0, rect.y0, rect.x1, rect.y1)
    for bounds, chars in lines:
        if not _overlaps(area, bounds):
            continue
        text = "".join(ch for _, ch, _ in chars)
        for start in _numbers(text, number):
            end = start + len(number)
            digits = chars[start:end]
            if not all(_char_overlap(area, box)[0] for box, _, _ in digits):
                continue
            groups = _SQUARE_CITE_PREFIX if square_only else _SOURCE_CITE_GROUP
            if (not square_only and all(sup for _, _, sup in digits)) or any(
                match.start() < start and end <= match.end() for match in groups.finditer(text)
            ):
                return True
    return False


def _reference_prefix(text: str, end: int) -> tuple[str, int] | None:
    match = _REF_PREFIX.search(text, 0, end)
    return (_REF_NAMES[(match["en"] or match["zh"]).casefold()], match.start()) if match else None


def _source_reference_kind(lines: list[_TextLine], rect: pymupdf.Rect, number: str) -> str:
    """有的链接框只覆盖数字，引用类别须从同一原生行的邻字确认。"""
    area = (rect.x0, rect.y0, rect.x1, rect.y1)
    kinds: set[str] = set()
    for bounds, chars in lines:
        if not _overlaps(area, bounds):
            continue
        text = "".join(ch for _, ch, _ in chars)
        for start in _numbers(text, number):
            end = start + len(number)
            if not all(
                not sup and _char_overlap(area, box)[0] and _covers_char_x(area, box)
                for box, _, sup in chars[start:end]
            ):
                continue
            if label := _label_at(text, start, end):
                kinds.add(label[0])
    return next(iter(kinds)) if len(kinds) == 1 else ""


def allowed_uri(uri: str) -> str | None:
    if not uri or any(ord(ch) < 32 or ord(ch) == 127 for ch in uri):
        return None
    try:
        url = urlsplit(uri)
        if (url.scheme in ("http", "https") and url.hostname) or (url.scheme == "mailto" and url.path):
            return uri
    except ValueError:
        pass
    return None


def _source_owner(area: pymupdf.Rect, lines: Sequence[_TextLine], blocks: Sequence[Block]) -> Block | None:
    box = (area.x0, area.y0, area.x1, area.y1)
    hits = [
        ((x0 + x1) / 2, (y0 + y1) / 2)
        for bounds, chars in lines
        if _overlaps(box, bounds)
        for (x0, y0, x1, y1), ch, _ in chars
        if not WHITESPACE.fullmatch(ch)
        and _char_overlap(box, (x0, y0, x1, y1))[0]
        and _covers_char_x(box, (x0, y0, x1, y1))
    ]
    return max(
        blocks,
        key=lambda b: (
            sum(b.bbox.contains_point(x, y, tol=0.5) for x, y in hits),
            _overlap_area(area, b.bbox),
            -b.bbox.area,
        ),
        default=None,
    )


def _block_chars(lines: Sequence[_TextLine], box: Rect) -> list[tuple[_Box, str]]:
    area = (box.x0, box.y0, box.x1, box.y1)
    return [
        (glyph, ch)
        for bounds, chars in lines
        if _overlaps(area, bounds)
        for glyph, ch, _ in chars
        if not WHITESPACE.fullmatch(ch)
        and box.contains_point((glyph[0] + glyph[2]) / 2, (glyph[1] + glyph[3]) / 2, tol=0.5)
    ]


def _anchor_evidence(link: PdfLink, chars: Sequence[tuple[_Box, str]]) -> None:
    needle = compact_text(link.anchor)
    text = "".join(ch for _, ch in chars)
    starts = occurrences(text, needle)
    link.anchor_count = len(starts)
    if not starts:
        return
    rect = link.rect
    area = (rect.x0, rect.y0, rect.x1, rect.y1)
    hits = [
        sum(_char_overlap(area, box)[0] and _covers_char_x(area, box) for box, _ in chars[p : p + len(needle)])
        for p in starts
    ]
    best = max(hits)
    if best and hits.count(best) == 1:
        i = hits.index(best)
        start, end = starts[i], starts[i] + len(needle)
        link.anchor_index = i
        link.prefix = text[max(0, start - 20) : start]
        link.suffix = text[end : end + 20]


def extract_links(pdf: Path, doc: Document, translated: Iterable[str]) -> list[PdfLink]:
    """读出原文 PDF 的全部链接；translated：被替换成译文的块 id（这些块里的链接要在译文里重新定位）。"""
    ids = set(translated)
    by_page = {p.index: [b for b in p.blocks if valid_box(b.bbox)] for p in doc.pages}
    out: list[PdfLink] = []
    with pymupdf.open(pdf) as src:
        for page_no in range(len(src)):
            page = src[page_no]
            lines = None
            source_chars: dict[str, list[tuple[_Box, str]]] = {}
            for annotation_order, raw in enumerate(page.get_links()):
                if raw["kind"] not in (pymupdf.LINK_URI, pymupdf.LINK_GOTO, pymupdf.LINK_NAMED):
                    continue
                uri = allowed_uri(raw.get("uri") or "") if raw["kind"] == pymupdf.LINK_URI else None
                if raw["kind"] == pymupdf.LINK_URI and uri is None:
                    continue
                if raw["kind"] != pymupdf.LINK_URI and (
                    raw.get("page", -1) is None or not 0 <= raw.get("page", -1) < len(src)
                ):
                    continue  # 打开文件、启动程序等其他链接不保留，也无需解析页面文字
                if lines is None:
                    # PyMuPDF 的 get_textbox 会逐链接跨 C/Python 遍历整页字符，缓存字符框后复用相同选字规则。
                    lines = _text_lines(page.get_textpage(), page.rotation_matrix if page.rotation else None)
                r = raw["from"]
                kind = (raw.get("nameddest") or "").split(".")[0]
                anchor = _link_anchor(lines, r)
                core = compact(anchor).strip(_EDGE)
                if _CITE_DEST.match(kind) or (
                    core.isdecimal() and kind.casefold() == f"r{core}" and _source_numbered_citation(lines, r, core)
                ) or (
                    not kind and raw["kind"] == pymupdf.LINK_GOTO and re.fullmatch(_CITE_ID, core)
                    and (_SQUARE_BRACKETS.search(anchor) or _source_numbered_citation(lines, r, core, square_only=True))
                ):  # fmt: skip
                    kind = "cite"
                elif (
                    raw["kind"] != pymupdf.LINK_URI
                    and kind.casefold() not in _REF_NAMES
                    and kind not in SKIP_DESTS
                    and kind not in _FOOTNOTE_DESTS
                    and _NUMBER.fullmatch(core)
                ):
                    kind = _source_reference_kind(lines, r, core) or kind
                link = PdfLink(page=page_no, rect=Rect(x0=r.x0, y0=r.y0, x1=r.x1, y1=r.y1),
                               anchor=anchor, kind=kind, annotation_order=annotation_order)  # fmt: skip
                if uri is not None:
                    link.uri = uri
                else:
                    dest_page = src[raw["page"]]
                    to = raw.get("to")
                    if to is None:
                        top_pt = pymupdf.Point(0.0, 0.0)
                    elif raw["kind"] == pymupdf.LINK_NAMED:
                        top_pt = named_destination_point(dest_page, to)
                    else:
                        # LINK_GOTO 已处于可视页坐标。
                        top_pt = to
                    link.dest_page = raw["page"]
                    link.dest_x = max(top_pt.x, 0.0)
                    link.dest_top = max(top_pt.y, 0.0)
                    link.dest_y = link.dest_top
                candidates = [b for b in by_page.get(page_no, ()) if _overlap_area(r, b.bbox) > 0]
                source = _source_owner(r, lines, candidates)
                if source is not None:
                    link.source_block_id = source.id
                    if source.id not in source_chars:
                        source_chars[source.id] = _block_chars(lines, source.bbox)
                    _anchor_evidence(link, source_chars[source.id])
                owner = max(
                    (b for b in candidates if b.id in ids), key=lambda b: _overlap_area(r, b.bbox), default=None
                )
                link.block_id = owner.id if owner else None
                if owner is not None:
                    area = max(owner.bbox.width * owner.bbox.height, 1e-6)
                    link.whole = (r.width * r.height) / area >= WHOLE_BLOCK
                out.append(link)
    return out


def occurrences(text: str, needle: str) -> list[int]:
    out, i = [], text.find(needle)
    while i >= 0 and needle:
        out.append(i)
        i = text.find(needle, i + 1)
    return out


def _numbers(text: str, number: str) -> list[int]:
    """text 里作为完整编号出现的 number：前后不紧挨数字，也不是小数的一部分（“et al.2026”里的句点不算）。"""
    pat = re.compile(rf"(?<!\d)(?<!\d\.){re.escape(number)}(?!\d|\.\d)")
    return [m.start() for m in pat.finditer(text)]


def _number_positions(text: str, number: str, sup_ranges: Sequence[tuple[int, int]]) -> list[int]:
    # 上标与正文紧贴时也各自成号，例如 2.2.<sup>5</sup> 不能当作 2.2.5。
    boundaries = [0, *(p for bounds in sup_ranges for p in bounds), len(text)]
    return [lo + p for lo, hi in pairwise(boundaries) for p in _numbers(text[lo:hi], number)]


def _uri_parts(links: Sequence[PdfLink]) -> dict[int, tuple[int, int]]:
    """只有原文锚点依次拼成整个 URI 才按注释分段定位。"""
    groups: dict[tuple[int, str, str], list[PdfLink]] = defaultdict(list)
    for link in links:
        if link.block_id is not None and link.uri:
            groups[link.page, link.block_id, link.uri].append(link)
    result = {}
    for (_, _, uri), group in groups.items():
        parts: list[tuple[PdfLink, int, int]] = []
        end = 0
        for link in group:
            anchor = compact(link.anchor)
            for part in (anchor, anchor.rstrip(".,;)）")):
                if part and uri.startswith(part, end):
                    parts.append((link, end, end + len(part)))
                    end += len(part)
                    break
            else:
                parts = []
                end = 0
                if anchor and len(anchor) < len(uri) and uri.startswith(anchor):
                    parts.append((link, 0, len(anchor)))
                    end = len(anchor)
            if end == len(uri):
                if len(parts) > 1:
                    result.update((id(item), (lo, hi)) for item, lo, hi in parts)
                parts, end = [], 0
    return result


def _uri_part_candidates(
    text: str, uri: str, lo: int, hi: int, spaced: str, offsets: Sequence[int]
) -> list[tuple[int, str]]:
    if positions := occurrences(text, uri):
        return [(p + lo, uri[lo:hi]) for p in positions]
    host = _URI_HOST.match(uri)
    if host is None:
        return []
    # 只容忍域名内一个句点转成逗号或漏字；协议和完整路径必须另有原文注释证据。
    candidates = []
    for i in range(host.start(1), host.end(1)):
        if uri[i] != ".":
            continue
        for replacement in (",", ""):
            variant = uri[:i] + replacement + uri[i + 1 :]
            start, stop = (lo - int(not replacement and i < lo), hi - int(not replacement and i < hi))
            candidates.extend(
                (p + start, variant[start:stop])
                for p in occurrences(text, variant)
                if start < stop and _URI_END.match(spaced, offsets[p + len(variant) - 1] + 1)
            )
    return candidates if len(candidates) == 1 else []


def _subfigure_part(link: PdfLink, peers: Sequence[PdfLink]) -> tuple[str, str] | None:
    if link.uri or link.dest_page is None:
        return None
    anchor = compact(link.anchor).rstrip(".,，;；")
    match = _SUBFIGURE.fullmatch(anchor)
    if match is None:
        return None
    number, letter = match.groups()
    for other in peers:
        if (
            other.page == link.page
            and other.dest_page is not None
            and other.kind not in SKIP_DESTS
            and (other.dest_page, other.dest_x, other.dest_top) != (link.dest_page, link.dest_x, link.dest_top)
            and compact(other.anchor).strip(_EDGE) == number
            and other.rect.x0 < link.rect.x0 < other.rect.x1 < link.rect.x1
            and (overlap := other.rect.intersection(link.rect)) is not None
            and overlap.height >= 0.5 * min(other.rect.height, link.rect.height)
        ):
            return number, letter
    return None


def _subfigure_candidates(
    text: str, part: tuple[str, str], sup_ranges: Sequence[tuple[int, int]]
) -> list[tuple[int, str]]:
    number, letter = part
    # 主图编号与子图各有独立目标；只给同一完整编号后的子图括号加热点。
    start = len(number)
    suffix = re.compile(rf"(?:\({re.escape(letter)}\)|（{re.escape(letter)}）)")
    return [
        (m.start(), m[0])
        for p in _number_positions(text, number, sup_ranges)
        if not _in_sup(sup_ranges, p, start)
        if (m := suffix.match(text, p + start))
    ]


def _inside_delimiters(text: str, pos: int, marks: re.Pattern[str]) -> bool:
    depth = 0
    for mark in marks.finditer(text, 0, pos):
        depth = depth + 1 if mark[0] in "[［(（" else max(0, depth - 1)
    if depth:
        return True
    # 跨栏段落的左括号可能在上一块，只看到随后的右括号也算。
    following = marks.search(text, pos)
    return following is not None and following[0] in "]］)）"


def _in_brackets(text: str, pos: int) -> bool:
    return _inside_delimiters(text, pos, _SQUARE_BRACKETS) or _inside_delimiters(text, pos, _PARENTHESES)


def _in_sup(sup_ranges: Sequence[tuple[int, int]], pos: int, length: int) -> bool:
    """pos..pos+length 是否完整落在某个 <sup>...</sup> 上标区间内。"""
    end = pos + length
    return any(lo <= pos and end <= hi for lo, hi in sup_ranges)


def _has_cite_prefix(text: str, pos: int) -> bool:
    """pos 前是否紧邻显式引文前缀（如 文献39、参考文献39、文献第39、Ref.39、Refs.39）。"""
    return pos > 0 and _CITE_PREFIX.search(text, max(pos - 48, 0), pos) is not None


def _short_numbered_ref(kind: str, core: str) -> bool:
    return core.isdecimal() and kind.casefold() == f"r{core}"


def _equation_spots(number: str, text: str) -> list[tuple[int, str]]:
    return [(m.start(), m[0]) for m in re.finditer(rf"[（(]{re.escape(number)}[）)]", text)]


def _literal_candidates(
    link: PdfLink,
    text: str,
    sup_ranges: Sequence[tuple[int, int]],
    spaced: str | None = None,
    offsets: Sequence[int] = (),
) -> tuple[str, list[int]]:
    """（要加链接的文字, 它在 text 里可能的位置）。"""
    if link.uri:  # 先找完整网址（链接文字可能被换行截断、带着脚注编号或句末标点），再找去掉协议的网址、链接文字
        for core in (link.uri, re.sub(r"^(?:https?://|mailto:)", "", link.uri), compact(link.anchor).rstrip(".,;)）")):
            if core and (spots := occurrences(text, core)):
                return core, spots
        if (
            spaced is not None
            and compact(link.anchor).rstrip(".,;)）") == link.uri
            and (matches := _uri_part_candidates(text, link.uri, 0, len(link.uri), spaced, offsets))
        ):
            pos, needle = matches[0]
            return needle, [pos]
        return "", []
    core = compact(link.anchor).strip(_EDGE)
    if not core or link.kind in SKIP_DESTS:
        return "", []
    if link.kind in _FOOTNOTE_DESTS:
        if re.fullmatch(r"\d{1,2}", core):
            return core, [p for p in _number_positions(text, core, sup_ranges) if _in_sup(sup_ranges, p, len(core))]
        if fn_tail := re.fullmatch(r"[A-Za-z](\d{1,2})", core):
            num = fn_tail[1]
            return num, [p for p in _number_positions(text, num, sup_ranges) if _in_sup(sup_ranges, p, len(num))]
        return "", []
    if core.endswith("-") and len(core) > 3:  # 行末断词（如“Rad-”），下一行的“ford et al.”是另一个链接
        core = core[:-1]
    if _NUMBER.fullmatch(core):
        spots = _number_positions(text, core, sup_ranges)
        if link.kind == "cite":
            # 明确位于方括号中的锚点优先使用方括号引用，避免普通正文数字抢占其位置。
            if _SQUARE_BRACKETS.search(link.anchor):
                groups = [m.span() for m in _SQUARE_CITE_PREFIX.finditer(text)]
                bracketed = [p for p in spots if any(lo < p and p + len(core) <= hi for lo, hi in groups)]
                if bracketed:
                    return core, bracketed
            return core, [
                p
                for p in spots
                if _in_brackets(text, p) or _in_sup(sup_ranges, p, len(core)) or _has_cite_prefix(text, p)
            ]
        if _short_numbered_ref(link.kind, core):
            words = text if spaced is None else spaced
            labelled, outside = [], []
            for p in spots:
                start = offsets[p] if offsets else p
                if _inside_delimiters(text, p, _SQUARE_BRACKETS) or _in_sup(sup_ranges, p, len(core)):
                    continue
                if _has_cite_prefix(words, start):
                    continue
                end = offsets[p + len(core) - 1] + 1 if offsets else p + len(core)
                if _REF_PREFIX.search(words, 0, start) or _REF_SUFFIX.match(words, end):
                    labelled.append(p)
                elif not _inside_delimiters(text, p, _PARENTHESES):
                    outside.append(p)
            if labelled:
                return core, labelled
            spots = outside
        labelled = [p for p in spots if any(c in _LABELS for c in text[max(p - 3, 0) : p])]
        return core, labelled or spots
    if link.kind == "cite" and (sup_tail := re.fullmatch(r"[A-Za-z](\d{1,3})", core)):
        # APS/REVTeX 等 1pt 扁平上标链接框常擦到前一个词尾字母（如 s37、O2），仅在上标区间内回退匹配数字。
        num = sup_tail[1]
        if sup_spots := [p for p in _number_positions(text, num, sup_ranges) if _in_sup(sup_ranges, p, len(num))]:
            return num, sup_spots
    spots = occurrences(text, core)
    if not spots and spaced is not None and (author := _ET_AL.fullmatch(link.anchor.strip(_EDGE))):
        # 叙述式作者年份引用也出现在没有 cite 命名的出版商书签里。
        surname = r"\s+".join(re.escape(word) for word in author[1].split())
        names = list(
            re.finditer(rf"(?<![A-Za-z'’\-]){surname}\s*等(?:人)?(?=\s*[（(]\s*\d{{4}}[a-z]?\s*[）)])", spaced)
        )
        if len(names) == 1:
            pos = offsets.index(names[0].start())
            return compact(names[0][0]), [pos]
        if names:
            return "", []
    if not spots and link.kind == "cite":  # 作者-年份引用：“et al.”可能被译成“等”，退而找姓氏
        surname = re.match(r"[A-Za-z][A-Za-z'\-]{2,}", core)
        if surname:
            return surname.group(0), occurrences(text, surname.group(0))
    return core, spots


def _reference_spec(link: PdfLink) -> tuple[str, str] | None:
    if link.uri or link.kind == "cite" or link.kind in _FOOTNOTE_DESTS or link.kind in SKIP_DESTS:
        return None
    core = compact(link.anchor).strip(_EDGE)
    kind = _REF_NAMES.get(link.kind.casefold())
    if ref := _REF_ANCHOR.fullmatch(core):
        return kind or _REF_NAMES[ref[1].casefold()], ref[2]
    if kind and re.fullmatch(_REFERENCE_ID, core):
        return kind, core
    return None


def _label_at(spaced: str, start: int, end: int) -> tuple[str, int, int] | None:
    if prefix := _reference_prefix(spaced, start):
        category, left = prefix
        if spaced[left:start].rstrip().endswith(("(", "（")) and (closer := _REF_CLOSE.match(spaced, end)):
            end = closer.end()
        return category, left, end
    if suffix := _REF_SUFFIX.match(spaced, end):
        left = start
        while left and spaced[left - 1].isspace():
            left -= 1
        if left and spaced[left - 1] == "第":
            left -= 1
        return "section", left, suffix.end()
    # 并列引用共用一个类别词，后号的热点只覆盖自己的编号。
    if (series := _REF_SERIES.search(spaced, max(0, start - 64), start)) and (
        prefix := _reference_prefix(spaced, series.start())
    ):
        return prefix[0], start, end
    return None


def _reference_candidates(
    link: PdfLink,
    reference: tuple[str, str],
    prepared: tuple[str, list[tuple[int, int]], str, list[int]],
    *,
    bare: bool,
) -> list[tuple[int, str]]:
    category, number = reference
    text, sup_ranges, spaced, offsets = prepared
    core = compact(link.anchor).strip(_EDGE)
    full_label = _REF_ANCHOR.fullmatch(core) is not None
    parenthesized = _EQUATION_ANCHOR.fullmatch(compact(link.anchor)) is not None
    matches = []
    for pos in _number_positions(text, number, sup_ranges):
        if _in_sup(sup_ranges, pos, len(number)) or _inside_delimiters(text, pos, _SQUARE_BRACKETS):
            continue
        start, end = offsets[pos], offsets[pos + len(number) - 1] + 1
        label = _label_at(spaced, start, end)
        if label and label[0] != category:
            continue
        # 源注释可以只覆盖 Fig. 6a 的主图编号。须有同类前缀，且后面只紧接一个面板字母。
        panel = not full_label and category == "figure" and label and _SUBFIGURE_LETTER.match(spaced, end)
        if (
            not panel
            and (tail := _REF_NUMBER_TAIL.match(spaced, end))
            and not _in_sup(sup_ranges, pos + len(number) + len(tail[0]) - 1, 1)
        ):
            continue
        brackets = text[pos - 1 : pos + len(number) + 1] if pos else ""
        parens_match = parenthesized and _EQUATION_ANCHOR.fullmatch(brackets) is not None
        if bare:
            if label or full_label or (parenthesized and not parens_match):
                continue
            if not parenthesized and _inside_delimiters(text, pos, _PARENTHESES):
                continue
        elif label is None:
            continue
        if full_label and label:
            lo, hi = bisect_left(offsets, label[1]), bisect_left(offsets, label[2])
            matches.append((lo, text[lo:hi]))
        else:
            matches.append((pos, number))
    return matches


def locate(
    links: Sequence[PdfLink],
    pieces: dict[str, str],
    siblings: dict[str, list[str]] | None = None,
    *,
    adjacent: Mapping[str, Sequence[str]] | None = None,
    sources: Mapping[str, str] | None = None,
) -> list[PdfLink]:
    """在每块的译文（pieces：块 id → 这一块的译文）里定位链接文字，填 text 与 nth。

    同一块里的链接按原文阅读顺序依次分配，同一处文字只给一个链接；译文语序会变，所以先找上一处之后的，找不到再从头找。
    siblings：块 id → 同一段落的各块（跨栏、跨页段落按译文长度拆开，引用可能落在相邻那块），本块找不到时去那里找。
    """
    out = [link.model_copy() for link in links]
    used: dict[str, set[tuple[int, int]]] = {}
    last: dict[str, int] = {}
    prepared = {bid: _prepare_text(raw) for bid, raw in pieces.items()}
    ordered = sorted(out, key=lambda lk: (lk.page, round(lk.rect.y0), lk.rect.x0))
    uri_parts = _uri_parts(ordered)
    by_block: dict[str | None, list[PdfLink]] = defaultdict(list)
    for link in links:
        by_block[link.block_id].append(link)

    def take(
        link: PdfLink,
        block_id: str,
        subfigure: tuple[str, str] | None,
        *,
        moved: tuple[int, str] | None = None,
        reference: tuple[str, str] | None = None,
        bare: bool = False,
    ) -> bool:
        if block_id not in prepared:
            return False
        text, sup_ranges, spaced, offsets = prepared[block_id]
        uri_part = uri_parts.get(id(link))
        if moved is not None:
            spots = [moved]
        elif uri_part is not None:
            spots = _uri_part_candidates(text, link.uri, *uri_part, spaced, offsets)
        elif subfigure is not None:
            spots = _subfigure_candidates(text, subfigure, sup_ranges)
        elif reference is not None:
            spots = _reference_candidates(link, reference, prepared[block_id], bare=bare)
        else:
            needle, positions = _literal_candidates(link, text, sup_ranges, spaced, offsets)
            spots = [(p, needle) for p in positions]
        if (
            not spots and uri_part is None and subfigure is None and reference is None
            and link.whole and block_id == link.block_id and text
        ):  # fmt: skip
            if link.kind == "cite" or link.kind in SKIP_DESTS or link.kind in _FOOTNOTE_DESTS:
                return False
            if _short_numbered_ref(link.kind, compact(link.anchor).strip(_EDGE)):
                return False
            spots = [(0, text)]
        taken = used.setdefault(block_id, set())
        free = [(p, word) for p, word in spots if not any(a < p + len(word) and p < b for a, b in taken)]
        if not free:
            return False
        pos, needle = next((spot for spot in free if spot[0] >= last.get(block_id, 0)), free[0])
        taken.add((pos, pos + len(needle)))
        last[block_id] = pos + len(needle)
        link.block_id, link.text, link.nth = block_id, needle, occurrences(text, needle).index(pos)
        return True

    pending: list[PdfLink] = []
    for link in ordered:
        if link.block_id is None:
            continue
        subfigure = _subfigure_part(link, by_block[link.block_id])
        reference = _reference_spec(link) if subfigure is None else None
        blocks = [link.block_id, *(b for b in (siblings or {}).get(link.block_id, []) if b != link.block_id)]
        if any(take(link, bid, subfigure, reference=reference) for bid in blocks):
            continue
        # 译文按块分配时编号可能换栏。先查整段的同类前缀，再退回无类别的编号。
        if reference is not None and any(take(link, bid, None, reference=reference, bare=True) for bid in blocks):
            continue
        pending.append(link)
    if adjacent and sources:
        moves: dict[tuple[str, int, str], list[PdfLink]] = defaultdict(list)
        for link in pending:
            anchor = _EQUATION_ANCHOR.fullmatch(compact(link.anchor))
            if not link.block_id or link.kind not in {"equation", "eq"} or not anchor:
                continue
            origin = compact(sources.get(link.block_id, ""))
            number = anchor[1]
            if len(_equation_spots(number, origin)) != 1:
                continue
            spots = [
                (bid, pos, word)
                for bid in adjacent.get(link.block_id, ())
                if bid in prepared and not _equation_spots(number, compact(sources.get(bid, "")))
                for pos, word in _equation_spots(number, prepared[bid][0])
                if (
                    (label := _reference_prefix(prepared[bid][2], prepared[bid][3][pos + 1])) is None
                    or label[0] == "equation"
                )
            ]
            if len(spots) == 1:
                moves[spots[0]].append(link)
        # 先完成正常定位。跨译段只接收唯一的新位置，多个原锚点竞争时保留未定位。
        for (bid, pos, word), matches in moves.items():
            if len(matches) == 1:
                take(matches[0], bid, None, moved=(pos, word))
    return out


@dataclass(frozen=True, slots=True)
class FlowLink:
    side: FlowSide
    source_block_id: str
    from_cp: int
    to_cp: int
    render_key: str
    uri: str | None = None
    dest_page: int | None = None
    dest_y: float | None = None
    dest_block_id: str | None = None
    dest_node_id: str | None = None


class FlowTargets:
    def __init__(self, doc: Document, flow: FlowContent) -> None:
        self.nodes = flow.block_nodes
        self.by_page = {
            page.index: [b for b in page.blocks if b.id in self.nodes and valid_box(b.bbox)] for page in doc.pages
        }

    def resolve(self, page: int, y: float, x: float | None = None) -> tuple[str | None, str | None]:
        def score(b: Block) -> tuple[float, float, float, int]:
            box = b.bbox
            dy = max(box.y0 - y, y - box.y1, 0)
            dx = max(box.x0 - x, x - box.x1, 0) if x is not None else 0
            return (dy * dy + dx * dx, abs(box.y0 - y), box.area, b.order)

        block = min(self.by_page.get(page, ()), key=score, default=None)
        return (block.id, self.nodes[block.id]) if block else (None, None)


def _context_score(text: str, start: int, end: int, link: PdfLink) -> int:
    before = text[max(0, start - len(link.prefix)) : start]
    after = text[end : end + len(link.suffix)]

    def common(a: str, b: str) -> int:
        return next((i for i, (x, y) in enumerate(zip(a, b, strict=False)) if x != y), min(len(a), len(b)))

    return common(before[::-1], link.prefix[::-1]) + common(after, link.suffix)


def _flow_candidates(
    link: PdfLink,
    prepared: tuple[str, list[tuple[int, int]], str, list[int]],
    peers: Sequence[PdfLink],
    *,
    source: bool,
    uri_part: tuple[int, int] | None,
) -> list[tuple[int, str]]:
    text, sup, spaced, offsets = prepared
    anchor = compact_text(link.anchor)
    if source and anchor and (spots := occurrences(text, anchor)):
        return [(i, anchor) for i in spots]
    if uri_part is not None:
        return _uri_part_candidates(text, link.uri, *uri_part, spaced, offsets)
    if subfigure := _subfigure_part(link, peers):
        return _subfigure_candidates(text, subfigure, sup)
    if ref := _reference_spec(link):
        return _reference_candidates(link, ref, prepared, bare=False) or _reference_candidates(
            link, ref, prepared, bare=True
        )
    needle, starts = _literal_candidates(link, text, sup, spaced, offsets)
    return [(i, needle) for i in starts]


def _match_flow_side(
    raw: str,
    peers: Sequence[PdfLink],
    side: FlowSide,
    source_evidence: dict[int, tuple[int, int]],
    *,
    whole: bool = False,
) -> list[tuple[PdfLink, int, int]]:
    stream = visible_stream(raw)
    prepared = _prepare_text(raw)
    uri_parts = _uri_parts(peers)
    matched: list[tuple[PdfLink, int, int]] = []
    candidates: list[tuple[PdfLink, list[tuple[int, int]]]] = []
    taken: list[tuple[int, int]] = []
    for link in peers:
        spots = _flow_candidates(link, prepared, peers, source=side == "source", uri_part=uri_parts.get(id(link)))
        if not spots and whole and link.whole and link.uri:
            spots = [(0, stream.compact)]
        intervals = [
            (start, start + len(word)) for start, word in spots if stream.valid_range(start, start + len(word))
        ]
        if intervals:
            candidates.append((link, intervals))

    # 原文词境可消歧时优先使用词境，其次使用相同候选数的原文序号。
    for link, spots in candidates:
        choice = None
        if len(spots) == 1:
            choice = 0
        else:
            scores = [_context_score(stream.compact, start, end, link) for start, end in spots]
            best = max(scores)
            count, index = source_evidence.get(id(link), (link.anchor_count, link.anchor_index))
            if best >= 3 and scores.count(best) == 1:
                choice = scores.index(best)
            elif count == len(spots) and index is not None and index < len(spots):
                choice = index
            else:
                repeated = [id(peer) for peer, ranges in candidates if ranges == spots]
                if len(repeated) == len(spots):
                    choice = repeated.index(id(link))
        if choice is None:
            continue
        start, end = spots[choice]
        if any(lo < end and start < hi for lo, hi in taken):
            continue
        matched.append((link, start, end))
        taken.append((start, end))
        if side == "source":
            source_evidence[id(link)] = (len(spots), choice)
    return sorted(matched, key=lambda item: item[1])


def locate_flow_links(
    job_id: str,
    content_version: int,
    doc: Document,
    flow: FlowContent,
    links: Iterable[PdfLink],
    *,
    targets: FlowTargets | None = None,
) -> dict[str, list[FlowLink]]:
    """按整段富文本分别定位原译链接，返回可直接切片的紧凑码点坐标。"""
    if targets is None:
        targets = FlowTargets(doc, flow)
    text_nodes: dict[str, TextNode] = {node.id: node for node in flow.iter_text()}
    by_node: dict[str, list[PdfLink]] = defaultdict(list)
    for link in links:
        if link.kind in SKIP_DESTS or not (allowed_uri(link.uri) if link.uri else link.dest_page is not None):
            continue
        block_id = link.source_block_id or link.block_id
        node_id = flow.block_nodes.get(block_id) if block_id is not None else None
        if node_id is not None and node_id in text_nodes:
            by_node[node_id].append(link)
    destinations: dict[tuple[int, float, float], tuple[str | None, str | None]] = {}
    out: dict[str, list[FlowLink]] = {}
    for node_id, group in by_node.items():
        node = text_nodes[node_id]
        peers = sorted(group, key=lambda link: (link.page, round(link.rect.y0), link.rect.x0, link.annotation_order))
        evidence: dict[int, tuple[int, int]] = {}
        sides: tuple[tuple[FlowSide, str | None], ...] = (("source", node.source), ("target", node.target))
        placed: list[FlowLink] = []
        for side, raw in sides:
            if raw is None:
                continue
            whole = side == "target" and node.segment is not None and len(node.segment.block_ids) == 1
            if not (matches := _match_flow_side(raw, peers, side, evidence, whole=whole)):
                continue
            key = compute_render_key(job_id, content_version, node_id, side, raw)
            for link, start, end in matches:
                block_id = link.source_block_id or link.block_id
                assert block_id is not None
                page = None if link.uri else link.dest_page
                if page is None:
                    placed.append(FlowLink(side, block_id, start, end, key, uri=link.uri))
                    continue
                y = link.dest_top or link.dest_y
                coords = (page, y, link.dest_x)
                if coords not in destinations:
                    destinations[coords] = targets.resolve(page, y, link.dest_x)
                dest_block, dest_node = destinations[coords]
                placed.append(FlowLink(side, block_id, start, end, key, None, page, y, dest_block, dest_node))
        if placed:
            out[node_id] = placed
    return out
