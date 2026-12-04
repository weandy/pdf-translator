"""通用性修复回归测试：公式 2D 邻字残墨清除、单语失效链接清理、术语泛词过滤与提示词 v9 规则。"""

from __future__ import annotations

from pathlib import Path

import pymupdf

from pdftr.domain.geometry import Rect
from pdftr.domain.ir import Block, BlockStyle, BlockType, Document, Page, PageKind, Segment, SegmentStatus, Span
from pdftr.glossary.extract import PROMPT as EXTRACT_PROMPT
from pdftr.glossary.extract import frequent_candidates
from pdftr.glossary.normalize import normalize_terms
from pdftr.pipeline.usecases import EXPORT_CACHE_VERSION
from pdftr.rendering.background import _glyph_rows_with_text, _strip_neighbor_ink, crop_formula, make_background
from pdftr.rendering.export import export_pdf_to_path
from pdftr.translation.prompt import PROMPT_VERSION, RULES


def _ink_pixmap(width: int, height: int, boxes: list[tuple[int, int, int, int]]) -> pymupdf.Pixmap:
    buf = bytearray(width * height * 4)
    for bx0, by0, bx1, by1 in boxes:
        for y in range(max(0, by0), min(height, by1)):
            for x in range(max(0, bx0), min(width, bx1)):
                idx = (y * width + x) * 4
                buf[idx : idx + 4] = b"\x18\x18\x18\xff"
    return pymupdf.Pixmap(pymupdf.csRGB, width, height, bytes(buf), True)


def _row_inks(pix: pymupdf.Pixmap) -> list[int]:
    data, stride = pix.samples, pix.stride
    return [
        sum(
            1
            for x in range(pix.width)
            if data[y * stride + x * 4 + 3] >= 12
            and data[y * stride + x * 4 + 3] - min(data[y * stride + x * 4 : y * stride + x * 4 + 3]) >= 12
        )
        for y in range(pix.height)
    ]


def _col_inks(pix: pymupdf.Pixmap) -> list[int]:
    data, stride = pix.samples, pix.stride
    return [
        sum(
            1
            for y in range(pix.height)
            if data[y * stride + x * 4 + 3] >= 12
            and data[y * stride + x * 4 + 3] - min(data[y * stride + x * 4 : y * stride + x * 4 + 3]) >= 12
        )
        for x in range(pix.width)
    ]


def test_background_erases_an_isolated_bitonal_text_line_and_preserves_other_images(tmp_path: Path) -> None:
    source, output = tmp_path / "original.pdf", tmp_path / "background.pdf"
    raster = pymupdf.Rect(35, 50, 155, 61)
    logo = pymupdf.Rect(170, 50, 290, 61)
    with pymupdf.open() as pdf:
        page = pdf.new_page(width=320, height=150)
        page.draw_rect(page.rect, fill=(0.8, 0.8, 0.8), color=None)
        bitmap = pymupdf.Pixmap(pymupdf.csGRAY, 120, 11, bytes(120 * 11), False)
        ref = page.insert_image(raster, pixmap=bitmap, keep_proportion=False)
        pdf.xref_set_key(ref, "BitsPerComponent", "1")
        pdf.update_stream(ref, bytes(15 * 11))
        page.insert_image(logo, xref=ref, keep_proportion=False)
        page.insert_text((36, 46), "A native text line.", fontsize=10)
        pdf.save(source)
    text = Span(text="This line was recognized from the bitmap.", bbox=Rect.of([34, 50, 151, 60]), size=10)
    b = Block(id="article", page=0, type=BlockType.TEXT, order=0, bbox=Rect.of([30, 35, 165, 61]),
              spans=[text], style=BlockStyle(font_size=10), translatable=True)  # fmt: skip
    make_background(source, [b], output)
    with pymupdf.open(output) as pdf:
        page = pdf[0]
        assert not str(page.get_text()).strip()
        assert [tuple(image["bbox"]) for image in page.get_image_info()] == [(logo.x0, logo.y0, logo.x1, logo.y1)]
        assert page.get_pixmap(clip=raster).pixel(60, 5) == (204, 204, 204)


