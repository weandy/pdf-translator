"""验证重排 PDF 的真实字形、分页、书签及图片缓存接口。"""

from typing import Literal

import pymupdf
import pytest

from pdftr.domain.geometry import Rect
from pdftr.domain.ir import Block, BlockStyle, BlockType, FormulaRef, Segment, SegmentStatus
from pdftr.domain.reflow import FlowContent, FlowRole, MediaNode, TextNode
from pdftr.rendering import reflow_pdf
from pdftr.rendering.background import crop_block_png
from pdftr.rendering.flow_text import visible_stream
from pdftr.rendering.links import FlowLink


def block(bid, kind=BlockType.TEXT):
    return Block(
        id=bid, page=0, type=kind, bbox=Rect.of((30, 50, 500, 150)), order=0,
        style=BlockStyle(font_size=10), translatable=True,
    )  # fmt: skip


def node(
    bid,
    source,
    target=None,
    *,
    role: FlowRole = "paragraph",
    level: Literal[0, 1, 2, 3, 4] | None = None,
    formulas=None,
    refs=None,
):
    return TextNode(block(bid), role, level, Segment(
        id=bid, job_id="synthetic", block_ids=[bid], source=source,
        target=target, status=SegmentStatus.DONE, formulas=formulas or {}, formula_refs=refs or {},
    ))  # fmt: skip


def test_reflow_pdf_bilingual_order_colors_page_size_and_bookmarks(tmp_path):
    original = tmp_path / "original.pdf"
    dest = tmp_path / "reflow.pdf"
    with pymupdf.open() as pdf:
        pdf.new_page()
        pdf.save(original)
    title = node("title", "Synthetic source title", "Translated title", role="title", level=0)
    paragraph = node("para", "Read linked text here.", "Target paragraph.")
    body = [node(f"p{i}", f"Paragraph {i}: " + ("review source data and methods " * 48)) for i in range(10)]
    heading = node("next", "Original chapter heading", "Translated chapter heading", role="heading", level=1)
    after = node("next-body", "Start next chapter " + ("and continue discussion " * 20))
    content = FlowContent([title], [paragraph, *body, heading, after], [0], {})
    source = visible_stream(paragraph.source).compact
    lo, hi = source.index("linkedtext"), source.index("linkedtext") + len("linkedtext")
    links = {
        paragraph.id: [
            FlowLink("source", paragraph.block.id, lo, hi, "key", dest_node_id=heading.id, dest_page=0),
            FlowLink("target", paragraph.block.id, 0, 6, "key", dest_node_id=heading.id, dest_page=0),
        ]
    }
    reflow_pdf.export_reflow_pdf(original, dest, content, "dual", links, lambda _: None, title="Short header")
    with pymupdf.open(dest) as pdf:
        first = pdf[0]
        assert (first.rect.width, first.rect.height) == pytest.approx((595.28, 841.89), abs=0.01)
        assert first.search_for("Translated title")[0].y0 < first.search_for("Synthetic source title")[0].y0
        assert first.search_for("Target paragraph.")[0].y0 < first.search_for("Read linked text here.")[0].y0
        assert any(draw["width"] == pytest.approx(0.75) for draw in first.get_drawings())
        spans = [
            sp
            for b in first.get_textpage().extractDICT()["blocks"]
            if b["type"] == 0
            for line in b["lines"]
            for sp in line["spans"]
        ]
        assert any(s["color"] == 0x1B4F8A and "linked text" in s["text"] for s in spans)
        assert any(s["color"] == 0x5A626A and "Synthetic source title" in s["text"] for s in spans)
        assert any(s["color"] == 0x1A1D20 and "Translated title" in s["text"] for s in spans)
        headings = pdf.get_toc(simple=False)
        assert [r[:2] for r in headings] == [[1, "Translated title"], [2, "Translated chapter heading"]]
        target_goto, source_goto = sorted(first.get_links(), key=lambda link: link["from"].y0)
        target = pdf[target_goto["page"]]
        assert target_goto["page"] >= 1 and target_goto["page"] == source_goto["page"] == headings[1][2] - 1
        assert target_goto["to"].y == pytest.approx(headings[1][3]["to"].y, abs=0.01)
        assert target_goto["to"].y < source_goto["to"].y
        assert target.search_for("Original chapter heading") and target.search_for("Start next chapter")


def test_short_translation_requires_room_for_two_source_lines(tmp_path):
    with pymupdf.open() as original:
        original.new_page()
        pager = reflow_pdf._Paginator(tmp_path / "reflow.pdf", original, reflow_pdf.FontSet.load(None), "dual", {}, "")
        try:
            pager.new_page()
            paragraph = node("para", "A longer synthetic source sentence. " * 18, "简短译文。")
            prepared = pager.prepare(paragraph)
            translation = [row for row in prepared.lines if row.side == "target"]
            source = [row for row in prepared.lines if row.source_rule]
            assert len(translation) == 1 and len(source) >= 3
            assert translation[0].size > source[0].size and source[0].gap == 4
            assert prepared.keep == pytest.approx(translation[0].extent + source[0].extent + source[1].extent)
            pager.pos = reflow_pdf.BOTTOM - (prepared.keep - source[1].extent / 2)
            pager.text(prepared)
            assert pager.anchors[paragraph.id, "target"].page == pager.anchors[paragraph.id, "source"].page == 1
        finally:
            pager.batch.close()


def test_media_stays_with_caption_across_pdf_batches_and_inline_formula_uses_original(tmp_path, monkeypatch):
    monkeypatch.setattr(reflow_pdf, "BATCH_PAGES", 1)
    original = tmp_path / "original.pdf"
    out = tmp_path / "mono.pdf"
    cached = tmp_path / "crop.png"
    with pymupdf.open() as pdf:
        page = pdf.new_page(width=550, height=800)
        page.draw_rect(pymupdf.Rect(30, 50, 500, 730), fill=(0.1, 0.5, 0.7))
        page.insert_text((95, 758), "x+2", fontsize=13)
        pdf.save(original)
    figure = block("figure", BlockType.FIGURE).model_copy(update={"bbox": Rect.of((30, 50, 500, 730))})
    cached.write_bytes(crop_block_png(original, 0, figure.bbox))
    media = [MediaNode(figure.model_copy(update={"id": f"fig-{i}"}), after=[
        node(f"caption-{i}", f"Source caption {i}", f"Fig. {i + 1}: Translated caption", role="caption"),
    ]) for i in range(3)]  # fmt: skip
    math = node("inline", "Formula <m1/> shown", "Edited formula <m1/> shown", formulas={"m1": "CHANGED"},
                refs={"m1": FormulaRef(page=0, bbox=Rect.of((92, 744, 125, 762)))})  # fmt: skip
    reflow_pdf.export_reflow_pdf(original, out, FlowContent([], [*media, math], [0], {}), "mono", {}, lambda _: cached)
    with pymupdf.open(out) as pdf:
        assert len(pdf) >= 3
        for i in range(3):
            matches = [page for page in pdf if page.search_for(f"Fig. {i + 1}: Translated caption")]
            assert len(matches) == 1 and matches[0].get_images()
            assert not matches[0].search_for("Source caption")
        formula_pages = [page for page in pdf if page.search_for("Edited formula")]
        assert len(formula_pages) == 1 and formula_pages[0].get_images()
        assert not formula_pages[0].search_for("CHANGED")
