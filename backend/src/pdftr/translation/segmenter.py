"""IR → 翻译单元（Segment）。

- 沿 continues_from 链把跨栏/跨页段落合并成一个单元（M2 已把续行放回各自的块）
- 行尾断词合并：“representa-” + “tion” → “representation”；复合词“left-to-” + “right”保留连字符
- 行内公式换成 <mN/>，编号在单元内重排，LaTeX 存在 formulas 里
- 参考文献默认不翻（S7：占可翻文字 15%–26%），可由选项开启
"""

import re
from collections.abc import Collection, Iterable

from pdftr.domain.document_name import paper_title_blocks
from pdftr.domain.ids import segment_id
from pdftr.domain.ir import (
    Block,
    BlockType,
    Document,
    FormulaRef,
    Segment,
    SegmentPart,
    SegmentStatus,
    Span,
    can_continue,
)
from pdftr.domain.text import INLINE_ABSTRACT, PUBLICATION_DATE, RICH_TAG, SECTION_NUMBER, UNIT_SYMBOL, visible_length

# MinerU 会把序数词的上标（如 1^{st}、2^{nd}）识别成公式；模型会正确地把它译成“一阶”“二阶”，
# 占位符随之“消失”导致校验失败（M3 实测）。这类公式还原成普通文字再翻译。
_ORDINAL = re.compile(r"^(\d+)(st|nd|rd|th)$")
_ORDINAL_OPERATORS = tuple("=+-*/<>≤≥≈×·")

MIN_WORDS = 1  # 没有英文单词（纯数字、符号）的块不翻译；单词标题如 “Introduction” 要翻
_FORMAT = RICH_TAG
_PLACEHOLDER = re.compile(r"<m\d+/>")
_WORD = r"[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*"
_INLINE_WORD = re.compile(rf"(?<![\w\u00ad-]){_WORD}(?![\w\u00ad-])")
_BREAK_LEFT = re.compile(rf"(?<![\w\u00ad-])({_WORD})([-\u00ad])\Z")
_BREAK_RIGHT = re.compile(rf"(?=[a-z]){_WORD}")
_BREAK_MARK = re.compile(r"[-\u00ad]((?:</(?:b|i|sup|sub)>)*\Z)")
_URL_HINT = re.compile(r"[/@]|\bwww\.|(?:[a-z0-9-]+\.)+[a-z]{2,}(?:[-?#]|$)", re.I)
_URL_LINE_END = re.compile(r"https?://(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,}(?::\d+)?(?:/[^\s<>]*)?/$", re.I)
_URL_PATH_START = re.compile(r"^[A-Za-z0-9%_.~-]+/(?:[A-Za-z0-9%_.~-]+/|[A-Za-z0-9%_~-]+\.[A-Za-z0-9]+)")
_COMPOUND_PREFIXES = frozenset({"self", "off", "cross", "zero", "few", "well", "half", "quasi", "pseudo"})
_WORD_SUFFIXES = frozenset(
    {"ing", "ed", "er", "est", "es", "ly", "ish", "al", "ize", "ism", "ness", "ment", "tion", "sion", "ity",
     "ers", "ings", "ies", "ful", "less"}
)  # fmt: skip
_FRONT_HEADINGS = {"highlights", "articleinfo", "abstract", "keywords", "introduction"}
_CAPTION_PREFIX = re.compile(r"^(?:fig(?:ure)?|table|algorithm|scheme)\b", re.I)
_SPACED_TITLE = re.compile(r"[A-Za-z](?:[ \t]+[A-Za-z]){3,}")
_NUMBER_MARK = re.compile(r"(?:\^\{(\d+[,;:.])\}|(\d+[,;:.]))")
_CROSS_REFERENCE = re.compile(
    r"(Eq\.|Fig\.|Sec\.|Section|Figure|Table|Algorithm|Scheme)(\(\d+[a-z]?\)|\d+[a-z]?)([,;:.]?)", re.I
)
_TEXT_MACRO = re.compile(r"\\(?:operatorname|mathrm|text|textrm)\{([^{}]+)\}")
_REFERENCE_DELIMITERS = re.compile(r"\\left(?=\()|\\right(?=\))")
_REFERENCE_FRAGMENT = re.compile(r"\((?:Eq|Fig|Sec)\.", re.I)
_LEGACY_WORD_SCRIPT = re.compile(r"(?<=[a-z])<(sub|sup)>[a-z]</\1>(?=[a-z])")
_PLAIN_WORD = re.compile(r"^[A-Za-z][a-z]{4,}$")
_STRUCTURED_ABSTRACT = re.compile(
    r"^(?:background|objective|objectives|purpose|aims?|methods?|methodology|results?|findings?|conclusions?|"
    r"significance|summary)\s*[—–\-:：]\s*\S",
    re.I,
)
_AFFILIATION_HINT = re.compile(
    r"@|\b(?:university|institute|department|school|college|laboratory|lab|academy|center|centre|hospital|"
    r"faculty|correspondence|orcid|email)\b",
    re.I,
)
_BODY_VERB = re.compile(
    r"\b(?:is|are|was|were|has|have|had|do|does|did|can|could|may|might|will|would|[a-z]{3,}(?:ed|es))\b"
)
BAD_SOURCE_MESSAGE = "原文包含大量异常上下标，请重新上传文档以使用新版解析"
_UNIT = re.compile(
    rf"(?P<wrapped>\{{)?\\(?:mathrm|mathbf)\{{(?P<symbol>{UNIT_SYMBOL})\}}(?(wrapped)\}})(?P<mark>[,;:.]?)"
)
_LATIN_TEXT_MACRO = re.compile(r"\\(?:operatorname|mathrm|text|textrm|textit|emph)\{([^{}]+)\}")
_LATIN_ABBR_FORMULA = re.compile(r"^(?P<open>\()?((?:e\.g\.|i\.e\.))(?P<comma>,)?$", re.I)
_ET_AL_SUP = re.compile(
    r"^al\.\^(?:\{(?P<braced>\d{1,3}(?:(?:--|[,–—\-−])\d{1,3})*)\}|(?P<bare>\d{1,3}))(?P<mark>[,;:.]?)$"
)


