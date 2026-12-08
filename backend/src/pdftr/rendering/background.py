"""去字背景页与公式裁剪图（S5/S5b 验证）。

背景页：只删要翻译的块里的文字，以及完全落在这些块里的线条（行内公式的分数线、根号）；
图片、表格线、独立公式、页眉页码都保留。阅读器在背景页上叠加译文。
"""

import math
from collections import Counter, defaultdict, deque
from collections.abc import Collection, Iterable, Sequence
from math import ceil, floor
from pathlib import Path
from statistics import median
from typing import NamedTuple

import pymupdf

from pdftr.domain.geometry import Rect
from pdftr.domain.ir import Block, BlockType
from pdftr.pdf_geometry import named_destination_point, pdf_cropbox, rect_coords
from pdftr.rendering.artifacts import pdf_destination

SHRINK = 0.5  # 块框略收缩，避免误删相邻的公式字符（S5）
COVER_PAD = 1.0  # 扫描页盖住原文的矩形向外扩一点：解析器的块框紧贴字形，字的边缘会露出来

# PyMuPDF 运行时有这些常量，但类型声明里没有；取值见官方文档 Page.apply_redactions
_IMAGE_NONE = getattr(pymupdf, "PDF_REDACT_IMAGE_NONE", 0)
_IMAGE_REMOVE = getattr(pymupdf, "PDF_REDACT_IMAGE_REMOVE", 1)
_LINE_ART_REMOVE_IF_COVERED = getattr(pymupdf, "PDF_REDACT_LINE_ART_REMOVE_IF_COVERED", 1)
_TEXT_REMOVE = getattr(pymupdf, "PDF_REDACT_TEXT_REMOVE", 0)
_TEXT_NONE = getattr(pymupdf, "PDF_REDACT_TEXT_NONE", 1)
_LINE_ART_NONE = getattr(pymupdf, "PDF_REDACT_LINE_ART_NONE", 0)


def _label_band(r: Rect) -> Rect:
    """图内标签只删中间一条窄带：字框按字体上下边界计算，比字形高，图里上下相邻的刻度数字
    （如坐标轴标题正上方的刻度）字框会伸进标签的范围；MuPDF 删除所有字框与删除区域相交的字，会把它们一起删掉。"""
    band = r.height * 0.3
    return Rect(x0=r.x0 + SHRINK, y0=r.y0 + band, x1=r.x1 - SHRINK, y1=r.y1 - band)


