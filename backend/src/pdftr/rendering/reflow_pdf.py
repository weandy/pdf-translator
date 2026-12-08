"""按逐段结构生成单栏学术 PDF，并在分页完成后回填链接和书签。"""

from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, replace
from pathlib import Path
from typing import NamedTuple

import pymupdf

from pdftr.domain.reflow import FlowContent, FlowNode, MediaNode, PageGap, TextNode
from pdftr.rendering.artifacts import pdf_destination
from pdftr.rendering.export import ExportMode, _formula_images, insert_external
from pdftr.rendering.flow_text import RICH_TOKEN, FlowSide, caption_number, compact_text
from pdftr.rendering.links import FlowLink
from pdftr.rendering.markdown import CropProvider
from pdftr.rendering.typeset import latex_to_rich_text, wants_indent
from pdftr.rendering.typesetter import FontSet, Line, OrderedTextWriter, Token, Typesetter

PAGE_WIDTH, PAGE_HEIGHT = 595.28, 841.89
MARGIN, TOP = 48.0, 50.0
BOTTOM = PAGE_HEIGHT - MARGIN
HEIGHT, WIDTH = BOTTOM - TOP, PAGE_WIDTH - 2 * MARGIN
BATCH_PAGES, BATCH_IMAGE_BYTES = 8, 32 * 1024 * 1024
SOURCE_INK = (90 / 255, 98 / 255, 106 / 255)
SOURCE_RULE = (196 / 255, 204 / 255, 212 / 255)
TARGET_INK = (26 / 255, 29 / 255, 32 / 255)
GRAY = (0.46, 0.49, 0.52)
_HEAD_SIZES = [(16, 20), (12.5, 15), (11, 13), (10, 11.5), (9.5, 10.5)]


class Anchor(NamedTuple):
    page: int
    x: float
    y: float


@dataclass(slots=True)
class TextLine:
    line: Line
    baseline: float
    height: float
    size: float
    offset: int = 0
    indent: bool = False
    gap: float = 0.0
    source_rule: bool = False
    side: FlowSide = "source"

    @property
    def extent(self) -> float:
        return self.height + self.gap


@dataclass(slots=True)
class Paragraph:
    node: TextNode
    lines: list[TextLine]
    images: dict[str, tuple[bytes, float, float]]
    after: float
    keep: float


def _png_size(data: bytes) -> tuple[int, int]:
    if data.startswith(b"\x89PNG\r\n\x1a\n") and len(data) >= 24:
        return int.from_bytes(data[16:20]), int.from_bytes(data[20:24])
    return 0, 0


def _break_wide_tokens(tokens: Sequence[Token], limit: float) -> list[Token]:
    out: list[Token] = []
    for token in tokens:
        if token.kind != "word" or token.width <= limit:
            out.append(token)
            continue
        first = True
        for run in token.runs:
            for ch in run.text:
                width = run.font.text_length(ch, fontsize=run.size)  # pyright: ignore[reportArgumentType]
                out.append(replace(
                    token, runs=[replace(run, text=ch, width=width)], width=width,
                    attach=token.attach or not first,
                ))  # fmt: skip
                first = False
    return out


