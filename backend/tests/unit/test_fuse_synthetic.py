"""端到端融合：按夹具里的坐标生成 PDF，再与夹具版面结果融合。"""

import json
from pathlib import Path

import pymupdf
import pytest

from pdftr.domain.chars import Char, CharPage
from pdftr.domain.geometry import Rect
from pdftr.domain.ir import BlockType, PageKind, SegmentStatus
from pdftr.domain.layout import LayoutBlock, LayoutLine, LayoutPage, LayoutResult, LayoutSpan
from pdftr.extraction.chars import extract
from pdftr.fusion.build import fuse
from pdftr.fusion.text_fix import restore_url_punctuation
from pdftr.parsing.mineru_normalize import normalize
from pdftr.rendering.background import make_background
from pdftr.rendering.export import _formula_images, _safe_bottom, export_pdf_to_path
from pdftr.translation.prompt import PROMPT_VERSION, expand_formulas
from pdftr.translation.segmenter import segment

FIXTURE = Path(__file__).parent.parent / "fixtures" / "mineru_layout_min.json"


def layout_block(order: int, kind: BlockType, coords: list[float], text: str = "") -> LayoutBlock:
    box = Rect.of(coords)
    lines = [LayoutLine(bbox=box, spans=[LayoutSpan(kind="text", content=text, bbox=box)])] if text else []
    return LayoutBlock(order=order, type=kind, bbox=box, lines=lines)


def single_page_layout(*blocks: LayoutBlock) -> LayoutResult:
    return LayoutResult(parser="synthetic", pages=[LayoutPage(index=0, width=600, height=800, blocks=list(blocks))])


def _native_row(text: str, x: int, y: int, line: int = 0) -> list[Char]:
    return [
        Char(c=c, bbox=Rect.of([x + i * 5, y, x + i * 5 + 5, y + 10]), line=line, size=10, font="Times", origin_y=y + 8)
        for i, c in enumerate(text)
    ]


@pytest.mark.parametrize(
    ("kind", "block_type", "source_type", "label", "table_top", "restored"),
    [
        (PageKind.NATIVE, BlockType.CAPTION, "table_caption", "Table 2 (continued)", 78, True),
        (PageKind.NATIVE, BlockType.TEXT, "text", "Table 2 (continued)", 78, False),
        (PageKind.NATIVE, BlockType.TABLE, "table_body", "Table 2 (continued)", 78, False),
        (PageKind.NATIVE, BlockType.CAPTION, "chart_caption", "Table 2 (continued)", 78, False),
        (PageKind.NATIVE, BlockType.CAPTION, "table_caption", "Table contents", 78, False),
        (PageKind.NATIVE, BlockType.CAPTION, "table_caption", "Table 2 (continued)", 71, False),
        (PageKind.NATIVE, BlockType.CAPTION, "table_caption", "Table 2 (continued)", 150, False),
        (PageKind.SCANNED, BlockType.CAPTION, "table_caption", "Table 2 (continued)", 78, False),
    ],
)
def test_empty_table_caption_recovers_only_isolated_native_rows(
    kind: PageKind, block_type: BlockType, source_type: str, label: str, table_top: int, restored: bool
) -> None:
    caption = layout_block(0, block_type, [50, 50, 250, 74])
    caption.source_type, caption.placeholder = source_type, True
    table = layout_block(1, BlockType.TABLE, [45, table_top, 270, 240])
    table.source_type, table.placeholder = "table_body", True
    chars = _native_row(label, 50, 50) + _native_row("Results by group.", 50, 62, 1)
    chars += _native_row("Table 9: header", 50, table_top + 6, 2)
    page = CharPage(index=0, width=600, height=800, kind=kind, chars=chars)

    doc, _ = fuse("synthetic", single_page_layout(caption, table), [page], used_cloud=True)

    assert not doc.pages[0].blocks[1].spans
    assert [s.source for s in segment(doc)] == ([f"{label} Results by group."] if restored else [])


@pytest.mark.parametrize(
    ("native_tail", "parsed_tail", "head", "query", "expected"),
    [
        ("sched\u00ad", "sched", "uling", True, "scheduling"),
        ("sched", "sched", "uling", True, "sched uling"),
        ("self-", "self-", "contained", True, "self-contained"),
        ("sched\u00ad", "model", "uling", True, "model uling"),
        ("sched\u00ad", "sched", "2 items", True, "sched 2 items"),
        ("sched\u00ad now", "sched", "uling", True, "sched uling"),
        ("sched\u00ad", "sched", "uling", False, "sched uling"),
    ],
)
def test_soft_hyphen_requires_aligned_native_word_and_letter_on_next_line(
    native_tail: str, parsed_tail: str, head: str, query: bool, expected: str
) -> None:
    prefix, suffix = ('We searched for "routing" OR "production ', '".') if query else ("We compared the ", ".")
    first, second = prefix + native_tail, head + suffix
    body = layout_block(0, BlockType.TEXT, [50, 100, 350, 122])
    body.lines = [
        layout_block(0, BlockType.TEXT, [50, 100, 350, 110], prefix + parsed_tail).lines[0],
        layout_block(0, BlockType.TEXT, [50, 112, 350, 122], second).lines[0],
    ]
    chars = _native_row(first, 50, 100) + _native_row(second, 50, 112, 1)
    page = CharPage(index=0, width=600, height=800, chars=chars)

    doc, _ = fuse("synthetic", single_page_layout(body), [page], used_cloud=True)

    (result,) = segment(doc)
    assert result.source == prefix + expected + suffix


