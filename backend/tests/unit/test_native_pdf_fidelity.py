"""PDF 原生图例、脚注和积分域的回归守卫。"""

from pathlib import Path

import pymupdf
import pytest

from pdftr.domain.chars import Char, CharPage
from pdftr.domain.geometry import Rect
from pdftr.domain.ir import BlockType
from pdftr.domain.layout import LayoutBlock, LayoutLine, LayoutPage, LayoutResult, LayoutSpan
from pdftr.extraction.chars import extract
from pdftr.fusion.build import fuse
from pdftr.rendering.background import make_background
from pdftr.translation.segmenter import segment


def _text(text: str, box: Rect) -> LayoutSpan:
    return LayoutSpan(kind="text", content=text, bbox=box)


def _fuse(blocks: list[LayoutBlock], native: CharPage):
    layout = LayoutResult(
        parser="synthetic", pages=[LayoutPage(index=0, width=native.width, height=native.height, blocks=blocks)]
    )
    doc, _ = fuse("native", layout, [native], used_cloud=False)
    return doc


@pytest.mark.parametrize("draw_legend", [True, False])
def test_numbered_caption_stays_translatable_below_vector_legend(tmp_path: Path, draw_legend: bool) -> None:
    original, output = tmp_path / "chart.pdf", tmp_path / "background.pdf"
    legend_box = Rect.of((34, 102, 241, 120))
    caption = "Fig. 6 Plot of the measured rates."
    with pymupdf.open() as pdf:
        page = pdf.new_page(width=300, height=180)
        page.draw_rect(pymupdf.Rect(30, 19, 270, 95))
        if draw_legend:
            page.draw_line((44, 110), (67, 110), dashes="[3 2]", color=(0, 0, 1), width=1)
            page.draw_rect(pymupdf.Rect(138, 107, 154, 114), fill=(1, 0, 0), color=None)
        page.insert_text((76, 114), "Series A", fontsize=10)
        page.insert_text((163, 114), "Series B", fontsize=10)
        page.insert_text((31, 135), caption, fontsize=10)
        a, b, title = [Rect.of(tuple(page.search_for(t)[0])) for t in ("Series A", "Series B", caption)]
        pdf.save(original)
    blocks = [
        LayoutBlock(type=BlockType.FIGURE, order=0, bbox=Rect.of((29, 18, 271, 95))),
        LayoutBlock(
            type=BlockType.CAPTION, source_type="chart_caption", order=1, bbox=legend_box,
            lines=[LayoutLine(bbox=legend_box, spans=[_text("Series A", a), _text("Series B", b)])],
        ),
        LayoutBlock(
            type=BlockType.CAPTION, source_type="image_caption", order=2, bbox=title,
            lines=[LayoutLine(bbox=title, spans=[_text(caption, title)])],
        ),
    ]  # fmt: skip
    doc = _fuse(blocks, extract(original)[0])
    _, legend, caption_block = doc.pages[0].blocks
    assert legend.translatable is not draw_legend
    assert caption_block.translatable
    if draw_legend:
        make_background(original, [b for b in doc.blocks() if b.translatable], output)
        clip = pymupdf.Rect(34, 102, 241, 120)
        matrix = pymupdf.Matrix(2, 2)
        with pymupdf.open(original) as before, pymupdf.open(output) as after:
            assert (
                before[0].get_pixmap(matrix=matrix, clip=clip).digest
                == after[0].get_pixmap(matrix=matrix, clip=clip).digest
            )
            assert "measured rates" not in str(after[0].get_text())


