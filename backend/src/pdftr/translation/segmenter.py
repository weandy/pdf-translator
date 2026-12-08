"""IR → 翻译单元（Segment）。

- 沿 continues_from 链把跨栏/跨页段落合并成一个单元（M2 已把续行放回各自的块）
- 行尾断词合并：“representa-” + “tion” → “representation”；复合词“left-to-” + “right”保留连字符
- 行内公式换成 <mN/>，编号在单元内重排，LaTeX 存在 formulas 里
- 参考文献默认不翻（S7：占可翻文字 15%–26%），可由选项开启
"""

import re
from collections.abc import Collection, Iterable

from pdftr.domain.block_text import (
    _BREAK_LEFT,
    _INLINE_WORD,
    _URL_HINT,
    _break_parts,
    _join,
    _textual_formulas,
    block_source,
    front_matter_ids,
)
from pdftr.domain.block_text import (
    textual_formula as textual_formula,
)
from pdftr.domain.ids import segment_id
from pdftr.domain.ir import (
    Block,
    BlockType,
    Document,
    FormulaRef,
    Segment,
    SegmentPart,
    SegmentStatus,
    can_continue,
)
from pdftr.domain.text import RICH_TAG, visible_length

MIN_WORDS = 1  # 没有英文单词（纯数字、符号）的块不翻译；单词标题如 “Introduction” 要翻
_FORMAT = RICH_TAG
_PLACEHOLDER = re.compile(r"<m\d+/>")
_CAPTION_PREFIX = re.compile(r"^(?:fig(?:ure)?|table|algorithm|scheme)\b", re.I)
_LEGACY_WORD_SCRIPT = re.compile(r"(?<=[a-z])<(sub|sup)>[a-z]</\1>(?=[a-z])")
_PLAIN_WORD = re.compile(r"^[A-Za-z][a-z]{4,}$")
BAD_SOURCE_MESSAGE = "原文包含大量异常上下标，请重新上传文档以使用新版解析"


def _inline_words(blocks: Iterable[Block]) -> tuple[set[str], set[str]]:
    hyphenated: set[str] = set()
    joined: set[str] = set()
    last_lines: dict[str, str] = {}
    for block in blocks:
        lines: dict[int, list[str]] = {}
        for span in block.spans:
            piece = _FORMAT.sub("", span.text).strip() if span.kind == "text" else "<m0/>"
            if piece:
                lines.setdefault(span.line, []).append(piece)
        prev = last_lines.get(block.continues_from, "") if block.continues_from else ""
        for line in sorted(lines):
            text = " ".join(lines[line])
            # 换行后的首段可能属于上一行的断词，证据只取完整的行内词形。
            parts = _break_parts(prev, text)
            start = len(parts[2]) if parts else 0
            for token in text[start:].split():
                if _URL_HINT.search(token) or _PLACEHOLDER.fullmatch(token):
                    continue
                for match in _INLINE_WORD.finditer(token):
                    word = match[0].lower()
                    (hyphenated if "-" in word else joined).add(word)
            prev = text
        if lines and _BREAK_LEFT.search(prev):
            last_lines[block.id] = prev
    return hyphenated, joined


def _chain(head: Block, next_of: dict[str, Block]) -> list[Block]:
    chain = [head]
    seen = {head.id}
    while (nxt := next_of.get(chain[-1].id)) and nxt.id not in seen:
        chain.append(nxt)
        seen.add(nxt.id)
    return chain


def _wanted(block: Block, include_references: bool, include_figures: bool) -> bool:
    if block.type is BlockType.REFERENCE:
        return include_references and any(s.text.strip() for s in block.spans)
    if block.type is BlockType.FIGURE_TEXT:
        return include_figures and block.translatable
    if block.type is BlockType.CAPTION and block.translatable:
        plain = _PLACEHOLDER.sub(" ", _FORMAT.sub("", block_source(block, {}))).strip()
        return bool(
            _CAPTION_PREFIX.match(plain) or any(not word.isupper() for word in re.findall(r"[A-Za-z]{3,}", plain))
        )
    return block.translatable


