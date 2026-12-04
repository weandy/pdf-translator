"""块级解析结果（只有块内容、行内公式写成 $LaTeX$）的公式定位。"""

import pytest

from pdftr.domain.chars import Char, CharPage
from pdftr.domain.geometry import Rect
from pdftr.domain.ir import BlockType
from pdftr.domain.layout import LayoutBlock, LayoutLine, LayoutPage, LayoutResult, LayoutSpan
from pdftr.fusion.build import fuse
from pdftr.fusion.formula_align import (
    _content_parts,
    _repair_native_formula_edges,
    _rich_slice,
    clean_formula_lines,
    exclude_formula_chars,
    locate_formulas,
    merge_torn_formulas,
    promote_native_math_spans,
    recover_omitted_native_math_spans,
    refine_block,
)
from pdftr.fusion.text_fix import restore_dropped_subscripts
from pdftr.translation.segmenter import segment


def _chars(lines: list[str], size: float = 10.0) -> list[Char]:
    """把若干行文字铺成 PDF 字符（等宽 5pt），每行一个行号。"""
    out = []
    for n, text in enumerate(lines):
        for i, c in enumerate(text):
            out.append(Char(c=c, bbox=Rect(x0=10 + 5 * i, y0=20 * n, x1=15 + 5 * i, y1=20 * n + size),
                            font="Times", size=size, line=n))  # fmt: skip
    return out


def _text(chars, idx) -> str:
    return "".join(chars[k].c for k in idx)


def test_native_product_moves_the_last_bold_operand_out_of_prose() -> None:
    glyphs = _chars(["Q=R·S, then words"])
    glyphs[3].font, glyphs[4].bold = "MTSYN", True
    box = Rect.of([10, 0, 90, 10])
    line = LayoutLine(bbox=box, spans=[
        LayoutSpan(kind="inline_formula", content="Q=R", bbox=Rect.of([10, 0, 25, 10])),
        LayoutSpan(kind="text", content="S, then words", bbox=Rect.of([30, 0, 90, 10])),
    ])  # fmt: skip
    formula, after = _repair_native_formula_edges(line, glyphs).spans
    assert formula.content == r"Q=R \cdot \mathbf{S}"
    assert formula.bbox.x1 == glyphs[4].bbox.x1 == after.bbox.x0
    assert after.content == ", then words"
    glyphs[4].bold = False
    assert _repair_native_formula_edges(line, glyphs).spans == line.spans


def test_native_operator_between_adjacent_formulas_combines_their_boxes() -> None:
    glyphs = _chars(["(a)∗f(b)"])
    glyphs[3].font = "CMSY10"
    line = LayoutLine(bbox=Rect.of([10, 0, 50, 10]), spans=[
        LayoutSpan(kind="inline_formula", content="(a)", bbox=Rect.of([10, 0, 25, 10])),
        LayoutSpan(kind="inline_formula", content="f(b)", bbox=Rect.of([30, 0, 50, 10])),
    ])  # fmt: skip
    (formula,) = _repair_native_formula_edges(line, glyphs).spans
    assert formula.content == r"(a) \ast f(b)"
    assert formula.bbox == line.bbox


def test_native_closing_brace_completes_cropping_without_next_word() -> None:
    glyphs = _chars(["{2,4} next"])
    line = LayoutLine(bbox=Rect.of([10, 0, 60, 10]), spans=[
        LayoutSpan(kind="inline_formula", content=r"\{2,4\}", bbox=Rect.of([10, 0, 31, 10])),
        LayoutSpan(kind="text", content="next", bbox=Rect.of([40, 0, 60, 10])),
    ])  # fmt: skip
    formula, text = _repair_native_formula_edges(line, glyphs).spans
    assert formula.bbox.x1 == glyphs[4].bbox.x1 == 35
    assert text.content == "next"


@pytest.mark.parametrize(
    ("group", "latex", "parsed_tail", "expected"),
    [
        ("[0, 1]", r"x \in [0", "<i>,</i> 1", r"x \in [0, 1]"),
        ("{1, 2, 3}", r"x \in \{1, 2,", "3}", r"x \in \{1, 2, 3\}"),
        ("[0, 1)", r"x \in \left[0,", "1)", r"x \in \left[0, 1\right)"),
    ],
)
def test_fuse_completes_the_native_group_but_leaves_citation_and_prose(
    group: str, latex: str, parsed_tail: str, expected: str
) -> None:
    prefix = "Deﬁned by "
    native = f"{prefix}x∈{group}, see [16]."
    row = _chars([native])
    body = r"x \in "
    written = latex.removeprefix(body).removeprefix(r"\left").replace(r"\{", "{")
    end = len(prefix + "x∈" + written)
    box = Rect.of((row[len(prefix)].bbox.x0, 0, row[end - 1].bbox.x1, 10))
    after = Rect.of((row[end].bbox.x0, 0, row[-1].bbox.x1, 10))
    block = _row_block(
        [
            LayoutSpan(kind="text", content="Defined by", bbox=Rect.of((10, 0, box.x0, 10))),
            LayoutSpan(kind="inline_formula", content=latex, bbox=box),
            LayoutSpan(kind="text", content=f"{parsed_tail}, see [16].", bbox=after),
        ]
    )
    before, formula, prose = clean_formula_lines(block, row).lines[0].spans
    assert before.content == "Defined by"
    assert formula.content == expected
    assert formula.bbox.x1 == row[len(prefix + group) + 1].bbox.x1 == prose.bbox.x0
    assert prose.content == ", see [16]."


def test_incomplete_interval_does_not_search_past_prose_for_a_closing_bracket() -> None:
    native = "x∈[0; see [16]."
    row = _chars([native])
    block = _row_block(
        [
            LayoutSpan(kind="inline_formula", content=r"x \in [0", bbox=Rect.of((10, 0, 30, 10))),
            LayoutSpan(kind="text", content="; see [16].", bbox=Rect.of((30, 0, row[-1].bbox.x1, 10))),
        ]
    )
    assert clean_formula_lines(block, row).lines == block.lines


def test_native_superscript_survives_neighbor_line_and_preserves_transpose() -> None:
    chars = _chars(["previous words", "A R eT then"])
    for c in chars:
        if c.line == 0:
            c.bbox = c.bbox.model_copy(update={"y0": 8, "y1": 20})
            c.origin_y = 16
        else:
            c.origin_y = 28
    power, transpose = chars[18:20]
    power.bbox = power.bbox.model_copy(update={"y0": 16, "y1": 24})
    power.size, power.origin_y = 7, 23
    transpose.c, transpose.size, transpose.origin_y = "⊤", 7, 23
    transpose.bbox = transpose.bbox.model_copy(update={"y0": 16, "y1": 24})
    lines = [
        LayoutLine(bbox=Rect.of([10, 8, 80, 20]), spans=[
            LayoutSpan(kind="text", content="previous words", bbox=Rect.of([10, 8, 80, 20])),
        ]),
        LayoutLine(bbox=Rect.of([10, 20, 65, 30]), spans=[
            LayoutSpan(kind="text", content="A", bbox=Rect.of([10, 20, 15, 30])),
            LayoutSpan(kind="inline_formula", content="R^{e}", bbox=Rect.of([20, 19, 40, 30])),
            LayoutSpan(kind="text", content="then", bbox=Rect.of([45, 20, 65, 30])),
        ]),
    ]  # fmt: skip
    block = LayoutBlock(bbox=Rect.of([10, 8, 80, 30]), type=BlockType.TEXT, order=0, lines=lines)
    formula = clean_formula_lines(block, chars).lines[1].spans[1]
    assert formula.content == r"R^{e \top}" and formula.bbox.y0 == transpose.bbox.y0


def test_split_numeric_groups_use_the_original_text_and_leave_a_separate_formula() -> None:
    first, second = "Use X (q=2, 4, 8) here [12,13,", "27] for evidence."
    chars = _chars([first, second])
    one = Rect.of([10, 0, 10 + 5 * len(first), 10])
    two = Rect.of([10, 20, 10 + 5 * len(second), 30])
    block = LayoutBlock(
        type=BlockType.TEXT, order=0, bbox=Rect.of([10, 0, one.x1, 30]), lines=[
            LayoutLine(bbox=one, spans=[
                LayoutSpan(kind="text", content="Use", bbox=Rect.of([10, 0, 25, 10])),
                LayoutSpan(kind="inline_formula", content="X (q=2,4,", bbox=Rect.of([30, 0, 85, 10])),
                LayoutSpan(kind="text", content="8) here", bbox=Rect.of([85, 0, 120, 10])),
                LayoutSpan(kind="inline_formula", content="^{[12,13}", bbox=Rect.of([120, 0, one.x1, 10])),
            ]),
            LayoutLine(bbox=two, spans=[LayoutSpan(kind="text", content=second, bbox=two)]),
        ],
    )  # fmt: skip
    repaired = clean_formula_lines(block, chars)
    _, formula, params, cite = repaired.lines[0].spans
    assert formula.content == "X" and formula.bbox.x1 == chars[4].bbox.x1
    assert params.content == "(q=2, 4, 8) here"
    assert cite.kind == "text" and cite.content == "[12,13,"


def test_native_comparison_after_accent_promotes_the_complete_quantity() -> None:
    row = _chars(["for v˙¯ ≪ 80 units are used."])
    row[4].italic = True
    for i in (5, 6):
        row[i].font = "MTSYN"
        row[i].bbox = Rect.of([31, -2 - (6 - i), 35, 7])
    row[8].font = "MTSYN"
    # 压掉模拟字形间的多余空格，令算符与变量仍在同一个表达式内。
    row[8].bbox = Rect.of([38, 0, 43, 10])
    box = Rect.of([10, -3, row[-1].bbox.x1, 10])
    block = LayoutBlock(type=BlockType.TEXT, order=0, bbox=box, lines=[LayoutLine(bbox=box, spans=[
        LayoutSpan(kind="text", content="for ˙v 80 units are used.", bbox=box),
    ])])  # fmt: skip
    before, expr, after = recover_omitted_native_math_spans(block, row).lines[0].spans
    assert before.content.strip() == "for"
    assert expr.content == r"\dot{\bar{v}} \ll 80"
    assert after.content.strip() == "units are used."