def test_missing_footnote_head_and_terminal_formula_join_before_erasing(tmp_path: Path) -> None:
    original, output = tmp_path / "note.pdf", tmp_path / "background.pdf"
    first, last = "Increasing the number of modes to", "did not improve the fit."
    with pymupdf.open() as pdf:
        page = pdf.new_page(width=320, height=155)
        page.draw_line((40, 106), (102, 106), width=0.5)
        page.insert_text((40, 116.6), "5", fontsize=7)
        page.insert_text((48, 120), first, fontsize=10)
        x = page.search_for(first)[0].x1 + 3
        page.insert_text((x, 120), "N", fontsize=10)
        page.insert_text((x + 7, 122), "k", fontsize=7)
        page.insert_text((x + 12, 120), "= 2", fontsize=10)
        page.insert_text((40, 132), last, fontsize=10)
        last_box = Rect.of(tuple(page.search_for(last)[0]))
        pdf.save(original)
    owner = Rect.of((39, 105, 303, 135))
    fragment = Rect.of((x - 1, 109, x + 29, 124))
    doc = _fuse(
        [
            LayoutBlock(type=BlockType.FOOTNOTE, order=0, bbox=fragment,
                        lines=[LayoutLine(bbox=fragment, spans=[_text("N k = 2", fragment)])]),
            LayoutBlock(type=BlockType.FOOTNOTE, order=1, bbox=owner,
                        lines=[LayoutLine(bbox=last_box, spans=[_text(last, last_box)])]),
        ],
        extract(original)[0],
    )  # fmt: skip
    (note,) = segment(doc)
    assert note.block_ids == ["p0-b1"]
    assert note.source == f"<sup>5</sup> {first} <m1/> {last}"
    assert note.formulas == {"m1": "N_{k} = 2"}
    make_background(original, [b for b in doc.blocks() if b.translatable], output)
    with pymupdf.open(output) as rendered:
        assert not str(rendered[0].get_text()).strip()
        (rule,) = rendered[0].get_drawings()
        assert tuple(rule["rect"]) == pytest.approx((40, 106, 102, 106))


def _char(c: str, x: float, baseline: float, *, size: float = 10, row: int = 0, font: str = "Times-Roman") -> Char:
    return Char(c=c, bbox=Rect.of((x, baseline - 0.8 * size, x + 0.5 * size, baseline + 0.2 * size)),
                size=size, origin_y=baseline, line=row, font=font)  # fmt: skip


@pytest.mark.parametrize(
    ("base", "script", "parts", "missing", "latex"),
    [
        ("∇", "Y", "v = 1", "v 1", r"\nabla_{Y} v = 1"),
        ("η", "s", "≉ 2", "", r"\eta_{s} \not\approx 2"),
    ],
)
def test_recovers_native_scripted_condition_in_footnote(
    base: str, script: str, parts: str, missing: str, latex: str
) -> None:
    left, right = "Assume that ", ", the result follows."
    x = 20 + len(left) * 5
    chars = [_char(c, 20 + i * 5, 60) for i, c in enumerate(left)]
    chars += [_char(base, x, 60, font="MTSYN"), _char(script, x + 5, 62, size=7)]
    chars += [_char(c, x + 9 + i * 5, 60, font="MTSYN" if c in "=≉" else "Times-Roman") for i, c in enumerate(parts)]
    chars += [_char(c, x + 9 + len(parts) * 5 + i * 5, 60) for i, c in enumerate(right)]
    box = Rect.of((19, 50, 280, 65))
    parsed = left + missing + right
    layout = LayoutBlock(type=BlockType.FOOTNOTE, order=0, bbox=box,
                         lines=[LayoutLine(bbox=box, spans=[_text(parsed, box)])])  # fmt: skip
    doc = _fuse([layout], CharPage(index=0, width=310, height=170, chars=chars))
    (note,) = segment(doc)
    assert note.source == "Assume that <m1/>, the result follows."
    assert note.formulas == {"m1": latex}


@pytest.mark.parametrize("case", ["nested_script", "real_minus", "unmatched_context"])
def test_dash_subscript_requires_aligned_prose_and_native_lowered_glyphs(case: str) -> None:
    left, right = "The corrected level is ", " in the final sample."
    x = 20 + len(left) * 5
    chars = [_char(c, 20 + i * 5, 60) for i, c in enumerate(left)]
    chars.append(_char("η", x, 60, font="MTMI"))
    if case == "real_minus":
        chars.append(_char("−", x + 5, 61.4, size=7.5))
    else:
        chars.extend([_char("ℓ", x + 5, 61.4, size=7.5, font="MTMI"), _char("p", x + 9, 62.7, size=6)])
    chars.extend(_char(c, x + 12 + i * 5, 60) for i, c in enumerate(right))
    box = Rect.of((19, 50, 280, 65))
    parsed = left + "η<sub>−</sub>" + right
    if case == "unmatched_context":
        parsed = parsed.replace("final sample", "initial sample")
    layout = LayoutBlock(
        type=BlockType.FOOTNOTE, order=0, bbox=box, lines=[LayoutLine(bbox=box, spans=[_text(parsed, box)])]
    )
    doc = _fuse([layout], CharPage(index=0, width=310, height=170, chars=chars))
    (note,) = segment(doc)
    if case == "nested_script":
        assert note.source == "The corrected level is <m1/> in the final sample."
        assert note.formulas == {"m1": r"\eta_{\ell_{p}}"}
        ref = note.formula_refs["m1"]
        assert (ref.bbox.x0, ref.bbox.x1) == (x, x + 12)
    else:
        assert note.source == parsed and not note.formulas