def paper_color(page: pymupdf.Page, rect: pymupdf.Rect) -> tuple[float, float, float]:
    """块里纸张的颜色：文字只是少数深色像素，取较亮的 60% 像素的中位数（纸张发黄、发灰也能跟上）。"""
    pix = page.get_pixmap(clip=rect, dpi=36, colorspace=pymupdf.csRGB, alpha=False)
    data, n = pix.samples, pix.n
    pixels = sorted(
        (data[i : i + 3] for i in range(0, len(data) - 2, n)), key=lambda p: p[0] * 299 + p[1] * 587 + p[2] * 114
    )
    if not pixels:
        return (1.0, 1.0, 1.0)
    bright = pixels[len(pixels) * 2 // 5 :]
    r, g, b = bright[len(bright) // 2]
    return (r / 255, g / 255, b / 255)


class _Glyph(NamedTuple):
    bbox: Rect
    text: str
    origin: tuple[float, float]


def _native_glyph_rows(
    page: pymupdf.Page, clip: pymupdf.Rect | None = None, *, tight: bool = False
) -> Iterable[list[_Glyph]]:
    flags = pymupdf.TEXTFLAGS_RAWDICT & ~pymupdf.TEXT_PRESERVE_IMAGES
    if tight:
        flags |= pymupdf.TEXT_ACCURATE_BBOXES
    rotation = page.rotation_matrix if page.rotation else None
    native_clip = clip * page.derotation_matrix if clip is not None and rotation is not None else clip
    text = page.get_textpage(clip=native_clip, flags=flags)
    for block in text.extractRAWDICT()["blocks"]:
        for line in block.get("lines", []):
            items = []
            for span in line["spans"]:
                for ch in span["chars"]:
                    if not ch["c"].strip():
                        continue
                    box, origin = ch["bbox"], ch["origin"]
                    if rotation is not None:
                        box = rect_coords(pymupdf.Rect(box) * rotation)
                        point = pymupdf.Point(origin) * rotation
                        origin = (point.x, point.y)
                    items.append(_Glyph(Rect.of(box), ch["c"], origin))
            dx, dy = line["dir"]
            if rotation is not None:
                dy = dx * rotation.b + dy * rotation.d
            if items and abs(dy) < 0.01:
                yield items
            else:
                yield from ([item] for item in items)


def _glyph_rows_with_text(page: pymupdf.Page, clip: pymupdf.Rect | None = None) -> Iterable[list[tuple[Rect, str]]]:
    for row in _native_glyph_rows(page, clip):
        yield [(glyph.bbox, glyph.text) for glyph in row]


def _glyph_rows(page: pymupdf.Page, clip: pymupdf.Rect | None = None) -> Iterable[list[Rect]]:
    for row in _glyph_rows_with_text(page, clip):
        yield [box for box, _ in row]


def _safe_body_rects(page: pymupdf.Page, rects: list[Rect], formulas: Sequence[Rect] = ()) -> list[Rect]:
    # 从每个待擦框减掉保留公式和外部字框的交集，保留同一行其余位置的擦除面积。
    all_rects = list(rects)
    guards = list(formulas)
    for row in _glyph_rows_with_text(page):
        # 紧邻行的下标中心有时也伸进了下一正文块，归属时同时核对原生行的位置；√ 顶部高出块框时一并纳入去字区。
        row_y = median(box.center[1] for box, _ in row)
        for glyph, ch in row:
            x, y = glyph.center
            if any(f.contains_point(x, y) for f in formulas):
                # MuPDF 只要碰到字体框就删字，即使下标框伸出了公式框。
                guards.append(glyph)
                continue
            if any(r.y0 <= row_y <= r.y1 and r.contains_point(x, y) for r in rects):
                continue
            if ch == "√" and any(
                r.x0 - 1.0 <= x <= r.x1 + 1.0 and glyph.y1 > r.y0 + 1.0 and glyph.y0 < r.y1 for r in rects
            ):
                all_rects.append(glyph.shrink(-0.2))
                continue
            guards.append(glyph)
    pieces = [[r] for r in all_rects]
    for glyph in guards:
        # 极窄的字形和零宽组合符也要避开，且浮点坐标写回 PDF 后仍要分离。
        guard = glyph.shrink(-0.01)
        for i, r in enumerate(all_rects):
            if not r.intersection(guard):
                continue
            kept = []
            for piece in pieces[i]:
                cut = piece.intersection(guard)
                if cut is None:
                    kept.append(piece)
                    continue
                for part in (
                    (piece.x0, piece.y0, piece.x1, cut.y0),
                    (piece.x0, cut.y1, piece.x1, piece.y1),
                    (piece.x0, cut.y0, cut.x0, cut.y1),
                    (cut.x1, cut.y0, piece.x1, cut.y1),
                ):
                    if part[0] < part[2] and part[1] < part[3]:
                        kept.append(Rect.of(part))
            pieces[i] = kept
    return [piece for group in pieces for piece in group]


def _raster_text_rects(page: pymupdf.Page, spans: Sequence[tuple[Rect, float]]) -> list[pymupdf.Rect]:
    """在原生页中找与 OCR 文字行重合的独立二值图，保留图表和页面底纹。"""
    images = [(info, pymupdf.Rect(info["bbox"])) for info in page.get_image_info()]
    candidates = [
        rect
        for i, (info, rect) in enumerate(images)
        if info["bpc"] == info["colorspace"] == 1
        and rect.width >= 4 * rect.height > 0
        and not any(i != j and rect.intersects(other) for j, (_, other) in enumerate(images))
        and any(
            rect.height <= 1.5 * size
            and abs(rect.x0 - box.x0) <= 0.5 * size
            and abs(rect.y0 - box.y0) <= 0.4 * size and abs(rect.y1 - box.y1) <= 0.4 * size
            and 0.75 * rect.width <= box.width <= 1.15 * rect.width
            for box, size in spans
        )
    ]  # fmt: skip
    if not candidates:
        return []
    native = [pymupdf.Point(*box.center) for row in _glyph_rows(page) for box in row]
    return [rect for rect in candidates if not any(point in rect for point in native)]


def _crop_to_media(page: pymupdf.Page) -> None:
    media = page.mediabox
    crop = pymupdf.Rect(media.x0, 0, media.x1, media.height)
    if page.cropbox != crop:
        # set_mediabox 删除本页的裁切框，父节点上的 CropBox 仍可能被继承。
        page.set_cropbox(crop)


def _normalize_page(doc: pymupdf.Document, index: int) -> pymupdf.Page:
    page = doc[index]
    if not page.rotation:
        return page
    crop = pdf_cropbox(page)
    if crop != page.mediabox:
        # remove_rotation 以 MediaBox 重建页框，先保留有效裁切范围。
        page.set_mediabox(crop)
    _crop_to_media(page)
    page.remove_rotation()
    _crop_to_media(page)
    page.wrap_contents()
    return doc.reload_page(page)


def _normalize_rotations(doc: pymupdf.Document) -> None:
    rotated = [i for i in range(len(doc)) if doc[i].rotation]
    if not rotated:
        return
    targets = set(rotated)
    destinations = [(link.get("page"), link) for page in doc for link in page.get_links()]
    destinations.extend((page_no - 1, dest) for _, _, page_no, dest in doc.get_toc(simple=False))
    saved = []
    for index, dest in destinations:
        if index not in targets or dest.get("kind") not in (pymupdf.LINK_GOTO, pymupdf.LINK_NAMED):
            continue
        point, xref = dest.get("to"), dest.get("xref", 0)
        if isinstance(point, pymupdf.Point) and xref > 0:
            if dest["kind"] == pymupdf.LINK_NAMED:
                point = named_destination_point(doc[index], point)
            saved.append((xref, index, point, dest.get("zoom") or 0))

    for index in rotated:
        _normalize_page(doc, index)

    for xref, index, point, zoom in saved:
        # 热区由 remove_rotation 原位保留。原目标的 PDF 坐标需按新页框重写。
        page = doc[index]
        pos = point * ~pymupdf.Matrix(page.transformation_matrix)
        target = f"[{page.xref} 0 R /XYZ {pos.x:.6f} {pos.y:.6f} {zoom:.6f}]"
        if doc.xref_get_key(xref, "Dest")[0] != "null":
            doc.xref_set_key(xref, "Dest", target)
        else:
            doc.xref_set_key(xref, "A", f"<</S/GoTo/D {target}>>")


def make_background(
    pdf: Path,
    blocks: Iterable[Block],
    out: Path,
    scanned: set[int] | None = None,
    translated_ids: Collection[str] | None = None,
) -> int:
    """返回实际去字的块数。传入完整 IR 时由 translated_ids 指定需要去字的块。

    图里的文字只删文字、不碰任何线条（坐标轴、刻度、连线紧挨着标签），所以与正文分两轮去字。
    scanned：扫描页（原文在图片里删不掉）：先删掉隐形 OCR 文字，再用纸张颜色的矩形盖住原文。
    """
    scanned = scanned or set()
    by_page: dict[int, list[Rect]] = defaultdict(list)
    overflows: dict[int, list[Rect]] = defaultdict(list)
    labels: dict[int, list[Rect]] = defaultdict(list)
    text_rows: dict[int, list[tuple[Rect, float]]] = defaultdict(list)
    protected_formulas: dict[int, list[Rect]] = defaultdict(list)
    for b in blocks:
        if b.type is BlockType.FORMULA:
            protected_formulas[b.page].append(b.bbox)
            continue
        if translated_ids is not None and b.id not in translated_ids:
            protected_formulas[b.page].extend(f.bbox for f in b.formulas if f.located)
            continue
        if b.type is BlockType.FIGURE_TEXT:
            labels[b.page].append(_label_band(b.bbox))
        else:
            shrunk = b.bbox.shrink(SHRINK)
            if b.type is BlockType.FOOTNOTE and b.page not in scanned and b.spans:
                # 解析块框可能包进脚注分隔线。实际行框上方的空白不属于脚注正文。
                text_top = min(span.bbox.y0 for span in b.spans)
                if shrunk.y0 < text_top < shrunk.y1:
                    shrunk = shrunk.model_copy(update={"y0": text_top})
            by_page[b.page].append(shrunk)
            for f in b.formulas:
                if (
                    f.located
                    and f.bbox.area > 0
                    and (
                        f.bbox.x0 < shrunk.x0 or f.bbox.y0 < shrunk.y0 or f.bbox.x1 > shrunk.x1 or f.bbox.y1 > shrunk.y1
                    )
                ):
                    overflows[b.page].append(f.bbox)
            for span in b.spans:
                if span.kind == "text" and sum(c.isalpha() for c in span.text) >= 4 and b.page not in scanned:
                    text_rows[b.page].append((span.bbox, span.size))
                if span.bbox.x1 > b.bbox.x1 and span.bbox.height > 0:
                    overflows[b.page].append(
                        Rect(x0=b.bbox.x1 - 1.0, y0=span.bbox.y0, x1=span.bbox.x1 + 0.5, y1=span.bbox.y1)
                    )
    with pdf_destination(out) as tmp, pymupdf.open(pdf) as doc:
        _normalize_rotations(doc)
        for page_no in sorted(set(by_page) | set(labels)):
            if page_no >= len(doc):
                continue
            page = doc[page_no]
            covers = []
            if page_no in scanned:  # 先在原图上取好纸色，再改动页面
                for r in by_page[page_no]:
                    box = pymupdf.Rect(r.x0 - COVER_PAD, r.y0 - COVER_PAD, r.x1 + COVER_PAD, r.y1 + COVER_PAD)
                    covers.append((box & page.rect, paper_color(page, box & page.rect)))
            body_rects = [*by_page[page_no], *overflows[page_no]]
            label_rects = labels[page_no]
            formulas = protected_formulas[page_no]
            if page_no not in scanned:
                if body_rects:
                    body_rects = _safe_body_rects(page, body_rects, formulas)
                if label_rects and formulas:
                    label_rects = _safe_body_rects(page, label_rects, formulas)
            raster_text = _raster_text_rects(page, text_rows[page_no]) if text_rows[page_no] else []
            for rects, graphics in ((label_rects, _LINE_ART_NONE), (body_rects, _LINE_ART_REMOVE_IF_COVERED)):
                if not rects:
                    continue
                for r in rects:
                    clip = pymupdf.Rect(r.x0, r.y0, r.x1, r.y1) & page.rect
                    if not clip.is_empty:
                        # 电子版有自己的纸色和底纹，去字时直接露出背景。扫描页另行覆盖原图。
                        page.add_redact_annot(clip, fill=(), cross_out=False)
                page.apply_redactions(images=_IMAGE_NONE, graphics=graphics, text=_TEXT_REMOVE)
            if raster_text:
                for rect in raster_text:
                    page.add_redact_annot(rect, fill=(), cross_out=False)
                page.apply_redactions(images=_IMAGE_REMOVE, graphics=_LINE_ART_NONE, text=_TEXT_NONE)
            for box, color in covers:
                page.draw_rect(box, color=None, fill=color, overlay=True)
        doc.save(tmp, garbage=3, deflate=True)
    return sum(len(v) for v in by_page.values()) + sum(len(v) for v in labels.values())


def _trim_formula_edges(
    pix: pymupdf.Pixmap, zoom: float, protected_rows: Sequence[tuple[int, int]] = ()
) -> pymupdf.Pixmap:
    """按垂直墨迹连通带清除贴边且与主体隔开一段空白的邻行残影，保留公式底边的基线参照。"""
    data, stride, height = pix.samples, pix.stride, pix.height
    if height <= 2:
        return pix

    def row_ink(y: int) -> int:
        row = data[y * stride : (y + 1) * stride]
        # RGBA 为预乘透明度的颜色，透明与接近白色的像素不算墨迹。
        return sum(
            1
            for r, g, b, a in zip(row[0::4], row[1::4], row[2::4], row[3::4], strict=True)
            if a >= 32 and a - min(r, g, b) >= 24
        )

    counts = [row_ink(y) for y in range(height)]
    merge_gap = max(2, round(0.5 * zoom))
    runs: list[tuple[int, int, int]] = []  # (y0, y1_exclusive, ink_pixels)
    y = 0
    while y < height:
        if not counts[y]:
            y += 1
            continue
        start = y
        ink_sum = 0
        while y < height and counts[y]:
            ink_sum += counts[y]
            y += 1
        if runs and start - runs[-1][1] < merge_gap:
            prev_y0, _, prev_ink = runs[-1]
            runs[-1] = (prev_y0, y, prev_ink + ink_sum)
        else:
            runs.append((start, y, ink_sum))

    if len(runs) < 2:
        return pix

    main_idx = max(range(len(runs)), key=lambda i: (runs[i][1] - runs[i][0], runs[i][2]))
    main_h = runs[main_idx][1] - runs[main_idx][0]
    # 合法数学符号笔画（≤/≥ 底横线、\tilde/\bar 重音）内部空白在 4x 下 <= 5px，跨行残影缝隙 >= 6px。
    min_gap = max(5, round(1.4 * zoom))
    strong_gap = max(6, round(1.5 * zoom))
    narrow_band = min(int(2.0 * zoom), height // 4)
    thin_bar_h = max(3, round(1.0 * zoom))

    def is_fraction_like(edge_idx: int, neighbor_idx: int) -> bool:
        if len(runs) < 3:
            return False
        nb_y0, nb_y1, _ = runs[neighbor_idx]
        if nb_y1 - nb_y0 > thin_bar_h:
            return False
        other_idx = neighbor_idx + (1 if neighbor_idx > edge_idx else -1)
        if not 0 <= other_idx < len(runs):
            return False
        edge_h = runs[edge_idx][1] - runs[edge_idx][0]
        other_h = runs[other_idx][1] - runs[other_idx][0]
        return min(edge_h, other_h) >= 0.4 * max(edge_h, other_h)

    def should_trim_edge(edge_idx: int, *, is_top: bool) -> bool:
        y0, y1, _ = runs[edge_idx]
        if any(y0 < end and y1 > start for start, end in protected_rows):
            return False
        edge_h = y1 - y0
        if is_top:
            if y0 > 1 or main_idx == 0:
                return False
            sep = runs[1][0] - y1
            touches_border = y0 == 0
            if is_fraction_like(0, 1):
                return False
        else:
            if y1 < height - 1 or main_idx == len(runs) - 1:
                return False
            sep = y0 - runs[-2][1]
            touches_border = y1 == height
            if is_fraction_like(len(runs) - 1, len(runs) - 2):
                return False
        if narrow_band and edge_h <= narrow_band and sep >= min_gap and touches_border:
            return True
        return (
            sep >= min_gap
            and edge_h < 0.7 * main_h
            and edge_h <= int(0.42 * height)
            and (touches_border or sep >= strong_gap)
        )

    top = runs[0][1] if should_trim_edge(0, is_top=True) else 0
    bottom = height - runs[-1][0] if should_trim_edge(len(runs) - 1, is_top=False) else 0
    if not (top or bottom) or top + bottom >= height or not any(counts[top : height - bottom]):
        return pix
    # 排版以图片底边对齐基线，底部残影行只清透明度并保留高度。
    kept = data[top * stride : (height - bottom) * stride]
    return pymupdf.Pixmap(pymupdf.csRGB, pix.width, height - top, kept + bytes(bottom * stride), True)


def _strip_neighbor_ink(
    pix: pymupdf.Pixmap,
    clip: pymupdf.Rect,
    ext_glyphs: Sequence[tuple[str, pymupdf.Rect]],
    zoom: float,
    *,
    protected: Sequence[pymupdf.Rect] = (),
) -> pymupdf.Pixmap:
    """按 2D 外部邻字侵入区域清除贴边连通残墨分量，保留公式主体与独立小笔画。"""
    w, h = pix.width, pix.height
    if not ext_glyphs or w <= 2 or h <= 2 or clip.width <= 0 or clip.height <= 0:
        return pix
    data, stride = pix.samples, pix.stride
    # clip 在缩放后向外取整。用设备坐标投影，保留裁剪框外侧被采样的像素列或行。
    raster = (clip * pymupdf.Matrix(zoom, zoom)).irect

    def pixel_box(rect: pymupdf.Rect, pad: float = 0.0) -> tuple[int, int, int, int]:
        return (
            floor((rect.x0 - pad) * zoom) - raster.x0,
            floor((rect.y0 - pad) * zoom) - raster.y0,
            ceil((rect.x1 + pad) * zoom) - raster.x0 - 1,
            ceil((rect.y1 + pad) * zoom) - raster.y0 - 1,
        )

    side_boxes: dict[str, list[tuple[int, int, int, int]]] = {"top": [], "bottom": [], "left": [], "right": []}
    for side, rect in ext_glyphs:
        gx0, gy0, gx1, gy1 = pixel_box(rect, 0.6)
        if gx1 < 0 or gx0 >= w or gy1 < 0 or gy0 >= h:
            continue
        side_boxes[side].append((max(0, gx0), max(0, gy0), min(w - 1, gx1), min(h - 1, gy1)))
    if not any(side_boxes.values()):
        return pix
    guards = [pixel_box(rect) for rect in protected]

    def is_ink(x: int, y: int, contrast: int = 12) -> bool:
        idx = y * stride + x * 4
        r, g, b, a = data[idx], data[idx + 1], data[idx + 2], data[idx + 3]
        return a - min(r, g, b) >= contrast

    v_depth = min(max(4, round(1.8 * zoom)), max(1, int(0.35 * h)))
    h_depth = min(max(5, round(1.6 * zoom)), max(1, int(0.25 * w)))
    cleared: set[tuple[int, int]] = set()
    neighbors = ((-1, -1), (0, -1), (1, -1), (-1, 0), (1, 0), (-1, 1), (0, 1), (1, 1))

    for side in ("top", "bottom", "left", "right"):
        boxes = side_boxes[side]
        if not boxes:
            continue
        seen: set[tuple[int, int]] = set()
        if side in ("top", "bottom"):
            by = 0 if side == "top" else h - 1
            seeds = [
                (x, by)
                for x in range(w)
                if (x, by) not in cleared
                and is_ink(x, by)
                and any(bx0 <= x <= bx1 and by0 <= by <= by1 for bx0, by0, bx1, by1 in boxes)
            ]
        else:
            bx = 0 if side == "left" else w - 1
            seeds = [
                (bx, y)
                for y in range(h)
                if (bx, y) not in cleared
                and is_ink(bx, y)
                and any(bx0 <= bx <= bx1 and by0 <= y <= by1 for bx0, by0, bx1, by1 in boxes)
            ]
        for seed in seeds:
            if seed in seen:
                continue
            comp: list[tuple[int, int]] = []
            queue = deque([seed])
            seen.add(seed)
            cx0 = cx1 = seed[0]
            cy0 = cy1 = seed[1]
            while queue:
                px, py = queue.popleft()
                comp.append((px, py))
                cx0, cx1 = min(cx0, px), max(cx1, px)
                cy0, cy1 = min(cy0, py), max(cy1, py)
                for dx, dy in neighbors:
                    nx, ny = px + dx, py + dy
                    if (
                        0 <= nx < w
                        and 0 <= ny < h
                        and (nx, ny) not in seen
                        and (nx, ny) not in cleared
                        and is_ink(nx, ny, 1)  # 连带清掉抗锯齿的浅色边缘
                    ):
                        seen.add((nx, ny))
                        queue.append((nx, ny))
            # 窄首尾符号可能整个落在邻字的抗锯齿余量内，连通分量只要碰到公式字框就保留。
            if any(cx0 <= x1 and cx1 >= x0 and cy0 <= y1 and cy1 >= y0 for x0, y0, x1, y1 in guards):
                continue
            if side == "top":
                safe = cy1 < v_depth and all(
                    any(bx0 - 1 <= px <= bx1 + 1 for bx0, _, bx1, _ in boxes) for px, _ in comp
                )
            elif side == "bottom":
                safe = (h - 1 - cy0) < v_depth and all(
                    any(bx0 - 1 <= px <= bx1 + 1 for bx0, _, bx1, _ in boxes) for px, _ in comp
                )
            elif side == "left":
                safe = cx1 < h_depth and all(
                    any(by0 - 1 <= py <= by1 + 1 for _, by0, _, by1 in boxes) for _, py in comp
                )
            else:
                safe = (w - 1 - cx0) < h_depth and all(
                    any(by0 - 1 <= py <= by1 + 1 for _, by0, _, by1 in boxes) for _, py in comp
                )
            if safe:
                cleared.update(comp)

    if not cleared:
        return pix
    buf = bytearray(data)
    for px, py in cleared:
        idx = py * stride + px * 4
        buf[idx : idx + 4] = b"\x00\x00\x00\x00"
    if stride == w * 4:
        return pymupdf.Pixmap(pymupdf.csRGB, w, h, bytes(buf), True)
    packed = b"".join(buf[y * stride : y * stride + w * 4] for y in range(h))
    return pymupdf.Pixmap(pymupdf.csRGB, w, h, packed, True)


def _formula_ink_guards(page: pymupdf.Page, search: pymupdf.Rect, protected: Sequence[_Glyph]) -> list[pymupdf.Rect]:
    if not protected:
        return []
    # 字体框用于认行。像素层用实际墨迹的上下限，免得下标字框里的空白护住下一行的笔尖。
    bounds: dict[tuple[str, tuple[float, float]], list[Rect]] = defaultdict(list)
    for row in _native_glyph_rows(page, search, tight=True):
        for glyph in row:
            if glyph.bbox.height > 0:
                bounds[glyph.text, glyph.origin].append(glyph.bbox)
    return [
        pymupdf.Rect(box.x0, box.y0, box.x1, box.y1)
        for glyph in protected
        for box in bounds.get((glyph.text, glyph.origin), [glyph.bbox])
    ]


def _retains_glyphs(remaining: Counter[_Glyph], protected: Sequence[_Glyph], *, normalized: bool) -> bool:
    if not normalized:
        return remaining >= Counter(protected)
    # 坐标矩阵和内容流重写会产生浮点舍入。逐字占位核对，仍拒绝任何可见位移。
    for glyph in protected:
        box = glyph.bbox
        match = next(
            (
                candidate
                for candidate, count in remaining.items()
                if count > 0
                and glyph.text == candidate.text
                and max(
                    abs(box.x0 - candidate.bbox.x0),
                    abs(box.y0 - candidate.bbox.y0),
                    abs(box.x1 - candidate.bbox.x1),
                    abs(box.y1 - candidate.bbox.y1),
                    abs(glyph.origin[0] - candidate.origin[0]),
                    abs(glyph.origin[1] - candidate.origin[1]),
                ) <= 0.001
            ),
            None,
        )  # fmt: skip
        if match is None:
            return False
        remaining[match] -= 1
    return True


def _formula_pixmap(
    page: pymupdf.Page,
    clip: pymupdf.Rect,
    zoom: float,
    redactions: Sequence[pymupdf.Rect],
    protected: Sequence[_Glyph],
    search: pymupdf.Rect,
) -> pymupdf.Pixmap:
    matrix = pymupdf.Matrix(zoom, zoom)
    page_no = page.number
    if redactions and page_no is not None:
        # 邻字与公式笔画相接时，从临时页移除整字。重写 TJ 有时会把后续字移位，必须核对公式字的位置。
        with pymupdf.open() as copy:
            copy.insert_pdf(page.parent, from_page=page_no, to_page=page_no, links=False, annots=False, widgets=False)
            clean = _normalize_page(copy, 0)
            for rect in redactions:
                clean.add_redact_annot(rect, fill=(), cross_out=False)
            clean.apply_redactions(images=_IMAGE_NONE, graphics=_LINE_ART_NONE, text=_TEXT_REMOVE)
            remaining = Counter(glyph for row in _native_glyph_rows(clean, search) for glyph in row)
            if _retains_glyphs(remaining, protected, normalized=bool(page.rotation)):
                return clean.get_pixmap(matrix=matrix, clip=clip, colorspace=pymupdf.csRGB, alpha=True)
    return page.get_pixmap(matrix=matrix, clip=clip, colorspace=pymupdf.csRGB, alpha=True)


def crop_formula(page: pymupdf.Page, bbox: Rect, zoom: float = 4.0) -> tuple[bytes, float, float] | None:
    """裁图及其实际宽高（pt），给边缘抗锯齿留水平 0.3pt、垂直 0.25pt。"""
    clip = pymupdf.Rect(bbox.x0 - 0.3, bbox.y0 - 0.25, bbox.x1 + 0.3, bbox.y1 + 0.25) & page.rect
    if clip.is_empty:
        return None
    # 只需检查同一行附近的字，查询框多留出字高，确保紧邻的完整字框可提取。
    margin = max(16.0, bbox.height)
    search = pymupdf.Rect(clip.x0 - margin, clip.y0 - margin, clip.x1 + margin, clip.y1 + margin)
    ext_glyphs: list[tuple[str, pymupdf.Rect]] = []
    redaction_candidates: list[pymupdf.Rect] = []
    protected: list[_Glyph] = []
    for row in _native_glyph_rows(page, search):
        # 上凸字形的字体框中心可能越过裁剪边。先看原生行的位置，再判断相邻字来自哪一侧。
        row_y = median(glyph.bbox.center[1] for glyph in row)
        same_row = bbox.y0 <= row_y <= bbox.y1
        for glyph in row:
            ch = glyph.bbox
            x, y = ch.center
            if bbox.x0 <= x <= bbox.x1 and (same_row or bbox.y0 <= y <= bbox.y1):
                protected.append(glyph)
                continue
            glyph_box = pymupdf.Rect(ch.x0, ch.y0, ch.x1, ch.y1)
            if not same_row:
                if ch.x0 >= bbox.x1 or ch.x1 <= bbox.x0:
                    continue
                if row_y < bbox.y0:
                    if ch.y1 <= bbox.y0 + 0.5:
                        clip.y0 = max(clip.y0, min(ch.y1 + 0.2, bbox.y0))
                    else:
                        redaction_candidates.append(pymupdf.Rect(ch.x0, ch.y0, ch.x1, y))
                    ext_glyphs.append(("top", glyph_box))
                else:
                    if ch.y0 >= bbox.y1 - 0.5:
                        clip.y1 = min(clip.y1, max(ch.y0 - 0.2, bbox.y1))
                    else:
                        redaction_candidates.append(pymupdf.Rect(ch.x0, y, ch.x1, ch.y1))
                    ext_glyphs.append(("bottom", glyph_box))
                continue
            if ch.y0 >= bbox.y1 or ch.y1 <= bbox.y0:
                continue
            if x < bbox.x0:
                clip.x0 = max(clip.x0, min(ch.x1, bbox.x0))
                ext_glyphs.append(("left", glyph_box))
                if ch.x1 > bbox.x0 + 0.5:
                    redaction_candidates.append(pymupdf.Rect(ch.x0, ch.y0, x, ch.y1))
            elif x > bbox.x1:
                clip.x1 = min(clip.x1, max(ch.x0, bbox.x1))
                ext_glyphs.append(("right", glyph_box))
                if ch.x0 < bbox.x1 - 0.5:
                    redaction_candidates.append(pymupdf.Rect(x, ch.y0, ch.x1, ch.y1))
    font_boxes = [pymupdf.Rect(glyph.bbox.x0, glyph.bbox.y0, glyph.bbox.x1, glyph.bbox.y1) for glyph in protected]
    redactions = [rect for rect in redaction_candidates if not any(rect.intersects(box) for box in font_boxes)]
    pix = _formula_pixmap(page, clip, zoom, redactions, protected, search)
    ink_guards = _formula_ink_guards(page, search, protected)
    protected_rows = [(floor(box.y0 * zoom) - pix.y, ceil(box.y1 * zoom) - pix.y) for box in ink_guards]
    pix = _strip_neighbor_ink(pix, clip, ext_glyphs, zoom, protected=ink_guards)
    pix = _trim_formula_edges(pix, zoom, protected_rows)
    return pix.tobytes("png"), pix.width / zoom, pix.height / zoom


def crop_png(pdf: Path, page: int, bbox: Rect, zoom: float = 4.0) -> bytes:
    """按原文位置裁剪公式图片（透明背景），供 KaTeX 渲染失败时兜底。"""
    with pymupdf.open(pdf) as doc:
        image = crop_formula(doc[page], bbox, zoom)
    return image[0] if image else b""


def crop_block_png(
    pdf: Path,
    page: int,
    bbox: Rect,
    *,
    zoom: float = 3.0,
    pad: float = 3.0,
    max_side: int = 3200,
    max_pixels: int = 4_000_000,
) -> bytes:
    """按 MinerU 解析坐标从原版矢量 PDF 高清裁剪图表/表格为白底无损 PNG，供阅读器一键复制与保存。"""
    with pymupdf.open(pdf) as doc:
        if page < 0 or page >= len(doc):
            return b""
        p = doc[page]
        clip = pymupdf.Rect(bbox.x0 - pad, bbox.y0 - pad, bbox.x1 + pad, bbox.y1 + pad) & p.rect
        if clip.is_empty or clip.width < 1 or clip.height < 1:
            return b""
        # 对齐像素网格后每个维度最多多出两个像素，先限制 Pixmap 的实际分配量。
        w, h = clip.width, clip.height
        budget = max_pixels - 4
        border = 2 * (w + h)
        area_zoom = 2 * budget / (border + math.sqrt(border * border + 4 * w * h * budget))
        safe_zoom = min(zoom, (max_side - 2) / max(w, h), area_zoom)
        pix = p.get_pixmap(
            matrix=pymupdf.Matrix(safe_zoom, safe_zoom), clip=clip, colorspace=pymupdf.csRGB, alpha=False
        )
        return pix.tobytes("png")