@pytest.mark.parametrize(
    ("latex", "expected"),
    [
        ("x=1; y=2", ["", "x=1", "; ", "y=2", ""]),
        (r"f(x; \theta)", ["", r"f(x; \theta)", ""]),
        (r"\{x; x>0\}", ["", r"\{x; x>0\}", ""]),
        (r"x\;y", ["", r"x\;y", ""]),
        (r"\left|x; y\right|", ["", r"\left|x; y\right|", ""]),
        (r"\begin{matrix}x;y\end{matrix}", ["", r"\begin{matrix}x;y\end{matrix}", ""]),
        ("x; {^2}", ["", "x", "; <sup>2</sup>"]),
        ("x; ^{3}", ["", "x", "; <sup>3</sup>"]),
        ("x; (4)", ["", "x", "; (4)"]),
        ("x_{;}", ["", "x", ";"]),
        ("x_{;a}", ["", "x_{;a}", ""]),
        ("x's", ["", "x", "'s"]),
        ("x{' }s", ["", "x", "'s"]),
        ("x'+s", ["", "x'+s", ""]),
        (r"\mathrm{i.e.,} x", ["i.e., ", "x", ""]),
        (r"\mathrm{e.g.,} x", ["e.g., ", "x", ""]),
        (r"\operatorname{Eq.}(2), x", ["Eq. (2), ", "x", ""]),
        (r"\mathrm{e.g.}x", ["", r"\mathrm{e.g.}x", ""]),
        (r"N \mathrm{widgets}", ["", "N", " widgets"]),
        (r"N_{\mathrm{insp}}", ["", r"N_{\mathrm{insp}}", ""]),
        (r"x\mathrm{mol}", ["", r"x\mathrm{mol}", ""]),
        (r"x+\mathrm{sin}", ["", r"x+\mathrm{sin}", ""]),
        ("(x+1", ["(", "x+1", ""]),
        ("x+1)", ["", "x+1", ")"]),
        (r"\left(x+1", ["(", "x+1", ""]),
        (r"x+1\right)", ["", "x+1", ")"]),
        (r"D D T = 1 . (", ["", "D D T = 1 .", "("]),
        (r"\mathrm { i . e . , } O _ { 1 , 2 }", ["i.e., ", r"O _ { 1 , 2 }", ""]),
        (r"\operatorname { E q . } \left( 4 \right) , h _ { x }", ["Eq. (4), ", r"h _ { x }", ""]),
        (r"n _ { i } \mathrm { w o r d s }", ["", r"n _ { i }", " words"]),
        (r"M = ( A , B ) _ { ; }", ["", "M = ( A , B )", ";"]),
        (r"X _ { 2 } { ' } s", ["", r"X _ { 2 }", "'s"]),
        ("[0,1)", ["", "[0,1)", ""]),
        ("(0,1]", ["", "(0,1]", ""]),
    ],
)
def test_formula_boundaries_and_mathematical_negative_examples(latex, expected):
    assert _content_parts(f"$ {latex} $") == expected


@pytest.mark.parametrize(("mark", "kind"), [(",", "text"), ("·", "inline_formula")])
def test_native_punctuation_with_superscript_is_distinct_from_math_dot(mark: str, kind: str) -> None:
    chars = _chars([f"Defined{mark}2 here."])
    chars[8] = chars[8].model_copy(update={"size": 7.0, "bbox": Rect.of([50, -2, 55, 5])})
    row = Rect.of([10, -2, 85, 10])
    spans = [
        LayoutSpan(kind="text", content="Defined", bbox=Rect.of([10, 0, 45, 10])),
        LayoutSpan(kind="inline_formula", content=r"\cdot ^ { 2 }", bbox=Rect.of([44, -2, 54, 10])),
        LayoutSpan(kind="text", content=" here.", bbox=Rect.of([55, 0, 85, 10])),
    ]
    block = LayoutBlock(type=BlockType.TEXT, order=0, bbox=row, lines=[LayoutLine(bbox=row, spans=spans)])

    corrected = clean_formula_lines(block, chars).lines[0].spans[1]

    assert corrected.kind == kind
    assert corrected.content == (",<sup>2</sup>" if mark == "," else r"\cdot ^ { 2 }")


def test_clean_formula_line_keeps_scripts_and_an_untouched_formula_box():
    chars = _chars(["Use x; 2 with z and H2O."])
    exact = Rect.of([78, 1, 83, 9])
    bbox = Rect.of([10, 0, 135, 10])
    spans = [
        LayoutSpan(kind="text", content="Use", bbox=bbox),
        LayoutSpan(kind="inline_formula", content="x; {^2}", bbox=Rect.of([30, 0, 55, 10])),
        LayoutSpan(kind="text", content="with", bbox=bbox),
        LayoutSpan(kind="inline_formula", content="z", bbox=exact),
        LayoutSpan(kind="text", content="and H<sub>2</sub>O.", bbox=bbox),
    ]
    source = LayoutBlock(type=BlockType.TEXT, bbox=bbox, order=0, lines=[LayoutLine(bbox=bbox, spans=spans)])
    for row in (chars, []):
        result = clean_formula_lines(source, row)
        result_spans = result.lines[0].spans
        formulas = [s for s in result_spans if s.kind == "inline_formula"]
        text = " ".join(s.content for s in result_spans if s.kind == "text")
        assert [s.content for s in formulas] == ["x", "z"]
        assert "<sup>2</sup>" in text and "H<sub>2</sub>O" in text
        assert formulas[1].bbox == exact
        if row:
            assert formulas[0].bbox == chars[4].bbox


def test_torn_formula_requires_unique_math_bridge_and_a_single_visual_row():
    chars = _chars(["f(x, k)"])
    for c in chars:
        c.font = "CMMI10"
    boxes = [Rect.of([10, 0, 25, 10]), Rect.of([25, 0, 40, 10]), Rect.of([40, 0, 45, 10])]
    spans = [
        LayoutSpan(kind=kind, content=text, bbox=box)
        for kind, text, box in zip(
            ("inline_formula", "text", "inline_formula"), ("f(x", ", k", ")"), boxes, strict=True
        )
    ]
    line = LayoutLine(bbox=Rect.of([10, 0, 45, 10]), spans=spans)
    (merged,) = merge_torn_formulas(line, chars).spans
    assert merged.content == "f(x , k )" and merged.bbox == line.bbox
    chars[5].font = "Times"
    assert merge_torn_formulas(line, chars).spans == spans
    chars[5].font = "CMMI10"
    spans[1].bbox = Rect.of([20, 0, 40, 10])
    assert merge_torn_formulas(line, chars).spans == spans


def _torn_line(left, bridge, right, *, font="Times", italic=False, bold=False, gap=0):
    chars = _chars(["x" + bridge + "y"])
    for i, glyph in enumerate(chars):
        shift = 0 if i == 0 else gap if i <= len(bridge) else 2 * gap
        glyph.bbox = Rect.of([glyph.bbox.x0 + shift, 0, glyph.bbox.x1 + shift, 10])
        if 0 < i <= len(bridge):
            glyph.font, glyph.italic, glyph.bold = font, italic, bold
    middle_box = Rect.of([chars[1].bbox.x0, 0, chars[-2].bbox.x1, 10])
    spans = [
        LayoutSpan(kind="inline_formula", content=left, bbox=chars[0].bbox),
        LayoutSpan(kind="text", content=bridge, bbox=middle_box),
        LayoutSpan(kind="inline_formula", content=right, bbox=chars[-1].bbox),
    ]
    return LayoutLine(bbox=Rect.of([10, 0, chars[-1].bbox.x1, 10]), spans=spans), chars


@pytest.mark.parametrize(
    ("left", "right"),
    [(r"\left(x", r"y\right)"), ("[x", "y]"), (r"\{x", r"y\}"), (r"\langle x", r"y\rangle")],
)
def test_torn_formula_restores_complementary_outer_delimiters(left, right):
    line, chars = _torn_line(left, ", k", right, italic=True)
    (merged,) = merge_torn_formulas(line, chars).spans
    assert merged.content == f"{left} , k {right}"


@pytest.mark.parametrize(
    ("bridge", "expected", "style"),
    [
        (", x", r", \mathbf{x}", {"bold": True}),
        ("; sin", "; sin", {}),
        ("-1.2,x≤2", r"-1.2,x\le 2", {"font": "CambriaMath"}),
        ("−1×2·3≥", r"-1\times 2\cdot 3\ge", {}),
        ("=", "=", {}),
    ],
)
def test_torn_formula_math_items_and_glyph_styles(bridge, expected, style):
    line, chars = _torn_line("(x", bridge, "y)", **style)
    (merged,) = merge_torn_formulas(line, chars).spans
    assert merged.content == f"(x {expected} y)"


@pytest.mark.parametrize(
    ("bridge", "style"),
    [
        (", AND", {"italic": True, "bold": True}),
        ("where", {"font": "CMMI10"}),
        (", density", {}),
        (", m", {}),
        ("x", {"bold": True}),
        ("sin", {}),
        ("x,y,z,w", {"italic": True}),
        ("123456789,1234567", {}),
        ("x 2", {"italic": True}),
        ("x_1", {"italic": True}),
        (r"x,\alpha", {"italic": True}),
    ],
)
def test_torn_formula_rejects_prose_and_bridges_without_evidence(bridge, style):
    line, chars = _torn_line("(x", bridge, "y)", **style)
    assert merge_torn_formulas(line, chars).spans == line.spans


@pytest.mark.parametrize(("gap", "merged"), [(-4, False), (-2, True), (15, True), (16, False)])
def test_torn_formula_uses_local_median_gap_and_overlap(gap, merged):
    line, chars = _torn_line("(x", ", abc", "y)", italic=True, gap=gap)
    assert (len(merge_torn_formulas(line, chars).spans) == 1) is merged


@pytest.mark.parametrize(("left", "right"), [("(x", "y]"), ("[(x", "y)]"), ("{x", "y}")])
def test_torn_formula_rejects_mismatched_or_nested_unpaired_delimiters(left, right):
    line, chars = _torn_line(left, ", k", right, italic=True)
    assert merge_torn_formulas(line, chars).spans == line.spans


def test_torn_formula_rejects_mismatched_glyph_text_and_multiple_visual_rows():
    line, chars = _torn_line("(x", ", k", "y)", italic=True)
    chars[3].c = "n"
    assert merge_torn_formulas(line, chars).spans == line.spans
    chars[3].c = "k"
    chars[-1].line = 1
    right = chars[-1].bbox
    chars[-1].bbox = Rect.of([right.x0, 20, right.x1, 30])
    line.spans[2].bbox = chars[-1].bbox
    line.bbox = Rect.of([10, 0, right.x1, 30])
    assert merge_torn_formulas(line, chars).spans == line.spans