def test_restores_detached_integral_limit_with_the_native_subscript() -> None:
    start = Rect.of((20, 42, 80, 53))
    integral = Rect.of((82, 42, 116, 53))
    prose = Rect.of((118, 42, 158, 53))
    second = Rect.of((158, 42, 177, 54))
    detached = Rect.of((82, 53, 89, 60))
    line = LayoutLine(
        bbox=Rect.of((20, 42, 177, 53)),
        spans=[
            _text("Energy from", start),
            LayoutSpan(kind="inline_formula", content=r"\int F\,dV", bbox=integral),
            _text("matches", prose),
            LayoutSpan(kind="inline_formula", content=r"\Pi_p", bbox=second),
        ],
    )
    block = LayoutBlock(
        type=BlockType.CAPTION, order=0, bbox=Rect.of((20, 42, 180, 65)),
        lines=[line, LayoutLine(bbox=detached, spans=[_text("Ω", detached)])],
    )  # fmt: skip
    chars = [
        _char(c, x + 5 * i, 50, font=font)
        for x, run, font in (
            (20, "Energy from", "Times-Roman"), (82, "∫F dV", "MTSYN"),
            (118, "matches", "Times-Roman"), (164, "Πp", "MTMI"),
        )
        for i, c in enumerate(run)
    ]  # fmt: skip
    chars += [_char("Ω", 82, 59, size=7.5, row=1, font="MTMI"), _char("1", 86, 60.5, size=5.5, row=1)]
    native = CharPage(index=0, width=300, height=150, chars=chars)
    doc = _fuse([block], native)
    (caption,) = segment(doc)
    assert caption.source == "Energy from <m1/> matches <m2/>"
    assert caption.formulas == {"m1": r"\int_{\Omega_{1}} F\,dV", "m2": r"\Pi_p"}
    assert doc.pages[0].blocks[0].formulas[0].bbox.y1 >= chars[-1].bbox.y1


@pytest.mark.parametrize("code", [3, 18])
def test_recovers_math_glyph_from_font_encoding_without_tounicode(tmp_path: Path, code: int) -> None:
    original = tmp_path / "glyph.pdf"
    with pymupdf.open() as pdf:
        page = pdf.new_page(width=300, height=150)
        xref = page.insert_font("symb")
        pdf.xref_set_key(xref, "BaseFont", "/MTMI")
        pdf.xref_set_key(xref, "Encoding", f"<< /Differences [{code} /Gamma1] >>")
        stream = pdf.get_new_xref()
        pdf.update_object(stream, "<<>>")
        pdf.update_stream(stream, f"BT /symb 12 Tf 20 80 Td <{code:02x}> Tj ET".encode("ascii"))
        page.set_contents(stream)
        pdf.save(original)
    with pymupdf.open(original) as pdf:
        assert str(pdf[0].get_text()).strip() == chr(code)
    native = extract(original)[0]
    assert [g.c for g in native.chars] == ["Γ"]


