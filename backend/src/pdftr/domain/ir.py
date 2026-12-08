"""中间表示（IR）：描述“文档是什么”，不含任何服务调用细节。

各能力模块之间只通过这些结构交换数据（见 docs/03-mvp-design.md §3.2）。
IR 在解析完成后不再改动；译文单独存放在段落（Segment）里。
"""

from collections.abc import Mapping
from datetime import UTC, datetime
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, Field

from pdftr.domain.geometry import Rect


class PageKind(StrEnum):
    NATIVE = "native"  # 原生文本
    SCANNED = "scanned"  # 扫描页
    GARBLED = "garbled"  # 文字提取乱码（如缺 ToUnicode 的 CID 字体）


class BlockType(StrEnum):
    TEXT = "text"
    TITLE = "title"
    CAPTION = "caption"
    FOOTNOTE = "footnote"
    FORMULA = "formula"  # 独立公式
    TABLE = "table"
    FIGURE = "figure"
    CODE = "code"  # 代码、算法框
    HEADER = "header"
    FOOTER = "footer"
    REFERENCE = "reference"
    FIGURE_TEXT = "figure_text"  # 图里的矢量文字（坐标轴标题、图例、框图标签），由融合阶段从图块中拆出


# 默认参与翻译的块类型；参考文献是否翻译由任务选项决定
TRANSLATABLE_TYPES = frozenset({BlockType.TEXT, BlockType.TITLE, BlockType.CAPTION, BlockType.FOOTNOTE})


class Span(BaseModel):
    """块内按阅读顺序排列的片段：文字，或行内公式的位置（内容见 Block.formulas）。"""

    kind: Literal["text", "formula"] = "text"
    text: str = ""  # kind=formula 时为空
    formula: str | None = None  # kind=formula 时为公式 key，如 "m1"
    line: int = 0  # 块内行号，用于拼接时判断换行与断词
    bbox: Rect
    font: str | None = None
    size: float
    color: int = 0
    bold: bool = False
    bold_ranges: list[tuple[int, int]] = Field(default_factory=list)  # 混合字重片段内的粗体范围，按 text 索引，右侧不含
    italic: bool = False
    # 混合字形片段内的斜体范围，按 text 索引，右侧不含
    italic_ranges: list[tuple[int, int]] = Field(default_factory=list)


class InlineFormula(BaseModel):
    key: str  # 占位符编号，如 "m1"
    latex: str
    bbox: Rect  # KaTeX 渲染失败时用于原图裁剪
    located: bool = True  # 扫描页只有块级坐标，bbox 是整块，不能拿来裁剪


class BlockStyle(BaseModel):
    font_size: float
    bold: bool = False  # 原文整块字重；译文正文不因此切换到标题字体
    italic: bool = False
    serif: bool = True
    color: int = 0


class Block(BaseModel):
    id: str  # 如 "p3-b12"
    page: int
    type: BlockType
    level: int | None = None  # 解析器提供的标题层级；没有时由目录构建逻辑按编号推断
    bbox: Rect
    order: int  # 阅读顺序
    spans: list[Span] = Field(default_factory=list)
    formulas: list[InlineFormula] = Field(default_factory=list)
    latex: str | None = None  # 独立公式的 LaTeX
    # 跨栏/跨页段落：本块接在哪个块后面（同一段落的前一部分）。
    # 段落切分时沿这条链合并成一个翻译单元，渲染时按各块原文长度拆分译文。
    continues_from: str | None = None
    style: BlockStyle
    translatable: bool
    orphan: bool = False  # 解析器漏掉、由未归属字符补出来的块
    list_item: bool = False  # 块本身是独立项，即使原编号在块框外也关闭缩进和向前续接


class Page(BaseModel):
    index: int
    width: float
    height: float
    rotation: int = 0
    kind: PageKind = PageKind.NATIVE
    missing_layout: bool = False  # 任务选页中，有内容但没有版面解析结果
    blocks: list[Block] = Field(default_factory=list)


def _column_overlap(a: Rect, b: Rect) -> float:
    return max(0.0, min(a.x1, b.x1) - max(a.x0, b.x0))


def _same_column(a: Rect, b: Rect) -> bool:
    width = _column_overlap(a, b)
    return width > 0 and width >= 0.5 * min(a.width, b.width)