def test_missing_prose_line_is_restored_inside_its_layout_block() -> None:
    texts = ("The first report lists the", "composition and process history.", "The second report is complete.")
    rows = [_native_row(text, 50, 100 + 12 * i, i) for i, text in enumerate(texts)]
    body = layout_block(0, BlockType.TEXT, [50, 100, 260, 134])
    body.lines = [
        layout_block(0, BlockType.TEXT, [50, y, 250, y + 10], texts[i]).lines[0] for i, y in ((0, 100), (2, 124))
    ]
    page = CharPage(index=0, width=600, height=800, chars=[c for row in rows for c in row])
    doc, _ = fuse("synthetic", single_page_layout(body), [page], used_cloud=True)
    (seg,) = segment(doc)
    assert seg.source == " ".join(texts)

    # 相同字形在未识别的另一栏，不能作为当前段落的中间行。
    for c in rows[1]:
        c.bbox = c.bbox.model_copy(update={"x0": c.bbox.x0 + 45, "x1": c.bbox.x1 + 45})
    doc, _ = fuse("synthetic", single_page_layout(body), [page], used_cloud=True)
    assert "composition" not in segment(doc)[0].source


@pytest.mark.parametrize("verified_row", [True, False])
def test_inline_footnote_fragment_resumes_its_sentence_with_scripts(verified_row: bool) -> None:
    texts = ("The preceding case is shown below.", "With Qz > 3 the derivative is the same.", "Both cases agree.")
    rows = [_native_row(text, 50, 100 + 12 * i, i) for i, text in enumerate(texts)]
    atom, subscript = rows[1][5:7]
    atom.italic = True
    subscript.size, subscript.origin_y = 7.5, 122
    subscript.bbox = subscript.bbox.model_copy(update={"y0": 116, "y1": 124})
    footnote = layout_block(1, BlockType.FOOTNOTE, [50, 100, 270, 134])
    footnote.lines = [
        layout_block(1, BlockType.FOOTNOTE, [50, y, 260, y + 10], texts[i]).lines[0] for i, y in ((0, 100), (2, 124))
    ]
    if not verified_row:
        footnote.lines[-1].spans[0].content = "The layout does not match the native line."
    fragment = layout_block(0, BlockType.FOOTNOTE, [74, 112, 103, 124], "Q<sub>z</sub> > 3")
    page = CharPage(index=0, width=600, height=800, chars=[c for row in rows for c in row])
    doc, _ = fuse("synthetic", single_page_layout(fragment, footnote), [page], used_cloud=True)
    if not verified_row:
        assert {b.id for b in doc.blocks()} == {"p0-b0", "p0-b1"}
        return
    (seg,) = segment(doc)
    assert seg.source == "The preceding case is shown below. With <m1/> the derivative is the same. Both cases agree."
    assert seg.block_ids == ["p0-b1"] and seg.formulas == {"m1": "Q_{z} > 3"}


@pytest.mark.parametrize("placement", ["deduped_block", "appended_span", "wrong_box"])
def test_footnote_inline_word_returns_to_its_verified_position(placement: str) -> None:
    left, word, right = "The selected ", "BETA-7", " model converged."
    glyphs = _native_row(left + word + right, 50, 100)
    start, stop = 50 + len(left) * 5, 50 + (len(left) + len(word)) * 5
    for glyph in glyphs[len(left) : len(left) + len(word)]:
        glyph.italic = True
    note = layout_block(1, BlockType.FOOTNOTE, [49, 99, 250, 111], left + right.lstrip())
    if placement == "deduped_block":
        fragment = layout_block(0, BlockType.FOOTNOTE, [start, 100, stop, 110], word)
        layout = single_page_layout(fragment, note)
    else:
        offset = 35 if placement == "wrong_box" else 0
        # 解析器的高框盖住词，但不会随正文框去重，仍以附加片段进入融合。
        fragment_box = Rect.of((start + offset, 94, stop + offset, 116))
        note.lines[0].spans.append(LayoutSpan(kind="text", content=word, bbox=fragment_box))
        layout = single_page_layout(note)
    page = CharPage(index=0, width=600, height=800, chars=glyphs)
    doc, _ = fuse("synthetic", layout, [page], used_cloud=True)
    (seg,) = segment(doc)
    if placement == "wrong_box":
        assert seg.source == "The selected model converged. BETA-7"
    else:
        assert seg.source == "The selected <i>BETA-7</i> model converged."
    assert seg.block_ids == ["p0-b1"]


@pytest.mark.parametrize(("text", "font", "translatable"), [
    ("6. Solving the equation, we get:\nz = 25 / 5,\nz = 5.\nThere were five packets in the container.", "Times", True),
    ("The number can be obtained by multiplication. Then the result is 7 × 4 = 28.", "Times", True),
    ("USER: Solve the equation for y.\nMODEL-7B: 3y = 12,\ny = 4.", "Times", True),
    ("Question: Find x.\nAnswer: x = 4.", "Times", True),
    ("User: Find x.\nreturn x = 4.", "Times", False),
    ("Assistant: The result is 7.\nprint(x);", "Times", False),
    ("User: Find x.\nAnswer: x = 4.", "NimbusMonL-Regu", False),
    ("echo There were five packets in the container.", "Times", False),
    ("if the value is positive then report the result.", "Times", False),
    ("print('There were five packets in the container.')", "Times", False),
    ("The result is a natural language sentence.", "Courier", False),
])  # fmt: skip
def test_code_body_requires_clear_prose_and_native_evidence(text: str, font: str, translatable: bool) -> None:
    glyphs = [c for i, line in enumerate(text.splitlines()) for c in _native_row(line, 50, 100 + 12 * i, i)]
    for c in glyphs:
        c.font = font
    code = layout_block(0, BlockType.CODE, [50, 100, 596, 152], text)
    code.source_type = "code_body"
    page = CharPage(index=0, width=600, height=800, chars=glyphs)
    doc, _ = fuse("synthetic", single_page_layout(code), [page], used_cloud=True)
    assert doc.blocks()[0].translatable is translatable
    assert bool(segment(doc)) is translatable


