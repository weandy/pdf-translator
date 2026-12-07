"""字符级数据：由 extraction 产出、fusion 消费。"""

from pydantic import BaseModel, Field

from pdftr.domain.geometry import Rect
from pdftr.domain.ir import PageKind
from pdftr.domain.layout import LayoutLine


class Char(BaseModel):
    c: str
    bbox: Rect
    font: str
    size: float
    color: int = 0
    bold: bool = False
    italic: bool = False
    line: int  # 所在 PyMuPDF 行的全页序号，用于按行重建文字
    upright: bool = True  # 所在行是否水平从左到右（图里竖排、斜排的标签不翻译）
    origin_y: float | None = None  # PDF 字形基线，只在提取和融合阶段使用


class CharPage(BaseModel):
    index: int
    width: float
    height: float
    rotation: int = 0
    kind: PageKind = PageKind.NATIVE
    has_images: bool = False
    chars: list[Char] = Field(default_factory=list)
    ocr_lines: list[LayoutLine] = Field(default_factory=list)  # 扫描页的隐形文字，仅供整页正文补救
    vector_swatches: list[Rect] = Field(default_factory=list)
    image_rects: list[Rect] = Field(default_factory=list)