def _merge_bold(text: str) -> str:
    return re.sub(r"</b>(\s*)<b>", r"\1", text)


def _merge_italic(text: str) -> str:
    text = re.sub(r"</b></i>(\s*)<i><b>", r"\1", text)
    return re.sub(r"</i>(\s*)<i>", r"\1", text)


def _merge_emphasis(text: str) -> str:
    return _merge_italic(_merge_bold(text))


def _break_parts(prev: str, nxt: str) -> tuple[str, str, str] | None:
    left = _BREAK_LEFT.search(prev)
    right = _BREAK_RIGHT.match(nxt)
    if left is None or right is None:
        return None
    if _URL_HINT.search(_PLACEHOLDER.sub(" ", prev).split()[-1]):
        return None
    return left[1], left[2], right[0]


def _join(prev: str, nxt: str, *, hyphenated: Collection[str] = (), joined: Collection[str] = ()) -> str:
    """拼接两行文字，处理行尾断词。"""
    if not prev:
        return nxt
    if not nxt:
        return prev
    plain_prev, plain_next = _FORMAT.sub("", prev), _FORMAT.sub("", nxt)
    if _URL_LINE_END.search(plain_prev) and _URL_PATH_START.match(plain_next):
        return _merge_emphasis(prev + nxt)
    parts = _break_parts(plain_prev, plain_next)
    if parts is None:
        return _merge_emphasis(f"{prev} {nxt}")
    left, mark, right = parts
    if mark == "-":
        if "-" in left or len(left) == 1 or any(c.isdigit() for c in left):
            return _merge_emphasis(prev + nxt)
        left, right = left.lower(), right.lower()
        if f"{left}-{right}" in hyphenated or (
            f"{left}{right}" not in joined
            and left in _COMPOUND_PREFIXES
            and len(right) >= 3
            and right not in _WORD_SUFFIXES
        ):
            return _merge_emphasis(prev + nxt)
    # 样式标签可能位于断词字符后面，删除时保留这些闭合标签。
    return _merge_emphasis(_BREAK_MARK.sub(r"\1", prev) + nxt)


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