def test_dialogue_keeps_parser_formulas_when_rebuilding_native_rows() -> None:
    rows = ["USER: Solve the equation for y: 3y + 7 = 19.", "MODEL-7B: 3y = 12,", "y = 4."]
    chars = [c for i, line in enumerate(rows) for c in _native_row(line, 50, 100 + 12 * i, i)]
    code = layout_block(0, BlockType.CODE, [50, 100, 380, 134])
    code.source_type = "code_body"
    code.lines = [
        LayoutLine(
            bbox=code.bbox,
            spans=[
                LayoutSpan(kind="text", content="USER: Solve the equation for y: ", bbox=code.bbox),
                LayoutSpan(kind="inline_formula", content="3y + 7 = 19", bbox=code.bbox),
                LayoutSpan(kind="text", content=".\nMODEL-7B: 3y = 12,\ny = 4.", bbox=code.bbox),
            ],
        )
    ]
    page = CharPage(index=0, width=600, height=800, chars=chars)
    doc, report = fuse("synthetic", single_page_layout(code), [page], used_cloud=True)
    (seg,) = segment(doc)
    assert report.formulas_unlocated == 0
    assert seg.source == "USER: Solve the equation for y: <m1/>. MODEL-7B: 3y = 12, y = 4."
    assert seg.formulas == {"m1": "3y + 7 = 19"}
    assert seg.formula_refs["m1"].bbox.x0 > code.bbox.x0


def test_url_punctuation_uses_an_exact_native_resource() -> None:
    assert (
        restore_url_punctuation("See https://doi,example.test/10.99/a,b", "See https://doi.example.test/10.99/a,b.")
        == "See https://doi.example.test/10.99/a,b"
    )
    assert restore_url_punctuation("doi:10,1234/test", "doi:10.1234/test") == "doi:10.1234/test"
    assert restore_url_punctuation("https://a,b.test/one", "https://a.b.test/two") == "https://a,b.test/one"


@pytest.mark.parametrize("block_only", [False, True])
def test_fuse_promotes_native_space_and_keeps_ordinary_ro(block_only: bool):
    raw = "(Var ∈ ℝo) and Ro"
    chars = _native_row(raw, 50, 100)
    exponent = chars[raw.index("o")]
    exponent.size, exponent.origin_y = 7, 105
    exponent.bbox = exponent.bbox.model_copy(update={"y0": 98, "y1": 105})
    block = layout_block(0, BlockType.TEXT, [50, 98, chars[-1].bbox.x1, 110], raw)
    if block_only:
        block = block.model_copy(update={"lines": [], "content": raw})
    page = CharPage(index=0, width=600, height=800, chars=chars)
    doc, _ = fuse("synthetic", single_page_layout(block), [page], used_cloud=False)
    (body,) = doc.blocks()
    (formula,) = body.formulas
    assert formula.latex == r"Var \in \mathbb{R}^{o}" and formula.located
    assert formula.bbox == Rect.of([55, 98, exponent.bbox.x1, 110])
    assert [(s.kind, s.text.strip() or s.formula) for s in body.spans] == [
        ("text", "("),
        ("formula", formula.key),
        ("text", ") and Ro"),
    ]


def test_fuse_keeps_attached_subscript_out_of_neighboring_text():
    chars = _native_row("RPTjm end", 50, 100)
    for c in chars[3:5]:
        c.size, c.origin_y = 7, 111
        c.bbox = c.bbox.model_copy(update={"y0": 106, "y1": 113})
    box = Rect.of([50, 100, chars[-1].bbox.x1, 113])
    line = LayoutLine(
        bbox=box,
        spans=[
            LayoutSpan(kind="inline_formula", content="RPT_{jm}", bbox=Rect.of([50, 100, 70, 108])),
            LayoutSpan(kind="text", content="<i>jm</i> end", bbox=Rect.of([65, 100, box.x1, 113])),
        ],
    )
    block = LayoutBlock(order=0, type=BlockType.TEXT, bbox=box, lines=[line])
    page = CharPage(index=0, width=600, height=800, chars=chars)
    doc, _ = fuse("synthetic", single_page_layout(block), [page], used_cloud=False)
    (body,) = doc.blocks()
    (formula,) = body.formulas
    assert (formula.latex, formula.bbox) == ("RPT_{jm}", Rect.of([50, 100, 75, 113]))
    assert [(s.kind, s.text.strip() or s.formula) for s in body.spans] == [("formula", formula.key), ("text", "end")]


def test_fuse_dedupes_physical_orphan_after_linking_columns():
    head_text, tail_text = "A sample continues", "in the next column."
    head = layout_block(0, BlockType.TEXT, [50, 300, 145, 310], head_text)
    tail = layout_block(1, BlockType.TEXT, [320, 100, 415, 110], tail_text)
    head.lines.extend(tail.lines)
    # 占位块底边高于原生字心 3pt：续行能够归位，原生字仍会单独生成一个补漏块。
    placeholder = LayoutBlock(order=1, type=BlockType.TEXT, bbox=Rect.of([320, 98, 415, 102]), placeholder=True)
    page = CharPage(
        index=0,
        width=600,
        height=800,
        chars=[
            *_native_row(head_text, 50, 300),
            *_native_row(tail_text, 320, 100, 1),
        ],
    )
    doc, report = fuse("synthetic", single_page_layout(head, placeholder), [page], used_cloud=False)
    assert (report.moved_lines, report.orphan_blocks, report.continuations) == (1, 1, 1)
    source, continuation = doc.blocks()
    assert [(b.orphan, [s.text for s in b.spans]) for b in doc.blocks()] == [(False, [head_text]), (False, [tail_text])]
    assert source.continues_from is None and continuation.continues_from == source.id


