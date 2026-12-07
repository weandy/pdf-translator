"""PyMuPDF 的 PDF 坐标与应用可视坐标转换。"""

import pymupdf


def rect_coords(rect: pymupdf.Rect) -> tuple[float, float, float, float]:
    return rect.x0, rect.y0, rect.x1, rect.y1


def pdf_cropbox(page: pymupdf.Page) -> pymupdf.Rect:
    """有效裁切框，使用 PDF 左下原点坐标。"""
    media, crop = page.mediabox, page.cropbox
    effective = pymupdf.Rect(crop.x0, media.y1 - crop.y1, crop.x1, media.y1 - crop.y0) & media
    return media if effective.is_empty else effective


def named_destination_point(page: pymupdf.Page, point: pymupdf.Point) -> pymupdf.Point:
    """命名目标是 PDF 坐标，需先转为原生文字坐标，再转到可视页。"""
    if not page.rotation:
        return point * page.transformation_matrix
    # 旋转页的 transformation_matrix 只含裁切高度，缺少 PDF 原点偏移。
    crop = pdf_cropbox(page)
    native = pymupdf.Point(point.x - crop.x0, crop.y1 - point.y)
    return native * page.rotation_matrix
