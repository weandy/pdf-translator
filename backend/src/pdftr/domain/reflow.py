"""从已发布的 IR 和段落快照重组阅读顺序与图文结构。"""

import math
import re
from bisect import bisect_left
from collections import defaultdict
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from typing import Literal, cast

from pdftr.domain.block_text import block_source, front_matter_ids
from pdftr.domain.document_name import paper_title_blocks
from pdftr.domain.geometry import Rect
from pdftr.domain.ir import Block, BlockType, Document, PageKind, Segment, SegmentStatus
from pdftr.domain.text import RICH_TAG, SECTION_NUMBER

FlowRole = Literal["title", "heading", "paragraph", "caption", "footnote", "reference"]
MediaType = Literal["figure", "table", "formula", "code"]
GapReason = Literal["not_published", "missing_layout", "unreadable", "empty"]
MEDIA_TYPES = frozenset({BlockType.FIGURE, BlockType.TABLE, BlockType.FORMULA, BlockType.CODE})
_HIDDEN = frozenset({BlockType.HEADER, BlockType.FOOTER, BlockType.FIGURE_TEXT})
_LABEL_END = r"(?=[.．\s]|(?:[A-Za-z][.．\-–]?)?[0-9０-９]|$)"
_CAPTION_TYPES = (
    (BlockType.TABLE, re.compile(rf"^(?:附表|表|tab(?:le)?{_LABEL_END})", re.I | re.ASCII)),
    (BlockType.CODE, re.compile(rf"^(?:算法|alg(?:orithm)?{_LABEL_END})", re.I | re.ASCII)),
    (BlockType.FIGURE, re.compile(rf"^(?:附图|图|方案|(?:fig(?:ure)?|scheme){_LABEL_END})", re.I | re.ASCII)),
)
_NOTE = re.compile(r"^(?:Notes?(?![a-z])|Sources?(?![a-z])|注(?:[:：\s0-9]|$))", re.I)
_TAG = re.compile(r"(?<!\\)\\tag(\*?)\s*\{\s*((?:[A-Za-z][.\-]?)?[0-9]+(?:[.\-][0-9]+)*[a-z]?)\s*\}\s*$")
_DISPLAY_END = re.compile(r"\s*(?:\\end\{(?:equation\*?|align\*?|gather\*?|multline\*?)\}|\\\]|\$\$)\s*$")


@dataclass(slots=True)
class TextNode:
    block: Block
    role: FlowRole
    level: Literal[0, 1, 2, 3, 4] | None = None
    segment: Segment | None = None
    raw_text: str = ""
    formulas: dict[str, str] = field(default_factory=dict)

    @property
    def id(self) -> str:
        return f"s-{self.segment.id}" if self.segment else f"b-{self.block.id}"

    @property
    def source(self) -> str:
        return self.segment.source if self.segment else self.raw_text

    @property
    def formula_values(self) -> dict[str, str]:
        return self.segment.formulas if self.segment else self.formulas

    @property
    def target(self) -> str | None:
        seg = self.segment
        if seg is not None and translated(seg) and seg.target != seg.source:
            return seg.target
        return None


@dataclass(slots=True)
class MediaNode:
    block: Block
    raw_text: str | None = None
    latex: str | None = None
    formula_number: str | None = None
    before: list[TextNode] = field(default_factory=list)
    after: list[TextNode] = field(default_factory=list)

    @property
    def id(self) -> str:
        return f"b-{self.block.id}"

    @property
    def media_type(self) -> MediaType:
        return cast(MediaType, self.block.type.value)


@dataclass(frozen=True, slots=True)
class PageGap:
    page: int
    reason: GapReason

    @property
    def id(self) -> str:
        return f"p-{self.page}"


FlowNode = TextNode | MediaNode | PageGap


@dataclass(slots=True)
class FlowContent:
    front_matter: list[FlowNode]
    nodes: list[FlowNode]
    translated_pages: list[int]
    block_nodes: dict[str, str]

    def iter_text(self) -> Iterator[TextNode]:
        for node in (*self.front_matter, *self.nodes):
            if isinstance(node, TextNode):
                yield node
            elif isinstance(node, MediaNode):
                yield from node.before
                yield from node.after


def _has_text(raw: str) -> bool:
    return bool(RICH_TAG.sub("", raw).replace("\ufeff", "").strip())


def translated(segment: Segment) -> bool:
    return (
        segment.status in (SegmentStatus.DONE, SegmentStatus.EDITED)
        and segment.target is not None
        and _has_text(segment.target)
    )


def valid_box(box: Rect) -> bool:
    return all(math.isfinite(x) for x in (box.x0, box.y0, box.x1, box.y1)) and box.width > 0 and box.height > 0


def same_column(a: Rect, b: Rect) -> bool:
    return valid_box(a) and valid_box(b) and min(a.x1, b.x1) - max(a.x0, b.x0) >= 0.5 * min(a.width, b.width)