@pytest.mark.parametrize(("raised", "expected"), [(True, "<sup>15</sup>"), (False, "15")])
def test_fuse_restores_superscript_in_separate_numeric_span(raised: bool, expected: str) -> None:
    chars = _native_row("See the samples.15", 50, 100)
    if raised:
        for char in chars[-2:]:
            char.size, char.origin_y = 7.5, 104.5
            char.bbox = char.bbox.model_copy(update={"y0": 98, "y1": 105})
    box = Rect.of([50, 98, chars[-1].bbox.x1, 110])
    line = LayoutLine(
        bbox=box,
        spans=[
            LayoutSpan(kind="text", content="See the samples.", bbox=Rect.of([50, 100, chars[-2].bbox.x0, 110])),
            LayoutSpan(kind="text", content="15", bbox=Rect.of([chars[-2].bbox.x0, 98, box.x1, 110])),
        ],
    )
    block = LayoutBlock(order=0, type=BlockType.TEXT, bbox=box, lines=[line])
    page = CharPage(index=0, width=600, height=800, chars=chars)
    doc, _ = fuse("synthetic", single_page_layout(block), [page], used_cloud=False)
    (body,) = doc.blocks()
    assert body.spans[-1].text == expected


# (页, x, 基线 y, 文字)：与夹具中各行的框对应
TEXTS = [
    (0, 52, 56, "A Synthetic Title"),
    (0, 52, 609, "Let"),
    (0, 124, 609, "f(x)"),
    (0, 154, 609, "be a function that"),
    (0, 312, 109, "continues in the next column"),
    (0, 52, 556, "Figure 1: A caption."),
    (0, 52, 362, "[1] Some reference."),
    (0, 52, 18, "Running header"),
    (0, 295, 788, "1"),
    (0, 52, 755, "1 A footnote."),
    (0, 52, 250, "This orphan line was missed by the parser"),  # 不在任何块里
    (1, 52, 69, "and ends on the next page."),
    (1, 52, 109, "A normal paragraph."),
]


@pytest.fixture()
def pdf(tmp_path: Path) -> Path:
    doc = pymupdf.open()
    for _ in range(2):
        doc.new_page(width=600, height=800)
    for page, x, y, text in TEXTS:
        doc[page].insert_text((x, y), text, fontsize=9, fontname="tiro")
    path = tmp_path / "synthetic.pdf"
    doc.save(path)
    return path


def test_fuse(pdf: Path):
    layout = normalize(json.loads(FIXTURE.read_text(encoding="utf-8")))
    doc, report = fuse("0123456789abcdef", layout, extract(pdf), used_cloud=True)

    assert report.pages == 2 and report.continuations == 2 and report.unmatched_lines == 0
    assert report.orphan_blocks == 1
    assert doc.meta.title == "A Synthetic Title"
    assert doc.meta.used_cloud and doc.meta.parser == "mineru"

    para = doc.block("p0-b1")
    assert para is not None
    assert [(s.kind, s.text or s.formula) for s in para.spans] == [
        ("text", "Let"),
        ("formula", "m1"),
        ("text", "be a function that"),
    ]
    assert para.formulas[0].latex == "f(x)"
    # 续行链：p0-b1 → p0-b2（下一栏）→ p1-b0（下一页）
    assert doc.block("p0-b2").continues_from == "p0-b1"  # type: ignore[union-attr]
    assert doc.block("p1-b0").continues_from == "p0-b2"  # type: ignore[union-attr]
    assert doc.block("p1-b0").spans[0].text == "and ends on the next page."  # type: ignore[union-attr]

    by_type = {b.type: b for b in doc.pages[0].blocks if not b.orphan}
    assert by_type[BlockType.FORMULA].latex == "E = mc^2"
    assert not by_type[BlockType.FORMULA].translatable
    assert by_type[BlockType.CAPTION].translatable
    assert not by_type[BlockType.REFERENCE].translatable  # 是否翻译参考文献由任务选项决定
    assert not by_type[BlockType.HEADER].translatable
    assert by_type[BlockType.FOOTNOTE].translatable  # 正文脚注要翻译

    orphan = next(b for b in doc.pages[0].blocks if b.orphan)
    assert orphan.spans[0].text == "This orphan line was missed by the parser"
    assert orphan.translatable
    assert orphan.style.font_size == pytest.approx(9, abs=0.1)


def test_native_pua_uses_exact_original_crop_and_ambiguous_pua_keeps_the_block(tmp_path):
    path = tmp_path / "synthetic-symbol.pdf"
    with pymupdf.open() as pdf:
        pdf.new_page(width=600, height=800).insert_text((50, 100), "Read Z and continue.", fontsize=10)
        pdf.save(path)
    (page,) = extract(path)
    (glyph,) = [c for c in page.chars if c.c == "Z"]
    glyph.c = "\ue246"
    block = layout_block(0, BlockType.TEXT, [48, 87, 145, 105], "Read \ue246 and continue.")
    doc, _ = fuse("synthetic", single_page_layout(block), [page], used_cloud=False)
    (seg,) = segment(doc)
    assert seg.source == "Read <m1/> and continue."
    assert seg.formula_refs["m1"].bbox == glyph.bbox and seg.formulas == {"m1": ""}
    assert expand_formulas(seg.source, seg.formulas) == "Read <m1>[symbol]</m1> and continue."
    assert expand_formulas("<m9/>", {}) == "<m9></m9>" and PROMPT_VERSION == "v10"
    with pymupdf.open(path) as pdf:
        assert pymupdf.Pixmap(_formula_images(pdf, seg)["m1"][0]).alpha
    assert '"origin_y"' not in doc.model_dump_json()

    page.chars.append(glyph.model_copy())
    ambiguous, _ = fuse("synthetic", single_page_layout(block), [page], used_cloud=False)
    assert not ambiguous.blocks()[0].translatable and not ambiguous.blocks()[0].formulas

    # 同一 span 内出现两次相同 PUA 且数量与字形一一对应时，按顺序分别裁图。
    path_dup = tmp_path / "synthetic-symbol-dup.pdf"
    with pymupdf.open() as pdf:
        pdf.new_page(width=600, height=800).insert_text((50, 100), "Read Z then Z end.", fontsize=10)
        pdf.save(path_dup)
    (page_dup,) = extract(path_dup)
    z_glyphs = [c for c in page_dup.chars if c.c == "Z"]
    for g in z_glyphs:
        g.c = "\ue246"
    dup_block = layout_block(0, BlockType.TEXT, [48, 87, 165, 105], "Read \ue246 then \ue246 end.")
    dup_doc, _ = fuse("synthetic", single_page_layout(dup_block), [page_dup], used_cloud=False)
    (dup_seg,) = segment(dup_doc)
    assert dup_seg.source == "Read <m1/> then <m2/> end."
    assert dup_seg.formula_refs["m1"].bbox == z_glyphs[0].bbox
    assert dup_seg.formula_refs["m2"].bbox == z_glyphs[1].bbox