def test_strip_neighbor_ink_clears_2d_edge_specks_while_protecting_formula_strokes() -> None:
    clip = pymupdf.Rect(100.0, 200.0, 140.0, 212.0)  # 40x12 pt -> 160x48 px @ 4x
    ext_glyphs = [
        ("top", pymupdf.Rect(108.0, 190.0, 114.0, 200.2)),  # x:[32..56], y:[0..1]
        ("left", pymupdf.Rect(94.0, 202.0, 100.3, 210.0)),  # x:[0..1], y:[8..40]
    ]
    # 左边第 0-1px 残墨、顶边 x=[36..44] 仅 1px 残墨、右上方 y=[2..18] 独立公式上标 + 中央公式主体
    pix = _ink_pixmap(
        160,
        48,
        [
            (0, 16, 2, 24),
            (36, 0, 44, 1),
            (120, 2, 134, 18),
            (14, 10, 110, 40),
        ],
    )
    cleaned = _strip_neighbor_ink(pix, clip, ext_glyphs, zoom=4.0)
    rows = _row_inks(cleaned)
    cols = _col_inks(cleaned)
    assert rows[0] == 0
    assert cols[0] == 0 and cols[1] == 0
    assert all(rows[2:18])
    assert all(cols[14:110])

    # 没有对应外邻字覆盖时原样保留边缘笔画；超出深度门槛的主体连通笔画也不误删。
    assert _row_inks(_strip_neighbor_ink(pix, clip, [], zoom=4.0))[0] > 0
    deep_pix = _ink_pixmap(160, 48, [(36, 0, 48, 22), (14, 10, 110, 40)])
    assert _row_inks(_strip_neighbor_ink(deep_pix, clip, ext_glyphs, zoom=4.0))[0] > 0


def test_strip_neighbor_ink_uses_rounded_raster_origin() -> None:
    # clip.x0 为 10.2pt，MuPDF 的第 0 列实际从 10.0pt 开始。
    clip = pymupdf.Rect(10.2, 20, 20, 28)
    ext = [("left", pymupdf.Rect(5, 21, 9.53, 24))]
    body = (12, 8, 30, 24)
    raw = _ink_pixmap(40, 32, [(0, 8, 1, 10), body])
    assert _strip_neighbor_ink(raw, clip, ext, zoom=4.0).samples == _ink_pixmap(40, 32, [body]).samples


def test_strip_neighbor_ink_protects_narrow_native_glyphs_on_both_sides() -> None:
    clip = pymupdf.Rect(100, 200, 140, 212)
    ext = [("left", pymupdf.Rect(92, 200, 100.1, 212)), ("right", pymupdf.Rect(139.9, 200, 148, 212))]
    protected = [pymupdf.Rect(100, 202, 101, 206), pymupdf.Rect(139, 202, 140, 206)]
    body = [(0, 8, 2, 24), (158, 8, 160, 24), (12, 8, 150, 40)]
    raw = _ink_pixmap(160, 48, [*body, (0, 28, 2, 33), (158, 28, 160, 33)])
    clean = _strip_neighbor_ink(raw, clip, ext, zoom=4.0, protected=protected)
    assert clean.samples == _ink_pixmap(160, 48, body).samples


