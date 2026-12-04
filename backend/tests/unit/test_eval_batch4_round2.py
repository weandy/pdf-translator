"""第二波回归守卫使用合成 PDF 与布局，覆盖从原生字形到导出的正常入口。"""

from pathlib import Path

import pymupdf
import pytest

from pdftr.domain.chars import Char, CharPage
from pdftr.domain.geometry import Rect
from pdftr.domain.ir import BlockType, PageKind, SegmentStatus
from pdftr.domain.layout import LayoutBlock, LayoutLine, LayoutPage, LayoutResult, LayoutSpan
from pdftr.extraction.chars import extract
from pdftr.fusion.build import fuse
from pdftr.rendering.background import make_background
from pdftr.rendering.export import export_pdf_to_path, page_links
from pdftr.translation.segmenter import front_matter_ids, segment


def _layout(*blocks: LayoutBlock) -> LayoutResult:
    return LayoutResult(parser="synthetic", pages=[LayoutPage(index=0, width=400, height=300, blocks=list(blocks))])


def _text(text: str, bbox: Rect) -> LayoutSpan:
    return LayoutSpan(kind="text", content=text, bbox=bbox)


@pytest.mark.parametrize(
    ("base", "suffix", "parser_lhs", "expected"),
    [
        ("C", "jt", "<sup>C</sup> <sup>jt</sup>", "C_{jt}"),
        ("ρ", "n", "n", "ρ_{n}"),
    ],
)
def test_symbol_definition_recovers_omitted_base_and_subscripts(base, suffix, parser_lhs, expected):
    size = 10
    chars = [Char(c=base, bbox=Rect.of((20, 32, 26, 42)), font="Math Italic", size=size,
                  line=0, italic=True, origin_y=40)]  # fmt: skip
    for i, letter in enumerate(suffix):
        x = 26 + 3 * i
        chars.append(Char(c=letter, bbox=Rect.of((x, 38, x + 3, 44)), font="Math Italic", size=6,
                          line=1, italic=True, origin_y=43))  # fmt: skip
    for i, letter in enumerate("= Result factor"):
        x = 37 + 5 * i
        chars.append(Char(c=letter, bbox=Rect.of((x, 32, x + 5, 42)), font="Roman", size=size, line=2, origin_y=40))
    box = Rect.of((19, 30, 119, 46))
    layout = _layout(LayoutBlock(type=BlockType.TEXT, bbox=box, order=0, lines=[
        LayoutLine(bbox=box, spans=[_text(parser_lhs + " = Result factor", box)]),
    ]))  # fmt: skip
    doc, _ = fuse("synthetic", layout, [CharPage(index=0, width=400, height=300, chars=chars)], used_cloud=True)
    (seg,) = segment(doc)
    assert seg.source == "<m1/> = Result factor"
    assert seg.formulas == {"m1": expected}
    assert "m1" in seg.formula_refs


def test_glyphs_mapped_to_spaces_restore_whole_number_before_unit(tmp_path: Path) -> None:
    src = tmp_path / "encoded-digits.pdf"
    with pymupdf.open() as pdf:
        p = pdf.new_page(width=400, height=300)
        font = pymupdf.Font("cjk")
        font_xref = p.insert_font(fontname="cid", fontbuffer=font.buffer)
        p.insert_text((30, 50), "Bulk density ")
        p.insert_text((95, 50), "1234", fontname="cid")
        p.insert_text((127, 50), "(kg/m2)")
        number_box = p.search_for("1234")[0]
        text_box = Rect.of(tuple(p.search_for("Bulk density")[0] | number_box))
        unit_box = Rect.of(tuple(p.search_for("(kg/m2)")[0]))
        kind, ref = pdf.xref_get_key(font_xref, "ToUnicode")
        assert kind == "xref"
        pairs = "\n".join(f"<{font.has_glyph(ord(c)):04x}> <0020>" for c in "1234")
        cmap = (
            "/CIDInit /ProcSet findresource begin\n12 dict begin\nbegincmap\n"
            "/CMapType 2 def\n1 begincodespacerange\n<0000> <FFFF>\nendcodespacerange\n"
            f"4 beginbfchar\n{pairs}\nendbfchar\nendcmap\nCMapName currentdict /CMap defineresource pop\nend\nend"
        )
        pdf.update_stream(int(ref.split()[0]), cmap.encode("ascii"))
        pdf.save(src)
    with pymupdf.open(src) as pdf:
        assert "1234" not in pdf[0].get_text()
    line_box = Rect.of((text_box.x0, min(text_box.y0, unit_box.y0), unit_box.x1, max(text_box.y1, unit_box.y1)))
    layout = _layout(
        LayoutBlock(
            type=BlockType.TEXT, bbox=line_box, order=0,
            lines=[LayoutLine(bbox=line_box, spans=[
                _text("Bulk density", text_box),
                LayoutSpan(kind="inline_formula", content=r"( k g / m ^ { 2 } )", bbox=unit_box),
            ])],
        ),
    )  # fmt: skip
    chars = extract(src)
    assert "".join(ch.c for ch in chars[0].chars if number_box.contains(ch.bbox.center)) == "1234"
    doc, _ = fuse("synthetic", layout, chars, used_cloud=True)
    (seg,) = segment(doc)
    assert "Bulk density 1234" in seg.source


