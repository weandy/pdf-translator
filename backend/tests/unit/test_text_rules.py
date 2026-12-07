import json
from pathlib import Path

import pytest

from pdftr.domain.chars import Char
from pdftr.domain.geometry import Rect
from pdftr.domain.ir import BlockType, PageKind, Segment
from pdftr.domain.llm import ChatResult
from pdftr.domain.text import is_bad_char, normalize_term_key
from pdftr.extraction.chars import _font_is_bold, _font_is_italic
from pdftr.extraction.classify import classify
from pdftr.fusion.align import align
from pdftr.fusion.style import block_style, is_serif
from pdftr.fusion.text_fix import choose, recover_dropped_chars, strip_fake_scripts, text_of


def _ch(
    c: str, x: float, y: float = 100, line: int = 0, font: str = "Times-Roman", size: float = 10, bold=False
) -> Char:
    return Char(c=c, bbox=Rect.of([x, y, x + 5, y + 10]), font=font, size=size, bold=bold, line=line)


def test_align_prefers_smallest_box_and_reports_orphans():
    outer, inner = Rect.of([0, 0, 200, 200]), Rect.of([10, 90, 60, 120])
    chars = [_ch("a", 20), _ch("b", 150), _ch("z", 500)]
    per, orphans = align(chars, [outer, inner])
    assert [c.c for c in per[0]] == ["b"]
    assert [c.c for c in per[1]] == ["a"]
    assert [c.c for c in orphans] == ["z"]


def test_text_of_orders_and_spaces():
    chars = [_ch("b", 6), _ch("a", 0), _ch("c", 30), _ch("ﬁ", 0, y=120, line=1)]
    assert text_of(chars) == "ab c fi"


def test_choose_only_fixes_broken_text():
    # 正常文字一律保留解析器结果，即使 PDF 文字不同
    assert choose("L weight decay", "L2 weight decay") == ("L weight decay", False)
    assert choose("BERT<sub>BASE</sub>", "BERTBASE") == ("BERT<sub>BASE</sub>", False)
    # 含控制字符的才改用 PDF 文字
    assert choose("dominated by the \x0f in", "dominated by the ε in") == ("dominated by the ε in", True)
    # PDF 文字差异太大时仍保留
    assert choose("dominated by the \x0f in", "totally different text here") == ("dominated by the \x0f in", False)
    # 解析器没给文字时用 PDF 文字
    assert choose("", "hello") == ("hello", True)


def test_strip_fake_scripts_preserves_footnotes_and_mathematical_scripts():
    text = "de<sub>m</sub>and<sup>;</sup> H<sub>2</sub>O n<sup>norm</sup> Oak<sup>∗</sup><sup>[40]</sup><sup>1</sup>"
    expected = "demand; H<sub>2</sub>O n<sup>norm</sup> Oak<sup>∗</sup><sup>[40]</sup><sup>1</sup>"
    assert strip_fake_scripts(text, []) == expected
    assert strip_fake_scripts("com<sup>pu</sup>ter", [_ch(c, i * 5) for i, c in enumerate("computer")]) == "computer"
    assert strip_fake_scripts("x<sub>i</sub>y", []) == "x<sub>i</sub>y"
    plain = [_ch(c, i * 5) for i, c in enumerate("A normal word")]
    assert strip_fake_scripts("A <sub>normal</sub> word", plain) == "A normal word"
    # 原生页同字号同基线：词首、词尾、短词、字母加逗号假标均应剥除，多行容差不把行距误判为上下标。
    multiline = [
        *[_ch(c, i * 5, y=100, line=0).model_copy(update={"origin_y": 108.0}) for i, c in enumerate("by study,")],
        *[_ch(c, i * 5, y=114, line=1).model_copy(update={"origin_y": 122.0}) for i, c in enumerate("proposed when")],
    ]
    assert strip_fake_scripts(
        "b<sub>y</sub> stud<sub>y,</sub> <sub>p</sub>ro<sub>p</sub>osed w<sup>h</sup>en", multiline
    ) == ("by study, proposed when")
    # 真正的缩字英文上标（含小字数量不少于基字符的短 span）由字号几何保护，而非词名硬编码。
    real_sup = [
        _ch("x", 0, size=10).model_copy(update={"origin_y": 108.0}),
        *[_ch(c, (i + 1) * 5, size=7.5).model_copy(update={"origin_y": 104.0}) for i, c in enumerate("norm")],
    ]
    assert strip_fake_scripts("x<sup>norm</sup>", real_sup) == "x<sup>norm</sup>"
    short_sub = [
        _ch("x", 0, size=10).model_copy(update={"origin_y": 108.0}),
        _ch("i", 5, size=8.0).model_copy(update={"origin_y": 108.0}),
    ]
    assert strip_fake_scripts("x<sub>i</sub>", short_sub) == "x<sub>i</sub>"


