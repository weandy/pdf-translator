from pathlib import Path
from typing import Any, cast

import pymupdf
import pytest

from pdftr.domain.geometry import Rect
from pdftr.domain.ir import Block, BlockStyle, BlockType, Document, Page, Segment, SegmentStatus, Span
from pdftr.extraction import chars
from pdftr.extraction.chars import extract
from pdftr.extraction.classify import image_coverage
from pdftr.extraction.outline import pdf_outline
from pdftr.pdf_geometry import rect_coords
from pdftr.rendering.background import _formula_pixmap, _native_glyph_rows, make_background
from pdftr.rendering.export import _show_page, export_pdf
from pdftr.rendering.links import extract_links

_ANGLES = (0, 90, 180, 270)
_TARGET = pymupdf.Point(185, 119)
_SWATCH = pymupdf.Rect(62, 235, 112, 240)


def _derotation(page: pymupdf.Page, angle: int) -> pymupdf.Matrix:
    page.set_rotation(angle)
    matrix = page.derotation_matrix
    page.set_rotation(0)
    return matrix


def _source_pdf(path: Path, angle: int) -> None:
    with pymupdf.open() as pdf:
        first = pdf.new_page(width=612, height=792)
        first.set_mediabox(pymupdf.Rect(20, -30, 632, 762))
        first.set_cropbox(pymupdf.Rect(56, 48, 596, 738))
        target = pdf.new_page(width=540, height=700)
        target.set_cropbox(pymupdf.Rect(24, 42, 504, 642))
        pdf.new_page(width=430, height=580)
        first, target, other = pdf[0], pdf[1], pdf[2]
        first_native = _derotation(first, angle)
        target_native = _derotation(target, angle)
        first.insert_text(pymupdf.Point(60, 110) * first_native, "Erase this Anchor", fontsize=14, rotate=angle)
        first.insert_text(pymupdf.Point(60, 180) * first_native, "NamedAnchor", fontsize=14, rotate=angle)
        first.draw_rect(_SWATCH * first_native, color=None, fill=(0.2, 0.4, 0.8))
        target.insert_text(_TARGET * target_native, "Untranslated target", fontsize=14, rotate=angle)
        other.insert_text((60, 200), "External column", fontsize=14)
        goto = {"kind": pymupdf.LINK_GOTO, "page": 1, "to": _TARGET * target_native}
        first.insert_link({**goto, "from": first.search_for("Anchor")[0]})
        first.insert_link({**goto, "from": first.search_for("NamedAnchor")[0]})
        other.insert_link({**goto, "from": other.search_for("External column")[0]})

        point = goto["to"] * ~pymupdf.Matrix(target.transformation_matrix)
        destination = f"[{target.xref} 0 R /XYZ {point.x} {point.y} 0]"
        pdf.xref_set_key(pdf.pdf_catalog(), "Names", f"<</Dests<</Names[(spot) {destination}]>>>>")
        named = "<</S/GoTo/D(spot)>>"
        pdf.xref_set_key(first.annot_xrefs()[1][0], "A", named)
        pdf.set_toc([[1, "Direct target", 2], [2, "Named target", 2]])
        plain_toc, named_toc = pdf.get_outline_xrefs()
        pdf.xref_set_key(plain_toc, "A", f"<</S/GoTo/D {destination}>>")
        pdf.xref_set_key(plain_toc, "C", "[0.2 0.4 0.6]")
        pdf.xref_set_key(named_toc, "A", named)
        first.set_rotation(angle)
        target.set_rotation(angle)
        pdf.save(path)


def _visual_box(page: pymupdf.Page, text: str) -> pymupdf.Rect:
    box = page.search_for(text)[0]
    return box * page.rotation_matrix if page.rotation else box


def _row(page: pymupdf.Page, text: str) -> dict[str, Any]:
    raw = cast(dict[str, Any], page.get_text("dict"))
    return next(
        row
        for block in raw["blocks"]
        for row in block.get("lines", [])
        if text in "".join(s["text"] for s in row["spans"])
    )


