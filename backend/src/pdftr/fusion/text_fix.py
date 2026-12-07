"""以 PDF 文字层纠正能独立验证的解析错误。"""

import difflib
import re
import statistics
import unicodedata
from collections.abc import Sequence
from itertools import pairwise

from pdftr.domain.chars import Char
from pdftr.domain.geometry import Rect
from pdftr.domain.layout import LayoutSpan
from pdftr.domain.text import ILLEGAL_CONTROL, RICH_TAG, is_bad_char

MIN_SIMILARITY = 0.85
_MAX_JOINED_PROSE_LENGTH = 24
_SCRIPT = re.compile(r"<(sub|sup)>([^<>]+)</\1>")
_LETTER = re.compile(r"[A-Za-z]")
_LINE_END_WORD = re.compile(r"\b[A-Za-z]+(?:-[A-Za-z]+)*\Z")
_CAPTION_LABEL = re.compile(r"^(?:fig(?:ure)?|table|algorithm|scheme)\.?\s+\d+(?:[.-]\d+)*[a-z]?[:.]?\s+", re.I)


def script_glyph(ch: Char, size: float, baseline: float | None) -> bool:
    return ch.size <= 0.88 * size or (
        baseline is not None and ch.origin_y is not None and abs(ch.origin_y - baseline) >= 0.15 * size
    )


def main_metrics(chars: Sequence[Char]) -> tuple[float, float | None]:
    sizes = sorted(c.size for c in chars)
    med = statistics.median(sizes)
    top = sizes[-1]
    if sizes[0] <= 0.88 * top and top <= 1.75 * sizes[0]:
        major = [s for s in sizes if s > 0.88 * top]
        size = statistics.median(major) if len(sizes) <= 12 or len(major) >= max(2, int(len(sizes) * 0.15)) else med
    else:
        size = med
    bases = [c.origin_y for c in chars if c.origin_y is not None and 0.88 * size < c.size <= 1.14 * size]
    return size, statistics.median(bases) if bases else None


def chars_in(chars: Sequence[Char], box: Rect, exclude: Sequence[Rect] = (), tol: float = 1.0) -> list[Char]:
    """框内、且不在行内公式框里的字符。"""
    return [
        ch
        for ch in chars
        if box.contains_point(*ch.bbox.center, tol) and not any(e.contains_point(*ch.bbox.center, 0.5) for e in exclude)
    ]


def text_span_chars(chars: Sequence[Char], box: Rect) -> list[Char]:
    """字体框较高的同基线字形可能中心在框外，例如 Symbol 字体的倍数符号。"""
    selected = chars_in(chars, box)
    baselines: dict[int, set[float]] = {}
    for ch in selected:
        if ch.upright and not ch.c.isspace() and ch.origin_y is not None:
            baselines.setdefault(ch.line, set()).add(ch.origin_y)
    if baselines:
        selected.extend(
            ch
            for ch in chars
            if ch.upright
            and not ch.c.isspace()
            and ch.origin_y is not None
            and box.x0 - 1.0 <= ch.bbox.center[0] <= box.x1 + 1.0
            and not box.y0 - 1.0 <= ch.bbox.center[1] <= box.y1 + 1.0
            and ch.bbox.y0 < box.y1
            and ch.bbox.y1 > box.y0
            and any(abs(ch.origin_y - y) <= 0.2 for y in baselines.get(ch.line, ()))
        )
    return selected


def text_of(chars: Sequence[Char], *, visual_line: bool = False) -> str:
    """按 PyMuPDF 行、横坐标排序后拼接；字符间距明显时补空格。"""
    ordered = sorted(chars, key=lambda c: (0 if visual_line else c.line, c.bbox.x0))
    parts: list[str] = []
    prev: Char | None = None
    for ch in ordered:
        if prev is not None:
            new_line = not visual_line and ch.line != prev.line
            gap = ch.bbox.x0 - prev.bbox.x1
            spacing = 0.25
            if (
                visual_line
                and ch.line == prev.line
                and ch.font == prev.font
                and _LETTER.fullmatch(prev.c)
                and _LETTER.fullmatch(ch.c)
            ):
                # 紧排正文的词距实测可低至 0.14 em，词内仅有微小的字距调整。
                spacing = 0.125
            if (new_line or gap > spacing * ch.size) and parts and not parts[-1].endswith(" ") and ch.c != " ":
                parts.append(" ")
        parts.append(ch.c)
        prev = ch
    text = unicodedata.normalize("NFKC", "".join(parts))  # 连字 ﬁ → fi 等
    return re.sub(r"\s+", " ", text).strip()