def test_script_geometry_in_a_mixed_line_distinguishes_the_payloads():
    chars = [_ch(c, i * 5).model_copy(update={"origin_y": 110.0}) for i, c in enumerate("faster alpha")]
    assert strip_fake_scripts("fa<sup>s</sup>ter al<sub>p</sub>ha", chars) == "faster alpha"
    chars[9].origin_y = 112
    assert strip_fake_scripts("fa<sup>s</sup>ter al<sub>p</sub>ha", chars) == "faster al<sub>p</sub>ha"
    chars[9].origin_y = None
    chars[9].size = 8.8
    assert strip_fake_scripts("fa<sup>s</sup>ter al<sub>p</sub>ha", chars) == "faster al<sub>p</sub>ha"


@pytest.mark.parametrize("sep", [",", "-", "–", "—"])
def test_recovers_citation_gap_from_pdf_with_rich_text(sep: str) -> None:
    pdf = f"See prior work [29{sep}30]."
    assert recover_dropped_chars("See prior work [29 30].", pdf) == pdf
    assert recover_dropped_chars("See prior work <i>[29 30]</i>.", pdf) == f"See prior work <i>[29{sep}30]</i>."
    assert recover_dropped_chars("See [2,3 4].", f"See [2,3{sep}4].") == f"See [2,3{sep}4]."


@pytest.mark.parametrize(
    ("parser", "pdf"),
    [
        ("See A[2 3].", "See A[2,3]."),
        ("See [2930].", "See [29,30]."),
        ("See [29 30] and [2930].", "See [29,30] and [29,30]."),
        ("A matrix [2 3].", "A matrix [2,3]."),
        ("Range [2 3].", "Range [2,3]."),
        ("Take x in [2 3].", "Take x in [2,3]."),
        ("Use [[2 3]].", "Use [[2,3]]."),
        ("The sample.", "The sam,ple."),
        ("Two cases.", "Two ca-ses."),
        ("See [29 30].", ""),
    ],
)
def test_citation_gap_requires_aligned_space_and_citation_context(parser: str, pdf: str) -> None:
    assert recover_dropped_chars(parser, pdf) == parser


def test_recovers_only_letter_omissions_inside_existing_words():
    assert recover_dropped_chars("We compare colr value.", "We compare color values.") == "We compare color values."
    assert recover_dropped_chars("The h brid roblem raph.", "The hybrid problem graph.") == "The hybrid problem graph."
    for bad_pdf in (
        "We compare cold value.",
        "We compare colr value. rate",
        "We compare colr ∑value.",
        "New We compare colr value.",
    ):
        assert recover_dropped_chars("We compare colr value.", bad_pdf) == "We compare colr value."
    assert recover_dropped_chars("H<sub>2</sub>O colr", "H2O color") == "H<sub>2</sub>O colr"
    assert recover_dropped_chars("A colr", "A color\U000f0000") == "A colr"


@pytest.mark.parametrize(
    ("parser", "native", "expected"),
    [
        ("<b>Wi nd - U S</b> Resu lts", "Wind-US Results", "<b>Wind-US</b> Results"),
        (
            "<b>Re sults</b> withthe <i>sa mple</i> 2<sup>nd</sup> H<sub>2</sub>O",
            "Results with the sample 2nd H2O",
            "<b>Results</b> with the <i>sample</i> 2<sup>nd</sup> H<sub>2</sub>O",
        ),
        (
            "The <b>thrust</b><i>levels</i> match.",
            "The thrust levels match.",
            "The <b>thrust</b> <i>levels</i> match.",
        ),
        ("Use alpha - beta and X 1=5.", "Use alpha-beta and X1=5.", "Use alpha - beta and X 1=5."),
        ("Keep speedMax THRUST_COEF.", "Keep speed Max THRUST_ COEF.", "Keep speedMax THRUST_COEF."),
        ("Keep x<sub>data set</sub> fixed.", "Keep xdataset fixed.", "Keep x<sub>data set</sub> fixed."),
        ("Keep pre- existing.", "Keep pre-existing.", "Keep pre- existing."),
        ("Keep gu idance.", "Keep guiding.", "Keep gu idance."),
        (
            "Ordinary text must keep all of its word boundaries.",
            "Ordinarytextmustkeepallofitswordboundaries.",
            "Ordinary text must keep all of its word boundaries.",
        ),
    ],
)
def test_same_visible_row_space_recovery_keeps_styles_and_word_characters(
    parser: str, native: str, expected: str
) -> None:
    glyphs = [_ch(ch, i * 5) for i, ch in enumerate(native)]
    assert recover_dropped_chars(parser, native, span_chars=glyphs) == expected


