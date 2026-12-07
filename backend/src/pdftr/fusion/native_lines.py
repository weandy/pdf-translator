"""仅在原文字形能证实归属时修复解析器遗漏、拆散的正文行。"""

import json
import re
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Sequence
from difflib import SequenceMatcher
from itertools import pairwise
from statistics import median

from pdftr.domain.chars import Char
from pdftr.domain.geometry import Rect
from pdftr.domain.ir import BlockType
from pdftr.domain.layout import LayoutBlock, LayoutLine, LayoutSpan
from pdftr.domain.text import RICH_TAG
from pdftr.fusion.formula_align import _RECOVERY_MATH_FONT, _box, _line_row, _native_math_run_to_latex, visual_lines
from pdftr.fusion.text_fix import _restore_tags, is_broken, main_metrics, script_glyph, text_of

_WORD = re.compile(r"[A-Za-z]{2,}")
_INLINE_WORD = re.compile(r"[A-Za-z][A-Za-z0-9]*(?:[-–][A-Za-z0-9]+)*")
_CODE_MARK = re.compile(r"[{}\[\];\x60\\]|[#!](?:\s|!)|(?::=|=>|==|!=|<-|&&|\|\||\w_\w)|(?<!\w)--[a-z]")
_CODE_START = re.compile(
    r"^(?:[$>#]|(?:def|class|function|procedure|import|return|begin|end|repeat|foreach|if|else|while|set|"
    r"echo|printf|print|sudo|cd|git|python\d?|pip\d?|npm|curl|wget|export)\b|[a-z]\w*\s*\()",
    re.I,
)
_ARITHMETIC_LINE = re.compile(r"[a-z0-9\s+*/×÷=−.,():<>≤≥-]+")
_PROSE = re.compile(r"\b(?:is|are|was|were|can|could|has|have|would|will)\b[^.!?]*[.!?](?:\s|$)", re.I)
_DIALOGUE_START = re.compile(r"^\s*(?:user|assistant|human|question|answer)\s*:\s*", re.I)
_SPEAKER = re.compile(r"^[A-Za-z][A-Za-z0-9-]*:\s*")
_EXERCISE = re.compile(r"^(?:solve|find|derive|calculate|compute|evaluate|prove|determine|what|how|why)\b", re.I)
_MONOSPACE = re.compile(r"mono|courier|typewriter|nimbusmon", re.I)


_JSON_START = re.compile(r"(?:(?:[A-Za-z][\w.-]*):[ \t]*)?(?=[{\[])")
_JSON_FIELD = re.compile(r'"(?:[^"\\]|\\.)*"\s*:')
_JSON_CLOSING = re.compile(r"[\]},]+")


def _json_text(block: LayoutBlock) -> str:
    if block.type not in (BlockType.TEXT, BlockType.CODE) or block.discarded:
        return ""
    if block.content is not None:
        return " ".join(block.content.splitlines()).strip()
    if any(s.kind != "text" for line in block.lines for s in line.spans):
        return ""
    return " ".join("".join(s.content for s in line.spans).strip() for line in block.lines).strip()


def _json_closures(block: LayoutBlock, rows: Sequence[tuple[Rect, str, float]]) -> list[str]:
    """只接上同栏紧随的原生括号行，解析器可能没有为它们返回块。"""
    endings: list[str] = []
    bottom = block.bbox.y1
    for box, text, size in rows:
        if block.bbox.x0 - 0.5 * size <= box.x0 <= block.bbox.x1 and -0.15 * size <= box.y0 - bottom <= size:
            endings.append((endings[-1] if endings else "") + text)
            bottom = box.y1
    return endings


def _valid_json(text: str) -> bool:
    try:
        return isinstance(json.loads(text), (dict, list))
    except (ValueError, RecursionError):
        return False


def json_block_orders(blocks: Sequence[LayoutBlock], orphans: Sequence[Char]) -> set[int]:
    """仅在完整 JSON 可解析时，保护跨块的结构化内容。"""
    ordered = sorted(blocks, key=lambda b: b.order)
    texts = [_json_text(block) for block in ordered]
    heads = [
        (i, m.end()) for i, text in enumerate(texts) if (m := _JSON_START.match(text)) and _JSON_FIELD.search(text)
    ]
    if not heads:
        return set()
    by_line: dict[int, list[Char]] = defaultdict(list)
    for ch in orphans:
        if ch.upright and ch.c.strip():
            by_line[ch.line].append(ch)
    rows = []
    for glyphs in by_line.values():
        if _JSON_CLOSING.fullmatch(text := "".join(c.c for c in glyphs)):
            rows.append((_box(glyphs), text, glyphs[0].size))
    rows.sort(key=lambda row: row[0].y0)

    protected: set[int] = set()
    for start, offset in heads:
        payload = texts[start][offset:]
        for end in range(start, len(ordered)):
            if end > start:
                tail = texts[end]
                if not (_JSON_FIELD.match(tail) or tail.startswith(("{", "[", "}", "]", ","))):
                    break
                payload += " " + tail
            if _valid_json(payload) or any(
                _valid_json(payload + close) for close in _json_closures(ordered[end], rows)
            ):
                protected.update(b.order for b in ordered[start : end + 1])
                break
    return protected