def test_formula_found_between_anchor_text():
    chars = _chars(["Let f(θ) be a noisy objective."])
    (f,) = locate_formulas("Let $f(\\theta)$ be a noisy objective.", chars)
    assert _text(chars, f.chars) == "f(θ)"


def test_adjacent_formulas_separated_by_comma():
    chars = _chars(["with a, b and c."])
    found = locate_formulas("with $a$, $b$ and $c$.", chars)
    assert [_text(chars, f.chars) for f in found] == ["a", "b", "c"]


def test_formula_at_block_end_does_not_swallow_text():
    # 公式在末尾、后面没有可对齐的文字：只取未被正文占用的字符，正文不会被圈进来
    chars = _chars(["the update rule is", "θt ← θt−1 − α·mt"])
    (f,) = locate_formulas("the update rule is $\\theta_t \\leftarrow \\theta_{t-1} - \\alpha \\cdot m_t$", chars)
    assert _text(chars, f.chars).replace(" ", "") == "θt←θt−1−α·mt"


def test_implausible_span_is_dropped():
    # 识别结果漏了一大段正文：推算出的范围远多于公式本身的字符，放弃位置
    chars = _chars(["We use x here and then a lot of text the parser missed entirely."])
    (f,) = locate_formulas("We use $x$", chars)
    assert f.chars == []


def test_refine_block_builds_lines_and_formula_spans():
    chars = _chars(["Let f(θ) be a", "function of θ."])
    block = LayoutBlock(type=BlockType.TEXT, bbox=Rect(x0=0, y0=0, x1=200, y1=40), order=0,
                        content="Let $f(\\theta)$ be a function of $\\theta$.")  # fmt: skip
    refined, total, found = refine_block(block, chars)
    assert (total, found) == (2, 2)
    kinds = [[(s.kind, s.content) for s in line.spans] for line in refined.lines]
    assert kinds == [
        [("text", "Let"), ("inline_formula", "f(\\theta)"), ("text", "be a")],
        [("text", "function of"), ("inline_formula", "\\theta"), ("text", ".")],
    ]


def test_refine_block_without_chars_counts_only_nonempty_trimmed_formulas():
    box = Rect.of([0, 0, 200, 40])
    block = LayoutBlock(type=BlockType.TEXT, bbox=box, order=0, content="Let $ x_1 $ and $   $ be inputs.")
    refined, total, found = refine_block(block, [])
    (line,) = refined.lines
    (formula,) = [span for span in line.spans if span.kind == "inline_formula"]
    assert (total, found) == (1, 0)
    assert formula.content == "x_1" and not formula.located


def test_formula_box_ignores_tall_math_glyph_extents():
    # 根号等数学符号的字框按数学字体上下边界计算，高出一大截；公式框不能被它撑高，否则会盖住上下行的正文
    chars = _chars(["When x = y we stop"])
    sqrt = chars[7].model_copy(update={"c": "√", "bbox": Rect(x0=45, y0=-15, x1=50, y1=25)})  # “=”换成超高的根号
    chars[7] = sqrt
    block = LayoutBlock(type=BlockType.TEXT, bbox=Rect(x0=0, y0=-20, x1=200, y1=30), order=0,
                        content="When $x \\sqrt y$ we stop")  # fmt: skip
    refined, _, found = refine_block(block, chars)
    (formula,) = [s for line in refined.lines for s in line.spans if s.kind == "inline_formula"]
    assert found == 1 and formula.bbox.y0 == 0 and formula.bbox.y1 == 10


def test_cross_visual_line_formula_box_covers_all_formula_rows():
    chars = _chars(["Start ab", "cd End"])
    block = LayoutBlock(type=BlockType.TEXT, bbox=Rect(x0=0, y0=0, x1=200, y1=40), order=0,
                        content="Start $abcd$ End")  # fmt: skip
    refined, _, found = refine_block(block, chars)
    (formula,) = [s for line in refined.lines for s in line.spans if s.kind == "inline_formula"]
    assert found == 1 and formula.bbox.y1 > 20


def test_block_formula_cleanup_with_and_without_pdf_characters():
    source = (
        r"ReL $\mathrm{{U}}{:}500\times 300\times 100,$ then $\mathrm{If} r_t(\theta)$ use $\pi_\theta\colon$ done."
    )
    chars = _chars(["ReLU: 500×300×100, then If rt(θ) use πθ: done."])
    block = LayoutBlock(type=BlockType.TEXT, order=0, bbox=Rect.of([0, 0, 250, 20]), content=source)
    for page_chars in (chars, []):
        refined, total, found = refine_block(block, page_chars)
        spans = [s for line in refined.lines for s in line.spans]
        assert total == 3 and found == (3 if page_chars else 0)
        assert [s.content for s in spans if s.kind == "inline_formula"] == [
            r"500\times 300\times 100",
            r"r_t(\theta)",
            r"\pi_\theta",
        ]
        assert [s.content.strip() for s in spans if s.kind == "text"] == ["ReLU:", ", then If", "use", ": done."]


def test_formula_cleanup_preserves_math_dots_and_variables():
    content = r"Start $x_{.}$, $x^{.}$, $3.14$, $a\cdots$, $a\ldots$, $x\colon y$, $x _ { : }$, $n,$ and $If x$."
    block = LayoutBlock(type=BlockType.TEXT, order=0, bbox=Rect.of([0, 0, 250, 20]), content=content)
    refined, total, _ = refine_block(block, [])
    assert total == 9
    assert [s.content for s in refined.lines[0].spans if s.kind == "inline_formula"] == [
        "x_{.}",
        "x^{.}",
        "3.14",
        r"a\cdots",
        r"a\ldots",
        r"x\colon y",
        "x _ { : }",
        "n",
        "x",
    ]


def test_formula_box_is_clamped_to_both_adjacent_visual_rows():
    chars = _chars(["previous paragraph", "Let fx be an input", "next paragraph"])
    for i, char in enumerate(chars):
        top = char.line * 9
        chars[i] = char.model_copy(update={"bbox": Rect.of([char.bbox.x0, top, char.bbox.x1, top + 14])})
    block = LayoutBlock(
        type=BlockType.TEXT,
        order=0,
        bbox=Rect.of([0, 0, 250, 35]),
        content="previous paragraph Let $fx$ be an input next paragraph",
    )
    refined, _, found = refine_block(block, chars)
    (formula,) = [s for line in refined.lines for s in line.spans if s.kind == "inline_formula"]
    assert found == 1
    assert (formula.bbox.y0, formula.bbox.y1) == (11.5, 20.5)


@pytest.mark.parametrize(
    ("content", "parts"),
    [
        (
            r"Value Network v: ReL $\mathrm { { U } } { : } 5 0 0 \times 3 0 0 \times 1 0 0 ,$ number",
            ["Value Network v: ReLU: ", r"5 0 0 \times 3 0 0 \times 1 0 0", ", number"],
        ),
        (r"$\mathrm { I f } r _ { t } ( \theta )$ deviates", ["If ", r"r _ { t } ( \theta )", " deviates"]),
        *[
            (rf"$\mathrm {{ D }} _ {{ 1 }} {colon}$ A new solution", ["", r"\mathrm { D } _ { 1 }", ": A new solution"])
            for colon in (r"\mathrm { : }", r"\text { : }", "{ : }", r"\colon")
        ],
    ],
)
def test_content_parts_clean_spaced_mineru_formula_boundaries(content, parts):
    assert _content_parts(content) == parts


def test_formula_box_keeps_elsevier_glyphs_until_adjacent_row_midpoints():
    chars = _chars(["Previous line", "Let st+1 be the result", "Next line"], size=8.0)
    for i, char in enumerate(chars):
        center = 10 + char.line * 10.5
        height, size = 13.1, 8.0
        if char.line == 1 and 35 <= char.bbox.x0 <= 45:  # t、+、1
            center += 2
            height = 5.0 if char.c == "+" else 9.1
            size = 5.6
        chars[i] = char.model_copy(update={
            "bbox": Rect.of([char.bbox.x0, center - height / 2, char.bbox.x1, center + height / 2]), "size": size,
        })  # fmt: skip
    block = LayoutBlock(
        type=BlockType.TEXT, order=0, bbox=Rect.of([0, 0, 250, 40]),
        content="Previous line Let $s_{t+1}$ be the result Next line",
    )  # fmt: skip
    refined, total, found = refine_block(block, chars)
    (formula,) = [s for line in refined.lines for s in line.spans if s.kind == "inline_formula"]
    assert (total, found) == (1, 1)
    assert (formula.bbox.y0, formula.bbox.y1) == pytest.approx((15.25, 25.75))
    assert formula.bbox.height == pytest.approx(10.5)


def test_clean_formula_lines_preserves_literal_dollar_in_text_span():
    box = Rect.of([0, 0, 200, 10])
    spans = [
        LayoutSpan(kind="text", content="It costs $50 when", bbox=box),
        LayoutSpan(kind="inline_formula", content="x,", bbox=box),
        LayoutSpan(kind="inline_formula", content=r"\mathrm { I f } y", bbox=box),
        LayoutSpan(kind="text", content="is positive.", bbox=box),
    ]
    block = LayoutBlock(type=BlockType.TEXT, order=0, bbox=box, lines=[LayoutLine(bbox=box, spans=spans)])
    assert clean_formula_lines(block, []).lines == block.lines


def test_clean_formula_lines_locates_characters_just_outside_mineru_line_box():
    # 字符中心比 MinerU 行框顶边高 0.5pt，仍应走原生字符定位。
    box = Rect.of([0, 5.5, 200, 10])
    spans = [
        LayoutSpan(kind="inline_formula", content=r"\mathrm { I f } x", bbox=box),
        LayoutSpan(kind="text", content="changes", bbox=box),
    ]
    block = LayoutBlock(type=BlockType.TEXT, order=0, bbox=box, lines=[LayoutLine(bbox=box, spans=spans)])
    (line,) = clean_formula_lines(block, _chars(["If x changes"])).lines
    assert [(span.kind, span.content) for span in line.spans] == [
        ("text", "If"), ("inline_formula", "x"), ("text", "changes"),
    ]  # fmt: skip
    assert line.spans[1].located


def _row_block(spans: list[LayoutSpan]) -> LayoutBlock:
    box = Rect(
        x0=min(s.bbox.x0 for s in spans),
        y0=min(s.bbox.y0 for s in spans),
        x1=max(s.bbox.x1 for s in spans),
        y1=max(s.bbox.y1 for s in spans),
    )
    return LayoutBlock(type=BlockType.TEXT, bbox=box, order=0, lines=[LayoutLine(bbox=box, spans=spans)])