@pytest.mark.parametrize(
    ("parser", "native", "gap"),
    [
        (
            "Regardless ofwhether a plane stress state is considered or not,",
            "Regardless of whether a plane stress state is considered or not,",
            1.45,
        ),
        (
            "order to analyse the characteristics ofthe present model and to",
            "order to analyse the characteristics of the present model and to",
            1.40,
        ),
        (
            "dissipation until failure that lead to the change ofcritical force",
            "dissipation until failure that lead to the change of critical force",
            1.47,
        ),
    ],
)
def test_springer_tight_word_gaps(parser: str, native: str, gap: float) -> None:
    # P10、P11、P15 的 Times-Roman 行没有空格字形，词内间隙在 0.01 pt 以内。
    x = 0.0
    chars = []
    for c in native:
        if c == " ":
            x += gap
        else:
            chars.append(_ch(c, x, size=9.9626))
            x += 5
    assert text_of(chars) == native.replace(" ", "")
    assert recover_dropped_chars(parser, text_of(chars), span_chars=chars) == native


@pytest.mark.parametrize(
    ("parser", "foreign", "line", "other_line", "edge", "other_x", "other_y"),
    [
        ("be computed", "i", 140, 138, (0.0, 5.08, 9.59), 2.74, (97.33, 102.32)),
        (
            "learnable parameter",
            "N",
            82,
            78,
            (0.0, 2.83, 7.34, 11.85, 15.23, 20.31, 24.83, 29.91, 32.73, 37.25),
            27.24,
            (97.34, 102.32),
        ),
    ],
)
@pytest.mark.parametrize("same_pdf_line", [False, True])
def test_acl_overlapping_math_glyph_stays_out_of_prose(
    parser: str,
    foreign: str,
    line: int,
    other_line: int,
    edge: tuple[float, ...],
    other_x: float,
    other_y: tuple[float, float],
    same_pdf_line: bool,
) -> None:
    # 用 ACL 正文与上方数学变量实测的相对 x 坐标重建字号、行号及重叠字位。
    word, rest = parser.split(" ", 1)
    font = "NimbusRomNo9L-Regu"
    chars = [
        Char(c=c, bbox=Rect.of([x0, 100, x1, 112]), font=font, size=10.06, line=line)
        for c, x0, x1 in zip(word, edge[:-1], edge[1:], strict=True)
    ]
    chars.extend(_ch(c, edge[-1] + i * 5, line=line, font=font, size=10.06) for i, c in enumerate(" " + rest))
    chars.append(
        Char(
            c=foreign,
            bbox=Rect.of([other_x, other_y[0], other_x + 4, other_y[1]]),
            font="CMMI5",
            size=4.98,
            italic=True,
            line=line if same_pdf_line else other_line,
        )
    )
    assert recover_dropped_chars(parser, text_of(chars), span_chars=chars) == parser


@pytest.mark.parametrize(
    ("parser", "glyph_text", "alternate", "expected"),
    [
        ("radicals from N-methy", "radicals from N-methyl", "N", "radicals from N-methyl"),
        ("prediction RMSE of fina", "prediction RMSE of ﬁnal", "ﬁ", "prediction RMSE of final"),
        ("a novel artificia", "a novel artiﬁcial", "ﬁ", "a novel artificial"),
    ],
)
def test_letter_recovery_keeps_compounds_and_ligatures(parser, glyph_text, alternate, expected) -> None:
    # 其他位置的斜体 N 和连字有自己的字体，末尾待补字与邻字仍属于同一个字形段。
    chars = [_ch(c, i * 5, font="Subset" if c == alternate else "Body") for i, c in enumerate(glyph_text)]
    assert recover_dropped_chars(parser, text_of(chars), span_chars=chars) == expected