def restore_line_end_soft_hyphen(
    text: str, span_chars: Sequence[Char], page_chars: Sequence[Char], next_span: LayoutSpan
) -> str:
    """修复跨行的带引号检索词，空格会改变这一类词的检索含义。"""
    plain = unicodedata.normalize("NFKC", RICH_TAG.sub("", text)).rstrip()
    head = RICH_TAG.sub("", next_span.content).lstrip()
    if (
        next_span.kind != "text"
        or not re.search(r'\b(?:AND|OR|NOT)\s+"[^"]+\Z', plain)
        or not re.match(r'[a-z][^"]*"', head)
    ):
        return text
    marker = max(
        (c for c in span_chars if c.c == "\u00ad" and c.upright), key=lambda c: (c.line, c.bbox.x0), default=None
    )
    if marker is None:
        return text
    row = [c for c in page_chars if c.line == marker.line and c.c.strip()]
    if max(row, key=lambda c: c.bbox.x0, default=None) is not marker:
        return text
    tail = _LINE_END_WORD.search(text_of(row).removesuffix("\u00ad"))
    parsed = _LINE_END_WORD.search(plain)
    if tail is None or parsed is None or tail[0] != parsed[0]:
        return text
    following = min(
        (c for c in text_span_chars(page_chars, next_span.bbox) if c.c.strip()),
        key=lambda c: (c.line, c.bbox.x0),
        default=None,
    )
    if (
        following is None or not following.upright or following.line == marker.line
        or following.bbox.center[1] <= marker.bbox.center[1]
        or not unicodedata.normalize("NFKC", following.c).startswith(head[0])
    ):  # fmt: skip
        return text
    return re.sub(r"(?<=\w)(?=(?:\s|</(?:b|i|sup|sub)>)*\Z)", "\u00ad", text)


def is_broken(text: str) -> bool:
    return any(_bad(c) for c in text)


def _bad(c: str) -> bool:
    return is_bad_char(c) or (c not in "\t\n\r" and unicodedata.category(c) in {"Cc", "Cf"})


def _repair_chars(text: str) -> str:
    plain = unicodedata.normalize("NFKC", RICH_TAG.sub("", text))
    return "".join(c for c in plain if not c.isspace() or _bad(c))


def _visible(text: str) -> str:
    return "".join(unicodedata.normalize("NFKC", text).split())


def restore_caption_label(parser_text: str, pdf_text: str) -> str:
    """图表图注首行其余文字一致时，补回被解析器漏掉的编号。"""
    label = _CAPTION_LABEL.match(pdf_text)
    if label and _visible(pdf_text[label.end() :]) == _visible(RICH_TAG.sub("", parser_text)):
        return label[0] + parser_text.lstrip()
    return parser_text


def has_caption_label(text: str) -> bool:
    return _CAPTION_LABEL.match(text) is not None


_SPECIAL_SCRIPT = re.compile(r"[*∗†‡§¶®™]+")


def _glyph_script_flags(chars: Sequence[Char]) -> list[bool]:
    """按视觉行分别判定每个非空字符是否为真实上下标，避免多行 span 或容差蹭行把行距误判成基线偏移。"""
    by_line: dict[int, list[int]] = {}
    for idx, ch in enumerate(chars):
        by_line.setdefault(ch.line, []).append(idx)
    # 合并属于同一视觉行的 PyMuPDF 行（上下标常被 PyMuPDF 拆成单独 line）
    groups: list[list[int]] = []
    line_items = sorted(by_line.values(), key=lambda ids: statistics.median(chars[i].bbox.center[1] for i in ids))
    for ids in line_items:
        sz = statistics.median(chars[i].size for i in ids)
        cy = statistics.median(chars[i].bbox.center[1] for i in ids)
        for g in reversed(groups):
            g_sz = statistics.median(chars[i].size for i in g)
            g_cy = statistics.median(chars[i].bbox.center[1] for i in g)
            if abs(cy - g_cy) < 0.6 * max(sz, g_sz):
                g.extend(ids)
                break
        else:
            groups.append(list(ids))
    flags = [False] * len(chars)
    for g in groups:
        row_chars = [chars[i] for i in g]
        size, baseline = main_metrics(row_chars)
        for i in g:
            flags[i] = script_glyph(chars[i], size, baseline)
    return flags


def strip_fake_scripts(parser_text: str, span_chars: Sequence[Char]) -> str:
    """用字号和基线区分正文与真实脚本，缺少字形证据时只清理明显的词内标签。"""
    if not _SCRIPT.search(parser_text):
        return parser_text
    chars = sorted((c for c in span_chars if not c.c.isspace()), key=lambda c: (c.line, c.bbox.x0))
    char_flags = _glyph_script_flags(chars) if chars else []
    glyph_flags = [flag for ch, flag in zip(chars, char_flags, strict=True) for _ in _visible(ch.c)]
    has_scripts = any(glyph_flags)
    plain = _visible(RICH_TAG.sub("", parser_text))
    pdf = "".join(_visible(c.c) for c in chars)
    mapping: dict[int, bool] = {}
    if has_scripts:
        for a, b, count in difflib.SequenceMatcher(None, plain, pdf, autojunk=False).get_matching_blocks():
            mapping.update((a + i, glyph_flags[b + i]) for i in range(count))

    def replace(match: re.Match[str]) -> str:
        payload = match[2]
        if _SPECIAL_SCRIPT.fullmatch(payload.strip()):
            return match[0]
        if chars:
            if not has_scripts:
                return payload
            payload_vis = _visible(payload)
            if not payload_vis:
                return match[0]
            start = len(_visible(RICH_TAG.sub("", parser_text[: match.start(2)])))
            for i in range(start, start + len(payload_vis)):
                if (is_script := mapping.get(i)) is None or is_script:
                    return match[0]
            return payload
        # 扫描页等缺少字形证据时，仅保守清理纯分隔标点和被字母夹在词中的单字母假标。
        if re.fullmatch(r"[,;]+", payload):
            return payload
        left = re.search(r"[A-Za-z]+$", RICH_TAG.sub("", parser_text[: match.start()]))
        right = re.match(r"[A-Za-z]+", RICH_TAG.sub("", parser_text[match.end() :]))
        if (
            left is not None
            and right is not None
            and re.fullmatch(r"[A-Za-z]", payload) is not None
            and len(left[0]) + 1 + len(right[0]) >= 5
        ):
            return payload
        return match[0]

    return _SCRIPT.sub(replace, parser_text)


