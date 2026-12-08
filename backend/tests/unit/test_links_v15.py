"""验证原注释归属、双侧整段匹配、重复锚点与二维目标。"""

import pymupdf

from pdftr.domain.geometry import Rect
from pdftr.domain.ir import Block, BlockStyle, BlockType, Document, Page, Segment, SegmentStatus, Span
from pdftr.domain.reflow import reflow
from pdftr.rendering.flow_text import compute_render_key, visible_stream
from pdftr.rendering.links import VERSION, PdfLink, extract_links, locate_flow_links


def block(bid, bbox, text, *, page=0, kind=BlockType.TEXT, order=0):
    rect = Rect.of(bbox)
    return Block(
        id=bid, page=page, type=kind, bbox=rect, order=order, style=BlockStyle(font_size=11),
        translatable=kind != BlockType.REFERENCE, spans=[Span(bbox=rect, text=text, size=11)],
    )  # fmt: skip


def test_second_repeated_anchor_and_untranslated_reference_owner(tmp_path):
    original = tmp_path / "original.pdf"
    first = block("p0-b0", (38, 30, 450, 64), "old dataset and new dataset")
    ref = block("p0-b1", (38, 100, 450, 126), "[1] Reference DOI", kind=BlockType.REFERENCE, order=1)
    with pymupdf.open() as pdf:
        page = pdf.new_page(width=500, height=700)
        page.insert_text((40, 50), "old dataset and new dataset", fontsize=11)
        page.insert_text((40, 116), "[1] Reference DOI", fontsize=11)
        page.insert_link(
            {
                "kind": pymupdf.LINK_URI,
                "from": page.search_for("dataset")[1],
                "uri": "https://example.test/data",
            }
        )
        page.insert_link(
            {
                "kind": pymupdf.LINK_URI,
                "from": page.search_for("DOI")[0],
                "uri": "https://example.test/ref",
            }
        )
        pdf.save(original)
    doc = Document(job_id="synthetic", pages=[Page(index=0, width=500, height=700, blocks=[first, ref])])
    raw = extract_links(original, doc, [first.id])
    assert VERSION == 15
    assert [x.annotation_order for x in raw] == [0, 1]
    assert raw[0].source_block_id == raw[0].block_id == first.id
    assert (raw[0].anchor_count, raw[0].anchor_index) == (2, 1) and raw[0].prefix.endswith("new")
    assert raw[1].source_block_id == ref.id and raw[1].block_id is None

    seg = Segment(
        id="one", job_id=doc.job_id, block_ids=[first.id],
        source="old dataset and new dataset", target="旧 dataset 和新 dataset", status=SegmentStatus.DONE,
    )  # fmt: skip
    flow = reflow(doc, [seg], [0], 1)
    assert flow is not None and seg.target is not None
    located = locate_flow_links(doc.job_id, 1, doc, flow, raw)
    source, target = located["s-one"]
    assert source.from_cp == visible_stream(seg.source).compact.rindex("dataset")
    assert target.from_cp == visible_stream(seg.target).compact.rindex("dataset")
    assert target.render_key == compute_render_key(doc.job_id, 1, "s-one", "target", seg.target)
    assert located["b-p0-b1"][0].uri == "https://example.test/ref"
    assert all(
        (item.dest_node_id, item.dest_page, item.dest_y, item.dest_block_id) == (None, None, None, None)
        for group in located.values()
        for item in group
    )


def test_two_dimensional_destinations_formula_barrier_and_unsafe_scheme():
    left = block("left", (35, 35, 230, 55), "Left title", page=1, kind=BlockType.TITLE)
    right = block("right", (280, 35, 450, 55), "Right title", page=1, kind=BlockType.TITLE, order=1)
    part1 = block("part-one", (35, 70, 230, 115), "Read Section")
    part2 = block("part-two", (280, 70, 450, 115), "2.1 and abcdef", order=1)
    seg = Segment(
        id="joined", job_id="j", block_ids=[part1.id, part2.id], source="Read Section 2.1 and abcdef.",
        target="阅读第 2.1 节 abc<m1/>def", status=SegmentStatus.DONE,
    )  # fmt: skip
    doc = Document(job_id="j", pages=[
        Page(index=0, width=500, height=700, blocks=[part1, part2]),
        Page(index=1, width=500, height=700, blocks=[left, right]),
    ])  # fmt: skip
    flow = reflow(doc, [seg], [0, 1], 2)
    assert flow is not None
    make = lambda **kwargs: PdfLink(page=0, rect=part1.bbox, source_block_id=part1.id, **kwargs)  # noqa: E731
    result = locate_flow_links("j", 3, doc, flow, [
        make(anchor="Section 2.1", kind="section", dest_page=1, dest_x=299, dest_y=44),
        make(anchor="abcdef", uri="https://example.test/string"),
        make(anchor="Read", uri="javascript:alert(1)"),
    ])["s-joined"]  # fmt: skip
    source = [link for link in result if link.side == "source"]
    target = [link for link in result if link.side == "target"]
    assert len(source) == 2 and len(target) == 1
    assert source[0].dest_block_id == target[0].dest_block_id == right.id
    assert source[0].dest_node_id == f"b-{right.id}"
    assert source[0].to_cp <= source[1].from_cp