@pytest.mark.parametrize(
    ("parser", "native", "expected"),
    [
        ("3 0 i n d i am eter", "3.0 in diameter", "3.0 in diameter"),
        ("G RC g rid N P R=2 5", "GRC grid, NPR=2.5.", "GRC grid, NPR=2.5."),
        ("N PR≥2 5", "NPR≥2.5", "NPR≥2.5"),
        ("N PR<=2 5", "NPR<=2.5", "NPR<=2.5"),
        ("NPR≥25", "NPR≥2.5", "NPR≥25"),
        ("Comparison with PAW 20 1 2 Results", "Comparison with PAW 2012 Results", "Comparison with PAW 2012 Results"),
        (
            "Compared with PAW 20 1 2 results (7 1 ,466 -ce l l grid )",
            "Compared with PAW 2012 results (71,466-cell grid)",
            "Compared with PAW 2012 results (71,466-cell grid)",
        ),
        (
            "The error bands represent 1.96 standard",
            "The error bands represent \u200d±1.96×\u200d standard",
            "The error bands represent ±1.96× standard",
        ),
        ("Use 1.96 standard error.", "Use \u200b±1.96×\u200c standard error.\ufeff", "Use ±1.96× standard error."),
        ("Use 7 1466 cells.", "Use 71,466 cells.", "Use 71,466 cells."),
        ("Use 3 0 and alpha - beta.", "Use 3.0 and alpha-beta.", "Use 3.0 and alpha - beta."),
        ("The independent digits are 3 0.", "The independent digits are 3 0.", "The independent digits are 3 0."),
        ("Keep 30 cells.", "Keep 3.0 cells.", "Keep 30 cells."),
        ("Keep 3 5 cells.", "Keep 3.0 cells.", "Keep 3 5 cells."),
        ("Use array [2 500].", "Use array [2,500].", "Use array [2 500]."),
        ("Use H<sub>2</sub>O 3 0.", "Use H2O 3.0.", "Use H<sub>2</sub>O 3 0."),
        ("The proposed rate is 1.96.", "The proposed rate is ∑1.96.", "The proposed rate is 1.96."),
    ],
)
def test_numeric_fragments_and_signs_require_original_row_evidence(parser: str, native: str, expected: str) -> None:
    glyphs = [_ch(ch, i * 5) for i, ch in enumerate(native)]
    assert recover_dropped_chars(parser, native, span_chars=glyphs) == expected


def test_numeric_fragments_do_not_borrow_punctuation_or_digits_from_another_row() -> None:
    glyphs = [_ch("3", 0), _ch(".", 5), _ch("0", 10, y=120, line=1)]
    assert recover_dropped_chars("3 0", text_of(glyphs), span_chars=glyphs) == "3 0"
    assert recover_dropped_chars("3 0", "3.0") == "3 0"


def test_same_visible_row_uses_glyph_spacing_across_pdf_line_ids() -> None:
    glyphs = [_ch(c, i * 5, line=int(i >= 2)) for i, c in enumerate("junior")]
    assert text_of(glyphs) == "ju nior"
    assert recover_dropped_chars("ju nior", text_of(glyphs), span_chars=glyphs) == "junior"

    separate = [
        g.model_copy(update={"bbox": Rect.of([g.bbox.x0, 120, g.bbox.x1, 130])}) if g.line else g for g in glyphs
    ]
    assert recover_dropped_chars("ju nior", "junior", span_chars=separate) == "ju nior"


@pytest.mark.parametrize(
    ("parser", "native", "expected"),
    [
        ("When (v 2) or (v 3).", "When (v = 2) or (v=3).", "When (v = 2) or (v=3)."),
        ("We obtain u = 144.", "We obtain u = √ 144.", "We obtain u = √ 144."),
        ("We obtain u 144.", "We obtain u=√144.", "We obtain u=√144."),
        ("For <i>u 9</i>.", "For u = 9.", "For <i>u = 9</i>."),
        ("Use code 144.", "Use code = 144.", "Use code 144."),
        ("Read the data.", "Read √ the data.", "Read the data."),
        ("We obtain u = 14.", "We obtain u = √ 144.", "We obtain u = 14."),
    ],
)
def test_math_symbol_recovery_requires_native_operands(parser: str, native: str, expected: str) -> None:
    assert recover_dropped_chars(parser, native) == expected