@pytest.mark.parametrize("cut", [4, 6])
def test_math_word_recovers_prefix_without_clipping_descenders(cut: int) -> None:
    chars = _chars(["A macℎinejn", "next row example"])
    for c in chars:
        if c.line == 1:
            c.bbox = Rect.of([c.bbox.x0, 12.5, c.bbox.x1, 18.0])
            c.origin_y = 18.5
        else:
            c.origin_y = 8
    for c in chars[2:9]:
        c.font = "Times" if c.c == "ℎ" else "STIXMath-Italic"
    for c in chars[9:11]:
        c.size, c.origin_y = 7.0, 10.0
        c.bbox = Rect.of([c.bbox.x0, 6.0, c.bbox.x1, 12.0])
    word = "machine"
    start = chars[2 + cut].bbox.x0
    block = _row_block(
        [
            LayoutSpan(kind="text", content="A " + word[:cut], bbox=Rect.of([10, 0, start, 10])),
            LayoutSpan(kind="inline_formula", content=word[cut:] + "_{jn}", bbox=Rect.of([start, 0, 65, 8])),
        ]
    )
    text, formula = clean_formula_lines(block, chars).lines[0].spans
    assert text.content.strip() == "A"
    assert text.bbox.x1 == formula.bbox.x0 == chars[2].bbox.x0
    assert formula.content == "machine_{jn}"
    assert chars[9].bbox.y1 == formula.bbox.y1 < chars[11].bbox.y0


def test_adjacent_formulas_reclaim_only_their_math_fragments() -> None:
    chars = _chars(["pq, macℎine"])
    for c in chars:
        c.font = "CMMI10" if c.c.isalpha() and c.c != "ℎ" else "Times"
    block = _row_block(
        [
            LayoutSpan(kind="inline_formula", content="pq", bbox=chars[0].bbox),
            LayoutSpan(kind="text", content="q, <i>machin</i>", bbox=Rect.of([15, 0, 60, 10])),
            LayoutSpan(kind="inline_formula", content="e_i", bbox=chars[10].bbox),
        ]
    )
    left, text, right = clean_formula_lines(block, chars).lines[0].spans
    assert (left.content, text.content.strip(), right.content) == ("pq", ",", "machine_i")
    assert (left.bbox.x1, text.bbox.x0) == (chars[1].bbox.x1,) * 2
    assert (text.bbox.x1, right.bbox.x0) == (chars[4].bbox.x0,) * 2


@pytest.mark.parametrize(
    ("word", "cut", "script"),
    [("machine", 4, "j,m"), ("RPT", 0, "j,m"), *(("x", 0, f"i{mark}1") for mark in "+-−*/")],
)
def test_formula_recovers_internal_script_separator_only(word: str, cut: int, script: str) -> None:
    chars = _chars([word + script + ", next"])
    for c in chars[: len(word)]:
        c.font = "CMMI10"
    for c in chars[len(word) : len(word) + len(script)]:
        c.size, c.origin_y = 7, 11
        c.bbox = Rect.of([c.bbox.x0, 6, c.bbox.x1, 13])
    # 中间标点可能只有字框符合下标，字体报告的字号和基线仍与正文相同。
    mark = chars[len(word) + 1]
    mark.size, mark.origin_y = 10, 8
    for c in chars:
        if c.origin_y is None:
            c.origin_y = 8
    start = chars[cut].bbox.x0
    edge = chars[len(word)].bbox.x1
    spans = [LayoutSpan(kind="text", content=word[:cut], bbox=Rect.of([10, 0, start, 10]))] if cut else []
    spans += [
        LayoutSpan(kind="inline_formula", content=word[cut:] + "_{" + script + "}", bbox=Rect.of([start, 0, edge, 13])),
        LayoutSpan(kind="text", content=script[1:] + ", next", bbox=Rect.of([edge, 0, chars[-1].bbox.x1, 13])),
    ]
    formula, text = clean_formula_lines(_row_block(spans), chars).lines[0].spans
    assert (formula.content, text.content) == (word + "_{" + script + "}", ", next")
    assert formula.bbox == Rect.of([10, 0, chars[len(word) + 2].bbox.x1, 13])
    assert text.bbox.x0 >= formula.bbox.x1


def test_script_separator_recovers_left_prescript_and_requires_adjacent_glyphs() -> None:
    chars = _chars(["j,mQ next"])
    for c in chars[:3]:
        c.size = 7
        c.bbox = Rect.of([c.bbox.x0, 6, c.bbox.x1, 13])
    left = LayoutSpan(kind="text", content="j,", bbox=Rect.of([10, 6, 20, 13]))
    formula = LayoutSpan(kind="inline_formula", content="{}_{j,m}Q", bbox=Rect.of([20, 0, 30, 13]))
    block = _row_block([left, formula])
    (whole,) = clean_formula_lines(block, chars).lines[0].spans
    assert whole.bbox == Rect.of([10, 0, 30, 13])
    chars[0].bbox = Rect.of([4, 6, 9, 13])
    assert clean_formula_lines(block, chars).lines[0].spans == [left, formula]


@pytest.mark.parametrize("content", ["<i>jm </i>next", "<b><i>jm </i></b>next"])
def test_rich_slice_preserves_space_without_empty_emphasis(content: str) -> None:
    assert _rich_slice(content, 2, 7) == " next"


@pytest.mark.parametrize("overlap", [False, True])
@pytest.mark.parametrize("native_prefix", ["", "uv"])
def test_internal_script_copy_requires_native_right_context(overlap: bool, native_prefix: str) -> None:
    chars = _chars(["Kuv=(A+B)" + native_prefix + "; next"])
    for c in chars:
        c.origin_y = 8
    for c in chars[1:3]:
        c.size, c.origin_y = 7, 11
    left = chars[1 if overlap else 9].bbox.x0
    block = _row_block(
        [
            LayoutSpan(kind="inline_formula", content="K_{uv}=(A+B)", bbox=Rect.of([10, 0, chars[8].bbox.x1, 12])),
            LayoutSpan(
                kind="text", content=" <i><sub>uv</sub></i>; next", bbox=Rect.of([left, 0, chars[-1].bbox.x1, 12])
            ),
        ]
    )
    formula, text = clean_formula_lines(block, chars).lines[0].spans
    assert formula.content == "K_{uv}=(A+B)"
    assert text.content.strip() == ("<i><sub>uv</sub></i>" if native_prefix else "") + "; next"


@pytest.mark.parametrize("mark", [",", "."])
@pytest.mark.parametrize(("mark_size", "mark_y", "keep"), [(7.97, 8, False), (7.97, 11, True), (5.5, 8, True)])
def test_mixed_row_tail_uses_prose_size_and_baseline(mark: str, mark_size: float, mark_y: float, keep: bool) -> None:
    chars = _chars(["see (x,y)" + mark])
    for c in chars:
        c.size, c.origin_y = 7.97, 8
    for c in chars[4:9]:
        c.size, c.font = 9.96, "CMSY10"
    chars[-1].size, chars[-1].origin_y = mark_size, mark_y
    block = _row_block(
        [
            LayoutSpan(kind="text", content="see ", bbox=Rect.of([10, 0, 30, 10])),
            LayoutSpan(kind="inline_formula", content="(x,y)", bbox=Rect.of([30, 0, chars[-1].bbox.x1, 12])),
        ]
    )
    spans = clean_formula_lines(block, chars).lines[0].spans
    assert spans[1].bbox.contains_point(*chars[6].bbox.center)
    assert spans[1].bbox.contains_point(*chars[-1].bbox.center) == keep
    assert [s.content for s in spans[2:]] == ([] if keep else [mark])


def test_tall_main_symbol_still_clamps_to_both_midpoints() -> None:
    chars = _chars(["aaaa", "a∈aa", "aaaa"])
    for c in chars:
        y = 100 + 12 * c.line
        c.bbox = Rect.of([c.bbox.x0, y, c.bbox.x1, y + 10])
        c.origin_y = y + 8
    symbol = chars[5]
    symbol.font = "CMSY10"
    symbol.bbox = Rect.of([15, 107, 20, 124.29])
    block = _row_block([LayoutSpan(kind="inline_formula", content=r"\in", bbox=symbol.bbox)])
    (formula,) = clean_formula_lines(block, chars).lines[0].spans
    assert (formula.bbox.y0, formula.bbox.y1) == (111, 123)


def test_formula_owns_attached_scripts_once_and_keeps_neighbor_text() -> None:
    chars = _chars(["RPTjm end"])
    for i, c in enumerate(chars[3:5]):
        c.size, c.origin_y = 7, 11
        c.bbox = Rect.of([24 + 2 * i, 7, 26 + 2 * i, 13])
    raw_box = Rect.of([10, 0, 26, 8])
    block = _row_block(
        [
            LayoutSpan(kind="inline_formula", content="RPT_{jm}", bbox=raw_box),
            LayoutSpan(kind="text", content="<i>jm</i> end", bbox=Rect.of([24, 6, 55, 13])),
        ]
    )
    formula, right = clean_formula_lines(block, chars).lines[0].spans
    assert (formula.bbox.x1, formula.bbox.y1) == (28, 13)
    assert right.content.strip() == "end"
    assert exclude_formula_chars(chars, [raw_box], 10, 8) == chars[5:]
    assert exclude_formula_chars(chars, [formula.bbox], 10) == chars[5:]
    shallow = raw_box.model_copy(update={"y1": 4})
    assert exclude_formula_chars(chars[3:5], [shallow], 10, 8) == []
    assert exclude_formula_chars(chars[3:5], [shallow], 10) == chars[3:5]
    neighbor = chars[3].model_copy(update={"bbox": Rect.of([25, 17, 27, 23]), "origin_y": 22})
    regular = chars[3].model_copy(update={"size": 10, "origin_y": 8})
    assert exclude_formula_chars([neighbor, regular], [raw_box], 10, 8) == [neighbor, regular]


@pytest.mark.parametrize("punct", [",", ";", "."])
@pytest.mark.parametrize("already_in_text", [False, True])
def test_formula_returns_trailing_prose_mark_once(punct: str, already_in_text: bool) -> None:
    chars = _chars(["f(x)" + punct + " next"])
    comma = chars[4]
    comma.bbox = comma.bbox.model_copy(update={"x0": comma.bbox.x0 + 0.4})
    block = _row_block(
        [
            LayoutSpan(kind="inline_formula", content="f(x)", bbox=Rect.of([10, 0, 35, 10])),
            LayoutSpan(
                kind="text", content=(punct if already_in_text else "") + " next", bbox=Rect.of([35, 0, 60, 10])
            ),
        ]
    )
    formula, text = clean_formula_lines(block, chars).lines[0].spans
    assert formula.bbox.x1 < chars[4].bbox.center[0] and text.bbox.contains_point(*chars[4].bbox.center)
    assert text.content == punct + " next"
    assert formula.bbox.x1 + 0.3 <= comma.bbox.x0