_SAFE_INSERT_SYMBOLS = frozenset("×±−_{}[]()")
_ALIGNMENT_INVISIBLE = str.maketrans("", "", "\u200b\u200c\u200d\ufeff\u00ad")
_MATH_INSERT = re.compile(r"(?<![\w.])[A-Za-z]\s*=(?=\s*[+\-−]?\s*(?:√\s*)?\d)|√(?=\s*(?:\d|[A-Za-z](?!\w)|\())")
_WORD_EDGE_PUNCT = "\"'“”‘’()[]{}.,;:!?"
_NATIVE_PROSE_WORD = re.compile(r"[A-Z]?[a-z]{2,}(?:-[A-Za-z]{2,})*")
_NATIVE_ACRONYM = re.compile(r"[A-Z]{3,}")
_NATIVE_NUMBER = re.compile(
    r"(?:[A-Z]{3,}(?:[<>]=?|[=≤≥]))?[+±−-]?(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?(?:[×%]|-[A-Za-z]{2,})?"
)
_SINGLE_LETTER_WORDS = frozenset({"a", "A", "I"})
_CITE_SUP_CANDIDATE = re.compile(
    r"(?:(?<![\d])(?P<punct>[.,;:!?)\]\}”’\"'])|(?P<word>[A-Za-z]?[a-z]{2,}))"
    r"(?P<nums>\d{1,3}(?:[,–—\-−]\d{1,3})*)"
    r"(?=$|[\s.,;:!?)\]\}”’\"']|</(?:b|i|sup|sub)>)"
)
_NO_CITE_DOT_PREFIX = re.compile(
    r"(?:^|[\s(\[])(?:fig|figs|eq|eqs|sec|secs|no|nos|vol|vs|ref|refs|tab|art|ch|p|pp|v)$", re.I
)


def _strip_edge_punct(token: str) -> str:
    return token.strip(_WORD_EDGE_PUNCT)


def _valid_split_subword(word: str, *, is_first: bool) -> bool:
    core = _strip_edge_punct(word)
    if not core or not core.isalpha():
        return False
    if len(core) == 1:
        return core in _SINGLE_LETTER_WORDS
    return is_first or core[0].islower()


def _same_visual_line(chars: Sequence[Char]) -> bool:
    visible = [ch for ch in chars if ch.c.strip()]
    if not visible or not all(ch.upright for ch in visible):
        return False
    if all(ch.line == visible[0].line for ch in visible):
        return True
    size, _ = main_metrics(visible)
    centers = [ch.bbox.center[1] for ch in visible if 0.88 * size < ch.size <= 1.14 * size]
    return bool(centers) and max(centers) - min(centers) <= 0.45 * size


def _visual_glyph_runs(chars: Sequence[Char], actual: str) -> list[tuple[int, str, bool]]:
    # 连字按规范化后的字符数展开。不能逐字对应时，几何证据不足以补英文字母。
    glyphs = [
        (c, (ch.line, ch.font, ch.italic))
        for ch in sorted(chars, key=lambda ch: ch.bbox.x0)
        for c in _visible(ch.c).translate(_ALIGNMENT_INVISIBLE)
    ]
    if "".join(c for c, _ in glyphs) != actual:
        return []
    return [run for _, run in glyphs]