def _prose_or_equation(line: str) -> bool:
    return not _CODE_START.match(line) and (
        len(_WORD.findall(line)) >= 4 or (_ARITHMETIC_LINE.fullmatch(line) is not None and "=" in line)
    )


def prose_in_code_block(block: LayoutBlock, chars: Sequence[Char]) -> LayoutBlock:
    if block.type is not BlockType.CODE or block.source_type != "code_body" or not chars:
        return block
    if any(_MONOSPACE.search(c.font) for c in chars):
        return block
    text = "\n".join(span.content for line in block.lines for span in line.spans)
    dialogue = _DIALOGUE_START.match(text) is not None
    if not dialogue and (not _PROSE.search(text) or _CODE_MARK.search(text)):
        return block
    rows = [row for row in visual_lines(chars) if any(c.c.strip() for c in row)]
    native = [text_of(row) for row in rows]
    if not _same_text(text, " ".join(native)):
        return block
    if dialogue:
        # 解析器可能把题干、角色标签和内联公式拆成独立片段。检查 PDF 的真实行。
        if not _DIALOGUE_START.match(native[0]) or any(_CODE_MARK.search(line) for line in native):
            return block
        question, *steps = [_SPEAKER.sub("", line) for line in native]
        if not (_EXERCISE.match(question) or _prose_or_equation(question)) or not all(
            _prose_or_equation(line) for line in steps
        ):
            return block
        if any(span.kind == "inline_formula" for line in block.lines for span in line.spans):
            # 交给既有块级公式定位，保留题干中的原生公式与裁剪框。
            content = "\n".join(
                "".join(f" ${span.content}$ " if span.kind == "inline_formula" else span.content for span in line.spans)
                for line in block.lines
            )
            return block.model_copy(update={"type": BlockType.TEXT, "content": content, "lines": []})
    elif any(
        not _prose_or_equation(re.sub(r"^\s*\d+[.)]\s+", "", line).strip())
        for line in text.splitlines()
        if line.strip()
    ):
        return block
    return block.model_copy(update={"type": BlockType.TEXT, "lines": [_native_line(row) for row in rows]})


def _same_text(parser: str, native: str) -> bool:
    def key(text: str) -> str:
        return "".join(c for c in RICH_TAG.sub("", text).casefold() if c.isalnum())

    left, right = key(parser), key(native)
    return min(len(left), len(right)) >= 8 and SequenceMatcher(None, left, right, autojunk=False).ratio() >= 0.84


def _native_line(
    row: Sequence[Char], *, footnote: bool = False, fragments: Sequence[Sequence[Char]] = ()
) -> LayoutLine:
    positions = [i for i, c in enumerate(row) if c.c.strip()]
    glyphs = [row[i] for i in positions]
    box = _box(glyphs)
    if not footnote:
        return LayoutLine(bbox=box, spans=[LayoutSpan(kind="text", content=text_of(row), bbox=box)])
    size, baseline = main_metrics(glyphs)
    spans: list[LayoutSpan] = []
    math_runs: dict[int, int] = {}
    for fragment in fragments:
        ids = {id(c) for c in fragment if c.c.strip()}
        found = [n for n, c in enumerate(glyphs) if id(c) in ids]
        if (
            found and len(found) == len(ids) == found[-1] - found[0] + 1
            and any(c.c in "=<>≤≥≠" for c in fragment)
            and any(c.c.isalnum() and script_glyph(c, size, baseline) for c in fragment)
        ):  # fmt: skip
            math_runs[found[0]] = found[-1] + 1

    def append_text(start: int, stop: int) -> None:
        spans.append(
            LayoutSpan(
                kind="text", content=text_of(row[positions[start] : positions[stop - 1] + 1]),
                bbox=_box(glyphs[start:stop]),
            )
        )  # fmt: skip

    i = 0
    while i < len(glyphs) and glyphs[i].c.isdecimal() and script_glyph(glyphs[i], size, baseline):
        i += 1
    if i:
        spans.append(LayoutSpan(kind="text", content=f"<sup>{text_of(glyphs[:i])}</sup>", bbox=_box(glyphs[:i])))
    start = i
    while i < len(glyphs):
        atom = glyphs[i]
        end = math_runs.get(i, i + 1)
        if i not in math_runs and (
            atom.c.isalpha()
            and (atom.italic or not atom.c.isascii() or _RECOVERY_MATH_FONT.search(atom.font))
            and not script_glyph(atom, size, baseline)
        ):
            while end < len(glyphs):
                ch = glyphs[end]
                if not ch.c.isalnum() or not script_glyph(ch, size, baseline):
                    break
                if ch.bbox.x0 - glyphs[end - 1].bbox.x1 > 0.2 * size:
                    break
                end += 1
        if end > i + 1:
            if i > start:
                append_text(start, i)
            math = glyphs[i:end]
            spans.append(LayoutSpan(kind="inline_formula", content=_native_math_run_to_latex(math), bbox=_box(math)))
            start = end
        i = end
    if start < len(glyphs):
        append_text(start, len(glyphs))
    return LayoutLine(bbox=box, spans=spans)


