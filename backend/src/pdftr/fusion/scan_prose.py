"""用版面结构与文本证据恢复扫描页上被误标的正文。"""

import re
from collections.abc import Sequence
from html.parser import HTMLParser
from itertools import pairwise
from statistics import median

from pdftr.domain.chars import CharPage
from pdftr.domain.geometry import Rect
from pdftr.domain.ir import BlockType
from pdftr.domain.layout import LayoutBlock, LayoutLine, LayoutSpan
from pdftr.domain.text import RICH_TAG
from pdftr.fusion.native_lines import _CODE_MARK

_WORD = re.compile(r"[A-Za-z]{2,}")
_CONNECTIVE = re.compile(r"\b(?:the|of|in|for|and|is|are|was|were|that|with|from|to|by|which|as|on)\b", re.I)
_DEFINITION = re.compile(r"^[A-Za-zα-ωΑ-Ω][A-Za-z0-9α-ωΑ-Ω*′]{0,7},\s+")
_END = re.compile(r"[.!?](?:\s|$)")
_OCR_EDGE_PUNCT = ".,;:!?\"'()[]{}“”‘’"
_OCR_INLINE_NOISE = re.compile(r'[A-Za-z]{2}\d*[~;:?"]+[A-Za-z0-9]|[A-Za-z0-9][~;:?"]+\d*[A-Za-z]{2}')
_OCR_WORD_NOISE = re.compile(
    # 长小写片段夹数字、形近字母混入数字，以及无元音的小写词。
    r"(?=[A-Za-z0-9]*[a-z]{3})[A-Za-z0-9]*\d[A-Za-z0-9]*"
    r"|[Il]\d+|\d+[Il]"
    r"|(?![a-z]*[aeiouy])[a-z]{3,}"
)
_OCR_FRAGMENT_RUN = re.compile(r"(?<!\S)(?:[B-HJ-Zb-z]\s+){2,}[B-HJ-Zb-z](?!\S)")
_TABLE_WRAPPERS = {"html", "body", "table", "tbody"}
_CELL_MARKUP = {"p", "br", "b", "i", "strong", "em", "span", "sub", "sup"}