def _span_source(span: Span, *, inline_bold: bool, inline_italic: bool) -> str:
    text = span.text
    start = len(text) - len(text.lstrip())
    end = len(text.rstrip())
    if end <= start:
        return ""
    bold = [False] * len(text)
    if inline_bold and span.bold:
        bold[start:end] = [True] * (end - start)
    if inline_bold:
        for lo, hi in span.bold_ranges:
            lo, hi = max(lo, start), min(hi, end)
            if hi > lo:
                bold[lo:hi] = [True] * (hi - lo)
    italic = [False] * len(text)
    if inline_italic and span.italic:
        italic[start:end] = [True] * (end - start)
    if inline_italic:
        for lo, hi in span.italic_ranges:
            lo, hi = max(lo, start), min(hi, end)
            if hi > lo:
                italic[lo:hi] = [True] * (hi - lo)
    pieces: list[str] = []
    active: list[str] = []
    pos = start
    while pos < end:
        markup = _FORMAT.match(text, pos)
        desired = [] if markup else (["b"] if bold[pos] else []) + (["i"] if italic[pos] else [])
        common = 0
        while common < len(active) and common < len(desired) and active[common] == desired[common]:
            common += 1
        for tag in reversed(active[common:]):
            pieces.append(f"</{tag}>")
        active = active[:common]
        for tag in desired[common:]:
            pieces.append(f"<{tag}>")
            active.append(tag)
        stop = markup.end() if markup else pos + 1
        pieces.append(text[pos:stop])
        pos = stop
    for tag in reversed(active):
        pieces.append(f"</{tag}>")
    return "".join(pieces)


def _unwrap_text_macros(compact: str) -> str:
    text = compact
    for _ in range(3):
        updated = _LATIN_TEXT_MACRO.sub(r"\1", text)
        if updated.startswith("{") and updated.endswith("}") and "{" not in updated[1:-1]:
            updated = updated[1:-1]
        if updated == text:
            break
        text = updated
    return text


def textual_formula(latex: str, before: str = "", after: str = "") -> str | None:
    """回收有明确文本语法的误标，正体或粗体单位还要求前面有数值。"""
    compact = "".join(latex.split())
    plain = re.sub(r"\\(mathrm|text|textrm)|[{}^]", "", compact)
    if ordinal := _ORDINAL.fullmatch(plain):
        # 仅需末两位。保留算式中的幂和与数字不配对的后缀。
        last_two = int(ordinal[1][-2:])
        suffix = "th" if 11 <= last_two <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(last_two % 10, "th")
        if (
            ordinal[2] == suffix
            and not _FORMAT.sub("", before).rstrip().endswith(_ORDINAL_OPERATORS)
            and not _FORMAT.sub("", after).lstrip().startswith(_ORDINAL_OPERATORS)
        ):
            return plain
    if number := _NUMBER_MARK.fullmatch(compact):
        return number.group(1) or number.group(2)
    unwrapped = _REFERENCE_DELIMITERS.sub("", _unwrap_text_macros(compact))
    if abbr := _LATIN_ABBR_FORMULA.fullmatch(unwrapped):
        return f"{abbr['open'] or ''}{abbr[2]}{abbr['comma'] or ''}"
    et_al_norm = re.sub(r"\{al\.\}", "al.", unwrapped)
    if et_al := _ET_AL_SUP.fullmatch(et_al_norm):
        sup = (et_al["braced"] or et_al["bare"]).replace("--", "–")
        return f"al.<sup>{sup}</sup>{et_al['mark']}"
    reference = _REFERENCE_DELIMITERS.sub("", _TEXT_MACRO.sub(r"\1", compact))
    if ref := _CROSS_REFERENCE.fullmatch(reference):
        return f"{ref.group(1)} {ref.group(2)}{ref.group(3)}"
    fragment = reference.removesuffix(r"\right.")
    if _REFERENCE_FRAGMENT.fullmatch(fragment):
        return fragment
    if (unit := _UNIT.fullmatch(compact)) and re.search(r"\d\s*$", before):
        return unit["symbol"] + unit["mark"]
    return None


def _textual_formulas(block: Block) -> dict[str, str]:
    if not block.formulas:
        return {}
    latex = {f.key: f.latex for f in block.formulas}
    recovered: dict[str, str] = {}
    following = ""
    after: dict[int, str] = {}
    for i in range(len(block.spans) - 1, -1, -1):
        span = block.spans[i]
        if span.kind == "formula":
            after[i] = following
            following = ""
        elif _FORMAT.sub("", span.text).strip():
            following = span.text
    before = ""
    for i, span in enumerate(block.spans):
        if span.kind == "formula" and span.formula:
            if (text := textual_formula(latex.get(span.formula, ""), before, after[i])) is not None:
                recovered[span.formula] = text
            before = ""
        elif _FORMAT.sub("", span.text).strip():
            before = span.text
    return recovered


