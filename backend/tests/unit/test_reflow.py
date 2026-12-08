"""使用合成版面验证逐段排序、附属内容与缺页降级。"""

from pdftr.domain.geometry import Rect
from pdftr.domain.ir import Block, BlockStyle, BlockType, Document, Page, PageKind, Segment, SegmentStatus, Span
from pdftr.domain.reflow import MediaNode, PageGap, TextNode, ordered_blocks, reflow


def block(kind: BlockType, order: int, box, text="", *, page=0, orphan=False, latex=None, size=10) -> Block:
    bbox = Rect.of(box)
    return Block(
        id=f"p{page}-b{order}", type=kind, order=order, bbox=bbox, page=page, orphan=orphan,
        style=BlockStyle(font_size=size), translatable=bool(text), latex=latex,
        spans=[Span(bbox=bbox, text=text, size=size)] if text else [],
    )  # fmt: skip


def page(index, *blocks, **kwargs):
    return Page(index=index, width=600, height=800, blocks=list(blocks), **kwargs)


def test_front_matter_order_and_one_segment_per_logical_paragraph():
    title = block(BlockType.TITLE, 0, (40, 20, 540, 45), "Synthetic Paper Title", size=18)
    author = block(BlockType.TEXT, 1, (40, 52, 320, 62), "A. Tester, Test University")
    abstract = block(BlockType.TITLE, 2, (40, 80, 400, 96), "Abstract")
    left = block(BlockType.TEXT, 3, (40, 120, 240, 150), "The first half")
    right = block(BlockType.TEXT, 4, (320, 120, 560, 155), "and the next column")
    orphan = block(BlockType.TEXT, 99, (40, 159, 240, 178), "Lost paragraph", orphan=True)
    footer = block(BlockType.FOOTER, 100, (40, 780, 240, 798), "Running footer")
    continuation = block(BlockType.TEXT, 1, (40, 40, 240, 76), "and the next page", page=1)
    doc = Document(
        job_id="x", pages=[page(1, continuation), page(0, footer, right, orphan, abstract, title, left, author)]
    )
    seg = Segment(
        id="x-1", job_id="x", block_ids=[left.id, right.id, continuation.id],
        source="The first half and the next column and the next page",
        target="连续的逻辑段", status=SegmentStatus.DONE,
    )  # fmt: skip
    assert [b.id for b in ordered_blocks([right, orphan, left])] == [left.id, orphan.id, right.id]
    # 首页前导作者依实际物理页识别，不能依赖输入数组顺序。
    flow = reflow(doc, [seg], [0, 1], 2)
    assert flow is not None
    assert [n.id for n in flow.front_matter] == [f"b-{title.id}", f"b-{author.id}"]
    node = flow.front_matter[0]
    assert isinstance(node, TextNode) and node.role == "title" and node.level == 0
    assert [n.id for n in flow.nodes] == [f"b-{abstract.id}", "s-x-1", f"b-{orphan.id}"]
    assert flow.block_nodes[continuation.id] == flow.block_nodes[right.id] == "s-x-1"
    assert flow.translated_pages == [0, 1]


def test_figures_tables_notes_algorithms_and_formula_number():
    fig = block(BlockType.FIGURE, 0, (20, 30, 245, 110))
    inner = block(BlockType.FIGURE_TEXT, 1, (40, 60, 160, 80), "Only inside crop")
    figcap = block(BlockType.CAPTION, 2, (20, 114, 245, 130), "Fig. 1 Model")
    top = block(BlockType.CAPTION, 3, (345, 83, 550, 98), "Table 1. Counts")
    table = block(BlockType.TABLE, 4, (345, 100, 550, 159))
    note = block(BlockType.FOOTNOTE, 5, (345, 164, 550, 174), "Notes: Sample data")
    alg = block(BlockType.CODE, 6, (345, 215, 550, 300), "while x:\n    x -= 1")
    algcap = block(BlockType.CAPTION, 7, (345, 305, 550, 320), "Algorithm 1: Loop")
    math = block(BlockType.FORMULA, 8, (20, 330, 220, 360), latex=r"\begin{equation}x=3\tag{2.4}\end{equation}")
    doc = Document(job_id="x", pages=[page(0, fig, inner, figcap, top, table, note, alg, algcap, math)])
    flow = reflow(doc, [], [0], 1)
    assert flow is not None
    figure, table_node, algorithm, formula = flow.nodes
    assert all(isinstance(n, MediaNode) for n in flow.nodes)
    assert isinstance(figure, MediaNode) and [n.source for n in figure.after] == ["Fig. 1 Model"]
    assert flow.block_nodes[inner.id] == figure.id
    assert isinstance(table_node, MediaNode)
    assert [n.source for n in table_node.before] == ["Table 1. Counts"]
    assert [n.source for n in table_node.after] == ["Notes: Sample data"]
    assert isinstance(algorithm, MediaNode) and [n.source for n in algorithm.after] == ["Algorithm 1: Loop"]
    assert algorithm.raw_text == "while x:\n    x -= 1"
    assert isinstance(formula, MediaNode) and formula.latex == r"\begin{equation}x=3\end{equation}"
    assert formula.formula_number == "(2.4)"


def test_ambiguous_caption_and_intervening_prose_stay_in_flow():
    first = block(BlockType.FIGURE, 0, (0, 20, 130, 100))
    second = block(BlockType.FIGURE, 1, (130, 20, 260, 100))
    shared = block(BlockType.CAPTION, 2, (10, 106, 250, 116), "Figure 1: Ambiguous")
    body = block(BlockType.TEXT, 3, (300, 105, 560, 110), "Independent paragraph")
    third = block(BlockType.FIGURE, 4, (300, 20, 560, 100))
    separated = block(BlockType.CAPTION, 5, (300, 120, 560, 130), "Figure 2: Separated")
    result = reflow(Document(job_id="x", pages=[page(0, first, second, shared, body, third, separated)]), [], [0], 1)
    assert result is not None
    assert {n.id for n in result.nodes} == {f"b-{b.id}" for b in (first, second, shared, body, third, separated)}


def test_missing_pages_and_bad_boxes_degrade_locally():
    usable = block(BlockType.TEXT, 0, (30, 60, 20, 10), "Text survives damaged coordinates")
    omitted = block(BlockType.REFERENCE, 0, (10, 100, 200, 110), "[1] Unpublished with layout", page=5)
    pages = [page(0, usable), page(2, missing_layout=True), page(3, kind=PageKind.GARBLED), page(4), page(5, omitted)]
    result = reflow(Document(job_id="x", pages=pages), [], [0, 2, 3, 4], 6)
    assert result is not None
    assert [n.reason for n in result.nodes if isinstance(n, PageGap)] == [
        "not_published",
        "missing_layout",
        "unreadable",
        "empty",
    ]
    assert [n.source for n in result.nodes if isinstance(n, TextNode)] == [
        "Text survives damaged coordinates",
        "[1] Unpublished with layout",
    ]
    assert reflow(Document(job_id="x", pages=[page(0)]), [], [], 1) is None