class _Paginator:
    def __init__(
        self,
        out: Path,
        source: pymupdf.Document,
        fonts: FontSet,
        mode: ExportMode,
        links: Mapping[str, Sequence[FlowLink]],
        title: str,
    ) -> None:
        self.out = out
        self.source = source
        self.ts = Typesetter(fonts)
        self.mode = mode
        self.links = links
        self.title = title
        self.batch = pymupdf.open()
        self.output_pages = 0
        self.image_bytes = 0
        self.pos = TOP
        self.page_number = -1
        self.writer: OrderedTextWriter
        self.anchors: dict[tuple[str, FlowSide], Anchor] = {}
        self.original_pages: dict[int, Anchor] = {}
        self.pending: list[tuple[int, pymupdf.Rect, FlowLink]] = []
        self.bookmarks: list[tuple[int, str, str, FlowSide]] = []

    @property
    def remaining(self) -> float:
        return BOTTOM - self.pos

    def _label(self, text: str, y: float, *, center: bool = False) -> None:
        font_size = 8.0
        tokens = self.ts.tokenize(text, "body", font_size, lambda _: None)
        lines, bases, _ = self.ts.layout(tokens, WIDTH, font_size, 1.3, False)
        glyphs = list(self.ts.position((MARGIN, y), WIDTH, lines[:1], bases[:1], font_size,
                                       "center" if center else "left", False))  # fmt: skip
        self.writer.draw(glyphs, GRAY, lambda _: None)

    def _finish_page(self) -> None:
        if self.page_number >= 0:
            self._label(str(self.page_number + 1), PAGE_HEIGHT - 31, center=True)
            self.writer.flush()

    def _flush_batch(self) -> None:
        if not len(self.batch):
            return
        self.batch.subset_fonts()
        if not self.output_pages:
            self.batch.save(self.out, garbage=3, deflate=True, use_objstms=1)
        else:
            # 每批追加到磁盘，避免在合并阶段持有其他批次的解码位图。
            with pymupdf.open(self.out) as output:
                output.insert_pdf(self.batch, links=False, annots=False)
                output.saveIncr()
        self.output_pages += len(self.batch)
        self.batch.close()
        self.batch = pymupdf.open()
        self.image_bytes = 0
        pymupdf.TOOLS.store_shrink(100)

    def new_page(self, *, flush: bool = False) -> None:
        self._finish_page()
        if flush or len(self.batch) >= BATCH_PAGES:
            self._flush_batch()
        page = self.batch.new_page(width=PAGE_WIDTH, height=PAGE_HEIGHT)
        self.page_number += 1
        self.writer = OrderedTextWriter(page)
        self.pos = TOP
        if self.page_number > 0 and self.title:
            self._label(self.title, 21)

    def ensure(self, height: float, *, image_bytes: int = 0) -> None:
        flush = self.image_bytes > 0 and self.image_bytes + image_bytes > BATCH_IMAGE_BYTES
        if flush or (height > self.remaining + 0.01 and self.pos > TOP):
            self.new_page(flush=flush)

    def prepare(self, node: TextNode) -> Paragraph:
        pair = node.target is not None and self.mode == "dual" and bool(node.source.strip())
        sides: list[tuple[FlowSide, str]] = []
        if node.target is not None:
            sides.append(("target", node.target))
        if pair or node.target is None:
            sides.append(("source", node.source))
        images = _formula_images(self.source, node.segment) if node.segment is not None else {}
        output: list[TextLine] = []
        gap_after = 12.0 if node.role == "title" else 8.0
        for side, raw in sides:
            source_rule = side == "source" and pair
            role = node.role
            heading = role in ("title", "heading")
            index = 0 if source_rule else 1
            if heading:
                size, pitch = _HEAD_SIZES[node.level or 0][index], 1.3
            elif role == "caption":
                size, pitch = (8, 9)[index], (1.4, 1.5)[index]
            elif role == "footnote":
                size, pitch = (7.5, 8.5)[index], (1.4, 1.5)[index]
            else:
                size, pitch = (9.5, 11)[index], (1.4, 1.5)[index]
            indent = bool(side == "target" and node.segment and wants_indent(node.block, node.segment, True))
            width = WIDTH - (8 if source_rule else 0)

            def image_size(key: str, width: float = width) -> tuple[float, float] | None:
                if key not in images:
                    return None
                _, w, h = images[key]
                scale = min(1.0, width / max(w, 0.01), (0.18 * HEIGHT) / max(h, 0.01))
                return w * scale, h * scale

            tokens = self.ts.tokenize(
                raw,
                "heading" if heading else role,
                size,
                image_size,
                caption_number(raw) if role == "caption" else "",
                formulas=node.formula_values,
                located_formulas=node.segment.formula_refs if node.segment else (),
            )
            tokens = _break_wide_tokens(tokens, width - (size * 2 if indent else 0))
            lines, bases, _ = self.ts.layout(
                tokens, width, size, pitch, indent, balance_heading=heading, balance_caption=role == "caption"
            )
            starts = []
            advance = 0.0
            for line, base in zip(lines, bases, strict=True):
                img = max((tok.height for tok in line.tokens if tok.kind == "image"), default=0)
                line_height = max(size * pitch, img + size * (pitch - 1))
                starts.append((base - advance, line_height))
                advance += line_height
            offset = 0
            for i, (line, (base, extent)) in enumerate(zip(lines, starts, strict=True)):
                output.append(TextLine(
                    line, base, extent, size, offset, indent and i == 0,
                    4 if output and i == 0 else 0, source_rule, side,
                ))  # fmt: skip
                offset += sum(
                    len(compact_text(run.text)) for token in line.tokens if token.track_links for run in token.runs
                )

        keep = sum(line.extent for line in output[:2])
        if pair:
            target_height = sum(line.extent for line in output if line.side == "target")
            if 0 < target_height <= 0.35 * HEIGHT:
                keep = target_height + sum(line.extent for line in [row for row in output if row.source_rule][:2])
        if node.role in ("title", "heading"):
            keep = sum(line.extent for line in output)
        return Paragraph(node, output, images, gap_after, keep)

    def _draw_line(self, para: Paragraph, row: TextLine) -> None:
        node, side = para.node, row.side
        y = self.pos + row.gap
        left = MARGIN + (8 if row.source_rule else 0)
        anchor = Anchor(self.page_number, left, y)
        self.anchors.setdefault((node.id, side), anchor)
        self.original_pages.setdefault(node.block.page, anchor)
        if row.source_rule:
            self.writer.page.draw_line((MARGIN, y), (MARGIN, y + row.height), color=SOURCE_RULE, width=0.75)
        drawn = list(self.ts.position((left, y), PAGE_WIDTH - MARGIN - left, [row.line], [row.baseline],
                                       row.size, "justify", row.indent))  # fmt: skip
        links = self.links.get(node.id, ())
        ranges = [(link.from_cp, link.to_cp, i) for i, link in enumerate(links) if link.side == side]
        hits = self.writer.draw(
            drawn,
            SOURCE_INK if row.source_rule else TARGET_INK,
            lambda key: para.images[key][0] if key in para.images else None,
            ranges,
            row.offset,
        )
        self.pending.extend((self.page_number, rect, links[i]) for i, rects in hits.items() for rect in rects)
        self.pos += row.extent

    def _rows(self, para: Paragraph, rows: Sequence[TextLine], *, with_media: bool = False) -> None:
        index = 0
        while index < len(rows):
            count = 0
            room = self.remaining
            for row in rows[index:]:
                if row.extent > room:
                    break
                count += 1
                room -= row.extent
            left = len(rows) - index
            if left > count:
                keep_media = with_media and index == 0 and count > 0
                if self.pos > TOP and not keep_media and (count < 2 or (count == 2 and left == 3)):
                    self.new_page()
                    continue
                if left - count == 1 and count > 2:
                    count -= 1
            for row in rows[index : index + max(1, count)]:
                weight = sum(
                    w * h * 3
                    for tok in row.line.tokens
                    if tok.kind == "image" and tok.image in para.images
                    for w, h in [_png_size(para.images[tok.image][0])]
                )
                self.ensure(row.extent, image_bytes=weight)
                self.image_bytes += weight
                self._draw_line(para, row)
            index += max(1, count)

    def text(self, para: Paragraph, next_keep: float = 0) -> None:
        node = para.node
        heading = node.role in ("title", "heading")
        if heading and para.keep + para.after + next_keep <= HEIGHT:
            self.ensure(para.keep + para.after + next_keep)
        else:
            self.ensure(min(para.keep, HEIGHT))
        if heading and para.lines:
            previous = self.bookmarks[-1][0] if self.bookmarks else 0
            level = min((node.level or 0) + 1, previous + 1)
            title = " ".join(RICH_TOKEN.sub("", node.target or node.source).split())
            self.bookmarks.append((level, title, node.id, para.lines[0].side))
        self._rows(para, para.lines)
        self.pos += para.after

    def media(self, node: MediaNode, crop: CropProvider) -> None:
        data = None
        if path := crop(node):
            with suppress(FileNotFoundError):
                data = path.read_bytes()
        width_px, height_px = _png_size(data or b"")
        before = [self.prepare(child) for child in node.before]
        after = [self.prepare(child) for child in node.after]
        prefix: list[tuple[Paragraph, Sequence[TextLine]]] = []
        tails: list[tuple[Paragraph, Sequence[TextLine]]] = []
        reserve = 0.0
        for para in before:
            total = sum(r.extent for r in para.lines)
            count = len(para.lines) if total + reserve <= 0.48 * HEIGHT else min(2, len(para.lines))
            rows = para.lines[:count]
            prefix.append((para, rows))
            if count < len(para.lines):
                tails.append((para, para.lines[count:]))
            reserve += sum(r.extent for r in rows) + 4
        following = next((rows for _, rows in tails), after[0].lines if after else [])
        after_height = sum(r.extent for r in following)
        if after_height > 0.4 * HEIGHT:
            after_height = sum(r.extent for r in following[:2])
        reserve += after_height + 6
        if data and width_px and height_px:
            natural = min(HEIGHT, height_px * min(WIDTH / width_px, 1 / 3))
            weight = width_px * height_px * 3
            self.ensure(min(natural, 90) + reserve, image_bytes=weight)
            for para, rows in prefix:
                self._rows(para, rows)
                self.pos += 4
            # 先留出同页图注，再用裁图原始比例占据剩余高度。
            height = min(natural, max(1, self.remaining - after_height - 6))
            width = min(WIDTH, height * width_px / height_px)
            left = (PAGE_WIDTH - width) / 2
            anchor = Anchor(self.page_number, left, self.pos)
            self.original_pages.setdefault(node.block.page, anchor)
            self.anchors[node.id, "source"] = anchor
            self.writer.image(pymupdf.Rect(left, self.pos, left + width, self.pos + height), data)
            self.image_bytes += weight
            self.pos += height + 6
        else:
            for para in before:
                self.text(para)
            if node.latex:
                label = latex_to_rich_text(node.latex)
                if node.formula_number:
                    label += f"  {node.formula_number}"
            elif node.raw_text:
                for line in node.raw_text.splitlines():
                    self.literal(line, node.block.page, node.id, space=11)
                label = ""
            else:
                label = f"原 PDF 第 {node.block.page + 1} 页插图"
            if label:
                self.literal(label, node.block.page, node.id)
            tails.clear()
        for i, (para, rows) in enumerate(tails):
            self._rows(para, rows, with_media=i == 0)
            self.pos += para.after
        for i, para in enumerate(after):
            if data and width_px and height_px and not tails and i == 0:
                # 超长图注按预留的首部开始，不受正文双语整组的避孤行门槛影响。
                self._rows(para, para.lines, with_media=True)
                self.pos += para.after
            else:
                self.text(para)

    def literal(self, text: str, source_page: int, node_id: str, *, space: float = 16) -> None:
        self.ensure(space)
        anchor = Anchor(self.page_number, MARGIN, self.pos)
        self.original_pages.setdefault(source_page, anchor)
        self.anchors.setdefault((node_id, "source"), anchor)
        self._label(text, self.pos)
        self.pos += space

    def _target(self, node_id: str | None, side: FlowSide, page: int | None = None) -> Anchor | None:
        if node_id is not None:
            for candidate in (side, "target", "source"):
                if anchor := self.anchors.get((node_id, candidate)):
                    return anchor
        return self.original_pages.get(page) if page is not None else None

    def finish(self) -> None:
        self._finish_page()
        self._flush_batch()
        with pymupdf.open(self.out) as pdf:
            for number, rect, link in self.pending:
                if link.uri:
                    insert_external(pdf[number], rect, link.uri)
                elif target := self._target(link.dest_node_id, link.side, link.dest_page):
                    pdf[number].insert_link(
                        {
                            "kind": pymupdf.LINK_GOTO,
                            "from": rect,
                            "page": target.page,
                            "to": pymupdf.Point(target.x, target.y),
                        }
                    )
            toc = []
            for level, title, node_id, side in self.bookmarks:
                if anchor := self._target(node_id, side):
                    toc.append(
                        [
                            level,
                            title,
                            anchor.page + 1,
                            {
                                "kind": pymupdf.LINK_GOTO,
                                "page": anchor.page,
                                "to": pymupdf.Point(anchor.x, anchor.y),
                            },
                        ]
                    )
            if toc:
                pdf.set_toc(toc, collapse=0)
            if toc or self.pending:
                pdf.saveIncr()