def bad_source(segments: Iterable[Segment]) -> bool:
    """历史坏源在一个段落的多个普通英文词中反复夹入单字母标签（排除内部含大写的化学式/符号）。"""
    for seg in segments:
        if seg.status in (SegmentStatus.DONE, SegmentStatus.EDITED):
            continue
        plain = re.sub(r"</?[bi]>", "", seg.source)
        words: set[str] = set()
        for token in plain.split():
            cleaned = _FORMAT.sub("", token).strip(".,;:()[]\"'")
            if _LEGACY_WORD_SCRIPT.search(token) and _PLAIN_WORD.fullmatch(cleaned):
                words.add(token)
                if len(words) >= 3:
                    return True
    return False


def segment(
    doc: Document,
    *,
    include_references: bool = False,
    include_figures: bool = True,
    pages: Iterable[int] | None = None,
    exclude_block_ids: Collection[str] | None = None,
    id_start: int = 0,
) -> list[Segment]:
    page_set = set(pages) if pages is not None else None
    blocks = doc.blocks()
    skip = front_matter_ids(doc)
    if exclude_block_ids is not None:
        skip.update(exclude_block_ids)
    candidates = [b for b in blocks if b.id not in skip and _wanted(b, include_references, include_figures)]
    inline_hyphenated, inline_joined = _inline_words(candidates)
    selected = {b.id: b for b in candidates if page_set is None or b.page in page_set}
    page_of = {page.index: page for page in doc.pages}
    next_of = {
        prev.id: b
        for b in blocks
        if b.id in selected
        and b.continues_from is not None
        and (prev := selected.get(b.continues_from)) is not None
        and can_continue(prev, b, page_of)
    }
    segments: list[Segment] = []
    emitted_blocks: set[str] = set()
    section = ""
    for block in blocks:
        if block.type is BlockType.TITLE:
            recovered = _textual_formulas(block)
            section = (
                block_source(
                    block,
                    {f.key: f.key for f in block.formulas if f.key not in recovered},
                    recovered,
                    hyphenated=inline_hyphenated,
                    joined=inline_joined,
                )
                or section
            )
        if block.id not in selected or block.id in emitted_blocks:
            continue
        if block.continues_from is not None and next_of.get(block.continues_from) is block:
            continue  # 续接块随链头一起处理
        chain = [b for b in _chain(block, next_of) if b.id not in emitted_blocks]
        formulas: dict[str, str] = {}
        refs: dict[str, FormulaRef] = {}
        parts: list[SegmentPart] = []
        text = ""
        for b in chain:
            key_map = {}
            recovered = _textual_formulas(b)
            for f in b.formulas:
                if f.key in recovered:
                    continue  # 不占编号，block_source 里直接写成文字
                key = f"m{len(formulas) + 1}"
                key_map[f.key] = key
                formulas[key] = f.latex
                if f.located:  # 扫描页的公式没有精确位置，KaTeX 渲染失败时不裁原图
                    refs[key] = FormulaRef(page=b.page, bbox=f.bbox)
            piece = block_source(b, key_map, recovered, hyphenated=inline_hyphenated, joined=inline_joined)
            parts.append(SegmentPart(block_id=b.id, chars=visible_length(piece)))
            text = _join(text, piece, hyphenated=inline_hyphenated, joined=inline_joined)
        if len(re.findall(r"[A-Za-z]{2,}", _PLACEHOLDER.sub(" ", _FORMAT.sub("", text)))) < MIN_WORDS:
            continue
        segments.append(
            Segment(
                id=segment_id(doc.job_id, id_start + len(segments)),
                job_id=doc.job_id,
                block_ids=[b.id for b in chain],
                source=text,
                formulas=formulas,
                formula_refs=refs,
                parts=parts,
                section=section if block.type is not BlockType.TITLE else "",
                role=block.type,
            )
        )
        emitted_blocks.update(b.id for b in chain)
    return segments