def _recover_word_spaces(parser_text: str, pdf_text: str, *, join_fragments: bool) -> str:
    """字符逐个一致时，按原生词边界补空格或接回同一视觉行上的词内碎片。"""
    plain = RICH_TAG.sub("", parser_text)
    p_words = plain.split()
    f_words = pdf_text.split()
    if p_words == f_words:
        return parser_text
    rebuilt: list[str] = []
    pi = fi = 0
    changed = False
    while pi < len(p_words) and fi < len(f_words):
        pw, fw = p_words[pi], f_words[fi]
        if pw == fw:
            rebuilt.append(pw)
            pi += 1
            fi += 1
            continue
        if len(pw) > len(fw) and pw.startswith(fw):
            chunk: list[str] = []
            acc = ""
            fj = fi
            while fj < len(f_words) and len(acc) < len(pw):
                chunk.append(f_words[fj])
                acc += f_words[fj]
                fj += 1
            if acc == pw and len(chunk) >= 2:
                stripped = _strip_edge_punct(pw)
                if stripped.isalpha() and all(
                    _valid_split_subword(sub, is_first=idx == 0) for idx, sub in enumerate(chunk)
                ):
                    rebuilt.extend(chunk)
                    changed = True
                else:
                    rebuilt.append(pw)
                pi += 1
                fi = fj
                continue
        # 同步前进到下一个词边界重合点，限定为一个有原生证据的英文词。
        p_acc, f_acc = pw, fw
        pj, fj = pi + 1, fi + 1
        while p_acc != f_acc:
            if len(p_acc) < len(f_acc):
                if pj >= len(p_words):
                    return parser_text
                p_acc += p_words[pj]
                pj += 1
            else:
                if fj >= len(f_words):
                    return parser_text
                f_acc += f_words[fj]
                fj += 1
        parts = p_words[pi:pj]
        core = _strip_edge_punct(fw)
        # 连字符两端需要有额外的词内断裂证据，完整词之间的减号或连字符周围留白保留。
        prose_word = (
            len(core) <= _MAX_JOINED_PROSE_LENGTH
            and _NATIVE_PROSE_WORD.fullmatch(core)
            and ("-" not in core or any(a[-1].isalpha() and b[0].isalpha() for a, b in pairwise(parts)))
        )
        numeric_or_acronym = not any(symbol in fw for symbol in "[]{}") and (
            _NATIVE_NUMBER.fullmatch(core)
            or (len(core) <= _MAX_JOINED_PROSE_LENGTH and _NATIVE_ACRONYM.fullmatch(core))
        )
        if join_fragments and fj == fi + 1 and len(parts) > 1 and (prose_word or numeric_or_acronym):
            rebuilt.append(fw)
            changed = True
        else:
            rebuilt.extend(parts)
        pi, fi = pj, fj
    if pi != len(p_words) or fi != len(f_words) or not changed:
        return parser_text
    return _restore_tags(parser_text, " ".join(rebuilt), spaces_only=True)


def _has_bad_kerning_split(plain: str, pdf_text: str) -> bool:
    """拒绝 PDF 因字距微调把完整英文词拆出的单字母碎片（如 'f rom'）。"""
    parser_tokens = set(plain.split())
    for word in pdf_text.split():
        core = _strip_edge_punct(word)
        if len(core) == 1 and core.isalpha() and core not in _SINGLE_LETTER_WORDS and word not in parser_tokens:
            return True
    return False


def _valid_inserted_digit(word: str, word_matched: list[bool], idx: int) -> bool:
    """只允许恢复括号内紧贴的短数字（如 getpeername(2).、foo[1]）。"""
    lo = idx
    while lo > 0 and word[lo - 1].isdigit():
        lo -= 1
    hi = idx + 1
    while hi < len(word) and word[hi].isdigit():
        hi += 1
    if hi - lo > 3 or lo == 0 or hi >= len(word):
        return False
    open_ch, close_ch = word[lo - 1], word[hi]
    if (open_ch, close_ch) not in {("(", ")"), ("[", "]")}:
        return False
    return sum(word_matched) >= 2


_CITATION_CORE = re.compile(r"\[\d+(?:[,;\-–—]\d+)+\]")
_MATH_BRACKET_LEFT = re.compile(
    r"(?:[=+*/∈⊂⊆\[\]-]|\b[A-Za-z]|\b(?:matri(?:x|ces)|vectors?|arrays?|ranges?|intervals?|tuples?|lists?)"
    r"(?:\s+of)?|\b(?:[A-Za-z]|values?|falls?|lies?|uniformly)\s+in)\s*$",
    re.I,
)


def _is_bracket_citation_sep(word: str, idx: int, plain: str) -> bool:
    core = word.rstrip(".,;:!?)")
    if not _CITATION_CORE.fullmatch(core) or not 0 < idx < len(core) - 1 or core[idx] not in ",-–—":
        return False
    if not (core[idx - 1].isdigit() and core[idx + 1].isdigit()):
        return False
    # 只核实当前 PDF 词对齐到的这一次出现。别处的同号引文不能为连写数字提供证据。
    pattern = r"(?<![A-Za-z0-9_])\[\s*"
    for num in re.finditer(r"\d+", core):
        if num.start() > 1:
            sep = core[num.start() - 1]
            pattern += r"\s+" if num.start() - 1 == idx else rf"(?:\s*{re.escape(sep)}\s*|\s+)"
        pattern += num[0]
    aligned = re.search(pattern + r"\s*\][.,;:!?)]*\Z", plain)
    return aligned is not None and _MATH_BRACKET_LEFT.search(plain, 0, aligned.start()) is None