def test_trim_trailing_punctuation_retains_unmapped_formula_ink() -> None:
    chars = _chars(["240 ; after text"])
    numeric_part, hidden, mark = chars[2:5]
    block = _row_block([
        LayoutSpan(kind="inline_formula", content="P_{n}=240V;", bbox=Rect.of([10, 0, mark.bbox.x1, 10])),
        LayoutSpan(kind="text", content="after text", bbox=Rect.of([mark.bbox.x1, 0, 90, 10])),
    ])  # fmt: skip
    formula, text = clean_formula_lines(block, chars).lines[0].spans
    assert formula.content == "P_{n}=240V"
    assert formula.bbox.x1 - numeric_part.bbox.x1 > 4
    assert hidden.bbox.center[0] < formula.bbox.x1 < mark.bbox.x0
    assert text.content == ";after text"


@pytest.mark.parametrize(
    ("native", "latex", "font"),
    [("f(x,y)", "f(x,y)", "Times"), ("f(x,", "f", "Times"), ("x,", "x", "CMSY10"), ("a.", "a", "Times")],
)
def test_formula_keeps_internal_or_mathematical_marks(native: str, latex: str, font: str) -> None:
    chars = _chars([native])
    chars[-1].font = font
    box = Rect.of([10, 0, chars[-1].bbox.x1, 10])
    block = _row_block([LayoutSpan(kind="inline_formula", content=latex, bbox=box)])
    assert clean_formula_lines(block, chars).lines == block.lines


@pytest.mark.parametrize(("letter", "font"), [("R", "STIXMathBlackboard"), ("ℝ", "Times"), ("𝔸", "Times")])
def test_promote_blackboard_space_preserves_outer_text(letter: str, font: str) -> None:
    raw = "(Var ∈ " + letter + "o)"
    chars = _chars([raw])
    chars[7].font = font
    chars[8].size, chars[8].origin_y = 7, 6
    chars[8].bbox = Rect.of([50, -2, 55, 5])
    for c in chars:
        if c.origin_y is None:
            c.origin_y = 8
    block = _row_block([LayoutSpan(kind="text", content=raw, bbox=Rect.of([10, 0, 60, 10]))])
    result = promote_native_math_spans(block, chars)
    left, formula, right = result.lines[0].spans
    name = "A" if letter == "𝔸" else "R"
    assert (left.content, formula.content, right.content) == ("(", rf"Var \in \mathbb{{{name}}}^{{o}}", ")")
    assert formula.bbox == Rect.of([15, -2, 55, 10]) and formula.located
    assert clean_formula_lines(result, chars).lines == result.lines


@pytest.mark.parametrize("raw", ["Ro", "R", "R∈R", "ℝ", "ℝo"])
def test_promote_requires_blackboard_and_math_context(raw: str) -> None:
    chars = _chars([raw])
    block = _row_block([LayoutSpan(kind="text", content=raw, bbox=Rect.of([10, 0, chars[-1].bbox.x1, 10]))])
    assert promote_native_math_spans(block, chars) is block


def test_mixed_line_promotes_text_and_preserves_existing_formula() -> None:
    raw = "(Var ∈ ℝo)"
    chars = _chars(["xi " + raw])
    chars[-2].size = 7
    chars[-2].bbox = Rect.of([chars[-2].bbox.x0, -2, chars[-2].bbox.x1, 5])
    existing = LayoutSpan(kind="inline_formula", content="x_i", bbox=Rect.of([10, 0, 20, 10]))
    text = LayoutSpan(kind="text", content=raw, bbox=Rect.of([25, 0, chars[-1].bbox.center[0] - 0.4, 10]))
    result = promote_native_math_spans(_row_block([existing, text]), chars)
    old, left, promoted, right = result.lines[0].spans
    assert old == existing
    assert (left.content, promoted.content, right.content) == ("(", r"Var \in \mathbb{R}^{o}", ")")
    assert (promoted.bbox.x0, promoted.bbox.y0, promoted.bbox.x1) == (chars[4].bbox.x0, -2, chars[-2].bbox.x1)
    assert promote_native_math_spans(result, chars) is result


def test_overlapping_text_does_not_reuse_glyphs_of_existing_formula() -> None:
    chars = _chars(["ℝo Ro"])
    chars[1].size, chars[1].origin_y = 7, 5
    for c in chars:
        if c.origin_y is None:
            c.origin_y = 8
    existing = LayoutSpan(kind="inline_formula", content=r"\mathbb{R}^o", bbox=Rect.of([10, 0, 20, 10]))
    text = LayoutSpan(kind="text", content="Ro", bbox=Rect.of([10, 0, 35, 10]))
    block = _row_block([existing, text])
    assert promote_native_math_spans(block, chars) is block


def test_blackboard_codomain_reclaims_geometric_exponent() -> None:
    chars = _chars(["X→ℝo×v end"])
    for c in chars[3:6]:
        c.size = 7
        c.bbox = Rect.of([c.bbox.x0, -2, c.bbox.x1, 5])
    block = _row_block(
        [
            LayoutSpan(kind="inline_formula", content="X", bbox=Rect.of([10, 0, 20, 10])),
            LayoutSpan(kind="text", content="R<sup>o×v</sup> end", bbox=Rect.of([20, -2, 60, 10])),
        ]
    )
    formula, text = clean_formula_lines(block, chars).lines[0].spans
    assert formula.content == r"X \to \mathbb{R}^{o\times v}"
    assert (formula.bbox.x1, text.bbox.x0, text.content.strip()) == (40, 40, "end")


@pytest.mark.parametrize(
    ("raw", "size", "origin", "expected"),
    [
        ("ℝo", 8.5, 6.5, r"\mathbb{R}^{o}"),
        ("ℝo", 8.5, 7.0, ""),
        ("ℝo", 9.0, 5.0, ""),
        ("R∈ℕ", 10.0, 8.0, r"R \in \mathbb{N}"),
        ("R↦ℍo", 7.0, 10.0, r"R \mapsto \mathbb{H}_{o}"),
    ],
)
def test_native_space_requires_a_relation_or_raised_exponent(
    raw: str, size: float, origin: float, expected: str
) -> None:
    chars = _chars(["(" + raw + ")"])
    for c in chars:
        c.origin_y = 8
        if c.c == "o":
            c.size, c.origin_y = size, origin
    block = _row_block([LayoutSpan(kind="text", content="(" + raw + ")", bbox=Rect.of([10, 0, 50, 10]))])
    spans = promote_native_math_spans(block, chars).lines[0].spans
    assert [s.content for s in spans if s.kind == "inline_formula"] == ([expected] if expected else [])


def _math_chars(text: str, *, fonts: dict[int, tuple[str, bool]] | None = None, size: float = 10.0) -> list[Char]:
    out = _chars([text], size=size)
    for i, c in enumerate(out):
        c.origin_y = 8.0
        if fonts and i in fonts:
            c.font, c.italic = fonts[i]
        else:
            c.font = "CMMI10" if c.c.isalpha() else "CMR10"
            c.italic = c.c.isalpha()
    return out


def test_sanitize_native_formula_removes_spurious_accents_primes_spacing_and_ops() -> None:
    # 1. 含中置乘点的虚假 \dot{O(k \cdot n \cdot d + n \cdot d^2)} 应剥离外层 \dot
    chars_cdot = _math_chars("O(k·n·d+n·d2)")
    chars_cdot[3].font = chars_cdot[7].font = chars_cdot[11].font = "CMSY10"
    chars_cdot[-2].size = 7.0
    box_cdot = Rect.of([10, 0, chars_cdot[-1].bbox.x1, 10])
    out_cdot = clean_formula_lines(
        _row_block(
            [
                LayoutSpan(
                    kind="inline_formula",
                    content=r"\dot { O ( k \cdot n \cdot d + n \cdot d ^ { 2 } ) }",
                    bbox=box_cdot,
                )
            ]
        ),
        chars_cdot,
    )
    assert out_cdot.lines[0].spans[0].content == r"O ( k \cdot n \cdot d + n \cdot d ^ { 2 } )"

    # 2. 虚假 \stackrel{\cdot}{=} 与 \dot{6} 剥离
    chars_dot_eq = _math_chars("d=64")
    box_dot_eq = Rect.of([10, 0, chars_dot_eq[-1].bbox.x1, 10])
    out_dot_eq = clean_formula_lines(
        _row_block(
            [LayoutSpan(kind="inline_formula", content=r"d \stackrel { \cdot } { = } \dot { 6 } 4", bbox=box_dot_eq)]
        ),
        chars_dot_eq,
    )
    assert out_dot_eq.lines[0].spans[0].content == "d = 6 4"

    # 3. 拆散间距 h \ : = \ : 8 清洗为 h = 8
    chars_eq = _math_chars("h=8")
    box_eq = Rect.of([10, 0, chars_eq[-1].bbox.x1, 10])
    out_eq = clean_formula_lines(
        _row_block([LayoutSpan(kind="inline_formula", content=r"h \ : = \ : 8", bbox=box_eq)]),
        chars_eq,
    )
    assert out_eq.lines[0].spans[0].content == "h = 8"

    # 4. 虚假 \bar{h}, \bar{P}, \mathbf{\bar{\mathbb{R}}}^d 剥离
    chars_bar = _math_chars("x∈Rd")
    chars_bar[1].font = "CMSY10"
    chars_bar[2].font = "MSBM10"
    chars_bar[2].italic = False
    chars_bar[2].bbox = chars_bar[2].bbox.model_copy(update={"y1": 5.0})
    out_bar = clean_formula_lines(
        _row_block(
            [
                LayoutSpan(
                    kind="inline_formula",
                    content=r"x \in \mathbf { \bar { \mathbb { R } } } ^ { d }",
                    bbox=Rect.of([10, 0, chars_bar[-1].bbox.x1, 10]),
                )
            ]
        ),
        chars_bar,
    )
    assert out_bar.lines[0].spans[0].content == r"x \in \mathbb { R } ^ { d }"

    chars_pbar = _math_chars("P=0.1")
    out_pbar = clean_formula_lines(
        _row_block(
            [
                LayoutSpan(
                    kind="inline_formula",
                    content=r"\bar { P } = 0 . 1",
                    bbox=Rect.of([10, 0, chars_pbar[-1].bbox.x1, 10]),
                )
            ]
        ),
        chars_pbar,
    )
    assert out_pbar.lines[0].spans[0].content == "P = 0 . 1"

    # 5. 虚假 ( x^{\prime} + Sublayer(x) ) 剥离 ^{\prime}
    chars_prime = _math_chars("(x+Sublayer(x))")
    out_prime = clean_formula_lines(
        _row_block(
            [
                LayoutSpan(
                    kind="inline_formula",
                    content=r"( x ^ { \prime } + { \mathrm { S u b l a y e r } } ( x ) )",
                    bbox=Rect.of([10, 0, chars_prime[-1].bbox.x1, 10]),
                )
            ]
        ),
        chars_prime,
    )
    assert out_prime.lines[0].spans[0].content == r"( x + { \mathrm { S u b l a y e r } } ( x ) )"

    # 6. 离散函数名 O(l o g_k(n)) 归一为 O(\log_k(n))
    chars_log = _math_chars("O(logk(n))")
    out_log = clean_formula_lines(
        _row_block(
            [
                LayoutSpan(
                    kind="inline_formula",
                    content=r"O ( l o g _ { k } ( n ) )",
                    bbox=Rect.of([10, 0, chars_log[-1].bbox.x1, 10]),
                )
            ]
        ),
        chars_log,
    )
    assert out_log.lines[0].spans[0].content == r"O ( \log _ { k } ( n ) )"