def test_crop_formula_keeps_radical_with_font_box_above_its_native_row() -> None:
    with pymupdf.open() as pdf:
        page = pdf.new_page(width=180, height=180)
        page.insert_text((31, 105), "by", fontsize=12)
        page.insert_text((45, 100), "r", fontsize=12)
        page.insert_text((55, 105), "dk", fontsize=12)
        # Type 3 字体让根号墨迹落在基线下方，字体框的中心却在基线上方。
        radical = pdf.get_new_xref()
        pdf.update_object(radical, "<<>>")
        pdf.update_stream(radical, b"820 0 0 -800 820 0 d1 60 w 30 -410 m 130 -410 l 280 -730 l 780 -30 l S")
        font = pdf.get_new_xref()
        pdf.update_object(
            font,
            f"<< /Type /Font /Subtype /Type3 /FontBBox [0 -800 820 1600] /FontMatrix [.001 0 0 .001 0 0] "
            f"/CharProcs << /radical {radical} 0 R >> /Encoding << /Type /Encoding /Differences [114 /radical] >> "
            f"/FirstChar 114 /LastChar 114 /Widths [820] /Resources <<>> >>",
        )
        resources = int(pdf.xref_get_key(page.xref, "Resources")[1].split()[0])
        pdf.xref_set_key(resources, "Font/Rad", f"{font} 0 R")
        pdf.update_stream(page.get_contents()[1], b"BT /Rad 12 Tf 1 0 0 1 45 80 Tm (r) Tj ET")
        (row,) = _glyph_rows_with_text(page)
        glyphs = {text: box for box, text in row}
        root, d, k = (glyphs[text] for text in "√dk")
        bbox = Rect.of([root.x0, 99, k.x1, 110])
        assert root.center[1] < bbox.y0 < d.center[1] and root.y1 > bbox.y0 + 0.5
        matrix = pymupdf.Matrix(4, 4)
        clip = pymupdf.Rect(bbox.x0 - 0.3, bbox.y0 - 0.25, bbox.x1 + 0.3, bbox.y1 + 0.25)
        original = page.get_pixmap(matrix=matrix, clip=clip, alpha=True)
        full_root = page.get_pixmap(matrix=matrix, clip=pymupdf.Rect(root.x0 - 0.3, 80, 54.9, 112), alpha=True)
        cropped_root = page.get_pixmap(
            matrix=matrix, clip=clip & pymupdf.Rect(root.x0 - 0.3, 80, 54.9, 112), alpha=True
        )
        assert sum(full_root.samples[3::4]) == sum(cropped_root.samples[3::4]) > 0
        cropped = crop_formula(page, bbox)
        assert cropped is not None
        assert pymupdf.Pixmap(cropped[0]).samples == original.samples


def test_crop_formula_keeps_left_parenthesis_in_same_text_operator_as_neighbor() -> None:
    with pymupdf.open() as pdf, pymupdf.open() as clean:
        page = pdf.new_page(width=180, height=180)
        page.insert_text((40, 100), "rm(", fontname="tiro", fontsize=12)
        # 同一条 TJ 中仅留 0.66pt 字距，左邻的墨迹仍落入裁剪框。
        pdf.update_stream(page.get_contents()[0], rb"BT /tiro 12 Tf 1 0 0 1 40 80 Tm [(rm)-55(\050)] TJ ET")
        left = next(box for row in _glyph_rows_with_text(page) for box, text in row if text == "(")
        page.insert_text((left.x1, 100), "x + 2)", fontname="tiro", fontsize=12)
        right = next(box for row in _glyph_rows_with_text(page) for box, text in row if text == ")")
        bbox = Rect.of([left.x0 - 1.3, left.y0, right.x1, right.y1])
        clip = pymupdf.Rect(bbox.x0, bbox.y0 - 0.25, bbox.x1 + 0.3, bbox.y1 + 0.25)
        matrix = pymupdf.Matrix(4, 4)
        clean_page = clean.new_page(width=180, height=180)
        clean_page.insert_text((left.x0, 100), "(", fontname="tiro", fontsize=12)
        clean_page.insert_text((left.x1, 100), "x + 2)", fontname="tiro", fontsize=12)
        expected = clean_page.get_pixmap(matrix=matrix, clip=clip, alpha=True)
        raw = page.get_pixmap(matrix=matrix, clip=clip, alpha=True)
        assert sum(raw.samples[3::4]) > sum(expected.samples[3::4])
        result = crop_formula(page, bbox)
        assert result is not None
        assert pymupdf.Pixmap(result[0]).samples == expected.samples