@pytest.mark.parametrize("angle", _ANGLES)
def test_rotated_crop_text_links_and_export(tmp_path: Path, angle: int) -> None:
    original, background = tmp_path / "original.pdf", tmp_path / "background.pdf"
    _source_pdf(original, angle)
    char_pages = extract(original)
    with pymupdf.open(original) as pdf:
        erase = _visual_box(pdf[0], "Erase this Anchor")
        named_box = _visual_box(pdf[0], "NamedAnchor")
        link_box = pdf[0].get_links()[0]["from"]
        sizes = [page.rect for page in pdf]
        assert pdf[0].get_links()[0]["to"] == _TARGET
        assert pdf[0].get_links()[1]["kind"] == pymupdf.LINK_NAMED
        assert pdf.get_toc(simple=False)[0][3]["to"] == _TARGET
        assert pdf.get_toc(simple=False)[1][3]["kind"] == pymupdf.LINK_NAMED
        assert all(c.upright for p in char_pages for c in p.chars)
        assert (char_pages[0].width, char_pages[0].height) == (sizes[0].width, sizes[0].height)
        assert tuple(char_pages[0].vector_swatches[0].model_dump().values()) == pytest.approx(rect_coords(_SWATCH))
        first = char_pages[0].chars[0]
        assert erase.contains(pymupdf.Point(*first.bbox.center))
        assert first.origin_y == pytest.approx(110)
        glyphs = [glyph for row in _native_glyph_rows(pdf[0], named_box) for glyph in row]
        assert "".join(g.text for g in glyphs) == "NamedAnchor"

    box = Rect.of(rect_coords(erase))
    block = Block(
        id="erase", page=0, order=0, type=BlockType.TEXT, bbox=box,
        spans=[Span(text="Erase this Anchor", bbox=box, size=14)],
        style=BlockStyle(font_size=14), translatable=True,
    )  # fmt: skip
    doc = Document(
        job_id="rotation",
        pages=[Page(index=p.index, width=p.width, height=p.height, rotation=p.rotation) for p in char_pages],
    )
    doc.pages[0].blocks.append(block)
    segments = [
        Segment(id="s1", job_id=doc.job_id, block_ids=[block.id], source="Erase this Anchor",
                target="Replacement Anchor", status=SegmentStatus.DONE)
    ]  # fmt: skip
    assert [(x.title, x.page, x.top) for x in pdf_outline(original)] == [
        ("Direct target", 1, _TARGET.y),
        ("Named target", 1, _TARGET.y),
    ]
    links = extract_links(original, doc, [block.id])
    assert [(link.anchor, link.block_id, link.dest_page, link.dest_x, link.dest_y) for link in links] == [
        ("Anchor", block.id, 1, _TARGET.x, _TARGET.y),
        ("NamedAnchor", None, 1, _TARGET.x, _TARGET.y),
        ("External column", None, 1, _TARGET.x, _TARGET.y),
    ]
    assert links[0].rect == Rect.of(rect_coords(link_box))
    assert tuple(links[1].rect.model_dump().values()) == pytest.approx(rect_coords(named_box), abs=0.001)
    assert make_background(original, [block], background) == 1
    with pymupdf.open(background) as pdf:
        assert [page.rotation for page in pdf] == [0, 0, 0]
        assert [page.rect for page in pdf] == sizes
        assert not pdf[0].search_for("Erase this Anchor")
        assert rect_coords(_visual_box(pdf[0], "NamedAnchor")) == pytest.approx(rect_coords(named_box), abs=0.001)
        assert pdf[2].get_links()[0]["to"] == _TARGET
        assert pdf.get_toc(False)[0][3]["color"] == pytest.approx((0.2, 0.4, 0.6))
    assert all(x.top == _TARGET.y for x in pdf_outline(background))

    data = export_pdf(original, background, doc, segments, mode="mono")
    with pymupdf.open(stream=data) as mono:
        assert [page.rect for page in mono] == sizes
        assert _row(mono[0], "Replacement Anchor")["dir"] == pytest.approx((1, 0))
        assert not mono[0].search_for("Erase this Anchor")
        assert len(mono[0].get_links()) == 2
    mono_links = tmp_path / "mono.pdf"
    mono_links.write_bytes(data)
    assert [link.dest_y for link in extract_links(mono_links, doc, [])] == [_TARGET.y] * 3

    side = "left" if angle in (90, 180) else "right"
    data = export_pdf(original, background, doc, segments, mode="dual", side=side)
    with pymupdf.open(original) as pdf, pymupdf.open(stream=data) as dual:
        dx = sizes[0].width if side == "left" else 0
        target_dx = sizes[1].width if side == "left" else 0
        matrix = pymupdf.Matrix(0.5, 0.5)
        assert [page.rect for page in dual] == [pymupdf.Rect(0, 0, 2 * r.width, r.height) for r in sizes]
        for i, size in enumerate(sizes):
            x = size.width if side == "left" else 0
            clip = pymupdf.Rect(x, 0, x + size.width, size.height)
            assert dual[i].get_pixmap(matrix=matrix, clip=clip).samples == pdf[i].get_pixmap(matrix=matrix).samples
        assert _row(dual[0], "Erase this Anchor")["dir"] == pytest.approx((1, 0))
        assert _row(dual[0], "Replacement Anchor")["dir"] == pytest.approx((1, 0))
        assert dual[0].search_for("Erase this Anchor")[0].x0 == pytest.approx(erase.x0 + dx)
        assert len(dual[0].get_links()) == 4
        assert [link["to"] for link in dual[0].get_links()].count(_TARGET + pymupdf.Point(target_dx, 0)) == 2
        assert [row[3]["to"] for row in dual.get_toc(False)] == [_TARGET + pymupdf.Point(target_dx, 0)] * 2