def test_sanitize_native_formula_preserves_legitimate_accents_primes_tilde_hat_overline_and_incomplete_chars() -> None:
    # 1. 原生含真实顶部点重音或上方小点时保留 \dot{x}
    chars_real_dot = _math_chars("˙x")
    chars_real_dot[0].size = 6.0
    chars_real_dot[0].bbox = Rect.of([15, -2, 18, 1])
    out_dot = clean_formula_lines(
        _row_block([LayoutSpan(kind="inline_formula", content=r"\dot{x}", bbox=Rect.of([15, -2, 21, 10]))]),
        chars_real_dot,
    )
    assert out_dot.lines[0].spans[0].content == r"\dot{x}"

    # 2. 原生含横线重音或上横线时保留 \bar{x}
    chars_real_bar = _math_chars("¯x")
    chars_real_bar[0].size = 6.0
    chars_real_bar[0].bbox = Rect.of([15, -2, 19, 0])
    out_bar = clean_formula_lines(
        _row_block([LayoutSpan(kind="inline_formula", content=r"\bar{x}", bbox=Rect.of([15, -2, 21, 10]))]),
        chars_real_bar,
    )
    assert out_bar.lines[0].spans[0].content == r"\bar{x}"

    # 3. \overline, \tilde, \hat 绝不剥离
    chars_plain = _math_chars("x")
    box_x = Rect.of([10, 0, 16, 10])
    for cmd in (r"\overline{x}", r"\tilde{x}", r"\hat{x}"):
        out_keep = clean_formula_lines(
            _row_block([LayoutSpan(kind="inline_formula", content=cmd, bbox=box_x)]), chars_plain
        )
        assert out_keep.lines[0].spans[0].content == cmd

    # 4. 原生含真实撇号或 CMSY 上标时保留 x^{\prime}
    chars_real_prime = _math_chars("x′")
    chars_real_prime[1].font = "CMSY10"
    chars_real_prime[1].size = 7.0
    chars_real_prime[1].origin_y = 5.0
    out_prime = clean_formula_lines(
        _row_block([LayoutSpan(kind="inline_formula", content=r"x^{\prime}", bbox=Rect.of([10, 0, 21, 10]))]),
        chars_real_prime,
    )
    assert out_prime.lines[0].spans[0].content == r"x^{\prime}"

    # 5. 原生含真冒号 f : X \to Y 不误删
    chars_colon = _math_chars("f:X→Y")
    chars_colon[1].font = "Times"
    chars_colon[1].italic = False
    out_colon = clean_formula_lines(
        _row_block([LayoutSpan(kind="inline_formula", content=r"f : X \to Y", bbox=Rect.of([10, 0, 36, 10]))]),
        chars_colon,
    )
    assert out_colon.lines[0].spans[0].content == r"f : X \to Y"

    # 6. 原生字符提取残缺（如仅 1 个 char 对应 3 个公式实体）时保守不剥离 \dot
    out_incomplete = clean_formula_lines(
        _row_block([LayoutSpan(kind="inline_formula", content=r"\dot{F} \geq X^2", bbox=Rect.of([10, 0, 16, 10]))]),
        _math_chars("F"),
    )
    assert out_incomplete.lines[0].spans[0].content == r"\dot{F} \geq X^2"


def test_trailing_citation_brackets_and_left_underscore_identifier() -> None:
    # 1. 右缘正文字体引用 [30] 裁回正文并收紧公式框；与 A[1]、x \in [0, 1] 负例对照
    chars = _chars(["a=0.1 [30]."])
    for i in range(5):
        chars[i].font = "CMMI10" if chars[i].c in "a." else "CMR10"
        chars[i].italic = chars[i].c == "a"
    for c in chars[5:]:
        c.font = "NimbusRomNo9L-Regu"
        c.italic = False
    box_formula = Rect.of([10, 0, chars[-2].bbox.x1 + 0.5, 10])
    box_after = Rect.of([chars[-2].bbox.x1, 0, chars[-1].bbox.x1, 10])
    out = clean_formula_lines(
        _row_block(
            [
                LayoutSpan(kind="inline_formula", content="a = 0 . 1 [ 3 0 ]", bbox=box_formula),
                LayoutSpan(kind="text", content=".", bbox=box_after),
            ]
        ),
        chars,
    )
    formula_span, text_span = out.lines[0].spans
    assert formula_span.content == "a = 0 . 1"
    assert formula_span.bbox.x1 < chars[6].bbox.x0
    assert text_span.content == "[30]."

    # 负例：紧贴索引 A[1] 与集合区间 x \in [0, 1] 不裁剪
    chars_idx = _chars(["A[1]"])
    chars_idx[0].font, chars_idx[0].italic = "CMMI10", True
    out_idx = clean_formula_lines(
        _row_block(
            [LayoutSpan(kind="inline_formula", content="A [ 1 ]", bbox=Rect.of([10, 0, chars_idx[-1].bbox.x1, 10]))]
        ),
        chars_idx,
    )
    assert out_idx.lines[0].spans[0].content == "A [ 1 ]"

    chars_int = _math_chars("x∈[0,1]")
    out_int = clean_formula_lines(
        _row_block(
            [
                LayoutSpan(
                    kind="inline_formula",
                    content=r"x \in [ 0 , 1 ]",
                    bbox=Rect.of([10, 0, chars_int[-1].bbox.x1, 10]),
                )
            ]
        ),
        chars_int,
    )
    assert out_int.lines[0].spans[0].content == r"x \in [ 0 , 1 ]"

    # 2. 左缘下划线标识符劈裂 merge & 非斜体正文负例不合并
    chars_wu = _chars(["first warmup_steps=4000"])
    for i in range(6, len(chars_wu)):
        c = chars_wu[i]
        if c.c == "_":
            c.font, c.italic = "NimbusRomNo9L-Regu", False
        elif c.c.isalpha():
            c.font, c.italic = "CMMI10", True
        else:
            c.font, c.italic = "CMR10", False
    prev_box = Rect.of([10, 0, chars_wu[12].bbox.x1 + 1.0, 10])
    eq_box = Rect.of([chars_wu[12].bbox.x1 - 1.0, 0, chars_wu[-1].bbox.x1, 10])
    out_wu = clean_formula_lines(
        _row_block(
            [
                LayoutSpan(kind="text", content="first warmup_", bbox=prev_box),
                LayoutSpan(kind="inline_formula", content=". s t e p s = 4 0 0 0", bbox=eq_box),
            ]
        ),
        chars_wu,
    )
    assert [(s.kind, s.content) for s in out_wu.lines[0].spans] == [
        ("text", "first "),
        ("inline_formula", r"\mathit{warmup}\_\mathit{steps} = 4 0 0 0"),
    ]
    assert out_wu.lines[0].spans[1].bbox.x0 == chars_wu[6].bbox.x0

    # 负例：普通非斜体正文 foo_ + .bar 不合并
    chars_prose = _chars(["foo_bar=1"])
    out_prose = clean_formula_lines(
        _row_block(
            [
                LayoutSpan(kind="text", content="foo_", bbox=Rect.of([10, 0, 30, 10])),
                LayoutSpan(kind="inline_formula", content=". b a r = 1", bbox=Rect.of([30, 0, 60, 10])),
            ]
        ),
        chars_prose,
    )
    assert [(s.kind, s.content) for s in out_prose.lines[0].spans] == [
        ("text", "foo_"),
        ("inline_formula", ". b a r = 1"),
    ]