def footnote_fragments(blocks: Sequence[LayoutBlock], glyphs: Sequence[list[Char]], linked: set[int]) -> dict[int, int]:
    """吸收落在同一脚注正文行内的单行小框，保留另起的脚注。"""
    notes = [(b, chars) for b, chars in zip(blocks, glyphs, strict=True) if b.type is BlockType.FOOTNOTE and chars]
    hosts = [(b, chars) for b, chars in notes if not b.discarded and (len(b.lines) > 1 or len(visual_lines(chars)) > 1)]
    owners: dict[int, int] = {}
    for fragment, chars in notes:
        if len(fragment.lines) != 1 or fragment.order in linked or fragment.discarded or fragment.bbox.area == 0:
            continue
        matches = []
        for host, host_chars in hosts:
            overlap = fragment.bbox.intersection(host.bbox)
            if (
                overlap is None
                or overlap.area < 0.9 * fragment.bbox.area
                or fragment.bbox.width > 0.55 * host.bbox.width
            ):
                continue
            child = {id(c) for c in chars if c.c.strip()}
            if not child:
                continue
            for row in visual_lines([*host_chars, *chars]):
                if not child.issubset(id(c) for c in row):
                    continue
                left = [c for c in row if id(c) not in child and c.c.isalpha() and c.bbox.center[0] < fragment.bbox.x0]
                right = any(c.c.isalpha() and id(c) not in child and c.bbox.center[0] > fragment.bbox.x1 for c in row)
                size, baseline = main_metrics(row)
                terminal_math = (
                    any(c.c in "=<>≤≥≠≈≉" for c in chars)
                    and any(c.c.isalnum() and script_glyph(c, size, baseline) for c in chars)
                    and bool(left)
                    and min(c.bbox.x0 for c in chars if c.c.strip()) - left[-1].bbox.x1 <= 0.6 * size
                )
                if left and (right or terminal_math):
                    matches.append(host.order)
                    break
        if len(matches) == 1:
            owners[fragment.order] = matches[0]
    return owners


def _restore_inline_footnote_word(line: LayoutLine, row: Sequence[Char]) -> LayoutLine:
    """原生行能逐词对齐时，恢复被小框拆出去的单个行内词。"""
    if not 1 <= len(line.spans) <= 2 or any(s.kind != "text" or not s.located for s in line.spans):
        return line
    if any(a.line > b.line for a, b in pairwise(row)):
        return line
    body, *fragments = sorted(line.spans, key=lambda s: s.bbox.width, reverse=True)
    parsed = unicodedata.normalize("NFKC", RICH_TAG.sub("", body.content)).split()
    native = text_of(row)
    words = native.split()
    if len(words) != len(parsed) + 1:
        return line
    index = next((i for i, (a, b) in enumerate(zip(parsed, words, strict=False)) if a != b), len(parsed))
    word = words[index]
    if not 0 < index < len(parsed) or parsed[index:] != words[index + 1 :] or not _INLINE_WORD.fullmatch(word):
        return line

    positions = [ch for ch in row for c in unicodedata.normalize("NFKC", ch.c) if not c.isspace()]
    offset = sum(map(len, words[:index]))
    glyphs = positions[offset : offset + len(word)]
    size, baseline = main_metrics(row)
    if len(positions) != sum(map(len, words)) or any(
        not c.upright or script_glyph(c, size, baseline) or not body.bbox.contains_point(*c.bbox.center, 1)
        for c in glyphs
    ):
        return line
    if fragments:
        (fragment,) = fragments
        if word != unicodedata.normalize("NFKC", RICH_TAG.sub("", fragment.content)).strip() or not all(
            fragment.bbox.contains_point(*c.bbox.center, 1) for c in glyphs
        ):
            return line
    elif len(word) < 2 or not all(c.italic for c in glyphs):
        # 独立小框可能已被位置去重，要求原位字形仍能证实这是单独排版的词。
        return line
    corrected = _restore_tags(body.content, native)
    if corrected == body.content:
        return line
    return line.model_copy(update={"spans": [body.model_copy(update={"content": corrected})]})