def recover_dropped_chars(
    parser_text: str, pdf_text: str, *, before_unit: bool = False, span_chars: Sequence[Char] = ()
) -> str:
    """补上已有词内/词尾少量缺字、受控数学/代码符号与括号、以及被粘连词的真实词间空格。"""
    same_line = _same_visual_line(span_chars)
    if same_line:
        pdf_text = text_of(span_chars, visual_line=True).translate(_ALIGNMENT_INVISIBLE)
    if not parser_text.strip() or is_broken(pdf_text):
        return parser_text
    plain = RICH_TAG.sub("", parser_text)
    wanted = "".join(plain.split())
    actual = "".join(pdf_text.split())
    missing = len(actual) - len(wanted)
    scripts = re.search(r"</?(?:sub|sup)>", parser_text)
    if missing == 0 and wanted == actual and (same_line or not scripts):
        return _recover_word_spaces(parser_text, pdf_text, join_fragments=same_line)
    if scripts:
        return parser_text
    if not 0 < missing <= min(16, max(4, len(wanted) // 3)):
        return parser_text

    # 等号和根号可能各占一个 PDF 词。仅接受原生算式里、其余字符已对齐的符号。
    math_offsets = {m.end() - 1 for m in _MATH_INSERT.finditer(pdf_text)}
    math_positions = (
        {i for i, offset in enumerate(j for j, c in enumerate(pdf_text) if not c.isspace()) if offset in math_offsets}
        if math_offsets
        else set()
    )
    # wanted 必须是 actual 的严格子序列，新增字符只允许来自原位证据。
    matched = [False] * len(actual)
    plain_positions = [i for i, ch in enumerate(plain) if not ch.isspace()]
    insertions: list[tuple[int, str]] = []
    for tag, i1, _i2, j1, j2 in difflib.SequenceMatcher(None, wanted, actual, autojunk=False).get_opcodes():
        if tag == "equal":
            for j in range(j1, j2):
                matched[j] = True
        elif tag == "insert":
            offset = plain_positions[i1] if i1 < len(plain_positions) else len(plain.rstrip())
            if i1 and actual[j1] in ".,×":
                offset = plain_positions[i1 - 1] + 1
            insertions.append((offset, actual[j1:j2]))
            for j in range(j1, j2):
                ch = actual[j]
                if not (
                    j in math_positions
                    or _LETTER.fullmatch(ch)
                    or ch in ",.-–—"
                    or ch in _SAFE_INSERT_SYMBOLS
                    or ch.isdigit()
                ):
                    return parser_text
        else:
            return parser_text

    if _has_bad_kerning_split(plain, pdf_text):
        return parser_text

    # 每个词须有匹配字符，只有位置已证实的算符可作为完整的新词。
    pdf_words = pdf_text.split()
    pos = 0
    matched_chars = 0
    numeric_repair = False
    glyph_runs: list[tuple[int, str, bool]] | None = None
    for wi, word in enumerate(pdf_words):
        end = pos + len(word)
        word_matched = matched[pos:end]
        pos = end
        matched_chars += sum(word_matched)
        if not any(word_matched):
            # 单位前丢失整个数值时，仍要求这一文字框内的其余内容逐字对齐。
            if before_unit and wi == len(pdf_words) - 1 and re.fullmatch(r"\d+(?:[.,]\d+)?", word):
                continue
            if len(word) == 1 and end - 1 in math_positions:
                continue
            if (
                word == "×"
                and wi > 0
                and pdf_words[wi - 1][-1].isdigit()
                and (wi + 1 == len(pdf_words) or pdf_words[wi + 1][0].isalnum())
            ):
                continue
            return parser_text
        first_match = matched_chars - sum(word_matched)
        has_split = plain_positions[matched_chars - 1] - plain_positions[first_match] + 1 > sum(word_matched)
        core = _strip_edge_punct(word)
        # 补字不能顺带把紧排的多词整串替换成一个超长词。
        if same_line and has_split and len(core) > _MAX_JOINED_PROSE_LENGTH and _NATIVE_PROSE_WORD.fullmatch(core):
            return parser_text
        word_missing = word_matched.count(False)
        if not word_missing:
            continue
        letter_missing = 0
        number = same_line and not any(symbol in word for symbol in "[]{}") and _NATIVE_NUMBER.fullmatch(core)
        for idx, (ch, ok) in enumerate(zip(word, word_matched, strict=True)):
            native_offset = end - len(word) + idx
            if ok or native_offset in math_positions:
                continue
            if ch in ",.-–—":
                if ch in ",." and not any(c.isalnum() for c in word[idx + 1 :]):
                    if (
                        idx > 0
                        and word[idx - 1].isdigit()
                        and wi + 1 < len(pdf_words)
                        and pdf_words[wi + 1][0].isdigit()
                    ):
                        return parser_text
                    continue
                if (
                    number and has_split and ch in ",." and 0 < idx < len(word) - 1
                    and word[idx - 1].isdigit() and word[idx + 1].isdigit()
                ):  # fmt: skip
                    numeric_repair = True
                    continue
                if (
                    ch == "-"
                    and wi == len(pdf_words) - 1
                    and idx == len(word) - 1
                    and idx > 0
                    and word[idx - 1].isalpha()
                ):
                    continue  # 原文行尾断词连字符交给段落拼接处理。
                # 截到当前词的最后一个对齐字符，保留左侧语境以排除矩阵、区间和索引。
                word_end = plain_positions[matched_chars - 1] + 1
                if plain[word_end:].lstrip().startswith(("[", "]", "=", "(")) or not _is_bracket_citation_sep(
                    word, idx, plain[:word_end]
                ):
                    return parser_text
            elif ch == "±":
                if not (number and idx + 1 < len(word) and word[idx + 1].isdigit() and word_matched[idx + 1]):
                    return parser_text
                numeric_repair = True
            elif ch == "×":
                between = 0 < idx < len(word) - 1 and (
                    (word[idx - 1].isdigit() and word[idx + 1].isalnum())
                    or (word[idx - 1].isalpha() and word[idx + 1].isdigit())
                )
                trailing = idx > 0 and word[idx - 1].isdigit() and not word[idx + 1 :].strip(".,;:!?)]}")
                if not (between or trailing):
                    return parser_text
            elif ch == "−":
                between = 0 < idx < len(word) - 1 and word[idx - 1].isalnum() and word[idx + 1].isalnum()
                neg_num = idx + 1 < len(word) and word[idx + 1].isdigit() and (idx == 0 or word[idx - 1] in "([{")
                if not (between or neg_num):
                    return parser_text
            elif ch == "_":
                between = 0 < idx < len(word) - 1 and word[idx - 1].isalnum() and word[idx + 1].isalnum()
                trailing = idx == len(word) - 1 and idx >= 2 and word[idx - 1].isalnum()
                if not (between or trailing):
                    return parser_text
            elif ch in "{}[]()":
                # 括号允许位于词首/词尾/括号或数字边界，禁止将普通英文字母单词从中间劈开。
                if 0 < idx < len(word) - 1 and word[idx - 1].isalpha() and word[idx + 1].isalpha():
                    return parser_text
            elif ch.isdigit():
                if not _valid_inserted_digit(word, word_matched, idx):
                    return parser_text
            elif _LETTER.fullmatch(ch):
                letter_missing += 1
                if not same_line:
                    continue
                # 只核对紧邻字形。复合词或连字的其他部分可能使用不同字体。
                if glyph_runs is None:
                    glyph_runs = _visual_glyph_runs(span_chars, actual)
                neighbors = [j for j in (idx - 1, idx + 1) if 0 <= j < len(word) and word[j].isalpha()]
                if (
                    not glyph_runs
                    or not neighbors
                    or any(glyph_runs[end - len(word) + j] != glyph_runs[native_offset] for j in neighbors)
                ):
                    return parser_text
            else:
                return parser_text
        if letter_missing:
            letters = sum(bool(_LETTER.fullmatch(ch)) for ch in word)
            matched_letters = sum(bool(_LETTER.fullmatch(ch)) and ok for ch, ok in zip(word, word_matched, strict=True))
            if letters < 3 or matched_letters < 1 or letter_missing > max(2, letters // 2):
                return parser_text
    if numeric_repair:
        # 先在原位补字，再按已验证的词边界并接碎片，保留其余原有空格。
        restored = plain
        for offset, insertion in reversed(insertions):
            restored = restored[:offset] + insertion + restored[offset:]
        tagged = _restore_tags(parser_text, restored)
        return _recover_word_spaces(tagged, pdf_text, join_fragments=True)
    return _restore_tags(parser_text, pdf_text)


def restore_dropped_subscripts(text: str, span_chars: Sequence[Char]) -> str:
    """只补齐与正文逐字对齐、且原生字形紧贴基字并下沉的小字。"""
    if not span_chars or _SCRIPT.search(text):
        return text
    size, baseline = main_metrics(span_chars)
    if baseline is None:
        return text
    glyphs = sorted(
        (
            ch
            for ch in span_chars
            if ch.upright and ch.origin_y is not None and abs(ch.origin_y - baseline) <= 0.5 * size
            and not ch.c.isspace()
        ),
        key=lambda ch: ch.bbox.x0,
    )  # fmt: skip
    lowered = [
        ch.size <= 0.85 * size and ch.origin_y is not None and ch.origin_y - baseline >= 0.12 * size for ch in glyphs
    ]
    if not any(lowered):
        return text
    native = [(i, c) for i, ch in enumerate(glyphs) for c in _visible(ch.c)]
    tag_chars = {i for m in RICH_TAG.finditer(text) for i in range(m.start(), m.end())}
    visible = [(i, c) for i, original in enumerate(text) if i not in tag_chars for c in _visible(original)]
    if len(visible) < 5 or len(native) <= len(visible):
        return text
    wanted, actual = ("".join(c for _, c in chars) for chars in (visible, native))
    changes = []
    for op, lo, _, start, end in difflib.SequenceMatcher(None, wanted, actual, autojunk=False).get_opcodes():
        if op == "equal":
            continue
        if op != "insert" or lo == 0 or start == 0:
            return text
        base, first = native[start - 1][0], native[start][0]
        value = actual[start:end]
        if (
            first != base + 1
            or lowered[base]
            or not glyphs[base].c.isalpha()
            or glyphs[first].bbox.x0 - glyphs[base].bbox.x1 > 0.25 * size
            or not re.fullmatch(r"\d{1,4}(?:\.\d{1,4})?|[^\W\d_]", value)
            or not all(lowered[i] for i, _ in native[start:end])
        ):
            return text
        pos = visible[lo - 1][0] + 1
        stop = visible[lo][0] if lo < len(visible) else pos
        if (
            not text[pos:stop].isspace()
            or actual[end : end + 1] not in {"-", "–", "—", ")", "]", ",", "."}
            or glyphs[native[end][0]].bbox.x0 - glyphs[native[end - 1][0]].bbox.x1 > 0.25 * size
        ):
            stop = pos
        changes.append((pos, stop, f"<sub>{value}</sub>"))
    for lo, hi, subscript in reversed(changes):
        text = text[:lo] + subscript + text[hi:]
    return text


def _glyph_superscript_flags(chars: Sequence[Char]) -> tuple[list[bool], list[int]]:
    """按视觉行判定每个非空字符是否为严格上标（字号显著缩小且基线上抬），并返回行分组号。"""
    by_line: dict[int, list[int]] = {}
    for idx, ch in enumerate(chars):
        by_line.setdefault(ch.line, []).append(idx)
    groups: list[list[int]] = []
    line_items = sorted(by_line.values(), key=lambda ids: statistics.median(chars[i].bbox.center[1] for i in ids))
    for ids in line_items:
        sz = statistics.median(chars[i].size for i in ids)
        cy = statistics.median(chars[i].bbox.center[1] for i in ids)
        for g in reversed(groups):
            g_sz = statistics.median(chars[i].size for i in g)
            g_cy = statistics.median(chars[i].bbox.center[1] for i in g)
            if abs(cy - g_cy) < 0.6 * max(sz, g_sz):
                g.extend(ids)
                break
        else:
            groups.append(list(ids))
    is_sup = [False] * len(chars)
    row_id = [0] * len(chars)
    for rno, g in enumerate(groups):
        row_chars = [chars[i] for i in g]
        size, baseline = main_metrics(row_chars)
        normal_cys = [c.bbox.center[1] for c in row_chars if 0.88 * size < c.size <= 1.14 * size]
        main_cy = (
            statistics.median(normal_cys) if normal_cys else statistics.median(c.bbox.center[1] for c in row_chars)
        )
        for i in g:
            row_id[i] = rno
            ch = chars[i]
            if not script_glyph(ch, size, baseline) or ch.size > 0.88 * size:
                continue
            if baseline is not None and ch.origin_y is not None:
                is_sup[i] = baseline - ch.origin_y >= 0.15 * size
            else:
                is_sup[i] = main_cy - ch.bbox.center[1] >= 0.12 * size
    return is_sup, row_id


def restore_citation_superscripts(parser_text: str, span_chars: Sequence[Char]) -> str:
    """原生页补回被解析器漏标 <sup> 的词尾/标点后上标数字引文（如 studies.11–13 → studies.<sup>11–13</sup>）。"""
    if not parser_text.strip() or not span_chars or not re.search(r"\d", parser_text):
        return parser_text
    chars = sorted((c for c in span_chars if not c.c.isspace()), key=lambda c: (c.line, c.bbox.x0))
    if not chars:
        return parser_text
    char_sup, char_row = _glyph_superscript_flags(chars)
    if not any(char_sup):
        return parser_text
    glyph_sup = [flag for ch, flag in zip(chars, char_sup, strict=True) for _ in _visible(ch.c)]
    glyph_row = [rno for ch, rno in zip(chars, char_row, strict=True) for _ in _visible(ch.c)]
    plain = _visible(RICH_TAG.sub("", parser_text))
    pdf = "".join(_visible(c.c) for c in chars)
    mapping: dict[int, int] = {}
    for a, b, count in difflib.SequenceMatcher(None, plain, pdf, autojunk=False).get_matching_blocks():
        for i in range(count):
            mapping[a + i] = b + i

    # 记录现有 <sup>/<sub> 覆盖区间，避免嵌套标签。
    script_spans: list[tuple[int, int]] = [(m.start(), m.end()) for m in _SCRIPT.finditer(parser_text)]

    def in_script(start: int, end: int) -> bool:
        return any(lo < end and start < hi for lo, hi in script_spans)

    replacements: list[tuple[int, int, str]] = []
    for match in _CITE_SUP_CANDIDATE.finditer(parser_text):
        lo, hi = match.start("nums"), match.end("nums")
        if in_script(lo, hi):
            continue
        if match.group("punct") == ".":
            prefix_plain = RICH_TAG.sub("", parser_text[: match.start("punct")])
            if _NO_CITE_DOT_PREFIX.search(prefix_plain):
                continue
        nums = match.group("nums")
        nums_vis = _visible(nums)
        if not nums_vis:
            continue
        vis_start = len(_visible(RICH_TAG.sub("", parser_text[:lo])))
        mapped = [mapping.get(i) for i in range(vis_start, vis_start + len(nums_vis))]
        if any(idx is None for idx in mapped):
            continue
        glyph_idxs = [idx for idx in mapped if idx is not None]
        # 紧邻前导字符本身若也是上标（例如复杂上标片段的一部分），避免切碎。
        if vis_start > 0 and (prev_idx := mapping.get(vis_start - 1)) is not None and glyph_sup[prev_idx]:
            continue
        rows = {glyph_row[idx] for idx in glyph_idxs}
        if len(rows) != 1:
            continue
        # 所有数字字符必须严格满足上标几何，标点连接符（–、,、-）也须处于上标或同行小字。
        if not all(glyph_sup[idx] for ch, idx in zip(nums_vis, glyph_idxs, strict=True) if ch.isdigit()):
            continue
        replacements.append((lo, hi, f"<sup>{nums}</sup>"))
    if not replacements:
        return parser_text
    out = parser_text
    for lo, hi, rep in reversed(replacements):
        out = out[:lo] + rep + out[hi:]
    return out


def _restore_tags(original: str, replacement: str, *, spaces_only: bool = False) -> str:
    """把已对齐的富文本边界映射回替换文本，含脚本的内容必须完整对应或原本即坏字。"""
    if not RICH_TAG.search(original):
        return replacement
    plain = RICH_TAG.sub("", original)
    matcher = difflib.SequenceMatcher(None, plain, replacement, autojunk=False)
    old_to_new: dict[int, set[int]] = {}
    unchanged: set[int] = set()
    for op, a, a_end, b, b_end in matcher.get_opcodes():
        if op == "equal":
            unchanged.update(range(a, a_end))
        elif not (
            op == "replace"
            and a_end - a == b_end - b
            and ILLEGAL_CONTROL.fullmatch(plain[a:a_end]) is not None
            and all(not c.isspace() and not _bad(c) for c in replacement[b:b_end])
        ):
            continue
        # 原位恢复的字形也能锚定强调标签，尤其是独占片段首尾时。
        for i in range(a_end - a + 1):
            old_to_new.setdefault(a + i, set()).add(b + i)
    script_start: int | None = None
    script_new_start: int | None = None
    tags: list[tuple[int, str]] = []
    offset = 0
    for tag in RICH_TAG.finditer(original):
        pos = tag.start() - offset
        offset += len(tag[0])
        targets = old_to_new.get(pos, set())
        if not targets or (not spaces_only and len(targets) != 1):
            return original
        # 空格恰好落在标签边界时，留在相邻标签外面。
        mapped = min(targets) if tag[0].startswith("</") else max(targets)
        if tags and mapped < tags[-1][0]:
            return original
        if tag[0] in {"<sub>", "<sup>"}:
            script_start, script_new_start = pos, mapped
        elif tag[0] in {"</sub>", "</sup>"}:
            if script_start is None or script_new_start is None:
                return original
            span_orig = plain[script_start:pos]
            span_new = replacement[script_new_start:mapped]
            if spaces_only and span_orig != span_new:
                return original
            repaired_bad = any(_bad(c) for c in span_orig) and bool(span_new) and not any(c.isspace() for c in span_new)
            if not (all(i in unchanged for i in range(script_start, pos)) or repaired_bad):
                return original
            script_start = script_new_start = None
        tags.append((mapped, tag[0]))
    for pos, tag in reversed(tags):
        replacement = replacement[:pos] + tag + replacement[pos:]
    return replacement


def choose(parser_text: str, pdf_text: str) -> tuple[str, bool]:
    """返回 (采用的文字, 是否采用了 PDF 文字)。"""
    if not parser_text.strip():
        return (pdf_text, True) if pdf_text and not is_broken(pdf_text) else (parser_text, False)
    parser = _repair_chars(parser_text)
    pdf = _repair_chars(pdf_text)
    bad = sum(_bad(c) for c in parser)
    pdf_bad = sum(_bad(c) for c in pdf)
    if not pdf or pdf_bad >= bad:
        return parser_text, False
    a = "".join(c for c in parser if not _bad(c)).casefold()
    b = "".join(c for c in pdf if not _bad(c)).casefold()
    if not a:
        safe = bad <= 4 and pdf_bad == 0 and len(pdf) == bad
    else:
        matches = sum(m.size for m in difflib.SequenceMatcher(None, a, b, autojunk=False).get_matching_blocks())
        safe = matches >= MIN_SIMILARITY * len(a) and abs(len(pdf) - len(parser)) <= max(1, len(parser) // 4)
    if not safe:
        return parser_text, False
    text = _restore_tags(parser_text, pdf_text)
    if text == parser_text and pdf_bad == 0 and not re.search(r"</?[bi]>", parser_text):
        scripts = list(_SCRIPT.finditer(parser_text))
        if scripts and all(any(_bad(c) for c in m[2]) for m in scripts):
            return pdf_text, True
    return text, text != parser_text


_RESOURCE_ID = re.compile(r"(?:https?://|doi:\s*)[^\s<>]+", re.I)
_RESOURCE_DOTS = re.compile(r"^(?:https?://[A-Za-z0-9-]+(?:[.,][A-Za-z0-9-]+)+|doi:\s*10[.,]\d{4,9})(?=[/:?#]|$)", re.I)


def restore_url_punctuation(text: str, native: str) -> str:
    """仅在原生标识符确认时，补回域名、DOI 前缀与行尾斜杠的标点。"""
    native_ids = {m[0].rstrip(".,;!?)]}。") for m in _RESOURCE_ID.finditer(native)}

    def restore(match: re.Match[str]) -> str:
        resource = match[0].rstrip(".,;!?)]}。")
        if resource in native_ids:
            return match[0]
        prefix = _RESOURCE_DOTS.match(resource)
        if not prefix:
            return match[0]
        fixed = prefix[0].replace(",", ".") + resource[prefix.end() :]
        if fixed not in native_ids and match.end() == len(text) and resource == match[0] and fixed + "/" in native_ids:
            fixed += "/"
        return fixed + match[0][len(resource) :] if fixed in native_ids else match[0]

    return _RESOURCE_ID.sub(restore, text)