def _restore_title(text: str) -> str:
    if not _SPACED_TITLE.fullmatch(text):
        return text
    restored = " ".join(re.sub(r"[ \t]", "", word) for word in re.split(r"[ \t]{2,}", text))
    compact = restored.replace(" ", "")
    if compact.casefold() == "articleinfo":
        return f"{compact[:7]} {compact[7:]}"
    return restored


def block_source(
    block: Block,
    key_map: dict[str, str],
    recovered: dict[str, str] | None = None,
    *,
    hyphenated: Collection[str] = (),
    joined: Collection[str] = (),
) -> str:
    """块内片段按行拼成一段文字；行内公式换成重排后的占位符（能写成文字的直接写文字）。"""
    if recovered is None:
        recovered = _textual_formulas(block)
    lines: dict[int, list[str]] = {}
    inline_bold = not block.style.bold and block.type is not BlockType.TITLE
    inline_italic = not block.style.italic and block.type is not BlockType.TITLE
    for s in block.spans:
        if s.kind == "formula" and s.formula:
            key = key_map.get(s.formula)
            piece = f"<{key}/>" if key else recovered.get(s.formula, "")
        else:
            piece = _span_source(s, inline_bold=inline_bold, inline_italic=inline_italic)
        if piece:
            lines.setdefault(s.line, []).append(piece)
    text = ""
    for li in sorted(lines):
        text = _join(text, _merge_emphasis(" ".join(lines[li])), hyphenated=hyphenated, joined=joined)
    text = re.sub(r" +(?=(?:[,;:.)](?:\s|$)|['’]s\b))|(?<=[(\[]) +(?=<m\d+/>)", "", text)
    title = _restore_title(text.strip()) if block.type is BlockType.TITLE else text
    return re.sub(r"\s+", " ", title).strip()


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


def front_matter_ids(doc: Document) -> set[str]:
    """首页主标题与首个结构子标题之间的作者、单位、邮箱保留原文。"""
    if not doc.pages:
        return set()
    blocks = doc.pages[0].blocks
    titles = paper_title_blocks(doc.pages[:1])
    title = titles[-1] if titles else next((b for b in blocks if b.type is BlockType.TITLE), None)
    if title is None:
        return set()

    def is_heading(block: Block) -> bool:
        plain = _FORMAT.sub("", block_source(block, {})).strip()
        if block.type is BlockType.TITLE:
            return re.sub(r"[^a-z]", "", SECTION_NUMBER.sub("", plain).lower()) in _FRONT_HEADINGS
        return block.type is BlockType.TEXT and (
            INLINE_ABSTRACT.match(plain) is not None or _STRUCTURED_ABSTRACT.match(plain) is not None
        )

    def looks_like_body_prose(block: Block) -> bool:
        plain = _PLACEHOLDER.sub(" ", _FORMAT.sub("", block_source(block, {}))).strip()
        word_count = len(re.findall(r"[A-Za-z]{2,}", plain))
        if word_count < 35 or "@" in plain:
            return False
        aff_hits = len(_AFFILIATION_HINT.findall(plain))
        if not aff_hits:
            return "." in plain
        # 含单位名的长段落至少有两个叙述句，且单位词只占很小比例。
        sentences = sum(
            _BODY_VERB.search(sentence) is not None and len(sentence.split()) >= 8
            for sentence in re.split(r"(?<=[.!?])\s+(?=[A-Z])", plain)
            if sentence.rstrip("\"”')").endswith((".", "!", "?"))
        )
        return word_count >= 50 and aff_hits * 20 <= word_count and sentences >= 2

    heading = min((b for b in blocks if b.order > title.order and is_heading(b)), key=lambda b: b.order, default=None)
    if heading is None:
        # 有些期刊的摘要没有标题。只有检测到后续正文，才把前面的短块视作作者栏。
        heading = min(
            (b for b in blocks if b.order > title.order and b.type is BlockType.TEXT and looks_like_body_prose(b)),
            key=lambda b: b.order, default=None,
        )  # fmt: skip
    if heading is None:
        return set()
    return {
        b.id
        for b in blocks
        if b.type is BlockType.TEXT
        and title.order < b.order < heading.order
        and not (b.list_item and PUBLICATION_DATE.match(_FORMAT.sub("", block_source(b, {}))))
        and not looks_like_body_prose(b)
    }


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