_TABLE_CAPTION = re.compile(r"^table\s+[A-Z]?\d+(?:[.-]\d+)*\b", re.I)


def restore_table_captions(blocks: list[LayoutBlock]) -> list[LayoutBlock]:
    """将同一张表上方、被解析为独立块的连续表题行归入带编号的首行。"""
    result: list[LayoutBlock] = []

    def label(block: LayoutBlock) -> str:
        return RICH_TAG.sub("", " ".join(s.content for line in block.lines for s in line.spans)).strip()

    for block in blocks:
        if block.type is BlockType.TABLE and result:
            stop = len(result)
            start = stop
            below = block.bbox
            for caption in reversed(result):
                box = caption.bbox
                height = max(1.0, caption.lines[-1].bbox.height) if caption.lines else 0.0
                overlap = min(below.x1, box.x1) - max(below.x0, box.x0)
                if (
                    caption.type is not BlockType.CAPTION or caption.source_type != "table_caption"
                    or caption.discarded or not height or not -1 <= below.y0 - box.y1 <= 0.65 * height
                    or not block.bbox.x0 - height <= box.x0 or box.x1 > block.bbox.x1 + height
                    or overlap < 0.8 * min(box.width, below.width)
                ):  # fmt: skip
                    break
                start -= 1
                below = box
                if _TABLE_CAPTION.match(label(caption)):
                    if start + 1 < stop:
                        parts = result[start:stop]
                        bounds = _box_union([part.bbox for part in parts])
                        lines = [line for part in parts for line in part.lines]
                        result[start:stop] = [caption.model_copy(update={"bbox": bounds, "lines": lines})]
                    break
        result.append(block)
    return result


def restore_empty_table_caption(
    block: LayoutBlock, chars: Sequence[Char], neighbors: Sequence[LayoutBlock]
) -> LayoutBlock:
    """续行归位后，用独立表题框内的原生行补回仍然空缺的表题。"""
    if (
        block.type is not BlockType.CAPTION or block.source_type != "table_caption"
        or not block.placeholder or block.discarded or block.lines or (block.content or "").strip()
    ):  # fmt: skip
        return block
    box = block.bbox
    tables = [b.bbox for b in neighbors if b.type is BlockType.TABLE and not b.discarded]
    # 表题必须与表体有竖直间隙，且横向覆盖同一张表。
    if any(box.intersection(table) for table in tables) or not any(
        0 < max(table.y0 - box.y1, box.y0 - table.y1) <= box.height
        and min(box.x1, table.x1) - max(box.x0, table.x0) >= 0.8 * box.width
        for table in tables
    ):
        return block
    glyphs = [c for c in chars if c.c.strip()]
    if not glyphs or any(not c.upright or not box.contains_point(*c.bbox.center) for c in glyphs):
        return block
    lines = [_native_line(row) for row in visual_lines(chars) if any(c.c.strip() for c in row)]
    texts = [line.spans[0].content for line in lines]
    if not _TABLE_CAPTION.match(texts[0]) or any(is_broken(text) for text in texts):
        return block
    return block.model_copy(update={"lines": lines, "placeholder": False})


def _box_union(boxes: Sequence[Rect]) -> Rect:
    return Rect(
        x0=min(box.x0 for box in boxes), y0=min(box.y0 for box in boxes),
        x1=max(box.x1 for box in boxes), y1=max(box.y1 for box in boxes),
    )  # fmt: skip