def test_missed_display_formula_protects_background_and_ordinary_orphans_still_translate(tmp_path):
    path = tmp_path / "synthetic-orphans.pdf"
    with pymupdf.open() as pdf:
        page = pdf.new_page(width=600, height=800)
        page.insert_text((50, 100), "A translated paragraph ends here.", fontsize=10)
        page.insert_text((105, 140), "z  = (z  , z  )", fontsize=10)
        page.insert_text((110, 136), "top", fontsize=7)
        page.insert_text((137, 136), "top", fontsize=7)
        page.insert_text((155, 136), "top", fontsize=7)
        page.insert_text((105, 158), "z  = max(z  , f (x))   z  = min(z  , f (x))", fontsize=10)
        page.insert_text((110, 154), "top", fontsize=7)
        page.insert_text((110, 161), "1", fontsize=7)
        page.insert_text((146, 154), "top", fontsize=7)
        page.insert_text((146, 161), "1", fontsize=7)
        page.insert_text((196, 154), "top", fontsize=7)
        page.insert_text((196, 161), "2", fontsize=7)
        page.insert_text((232, 154), "top", fontsize=7)
        page.insert_text((232, 161), "2", fontsize=7)
        page.insert_text((340, 140), "(17)", fontsize=10)
        page.insert_text((52, 195), "Levels of test inputs.", fontsize=10)
        pdf.save(path)
    layout = single_page_layout(
        layout_block(0, BlockType.TEXT, [49, 89, 240, 104], "A translated paragraph ends here.")
    )
    doc, _ = fuse("synthetic", layout, extract(path), used_cloud=False)
    blocks = doc.blocks()
    para = blocks[0]
    formulas = [b for b in blocks if b.type is BlockType.FORMULA]
    orphan_texts = [b for b in blocks if b.type is BlockType.TEXT and b.orphan]
    assert len(formulas) >= 2 and all(not f.translatable and f.latex is None for f in formulas)
    assert any(f.bbox.x1 > 340 for f in formulas)
    assert [b.spans[0].text for b in orphan_texts] == ["Levels of test inputs."]
    out = tmp_path / "synthetic-orphans-background.pdf"
    make_background(path, [b for b in blocks if b.translatable], out)
    with pymupdf.open(out) as pdf:
        assert "(17)" in pdf[0].get_text()
        assert "max(" in pdf[0].get_text()
        top_formula = min(formulas, key=lambda f: f.bbox.y0)
        assert _safe_bottom(pdf[0], pymupdf.Rect(49, 89, 240, 104), 240, para, blocks) == top_formula.bbox.y0


def test_caption_scope_algorithm_bounds_and_caption_size(tmp_path):
    path = tmp_path / "synthetic-layout.pdf"
    with pymupdf.open() as pdf:
        page = pdf.new_page(width=600, height=800)
        page.insert_text((30, 280), "Figure 1. Results.", fontsize=7.25)
        pdf.save(path)
    layout = single_page_layout(
        layout_block(0, BlockType.FIGURE, [30, 80, 310, 240]),
        layout_block(1, BlockType.CAPTION, [40, 220, 150, 260], "(a) Inside chart"),
        layout_block(2, BlockType.CAPTION, [155, 242, 250, 250], "(b) Outside chart"),
        layout_block(3, BlockType.CAPTION, [28, 270, 160, 285], "Figure 1. Results."),
        layout_block(4, BlockType.CODE, [30, 320, 270, 380]),
        layout_block(5, BlockType.TEXT, [40, 308, 220, 324], "<b>Algorithm 2</b> Sample procedure"),
        layout_block(6, BlockType.TEXT, [40, 292, 220, 307], "Algorithm 3 Reference outside"),
        layout_block(7, BlockType.TEXT, [15, 307, 220, 319], "Algorithm 4 Partially aligned"),
    )
    doc, _ = fuse("synthetic", layout, extract(path), used_cloud=False)
    blocks = doc.blocks()
    assert [b.translatable for b in blocks] == [False, False, True, True, False, False, True, True]
    assert blocks[2].style.font_size == blocks[2].spans[0].size == blocks[3].style.font_size == 7.25
    assert any(blocks[2].id in s.block_ids for s in segment(doc))


def test_fusion_recovers_inline_abstract_for_metadata_and_preserves_its_segment():
    layout = single_page_layout(
        layout_block(0, BlockType.TITLE, [20, 20, 330, 40], "A Synthetic Article"),
        layout_block(1, BlockType.TEXT, [20, 42, 320, 52], "A. Testwriter, Example Institute"),
        layout_block(2, BlockType.TEXT, [20, 69, 320, 80], "<i><b>Abstract</b></i>—We use a synthetic example."),
    )
    pages = [CharPage(index=0, width=600, height=800, kind=PageKind.SCANNED)]
    doc, _ = fuse("synthetic", layout, pages, used_cloud=False)
    assert doc.meta.abstract == "We use a synthetic example."
    assert [s.block_ids for s in segment(doc)] == [["p0-b0"], ["p0-b2"]]


