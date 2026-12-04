"""目录：以 PDF 书签为准，没有书签时用标题块按编号定层级，并配上译文。"""

from pathlib import Path

import pymupdf

from pdftr.domain.geometry import Rect
from pdftr.domain.ir import Block, BlockStyle, BlockType, DocMeta, Document, Page, Segment, SegmentStatus, Span
from pdftr.extraction.outline import pdf_outline
from pdftr.pipeline.usecases import build_outline
from pdftr.rendering.export import export_pdf_to_path


def _pdf(tmp_path: Path, toc: list | None = None) -> Path:
    doc = pymupdf.open()
    for _ in range(3):
        doc.new_page(width=600, height=800)
    if toc:
        doc.set_toc(toc)
    path = tmp_path / "x.pdf"
    doc.save(path)
    return path


def _doc(titles: list[tuple[int, str]], levels: dict[str, int] | None = None) -> tuple[Document, list[Segment]]:
    blocks, segs = [], []
    for i, (page, text) in enumerate(titles):
        box = Rect(x0=50, y0=100 + i * 20, x1=300, y1=112 + i * 20)
        span = Span(text=text, bbox=box, size=10)
        b = Block(
            id=f"p{page}-b{i}", page=page, type=BlockType.TITLE, level=(levels or {}).get(text), bbox=box, order=i,
            spans=[span],
                  style=BlockStyle(font_size=10), translatable=True)  # fmt: skip
        blocks.append(b)
        segs.append(Segment(id=f"s{i}", job_id="0123456789abcdef", block_ids=[b.id], source=text,
                            target=f"译:{text}", status=SegmentStatus.DONE))  # fmt: skip
    pages = [Page(index=n, width=600, height=800, blocks=[b for b in blocks if b.page == n]) for n in range(3)]
    return Document(job_id="0123456789abcdef", pages=pages, meta=DocMeta(title="Paper Title")), segs


def test_dual_bookmarks_keep_outline_when_a_file_action_has_no_local_page(tmp_path: Path) -> None:
    src, dst = tmp_path / "source.pdf", tmp_path / "dual.pdf"
    with pymupdf.open() as pdf:
        pdf.new_page(width=600, height=800)
        pdf.set_toc([[1, "Chapter", 1], [2, "Remote file", -1], [2, "Web appendix", -1]])
        _, remote, web = pdf.get_toc(simple=False)
        pdf.xref_set_key(remote[3]["xref"], "A", "<</S/GoToR/F(remote.pdf)/D[0 /XYZ 10 50 0]>>")
        pdf.xref_set_key(web[3]["xref"], "A", "<</S/URI/URI(https://example.test/)>>")
        pdf.save(src)
    doc = Document(job_id="synthetic", pages=[Page(index=0, width=600, height=800)])
    export_pdf_to_path(src, src, doc, [], mode="dual", out=dst)
    with pymupdf.open(dst) as pdf:
        toc = pdf.get_toc(simple=False)
        assert [row[:3] for row in toc] == [[1, "Chapter", 1], [2, "Remote file", -1], [2, "Web appendix", -1]]
        assert [row[3]["kind"] for row in toc] == [pymupdf.LINK_GOTO, pymupdf.LINK_NONE, pymupdf.LINK_URI]
        assert toc[2][3]["uri"] == "https://example.test/"


def test_bookmarks_win_and_get_translations(tmp_path: Path):
    pdf = _pdf(tmp_path, [[1, "Introduction", 1], [2, "Encoder Stacks", 2]])
    assert [(i.title, i.level, i.page) for i in pdf_outline(pdf)] == [("Introduction", 1, 0), ("Encoder Stacks", 2, 1)]
    doc, segs = _doc([(0, "Paper Title"), (0, "1 Introduction"), (1, "3.1 Encoder Stacks")])
    items = build_outline(pdf, doc, segs)
    assert [(i.title, i.translated, i.segment_id) for i in items] == [
        ("Introduction", "译:1 Introduction", "s1"),
        ("Encoder Stacks", "译:3.1 Encoder Stacks", "s2"),
    ]


def test_bookmarks_use_the_paper_title_and_only_the_run_in_heading_prefix(tmp_path: Path) -> None:
    pdf = _pdf(tmp_path, [[1, "Paper Title", 1], [2, "Introduction", 1], [2, "Acknowledgments", 2]])
    doc, segs = _doc([(0, "Paper Title"), (0, "1 Introduction"), (1, "Acknowledgments")])
    body = doc.pages[1].blocks[0]
    body.type = BlockType.TEXT
    segs[0].target = "论文题名"
    segs[2].source = "<b>Acknowledgments</b> Research time was provided by the lab."
    segs[2].target = "<b>致谢</b> 实验室提供了研究时间。"
    items = build_outline(pdf, doc, segs)
    assert [(i.segment_id, i.translated) for i in items] == [
        ("s0", "论文题名"),
        ("s1", "译:1 Introduction"),
        ("s2", "致谢"),
    ]
    segs[0].status = SegmentStatus.FAILED
    assert build_outline(pdf, doc, segs)[0].translated == ""