def restore_native_lines(
    block: LayoutBlock, chars: Sequence[Char], fragments: Sequence[Sequence[Char]] = ()
) -> LayoutBlock:
    if block.type not in {BlockType.TEXT, BlockType.FOOTNOTE} or not block.lines or not chars or block.discarded:
        return block
    attached = [c for fragment in fragments for c in fragment]
    owned = [*chars, *attached]
    rows = [row for row in visual_lines(owned) if any(c.c.strip() for c in row)]
    note = block.type is BlockType.FOOTNOTE
    if not rows or (len(rows) <= len(block.lines) and not note):
        return block
    centers = [median(c.bbox.center[1] for c in row) for row in rows]
    mapped = [_line_row(line, owned, centers) for line in block.lines]
    if mapped != sorted(mapped):
        return block
    raw = [text_of(row) for row in rows]
    parsed = [" ".join(s.content for s in line.spans if s.kind == "text") for line in block.lines]
    fragments_ids = {id(c) for c in attached if c.c.strip()}
    fragment_rows = {i for i, row in enumerate(rows) if any(id(c) in fragments_ids for c in row)}
    replacements: dict[int, LayoutLine] = {}
    start = mapped[0]
    if note and start == 1 and _same_text(parsed[0], raw[1]):
        size, baseline = main_metrics(rows[0])
        head = next(c for c in rows[0] if c.c.strip())
        if (
            head.c.isdecimal()
            and script_glyph(head, size, baseline)
            and head.origin_y is not None and baseline is not None and head.origin_y < baseline
            and len(_WORD.findall(raw[0])) >= 3
            and abs(rows[1][0].bbox.x0 - head.bbox.x0) <= size
            and abs(main_metrics(rows[1])[0] - size) <= 0.15 * size
            and 0.7 * size <= centers[1] - centers[0] <= 1.65 * size
        ):  # fmt: skip
            # 有脚注号的原生首行与已定位的次行连续，解析器可能只保留了次行。
            replacements[0] = _native_line(rows[0], footnote=True, fragments=fragments)
            start = 0
    for i, (a, b) in enumerate(pairwise(mapped)):
        if b <= a + 1 or not (_same_text(parsed[i], raw[a]) and _same_text(parsed[i + 1], raw[b])):
            continue
        # 缺失行须夹在已识别的两行之间，保持同一栏的字号、左边缘和行距。
        size, _ = main_metrics(rows[a])
        if all(
            abs(main_metrics(rows[n])[0] - size) <= 0.15 * size
            and abs(rows[n][0].bbox.x0 - rows[a][0].bbox.x0) <= size
            and 0.7 * size <= centers[n] - centers[n - 1] <= 1.65 * size
            for n in range(a + 1, b + 1)
        ):
            for n in range(a + 1, b):
                if len(_WORD.findall(raw[n])) >= 3:
                    replacements[n] = _native_line(rows[n], footnote=note, fragments=fragments)

    if note:
        duplicates = Counter(mapped)
        formula_rows = {
            n
            for n, line in zip(mapped, block.lines, strict=True)
            if any(s.kind == "inline_formula" for s in line.spans)
        }
        for n in set(mapped) - formula_rows:
            row = rows[n]
            size, baseline = main_metrics(row)
            lost_head = (
                n == mapped[0] and len(mapped) > 1 and row[0].c.isdecimal()
                and script_glyph(row[0], size, baseline)
                and not re.match(r"\s*(?:<sup>)?\d", parsed[0])
                and _same_text(parsed[0], raw[n])
            )  # fmt: skip
            if len(_WORD.findall(raw[n])) >= 3 and (duplicates[n] > 1 or lost_head or n in fragment_rows):
                replacements[n] = _native_line(row, footnote=True, fragments=fragments)

        # 受影响脚注的其他行也可能有漏抽的上下标。只有正文能和原生行对齐时才补。
        if replacements:
            for n, source in zip(mapped, parsed, strict=True):
                if n in replacements or n in formula_rows or not _same_text(source, raw[n]):
                    continue
                line = _native_line(rows[n], footnote=True)
                if any(
                    s.kind == "inline_formula"
                    and "".join(text_of([c for c in rows[n] if s.bbox.contains_point(*c.bbox.center)]).split())
                    not in "".join(RICH_TAG.sub("", source).split())
                    for s in line.spans
                ):
                    replacements[n] = line

        for n, line in zip(mapped, block.lines, strict=True):
            if n not in replacements and duplicates[n] == 1:
                restored = _restore_inline_footnote_word(line, rows[n])
                if restored is not line:
                    replacements[n] = restored

    # 只有每个内嵌片段都进入了重建行，调用方才能收掉独立的解析块。
    if not replacements or fragment_rows - replacements.keys():
        return block
    all_lines: list[LayoutLine] = []
    for n in range(start, mapped[-1] + 1):
        if n in replacements:
            all_lines.append(replacements[n])
        else:
            all_lines.extend(line for j, line in zip(mapped, block.lines, strict=True) if j == n)
    return block.model_copy(update={"lines": all_lines})