def test_bad_glyph_repair_can_keep_a_unique_unmapped_symbol_for_cropping():
    pua = "\U00100001"
    assert is_bad_char(pua) and is_bad_char("\U000f0001") and not is_bad_char("φ")
    assert choose(f"Values {pua} remain �valid.", f"Values {pua} remain invalid.") == (
        f"Values {pua} remain invalid.",
        True,
    )
    assert choose("��", "ab") == ("ab", True)
    assert choose("��", "abc") == ("��", False)
    assert choose("alpha\x1cbeta", "alphabeta") == ("alphabeta", True)
    assert choose("H<sub>2</sub>O remains �valid.", "H2O remains invalid.") == ("H<sub>2</sub>O remains invalid.", True)
    assert choose("H<sub>2</sub>O remains �valid.", "H3O remains invalid.") == ("H<sub>2</sub>O remains �valid.", False)


def test_block_style():
    chars = [_ch("a", 0, size=10, bold=True), _ch("b", 6, size=10, bold=True), _ch("c", 12, size=12)]
    style = block_style(chars)
    assert style.font_size == 10 and not style.bold and style.serif  # 混合字重不再按多数票整块加粗
    assert block_style(chars, title=True).font_size == 12  # small-caps 标题取首字母等较大字形
    assert block_style([c.model_copy(update={"bold": True}) for c in chars]).bold
    assert not is_serif("Helvetica-Bold")
    assert block_style([]).font_size == 10.0


def test_title_size_ignores_anomalous_outlier_but_keeps_small_caps_lead():
    normal = [_ch(chr(97 + i), i * 6, size=8) for i in range(14)]
    lead = _ch("I", 0, size=10)
    outlier = _ch("*", 6, size=20)
    assert block_style([lead, *normal], title=True).font_size == 10
    assert block_style([lead, *normal, outlier], title=True).font_size == 10


def test_block_style_only_marks_fully_italic_blocks():
    chars = [_ch("a", 0), _ch("b", 6)]
    italic = [c.model_copy(update={"italic": True}) for c in chars]
    mixed = [italic[0], chars[1]]
    assert block_style(italic).italic
    assert not block_style(mixed).italic


def test_medium_font_name_is_not_bold():
    assert not _font_is_bold("NotoSansSC-Medium")
    assert _font_is_bold("NotoSansSC-Bold")
    assert _font_is_bold("noto-sans-sc-bold")
    assert _font_is_bold("NimbusRoman-Black")
    assert _font_is_italic("nimbusroman-italic")
    assert _font_is_italic("NotoSans-OBLIQUE")
    assert not _font_is_italic("NotoSans-Regular")


def test_classify():
    text = [_ch(chr(97 + i % 26), i * 6) for i in range(40)]
    assert classify(text, image_coverage=0.0) is PageKind.NATIVE
    assert classify([], image_coverage=0.95) is PageKind.SCANNED
    assert classify([], image_coverage=0.0) is PageKind.NATIVE  # 空白页
    garbled = [_ch("", i * 6) for i in range(30)] + text[:10]
    assert classify(garbled, image_coverage=0.0) is PageKind.GARBLED


def test_normalize_term_key_matches_shared_fixture():
    fixture = Path(__file__).resolve().parents[3] / "frontend" / "src" / "shared" / "text" / "term-key.fixture.json"
    cases = json.loads(fixture.read_text(encoding="utf-8"))
    assert len(cases) >= 20
    for case in cases:
        assert normalize_term_key(case["term"]) == case["expected"], case


def test_q4_shared_domain_defaults():
    seg = Segment(id="s0", job_id="j1", block_ids=["p0-b0"], source="Hello")
    assert seg.role is None
    assert seg.model_copy(update={"role": BlockType.TITLE}).role is BlockType.TITLE
    assert ChatResult(text="1|你好").compatibility_fallback is False


def test_bad_native_control_cannot_replace_a_recognized_greek_letter():
    assert choose("Γ-limit", "\x03-limit") == ("Γ-limit", False)
    assert choose("<i>\x03</i>-limit", "Γ-limit") == ("<i>Γ</i>-limit", True)
