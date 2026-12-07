"""用 PyMuPDF 提取字符级坐标与样式（S4：PyMuPDF 的坐标与 MinerU layout.json 一致）。"""

import re
from pathlib import Path
from statistics import median
from typing import Any, cast

import pymupdf
from pymupdf.mupdf import fz_unicode_from_glyph_name

from pdftr.domain.chars import Char, CharPage
from pdftr.domain.geometry import Rect
from pdftr.domain.ir import PageKind
from pdftr.domain.layout import LayoutLine, LayoutSpan
from pdftr.domain.text import ILLEGAL_CONTROL
from pdftr.extraction.classify import classify, image_coverage, invisible_ratio, visible_image_rects
from pdftr.pdf_geometry import rect_coords

_FLAG_ITALIC = 1 << 1
_FLAG_BOLD = 1 << 4
# Medium 是常规字重（项目生成的黑体文件也使用这个名字），不能按粗体处理。
_BOLD_NAMES = ("Bold", "Black", "Heavy", "Semibold", "SemiBold")
# TeX-matha 的 ≉ 可能沿用旧字形名 /ff，被 PDF ToUnicode 误标为 U+FB00。
_MATH_CHAR_MAP = {"tex-matha10": {"ﬀ": "≉"}}
# MathTime 的斜体大写 Γ 使用专有字形名。
_GLYPH_ALIASES = {"mtmi": {"Gamma1": "Gamma"}}
_ENCODING_TOKENS = re.compile(r"/[^/\s\[\]]+|[0-9]+")
# Adobe Symbol 的私用区编码保留了原始单字节代码。
_SYMBOL_GREEK = {
    **dict(zip(map(chr, range(0xF041, 0xF05B)), "ΑΒΧΔΕΦΓΗΙϑΚΛΜΝΟΠΘΡΣΤΥςΩΞΨΖ", strict=True)),
    **dict(zip(map(chr, range(0xF061, 0xF07B)), "αβχδεφγηιϕκλμνοπθρστυϖωξψζ", strict=True)),
}


def _font_is_bold(font: str) -> bool:
    """按字体名补充 PyMuPDF 可能漏报的粗体标记。"""
    normalized = font.lower()
    return any(name.lower() in normalized for name in _BOLD_NAMES)


def _font_is_italic(font: str) -> bool:
    """按字体名补充 PyMuPDF 可能漏报的斜体标记。"""
    normalized = font.lower()
    return "italic" in normalized or "oblique" in normalized


def extract(pdf: Path) -> list[CharPage]:
    pages: list[CharPage] = []
    digits_by_font: dict[int, dict[int, str]] = {}
    with pymupdf.open(pdf) as doc:
        for page in doc:
            pages.append(_page(page, digits_by_font))
    return pages


def _vector_swatches(page: pymupdf.Page) -> list[Rect]:
    """提取可能成对出现的图例短线和色块，保留与文字同坐标系的边界。"""
    swatches = []
    rotation = page.rotation_matrix if page.rotation else None
    for path in page.get_cdrawings() or ():
        items = path["items"]
        if len(items) != 1:
            continue
        box = path["rect"]
        rect = Rect.of(rect_coords(pymupdf.Rect(box) * rotation) if rotation is not None else box)
        if 4 <= rect.width <= 72 and (
            (items[0][0] == "l" and path.get("color") is not None and rect.height <= 0.75)
            or (items[0][0] in {"re", "qu"} and path.get("fill") is not None and 1.5 <= rect.height <= 16)
        ):
            swatches.append(rect)
    return swatches


def _control_glyphs(page: pymupdf.Page, font: str) -> dict[str, str]:
    """ToUnicode 漏映射时，按当前字体资源的字形名找回被提取为控制码的字符。"""
    doc = page.parent
    if doc is None:
        return {}
    maps: list[dict[str, str]] = []
    aliases = _GLYPH_ALIASES.get(font, {})
    for xref, _, _, base, *_ in page.get_fonts():
        if not xref or base.split("+", 1)[-1].lower() != font:
            continue
        mapping: dict[str, str] = {}
        kind, differences = doc.xref_get_key(xref, "Encoding/Differences")
        if kind == "array":
            code = 256
            for token in _ENCODING_TOKENS.findall(differences):
                if not token.startswith("/"):
                    code = int(token) if len(token) <= 3 else 256
                    continue
                if code < 32 and ILLEGAL_CONTROL.fullmatch(chr(code)):
                    glyph = token[1:]
                    unicode_value = fz_unicode_from_glyph_name(aliases.get(glyph, glyph))
                    if 0 <= unicode_value <= 0x10FFFF:
                        value = chr(unicode_value)
                        if value.isprintable() and value != "\ufffd":
                            mapping[chr(code)] = value
                code += 1
        maps.append(mapping)
    if not maps:
        return {}
    # rawdict 省略字体子集前缀。同名资源有歧义时保留未知字形。
    first, *others = maps
    return {c: value for c, value in first.items() if all(m.get(c) == value for m in others)}