def _order(block: Block) -> tuple[int, float, float, str]:
    return (
        (block.order, block.bbox.y0, block.bbox.x0, block.id)
        if valid_box(block.bbox)
        else (block.order, math.inf, math.inf, block.id)
    )


def ordered_blocks(blocks: Sequence[Block]) -> list[Block]:
    """孤块只用几何位置寻找同栏的插入点，已知阅读顺序保持稳定。"""
    trusted = sorted((b for b in blocks if not b.orphan), key=_order)
    order = [_order(block) for block in trusted]
    buckets: dict[int, list[Block]] = defaultdict(list)
    for block in (b for b in blocks if b.orphan):
        box = block.bbox
        neighbors = [(i, peer) for i, peer in enumerate(trusted) if same_column(box, peer.bbox)]
        if neighbors:
            i, peer = min(
                neighbors,
                key=lambda item: (
                    max(0.0, box.y0 - item[1].bbox.y1, item[1].bbox.y0 - box.y1),
                    abs(box.center[1] - item[1].bbox.center[1]),
                    abs(box.x0 - item[1].bbox.x0),
                ),
            )
            index = i + (box.center[1] >= peer.bbox.center[1])
        else:
            index = bisect_left(order, _order(block))
        buckets[index].append(block)

    out: list[Block] = []
    for i in range(len(trusted) + 1):
        out.extend(sorted(buckets[i], key=lambda b: (_order(b)[1:3], b.order, b.id)))
        if i < len(trusted):
            out.append(trusted[i])
    return out


def _text_node(block: Block, segment: Segment | None, titles: set[str]) -> TextNode | None:
    formulas = {}
    raw = ""
    if segment is None:
        formulas = {formula.key: formula.latex for formula in block.formulas}
        raw = block_source(block, {key: key for key in formulas})
        if not _has_text(raw):
            return None

    if block.id in titles:
        return TextNode(block, "title", 0, segment, raw, formulas)
    if block.type is BlockType.TITLE:
        # 章节编号的下一级对应 Markdown 主标题之后的层级。
        label = SECTION_NUMBER.match(RICH_TAG.sub("", segment.source if segment else raw))
        hint = label[0].strip().rstrip(".").count(".") + 1 if label else 1
        level = cast(Literal[1, 2, 3, 4], min(4, max(1, block.level or hint)))
        return TextNode(block, "heading", level, segment, raw, formulas)
    role: FlowRole = "paragraph"
    if block.type is BlockType.CAPTION:
        role = "caption"
    elif block.type is BlockType.FOOTNOTE:
        role = "footnote"
    elif block.type is BlockType.REFERENCE:
        role = "reference"
    return TextNode(block, role, segment=segment, raw_text=raw, formulas=formulas)


def _media_node(block: Block) -> MediaNode:
    node = MediaNode(block)
    if block.type is BlockType.FORMULA and block.latex:
        latex = block.latex.strip()
        end = _DISPLAY_END.search(latex)
        prefix = latex[: end.start()] if end else latex
        if tag := _TAG.search(prefix):
            node.formula_number = tag[2] if tag[1] else f"({tag[2]})"
            latex = (prefix[: tag.start()].rstrip() + (end[0] if end else "")).strip()
        node.latex = latex or None
    elif block.type is BlockType.CODE:
        lines: dict[int, list[str]] = defaultdict(list)
        for span in block.spans:
            if span.kind == "text":
                lines[span.line].append(span.text)
        if lines and any(text.strip() for row in lines.values() for text in row):
            code: list[str] = []
            previous = min(lines) - 1
            for i, row in sorted(lines.items()):
                if i > previous + 1:
                    code.append("")
                code.append(" ".join(row).rstrip())
                previous = i
            node.raw_text = "\n".join(code)
    return node


def _media_gap(caption: TextNode, media: MediaNode, barriers: Sequence[Rect]) -> tuple[float, bool] | None:
    a, b = caption.block.bbox, media.block.bbox
    if not same_column(a, b):
        return None
    before = a.center[1] < b.center[1]
    upper, lower = (a, b) if before else (b, a)
    gap = lower.y0 - upper.y1
    limit = min(48.0, max(18.0, 3 * caption.block.style.font_size))
    if not -min(a.height, b.height) * 0.25 <= gap <= limit:
        return None
    if any(
        upper.center[1] < box.center[1] < lower.center[1] and same_column(a, box) and same_column(b, box)
        for box in barriers
    ):
        return None
    return max(gap, 0), before


