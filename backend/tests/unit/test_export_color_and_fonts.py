"""验证真实 PDF 的取字顺序、链接颜色与数学字符。"""

import pymupdf
import pytest

from pdftr.domain.geometry import Rect
from pdftr.domain.ir import Block, BlockStyle, BlockType, Document, Page, Segment, SegmentStatus
from pdftr.rendering.export import export_pdf
from pdftr.rendering.flow_text import caption_number
from pdftr.rendering.links import PdfLink
from pdftr.rendering.typeset import latex_to_rich_text
from pdftr.rendering.typesetter import FontSet, Style, Typesetter


def test_layout_pdf_color_does_not_change_text_extraction(tmp_path):
    original = tmp_path / "original.pdf"
    background = tmp_path / "background.pdf"
    with pymupdf.open() as pdf:
        pdf.new_page(width=530, height=800)
        pdf.save(original)
        pdf.save(background)
    bbox = Rect.of((40, 70, 480, 110))
    block = Block(
        id="b1", page=0, bbox=bbox, type=BlockType.TEXT, style=BlockStyle(font_size=11),
        order=0, translatable=True,
    )  # fmt: skip
    ir = Document(job_id="j", pages=[Page(index=0, width=530, height=800, blocks=[block])])
    text = "Before the dataset link and then after."
    seg = Segment(id="s1", job_id="j", block_ids=[block.id], source=text, target=text, status=SegmentStatus.DONE)
    link = PdfLink(page=0, rect=bbox, block_id=block.id, anchor="dataset link", uri="https://example.test/data")
    empty = export_pdf(original, background, ir, [seg], "mono", links=[])
    colored = export_pdf(original, background, ir, [seg], "mono", links=[link])
    with pymupdf.open(stream=empty) as plain, pymupdf.open(stream=colored) as marked:
        assert plain[0].get_text("text", sort=False) == marked[0].get_text("text", sort=False)
        spans = [
            span for block in marked[0].get_textpage().extractDICT()["blocks"] if block["type"] == 0
            for line in block["lines"] for span in line["spans"]
        ]  # fmt: skip
        assert "".join(s["text"] for s in spans if s["color"] == 0x1B4F8A).strip() == "dataset link"
        assert len(marked[0].get_links()) == 1


def test_fonts_switch_for_rich_caption_number_and_heading(monkeypatch):
    fonts = FontSet.load(None)
    used = []
    choose = Typesetter._font_for

    def track(self, ch, style):
        used.append((ch, style))
        return choose(self, ch, style)

    monkeypatch.setattr(Typesetter, "_font_for", track)
    ts = Typesetter(fonts)
    label = "<i>Fig.</i> 1a: Caption text"
    ts.tokenize(label, "caption", 9, lambda _: None, caption_number(label))
    assert "".join(ch for ch, style in used if style.no) == "Fig. 1a:"
    assert any(ch == "C" and not style.no for ch, style in used)
    assert choose(ts, "F", Style("heading")) is fonts.times_bold
    assert choose(ts, "F", Style("caption", no=True)) is fonts.times_bold
    assert choose(ts, "F", Style("caption")) is fonts.times


@pytest.mark.parametrize(
    ("latex", "expected"),
    [
        (r"\begin{pmatrix}a&b\\c&d\end{pmatrix}", "(a  b; c  d)"),
        (r"\begin{cases}u & x>0\\ v & x<0\end{cases}", "{ u    x>0;  v    x<0"),
        (r"\begin{aligned}a&=b\\ c&=\text{a\&b}\end{aligned}", "a  =b;  c  =a&b"),
        (r"\begin{array}{lc}x&2\\y&3\end{array}", "x  2; y  3"),
        (r"\unknown{a_{i}}{b}", r"\unknown{a_{i}}{b}"),
        (r"\unknown[option]{a_{i}}", r"\unknown[option]{a_{i}}"),
        ("a &gt; b &amp; c &lt; d", "a > b & c < d"),
        (r"x^{2} > y \& z < w", "x<sup>2</sup> > y & z < w"),
    ],
)
def test_latex_fallback_has_no_html_entity_leak(latex, expected):
    assert latex_to_rich_text(latex) == expected


def test_math_spans_keep_literal_sup_tag_separate_from_script():
    from pdftr.rendering.typeset import latex_to_math_spans

    assert latex_to_math_spans(r"x<sup>y^{2}") == [("x<sup>y", ""), ("2", "sup")]