def can_continue(prev: Block, nxt: Block, pages: Mapping[int, Page]) -> bool:
    """标题和参考文献截断同栏续接，跨页还须物理相邻且没有大块未译内容阻隔。"""
    same_page = prev.page == nxt.page
    if not same_page and nxt.page != prev.page + 1:
        return False
    before, after = pages.get(prev.page), pages.get(nxt.page)
    if before is None or after is None:
        return False
    between = ((prev, before, prev.bbox.y1, before.height), (nxt, after, 0.0, nxt.bbox.y0))
    same_column = _same_column(prev.bbox, nxt.bbox)
    if same_page and same_column:
        between = ((prev, before, prev.bbox.y1, nxt.bbox.y0),)
    for block, page, top, bottom in between:
        for other in page.blocks:
            if other.id in (prev.id, nxt.id) or other.type is BlockType.FOOTNOTE:
                continue
            if other.type in (BlockType.TITLE, BlockType.REFERENCE):
                y = other.bbox.center[1]
                # 页首通栏标题同时覆盖两栏，但位于两块之前。
                if (
                    same_page
                    and not same_column
                    and _same_column(prev.bbox, other.bbox)
                    and _same_column(nxt.bbox, other.bbox)
                    and not min(prev.bbox.y0, nxt.bbox.y0) < y < max(prev.bbox.y1, nxt.bbox.y1)
                ):
                    continue
                if _same_column(block.bbox, other.bbox) and top - 2.0 < y < bottom + 2.0:
                    return False
            elif not same_page and not other.translatable:
                height = min(bottom, other.bbox.y1) - max(top, other.bbox.y0)
                if height >= 0.15 * page.height and _column_overlap(block.bbox, other.bbox) >= 0.5 * block.bbox.width:
                    return False
    return True


class DocMeta(BaseModel):
    title: str = ""
    abstract: str = ""
    domain: str = ""  # 领域一句话（术语抽取时得到）
    source_lang: str = "en"
    parser: str = ""
    used_cloud: bool = False


class Document(BaseModel):
    job_id: str
    pages: list[Page]
    meta: DocMeta = Field(default_factory=DocMeta)

    def blocks(self) -> list[Block]:
        return [b for page in self.pages for b in page.blocks]

    def block(self, block_id: str) -> Block | None:
        for page in self.pages:
            for b in page.blocks:
                if b.id == block_id:
                    return b
        return None


class SegmentStatus(StrEnum):
    PENDING = "pending"
    DONE = "done"
    FAILED = "failed"
    EDITED = "edited"  # 用户手动修改过，后续重翻不覆盖


Quality = Literal["default", "careful"]  # careful = 精翻（开启低强度思考）


class SegmentPart(BaseModel):
    """段落在某个块里的那一部分：渲染时按各部分原文长度拆分译文。"""

    block_id: str
    chars: int  # 这部分原文的字符数


class FormulaRef(BaseModel):
    """段落内公式占位符对应的原文位置（KaTeX 渲染失败时按位置裁剪原图）。"""

    page: int
    bbox: Rect


class Segment(BaseModel):
    """翻译单元：一个段落，跨页时对应多个块。"""

    id: str
    job_id: str
    block_ids: list[str]  # 跨栏/跨页时按 continues_from 链的顺序排列
    source: str  # 含 <mN/> 占位符
    formulas: dict[str, str] = Field(default_factory=dict)  # 占位符 key → LaTeX
    formula_refs: dict[str, FormulaRef] = Field(default_factory=dict)
    parts: list[SegmentPart] = Field(default_factory=list)
    section: str = ""  # 所在章节，作为批次上下文
    role: BlockType | None = None  # 首块排版角色（正文、标题、图注、脚注等），旧存档兼容 None
    target: str | None = None
    status: SegmentStatus = SegmentStatus.PENDING
    quality: Quality = "default"
    translation_attempts: int = Field(default=0, ge=0)  # 最近一次翻译操作的实际调用次数
    failure_reason: str = ""  # 最近一次翻译操作未成功的原因；成功后清空


RevisionAction = Literal["edit", "retranslate", "careful", "revert"]


class Revision(BaseModel):
    """一次手动操作（保存修改、重翻、精修、撤回）前后的译文：修改记录与按步撤回的依据。"""

    id: int = 0  # 存储时分配，按时间递增
    job_id: str
    segment_id: str
    action: RevisionAction
    before: str | None
    before_status: SegmentStatus
    before_quality: Quality = "default"
    after: str | None
    after_status: SegmentStatus
    after_quality: Quality = "default"
    reverts: int | None = None  # action=revert 时，撤回的是哪一步
    reverted_by: int | None = None  # 这一步已被哪一次撤回作废
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    before_formulas: dict[str, str] | None = None
    after_formulas: dict[str, str] | None = None


def revision_between(
    before: Segment,
    after: Segment,
    action: RevisionAction,
    *,
    reverts: int | None = None,
) -> Revision:
    return Revision(
        job_id=after.job_id, segment_id=after.id, action=action, reverts=reverts,
        before=before.target, before_status=before.status, before_quality=before.quality,
        after=after.target, after_status=after.status, after_quality=after.quality,
        before_formulas=before.formulas.copy(), after_formulas=after.formulas.copy(),
    )  # fmt: skip


class OutlineItem(BaseModel):
    """目录项（以原文为准）：PDF 自带书签，没有书签时用识别出的标题。"""

    title: str  # 原文标题
    level: int  # 1 起
    page: int  # 0 起
    top: float = 0.0  # 离页面顶部的距离（PDF 点）
    translated: str = ""  # 这个标题的译文（找得到时）
    segment_id: str | None = None  # 对应的标题段落（阅读视图里滚到它）