def _attach_media(nodes: list[TextNode | MediaNode]) -> list[TextNode | MediaNode]:
    media = [n for n in nodes if isinstance(n, MediaNode) and n.block.type != BlockType.FORMULA]
    if not media:
        return nodes
    barriers = [n.block.bbox for n in nodes if isinstance(n, TextNode) and n.role not in ("caption", "footnote")]
    choices: dict[tuple[str, bool], list[tuple[tuple[bool, float], TextNode, MediaNode]]] = defaultdict(list)
    notes: list[tuple[TextNode, MediaNode]] = []
    for node in nodes:
        if not isinstance(node, TextNode) or node.role not in ("caption", "footnote"):
            continue
        raw = RICH_TAG.sub("", node.source).strip()
        note = _NOTE.match(raw) is not None
        explicit = next((kind for kind, pattern in _CAPTION_TYPES if pattern.match(raw)), None)
        if node.role == "footnote" and not note:
            continue
        candidates: list[tuple[tuple[bool, float], MediaNode, bool]] = []
        for item in media:
            kind = item.block.type
            if (note and kind != BlockType.TABLE) or (explicit is not None and kind != explicit):
                continue
            if explicit is None and kind == BlockType.CODE:
                continue
            if (distance := _media_gap(node, item, barriers)) is None:
                continue
            gap, before = distance
            if note and (before or gap > 18):
                continue
            candidates.append(((before != (kind == BlockType.TABLE and not note), gap), item, before))
        candidates.sort(key=lambda entry: entry[0])
        if not candidates:
            continue
        rank, item, before = candidates[0]
        if len(candidates) > 1:
            runner_up = candidates[1][0]
            if runner_up[0] == rank[0] and runner_up[1] - rank[1] <= 3.0:
                continue
        if note:
            notes.append((node, item))
        else:
            choices[item.id, before].append((rank, node, item))
    attached: set[str] = set()
    for (_, before), group in choices.items():
        group.sort(key=lambda entry: entry[0])
        rank, node, item = group[0]
        if len(group) == 1 or group[1][0][0] != rank[0] or group[1][0][1] - rank[1] > 3.0:
            (item.before if before else item.after).append(node)
            attached.add(node.id)
    for node, item in notes:
        item.after.append(node)
        attached.add(node.id)
    for item in media:
        item.after.sort(key=lambda node: _order(node.block))
    return [node for node in nodes if node.id not in attached]


def reflow(
    doc: Document, segments: Iterable[Segment], published_pages: Iterable[int], page_count: int
) -> FlowContent | None:
    """按物理页组织可见节点，并为同段的所有原文块保存锚点。"""
    published = set(published_pages)
    pages = {page.index: page for page in doc.pages}
    titles = {block.id for block in paper_title_blocks(doc.pages)}
    front_ids = titles | front_matter_ids(doc, flow=True)
    by_block: dict[str, Segment] = {}
    for seg in segments:
        if _has_text(seg.source) or translated(seg):
            for bid in seg.block_ids:
                by_block.setdefault(bid, seg)
    with_geometry = {
        segment.id
        for page in doc.pages
        if not page.missing_layout
        for block in page.blocks
        if block.type not in _HIDDEN and block.type not in MEDIA_TYPES and valid_box(block.bbox)
        if (segment := by_block.get(block.id)) is not None
    }
    front: list[FlowNode] = []
    body: list[FlowNode] = []
    translated_pages: set[int] = set()
    block_nodes: dict[str, str] = {}
    emitted: set[str] = set()
    for index in sorted(set(range(page_count)) | pages.keys()):
        page = pages.get(index)
        reason: GapReason = "empty"
        if index not in published:
            reason = "not_published"
        elif page is None or page.missing_layout:
            reason = "missing_layout"
        elif page.kind == PageKind.GARBLED:
            reason = "unreadable"
        items: list[TextNode | MediaNode] = []
        shown = False
        if page is not None and not page.missing_layout:
            for block in ordered_blocks(page.blocks):
                if block.type in _HIDDEN:
                    continue
                if block.type in MEDIA_TYPES:
                    node = _media_node(block)
                    if valid_box(block.bbox) or node.raw_text or node.latex:
                        items.append(node)
                        block_nodes[block.id] = node.id
                        shown = True
                    continue
                seg = by_block.get(block.id)
                if seg is not None:
                    if index in published and translated(seg):
                        translated_pages.add(index)
                    if seg.id in emitted or (seg.id in with_geometry and not valid_box(block.bbox)):
                        block_nodes[block.id] = f"s-{seg.id}"
                        shown = True
                        continue
                text = _text_node(block, seg, titles)
                if text is None:
                    continue
                if seg is not None:
                    emitted.add(seg.id)
                block_nodes[block.id] = text.id
                shown = True
                if block.id in front_ids:
                    front.append(text)
                else:
                    items.append(text)
            # 图中文字的跳转落到容纳它的原图，正文中不再复写一遍。
            figures = [n for n in items if isinstance(n, MediaNode) and n.block.type == BlockType.FIGURE]
            for block in page.blocks:
                if block.type != BlockType.FIGURE_TEXT or not valid_box(block.bbox):
                    continue
                figure = next((n for n in figures if n.block.bbox.contains_point(*block.bbox.center)), None)
                if figure:
                    block_nodes[block.id] = figure.id
        body.extend(_attach_media(items))
        if not shown:
            body.append(PageGap(index, reason))
    if not front and all(isinstance(node, PageGap) for node in body):
        return None
    return FlowContent(front, body, sorted(translated_pages), block_nodes)