def test_block_without_chars_estimates_size_from_line_height(tmp_path: Path):
    """图表里用路径画出的标题提取不到字符：字号按行高估计，而不是统一当作 10pt。"""
    doc = pymupdf.open()
    for _ in range(2):
        doc.new_page(width=600, height=800)
    for page, x, y, text in TEXTS:
        if text != "Figure 1: A caption.":  # 这一块不写入文字，模拟路径绘制
            doc[page].insert_text((x, y), text, fontsize=9, fontname="tiro")
    path = tmp_path / "no_caption_chars.pdf"
    doc.save(path)

    layout = normalize(json.loads(FIXTURE.read_text(encoding="utf-8")))
    lb = next(b for b in layout.pages[0].blocks if b.type is BlockType.CAPTION)
    line = lb.lines[0]
    line.bbox = line.bbox.model_copy(update={"y1": line.bbox.y0 + 7})  # 紧贴字形的 7pt 高的行，约为 7pt 的字
    result, _ = fuse("0123456789abcdef", layout, extract(path), used_cloud=True)
    caption = next(b for b in result.blocks() if b.type is BlockType.CAPTION)
    assert caption.style.font_size == pytest.approx(7.0, abs=0.01)


def test_native_page_raster_ocr_stays_on_background_without_hiding_vector_text(tmp_path: Path) -> None:
    path = tmp_path / "raster.pdf"
    with pymupdf.open() as image, pymupdf.open() as pdf:
        raster = image.new_page(width=230, height=180)
        raster.insert_text((25, 28), "Table in the image")
        page = pdf.new_page(width=600, height=800)
        page.insert_image(pymupdf.Rect(340, 110, 570, 290), pixmap=raster.get_pixmap())
        page.insert_text((361, 230), "A native vector label", fontsize=10)
        page.insert_text((50, 100), "Independent body text on the electronic page.", fontsize=10)
        pdf.save(path)
    layout = single_page_layout(
        layout_block(0, BlockType.TEXT, [45, 88, 280, 105], "Independent body text on the electronic page."),
        layout_block(1, BlockType.TITLE, [358, 122, 490, 146], "Table in the image"),
        layout_block(2, BlockType.TEXT, [410, 155, 556, 190], "Notes in the image"),
        layout_block(3, BlockType.FOOTNOTE, [377, 245, 554, 270], "Footer in the image"),
        layout_block(4, BlockType.CAPTION, [365, 286, 526, 303], "Figure 1: A normal caption."),
        layout_block(5, BlockType.TEXT, [358, 218, 470, 236], "A native vector label"),
    )
    originals = extract(path)
    assert originals[0].image_rects == [Rect.of([340, 110, 570, 290])]
    doc, _ = fuse("synthetic", layout, originals, used_cloud=True)
    for translate_figures in (False, True):
        sources = [s.source for s in segment(doc, include_figures=translate_figures)]
        assert not any("in the image" in source for source in sources)
        assert any("A normal caption." in source for source in sources)
        assert "A native vector label" in sources
    scan = originals[0].model_copy(update={"kind": PageKind.SCANNED, "chars": []})
    scanned, _ = fuse("scan", layout, [scan], used_cloud=True)
    assert "Notes in the image" in [s.source for s in segment(scanned)]


def test_orphan_prose_is_split_around_a_standalone_formula_on_the_same_row() -> None:
    left = _native_row("Outlet:", 50, 100)
    formula = _native_row("Cd", 100, 100)
    right = _native_row("and", 120, 100)
    math = layout_block(0, BlockType.FORMULA, [99, 99, 111, 111]).model_copy(update={"latex": "C_d"})
    page = CharPage(index=0, width=600, height=800, chars=[*left, *formula, *right])
    doc, _ = fuse("synthetic", single_page_layout(math), [page], used_cloud=True)
    assert [s.source for s in segment(doc)] == ["Outlet:", "and"]
    assert all(b.list_item and not b.bbox.intersection(math.bbox) for b in doc.blocks() if b.orphan)


def test_figure_text_becomes_labels(tmp_path: Path):
    """图里的横排文字拆成可翻译的标签；纯数字刻度、竖排文字保留原样；同一行相距很远的文字拆开。"""
    doc = pymupdf.open()
    for _ in range(2):
        doc.new_page(width=600, height=800)
    for page, x, y, text in TEXTS:
        doc[page].insert_text((x, y), text, fontsize=9, fontname="tiro")
    fig = doc[0]  # 夹具里图片主体的范围是 (50, 400)–(290, 540)
    fig.insert_text((60, 430), "Training loss", fontsize=7, fontname="helv")
    fig.insert_text((200, 430), "Validation", fontsize=7, fontname="helv")  # 同一行，间隔很大
    fig.insert_text((60, 520), "0.5", fontsize=7, fontname="helv")
    fig.insert_text((280, 500), "Pass rate", fontsize=7, fontname="helv", rotate=90)
    path = tmp_path / "figure.pdf"
    doc.save(path)

    result, report = fuse("0123456789abcdef", normalize(json.loads(FIXTURE.read_text(encoding="utf-8"))),
                          extract(path), used_cloud=True)  # fmt: skip
    labels = [b for b in result.blocks() if b.type is BlockType.FIGURE_TEXT]
    assert sorted(" ".join(s.text for s in b.spans) for b in labels) == ["Training loss", "Validation"]
    assert report.figure_labels == 2 and all(b.translatable for b in labels)
    assert all(b.bbox.x0 >= 50 and b.bbox.x1 <= 290 and b.bbox.y0 >= 400 for b in labels)