@pytest.mark.parametrize("angle", _ANGLES)
def test_rotated_image_coverage_uses_the_visible_crop(angle: int) -> None:
    with pymupdf.open() as pdf:
        page = pdf.new_page(width=360, height=640)
        page.set_cropbox(pymupdf.Rect(30, 50, 330, 550))
        pix = pymupdf.Pixmap(pymupdf.csRGB, 2, 2, bytes([0, 0, 0] * 4), False)
        page.insert_image(page.rect, pixmap=pix, keep_proportion=False)
        page.set_rotation(angle)
        assert image_coverage(page) == pytest.approx(1.0)


def test_rotated_chars_match_encoded_digits_at_the_native_origin(monkeypatch: pytest.MonkeyPatch) -> None:
    with pymupdf.open() as pdf:
        page = pdf.new_page(width=360, height=640)
        page.insert_text((42, 70), "A  B", fontsize=12)
        page.set_rotation(90)
        raw = cast(dict[str, Any], page.get_text("rawdict"))
        span = raw["blocks"][0]["lines"][0]["spans"][0]
        native = next(ch["origin"] for ch in span["chars"] if ch["c"] == " " and not ch.get("synthetic"))
        monkeypatch.setattr(chars, "_encoded_digits", lambda *_: {(span["font"], native): "7"})
        digit = next(ch for ch in chars._page(page).chars if ch.c == "7")
        assert digit.origin_y == pytest.approx((pymupdf.Point(native) * page.rotation_matrix).y)


def test_inherited_cropbox_stays_visible_after_normalization(tmp_path: Path) -> None:
    original, background = tmp_path / "inherited.pdf", tmp_path / "background.pdf"
    with pymupdf.open() as pdf:
        page = pdf.new_page(width=612, height=792)
        page.draw_rect(pymupdf.Rect(70, 88, 420, 510), fill=(0.2, 0.3, 0.7))
        parent = int(pdf.xref_get_key(page.xref, "Parent")[1].split()[0])
        pdf.xref_set_key(parent, "CropBox", "[40 70 550 720]")
        page.set_rotation(90)
        pdf.save(original)
    make_background(original, [], background)
    with pymupdf.open(original) as src, pymupdf.open(background) as out:
        assert out[0].rotation == 0
        assert out[0].rect == src[0].rect
        assert out[0].get_pixmap().samples == src[0].get_pixmap().samples


def test_rotated_formula_temporary_page_erases_neighbors(tmp_path: Path) -> None:
    path = tmp_path / "formula.pdf"
    _source_pdf(path, 90)
    with pymupdf.open(path) as pdf:
        page = pdf[0]
        clip = _visual_box(page, "Erase this Anchor")
        protected = [g for row in _native_glyph_rows(page, _visual_box(page, "NamedAnchor")) for g in row]
        assert protected and any(page.get_pixmap(clip=clip, alpha=True).samples)
        pix = _formula_pixmap(page, clip, 2, [clip], protected, page.rect)
        assert not any(pix.samples)
        assert page.rotation == 90


def test_original_rotate_is_restored_when_embedding_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail_embedding(
        _page: pymupdf.Page, _box: pymupdf.Rect, source: pymupdf.Document, index: int, *, rotate: int
    ) -> None:
        assert rotate == -90 and source[index].rotation == 0
        raise ValueError("模拟嵌入失败")

    monkeypatch.setattr(pymupdf.Page, "show_pdf_page", fail_embedding)
    with pymupdf.open() as source, pymupdf.open() as out:
        src = source.new_page()
        page = out.new_page()
        source.xref_set_key(src.xref, "Rotate", "450")
        with pytest.raises(ValueError, match="模拟嵌入失败"):
            _show_page(page, page.rect, source, 0)
        assert source.xref_get_key(src.xref, "Rotate") == ("int", "450")