@pytest.mark.parametrize("prefix", ["", "At a rate of "])
def test_restores_stacked_accent_relation_and_rate_as_one_crop(prefix: str) -> None:
    rhs, suffix = " = 350 cm/s", ", the specimen failed."
    x = 20 + len(prefix) * 5
    atom = _char("v", x, 60, font="MTMI").model_copy(update={"italic": True})
    marks = [_char(mark, x + 1, y, font="MTSYN") for mark, y in (("˙", 57.5), ("¯", 60))]
    tail = [_char(c, x + 5 + 4 * i, 60, font="MTSYN" if c == "=" else "Times-Roman") for i, c in enumerate(rhs)]
    trailing = [_char(c, x + 5 + 4 * len(rhs) + 5 * i, 60) for i, c in enumerate(suffix)]
    chars = [*[_char(c, 20 + i * 5, 60) for i, c in enumerate(prefix)], atom, *marks, *tail, *trailing]
    box = Rect.of((19, 49, 280, 64))
    layout = LayoutBlock(type=BlockType.TEXT, order=0, bbox=box,
                         lines=[LayoutLine(bbox=box, spans=[_text(prefix + "˙v 350 cm/s" + suffix, box)])])  # fmt: skip
    doc = _fuse([layout], CharPage(index=0, width=300, height=160, chars=chars))
    (result,) = segment(doc)
    assert result.source == f"{prefix}<m1/>{suffix}"
    assert result.formulas == {"m1": r"\dot{\bar{v}} = 350\,\mathrm{cm/s}"}
    (formula,) = doc.pages[0].blocks[0].formulas
    assert formula.located and all(formula.bbox.contains_point(*c.bbox.center) for c in [atom, *marks, *tail])
    assert not formula.bbox.contains_point(*trailing[0].bbox.center)


@pytest.mark.parametrize(("rhs", "restored"), [("const.", True), ("context", False)])
def test_scripted_calligraphic_constant_requires_a_complete_rhs(rhs: str, restored: bool) -> None:
    left, right = "With ", " the measured force remains steady."
    x = 20 + len(left) * 5
    tail = f" = {rhs}{right}"
    chars = [_char(c, 20 + i * 5, 60) for i, c in enumerate(left)]
    chars.extend((_char("F", x, 60, font="CMSY10"), _char("k", x + 5, 62, size=7)))
    chars.extend(_char(c, x + 9 + 5 * i, 60, font="MTSYN" if c == "=" else "Times-Roman") for i, c in enumerate(tail))
    box = Rect.of((19, 49, 325, 65))
    layout = LayoutBlock(
        type=BlockType.TEXT,
        order=0,
        bbox=box,
        lines=[LayoutLine(bbox=box, spans=[_text(f"{left}<sub>k</sub> {rhs}{right}", box)])],
    )
    doc = _fuse([layout], CharPage(index=0, width=340, height=160, chars=chars))
    (result,) = segment(doc)
    if restored:
        assert result.source == f"{left}<m1/>{right}"
        assert result.formulas == {"m1": r"\mathcal{F}_{k} = \mathrm{const.}"}
        assert doc.pages[0].blocks[0].formulas[0].located
    else:
        assert not result.formulas and rhs in result.source


@pytest.mark.parametrize("closing", [True, False])
def test_only_complete_cross_column_json_protects_a_quoted_field(closing: bool) -> None:
    head, tail, prose = (
        'RESULT: {"entry": {"count": 3,',
        '"label": "a wrapped value"',
        "USER: Explain how the result was calculated.",
    )
    left = Rect.of((20, 200, 140, 215))
    right = Rect.of((170, 35, 285, 49))
    next_box = Rect.of((160, 81, 298, 94))
    layout = [
        LayoutBlock(type=kind, order=i, bbox=box, lines=[LayoutLine(bbox=box, spans=[_text(text, box)])])
        for i, (kind, text, box) in enumerate(
            ((BlockType.CODE, head, left), (BlockType.TEXT, tail, right), (BlockType.TEXT, prose, next_box))
        )
    ]
    chars = [_char("}", 171, 59, row=1), _char("}", 171, 70, row=2)] if closing else []
    doc = _fuse(layout, CharPage(index=0, width=320, height=250, chars=chars))
    first, continuation, next_block = doc.pages[0].blocks
    assert first.type is BlockType.CODE and not first.translatable
    assert continuation.type is (BlockType.CODE if closing else BlockType.TEXT)
    assert continuation.translatable is not closing
    assert continuation.spans[0].text == tail
    assert next_block.type is BlockType.TEXT and next_block.translatable