@pytest.mark.parametrize("indexes", [[2, 1, 0], [0, 2]])
def test_fuse_aligns_page_numbers_and_preserves_missing_page(tmp_path, indexes):
    from pdftr.domain.geometry import Rect
    from pdftr.domain.layout import LayoutBlock, LayoutLine, LayoutPage, LayoutSpan

    path = tmp_path / "indexed.pdf"
    with pymupdf.open() as source:
        for index, text in enumerate(("Alpha", "Bravo", "Charlie")):
            page = source.new_page(width=600 + index, height=800)
            page.insert_text((52, 70), f"{text} synthetic page with independent text.")
        source.save(path)

    def block(index: int) -> LayoutBlock:
        box = Rect(x0=47, y0=50, x1=450 + index, y1=80)
        text = ("Alpha", "Bravo", "Charlie")[index]
        line = LayoutLine(
            bbox=box, spans=[LayoutSpan(kind="text", content=f"{text} synthetic page with independent text.", bbox=box)]
        )
        return LayoutBlock(type=BlockType.TEXT, bbox=box, order=0, lines=[line])

    layout = LayoutResult(
        parser="synthetic",
        pages=[LayoutPage(index=index, width=600 + index, height=800, blocks=[block(index)]) for index in indexes],
    )
    doc, report = fuse("synthetic", layout, extract(path), used_cloud=True)
    assert [p.index for p in doc.pages] == [0, 1, 2]
    assert [p.width for p in doc.pages] == [600, 601, 602]
    assert report.pages == 3
    assert report.missing_layout_pages == ([1] if 1 not in indexes else [])
    for index, text in enumerate(("Alpha", "Bravo", "Charlie")):
        if index in indexes:
            assert doc.pages[index].blocks[0].bbox.x1 == 450 + index
            assert doc.pages[index].blocks[0].spans[0].text.startswith(text)
        else:
            assert not doc.pages[index].blocks

    if report.missing_layout_pages:
        background, dual = tmp_path / "background.pdf", tmp_path / "dual.pdf"
        segments = segment(doc)
        assert len(segments) == 2
        translated_ids = {block_id for item in segments for block_id in item.block_ids}
        assert {block.page for block in doc.blocks() if block.id in translated_ids} == {0, 2}
        for item in segments:
            item.status = SegmentStatus.DONE
            item.target = "Translated synthetic text."
        make_background(path, (block for block in doc.blocks() if block.id in translated_ids), background)
        with pymupdf.open(background) as bg:
            assert bg.page_count == 3
            assert "Bravo" in bg[1].get_text()
            assert "Alpha" not in bg[0].get_text() and "Charlie" not in bg[2].get_text()
        export_pdf_to_path(path, background, doc, segments, mode="dual", out=dual)
        with pymupdf.open(dual) as exported:
            assert [page.rect.width for page in exported] == [1200, 1202, 1204]
            unchanged_text = exported[1].get_text()
            assert isinstance(unchanged_text, str) and unchanged_text.count("Bravo") == 2
            assert "Translated synthetic text." in exported[2].get_text()


def test_missing_garbled_page_has_only_its_page_kind_warning():
    layout = LayoutResult(parser="synthetic", pages=[])
    garbled = CharPage(index=0, width=600, height=800, kind=PageKind.GARBLED, has_images=True)
    scanned = garbled.model_copy(update={"index": 1, "kind": PageKind.SCANNED})
    doc, report = fuse("synthetic", layout, [garbled, scanned], used_cloud=True)
    assert doc.pages[0].kind is PageKind.GARBLED and not doc.pages[0].missing_layout
    assert doc.pages[1].missing_layout
    assert report.non_native_pages == [0, 1]
    assert report.missing_layout_pages == [1]


@pytest.mark.parametrize(("indexes", "message"), [([0, 0], "重复"), ([0, 2], "范围"), ([-1, 1], "范围")])
def test_fuse_rejects_invalid_layout_page_numbers(pdf, indexes, message):
    layout = normalize(json.loads(FIXTURE.read_text(encoding="utf-8")))
    for page, index in zip(layout.pages, indexes, strict=True):
        page.index = index
    with pytest.raises(ValueError, match=message):
        fuse("synthetic", layout, extract(pdf), used_cloud=True)


@pytest.mark.parametrize("explicit_heading", [False, True])
def test_partial_fusion_ignores_omitted_pages_and_late_abstract_fallback(tmp_path, explicit_heading):
    pdf_path = tmp_path / "partial.pdf"
    long_body = " ".join(["ordinary"] * 61)
    with pymupdf.open() as pdf_doc:
        for index in range(16):
            page = pdf_doc.new_page(width=600, height=800)
            page.insert_text((50, 56), "A Synthetic Title" if index == 0 else "Page content.")
            if index == 0 and explicit_heading:
                page.insert_text((50, 700), "Abstract")
        pdf_doc.save(pdf_path)
    pages = [
        LayoutPage(
            index=0,
            width=600,
            height=800,
            blocks=[layout_block(0, BlockType.TITLE, [45, 40, 200, 60], "A Synthetic Title")],
        ),
        LayoutPage(
            index=9, width=600, height=800, blocks=[layout_block(0, BlockType.TEXT, [45, 100, 550, 400], long_body)]
        ),
    ]
    if explicit_heading:
        pages[0].blocks.append(layout_block(1, BlockType.TITLE, [45, 680, 130, 705], "Abstract"))
    inputs = extract(pdf_path)
    requested = [0, 9, 10]
    layout = LayoutResult(parser="mineru", pages=pages, requested_pages=requested)
    doc, report = fuse(
        "0123456789abcdef", layout, inputs, used_cloud=True, pages_to_translate=[9, 10], expected_layout_pages=requested
    )
    assert doc.meta.title == "A Synthetic Title"
    assert doc.meta.abstract == ""
    assert report.omitted_layout_pages == [*range(1, 9), *range(11, 16)]
    assert report.missing_layout_pages == [10]
    assert report.chars_total == sum(not c.c.isspace() for i in requested for c in inputs[i].chars)
    assert [page.index for page in doc.pages if page.missing_layout] == [10]
    full_doc, _ = fuse("0123456789abcdef", layout, inputs, used_cloud=True)
    assert len(full_doc.meta.abstract.split()) >= 60


_TABLE_PROSE = (
    "The samples were prepared under the same conditions, and the first group was stored in a dry chamber. "
    "The other samples were left in the laboratory until the end of the observation period, "
    "and only the measurements obtained before that point are discussed."
)