def test_stacked_table_caption_continuation_stays_in_numbered_segment() -> None:
    a, b, table = Rect.of((45, 64, 250, 76)), Rect.of((90, 76, 200, 86)), Rect.of((40, 86, 255, 160))
    layout = _layout(
        LayoutBlock(type=BlockType.CAPTION, bbox=a, order=0, source_type="table_caption",
                    lines=[LayoutLine(bbox=a, spans=[_text("TABLE 2 SEASONAL OUTPUT", a)])]),
        LayoutBlock(type=BlockType.CAPTION, bbox=b, order=1, source_type="table_caption",
                    lines=[LayoutLine(bbox=b, spans=[_text("AND ERROR RATE", b)])]),
        LayoutBlock(type=BlockType.TABLE, bbox=table, order=2),
    )  # fmt: skip
    doc, _ = fuse("synthetic", layout, [CharPage(index=0, width=400, height=300)], used_cloud=True)
    (seg,) = segment(doc)
    assert seg.source == "TABLE 2 SEASONAL OUTPUT AND ERROR RATE"
    assert doc.pages[0].blocks[0].bbox.y1 == table.y0
    assert [b.type for b in doc.pages[0].blocks] == [BlockType.CAPTION, BlockType.TABLE]


def test_author_icon_and_wrapped_url_have_hotspots_on_both_halves(tmp_path: Path) -> None:
    src, bg, dual = (tmp_path / f"{name}.pdf" for name in ("source", "bg", "dual"))
    host, path = "https://docs.example/", "policy/use/2.0/"
    uri = host + path
    author_uri = "https://orcid.org/0000-0000-0000-000X"
    icon = pymupdf.Rect(115, 79, 125, 89)
    contents = [
        "Evaluating a new method",
        "Alex Roe and Jamie Li",
        ("We evaluated the method in four small studies. Our measurements show the effect of each variation. "
         "The average latency fell in three trials, and the remaining trial produced a comparable result. "
         "We report the raw values. Details follow below."),
    ]  # fmt: skip
    with pymupdf.open() as pdf:
        page = pdf.new_page(width=400, height=300)
        blocks = []
        for i, (text, y) in enumerate(zip(contents, (60, 88, 112), strict=True)):
            box = pymupdf.Rect(30, y - 9, 370, y + (43 if i == 2 else 3))
            page.insert_textbox(box, text, fontsize=9)
            layout_box = Rect.of((box.x0, box.y0, box.x1, box.y1))
            blocks.append(LayoutBlock(
                type=BlockType.TITLE if i == 0 else BlockType.TEXT, bbox=layout_box, order=i,
                lines=[LayoutLine(bbox=layout_box, spans=[_text(text, layout_box)])],
            ))  # fmt: skip
        page.draw_oval(icon, color=None, fill=(0, 0.5, 0))
        page.insert_link({"kind": pymupdf.LINK_URI, "uri": author_uri, "from": icon})
        page.insert_text((30, 196), "Visit " + host, fontsize=10)
        page.insert_text((30, 208), path + ".", fontsize=10)
        for token in (host, path):
            page.insert_link({"kind": pymupdf.LINK_URI, "uri": uri, "from": page.search_for(token)[0]})
        whole = Rect.of((28, 182, 365, 214))
        top, bottom = Rect.of((30, 185, 150, 198)), Rect.of((30, 198, 150, 211))
        blocks.append(LayoutBlock(
            type=BlockType.TEXT, bbox=whole, order=3, lines=[
                LayoutLine(bbox=top, spans=[_text("Visit " + host.rstrip("/"), top)]),
                LayoutLine(bbox=bottom, spans=[_text(path + ".", bottom)]),
            ],
        ))  # fmt: skip
        pdf.save(src)

    doc, _ = fuse("synthetic", _layout(*blocks), extract(src), used_cloud=True)
    assert front_matter_ids(doc) == {"p0-b1"}
    segs = segment(doc)
    link_segment = next(s for s in segs if s.block_ids == ["p0-b3"])
    assert link_segment.source == f"Visit {uri}."
    link_segment.target = f"见 {uri}。"
    link_segment.status = SegmentStatus.DONE
    rendered = [b for b in doc.blocks() if b.id in {bid for s in segs for bid in s.block_ids}]
    make_background(src, rendered, bg, {p.index for p in doc.pages if p.kind is PageKind.SCANNED})
    links = page_links(src, doc, segs)
    assert next(lk for lk in links if lk.uri == author_uri).block_id is None
    export_pdf_to_path(src, bg, doc, segs, mode="dual", links=links, out=dual)
    with pymupdf.open(dual) as pdf:
        annotations = pdf[0].get_links()
        for side in (0, 1):
            half = [lk for lk in annotations if int(lk["from"].x0 // 400) == side]
            assert len(half) == 3
            assert [lk["uri"] for lk in half].count(uri) == 2
            assert next(lk["from"] for lk in half if lk["uri"] == author_uri).x0 == icon.x0 + side * 400