def export_reflow_pdf(
    original: Path,
    out: Path,
    flow: FlowContent | None,
    mode: ExportMode,
    links: Mapping[str, Sequence[FlowLink]],
    crop: CropProvider,
    *,
    title: str = "",
    font_dir: Path | None = None,
) -> None:
    with pdf_destination(out) as temp, pymupdf.open(original) as source:
        paginator = _Paginator(temp, source, FontSet.load(font_dir), mode, links, title)
        try:
            paginator.new_page()
            nodes: list[FlowNode] = [*flow.front_matter, *flow.nodes] if flow is not None else []
            prepared: dict[int, Paragraph] = {}

            def following_height(index: int) -> float:
                """短段连续出现时，为后续至少两行留出空间。"""
                height, lines = 0.0, 0
                for offset, item in enumerate(nodes[index + 1 :], index + 1):
                    if isinstance(item, TextNode):
                        following = prepared.get(offset)
                        if following is None:
                            following = prepared[offset] = paginator.prepare(item)
                        height += following.keep
                        if item.role not in ("title", "heading"):
                            lines += len(following.lines)
                        if lines >= 2 or height >= HEIGHT:
                            return height
                        height += following.after
                    elif isinstance(item, MediaNode):
                        return height + 90
                    else:
                        lines += 1
                        height += 16
                        if lines >= 2:
                            break
                return height

            for i, node in enumerate(nodes):
                if isinstance(node, TextNode):
                    para = prepared.pop(i, None) or paginator.prepare(node)
                    keep = following_height(i) if node.role in ("title", "heading") else 0.0
                    paginator.text(para, keep)
                elif isinstance(node, MediaNode):
                    paginator.media(node, crop)
                elif isinstance(node, PageGap):
                    paginator.literal(f"原 PDF 第 {node.page + 1} 页", node.page, node.id)
            paginator.finish()
        finally:
            paginator.batch.close()