def test_crop_formula_removes_top_and_left_neighbor_specks_on_real_pdf(tmp_path: Path) -> None:
    pdf_path = tmp_path / "neighbor_speck.pdf"
    with pymupdf.open() as pdf:
        page = pdf.new_page(width=400, height=300)
        page.insert_text((100, 101.0), "yyyyyyyyyyyy", fontsize=10)
        page.insert_text((92.6, 110.5), "m", fontsize=10)
        page.insert_text((100.0, 110.5), "(x + 2)", fontsize=10)
        pdf.save(pdf_path)

    with pymupdf.open(pdf_path) as pdf:
        page = pdf[0]
        raw = page.get_textpage(flags=pymupdf.TEXT_PRESERVE_WHITESPACE).extractRAWDICT()
        chars = [
            (ch["c"], Rect.of(ch["bbox"]))
            for b in raw["blocks"]
            for ln in b.get("lines", [])
            for sp in ln.get("spans", [])
            for ch in sp.get("chars", [])
            if ch["c"].strip()
        ]
        lp = next(box for ch, box in chars if ch == "(" and box.y1 > 105)
        rp = next(box for ch, box in chars if ch == ")" and box.y1 > 105)
        formula_box = Rect(x0=lp.x0, y0=lp.y0, x1=rp.x1, y1=rp.y1)
        clip = pymupdf.Rect(formula_box.x0, formula_box.y0, formula_box.x1, formula_box.y1)
        raw_crop = page.get_pixmap(clip=clip, matrix=pymupdf.Matrix(4, 4), alpha=True)
        assert _row_inks(raw_crop)[0] and _col_inks(raw_crop)[0]
        cropped = crop_formula(page, formula_box, zoom=4.0)
        assert cropped is not None
        pix = pymupdf.Pixmap(cropped[0])
        rows = _row_inks(pix)
        cols = _col_inks(pix)
        assert rows[0] == 0
        assert cols[0] == 0
        assert sum(rows) > 0
        with pymupdf.open() as clean:
            clean_page = clean.new_page(width=400, height=300)
            clean_page.insert_text((100.0, 110.5), "(x + 2)", fontsize=10)
            baseline = crop_formula(clean_page, formula_box, zoom=4.0)
            assert baseline is not None
            assert sum(pix.samples[3::4]) == sum(pymupdf.Pixmap(baseline[0]).samples[3::4])


def test_mono_export_strips_broken_named_links_and_keeps_valid_links(tmp_path: Path) -> None:
    assert EXPORT_CACHE_VERSION == 32
    orig_pdf = tmp_path / "orig.pdf"
    bg_pdf = tmp_path / "bg.pdf"
    out_mono = tmp_path / "mono.pdf"

    with pymupdf.open() as pdf:
        pdf.new_page(width=400, height=300)
        pdf.new_page(width=400, height=300)
        p0, p1 = pdf[0], pdf[1]
        p0.insert_text((40, 80), "Body paragraph [1].", fontsize=10)
        p0.insert_text((40, 180), "Table cell [missing] and site.", fontsize=10)
        p1.insert_text((40, 60), "[1] Valid reference.", fontsize=10)
        # 块内有效链接（p0 -> p1）
        (source_anchor,) = p0.search_for("[1]")
        p0.insert_link({"kind": pymupdf.LINK_GOTO, "from": source_anchor, "page": 1, "to": pymupdf.Point(40, 60)})
        # 块外合法 URI 链接
        p0.insert_link(
            {"kind": pymupdf.LINK_URI, "from": pymupdf.Rect(160, 170, 210, 185), "uri": "https://example.org"}
        )
        # 块外无命名目标坏链（与原稿表格中无法解析的 cite.* 命名链接同构）
        bad_xref = pdf.get_new_xref()
        pdf.update_object(bad_xref, "<< /Type /Annot /Subtype /Link /Rect [95 115 145 130] /Dest (cite.missing) >>")
        annots_raw = pdf.xref_get_key(p0.xref, "Annots")[1]
        inner = annots_raw.strip()[1:-1].strip()
        pdf.xref_set_key(p0.xref, "Annots", f"[{inner} {bad_xref} 0 R]")
        pdf.save(orig_pdf)

    blk = Block(
        id="p0-b0",
        page=0,
        type=BlockType.TEXT,
        bbox=Rect(x0=35.0, y0=65.0, x1=320.0, y1=95.0),
        order=0,
        spans=[Span(text="Body paragraph [1].", bbox=Rect(x0=35.0, y0=65.0, x1=320.0, y1=95.0), size=10.0)],
        style=BlockStyle(font_size=10.0),
        translatable=True,
    )
    doc = Document(
        job_id="links-check",
        pages=[
            Page(index=0, width=400, height=300, kind=PageKind.NATIVE, blocks=[blk]),
            Page(index=1, width=400, height=300, kind=PageKind.NATIVE, blocks=[]),
        ],
    )
    seg = Segment(
        id="s0",
        job_id="links-check",
        block_ids=["p0-b0"],
        source="Body paragraph [1].",
        target="正文段落[1]。",
        status=SegmentStatus.DONE,
    )
    make_background(orig_pdf, [blk], bg_pdf)
    overflow = export_pdf_to_path(orig_pdf, bg_pdf, doc, [seg], mode="mono", out=out_mono)
    assert overflow == []

    with pymupdf.open(out_mono) as mono:
        page = mono[0]
        links = page.get_links()
        assert all(lk.get("nameddest") != "cite.missing" for lk in links)
        assert any(lk.get("kind") == pymupdf.LINK_URI and lk.get("uri") == "https://example.org" for lk in links)
        (goto,) = [lk for lk in links if lk.get("kind") == pymupdf.LINK_GOTO]
        (translated_anchor,) = page.search_for("[1]")
        assert goto["page"] == 1
        assert goto["from"].intersects(translated_anchor)