def test_recover_omitted_native_math_spans_and_negative_guards() -> None:
    def seq_chars(items: list[tuple[str, str, float, float, float]]) -> list[Char]:
        out: list[Char] = []
        x = 10.0
        for ch, font, size, y0, y1 in items:
            w = 2.2 if ch == " " else 4.5
            out.append(Char(c=ch, bbox=Rect(x0=x, y0=y0, x1=x + w, y1=y1), font=font, size=size, line=0))
            x += w
        return out

    # 1. 正例：脚注中漏抽 q · k = sum_{i=1}^{d_k} q_i k_i，CMEX P 转 \sum，上下限叠排不乱序
    prefix_items = [(ch, "NimbusRomNo9L-Regu", 9.0, 713.9, 721.9) for ch in "Then their dot product,"]
    math_prefix = [
        (" ", "CMMI9", 9.0, 713.8, 721.7),
        ("q", "CMMI9", 9.0, 713.8, 721.7),
        (" ", "CMSY9", 9.0, 713.3, 721.7),
        ("·", "CMSY9", 9.0, 713.3, 721.7),
        (" ", "CMMI9", 9.0, 713.8, 721.7),
        ("k", "CMMI9", 9.0, 713.8, 721.7),
        (" ", "CMR9", 9.0, 713.8, 721.7),
        ("=", "CMR9", 9.0, 713.8, 721.7),
        (" ", "CMEX9", 9.0, 712.9, 725.4),
        ("P", "CMEX9", 9.0, 712.9, 718.7),
    ]
    chars = seq_chars(prefix_items + math_prefix)
    sum_x = chars[-1].bbox.x1
    # 在同一横坐标区间叠加 CMEX9 右侧上限 d_k 与下限 i=1
    chars.extend(
        [
            Char(c="d", bbox=Rect(x0=sum_x, y0=711.6, x1=sum_x + 3.8, y1=716.9), font="CMMI6", size=6.0, line=0),
            Char(c="i", bbox=Rect(x0=sum_x, y0=718.6, x1=sum_x + 2.6, y1=723.9), font="CMMI6", size=6.0, line=1),
            Char(c="=", bbox=Rect(x0=sum_x + 2.6, y0=718.6, x1=sum_x + 8.2, y1=723.9), font="CMR6", size=6.0, line=1),
            Char(c="k", bbox=Rect(x0=sum_x + 3.8, y0=713.7, x1=sum_x + 7.6, y1=718.1), font="CMMI5", size=5.0, line=0),
            Char(c="1", bbox=Rect(x0=sum_x + 8.2, y0=718.6, x1=sum_x + 11.9, y1=723.9), font="CMR6", size=6.0, line=1),
        ]
    )
    tail_chars = (
        [
            (" ", "CMMI9", 9.0, 713.8, 724.5),
            ("q", "CMMI9", 9.0, 713.8, 721.7),
            ("i", "CMMI6", 6.0, 716.8, 722.2),
            ("k", "CMMI9", 9.0, 713.8, 721.7),
            ("i", "CMMI6", 6.0, 716.8, 722.2),
            (",", "NimbusRomNo9L-Regu", 9.0, 713.9, 721.9),
            (" ", "NimbusRomNo9L-Regu", 9.0, 713.9, 721.9),
        ]
        + [(ch, "NimbusRomNo9L-Regu", 9.0, 713.9, 721.9) for ch in "has variance "]
        + [
            ("d", "CMMI9", 9.0, 713.8, 721.7),
            ("k", "CMMI6", 6.0, 716.8, 722.2),
            (".", "NimbusRomNo9L-Regu", 9.0, 713.9, 721.9),
        ]
    )
    x = sum_x + 12.0
    for ch, font, size, y0, y1 in tail_chars:
        w = 2.2 if ch == " " else 4.2
        chars.append(Char(c=ch, bbox=Rect(x0=x, y0=y0, x1=x + w, y1=y1), font=font, size=size, line=1))
        x += w

    box = Rect(x0=chars[0].bbox.x0, y0=711.0, x1=chars[-1].bbox.x1, y1=725.5)
    fn_block = LayoutBlock(
        order=0,
        type=BlockType.FOOTNOTE,
        bbox=box,
        lines=[
            LayoutLine(
                bbox=box,
                spans=[
                    LayoutSpan(
                        kind="text",
                        content="Then their dot product has variance d<sub>k</sub>.",
                        bbox=box,
                    )
                ],
            )
        ],
    )
    recovered = clean_formula_lines(recover_omitted_native_math_spans(fn_block, chars), chars)
    assert [(s.kind, s.content) for s in recovered.lines[0].spans] == [
        ("text", "Then their dot product,"),
        ("inline_formula", r"q \cdot k = \sum_{i=1}^{d_{k}} q_{i} k_{i}"),
        ("text", ", has variance d<sub>k</sub>."),
    ]
    assert recovered.lines[0].spans[1].located is True

    # 2. 负例：正文已包含公式文本时不重复切分
    kept_block = LayoutBlock(
        order=0,
        type=BlockType.FOOTNOTE,
        bbox=box,
        lines=[
            LayoutLine(
                bbox=box,
                spans=[
                    LayoutSpan(
                        kind="text",
                        content="Then their dot product, q · k = P, has variance d<sub>k</sub>.",
                        bbox=box,
                    )
                ],
            )
        ],
    )
    assert recover_omitted_native_math_spans(kept_block, chars) is kept_block

    # 3. 负例：不含算符的短数学字体 d_k 不切分
    short_chars = seq_chars(
        [(ch, "NimbusRomNo9L-Regu", 9.0, 10.0, 19.0) for ch in "variance "]
        + [("d", "CMMI9", 9.0, 10.0, 19.0), ("k", "CMMI6", 6.0, 13.0, 19.5)]
        + [(ch, "NimbusRomNo9L-Regu", 9.0, 10.0, 19.0) for ch in " has value"]
    )
    short_box = Rect(x0=short_chars[0].bbox.x0, y0=10.0, x1=short_chars[-1].bbox.x1, y1=20.0)
    short_block = LayoutBlock(
        order=0,
        type=BlockType.FOOTNOTE,
        bbox=short_box,
        lines=[
            LayoutLine(
                bbox=short_box,
                spans=[LayoutSpan(kind="text", content="variance has value", bbox=short_box)],
            )
        ],
    )
    assert recover_omitted_native_math_spans(short_block, short_chars) is short_block

    # 4. 负例：非 CMEX 字体的 P=1 保持字母 P，不转为 \sum
    p_chars = seq_chars(
        [(ch, "NimbusRomNo9L-Regu", 9.0, 10.0, 19.0) for ch in "compute "]
        + [("P", "CMMI9", 9.0, 10.0, 19.0), ("=", "CMR9", 9.0, 10.0, 19.0), ("1", "CMR9", 9.0, 10.0, 19.0)]
        + [(ch, "NimbusRomNo9L-Regu", 9.0, 10.0, 19.0) for ch in " for input"]
    )
    p_box = Rect(x0=p_chars[0].bbox.x0, y0=10.0, x1=p_chars[-1].bbox.x1, y1=20.0)
    p_block = LayoutBlock(
        order=0,
        type=BlockType.TEXT,
        bbox=p_box,
        lines=[LayoutLine(bbox=p_box, spans=[LayoutSpan(kind="text", content="compute for input", bbox=p_box)])],
    )
    p_out = recover_omitted_native_math_spans(p_block, p_chars)
    assert [(s.kind, s.content) for s in p_out.lines[0].spans] == [
        ("text", "compute"),
        ("inline_formula", "P = 1"),
        ("text", "for input"),
    ]


@pytest.mark.parametrize(
    ("native", "parsed", "expected"),
    [
        ("For this case, Xβ=2", "For this case, X 2", "X_{β} = 2"),
        ("or Xeβ=2, the result follows", "or the result follows", "X_{β}^{e} = 2"),
        ("We use pβ=qβ⊗qβ here.", "We use p q q here.", r"p_{β} = q_{β} \otimes q_{β}"),
    ],
)
def test_restore_partially_omitted_scripted_equation(native: str, parsed: str, expected: str) -> None:
    chars = [
        char.model_copy(update={"font": "MTMI", "size": 7.5, "origin_y": 10.4,
                                "bbox": Rect.of((char.bbox.x0, 4, char.bbox.x1, 11))})
        if char.c == "β"
        else char.model_copy(update={"size": 7.5, "origin_y": 6.0, "bbox": Rect.of((char.bbox.x0, 0, char.bbox.x1, 7))})
        if char.c == "e" and i > 0 and native[i - 1] == "X"
        else char.model_copy(update={"origin_y": 9})
        for i, char in enumerate(_chars([native]))
    ]  # fmt: skip
    box = Rect.of((10, 0, chars[-1].bbox.x1, 11))
    block = LayoutBlock(
        order=0, type=BlockType.FOOTNOTE, bbox=box,
        lines=[LayoutLine(bbox=box, spans=[LayoutSpan(kind="text", content=parsed, bbox=box)])],
    )  # fmt: skip
    spans = recover_omitted_native_math_spans(block, chars).lines[0].spans
    assert [span.content for span in spans if span.kind == "inline_formula"] == [expected]
    assert all(span.located for span in spans)

    block.lines[0].spans[0].content += " Different prose."
    assert recover_omitted_native_math_spans(block, chars) is block


@pytest.mark.parametrize(
    ("symbol", "font", "arguments", "parsed", "expected"),
    [
        ("F", "CMSY10", "(t)", "<sub>k</sub>(t)", r"\mathcal{F}_{k} ( t )"),
        ("ℱ", "Times", "(t)", "<sub>k</sub>(t)", r"\mathcal{F}_{k} ( t )"),
        ("F", "CMSY10", "", "", r"\mathcal{F}_{k}"),
        ("f", "CambriaMath", "(t)", "<sub>k</sub>(t)", "f_{k} ( t )"),
    ],
)
def test_restore_math_letter_with_dropped_base_and_native_subscript(
    symbol: str, font: str, arguments: str, parsed: str, expected: str
) -> None:
    prefix = "The variance "
    row = _chars([prefix + symbol + "k" + arguments + " changes."])
    for ch in row:
        ch.origin_y = 9
    base, script = row[len(prefix) : len(prefix) + 2]
    base.font = font
    script.size, script.origin_y = 7.5, 10.5
    script.bbox = Rect.of((script.bbox.x0, 4, script.bbox.x1, 11))
    box = Rect.of((10, 0, row[-1].bbox.x1, 11))
    block = _row_block([LayoutSpan(kind="text", content=f"{prefix}{parsed} changes.", bbox=box)])
    block.type = BlockType.FOOTNOTE
    before, formula, after = recover_omitted_native_math_spans(block, row).lines[0].spans
    assert (before.content, formula.kind, formula.content, after.content) == (
        "The variance", "inline_formula", expected, "changes.",
    )  # fmt: skip
    assert formula.bbox == Rect.of((base.bbox.x0, 0, row[len(prefix) + 1 + len(arguments)].bbox.x1, 11))

    script.size, script.origin_y = 10, 9
    assert recover_omitted_native_math_spans(block, row) is block


def test_restore_native_membership_interval_with_decimal_and_preserve_following_citation() -> None:
    prefix, group, suffix = "The measured range ", "λ∈[1, 2.5]", " is sufficient [16]."
    row = _chars([prefix + group + suffix])
    row[len(prefix) + 1].font = "MTSYN"
    box = Rect.of((10, 0, row[-1].bbox.x1, 10))
    block = _row_block([LayoutSpan(kind="text", content=f"{prefix}λ 1, 2.5{suffix}", bbox=box)])
    before, formula, after = recover_omitted_native_math_spans(block, row).lines[0].spans
    assert before.content == prefix.rstrip()
    assert formula.kind == "inline_formula" and formula.content == r"λ \in [1, 2.5]"
    assert formula.bbox.x1 == row[len(prefix + group) - 1].bbox.x1
    assert after.content == suffix.lstrip()