@pytest.mark.parametrize(
    ("markup", "kind", "caption", "expected"),
    [
        ("<tr><td>{}</td></tr>", PageKind.SCANNED, False, BlockType.TEXT),
        ("<tr><td>{}</td></tr>", PageKind.SCANNED, True, BlockType.TABLE),
        ("<tr><td>{}</td></tr>", PageKind.NATIVE, False, BlockType.TABLE),
        ("<tr><td>{}</td><td>42</td></tr>", PageKind.SCANNED, False, BlockType.TABLE),
        ('<tr><td colspan="2">{}</td></tr>', PageKind.SCANNED, False, BlockType.TABLE),
    ],
)
def test_mineru_table_markup_is_required_to_have_one_prose_cell_per_row(
    markup: str, kind: PageKind, caption: bool, expected: BlockType
) -> None:
    coords = [50, 60, 550, 680]
    html = "<html><body><table>" + markup.format(_TABLE_PROSE) + "</table></body></html>"
    parsed = normalize(
        {
            "pdf_info": [
                {
                    "page_idx": 0,
                    "page_size": [600, 800],
                    "para_blocks": [
                        {
                            "type": "table",
                            "blocks": [
                                {
                                    "type": "table_body",
                                    "bbox": coords,
                                    "lines": [{"bbox": coords, "spans": [{"type": "table", "html": html}]}],
                                }
                            ],
                        }
                    ],
                }
            ]
        }
    )
    if caption:
        title = layout_block(1, BlockType.CAPTION, [50, 30, 210, 50], "Table 1. Observations")
        title.source_type = "table_caption"
        parsed.pages[0].blocks.append(title)
    page = CharPage(index=0, width=600, height=800, kind=kind)
    doc, _ = fuse("synthetic", parsed, [page], used_cloud=True)
    assert doc.pages[0].blocks[0].type is expected
    body = [s for s in segment(doc) if "p0-b0" in s.block_ids]
    assert [s.source for s in body] == ([_TABLE_PROSE] if expected is BlockType.TEXT else [])


def test_missing_scan_table_html_uses_only_single_column_ocr_paragraphs(tmp_path: Path) -> None:
    path = tmp_path / "scan.pdf"
    row = "The observations were recorded and the equipment was inspected."
    grid = "0.25                 18.0                 15.7"
    with pymupdf.open() as pdf:
        image = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 40, 50), 0)
        image.clear_with(255)
        for text in (row, grid):
            page = pdf.new_page(width=600, height=800)
            page.insert_image(page.rect, pixmap=image)
            for y in (*(100 + 14 * i for i in range(8)), *(330 + 14 * i for i in range(8))):
                page.insert_text((60, y), text, fontsize=10, fontname="cour", render_mode=3)
            page.insert_text((240, 265), "a + b = c", fontsize=10, fontname="cour", render_mode=3)
        pdf.save(path)

    table = layout_block(0, BlockType.TABLE, [45, 70, 560, 705])
    table.source_type = "table_body"
    layout = single_page_layout(table)
    layout.pages.append(layout.pages[0].model_copy(update={"index": 1}))
    pages = extract(path)
    assert all(p.kind is PageKind.SCANNED and not p.chars for p in pages)
    doc, _ = fuse("synthetic", layout, pages, used_cloud=True)
    assert [b.type for b in doc.pages[0].blocks] == [BlockType.TEXT, BlockType.TEXT]
    assert doc.pages[1].blocks[0].type is BlockType.TABLE
    segments = segment(doc)
    assert len(segments) == 2 and all(s.source.count(row) == 8 for s in segments)
    assert all("a + b = c" not in s.source for s in segments)


@pytest.mark.parametrize(
    ("texts", "expected"),
    [
        (
            (
                'The possi3lc error in the com:t"rison was I1 percent.',
                "The drcs and thc v d u were vithi;~lirnits of the estimate.",
            ),
            BlockType.TABLE,
        ),
        (
            (
                "The CO2 chamber was calibrated in 3D with 0.5 mm steps (see Fig. 2).",
                "For x + y = z, Lee et al. used a low-noise sensor (see A.B.C.D.).",
            ),
            BlockType.TEXT,
        ),
    ],
    ids=["damaged-words", "academic-notation"],
)
def test_scan_ocr_fallback_requires_readable_text(texts: tuple[str, ...], expected: BlockType) -> None:
    table = layout_block(0, BlockType.TABLE, [45, 70, 560, 705])
    table.source_type = "table_body"
    row_texts = texts * 8
    rows = [
        layout_block(0, BlockType.TEXT, [60, 100 + i * 14, 510, 110 + i * 14], text).lines[0]
        for i, text in enumerate(row_texts)
    ]
    page = CharPage(index=0, width=600, height=800, kind=PageKind.SCANNED, ocr_lines=rows)
    doc, _ = fuse("synthetic", single_page_layout(table), [page], used_cloud=True)
    assert [b.type for b in doc.blocks()] == [expected]
    assert [s.source for s in segment(doc)] == ([" ".join(row_texts)] if expected is BlockType.TEXT else [])


def test_scan_symbol_definitions_recover_formula_spans_and_leave_code_unchanged() -> None:
    definitions = (
        "c, chord length.\nx, distance along the chord.\ny, distance normal to the surface.\nμ, viscosity of air."
    )
    code = 'def collect(values):\n    return {"first": values[0], "second": values[1]}'
    block = layout_block(0, BlockType.CODE, [40, 40, 540, 540], definitions)
    block.source_type = "code_body"
    block.lines[0].spans.append(LayoutSpan(kind="inline_formula", content=r"\mu=a+b", bbox=block.bbox))
    real = layout_block(1, BlockType.CODE, [40, 600, 540, 720], code)
    real.source_type = "code_body"
    doc, _ = fuse(
        "synthetic",
        single_page_layout(block, real),
        [CharPage(index=0, width=600, height=800, kind=PageKind.SCANNED)],
        used_cloud=True,
    )
    assert [b.type for b in doc.blocks()] == [BlockType.TEXT, BlockType.CODE]
    (seg,) = segment(doc)
    assert seg.formulas == {"m1": r"\mu=a+b"}
    assert seg.source.startswith("c, chord length. x, distance along the chord.")