def test_frequent_candidates_filters_cross_discipline_generic_words_without_dropping_domain_terms() -> None:
    generics = (
        "input. output. value. cost. score. step. time. size. rate. number. case. type. level. way. part. task. point."
    )
    texts = (
        [generics] * 10
        + ["input sequence and training cost drive dropout regularization."] * 5
        + ["quantum field. gauge group. state. kernel. ring. Field. Group. State. Kernel. Ring."] * 5
    )
    got = frequent_candidates(texts)
    for generic in ("input", "output", "value", "cost", "score", "step", "size", "rate", "number", "task", "point"):
        assert generic not in got
    assert "dropout" in got
    assert "input sequence" in got and "training cost" in got
    for domain_word in ("field", "group", "state", "kernel", "ring"):
        assert domain_word in got


def test_normalize_terms_counts_component_words_only_outside_selected_phrases() -> None:
    terms = {"output gap": "产出缺口", "gap estimate": "缺口估值", "gap": "差距", "field": "域"}
    body = ["Output gaps. The output gap estimate differs."] * 5 + ["A gap remains."] * 4 + ["A field."]
    expected = {"Output gaps": "产出缺口", "gap estimate": "缺口估值", "field": "域"}
    assert normalize_terms(terms, body) == expected
    assert normalize_terms(terms, [*body, "Gaps remain."]) == {**expected, "gap": "差距"}
    assert normalize_terms({"gap": "差距"}, body) == {"gap": "差距"}


def test_prompt_and_extract_prompt_include_general_fidelity_rules() -> None:
    assert PROMPT_VERSION == "v10"
    assert "长句衔接" in RULES and "显式补出主语" in RULES
    assert "by a factor of k" in RULES and "magnitude" in RULES
    assert "降至原来的 1/N" in RULES and "「降低 N 倍」" in RULES and "「1/N×」" in RULES
    assert "避重与避撞车" in RULES and "动宾结构自然化" in RULES
    assert "并列不定式" in RULES and "接受者是这些动作的主语" in RULES
    assert "over 与 on" in RULES and "区分两种关系" in RULES
    assert "段末停在 of、over、on" in RULES and "推断或编造补语" in RULES
    assert "state-of-the-art" in EXTRACT_PROMPT
    assert "学界通行保留英文原词的技术名" in EXTRACT_PROMPT