def test_bookmarks_recognize_plain_and_italic_run_in_headings(tmp_path: Path) -> None:
    pdf = _pdf(tmp_path, [[1, "Results", 1], [2, "Resource use", 1], [2, "Response time", 1]])
    doc, segs = _doc([(0, "Results"), (0, "Resource use"), (0, "Response time")])
    for b in doc.pages[0].blocks[1:]:
        b.type = BlockType.TEXT
    segs[1].source = "Resource use. The method uses less memory."
    segs[1].target = "资源用量。该方法占用的内存更少。"
    segs[2].source = "<i><b>Response time</b></i>. We report the median."
    segs[2].target = "<b><i>响应时间</i></b>。本文报告中位数。"
    assert [(x.segment_id, x.translated) for x in build_outline(pdf, doc, segs)] == [
        ("s0", "译:Results"), ("s1", "资源用量"), ("s2", "响应时间"),
    ]  # fmt: skip


def test_without_bookmarks_titles_are_levelled_by_numbering(tmp_path: Path):
    doc, segs = _doc([(0, "Paper Title"), (0, "Abstract"), (1, "3. Method"), (1, "3.1. Model"), (2, "A.2 Proofs")])
    items = build_outline(_pdf(tmp_path), doc, segs)
    # 论文标题不进目录；“3.” 一级、“3.1.” 二级、“A.2” 二级
    assert [(i.title, i.level, i.page) for i in items] == [
        ("Abstract", 1, 0), ("3. Method", 1, 1), ("3.1. Model", 2, 1), ("A.2 Proofs", 2, 2)
    ]  # fmt: skip
    assert items[1].top == 140 and items[1].translated == "译:3. Method"


def test_bookmark_that_does_not_match_text_falls_back_to_nearest_heading(tmp_path: Path):
    doc = pymupdf.open()
    doc.new_page(width=600, height=800)
    doc.set_toc([[1, "Overview", 1, {"kind": pymupdf.LINK_GOTO, "page": 0, "to": pymupdf.Point(50, 118)}]])
    pdf = tmp_path / "y.pdf"
    doc.save(pdf)
    d, segs = _doc([(0, "Paper Title"), (0, "1 Introduction and Motivation")])  # 书签文字与标题对不上
    (item,) = build_outline(pdf, d, segs)
    assert item.segment_id == "s1" and abs(item.top - 118) < 1


def test_parser_heading_level_is_kept_when_numbering_is_absent(tmp_path: Path):
    doc, segs = _doc(
        [(0, "Paper Title"), (0, "Background"), (1, "Details")],
        levels={"Background": 2, "Details": 3},
    )
    items = build_outline(_pdf(tmp_path), doc, segs)
    assert [(item.title, item.level) for item in items] == [("Background", 2), ("Details", 3)]


def test_outline_uses_roman_chapters_to_infer_lettered_sections(tmp_path: Path):
    doc, segs = _doc(
        [(0, "A. Standalone"), (1, "I. Setup"), (1, "A. Samples"), (1, "B. Cases"), (1, "C. Notes"),
         (2, "II. Checks"), (2, "C. Direct C"), (2, "D. Summary"), (2, "A. Details")],
        levels={"A. Details": 3},
    )  # fmt: skip
    assert [item.level for item in build_outline(_pdf(tmp_path), doc, segs)] == [1, 1, 2, 2, 2, 1, 2, 2, 3]


def test_numbered_headings_override_flat_parser_levels(tmp_path: Path):
    flat_titles = [
        (0, "Paper Title"),
        (0, "Abstract"),
        (0, "1 Introduction"),
        (1, "3 Model Architecture"),
        (1, "3.1 Encoder"),
        (2, "3.2.1 Scaled"),
        (2, "References"),
    ]
    levels = {title: (1 if title == "Paper Title" else 2) for _, title in flat_titles}
    doc, segs = _doc(flat_titles, levels=levels)
    items = build_outline(_pdf(tmp_path), doc, segs)
    assert [(i.title, i.level) for i in items] == [
        ("Abstract", 1),
        ("1 Introduction", 1),
        ("3 Model Architecture", 1),
        ("3.1 Encoder", 2),
        ("3.2.1 Scaled", 3),
        ("References", 1),
    ]