def test_restore_stacked_accents_at_end_of_short_caption_line() -> None:
    row = _chars(["other v"])
    base = row[-1]
    base.italic = True
    x0, x1 = base.bbox.x0 + 1, base.bbox.x1 - 1
    row.extend(
        [
            Char(c="˙", font="MTSYN", size=10, line=0, bbox=Rect.of((x0, -2, x1, 5))),
            Char(c="¯", font="MTSYN", size=10, line=0, bbox=Rect.of((x0, 0, x1, 7))),
        ]
    )
    box = Rect.of((10, -2, base.bbox.x1, 10))
    block = _row_block([LayoutSpan(kind="text", content="other ˙v", bbox=box)])
    block.type = BlockType.CAPTION
    before, formula = recover_omitted_native_math_spans(block, row).lines[0].spans
    assert before.content == "other"
    assert formula.content == r"\dot{\bar{v}}" and formula.bbox.y0 == -2

    block.lines[0].spans[0].content = "these ˙v"
    assert recover_omitted_native_math_spans(block, row) is block


def test_restore_math_accents_requires_original_overlap() -> None:
    chars = _chars(["Observed v steady."])
    i = next(i for i, char in enumerate(chars) if char.c == "v" and i > 6)
    base = chars[i].model_copy(update={"italic": True})
    chars[i] = base
    mark = Char(c="˙", font="MTSYN", size=10, line=0,
                bbox=Rect.of((base.bbox.x0 + 1, 0, base.bbox.x1 - 1, 3)))  # fmt: skip
    chars.insert(i + 1, mark)
    box = Rect.of((10, 0, chars[-1].bbox.x1, 10))
    block = LayoutBlock(
        order=0, type=BlockType.TEXT, bbox=box,
        lines=[LayoutLine(bbox=box, spans=[LayoutSpan(kind="text", content="Observed v steady.", bbox=box)])],
    )  # fmt: skip
    spans = recover_omitted_native_math_spans(block, chars).lines[0].spans
    assert [(span.kind, span.content) for span in spans] == [
        ("text", "Observed"), ("inline_formula", r"\dot{v}"), ("text", "steady.")
    ]  # fmt: skip
    chars[i + 1] = mark.model_copy(update={"bbox": Rect.of((base.bbox.x1 + 1, 0, base.bbox.x1 + 4, 3))})
    assert recover_omitted_native_math_spans(block, chars) is block


@pytest.mark.parametrize("with_equalities", [False, True])
def test_fuse_recovers_caption_accents_and_missing_equalities(with_equalities: bool) -> None:
    prefix = "Fig. 4 Response at fixed "
    suffix = ". Compare z=7 mm and z=3 mm; see Fig. 5."
    native = prefix + "v" + (suffix if with_equalities else "")
    parsed = prefix + "˙v" + (suffix.replace("=", " ") if with_equalities else "")
    row = _chars([native])
    base = row[len(prefix)]
    base.italic = True
    for i, char in enumerate(row):
        if char.c == "=":
            char.font = "MTSYN"
            row[i - 1].italic = True
    dot = Char(c="˙", font="MTSYN", size=10, line=0,
               bbox=Rect.of((base.bbox.x0 + 1, -2, base.bbox.x1 - 1, 4)))  # fmt: skip
    bar = dot.model_copy(update={"c": "¯", "bbox": Rect.of((dot.bbox.x0, 0, dot.bbox.x1, 6))})
    row.extend([dot, bar])
    box = Rect.of((10, -2, row[len(native) - 1].bbox.x1, 10))
    block = _row_block([LayoutSpan(kind="text", content=parsed, bbox=box)])
    block.type = BlockType.CAPTION
    if with_equalities:
        # 同一图注内已有精确裁框时，补公式后的清理仍应保留该裁框。
        original = LayoutSpan(kind="inline_formula", content="a", bbox=Rect.of((10, 20, 15, 30)))
        block.lines.append(LayoutLine(bbox=original.bbox, spans=[original]))
        block.bbox = Rect.of((box.x0, box.y0, box.x1, 30))
        row.append(Char(c="a", font="CMMI10", size=10, line=1, italic=True, bbox=original.bbox))
    else:
        original = None
    layout = LayoutResult(parser="synthetic", pages=[LayoutPage(index=0, width=600, height=200, blocks=[block])])
    doc, _ = fuse("synthetic", layout, [CharPage(index=0, width=600, height=200, chars=row)], used_cloud=False)

    (caption,) = segment(doc)
    expected = [r"\dot{\bar{v}}"]
    if with_equalities:
        expected += ["z = 7", "z = 3", "a"]
    assert list(caption.formulas.values()) == expected
    assert caption.source.startswith(prefix + "<m1/>")
    assert caption.formula_refs["m1"].bbox.y0 == dot.bbox.y0
    if original is not None:
        assert "Compare <m2/> mm and <m3/> mm; see Fig. 5." in caption.source
        assert caption.formula_refs["m4"].bbox == original.bbox


@pytest.mark.parametrize(
    ("native", "parsed"),
    [
        ("Fig. 7 Yield of H2O at pH=7.", "Fig. 7 Yield of H<sub>2</sub>O at pH=7."),
        ("Fig. 7 Output uses z=7 mm.", "Fig. 7 Output uses z=7 mm."),
        ("Fig. 7 Output uses z=7 mm.", "Fig. 7 Other data uses z 7 mm."),
        ("Fig. 7 Output uses z=7 3 mm.", "Fig. 7 Output uses z 7 3 mm."),
    ],
)
def test_caption_math_preserves_prose_and_complete_notation(native: str, parsed: str) -> None:
    row = _chars([native])
    equals = native.index("=")
    row[equals].font = "MTSYN"
    row[equals - 1].italic = True
    box = Rect.of((10, 0, row[-1].bbox.x1, 10))
    block = _row_block([LayoutSpan(kind="text", content=parsed, bbox=box)])
    block.type = BlockType.CAPTION
    assert recover_omitted_native_math_spans(block, row) is block


def test_fuse_keeps_recoverable_caption_equality_as_text() -> None:
    native = "Fig. 7 Output uses z = 7 mm."
    row = _chars([native])
    row[native.index("z")].italic = True
    row[native.index("=")].font = "MTSYN"
    box = Rect.of((10, 0, row[-1].bbox.x1, 10))
    block = _row_block([LayoutSpan(kind="text", content=native.replace(" = ", " "), bbox=box)])
    block.type = BlockType.CAPTION
    layout = LayoutResult(parser="synthetic", pages=[LayoutPage(index=0, width=300, height=150, blocks=[block])])
    doc, _ = fuse("synthetic", layout, [CharPage(index=0, width=300, height=150, chars=row)], used_cloud=False)

    (caption,) = segment(doc)
    assert caption.source == "Fig. 7 Output uses <i>z</i> = 7 mm."
    assert not caption.formulas


def test_restore_only_native_dropped_subscripts() -> None:
    chars = [
        c.model_copy(update={"origin_y": 11, "size": 7}) if c.c == "2" else c.model_copy(update={"origin_y": 9})
        for c in _chars(["Use ZnO2-type cells."])
    ]
    assert restore_dropped_subscripts("Use ZnO -type cells.", chars) == "Use ZnO<sub>2</sub>-type cells."
    assert restore_dropped_subscripts("Use ZnO<sub>2</sub>-type cells.", chars) == "Use ZnO<sub>2</sub>-type cells."
    assert restore_dropped_subscripts("Use TiO -type cells.", chars) == "Use TiO -type cells."
    chars[7] = chars[7].model_copy(update={"origin_y": 9})
    assert restore_dropped_subscripts("Use ZnO -type cells.", chars) == "Use ZnO -type cells."


def test_clean_formula_lines_preserves_overhanging_sqrt_radical() -> None:
    def roman(ch: str, w: float, pos_x: float) -> Char:
        return Char(
            c=ch,
            bbox=Rect(x0=pos_x, y0=321.5, x1=pos_x + w, y1=330.4),
            font="NimbusRomNo9L-Regu",
            size=10.0,
            line=0,
        )

    chars: list[Char] = []
    x = 10.0
    for ch in "divide by":
        w = 2.5 if ch == " " else 4.5
        chars.append(roman(ch, w, x))
        x += w
    chars.append(Char(c=" ", bbox=Rect(x0=x, y0=313.0, x1=x + 2.5, y1=330.2), font="CMSY10", size=10.0, line=0))
    x += 2.5
    sqrt_char = Char(c="√", bbox=Rect(x0=x, y0=313.0, x1=x + 8.3, y1=322.4), font="CMSY10", size=10.0, line=0)
    chars.append(sqrt_char)
    x += 8.3
    d_char = Char(c="d", bbox=Rect(x0=x, y0=321.3, x1=x + 5.2, y1=330.2), font="CMMI10", size=10.0, line=0)
    chars.append(d_char)
    x += 5.2
    k_char = Char(c="k", bbox=Rect(x0=x, y0=324.9, x1=x + 4.2, y1=331.1), font="CMMI7", size=7.0, line=0)
    chars.append(k_char)
    x += 4.5
    chars.append(roman(",", 2.5, x))
    x += 2.5
    for ch in " and apply":
        w = 2.5 if ch == " " else 4.5
        chars.append(roman(ch, w, x))
        x += w

    line_box = Rect(x0=10.0, y0=319.0, x1=x, y1=331.0)
    block = LayoutBlock(
        order=0,
        type=BlockType.TEXT,
        bbox=line_box,
        lines=[
            LayoutLine(
                bbox=line_box,
                spans=[
                    LayoutSpan(
                        kind="text",
                        content="divide by",
                        bbox=Rect(x0=10.0, y0=320.0, x1=sqrt_char.bbox.x0, y1=331.0),
                    ),
                    LayoutSpan(
                        kind="inline_formula",
                        content=r"\sqrt { d _ { k } } ,",
                        bbox=Rect(x0=sqrt_char.bbox.x0, y0=319.0, x1=k_char.bbox.x1 + 1.0, y1=331.0),
                    ),
                    LayoutSpan(
                        kind="text",
                        content=", and apply",
                        bbox=Rect(x0=k_char.bbox.x1 + 1.0, y0=320.0, x1=x, y1=331.0),
                    ),
                ],
            )
        ],
    )
    cleaned = clean_formula_lines(block, chars)
    formula_spans = [s for s in cleaned.lines[0].spans if s.kind == "inline_formula"]
    assert len(formula_spans) == 1
    f = formula_spans[0]
    assert f.content == r"\sqrt { d _ { k } }"
    assert f.located is True
    assert f.bbox.x0 <= sqrt_char.bbox.x0 + 0.1
    assert f.bbox.height <= 14.0