def _scan_ocr_lines(chars: list[Char]) -> list[LayoutLine]:
    """压缩扫描页的隐形文字，按基线归并被 OCR 拆开的单词，留下明显列间距。"""
    horizontal = [ch for ch in chars if ch.upright]
    if not (sizes := [ch.size for ch in horizontal if ch.c.strip()]):
        return []
    size = median(sizes)
    tokens = re.findall(r"[A-Za-z]+", "".join(ch.c for ch in horizontal))
    spaced_letters = 4 * sum(len(word) == 1 and word not in ("a", "A", "I") for word in tokens) > len(tokens)

    def baseline(ch: Char) -> float:
        return ch.origin_y if ch.origin_y is not None else ch.bbox.center[1]

    rows: list[list[Char]] = []
    for ch in sorted(horizontal, key=baseline):
        if not rows or baseline(ch) - baseline(rows[-1][0]) > 0.48 * size:
            rows.append([])
        rows[-1].append(ch)
    result = []
    for row in rows:
        spans: list[LayoutSpan] = []
        run: list[Char] = []
        text: list[str] = []
        space = False
        for ch in sorted(row, key=lambda c: c.bbox.x0):
            if not ch.c.strip():
                space = True
                continue
            if run:
                prev = run[-1]
                gap = ch.bbox.x0 - prev.bbox.x1
                if gap > 2.75 * size:
                    spans.append(_ocr_span(run, text))
                    run, text = [], []
                elif gap >= 0.45 * size or (not spaced_letters and (space or ch.line != prev.line)):
                    text.append(" ")
            run.append(ch)
            text.append(ch.c)
            space = False
        if run:
            spans.append(_ocr_span(run, text))
        if spans:
            result.append(LayoutLine(bbox=_bounds([span.bbox for span in spans]), spans=spans))
    return result


def _bounds(boxes: list[Rect]) -> Rect:
    return Rect(
        x0=min(box.x0 for box in boxes),
        y0=min(box.y0 for box in boxes),
        x1=max(box.x1 for box in boxes),
        y1=max(box.y1 for box in boxes),
    )


def _ocr_span(chars: list[Char], text: list[str]) -> LayoutSpan:
    return LayoutSpan(kind="text", content="".join(text), bbox=_bounds([ch.bbox for ch in chars]), located=False)


def _encoded_digits(
    page: pymupdf.Page, fonts: set[str], cache: dict[int, dict[int, str]]
) -> dict[tuple[str, tuple[float, float]], str]:
    """ToUnicode 将有墨迹的 CID 数字映射为空格时，用内嵌字体 cmap 和原位 GID 还原。"""
    doc = page.parent
    if not fonts or doc is None:
        return {}
    xrefs: dict[str, set[int]] = {}
    for xref, _, subtype, base, *_ in page.get_fonts():
        name = base.split("+", 1)[-1]
        if name in fonts and subtype == "Type0":
            xrefs.setdefault(name, set()).add(xref)
    maps = {}
    for name, refs in xrefs.items():
        if len(refs) != 1:
            continue
        (xref,) = refs
        if xref not in cache:
            cache[xref] = {}
            if data := doc.extract_font(xref)[3]:
                try:
                    font = pymupdf.Font(fontbuffer=data)
                except (ValueError, RuntimeError):
                    continue
                pairs = [(font.has_glyph(ord(digit)), digit) for digit in "0123456789"]
                cache[xref] = {gid: digit for gid, digit in pairs if gid and sum(g == gid for g, _ in pairs) == 1}
        if cache[xref]:
            maps[name] = cache[xref]
    if not maps:
        return {}
    return {
        (span["font"], origin): digit
        for span in page.get_texttrace()
        if span["font"] in maps and span["type"] in (0, 1)
        for code, gid, origin, _ in span["chars"]
        if code == 32 and (digit := maps[span["font"]].get(gid))
    }