class _OneColumnTable(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.valid = True
        self.tables = 0
        self.in_row = False
        self.row_cells = 0
        self.parts: list[str] | None = None
        self.cells: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "table":
            self.tables += 1
        elif tag == "tr":
            self.valid &= self.tables == 1 and not self.in_row
            self.in_row, self.row_cells = True, 0
        elif tag == "td":
            self.valid &= self.in_row and self.parts is None and self.row_cells == 0
            self.valid &= all(name not in {"colspan", "rowspan"} or value == "1" for name, value in attrs)
            self.parts = []
            self.row_cells += 1
        elif tag in _CELL_MARKUP and self.parts is not None:
            if tag in {"p", "br"}:
                self.parts.append(" ")
        elif tag not in _TABLE_WRAPPERS:
            self.valid = False

    def handle_data(self, data: str) -> None:
        if self.parts is not None:
            self.parts.append(data)
        elif data.strip():
            self.valid = False

    def handle_endtag(self, tag: str) -> None:
        if tag == "td" and self.parts is not None:
            self.cells.append(" ".join("".join(self.parts).split()))
            self.parts = None
        elif tag == "tr":
            self.valid &= self.in_row and self.row_cells == 1 and self.parts is None
            self.in_row = False


def _html_prose(markup: str) -> str:
    table = _OneColumnTable()
    table.feed(markup)
    table.close()
    if not table.valid or table.tables != 1 or table.in_row or not table.cells:
        return ""
    if any(len(_WORD.findall(cell)) < 12 or len(_CONNECTIVE.findall(cell)) < 3 for cell in table.cells):
        return ""
    text = " ".join(table.cells)
    return text if len(_WORD.findall(text)) >= 35 and _END.search(text) else ""


def _scan_definitions(block: LayoutBlock) -> bool:
    text = "\n".join("".join(s.content if s.kind == "text" else " " for s in row.spans) for row in block.lines)
    rows = [row.strip() for row in RICH_TAG.sub("", text).splitlines() if row.strip()]
    definitions = [row for row in rows if _DEFINITION.match(row) and len(_WORD.findall(row)) >= 2]
    return (
        len(definitions) >= 4
        and len(definitions) * 4 >= len(rows) * 3
        and sum(bool(_END.search(row)) for row in definitions) >= 3
        and not _CODE_MARK.search(text)
    )


def _row_bounds(rows: Sequence[LayoutLine | LayoutSpan]) -> Rect:
    return Rect(
        x0=min(row.bbox.x0 for row in rows),
        y0=min(row.bbox.y0 for row in rows),
        x1=max(row.bbox.x1 for row in rows),
        y1=max(row.bbox.y1 for row in rows),
    )


def _noisy_ocr(rows: Sequence[LayoutLine]) -> bool:
    total = noise = 0
    for row in rows:
        for span in row.spans:
            words = span.content.split()
            total += len(words)
            noise += sum(
                bool(_OCR_INLINE_NOISE.search(word) or _OCR_WORD_NOISE.fullmatch(word.strip(_OCR_EDGE_PUNCT)))
                for word in words
            )
            # 连续的单字母才计为碎字，容许正文中单独出现的变量。
            noise += sum(len(run[0].split()) for run in _OCR_FRAGMENT_RUN.finditer(span.content))
    # 超过十六分之一的词明显损坏时，整页兜底保留扫描原图。
    return noise * 16 > total


def _ocr_paragraphs(block: LayoutBlock, page: CharPage) -> list[LayoutBlock]:
    # 旧布局缓存不含 HTML，仅在未识别的单栏整页上试用隐形 OCR，正常正文仍由解析器提供。
    box = block.bbox
    if box.width < 0.65 * page.width or box.height < 0.65 * page.height:
        return []
    if any(span.content.strip() for row in block.lines for span in row.spans):
        return []
    rows: list[LayoutLine] = []
    for row in page.ocr_lines:
        spans = [span for span in row.spans if box.contains_point(*span.bbox.center)]
        if spans:
            rows.append(LayoutLine(bbox=_row_bounds(spans), spans=spans))
    prose_rows = [
        row for row in rows
        if len(row.spans) == 1 and row.bbox.width >= 0.55 * box.width
        and len(_WORD.findall(row.spans[0].content)) >= 5 and _CONNECTIVE.search(row.spans[0].content)
    ]  # fmt: skip
    if len(prose_rows) < 12 or len(prose_rows) * 3 < len(rows) * 2 or _noisy_ocr(rows):
        return []

    leading = median(b.bbox.center[1] - a.bbox.center[1] for a, b in pairwise(rows))
    groups: list[list[LayoutLine]] = [[]]
    for row in rows:
        if groups[-1]:
            previous = groups[-1][-1]
            gap = row.bbox.y0 - previous.bbox.y1
            indent = row.bbox.x0 - previous.bbox.x0
            if gap > 0.5 * leading or (indent > 1.5 * leading and _END.search(previous.spans[-1].content)):
                groups.append([])
        groups[-1].append(row)
    prose_ids = {id(row) for row in prose_rows}
    result = []
    for group in groups:
        if not any(id(row) in prose_ids for row in group):
            continue  # 独占一行的公式和短小非正文区域留在原图上
        result.append(block.model_copy(update={"type": BlockType.TEXT, "bbox": _row_bounds(group), "lines": group}))
    return result


def recover_scan_prose(block: LayoutBlock, page: CharPage, neighbors: Sequence[LayoutBlock]) -> list[LayoutBlock]:
    if block.discarded or block.placeholder:
        return []
    if block.type is BlockType.CODE and block.source_type == "code_body" and _scan_definitions(block):
        return [block.model_copy(update={"type": BlockType.TEXT})]
    if block.type is not BlockType.TABLE or block.source_type != "table_body":
        return []
    if any(b.source_type == "table_caption" and not b.discarded for b in neighbors):
        return []
    if block.table_html:
        text = _html_prose(block.table_html)
        if not text:
            return []
        row = LayoutLine(bbox=block.bbox, spans=[LayoutSpan(kind="text", content=text, bbox=block.bbox)])
        return [block.model_copy(update={"type": BlockType.TEXT, "lines": [row]})]
    if all(b is block or b.discarded or b.placeholder for b in neighbors):
        return _ocr_paragraphs(block, page)
    return []