def _page(page: pymupdf.Page, digits_by_font: dict[int, dict[int, str]] | None = None) -> CharPage:
    chars: list[Char] = []
    control_maps: dict[str, dict[str, str]] = {}
    line_no = 0
    # PyMuPDF 的类型声明把 get_text 的返回值标成 str，"rawdict" 模式实际返回 dict
    raw = cast(dict[str, Any], page.get_text("rawdict"))
    ambiguous_fonts = {
        span["font"]
        for block in raw["blocks"]
        for line in block.get("lines", [])
        for span in line["spans"]
        if sum(ch["c"] == " " and not ch.get("synthetic") for ch in span["chars"]) >= 2
    }
    digits = _encoded_digits(page, ambiguous_fonts, {} if digits_by_font is None else digits_by_font)
    rotation = page.rotation_matrix if page.rotation else None
    for block in raw["blocks"]:
        for line in block.get("lines", []):
            dx, dy = line.get("dir", (1.0, 0.0))
            if rotation is not None:
                dx, dy = dx * rotation.a + dy * rotation.c, dx * rotation.b + dy * rotation.d
            upright = abs(dx - 1) < 0.01 and abs(dy) < 0.01
            for span in line["spans"]:
                font = span["font"]
                normalized_font = font.lower()
                bold = bool(span["flags"] & _FLAG_BOLD) or _font_is_bold(font)
                italic = bool(span["flags"] & _FLAG_ITALIC) or _font_is_italic(normalized_font)
                char_map = _MATH_CHAR_MAP.get(normalized_font, {})
                for ch in span["chars"]:
                    value: str = ch["c"]
                    if value == " " and not ch.get("synthetic"):
                        value = digits.get((font, ch["origin"]), value)
                    elif normalized_font == "symbol":
                        value = _SYMBOL_GREEK.get(value, value)
                    if ILLEGAL_CONTROL.fullmatch(value):
                        if normalized_font not in control_maps:
                            control_maps[normalized_font] = _control_glyphs(page, normalized_font)
                        value = control_maps[normalized_font].get(value, "\ufffd")
                    origin = ch.get("origin") or span.get("origin")
                    box = ch["bbox"]
                    if rotation is not None:
                        box = rect_coords(pymupdf.Rect(box) * rotation)
                        if origin is not None:
                            origin = pymupdf.Point(origin) * rotation
                    chars.append(
                        Char(
                            c=char_map.get(value, value),
                            bbox=Rect.of(box),
                            font=font,
                            size=span["size"],
                            color=span["color"],
                            bold=bold,
                            italic=italic,
                            line=line_no,
                            upright=upright,
                            origin_y=origin[1] if origin is not None else None,
                        )
                    )
            line_no += 1
    rect = page.rect
    images = visible_image_rects(page)
    coverage = image_coverage(page, images)
    kind = classify(chars, coverage, invisible_ratio(page))
    return CharPage(
        index=page.number or 0,
        width=rect.width,
        height=rect.height,
        rotation=page.rotation,
        kind=kind,
        has_images=coverage > 0,
        chars=[] if kind is PageKind.SCANNED else chars,
        ocr_lines=_scan_ocr_lines(chars) if kind is PageKind.SCANNED else [],
        vector_swatches=_vector_swatches(page) if kind is PageKind.NATIVE else [],
        image_rects=images if kind is PageKind.NATIVE else [],
    )


def page_count(pdf: Path | bytes) -> int:
    """打开失败（不是 PDF、已加密等）时抛 ValueError。"""
    try:
        with (
            pymupdf.open(stream=pdf, filetype="pdf")
            if isinstance(pdf, bytes)
            else pymupdf.open(pdf, filetype="pdf") as doc
        ):
            if doc.needs_pass:
                raise ValueError("PDF 已加密，请先移除密码")
            return len(doc)
    except (pymupdf.FileDataError, RuntimeError):
        # PyMuPDF 打开坏文件时，异常栈持有原生文件句柄。先退出异常处理，Windows 才能删除临时文件。
        invalid_pdf = ValueError("无法打开文件，请确认是有效的 PDF")
    raise invalid_pdf
