"""块级解析结果的公式定位：只有块坐标与内容（行内公式写成 $LaTeX$、没有位置）时，
对照块内的 PDF 字符拆成行与片段，并推算每个行内公式的位置。

做法：把内容里公式之外的文字（字母数字与常用标点）与 PDF 字符序列对齐，两个已对上的锚点之间、
没被文字占用的那些 PDF 字符就是公式所在处，取其外接框。推算结果不合理（跨两行以上、字符远多于公式本身、
与相邻公式重叠）时放弃位置，该公式的字符按正文保留——宁可少一个公式，也不让一大块正文变成“公式”。
正文片段一律取自 PDF 字符（电子版论文的文字层比识别结果可靠）。
"""

import difflib
import re
import statistics
import unicodedata
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from itertools import groupby, pairwise
from math import ceil

from pdftr.domain.chars import Char
from pdftr.domain.geometry import Rect
from pdftr.domain.ir import BlockType
from pdftr.domain.layout import LayoutBlock, LayoutLine, LayoutSpan
from pdftr.domain.text import RICH_ATOM, RICH_TAG, UNIT_SYMBOL, is_pua
from pdftr.fusion.text_fix import chars_in, main_metrics, recover_dropped_chars, script_glyph, text_of

_FORMULA = re.compile(r"\$\$?([^$]+?)\$\$?")
_MAX_HEIGHT = 3.2  # 行内公式的高度最多约 3 个字号（跨一次行，或带上下标、分式）
_NORMAL_GLYPH_HEIGHT = 2.0  # Elsevier 正文和下标的字框约为字号的 1.64 倍。


_CONNECTIVE = r"(?:If|When|Where|Then|And|Or|For|With|Let)"
_LEADING_TEXT = re.compile(
    rf"^(?:\\(?:mathrm|text|textrm|operatorname)\s*\{{([A-Za-z\s]+)\}}|({_CONNECTIVE})(?=\s|$))\s*"
)
_SPLIT_WORD = re.compile(
    r"^(?:\\(?:mathrm|text)\s*\{\s*(\{\s*[A-Za-z]\s*\}|[A-Za-z])\s*\}|([A-Za-z]))"
    r"\s*(?:\{\s*:\s*\}|:|\\colon(?![A-Za-z]))\s*"
)
_TRAILING_MARK = re.compile(r"(?<![\\.,;:])(?:\\colon|(?:\\(?:mathrm|text)\s*)?\{\s*:\s*\}|([,;:.]))$")
_TRAILING_FRAGMENT = re.compile(r"\b[A-Za-z]*[a-z][A-Z][A-Za-z]*$")
_LATIN_ABBR = r"(?:i\s*\.\s*e\s*\.|e\s*\.\s*g\s*\.)"
_LEADING_PROSE = re.compile(
    rf"^(?:(?P<open>(?:\\left\s*)?\(\s*)?"
    rf"(?:\\(?:mathrm|text|textrm|operatorname)\s*\{{\s*(?P<wrapped_latin>{_LATIN_ABBR})(?P<in_comma>\s*,)?\s*\}}"
    rf"(?P<out_comma>\s*,)?|(?P<bare_latin>{_LATIN_ABBR})(?P<bare_comma>\s*,)?)(?P<sep>\s*)|"
    r"(?P<reference>(?:E\s*q\s*\.|\\(?:mathrm|text|operatorname)\s*\{\s*E\s*q\s*\.\s*\})"
    r"\s*(?:\\left\s*)?\(\s*\d+(?:\s*[a-z])?\s*(?:\\right\s*)?\)\s*,)\s*)"
)
_INNER_CONDITION = re.compile(
    r"(?<![A-Za-z\\])"
    r"(?:\\(?:mathrm|text|textrm|operatorname)\s*\{\s*(?P<w>i\s*f|w\s*h\s*e\s*n|w\s*h\s*e\s*r\s*e)\s*"
    r"(?P<ic>:|\\colon)?\s*\}\s*(?P<oc>:|\\colon)?|"
    r"(?P<bw>i\s*f|w\s*h\s*e\s*n|w\s*h\s*e\s*r\s*e)\s*(?P<bc>:|\\colon))\s*",
    re.I,
)
_TRAILING_RELATION = re.compile(
    r"(?<![=<>!:\\])(?P<op>=|\\geq(?![A-Za-z])|\\ge(?![A-Za-z])|≥|\\leq(?![A-Za-z])|\\le(?![A-Za-z])|≤|>|<)$"
)
_SCALAR_START = re.compile(r"^\s*[+-−]?\d+(?:\.\d+)?%?(?![A-Za-z])")
_RELATION_TEXT = {
    "=": "=",
    r"\geq": "≥",
    r"\ge": "≥",
    "≥": "≥",
    r"\leq": "≤",
    r"\le": "≤",
    "≤": "≤",
    ">": ">",
    "<": "<",
}
_RELATION_CHARS = ("=", "≥", "≤", ">", "<")
_HAS_MATH_ATOM = re.compile(r"[A-Za-z0-9\\α-ωΑ-Ω]")
_TAIL_SCRIPT = re.compile(r";\s*(?:\{\s*\^\s*(?:\{(\d+)\}|(\d+))\s*\}|\^\s*\{(\d+)\}|\(\s*(\d+)\s*\))$")
_TAIL_POSSESSIVE = re.compile(r"(?:'|\{\s*'\s*\}|\\prime|\^\s*\{\s*\\prime\s*\})\s*s$")
_TAIL_WORD = re.compile(r"\\(?:mathrm|text)\s*\{\s*([a-z](?:\s*[a-z]){2,})\s*\}$")
_TAIL_SUB_SEMICOLON = re.compile(r"_\s*\{\s*;\s*\}$")
MATH_WORDS = frozenset(
    "arccos arcsin arctan arg cos cosh cot coth csc deg det dim erf exp gcd inf ker lcm lim liminf limsup "
    "log max min mod Pr prob rank sec sign sgn sin sinh sup tan tanh trace tr grad div curl diag span "
    "abs ceil floor norm card var cov std mean med median argmax argmin const "
    "mol rad deg rpm min sec hour day byte bit kwh mwh mpa kpa mhz khz ghz ohm dba ppm ppb".lower().split()
)
_TEX_TOKEN = re.compile(r"\\(?:begin|end)\{[^{}]+\}|\\(?:left|right)\s*[.|]|\\(?:[a-zA-Z]+|.)|.", re.S)
_OPEN = {
    "(": ")",
    "[": "]",
    "{": "}",
    r"\{": r"\}",
    r"\langle": r"\rangle",
    r"\lvert": r"\rvert",
    r"\lVert": r"\rVert",
    r"\left|": r"\right|",
}
_CLOSE = frozenset(_OPEN.values())
_EDGE_OPEN = re.compile(r"^(?:\\left\s*)?([(\[])")
_EDGE_CLOSE = re.compile(r"(?:\\(?:left|right)\s*)?([()\[\]])$")
_INTERVAL = re.compile(r"^[\[(][^;]*,[^;]*[)\]]$")
MATH_FONT = re.compile(
    r"(?:STIX.*Math|CMSY|CMMI|CMEX|CMR\d|LMMath|LatinModernMath|CambriaMath|MathJax|Symbol|MSAM|MSBM)", re.I
)


def _delimiters(latex: str) -> tuple[set[int], list[tuple[int, str]]]:
    """扫描 LaTeX 外层边界。转义间距和环境内的分号不属于正文。"""
    stack: list[tuple[int, str, str]] = []
    surface: set[int] = set()
    unmatched: list[tuple[int, str]] = []
    for match in _TEX_TOKEN.finditer(latex):
        token, pos = match[0].replace(" ", "") if match[0].startswith("\\") else match[0], match.start()
        if not stack:
            surface.add(pos)
        if token in _OPEN:
            stack.append((pos, token, _OPEN[token]))
        elif token.startswith(r"\begin{"):
            stack.append((pos, token, r"\end{" + token[7:]))
        elif token in _CLOSE or token.startswith(r"\end{"):
            if stack and (
                stack[-1][2] == token
                or (token in {")", "]"} and stack[-1][1] in {"(", "["} and "," in latex[stack[-1][0] : pos])
            ):
                stack.pop()
            else:
                unmatched.append((pos, token))
    unmatched.extend((pos, token) for pos, token, _ in stack)
    return surface, unmatched


def _independent(latex: str) -> bool:
    if not latex or _delimiters(latex)[1] or re.search(r"^[=<>;,*/]|[=<>;,+\-*/]$", latex):
        return False
    return bool(re.search(r"\d|[=<>_^+*/−-]|\\[A-Za-z]+|[()[\]]", latex) or re.fullmatch(r"[A-Za-zα-ωΑ-Ω]", latex))


def _split_inner_condition(latex: str) -> list[str]:
    """拆分公式内部吞入的条件词+冒号（如 H_0 if: F \\geq），仅作用于外层且左右括号分别完整。"""
    surface, _ = _delimiters(latex)
    for match in _INNER_CONDITION.finditer(latex):
        if match.start() not in surface or not (match["ic"] or match["oc"] or match["bc"]):
            continue
        left = latex[: match.start()].rstrip()
        right = latex[match.end() :].lstrip()
        if (
            not left
            or not right
            or left.endswith(("_", "^", "{", "\\"))
            or not _HAS_MATH_ATOM.search(left)
            or not _HAS_MATH_ATOM.search(right)
            or _delimiters(left)[1]
            or _delimiters(right)[1]
        ):
            continue
        word = "".join((match["w"] or match["bw"]).split())
        return [left, f" {word}: ", *_split_inner_condition(right)]
    return [latex]


def _boundary_parts(latex: str) -> tuple[str, list[str], str]:
    prefix = suffix = ""
    if (lead := _LEADING_PROSE.match(latex)) and lead.end() < len(latex):
        if lead["wrapped_latin"] or lead["bare_latin"]:
            has_comma = bool(lead["in_comma"] or lead["out_comma"] or lead["bare_comma"])
            rest = latex[lead.end() :]
            if (has_comma or bool(lead["sep"])) and _HAS_MATH_ATOM.search(rest):
                latin = "".join((lead["wrapped_latin"] or lead["bare_latin"]).split())
                prefix = ("(" if lead["open"] else "") + latin + ("," if has_comma else "") + " "
                latex = rest
        else:
            ref = "".join(lead["reference"].split())
            ref = re.sub(r"\\(?:mathrm|text|operatorname)\{Eq\.\}", "Eq.", ref)
            ref = re.sub(r"\\(?:left|right)", "", ref)
            prefix = re.sub(r"Eq\.\((\d+[a-z]?)\)", r"Eq. (\1)", ref) + " "
            latex = latex[lead.end() :]
    surface, _ = _delimiters(latex)
    for pattern in (_TAIL_SCRIPT, _TAIL_POSSESSIVE, _TAIL_WORD):
        tail = pattern.search(latex)
        if tail is None or tail.start() not in surface:
            continue
        body = latex[: tail.start()].rstrip()
        if not body or body.endswith(("_", "^", "\\")):
            continue
        if pattern is _TAIL_SCRIPT:
            number = next(n for n in tail.groups() if n is not None)
            suffix = f"; ({number})" if tail[4] else f"; <sup>{number}</sup>"
        elif pattern is _TAIL_POSSESSIVE:
            suffix = "'s"
        else:
            word = "".join(tail[1].split())
            if word in MATH_WORDS or body.endswith((r"\,", r"\;", r"\!")):
                continue
            suffix = " " + word
        latex = body
        break
    if (sub_semi := _TAIL_SUB_SEMICOLON.search(latex)) and sub_semi.start() in surface and sub_semi.start() > 0:
        latex, suffix = latex[: sub_semi.start()].rstrip(), ";" + suffix
    if latex and not latex.endswith(r"\right.") and not _INTERVAL.fullmatch(latex):
        _, unmatched = _delimiters(latex)
        leading = _EDGE_OPEN.match(latex)
        if leading and (leading.start(1), leading[1]) in unmatched and leading.end() < len(latex):
            prefix += leading[1]
            latex = latex[leading.end() :].lstrip()
        _, unmatched = _delimiters(latex)
        closing = _EDGE_CLOSE.search(latex)
        if closing and (closing.start(1), closing[1]) in unmatched and closing.start() > 0:
            latex, suffix = latex[: closing.start()].rstrip(), closing[1] + suffix
    cond_items = _split_inner_condition(latex)
    if len(cond_items) > 1:
        return prefix, cond_items, suffix
    surface, _ = _delimiters(latex)
    cuts = [i for i, char in enumerate(latex) if char == ";" and i in surface]
    bounds = [-1, *cuts, len(latex)]
    pieces = [latex[a + 1 : b].strip() for a, b in pairwise(bounds)]
    if cuts and all(map(_independent, pieces)):
        alternating: list[str] = [pieces[0]]
        for piece in pieces[1:]:
            alternating.extend(("; ", piece))
        return prefix, alternating, suffix
    return prefix, [latex], suffix


def _strip_trailing_relation(latex: str, after: str) -> tuple[str, str]:
    """当公式末尾残留孤立关系符且右侧紧跟纯数字/简单标量时，将关系符剥离为正文。"""
    if not _SCALAR_START.match(RICH_TAG.sub("", after)):
        return latex, after
    match = _TRAILING_RELATION.search(latex)
    if match is None:
        return latex, after
    surface, _ = _delimiters(latex)
    if match.start() not in surface:
        return latex, after
    body = latex[: match.start()].rstrip()
    if not body or body.endswith(("_", "^", "{", "\\", "=", "<", ">", "!", ":")) or not _HAS_MATH_ATOM.search(body):
        return latex, after
    op_text = _RELATION_TEXT[match["op"]]
    new_after = (op_text + after) if after[:1].isspace() else f"{op_text} {after}"
    return body, new_after


def _content_parts(content: str, unchanged: dict[int, int] | None = None, *, trailing_after: str = "") -> list[str]:
    """先还原被公式边界吞掉的正文，供字符对齐和扫描页共用。"""
    raw = _FORMULA.split(content)
    parts = [raw[0]]
    for i in range(1, len(raw), 2):
        latex, after = raw[i].strip(), raw[i + 1]
        original = latex
        if lead := _LEADING_TEXT.match(latex):
            word = "".join((lead.group(1) or lead.group(2)).split())
            if re.fullmatch(_CONNECTIVE, word):
                parts[-1] = " ".join(filter(None, (parts[-1].rstrip(), word))) + " "
                latex = latex[lead.end() :]
        before = parts[-1].rstrip()
        if _TRAILING_FRAGMENT.search(before) and (lead := _SPLIT_WORD.match(latex)):
            letter = (lead.group(1) or lead.group(2)).strip("{}").strip()
            if letter.isupper() and lead.end() < len(latex):
                parts[-1] = before + letter + ": "
                latex = latex[lead.end() :]
        if mark := _TRAILING_MARK.search(latex):
            body = latex[: mark.start()].rstrip()
            if body and mark.start() in _delimiters(latex)[0] and not body.endswith(("_", "^", "{", "\\")):
                after = (mark.group(1) or ":") + after
                latex = body
                if latex.isdecimal():
                    parts[-1] += latex
                    latex = ""
        if latex:
            prefix, items, suffix = _boundary_parts(latex)
            if not suffix:
                if after.strip() or not trailing_after or i + 2 < len(raw):
                    items[-1], after = _strip_trailing_relation(items[-1], after)
                else:
                    stripped_item, synthetic = _strip_trailing_relation(items[-1], trailing_after)
                    if stripped_item != items[-1]:
                        items[-1] = stripped_item
                        op_text = synthetic[: len(synthetic) - len(trailing_after)].strip()
                        if op_text:
                            after = f" {op_text}"
            parts[-1] += prefix
            if unchanged is not None and items == [original]:
                unchanged[len(parts) // 2] = i // 2
            parts.extend(items[:-1])
            parts.extend((items[-1], suffix + after))
        else:
            parts[-1] += after
    return parts


def _key(c: str) -> str:
    """对齐锚点只用字母数字：标点在公式内部也大量出现（括号、逗号、省略号），用作锚点会对到公式里去。"""
    return c.lower() if c.isalnum() else ""


@dataclass
class Located:
    latex: str
    chars: list[int]  # 公式占用的 PDF 字符下标（块内）；空表示没找到位置


def _words(text: str) -> list[str]:
    return [w.lower() for w in re.findall(r"[^\W_]+", RICH_TAG.sub("", text))]


def locate_formulas(
    content: str,
    chars: Sequence[Char],
    rows: Sequence[int] | None = None,
    *,
    trailing_after: str = "",
) -> list[Located]:
    """按内容里出现的顺序返回每个行内公式及其占用的 PDF 字符。rows 为各字符所在的视觉行（默认用 PyMuPDF 行号）。

    按词对齐：连续几个词组成的短语在段落里基本唯一，对齐算法会先锁定它们；按字符对齐时最长匹配只有一个词，
    重复出现的词（如两处“layers”）容易配错位置，后面整段错位。
    """
    pieces = _content_parts(content, trailing_after=trailing_after)  # 偶数下标是文字，奇数下标是公式
    seq: list[str] = []
    owner: list[int] = []  # 每个词属于哪个文字片段
    for i in range(0, len(pieces), 2):
        for w in _words(pieces[i]):
            seq.append(w)
            owner.append(i)
    # PDF 的词：字母数字连续段，遇到其他字符或换行即断开（换行处常缺空格，如“respectively,with”）
    row = list(rows) if rows is not None else [c.line for c in chars]
    pdf: list[str] = []
    spans: list[list[int]] = []  # 每个词占用的字符下标
    for k, c in enumerate(chars):
        if _key(c.c):
            if spans and spans[-1][-1] == k - 1 and row[k] == row[k - 1]:
                pdf[-1] += _key(c.c)
                spans[-1].append(k)
            else:
                pdf.append(_key(c.c))
                spans.append([k])
    matcher = difflib.SequenceMatcher(None, seq, pdf, autojunk=False)
    matched: dict[int, list[int]] = {}  # 内容里的词下标 → 对上的 PDF 字符下标
    for a, b, n in matcher.get_matching_blocks():
        for k in range(n):
            matched[a + k] = spans[b + k]
    used = {k for idx in matched.values() for k in idx}
    sizes = sorted(c.size for c in chars)
    body = sizes[len(sizes) // 2] if sizes else 10.0  # 块的正文字号：公式里多是下标小字，不能拿公式自己的字号作基准

    # 每个公式落在“前后两个已对上的词之间”；中间没有词的相邻公式（如“$a$, $b$”）会分到同一段
    ranges: list[tuple[int, int]] = []
    for i in range(1, len(pieces), 2):
        before = [matched[j][-1] for j, o in enumerate(owner) if o < i and j in matched]
        after = [matched[j][0] for j, o in enumerate(owner) if o > i and j in matched]
        ranges.append((max(before) + 1 if before else 0, min(after) if after else len(chars)))

    out: list[Located] = []
    n = 0
    while n < len(ranges):
        group = n
        while group + 1 < len(ranges) and ranges[group + 1] == ranges[n]:
            group += 1
        lo, hi = ranges[n]
        free = [k for k in range(lo, hi) if k not in used and not chars[k].c.isspace()]
        separators = [pieces[2 * m + 2] for m in range(n, group)]  # 相邻公式之间的文字（只有标点空白）
        for m, part in zip(range(n, group + 1), _split(free, chars, separators), strict=True):
            latex = pieces[2 * m + 1].strip()
            part = _trim(part, chars, pieces[2 * m], pieces[2 * m + 2] if 2 * m + 2 < len(pieces) else "")
            part = _one_line(part, chars, row)
            out.append(Located(latex, part if _plausible(part, chars, latex, body) else []))
        n = group + 1
    return out


def _trim(part: list[int], chars: Sequence[Char], before: str, after: str) -> list[int]:
    """公式前后紧挨的标点（如句末的“.”、括号）属于正文：前文结尾、后文开头的标点从公式范围里还回去。"""
    part = list(part)
    before, after = RICH_TAG.sub("", before), RICH_TAG.sub("", after)
    lead = re.match(r"[^\w]*", after.lstrip()).group(0) if after else ""  # type: ignore[union-attr]
    for c in reversed([c for c in lead if not c.isspace()]):
        if part and chars[part[-1]].c == c:
            part.pop()
    trail = re.search(r"[^\w]*$", before.rstrip()).group(0) if before else ""  # type: ignore[union-attr]
    for c in [c for c in trail if not c.isspace()]:
        if part and chars[part[0]].c == c:
            part.pop(0)
    return part


def _one_line(part: list[int], chars: Sequence[Char], row: list[int]) -> list[int]:
    """公式主体只取一行（字母数字最多的那行）；只有真的换行时（主体延伸到行尾、下一行的部分从行首开始）
    才保留下一行的部分。否则相邻行混进来的字符会让公式框高出一两行。"""
    if not part:
        return part
    counts: dict[int, int] = {}
    for k in part:
        counts[row[k]] = counts.get(row[k], 0) + (1 if chars[k].c.isalnum() else 0)
    main = max(counts, key=lambda r: (counts[r], -r))
    keep = [k for k in part if row[k] == main]
    rest = [k for k in part if row[k] == main + 1]
    in_main = [k for k in range(len(chars)) if row[k] == main and chars[k].c.isalnum()]
    in_next = [k for k in range(len(chars)) if row[k] == main + 1 and chars[k].c.isalnum()]
    wraps = rest and keep and in_main and in_next and max(in_main) <= max(keep) and min(in_next) >= min(rest)
    return sorted(keep + rest) if wraps else keep


def _split(free: list[int], chars: Sequence[Char], separators: list[str]) -> list[list[int]]:
    """在一段字符里按分隔标点切成 len(separators)+1 份；找不到分隔处时只给第一个公式，其余为空。"""
    parts: list[list[int]] = []
    rest = free
    for sep in separators:
        mark = [c for c in sep if not c.isspace()]
        surface, _ = _delimiters("".join(chars[k].c for k in rest))
        candidates = [p for p in surface if mark and [chars[k].c for k in rest[p : p + len(mark)]] == mark]
        cut = candidates[0] if len(candidates) == 1 else None
        if cut is None:
            return [free] + [[] for _ in separators]
        parts.append(rest[:cut])
        rest = rest[cut + len(mark) :]
    return [*parts, rest]


def visual_lines(chars: Sequence[Char]) -> list[list[Char]]:
    """按位置重建视觉上的行：PyMuPDF 把上下标拆成单独的行，竖直中心与主行相距不到 0.6 个字号的并回主行。

    不能用字框重叠来判断：字框按字体上下边界计算，相邻两行正文的字框本来就互相重叠。
    """

    def center(cs: list[Char]) -> float:
        return statistics.median(c.bbox.center[1] for c in cs)

    by_line: dict[int, list[Char]] = {}
    for c in chars:
        by_line.setdefault(c.line, []).append(c)
    groups: list[list[list[Char]]] = []  # 每组若干 PyMuPDF 行，第一个是主行（字最多）
    metrics = {id(line): main_metrics(line) for line in by_line.values()}
    for line in sorted(by_line.values(), key=center):
        size, baseline = metrics[id(line)]
        for g in reversed(groups):
            main = max(g, key=len)
            main_size, main_baseline = metrics[id(main)]
            gap = (
                abs(baseline - main_baseline)
                if baseline is not None and main_baseline is not None
                else abs(center(line) - center(main))
            )
            if gap < 0.6 * max(size, main_size):
                g.append(line)
                break
            if center(line) - center(main) > 2 * max(size, main_size):
                groups.append([line])
                break
        else:
            groups.append([line])
    rows = [sorted((c for line in g for c in line), key=lambda c: c.bbox.x0) for g in groups]
    return sorted(rows, key=lambda r: center(r))


def _plausible(span: list[int], chars: Sequence[Char], latex: str, body: float) -> bool:
    if not span:
        return False
    normal = [chars[k] for k in span if chars[k].bbox.height <= _NORMAL_GLYPH_HEIGHT * chars[k].size]
    normal = normal or [chars[k] for k in span]
    height = max(c.bbox.y1 for c in normal) - min(c.bbox.y0 for c in normal)  # 根号等超高字框不计入
    # LaTeX 里的命令名（\mathbb、\frac）会多算字母，按 3 倍再加余量放宽；超出说明把正文也圈进来了
    letters = sum(1 for c in re.sub(r"\\[A-Za-z]+", "", latex) if c.isalnum())
    glyphs = sum(1 for k in span if chars[k].c.isalnum())
    return height <= _MAX_HEIGHT * body and glyphs <= 3 * letters + 4


def _box(chars: Sequence[Char]) -> Rect:
    return Rect(
        x0=min(c.bbox.x0 for c in chars),
        y0=min(c.bbox.y0 for c in chars),
        x1=max(c.bbox.x1 for c in chars),
        y1=max(c.bbox.y1 for c in chars),
    )


def _formula_box(
    part: Sequence[Char], centers: Sequence[float], first: int, last: int, rows: Sequence[Sequence[Char]] | None = None
) -> Rect:
    """左右覆盖全部字形，上下只避开与公式水平投影重叠的邻行字形。"""
    box = _box(part)
    normal = _box([c for c in part if c.bbox.height <= _NORMAL_GLYPH_HEIGHT * c.size] or part)
    if any(c.c == "√" for c in part):
        others = [c for c in part if c.c != "√"]
        if others:
            radical_top = min(c.bbox.y0 for c in others) - 0.25 * max(c.size for c in part)
            if normal.y0 < radical_top < normal.y1:
                normal = normal.model_copy(update={"y0": radical_top})
    top, bottom = normal.y0, normal.y1
    if first:
        top = max(top, _neighbor_limit(normal, box, part, centers, rows, first, above=True))
    if last + 1 < len(centers):
        bottom = min(bottom, _neighbor_limit(normal, box, part, centers, rows, last, above=False))
    return Rect(x0=box.x0, y0=top, x1=box.x1, y1=bottom) if top < bottom else normal


def _neighbor_limit(
    normal: Rect,
    box: Rect,
    owned: Sequence[Char],
    centers: Sequence[float],
    rows: Sequence[Sequence[Char]] | None,
    index: int,
    *,
    above: bool,
) -> float:
    other = index - 1 if above else index + 1
    midpoint = (centers[index] + centers[other]) / 2
    if not owned or rows is None or len(rows) != len(centers):
        return midpoint
    neighbors = [c.bbox for c in rows[other] if c.c.strip() and c.bbox.x1 > box.x0 - 0.5 and c.bbox.x0 < box.x1 + 0.5]
    if not neighbors:
        return centers[other]
    size, baseline = main_metrics(rows[index])
    tall = [c.bbox for c in owned if c.bbox.height > 1.4 * c.size and not script_glyph(c, size, baseline)]
    cy = centers[index]
    if above:
        edge = max(b.y1 for b in neighbors)
        if any(b.y0 <= normal.y0 + 0.5 and b.y0 < edge for b in tall):
            return midpoint
        limit = edge + 0.2 if normal.y0 >= edge + 0.2 else max(min(midpoint, edge + 0.2), (normal.y0 + edge) / 2)
        # 邻行的字体框会盖过本行上标。保留确认归属的小字，裁图再按邻字墨迹收边。
        upper = min((c.bbox.y0 for c in owned if _is_strict_superscript(c, size, baseline, cy)), default=limit)
        return min(max(centers[other], limit), upper)
    edge = min(b.y0 for b in neighbors)
    if any(b.y1 >= normal.y1 - 0.5 and b.y1 > edge for b in tall):
        return midpoint
    limit = edge - 0.2 if normal.y1 <= edge - 0.2 else min(max(midpoint, edge - 0.2), (normal.y1 + edge) / 2)
    return min(centers[other], limit)


def _flush_text(run: list[Char], spans: list[LayoutSpan]) -> None:
    """把攒下的正文字符输出为一个文字片段并清空。"""
    # 同一视觉行内已按横坐标排好；text_of 会按原始行号重排（上下标单独成行会被排到后面），这里抹平行号
    text = text_of([c.model_copy(update={"line": 0}) for c in run]) if run else ""
    if text.strip():
        spans.append(LayoutSpan(kind="text", content=text, bbox=_box(run)))
    run.clear()


_TORN_DELIMITERS = {("(", ")"), ("[", "]"), (r"\{", r"\}"), (r"\langle", r"\rangle")}
_BRIDGE_OPERATORS = ",;:=+-−*/<>≤≥·×|"
_BRIDGE_VECTOR_NEIGHBORS = frozenset(_BRIDGE_OPERATORS) - {";", ":"}
_BRIDGE_SYMBOL = f"[{re.escape(_BRIDGE_OPERATORS)}]"
_BRIDGE_TERM = r"\d+(?:\.\d+)?|[A-Za-z]{1,8}"
_MATH_BRIDGE = re.compile(
    rf"{_BRIDGE_SYMBOL}|{_BRIDGE_SYMBOL}?\s*(?:{_BRIDGE_TERM})"
    rf"(?:\s*{_BRIDGE_SYMBOL}\s*(?:{_BRIDGE_TERM})){{0,2}}\s*{_BRIDGE_SYMBOL}?"
)
_BRIDGE_WORD = re.compile(r"[A-Za-z]+")
_BRIDGE_STOP_WORDS = frozenset(
    {"and", "or", "if", "in", "of", "to", "as", "is", "are", "be", "by", "for", "with", "from", "where", "when",
     "then", "than", "the", "that", "this", "not", "vs"}
)  # fmt: skip
_BRIDGE_MATH_WORDS = MATH_WORDS - {"m", "g", "s"}
_BRIDGE_LATEX = str.maketrans({"−": "-", "×": r"\times ", "·": r"\cdot ", "≤": r"\le ", "≥": r"\ge "})


def _complementary_delimiters(left: str, right: str) -> bool:
    _, opens = _delimiters(left)
    _, closes = _delimiters(right)
    return len(opens) == len(closes) == 1 and (opens[0][1], closes[0][1]) in _TORN_DELIMITERS


def _math_bridge_latex(text: str, chars: Sequence[Char]) -> str | None:
    glyphs = [
        glyph
        for glyph in sorted(chars, key=lambda c: (c.line, c.bbox.x0))
        for char in unicodedata.normalize("NFKC", glyph.c)
        if not char.isspace()
    ]
    pieces: list[str] = []
    end = 0
    for match in _BRIDGE_WORD.finditer(text):
        word = match[0]
        if word.lower() in _BRIDGE_STOP_WORDS:
            return None
        before = text[: match.start()].rstrip()[-1:]
        after = text[match.end() :].lstrip()[:1]
        neighbors = {before, after}
        offset = len("".join(text[: match.start()].split()))
        token_chars = glyphs[offset : offset + len(word)]
        if len(word) == 1 and token_chars[0].bold and neighbors & _BRIDGE_VECTOR_NEIGHBORS:
            rendered = rf"\mathbf{{{word}}}"
        elif (word.lower() in _BRIDGE_MATH_WORDS and neighbors.intersection(_BRIDGE_OPERATORS)) or all(
            MATH_FONT.search(c.font) or c.italic for c in token_chars
        ):
            rendered = word
        else:
            return None
        pieces.extend((text[end : match.start()].translate(_BRIDGE_LATEX), rendered))
        end = match.end()
    pieces.append(text[end:].translate(_BRIDGE_LATEX))
    return "".join(pieces).rstrip()


def merge_torn_formulas(line: LayoutLine, chars: Sequence[Char]) -> LayoutLine:
    """只合并两端括号互补且中间字形唯一归属的公式。"""
    spans = line.spans.copy()
    body_size: float | None = None
    i = 0
    while i + 2 < len(spans):
        left, middle, right = spans[i : i + 3]
        bridge = middle.content.strip()
        if (
            (left.kind, middle.kind, right.kind) == ("inline_formula", "text", "inline_formula")
            and left.located and right.located
            and len(bridge) <= 16 and _MATH_BRIDGE.fullmatch(bridge)
            and left.bbox.center[0] < middle.bbox.center[0] < right.bbox.center[0]
            and _complementary_delimiters(left.content, right.content)
        ):  # fmt: skip
            boxes = (left.bbox, middle.bbox, right.bbox)
            if body_size is None:
                sizes = [glyph.size for glyph in chars_in(chars, line.bbox, tol=0)]
                if not sizes:
                    return line
                body_size = statistics.median(sizes)
            if not all(
                -0.3 * body_size <= b.bbox.x0 - a.bbox.x1 <= 1.5 * body_size for a, b in pairwise((left, middle, right))
            ):
                i += 1
                continue
            owned: list[list[Char]] = [[], [], []]
            box = Rect.of(
                (min(b.x0 for b in boxes), min(b.y0 for b in boxes), max(b.x1 for b in boxes), max(b.y1 for b in boxes))
            )
            for glyph in chars_in(chars, box, tol=0):
                if glyph.c.isspace():
                    continue
                matches = [n for n, b in enumerate(boxes) if b.contains_point(*glyph.bbox.center)]
                if len(matches) != 1:
                    break
                owned[matches[0]].append(glyph)
            else:
                inner = owned[1]
                if (
                    all(owned)
                    and text_of(inner).replace(" ", "") == "".join(bridge.split())
                    and len(visual_lines([c for group in owned for c in group])) == 1
                    and (latex_bridge := _math_bridge_latex(bridge, inner)) is not None
                ):
                    latex = " ".join((left.content.rstrip(), latex_bridge, right.content.lstrip()))
                    if not _delimiters(latex)[1]:
                        spans[i : i + 3] = [left.model_copy(update={"content": latex, "bbox": box})]
        i += 1
    return line.model_copy(update={"spans": spans})


_NATIVE_FONT_CMD = re.compile(r"\\(?:mathrm|text|textrm|operatorname|mathsf|mathbf|mathit|rm|sf)\s*\{([^{}\\]*)\}")
_NATIVE_FONT_GROUP = re.compile(r"\{\s*\\(?:sf|rm|it|bf)\s+([^{}\\]*)\}")
_BARE_FONT_SWITCH = re.compile(
    r"\\(?:sf|rm|it|bf|tt|cal|displaystyle|textstyle|scriptstyle|scriptscriptstyle)(?![A-Za-z])"
)
_TRAILING_BARE_FONT_SWITCH = re.compile(rf"(?:\s*{_BARE_FONT_SWITCH.pattern})+$")
_NATIVE_COLON_UNIT = re.compile(r"\\colon(?![A-Za-z])|\{\s*:\s*\}|:")
_ITALIC_MATH_FONT = re.compile(r"CMMI", re.I)
_BLACKBOARD_FONT = re.compile(r"MSBM|BBOLD|DSROM|BBO|DoubleStruck|Blackboard", re.I)
_BLACKBOARD_UNICODE = frozenset("ℝℕℤℚℂℙℍ") | frozenset(map(chr, range(0x1D538, 0x1D551)))
_EXTRA_MATH_LETTERS = frozenset("ℎℏℓ℘ℯℴ")
_SET_RELATIONS = {"∈": r"\in", "∉": r"\notin", "⊂": r"\subset", "⊆": r"\subseteq", "⊃": r"\supset",
                  "⊇": r"\supseteq", "→": r"\to", "↦": r"\mapsto"}  # fmt: skip
_CODOMAIN_TRIGGER = frozenset("→↦∈∉⊂⊆⊃⊇=")
_HAS_MAPPING_ARROW = re.compile(r"(?:\\(?:to|rightarrow|longrightarrow|mapsto)(?![A-Za-z])|→)")
_TRAILING_ARROW = re.compile(r"(?:\\(?:to|rightarrow|longrightarrow|mapsto)(?![A-Za-z])|→)\s*$")
_MAPPING_COLON = re.compile(r"\\colon(?![A-Za-z])|:")
_DOUBLE_SPACE = re.compile(r"\s{2,}")
_BEFORE_MATHBB_SPACE = re.compile(r"(?<=[)\]}A-Za-z0-9])\s+(?=\\mathbb\s*\{)")
_GRAZED_PREFIX = re.compile(r"(?<![A-Za-z])([a-z]{1,6})(\s*)$")
_GRAZED_COMMON_WORDS = frozenset({
    "if", "of", "in", "to", "as", "by", "at", "for", "the", "with", "from", "when", "where", "then", "than", "that",
})  # fmt: skip
_LEADING_DOT = re.compile(r"^\s*\\dot(?![A-Za-z])\s*\{")
_DOT_GLYPHS = frozenset("\u0307\u02d9˙")
_BAR_GLYPHS = frozenset("\u0304\u0305\u00af\u02c9¯ˉ\u203e")
_PRIME_GLYPHS = frozenset("'\u2032\u2033\u2034′″‴`´’‘")
_SPACING_BACKSLASH_CMD = re.compile(r"(?<!\\)\\[ \t]+([:;,!])")
_RELATION_NEIGHBOR_LEFT = re.compile(
    r"(?:\\(?:leq|le|geq|ge|approx|equiv|neq|ne|in|notin|subset|subseteq|to|mapsto)(?![A-Za-z])|[=<>≤≥≠≈])$"
)
_RELATION_NEIGHBOR_RIGHT = re.compile(
    r"^(?:\\(?:leq|le|geq|ge|approx|equiv|neq|ne|in|notin|subset|subseteq|to|mapsto)(?![A-Za-z])|[=<>≤≥≠≈])"
)
_FAKE_STACKREL_EQ = re.compile(r"\\stackrel\s*\{\s*\\cdot\s*\}\s*\{\s*=\s*\}")
_REDUNDANT_MATHBF_BLACKBOARD = re.compile(r"\\mathbf\s*\{\s*(\\mathbb\s*\{[^{}]+\}|\\mathbb\s+[A-Z])\s*\}")
_SPURIOUS_PRIME = re.compile(r"\s*\^\s*(?:\{\s*\\prime\s*\}|\\prime(?![A-Za-z]))")
_SPLIT_MATH_OPS = tuple(
    (
        op,
        re.compile(rf"(?<![A-Za-z\\]){r'\s+'.join(op)}(?=\s*(?:[_^(]|\\left\s*\())"),
    )
    for op in ("log", "exp", "sin", "cos", "max", "min")
)
_TRAILING_CITATION_BRACKET = re.compile(
    r"\s*(?:\\left\s*)?\[\s*(\d(?:\s*\d)*(?:\s*[,;\-–—]\s*\d(?:\s*\d)*)*)\s*(?:\\right\s*)?\]$"
)
_DOT_NUMERIC_NOTE = re.compile(r"\\cdot\^(?:\{([0-9]{1,2})\}|([0-9]))")
_NON_CITABLE_LATEX_TAIL = re.compile(r"(?:\\(?:in|notin|subset|subseteq|to|mapsto|sim)(?![A-Za-z])|[=,+*/(\[{^_-])$")
_UNDERSCORE_LEFT_IDENT = re.compile(r"(?<![A-Za-z0-9_])([A-Za-z][A-Za-z0-9]{1,24})_\s*$")
_UNDERSCORE_RIGHT_IDENT = re.compile(
    r"^\s*(?:[.,_]\s*)?([A-Za-z](?:\s*[A-Za-z0-9]){1,24})(?=\s*(?:[=<>≤≥!]|\\[A-Za-z]|$))"
)


def _nearest_center(centers: Sequence[float], y: float) -> int:
    return min(range(len(centers)), key=lambda i: abs(centers[i] - y))


def _blackboard_letter(ch: Char) -> str | None:
    if ch.c in _BLACKBOARD_UNICODE:
        letter = unicodedata.normalize("NFKC", ch.c)
        return letter if re.fullmatch("[A-Z]", letter) else None
    return ch.c if len(ch.c) == 1 and ch.c in "RNZQCKEPH" and _BLACKBOARD_FONT.search(ch.font) else None


def _is_math_glyph(ch: Char) -> bool:
    return (
        bool(MATH_FONT.search(ch.font))
        or (len(ch.c) == 1 and 0x1D400 <= ord(ch.c) <= 0x1D7FF)
        or ch.c in _EXTRA_MATH_LETTERS
        or _blackboard_letter(ch) is not None
    )


def _is_strict_superscript(ch: Char, body_size: float, baseline: float | None, row_cy: float) -> bool:
    if ch.size > 0.85 * body_size:
        return False
    if baseline is not None and ch.origin_y is not None:
        return baseline - ch.origin_y >= 0.15 * body_size
    return row_cy - ch.bbox.center[1] >= 0.12 * body_size


def _has_unknown_accent_glyph(chars: Sequence[Char]) -> bool:
    return any(
        is_pua(c.c) or any(unicodedata.category(ch) in {"Mn", "Sk"} for ch in unicodedata.normalize("NFD", c.c))
        for c in chars
    )


def _has_overhead_mark(
    chars: Sequence[Char],
    *,
    max_height_ratio: float = 0.45,
    min_lift_ratio: float = 0.20,
    allowed_chars: frozenset[str] | None = None,
) -> bool:
    max_size = max(c.size for c in chars)
    main = [c for c in chars if c.bbox.height > 0.45 * max_size]
    if not main:
        return False
    return any(
        c is not m
        and (allowed_chars is None or c.c in allowed_chars)
        and c.bbox.height <= max_height_ratio * m.size
        and c.bbox.center[1] < m.bbox.center[1] - min_lift_ratio * m.size
        and m.bbox.x0 - 2.0 <= c.bbox.center[0] <= m.bbox.x1 + 2.0
        for m in main
        for c in chars
    )


def _has_native_dot_accent(chars: Sequence[Char]) -> bool:
    return bool(
        chars
        and (
            any(c.c in _DOT_GLYPHS or "\u0307" in unicodedata.normalize("NFD", c.c) or is_pua(c.c) for c in chars)
            or _has_overhead_mark(chars)
        )
    )


def _has_native_bar_accent(chars: Sequence[Char]) -> bool:
    return bool(
        chars
        and (
            any(
                c.c in _BAR_GLYPHS or any(ch in "\u0304\u0305" for ch in unicodedata.normalize("NFD", c.c))
                for c in chars
            )
            or _has_unknown_accent_glyph(chars)
            or _has_overhead_mark(chars, allowed_chars=frozenset("-−–—_¯ˉ"))
        )
    )


def _has_native_prime(chars: Sequence[Char]) -> bool:
    if not chars:
        return False
    if any(c.c in _PRIME_GLYPHS or is_pua(c.c) for c in chars):
        return True
    size, baseline = main_metrics(chars)
    row_cy = statistics.median(c.bbox.center[1] for c in chars)
    return any(
        _is_strict_superscript(c, size, baseline, row_cy)
        and (bool(re.search(r"CMSY", c.font, re.I)) or not (c.c.isalnum() or c.c in "+-−()[]{},."))
        for c in chars
    )


def _native_chars_cover_formula(latex: str, visible: Sequence[Char]) -> bool:
    """确认公式框内提取到的原生 PDF 字符基本覆盖公式主体，避免因缺字残缺误删重音。"""
    stripped = re.sub(r"\\(?:begin|end)\{[^{}]+\}|\\[A-Za-z]+", " ", latex)
    expected = [ch for ch in stripped if ch.isascii() and ch.isalnum()]
    if not expected:
        return bool(visible)
    native_alnum = [ch for c in visible for ch in unicodedata.normalize("NFKC", c.c) if ch.isalnum()]
    if len(native_alnum) < max(1, ceil(len(expected) * 0.75)):
        return False
    if len(expected) >= 2 and len(native_alnum) < 2:
        return False
    native_ascii = [ch for ch in native_alnum if ch.isascii()]
    matched = sum((Counter(expected) & Counter(native_ascii)).values())
    return matched >= ceil(len(expected) * 0.6)


def _unwrap_latex_cmd(latex: str, cmd: str, *, leading_only: bool = False) -> str:
    """安全剥离无原生依据的单参数 LaTeX 修饰命令（如 \\dot{...}、\\bar{...}），保留括号平衡。"""
    prefix = r"^\s*" if leading_only else ""
    pattern = re.compile(rf"{prefix}\\{cmd}(?![A-Za-z])\s*\{{")
    unmatched = _delimiters(latex)[1]
    cur = latex
    pos = 0
    while True:
        match = pattern.search(cur, pos)
        if match is None:
            return cur
        open_idx = match.end() - 1
        depth = 1
        scan = open_idx + 1
        while scan < len(cur) and depth > 0:
            if cur[scan] == "\\" and scan + 1 < len(cur):
                scan += 2
                continue
            if cur[scan] == "{":
                depth += 1
            elif cur[scan] == "}":
                depth -= 1
            scan += 1
        if depth != 0:
            if leading_only:
                return cur
            pos = match.end()
            continue
        before = cur[: match.start()]
        inner = cur[open_idx + 1 : scan - 1].strip()
        after = cur[scan:]
        sep = " " if inner and inner[0].isalpha() and re.search(r"\\[A-Za-z]+$", before) else ""
        candidate = f"{before}{sep}{inner}{after}".strip()
        if candidate and _delimiters(candidate)[1] == unmatched:
            cur = candidate
            if leading_only:
                return cur
            pos = max(0, match.start())
        else:
            if leading_only:
                return cur
            pos = match.end()


def _try_latex_update(cur: str, candidate: str, unmatched: list[tuple[int, str]]) -> str:
    stripped = candidate.strip()
    if stripped and _delimiters(stripped)[1] == unmatched:
        return stripped
    return cur


def _fix_split_spacing_commands(latex: str, visible: Sequence[Char]) -> str:
    native_chars = {c.c for c in visible}

    def replace(match: re.Match[str]) -> str:
        mark = match.group(1)
        if mark in native_chars:
            return match.group(0)
        if mark == ":":
            left = latex[: match.start()].rstrip()
            right = latex[match.end() :].lstrip()
            if _RELATION_NEIGHBOR_LEFT.search(left) or _RELATION_NEIGHBOR_RIGHT.match(right):
                return " "
        return f"\\{mark}"

    return _SPACING_BACKSLASH_CMD.sub(replace, latex)


def _sanitize_native_formula_latex(latex: str, formula_chars: Sequence[Char]) -> str:
    """结合公式框内原生 PDF 字符，清除没有字形证据的虚假重音、撇号、\\stackrel{\\cdot}{=}、拆散间距与函数名。"""
    visible = [c for c in formula_chars if c.c.strip()]
    if not visible or not latex.strip() or not _native_chars_cover_formula(latex, visible):
        return latex
    unmatched = _delimiters(latex)[1]
    cur = latex.strip()
    changed = False

    def apply(candidate: str) -> None:
        nonlocal cur, changed
        updated = _try_latex_update(cur, candidate, unmatched)
        if updated != cur:
            cur = updated
            changed = True

    apply(_fix_split_spacing_commands(cur, visible))

    has_dot = _has_native_dot_accent(visible)
    if not has_dot and any(c.c == "=" for c in visible):
        apply(_FAKE_STACKREL_EQ.sub(" = ", cur))

    if not has_dot:
        apply(_unwrap_latex_cmd(cur, "dot"))

    if not _has_native_bar_accent(visible):
        unwrapped = _unwrap_latex_cmd(cur, "bar")
        if unwrapped != cur:
            unwrapped = _REDUNDANT_MATHBF_BLACKBOARD.sub(r"\1", unwrapped)
            apply(unwrapped)

    if not _has_native_prime(visible):
        apply(_SPURIOUS_PRIME.sub("", cur))

    native_compact = "".join(unicodedata.normalize("NFKC", c.c) for c in visible)
    for op, pattern in _SPLIT_MATH_OPS:
        if op in native_compact and pattern.search(cur):
            apply(pattern.sub(rf"\\{op}", cur))

    return re.sub(r"[ \t]{2,}", " ", cur).strip() if changed else latex


def _native_note_span(span: LayoutSpan, before: LayoutSpan, row: Sequence[Char]) -> LayoutSpan | None:
    """把正文标点和紧接的原生数字上标从误识别的点乘公式还原出来。"""
    match = _DOT_NUMERIC_NOTE.fullmatch("".join(span.content.split()))
    prefix = RICH_TAG.sub("", before.content).rstrip()
    if not match or before.kind != "text" or not re.search(r"[A-Za-z]{2,}[.,;:]?$", prefix):
        return None
    number = match[1] or match[2]
    size, baseline = main_metrics(row)
    cy = statistics.median(c.bbox.center[1] for c in row)
    nearby = [c for c in row if not c.c.isspace() and span.bbox.contains_point(*c.bbox.center, 0.25 * size)]
    for i, mark in enumerate(nearby):
        digits = nearby[i + 1 : i + 1 + len(number)]
        if (
            mark.c in ",.;:"
            and "".join(c.c for c in digits) == number
            and all(_is_strict_superscript(c, size, baseline, cy) for c in digits)
            and all(b.bbox.x0 - a.bbox.x1 <= 0.25 * size for a, b in pairwise([mark, *digits]))
        ):
            repeated = prefix.endswith(mark.c)
            text = ("" if repeated else mark.c) + f"<sup>{number}</sup>"
            return LayoutSpan(kind="text", content=text, bbox=_box(digits if repeated else [mark, *digits]))
    return None


def _sanitize_native_formula_spans(line: LayoutLine, chars: Sequence[Char], row: Sequence[Char]) -> LayoutLine:
    if not any(s.kind == "inline_formula" and s.located for s in line.spans):
        return line
    spans = line.spans.copy()
    changed = False
    for i, span in enumerate(spans):
        if span.kind != "inline_formula" or not span.located or not span.content.strip():
            continue
        if i and (note := _native_note_span(span, spans[i - 1], row)) is not None:
            spans[i] = note
            changed = True
            continue
        f_chars = [c for c in chars_in(chars, span.bbox, tol=0.5) if c.c.strip()]
        cleaned = _sanitize_native_formula_latex(span.content, f_chars)
        if cleaned != span.content:
            spans[i] = span.model_copy(update={"content": cleaned})
            changed = True
    return line.model_copy(update={"spans": spans}) if changed else line


def exclude_formula_chars(
    chars: Sequence[Char], formula_boxes: Sequence[Rect], body_size: float, line_baseline: float | None = None
) -> list[Char]:
    """正文与公式独占各自的字形，包括落在公式矩形边缘之外的同一行上下标。"""

    def belongs(ch: Char) -> bool:
        x, y = ch.bbox.center
        script = script_glyph(ch, body_size, line_baseline)
        return any(
            box.contains_point(x, y, 0.5)
            or (
                script
                and box.x0 - 0.15 * body_size <= x <= box.x1 + 0.15 * body_size
                and (
                    abs(y - line_baseline) <= 0.85 * body_size
                    if line_baseline is not None
                    else box.y0 - 0.35 * body_size <= y <= box.y1 + 0.45 * body_size
                )
            )
            for box in formula_boxes
        )

    return [ch for ch in chars if not belongs(ch)] if formula_boxes else list(chars)


def _scan_latex_surface_units(latex: str) -> list[tuple[str, int, int, str]]:
    """提取 LaTeX 外层单元：(去空白文本, start, end, kind)，kind ∈ {'word', 'colon', 'other'}。"""
    units: list[tuple[str, int, int, str]] = []
    n = len(latex)
    i = 0
    depth = 0
    env_depth = 0
    while i < n:
        if latex[i].isspace():
            i += 1
            continue
        if latex.startswith(r"\begin{", i):
            close = latex.find("}", i + 7)
            if close < 0:
                break
            env_depth += 1
            i = close + 1
            continue
        if latex.startswith(r"\end{", i):
            close = latex.find("}", i + 5)
            if close < 0:
                break
            if env_depth > 0:
                env_depth -= 1
            i = close + 1
            continue
        if env_depth > 0:
            i += 1
            continue
        ch = latex[i]
        if ch in "([":
            depth += 1
            units.append((ch, i, i + 1, "other"))
            i += 1
            continue
        if ch in ")]":
            if depth > 0:
                depth -= 1
            units.append((ch, i, i + 1, "other"))
            i += 1
            continue
        if depth > 0:
            i += 1
            continue
        if ch in "_^":
            start = i
            i += 1
            while i < n and latex[i].isspace():
                i += 1
            if i < n and latex[i] == "{":
                brace = 1
                i += 1
                while i < n and brace > 0:
                    if latex[i] == "\\" and i + 1 < n:
                        i += 2
                        continue
                    if latex[i] == "{":
                        brace += 1
                    elif latex[i] == "}":
                        brace -= 1
                    i += 1
            elif i < n and latex[i] == "\\":
                m_cmd = re.match(r"\\(?:[A-Za-z]+|.)", latex[i:])
                i += len(m_cmd[0]) if m_cmd else 1
            elif i < n:
                i += 1
            if units:
                prev_text, prev_s, _, _ = units[-1]
                units[-1] = (prev_text, prev_s, i, "other")
            else:
                units.append((latex[start:i], start, i, "other"))
            continue
        if m := _NATIVE_FONT_CMD.match(latex, i):
            inner = "".join(m[1].split())
            kind = "colon" if inner == ":" else "word" if re.fullmatch(r"[A-Za-z]+:?", inner) else "other"
            units.append((inner, i, m.end(), kind))
            i = m.end()
            continue
        if m := _NATIVE_FONT_GROUP.match(latex, i):
            inner = "".join(m[1].split())
            kind = "colon" if inner == ":" else "word" if re.fullmatch(r"[A-Za-z]+:?", inner) else "other"
            units.append((inner, i, m.end(), kind))
            i = m.end()
            continue
        if m := _NATIVE_COLON_UNIT.match(latex, i):
            units.append((":", i, m.end(), "colon"))
            i = m.end()
            continue
        if m := _BARE_FONT_SWITCH.match(latex, i):
            i = m.end()
            continue
        if ch == "\\":
            m_cmd = re.match(r"\\(?:[A-Za-z]+|.)", latex[i:])
            end = i + (len(m_cmd[0]) if m_cmd else 1)
            units.append((latex[i:end], i, end, "other"))
            i = end
            continue
        if ch.isalpha():
            units.append((ch, i, i + 1, "word"))
            i += 1
            continue
        units.append((ch, i, i + 1, "other"))
        i += 1
    return units


def _split_latex_at_if(latex: str, *, has_colon: bool, has_left: bool) -> tuple[str, str] | None:
    """按外层词法单元将公式 LaTeX 在条件词 if:/it:/i: 或 if/it/i 处切分为左右两段。"""
    units = _scan_latex_surface_units(latex)
    if not units:
        return None
    targets = ("if:", "it:", "i:") if has_colon else ("if", "it", "i")
    ranked: list[tuple[int, str, str]] = []
    for a in range(len(units)):
        if units[a][3] != "word":
            continue
        for b in range(a + 1, min(len(units), a + 3) + 1):
            window = units[a:b]
            if any(u[3] not in {"word", "colon"} for u in window):
                break
            raw_joined = "".join(u[0] for u in window)
            joined = raw_joined.lower()
            if joined not in targets:
                continue
            word_part = raw_joined.rstrip(":")
            # 防止把小写 'i' 与紧随的大写数学变量 'F'/'T'（如 "i F \geq"）误合并成 "if"/"it"。
            if len(word_part) == 2 and word_part[1].isupper() and not (word_part[0].isupper() and len(window) == 1):
                continue
            cut_start, cut_end = window[0][1], window[-1][2]
            if a > 0 and units[a - 1][3] == "word" and units[a - 1][2] == cut_start:
                continue
            if not has_colon and b < len(units) and units[b][3] == "word" and cut_end == units[b][1]:
                continue
            left = _TRAILING_BARE_FONT_SWITCH.sub("", latex[:cut_start].rstrip()).strip()
            right = latex[cut_end:].strip()
            if not right or not _HAS_MATH_ATOM.search(right) or _delimiters(right)[1]:
                continue
            if has_left:
                if not left or left.endswith(("_", "^", "{", "\\")) or not _HAS_MATH_ATOM.search(left):
                    continue
                if _delimiters(left)[1]:
                    continue
            elif left:
                continue
            ranked.append((targets.index(joined), left, right))
    if not ranked:
        return None
    best_rank = min(item[0] for item in ranked)
    best = [item for item in ranked if item[0] == best_rank]
    # 误识为单字母 i 时若出现多处歧义，保守放弃。
    if targets[best_rank] in {"i", "i:"} and len(best) != 1:
        return None
    return best[0][1], best[0][2]


def _tokenize_native_chars(chars: Sequence[Char]) -> list[tuple[str, list[Char]]]:
    ordered = sorted((c for c in chars if not c.c.isspace()), key=lambda c: c.bbox.x0)
    if not ordered:
        return []
    groups: list[list[Char]] = [[ordered[0]]]
    for prev, curr in pairwise(ordered):
        if curr.bbox.x0 - prev.bbox.x1 > 0.18 * max(prev.size, curr.size):
            groups.append([curr])
        else:
            groups[-1].append(curr)
    tokens: list[tuple[str, list[Char]]] = []
    for group in groups:
        word = unicodedata.normalize("NFKC", "".join(c.c for c in group))
        if (
            word == ":"
            and tokens
            and tokens[-1][0].lower() == "if"
            and group[0].bbox.x0 - tokens[-1][1][-1].bbox.x1 <= 0.35 * max(group[0].size, tokens[-1][1][-1].size)
        ):
            tokens[-1] = (tokens[-1][0] + ":", [*tokens[-1][1], *group])
        else:
            tokens.append((word, group))
    return tokens


def _split_native_if_formulas(
    line: LayoutLine, chars: Sequence[Char], block_centers: Sequence[float], block_rows: Sequence[Sequence[Char]]
) -> LayoutLine:
    """原生页公式内若 PDF 字符明确包含独立词 if:/if（即便 MinerU 错识成 it: 或吞掉 f），按字符坐标拆开。"""
    if not chars or not any(s.kind == "inline_formula" and s.located for s in line.spans):
        return line
    line_chars = [c for c in chars_in(chars, line.bbox, tol=1.0) if not c.c.isspace()]
    if not line_chars:
        return line
    line_size, line_baseline = main_metrics(line_chars)
    changed = False
    out: list[LayoutSpan] = []
    for span in line.spans:
        if span.kind != "inline_formula" or not span.located or not span.content.strip():
            out.append(span)
            continue
        f_chars = [c for c in chars_in(chars, span.bbox, tol=0.5) if not c.c.isspace()]
        if len(f_chars) < 3 or len(visual_lines(f_chars)) != 1:
            out.append(span)
            continue
        tokens = _tokenize_native_chars(f_chars)
        matches = [
            idx
            for idx, (word, word_chars) in enumerate(tokens)
            if word.lower() in {"if:", "if"} and all(not script_glyph(c, line_size, line_baseline) for c in word_chars)
        ]
        if len(matches) != 1:
            out.append(span)
            continue
        mid_idx = matches[0]
        cond_word, cond_chars = tokens[mid_idx]
        has_colon = cond_word.endswith(":")
        left_chars = [c for _, grp in tokens[:mid_idx] for c in grp]
        right_chars = [c for _, grp in tokens[mid_idx + 1 :] for c in grp]
        if not right_chars:
            out.append(span)
            continue
        if not has_colon:
            if any(c.italic or _ITALIC_MATH_FONT.search(c.font) for c in cond_chars):
                out.append(span)
                continue
            if right_chars[0].bbox.x0 - cond_chars[-1].bbox.x1 <= 0.15 * cond_chars[-1].size:
                out.append(span)
                continue
        split_latex = _split_latex_at_if(span.content.strip(), has_colon=has_colon, has_left=bool(left_chars))
        if split_latex is None:
            out.append(span)
            continue
        left_latex, right_latex = split_latex
        row_y = statistics.median(c.bbox.center[1] for c in f_chars)
        row_idx = _nearest_center(block_centers, row_y) if block_centers else None
        if left_chars:
            left_box = (
                _formula_box(left_chars, block_centers, row_idx, row_idx, block_rows)
                if row_idx is not None
                else _box(left_chars)
            )
            out.append(LayoutSpan(kind="inline_formula", content=left_latex, bbox=left_box, located=True))
        out.append(LayoutSpan(kind="text", content=cond_word, bbox=_box(cond_chars)))
        right_box = (
            _formula_box(right_chars, block_centers, row_idx, row_idx, block_rows)
            if row_idx is not None
            else _box(right_chars)
        )
        out.append(LayoutSpan(kind="inline_formula", content=right_latex, bbox=right_box, located=True))
        changed = True
    return line.model_copy(update={"spans": out}) if changed else line


def _rich_slice(content: str, start: int, stop: int) -> str:
    """按可见文字切片，保留横跨切口的强调和上下标。"""
    if not RICH_TAG.search(content):
        return content[start:stop]
    parts: list[str] = []
    pos = 0
    for m in RICH_ATOM.finditer(content):
        if RICH_TAG.fullmatch(m[0]):
            parts.append(m[0])
        else:
            if start <= pos < stop:
                parts.append(m[0])
            pos += len(m[0])
    result = "".join(parts)
    while True:
        result, count = re.subn(r"<(sup|sub|b|i)>(\s*)</\1>", r"\2", result)
        if not count:
            return result


def _is_lower_script(ch: Char, size: float, baseline: float | None, cy: float) -> bool:
    if ch.size > 0.85 * size:
        return False
    if baseline is not None and ch.origin_y is not None:
        return ch.origin_y - baseline >= 0.15 * size
    return ch.bbox.center[1] - cy >= 0.12 * size


def _script_end(
    row: Sequence[Char], start: int, size: float, baseline: float | None, cy: float, *, lower: bool = False
) -> int:
    check_height = _is_lower_script if lower else _is_strict_superscript
    end = start + 1
    while end < len(row):
        c = row[end]
        if (
            not (c.c.isalnum() or c.c in {"×", "·", "+", "-", "−", ","})
            or c.bbox.x0 - row[end - 1].bbox.x1 > 0.35 * size
            or not check_height(c, size, baseline, cy)
        ):
            break
        end += 1
    return end


def _native_letters(chars: Sequence[Char]) -> str:
    return unicodedata.normalize("NFKC", "".join(c.c for c in chars))


def _script_latex(glyphs: Sequence[Char], marker: str) -> str:
    return marker + "{" + _native_letters(glyphs).translate(_BRIDGE_LATEX).rstrip() + "}" if glyphs else ""


def _script_pattern(glyphs: Sequence[Char], marker: str) -> str:
    # 解析器可能把几何上标写成普通字母、^o 或 ^{o}。
    if not glyphs:
        return ""
    mark = re.escape(marker)
    power = r"\s*".join(re.escape(c) for c in _native_letters(glyphs))
    return rf"\s*(?:{mark}\s*\{{\s*{power}\s*\}}|{mark}?\s*{power})"


def _recover_right_blackboard_codomain(line: LayoutLine, row: Sequence[Char]) -> LayoutLine:
    """回收紧贴在公式右侧、被 MinerU 甩入相邻正文开头的黑板粗体集合符号（如 → ℝ）。"""
    if len(line.spans) < 2 or not any(s.kind == "inline_formula" and s.located for s in line.spans):
        return line
    spans = line.spans.copy()
    changed = False
    i = 0
    while i + 1 < len(spans):
        cur, nxt = spans[i], spans[i + 1]
        if cur.kind != "inline_formula" or not cur.located or nxt.kind != "text":
            i += 1
            continue
        f_chars = [c for c in chars_in(row, cur.bbox, tol=0.5) if c.c.strip()]
        if not f_chars or f_chars[-1].c not in _CODOMAIN_TRIGGER:
            i += 1
            continue
        last_char = f_chars[-1]
        idx = next((j for j, c in enumerate(row) if c.c.strip() and c.bbox.center[0] > last_char.bbox.center[0]), None)
        if idx is None:
            i += 1
            continue
        glyph = row[idx]
        letter = _blackboard_letter(glyph)
        if letter is None or not 0 <= glyph.bbox.x0 - last_char.bbox.x1 <= 0.8 * last_char.size:
            i += 1
            continue
        size, baseline = main_metrics(row)
        end = _script_end(row, idx, size, baseline, statistics.median(c.bbox.center[1] for c in row))
        exponent = row[idx + 1 : end]
        plain = RICH_TAG.sub("", nxt.content)
        pattern = letter + _script_pattern(exponent, "^")
        head = re.match(rf"\s*{pattern}(?=$|\s|[,.;:!?)\]}}])", unicodedata.normalize("NFKC", plain))
        if head is None:
            i += 1
            continue
        recovered_box = _box(row[idx:end])
        new_box = _union_box(cur.bbox, recovered_box)
        body = cur.content.rstrip()
        if last_char.c == "→" and not _TRAILING_ARROW.search(body):
            body = f"{body} \\to"
        new_latex = rf"{body} \mathbb{{{letter}}}" + _script_latex(exponent, "^")
        spans[i] = cur.model_copy(update={"content": new_latex, "bbox": new_box})
        rest = _rich_slice(nxt.content, _source_offset(plain, head.end()), len(plain))
        if not rest.strip():
            spans.pop(i + 1)
        else:
            new_nxt_box = nxt.bbox
            if new_nxt_box.x0 < recovered_box.x1 < new_nxt_box.x1:
                new_nxt_box = new_nxt_box.model_copy(update={"x0": recovered_box.x1})
            spans[i + 1] = nxt.model_copy(update={"content": rest, "bbox": new_nxt_box})
        changed = True
        i += 1
    return line.model_copy(update={"spans": spans}) if changed else line


def _restore_native_mapping_arrow(line: LayoutLine, chars: Sequence[Char]) -> LayoutLine:
    """原生公式字符含 → 但 LaTeX 遗漏映射箭头时，在唯一无歧义的域/余域断点补齐 \\to。"""
    if not any(s.kind == "inline_formula" and s.located for s in line.spans):
        return line
    changed = False
    out: list[LayoutSpan] = []
    for span in line.spans:
        if span.kind != "inline_formula" or not span.located or _HAS_MAPPING_ARROW.search(span.content):
            out.append(span)
            continue
        f_chars = [c for c in chars_in(chars, span.bbox, tol=0.5) if not c.c.isspace()]
        if not any(c.c == "→" for c in f_chars):
            out.append(span)
            continue
        content = span.content
        surface, unmatched_before = _delimiters(content)
        colons = [m for m in _MAPPING_COLON.finditer(content) if m.start() in surface]
        if len(colons) != 1:
            out.append(span)
            continue
        colon_end = colons[0].end()
        tail = content[colon_end:]
        gaps = [
            m
            for m in _DOUBLE_SPACE.finditer(tail)
            if (colon_end + m.start()) in surface and tail[: m.start()].strip() and tail[m.end() :].strip()
        ]
        if not gaps:
            gaps = [m for m in _BEFORE_MATHBB_SPACE.finditer(tail) if (colon_end + m.start()) in surface]
        if len(gaps) != 1:
            out.append(span)
            continue
        gap = gaps[0]
        split_at = colon_end + gap.start()
        split_end = colon_end + gap.end()
        candidate = f"{content[:split_at]} \\to {content[split_end:]}"
        if _delimiters(candidate)[1] != unmatched_before:
            out.append(span)
            continue
        out.append(span.model_copy(update={"content": candidate}))
        changed = True
    return line.model_copy(update={"spans": out}) if changed else line


def _strip_spurious_leading_dot(latex: str, inner_chars: Sequence[Char]) -> str:
    """公式左缘擦伤修复后，若开头存在原生无对应点重音的虚假 \\dot{...}，安全剥离外层。"""
    if _LEADING_DOT.match(latex) is None or not inner_chars or _has_native_dot_accent(inner_chars):
        return latex
    return _unwrap_latex_cmd(latex, "dot", leading_only=True)


def _recover_left_grazed_word(line: LayoutLine, chars: Sequence[Char]) -> LayoutLine:
    """恢复被行内公式左缘擦伤截断的相邻英文短词（如 i <m/> → if <m/>），收紧公式左缘并清理虚假 \\dot。"""
    if len(line.spans) < 2 or not any(s.kind == "inline_formula" and s.located for s in line.spans):
        return line
    line_chars = [c for c in chars_in(chars, line.bbox, tol=1.0) if not c.c.isspace()]
    if not line_chars:
        return line
    rows = visual_lines(line_chars)
    if not rows:
        return line
    row_centers = [statistics.median(c.bbox.center[1] for c in row) for row in rows]
    spans = line.spans.copy()
    changed = False
    for i in range(len(spans) - 1):
        prev, formula = spans[i], spans[i + 1]
        if prev.kind != "text" or formula.kind != "inline_formula" or not formula.located:
            continue
        match = _GRAZED_PREFIX.search(prev.content)
        if match is None:
            continue
        prefix, trail_ws = match.group(1), match.group(2)
        row = rows[_nearest_center(row_centers, formula.bbox.center[1])]
        plen = len(prefix)
        prev_end: int | None = None
        for idx in range(len(row) - 1, plen - 2, -1):
            if row[idx].bbox.center[0] >= formula.bbox.x0 or row[idx].bbox.x0 < prev.bbox.x0 - 1.5:
                continue
            window = row[idx - plen + 1 : idx + 1]
            if "".join(c.c for c in window) != prefix:
                continue
            if any(b.bbox.x0 - a.bbox.x1 > 0.18 * max(a.size, b.size) for a, b in pairwise(window)):
                continue
            start_idx = idx - plen + 1
            if start_idx > 0:
                before = row[start_idx - 1]
                if before.c.isalpha() and window[0].bbox.x0 - before.bbox.x1 <= 0.18 * max(before.size, window[0].size):
                    continue
            prev_end = idx
            break
        if prev_end is None:
            continue
        prev_last = row[prev_end]
        gap_chars: list[Char] = []
        cursor = prev_last
        k = prev_end + 1
        while k < len(row) and len(gap_chars) < 6:
            cand = row[k]
            if (
                cand.bbox.x0 - cursor.bbox.x1 <= 0.18 * cursor.size
                and cand.c.isascii()
                and cand.c.islower()
                and not MATH_FONT.search(cand.font)
                and not cand.italic
            ):
                gap_chars.append(cand)
                cursor = cand
                k += 1
            else:
                break
        if not gap_chars or k >= len(row):
            continue
        gap_text = "".join(c.c for c in gap_chars)
        first_inner = row[k]
        if first_inner.bbox.center[0] < formula.bbox.x0 or first_inner.bbox.center[0] > formula.bbox.x1 + 0.5:
            continue
        if first_inner.bbox.x0 - gap_chars[-1].bbox.x1 < 0.22 * prev_last.size:
            continue
        if gap_chars[-1].bbox.x1 < formula.bbox.x0 - 0.35 * prev_last.size:
            continue
        if not (
            all(c.bbox.center[0] < formula.bbox.x0 for c in gap_chars) or (prefix + gap_text) in _GRAZED_COMMON_WORDS
        ):
            continue
        inner_chars = [c for c in row[k:] if c.bbox.center[0] <= formula.bbox.x1 + 0.5]
        if not inner_chars:
            continue
        new_x0 = min(c.bbox.x0 for c in inner_chars) - 0.5
        new_formula_box = (
            formula.bbox.model_copy(update={"x0": new_x0})
            if formula.bbox.x0 < new_x0 < formula.bbox.x1
            else formula.bbox
        )
        new_latex = _strip_spurious_leading_dot(formula.content, inner_chars)
        new_prev_content = prev.content[: match.end(1)] + gap_text + trail_ws
        new_prev_x1 = max(prev.bbox.x1, gap_chars[-1].bbox.x1)
        new_prev_box = (
            prev.bbox.model_copy(update={"x1": min(new_prev_x1, new_formula_box.x0)})
            if new_prev_x1 > prev.bbox.x1 and min(new_prev_x1, new_formula_box.x0) > prev.bbox.x0
            else prev.bbox
        )
        spans[i] = prev.model_copy(update={"content": new_prev_content, "bbox": new_prev_box})
        spans[i + 1] = formula.model_copy(update={"content": new_latex, "bbox": new_formula_box})
        changed = True
    return line.model_copy(update={"spans": spans}) if changed else line


def _union_box(a: Rect, b: Rect) -> Rect:
    return Rect(x0=min(a.x0, b.x0), y0=min(a.y0, b.y0), x1=max(a.x1, b.x1), y1=max(a.y1, b.y1))


def _line_row(line: LayoutLine, chars: Sequence[Char], centers: Sequence[float]) -> int:
    text_y = [
        c.bbox.center[1]
        for s in line.spans
        if s.kind == "text"
        for c in chars_in(chars, s.bbox, tol=0.5)
        if c.c.strip()
    ]
    return _nearest_center(centers, statistics.median(text_y) if text_y else line.bbox.center[1])


def _trim_absorbed_text(span: LayoutSpan, taken: Sequence[Char], *, head: bool, group_tail: bool = False) -> LayoutSpan:
    if not taken or span.kind != "text":
        return span
    plain = RICH_TAG.sub("", span.content)
    normalized = unicodedata.normalize("NFKC", plain)
    text = _native_letters(taken)
    fragment = re.escape(text)
    if group_tail:
        # 数字和逗号可能被文本解析分开，闭括号也可能只存在于原生字形中。
        tokens = [re.escape(c) for c in text if not c.isspace()]
        if text[-1] in ")]}":
            tokens[-1] += "?"
        fragment = r"\s*".join(tokens)
    match = re.search(r"^\s*" + fragment if head else fragment + r"\s*$", normalized)
    if match is None:
        return span
    # 将归一化索引映射回原字符，避免前文的连字改变切口位置。
    boundary = match.end() if head else match.start()
    cut = _source_offset(plain, boundary)
    content = _rich_slice(span.content, cut, len(plain)) if head else _rich_slice(span.content, 0, cut)
    box = span.bbox
    if head:
        box = box.model_copy(update={"x0": min(box.x1, max(box.x0, taken[-1].bbox.x1))})
    else:
        box = box.model_copy(update={"x1": max(box.x0, min(box.x1, taken[0].bbox.x0))})
    return span.model_copy(update={"content": content, "bbox": box})


def _source_offset(text: str, normalized_pos: int) -> int:
    pos = 0
    for idx, c in enumerate(text):
        if pos >= normalized_pos:
            return idx
        pos += len(unicodedata.normalize("NFKC", c))
    return len(text)


def _trim_math_neighbors(
    spans: list[LayoutSpan], formula: int, taken: Sequence[Char], *, head: bool, group_tail: bool = False
) -> None:
    step = 1 if head else -1
    i = formula + step
    while taken and 0 <= i < len(spans) and spans[i].kind == "text":
        span = spans[i]
        edge = taken[0] if head else taken[-1]
        if not span.bbox.x0 - 0.5 <= edge.bbox.center[0] <= span.bbox.x1 + 0.5:
            break
        count = len(taken)
        trimmed = _trim_absorbed_text(span, taken, head=head, group_tail=group_tail)
        if trimmed is span:
            # 连续前缀也可能被解析器按字体拆在两个正文片段中。
            inside = [c for c in taken if span.bbox.x0 - 0.5 <= c.bbox.center[0] <= span.bbox.x1 + 0.5]
            count = len(inside)
            trimmed = _trim_absorbed_text(span, inside, head=head, group_tail=group_tail)
        if trimmed is span:
            break
        spans[i] = trimmed
        taken = taken[count:] if head else taken[:-count]
        i += step


def _script_separator(row: Sequence[Char], i: int, size: float, baseline: float | None) -> bool:
    if not 0 < i < len(row) - 1 or row[i].c not in {",", "+", "-", "−", "*", "/"}:
        return False
    left, mark, right = row[i - 1 : i + 2]
    if not all(c.c.isalnum() and script_glyph(c, size, baseline) for c in (left, right)):
        return False
    if max(mark.bbox.x0 - left.bbox.x1, right.bbox.x0 - mark.bbox.x1) > 0.25 * size:
        return False
    # 个别字体按正文字号报告下标标点，此时用紧邻下标的实际字框核实。
    return script_glyph(mark, size, baseline) or all(
        abs(mark.bbox.height - c.bbox.height) <= 0.2 * size
        and abs(mark.bbox.center[1] - c.bbox.center[1]) <= 0.15 * size
        for c in (left, right)
    )


def _trim_internal_script_copy(
    after: LayoutSpan, owned: Sequence[Char], following: Sequence[Char], size: float, baseline: float | None
) -> LayoutSpan:
    if after.kind != "text":
        return after
    plain = RICH_TAG.sub("", after.content)
    prefix = re.match(r"\s*([A-Za-z0-9]{1,8})(?!\w)", plain)
    if not prefix or not re.match(r"\s*(?:<(?:i|sub)>\s*)*[A-Za-z0-9]", after.content):
        return after
    token = prefix[1]
    native = _native_letters(following).lstrip()
    rest = plain[prefix.end() :].lstrip()
    # 正文字框可能伸进公式。用右侧实际文字作见证：同名真词保留，余文对不上也不动。
    if not native or native.startswith(token) or not rest or not native.startswith(rest[:3]):
        return after
    cy = statistics.median(c.bbox.center[1] for c in owned)
    for is_script, run in groupby(owned, lambda c: c.c.isalnum() and _is_lower_script(c, size, baseline, cy)):
        if is_script and _native_letters(list(run)) == token:
            return after.model_copy(update={"content": _rich_slice(after.content, prefix.end(), len(plain))})
    return after


def _expand_math_token_bounds(line: LayoutLine, row: Sequence[Char]) -> LayoutLine:
    if not row:
        return line
    size, baseline = main_metrics(row)
    separators = {i for i in range(len(row)) if _script_separator(row, i, size, baseline)}
    spans = list(line.spans)
    formulas = [i for i, s in enumerate(spans) if s.kind == "inline_formula" and s.located]
    # 优先拼回右公式被截断的词头，再用更新后的框限定左公式的右缘。
    for n in reversed(range(len(formulas))):
        idx = formulas[n]
        span = spans[idx]
        box = span.bbox
        left_limit = spans[formulas[n - 1]].bbox.x1 if n else float("-inf")
        right_limit = spans[formulas[n + 1]].bbox.x0 if n + 1 < len(formulas) else float("inf")
        hits = [
            k
            for k, c in enumerate(row)
            if c.c.strip() and left_limit < c.bbox.center[0] < right_limit and box.contains_point(*c.bbox.center, 0.5)
        ]
        if not hits:
            continue
        first, last = hits[0], hits[-1]
        lo, hi = first, last
        scripted = any(ch in span.content for ch in "_^") or any(_is_math_glyph(row[k]) for k in hits)
        while lo > 0:
            c, edge = row[lo - 1], row[lo]
            if c.bbox.center[0] <= left_limit:
                break
            gap = edge.bbox.x0 - c.bbox.x1
            word = (
                edge.c.isalpha()
                and (_is_math_glyph(edge) or (scripted and edge.italic))
                and c.c.isalpha()
                and _is_math_glyph(c)
                and gap <= 0.22 * max(c.size, edge.size)
            )
            separator = lo - 1 in separators and row[lo - 2].bbox.center[0] > left_limit
            script = (
                c.c.isalnum()
                and script_glyph(c, size, baseline)
                and (c.bbox.center[0] >= box.x0 - 0.15 * size or (lo in separators and gap <= 0.25 * size))
            )
            if not (word or script or separator):
                break
            lo -= 1
        while hi + 1 < len(row):
            edge, c = row[hi], row[hi + 1]
            if c.bbox.center[0] >= right_limit or not c.c.strip():
                break
            gap = c.bbox.x0 - edge.bbox.x1
            word = (
                edge.c.isalpha()
                and (_is_math_glyph(edge) or (scripted and edge.italic))
                and c.c.isalpha()
                and _is_math_glyph(c)
                and gap <= 0.22 * max(c.size, edge.size)
            )
            separator = hi + 1 in separators and row[hi + 2].bbox.center[0] < right_limit
            script = (
                (c.c.isalnum() or c.c in {"⊤", "′", "″"})
                and script_glyph(c, size, baseline)
                and (edge.c.isalnum() or edge.c in ")]}" or hi in separators)
                and gap <= 0.25 * size
            )
            if not (word or script or separator):
                break
            hi += 1

        recovered = [
            c
            for k, c in enumerate(row[lo : hi + 1], lo)
            if c.c.strip() and (_is_math_glyph(c) or script_glyph(c, size, baseline) or k in separators)
        ]
        if not recovered:
            continue
        # 同行小字可能只有中心落在原框的左右投影内，完整字框决定下钩实际底边。
        normal = [c for c in recovered if c.bbox.height <= _NORMAL_GLYPH_HEIGHT * c.size] or recovered
        new_box = _union_box(box, _box(normal))
        content = span.content
        prefix = _native_letters(row[lo:first])
        initial = re.match("[A-Za-z]+", content)
        if (
            prefix.isascii()
            and prefix.isalpha()
            and initial
            and not any(script_glyph(c, size, baseline) for c in row[lo:first])
        ):
            suffix = initial[0]
            if _native_letters(row[first : first + len(suffix)]) == suffix:
                content = prefix + content
        spans[idx] = span.model_copy(update={"bbox": new_box, "content": content})
        _trim_math_neighbors(spans, idx, row[lo:first], head=False)
        if idx + 1 < len(spans):
            after = spans[idx + 1]
            # 包括横向已经入框、纵向原来被漏掉且又出现在相邻正文的下标。
            start = last + 1
            while start > lo and (script_glyph(row[start - 1], size, baseline) or start - 1 in separators):
                if row[start - 1].bbox.center[0] < after.bbox.x0 - 0.5:
                    break
                start -= 1
            _trim_math_neighbors(spans, idx, row[start : hi + 1], head=True)
            if spans[idx + 1] is after:
                spans[idx + 1] = _trim_internal_script_copy(after, row[lo : hi + 1], row[hi + 1 :], size, baseline)
    return line.model_copy(update={"spans": [s for s in spans if s.kind != "text" or s.content.strip()]})


_CLOSING_MATH_DELIMITER = re.compile(r"(\\\}|[)\]])\s*$")
_TRAILING_POWER = re.compile(r"\^\s*\{(?:[^{}]|\{[^{}]*\})*\}\s*$")
_NATIVE_PRODUCT = {"·": r"\cdot", "⋅": r"\cdot", "∗": r"\ast", "×": r"\times"}


def _repair_native_formula_edges(line: LayoutLine, row: Sequence[Char]) -> LayoutLine:
    """以同一原生行的算符、操作数和闭括号补边。"""
    glyphs = [c for c in row if c.c.strip()]
    if not glyphs:
        return line
    size, baseline = main_metrics(row)
    spans = line.spans.copy()
    for i in range(len(spans) - 1, -1, -1):
        span = spans[i]
        if span.kind != "inline_formula" or not span.located:
            continue
        box, latex = span.bbox, span.content.rstrip()
        end = next((k for k, c in enumerate(glyphs) if c.bbox.center[0] > box.x1 + 0.15), len(glyphs))
        if end == 0 or glyphs[end - 1].bbox.center[0] <= box.x0:
            continue
        last = glyphs[end - 1]
        after = spans[i + 1] if i + 1 < len(spans) else None
        next_glyph = glyphs[end] if end < len(glyphs) else None
        if closer := _CLOSING_MATH_DELIMITER.search(latex):
            expected = closer[1].lstrip("\\")
            if (
                last.c != expected and next_glyph and next_glyph.c == expected
                and not _delimiters(latex)[1] and next_glyph.bbox.x0 - last.bbox.x1 <= 0.25 * size
                and (after is None or next_glyph.bbox.center[0] < after.bbox.x0)
            ):  # fmt: skip
                last = next_glyph
                end += 1
        power = _TRAILING_POWER.search(latex)
        if (
            last.c == "⊤" and _is_strict_superscript(last, size, baseline, line.bbox.center[1])
            and (power is None or r"\top" not in power[0])
        ):  # fmt: skip
            latex = latex[:-1] + r" \top}" if power else latex + r"^{\top}"
            box = _union_box(box, last.bbox)
        if last.c in ")]}" and closer and last.c == closer[1].lstrip("\\"):
            box = _union_box(box, last.bbox)
        next_glyph = glyphs[end] if end < len(glyphs) else None
        if (
            after and after.located and next_glyph and (op := _NATIVE_PRODUCT.get(next_glyph.c))
            and _RECOVERY_MATH_FONT.search(next_glyph.font)
            and next_glyph.bbox.x0 - last.bbox.x1 <= 0.5 * size
            and end + 1 < len(glyphs)
        ):  # fmt: skip
            operand = glyphs[end + 1]
            if (
                after.kind == "inline_formula"
                and next_glyph.bbox.center[0] < after.bbox.x0 <= operand.bbox.center[0] <= after.bbox.x1
                and operand.bbox.x0 - next_glyph.bbox.x1 <= 0.5 * size
            ):
                left = latex if latex.endswith(op) else f"{latex} {op}"
                spans[i : i + 2] = [
                    span.model_copy(update={"bbox": _union_box(box, after.bbox), "content": f"{left} {after.content}"})
                ]
                continue
            if (
                after.kind == "text"
                and operand.c.isalpha()
                and (operand.bold or operand.italic or _is_math_glyph(operand))
                and operand.bbox.x0 - next_glyph.bbox.x1 <= 0.5 * size
                and (end + 2 == len(glyphs) or not glyphs[end + 2].c.isalnum())
            ):
                trimmed = _trim_absorbed_text(after, [operand], head=True)
                if trimmed is not after:
                    spans[i + 1] = trimmed
                    letter = rf"\mathbf{{{operand.c}}}" if operand.bold else _native_glyph_latex(operand)
                    latex = f"{latex} {op} {letter}"
                    box = _union_box(_union_box(box, next_glyph.bbox), operand.bbox)
        if box != span.bbox or latex != span.content.rstrip():
            spans[i] = span.model_copy(update={"bbox": box, "content": latex})
    return line.model_copy(update={"spans": [s for s in spans if s.kind != "text" or s.content.strip()]})


_SCALAR = r"[+\-−]?\d+(?:\.\d+)?"
_GROUP_ELEMENT = rf"(?:{_SCALAR}|[+\-−]?∞|[^\W\d_])"
_NATIVE_INTERVAL = rf"[\[(]{_GROUP_ELEMENT},{_GROUP_ELEMENT}[)\]]"
_NATIVE_SET = rf"\{{{_GROUP_ELEMENT}(?:,{_GROUP_ELEMENT})*\}}"
_NATIVE_GROUP = re.compile(rf"{_NATIVE_INTERVAL}|{_NATIVE_SET}")
_GROUP_ESCAPE = str.maketrans({"{": r"\{", "}": r"\}", "∞": r"\infty", "−": "-", ",": ", "})
_PARAMETER_LIST = re.compile(rf"\([A-Za-z]\s*=\s*{_SCALAR}(?:\s*,\s*{_SCALAR})+\s*\)")
_PARAMETER_END = re.compile(rf"\s*{_SCALAR}\s*\)")
_BROKEN_CITE_HEAD = re.compile(r"\[\d+(?:,\d+)*,")
_BROKEN_CITE_TEX = re.compile(r"(?:\^\{)?(\[\d+(?:,\d+)*,?)\}?")
_BROKEN_CITE_TAIL = re.compile(r"\s*\d+(?:\s*,\s*\d+)*\s*\]")


def _complete_native_group(
    span: LayoutSpan, glyphs: Sequence[Char], surface: str, right_limit: float, size: float
) -> tuple[LayoutSpan, Sequence[Char]] | None:
    """公式内的开括号和成员须与同一原生组一致，才从右侧取余项和闭括号。"""
    latex = span.content.rstrip()
    _, unmatched = _delimiters(latex)
    if len(unmatched) != 1 or unmatched[0][1] not in {"(", "[", r"\{"}:
        return None
    pos, opener = unmatched[0]
    partial = "".join(latex[pos:].replace(r"\{", "{").replace(r"\infty", "∞").replace("~", "").split())
    for match in _NATIVE_GROUP.finditer(surface):
        start, end = match.span()
        first, last = glyphs[start], glyphs[end - 1]
        if (
            not match[0].replace("−", "-").startswith(partial.replace("−", "-"))
            or not span.bbox.contains_point(*first.bbox.center, 0.5)
            or last.bbox.center[0] >= right_limit
            or (opener != r"\{" and not _RECOVERY_MATH_FONT.search(first.font)
                and not re.search(r"(?:\\(?:not)?in\b|[∈∉])", latex[:pos]))
            or any(b.bbox.x0 - a.bbox.x1 > 0.8 * size for a, b in pairwise(glyphs[start:end]))
        ):  # fmt: skip
            continue
        tail = glyphs[start + len(partial) : end]
        if not tail:
            continue
        rest = match[0][len(partial) :]
        right = r"\right" if re.search(r"\\left\s*$", latex[:pos]) else ""
        suffix = rest[:-1].translate(_GROUP_ESCAPE) + right + rest[-1].translate(_GROUP_ESCAPE)
        content = latex + (" " if latex.endswith(",") and len(rest) > 1 else "") + suffix
        return span.model_copy(update={"bbox": _union_box(span.bbox, _box(tail)), "content": content}), tail
    return None


def _restore_split_numeric_groups(line: LayoutLine, row: Sequence[Char], next_line: LayoutLine | None) -> LayoutLine:
    """按原生字形收齐数学区间和集合，并将分裂的参数列表及引用还给正文。"""
    spans = line.spans.copy()
    glyphs = [c for c in row if c.c.strip()]
    if not glyphs:
        return line
    surface = _native_letters(glyphs)
    # 行内连字可能归一化为多个字符。此时用原始串匹配区间，保留逐字形索引。
    group_surface = surface if len(surface) == len(glyphs) else "".join(c.c for c in glyphs)
    size, _ = main_metrics(row)
    for i, formula in enumerate(spans):
        if formula.kind != "inline_formula" or not formula.located:
            continue
        right_limit = next(
            (s.bbox.x0 for s in spans[i + 1 :] if s.kind == "inline_formula" and s.located), float("inf")
        )
        completed = (
            _complete_native_group(formula, glyphs, group_surface, right_limit, size)
            if len(group_surface) == len(glyphs)
            else None
        )
        if completed:
            spans[i], tail_glyphs = completed
            _trim_math_neighbors(spans, i, tail_glyphs, head=True, group_tail=True)
            continue
        if len(surface) != len(glyphs):
            continue
        if i + 1 < len(spans) and (after := spans[i + 1]).kind == "text":
            unmatched = _delimiters(formula.content)[1]
            plain = RICH_TAG.sub("", after.content)
            if len(unmatched) != 1 or unmatched[0][1] != "(" or not (tail := _PARAMETER_END.match(plain)):
                continue
            left = formula.content[: unmatched[0][0]].rstrip()
            for match in _PARAMETER_LIST.finditer(surface):
                open_char = glyphs[match.start()]
                if (
                    not left or not formula.bbox.contains_point(*open_char.bbox.center, 0.5)
                    or not match[0].endswith("".join(tail[0].split())) or match.start() == 0
                ):  # fmt: skip
                    continue
                end_char = glyphs[match.start() - 1]
                if not 0.2 * size <= open_char.bbox.x0 - end_char.bbox.x1 <= size:
                    continue
                group = glyphs[match.start() : match.end()]
                spans[i] = formula.model_copy(
                    update={"content": left, "bbox": formula.bbox.model_copy(update={"x1": end_char.bbox.x1})}
                )
                spans[i + 1] = after.model_copy(
                    update={
                        "content": text_of(
                            [c for c in row if group[0].bbox.x0 <= c.bbox.center[0] <= group[-1].bbox.x1]
                        )
                        + _rich_slice(after.content, tail.end(), len(plain)),
                        "bbox": _union_box(after.bbox, _box(group)),
                    }
                )
                break
        elif i == len(spans) - 1 and next_line and next_line.spans:
            tail = next_line.spans[0]
            cite = _BROKEN_CITE_TEX.fullmatch("".join(formula.content.split()))
            start = surface.rfind("[")
            if (
                tail.kind != "text" or not _BROKEN_CITE_TAIL.match(RICH_TAG.sub("", tail.content))
                or not cite or start < 0
            ):  # fmt: skip
                continue
            head = _BROKEN_CITE_HEAD.fullmatch(surface[start:])
            if not head or head[0].rstrip(",") != cite[1].rstrip(","):
                continue
            selected = glyphs[-len(head[0]) :]
            if any(_is_math_glyph(c) or c.italic for c in selected) or not formula.bbox.contains_point(
                *selected[0].bbox.center, 0.5
            ):
                continue
            spans[i] = LayoutSpan(kind="text", content=text_of(selected), bbox=_box(selected))
    return line.model_copy(update={"spans": [s for s in spans if s.kind != "text" or s.content.strip()]})


def _trim_trailing_prose_punct(line: LayoutLine, row: Sequence[Char]) -> LayoutLine:
    if not row:
        return line
    prose = [c for c in row if c.c.isalpha() and not c.italic and not _is_math_glyph(c)]
    size, baseline = main_metrics(prose or row)
    spans = line.spans.copy()
    for i in reversed(range(len(spans))):
        span = spans[i]
        if span.kind != "inline_formula" or not span.located:
            continue
        owned = [c for c in chars_in(row, span.bbox, tol=0) if c.c.strip()]
        if len(owned) < 2:
            continue
        tail = owned[-1]
        if tail.c not in {",", ";", "."} or tail.italic or _is_math_glyph(tail) or script_glyph(tail, size, baseline):
            continue
        body = _native_letters(owned[:-1])
        if _delimiters(span.content)[1] or _delimiters(body)[1]:
            continue
        if tail.c == "." and (
            body[-1] in ".0123456789"
            or re.search(r"(?:^|[^A-Za-z])[A-Za-z]$", body)
            or (span.content.rstrip().endswith("const.}") and re.search(r"(?<![A-Za-z])const$", body))
        ):
            continue
        latex = span.content.rstrip()
        if latex.endswith(tail.c):
            if latex.endswith("\\" + tail.c):
                continue
            latex = latex[:-1].rstrip()
        prev_x1 = max(c.bbox.x1 for c in owned[:-1])
        crop_limit = tail.bbox.x0 - 0.35
        if not _native_chars_cover_formula(latex, owned[:-1]):
            # 有墨迹的字形可能缺少 Unicode 映射。主体不全时，只在已确认的标点边界裁切。
            prev_x1 = max(prev_x1, crop_limit)
        x1 = min(prev_x1 + 0.2, crop_limit) if crop_limit >= prev_x1 else min(tail.bbox.x0, prev_x1)
        if x1 <= span.bbox.x0:
            continue
        spans[i] = span.model_copy(update={"bbox": span.bbox.model_copy(update={"x1": x1}), "content": latex})
        if i + 1 < len(spans) and spans[i + 1].kind == "text":
            after = spans[i + 1]
            text = after.content
            if not RICH_TAG.sub("", text).lstrip().startswith(tail.c):
                text = tail.c + text
            spans[i + 1] = after.model_copy(update={"content": text, "bbox": _union_box(after.bbox, tail.bbox)})
        else:
            spans.insert(i + 1, LayoutSpan(kind="text", content=tail.c, bbox=tail.bbox))
    return line.model_copy(update={"spans": spans})


def _trim_trailing_citation_brackets(line: LayoutLine, row: Sequence[Char]) -> LayoutLine:
    """将公式右缘吞入的普通正文字体文献引用 [N] / [N, M] 裁回右侧正文并收紧公式右边界。"""
    if not row or not any(s.kind == "inline_formula" and s.located for s in line.spans):
        return line
    prose = [c for c in row if c.c.isalpha() and not c.italic and not _is_math_glyph(c)]
    size, baseline = main_metrics(prose or row)
    spans = line.spans.copy()
    changed = False
    for i in reversed(range(len(spans))):
        span = spans[i]
        if span.kind != "inline_formula" or not span.located:
            continue
        latex = span.content.rstrip()
        cite_match = _TRAILING_CITATION_BRACKET.search(latex)
        if cite_match is None:
            continue
        new_latex = latex[: cite_match.start()].rstrip()
        if not new_latex or _delimiters(new_latex)[1]:
            continue
        tail_expr = re.sub(r"(?:\\right\s*|\\bigr?\s*)$", "", new_latex).rstrip()
        if _NON_CITABLE_LATEX_TAIL.search(tail_expr):
            continue
        owned = [c for c in chars_in(row, span.bbox, tol=0.5) if c.c.strip()]
        open_pos = next((k for k in range(len(owned) - 1, -1, -1) if owned[k].c == "["), None)
        if open_pos is None or open_pos == 0 or owned[-1].c != "]":
            continue
        head_chars, cite_chars = owned[:open_pos], owned[open_pos:]
        expected_cite = "[" + re.sub(r"\s+", "", cite_match.group(1)) + "]"
        if unicodedata.normalize("NFKC", "".join(c.c for c in cite_chars)) != expected_cite:
            continue
        if any(_is_math_glyph(c) or c.italic or script_glyph(c, size, baseline) for c in cite_chars):
            continue
        if cite_chars[0].bbox.x0 - head_chars[-1].bbox.x1 < 0.12 * size:
            continue
        prev_x1 = max(c.bbox.x1 for c in head_chars)
        crop_limit = cite_chars[0].bbox.x0 - 0.35
        x1 = min(prev_x1 + 0.2, crop_limit) if crop_limit >= prev_x1 else min(cite_chars[0].bbox.x0, prev_x1)
        if x1 <= span.bbox.x0:
            continue
        spans[i] = span.model_copy(update={"bbox": span.bbox.model_copy(update={"x1": x1}), "content": new_latex})
        cite_text = text_of(cite_chars)
        cite_box = _box(cite_chars)
        if i + 1 < len(spans) and spans[i + 1].kind == "text":
            after = spans[i + 1]
            after_plain = RICH_TAG.sub("", after.content).lstrip()
            if not after_plain.startswith(cite_text):
                sep = "" if not after_plain or after_plain[0] in ".,;:!?)" else " "
                new_after = f"{cite_text}{sep}{after.content.lstrip()}"
            else:
                new_after = after.content
            spans[i + 1] = after.model_copy(update={"content": new_after, "bbox": _union_box(after.bbox, cite_box)})
        else:
            spans.insert(i + 1, LayoutSpan(kind="text", content=cite_text, bbox=cite_box))
        changed = True
    return line.model_copy(update={"spans": spans}) if changed else line


def _recover_left_underscore_identifier(line: LayoutLine, row: Sequence[Char]) -> LayoutLine:
    """将从下划线处劈裂的正文与公式（如 warmup_ + .steps = 4000）按无缝原生字形拼回完整公式。"""
    if not row or len(line.spans) < 2 or not any(s.kind == "inline_formula" and s.located for s in line.spans):
        return line
    vis = [c for c in row if c.c.strip()]
    if not vis:
        return line
    size, _ = main_metrics(vis)
    spans = line.spans.copy()
    changed = False
    i = 0
    while i + 1 < len(spans):
        prev, formula = spans[i], spans[i + 1]
        if prev.kind != "text" or formula.kind != "inline_formula" or not formula.located:
            i += 1
            continue
        plain_prev = RICH_TAG.sub("", prev.content)
        pm = _UNDERSCORE_LEFT_IDENT.search(plain_prev)
        fm = _UNDERSCORE_RIGHT_IDENT.match(formula.content)
        if pm is None or fm is None:
            i += 1
            continue
        prefix = pm.group(1)
        tail_compact = re.sub(r"\s+", "", fm.group(1))
        candidates = [
            idx
            for idx, ch in enumerate(vis)
            if ch.c == "_"
            and abs(ch.bbox.center[0] - formula.bbox.x0) <= 0.8 * size
            and idx >= len(prefix)
            and idx + len(tail_compact) < len(vis)
        ]
        matched_slice: tuple[list[Char], Char] | None = None
        for idx in sorted(candidates, key=lambda k: abs(vis[k].bbox.center[0] - formula.bbox.x0)):
            if idx - len(prefix) > 0:
                before = vis[idx - len(prefix) - 1]
                first_p = vis[idx - len(prefix)]
                if before.c.isalnum() and first_p.bbox.x0 - before.bbox.x1 <= 0.18 * size:
                    continue
            p_chars = vis[idx - len(prefix) : idx]
            us_char = vis[idx]
            t_chars = vis[idx + 1 : idx + 1 + len(tail_compact)]
            if (
                unicodedata.normalize("NFKC", "".join(c.c for c in p_chars)) == prefix
                and unicodedata.normalize("NFKC", "".join(c.c for c in t_chars)) == tail_compact
                and all(b.bbox.x0 - a.bbox.x1 <= 0.18 * size for a, b in pairwise([*p_chars, us_char, *t_chars]))
                and all(_is_math_glyph(c) or c.italic for c in (*p_chars, *t_chars))
            ):
                matched_slice = (p_chars, us_char)
                break
        if matched_slice is None:
            i += 1
            continue
        p_chars, us_char = matched_slice
        new_latex = rf"\mathit{{{prefix}}}\_\mathit{{{tail_compact}}}" + formula.content[fm.end() :]
        new_formula_box = _union_box(formula.bbox, _box([*p_chars, us_char]))
        spans[i + 1] = formula.model_copy(update={"content": new_latex, "bbox": new_formula_box})
        new_prev_content = _rich_slice(prev.content, 0, pm.start())
        if not RICH_TAG.sub("", new_prev_content).strip():
            spans.pop(i)
        else:
            new_x1 = min(prev.bbox.x1, p_chars[0].bbox.x0)
            new_prev_box = prev.bbox.model_copy(update={"x1": new_x1}) if new_x1 > prev.bbox.x0 else prev.bbox
            spans[i] = prev.model_copy(update={"content": new_prev_content, "bbox": new_prev_box})
        changed = True
        i += 1
    return line.model_copy(update={"spans": spans}) if changed else line


def _clamp_line_formulas(
    line: LayoutLine,
    chars: Sequence[Char],
    block_centers: Sequence[float],
    block_rows: Sequence[Sequence[Char]] | None = None,
    *,
    indices: Sequence[int] | None = None,
) -> LayoutLine:
    if len(block_centers) < 2 or not any(s.kind == "inline_formula" and s.located for s in line.spans):
        return line
    rows = block_rows if block_rows is not None else visual_lines(chars)
    idx = _line_row(line, chars, block_centers)
    spans = line.spans.copy()
    for i in range(len(spans)) if indices is None else indices:
        span = spans[i]
        if span.kind != "inline_formula" or not span.located:
            continue
        box = span.bbox
        owned = [c for c in chars_in(rows[idx], box, tol=0.5) if c.c.strip()]
        normal = _box([c for c in owned if c.bbox.height <= _NORMAL_GLYPH_HEIGHT * c.size] or owned) if owned else box
        top, bottom = box.y0, box.y1
        if idx > 0:
            top = max(top, _neighbor_limit(normal, box, owned, block_centers, rows, idx, above=True))
        if idx + 1 < len(block_centers):
            bottom = min(bottom, _neighbor_limit(normal, box, owned, block_centers, rows, idx, above=False))
        if top < bottom and (top != box.y0 or bottom != box.y1):
            spans[i] = span.model_copy(update={"bbox": box.model_copy(update={"y0": top, "y1": bottom})})
    return line.model_copy(update={"spans": spans})


def _relation_counts(parts: Iterable[str]) -> dict[str, int]:
    joined = "".join(RICH_TAG.sub("", part) for part in parts)
    return {op: joined.count(op) for op in _RELATION_CHARS}


def _identifier_start(row: Sequence[Char], op: int, size: float) -> int:
    end = op
    while end and row[end - 1].c.isspace():
        end -= 1
    if not end or row[op].bbox.x0 - row[end - 1].bbox.x1 > 0.6 * size:
        return op
    start = end
    while start and row[start - 1].c.isalnum():
        if start < end and row[start].bbox.x0 - row[start - 1].bbox.x1 > 0.22 * size:
            break
        start -= 1
    token = row[start:end]
    word = _native_letters(token)
    if not word or not word[0].isalpha() or word.lower() in _BRIDGE_STOP_WORDS:
        return op
    # 一个普通正文词也可能紧挨关系符，仅收有变量外观的标识符。
    if len(word) == 1 or word[0].isupper() or all(_is_math_glyph(c) or c.italic for c in token):
        return start
    return op


def _promote_text_span(
    span: LayoutSpan, row: Sequence[Char], size: float, baseline: float | None, cy: float
) -> list[LayoutSpan]:
    glyphs = [
        c
        for c in row
        if span.bbox.x0 - 0.5 <= c.bbox.center[0] <= span.bbox.x1 + 0.5
        and (span.bbox.contains_point(*c.bbox.center, 0.5) or script_glyph(c, size, baseline))
    ]
    plain = RICH_TAG.sub("", span.content)
    normalized = unicodedata.normalize("NFKC", plain)
    spans: list[LayoutSpan] = []
    text_start = glyph_start = 0
    for i, c in enumerate(glyphs):
        letter = _blackboard_letter(c)
        if letter is None or i < glyph_start:
            continue
        end = _script_end(glyphs, i, size, baseline, cy)
        op = i - 1
        while op >= glyph_start and glyphs[op].c.isspace():
            op -= 1
        relation = op >= glyph_start and glyphs[op].c in _SET_RELATIONS and c.bbox.x0 - glyphs[op].bbox.x1 <= 0.8 * size
        if not relation and end == i + 1:
            continue
        marker = "^"
        if end == i + 1:
            marker = "_"
            end = _script_end(glyphs, i, size, baseline, cy, lower=True)
        script = glyphs[i + 1 : end]
        start = _identifier_start(glyphs, op, size) if relation else i
        start = max(start, glyph_start)
        pattern = letter + _script_pattern(script, marker)
        latex = rf"\mathbb{{{letter}}}" + _script_latex(script, marker)
        if relation:
            identifier = [g for g in glyphs[start:op] if g.c.strip()]
            sub = len(identifier)
            while sub > 1 and _is_lower_script(identifier[sub - 1], size, baseline, cy):
                sub -= 1
            prefix = _native_letters(identifier[:sub])
            lhs = prefix + _script_latex(identifier[sub:], "_")
            lhs_pattern = re.escape(prefix) + _script_pattern(identifier[sub:], "_")
            op_text = glyphs[op].c
            pattern = (lhs_pattern + r"\s*" if prefix else "") + re.escape(op_text) + r"\s*" + pattern
            latex = " ".join(filter(None, (lhs, _SET_RELATIONS[op_text], latex)))
        matches = list(re.finditer(pattern, normalized))
        if not matches:
            continue
        if len(matches) == 1:
            match = matches[0]
        else:
            # 右侧可能有多个形同 Ro 的词；按原生字符序列中的实际出现次序配对。
            native = _native_letters(glyphs)
            physical = list(re.finditer(pattern, native))
            pos = len(_native_letters(glyphs[:start]))
            occurrence = next((n for n, m in enumerate(physical) if m.start() == pos), None)
            if occurrence is None or len(matches) != len(physical):
                continue
            match = matches[occurrence]
        lo, hi = _source_offset(plain, match.start()), _source_offset(plain, match.end())
        if lo < text_start:
            continue
        left = _rich_slice(span.content, text_start, lo)
        if left.strip():
            if start == glyph_start:
                continue
            spans.append(span.model_copy(update={"content": left, "bbox": _box(glyphs[glyph_start:start])}))
        spans.append(LayoutSpan(kind="inline_formula", content=latex, bbox=_box(glyphs[start:end])))
        text_start, glyph_start = hi, end
    if not spans:
        return [span]
    rest = _rich_slice(span.content, text_start, len(plain))
    if rest.strip():
        if glyph_start == len(glyphs):
            return [span]
        spans.append(span.model_copy(update={"content": rest, "bbox": _box(glyphs[glyph_start:])}))
    return spans


_CMEX_BIG_OPS: dict[str, str] = {
    "P": r"\sum",
    "X": r"\sum",
    "Q": r"\prod",
    "Y": r"\prod",
    "R": r"\int",
    "Z": r"\int",
    "S": r"\bigcup",
    "[": r"\bigcup",
    "T": r"\bigcap",
    "\\": r"\bigcap",
}
_NATIVE_MATH_SYM: dict[str, str] = {
    "·": r"\cdot",
    "×": r"\times",
    "−": "-",
    "≤": r"\le",
    "≥": r"\ge",
    "≪": r"\ll",
    "≫": r"\gg",
    "⊤": r"\top",
    "≠": r"\neq",
    "≈": r"\approx",
    "≉": r"\not\approx",
    "∇": r"\nabla",
    "Ω": r"\Omega",
    "η": r"\eta",
    "ℓ": r"\ell",
    "∈": r"\in",
    "±": r"\pm",
    "∑": r"\sum",
    "∏": r"\prod",
    "∫": r"\int",
    "∞": r"\infty",
    "→": r"\to",
    "⊗": r"\otimes",
    "◦": r"\circ",
}
_OMITTED_MATH_OP_CHARS = frozenset("=·∑∫∏∈≤≥≠≈±×+−")
_TRAILING_TEX_COMMAND = re.compile(r"\\[A-Za-z]+$")
_RECOVERY_MATH_FONT = re.compile(rf"{MATH_FONT.pattern}|MTMI|MTSYN|TeX-matha", re.I)
_CALLIGRAPHIC_FONT = re.compile(r"CMSY\d+", re.I)
_MATH_OPERAND = r"(?:[^\W\d_]|\d+(?:\.\d+)?)"
_SCRIPTED_EQUATION = re.compile(
    rf"(?:∇|∂)?[^\W\d_][=<>≤≥≠≈≉≪≫](?:(?P<constant>const\.)|{_MATH_OPERAND}(?:[+−·×⊗]{_MATH_OPERAND})*)"
)
_MEMBERSHIP_GROUP = re.compile(rf"[^\W\d_][∈∉](?:{_NATIVE_GROUP.pattern})")
_FUNCTION_ARGS = re.compile(rf"\({_GROUP_ELEMENT}(?:,{_GROUP_ELEMENT})*\)")
_CAPTION_EQUALITY = re.compile(r"([^\W\d_])=(\d+(?:\.\d+)?)")
_DASH_SUBSCRIPT = re.compile(r"<sub>[-−–—]</sub>")
_RATE_UNIT = re.compile(rf"(?:{UNIT_SYMBOL})/(?:{UNIT_SYMBOL})(?![A-Za-z/])")
_ACCENT_COMMANDS = {
    **dict.fromkeys(_DOT_GLYPHS, r"\dot"),
    **dict.fromkeys(_BAR_GLYPHS, r"\bar"),
    **dict.fromkeys("\u0303\u02dc", r"\tilde"),
}


def _calligraphic_letter(ch: Char) -> str | None:
    if ch.c.isascii():
        return ch.c if ch.c.isupper() and _CALLIGRAPHIC_FONT.fullmatch(ch.font) else None
    if len(ch.c) == 1 and "SCRIPT" in unicodedata.name(ch.c, "").split():
        letter = unicodedata.normalize("NFKC", ch.c)
        if letter.isascii() and letter.isupper():
            return letter
    return None


def _has_recovery_math_glyph(ch: Char) -> bool:
    return bool(_RECOVERY_MATH_FONT.search(ch.font) or _is_math_glyph(ch) or _calligraphic_letter(ch))


def _native_glyph_latex(ch: Char) -> str:
    if re.search(r"CMEX", ch.font, re.I) and ch.c in _CMEX_BIG_OPS:
        return _CMEX_BIG_OPS[ch.c]
    if letter := _calligraphic_letter(ch):
        return rf"\mathcal{{{letter}}}"
    latex = _NATIVE_MATH_SYM.get(ch.c, unicodedata.normalize("NFKC", ch.c))
    return rf"\boldsymbol{{{latex}}}" if ch.bold and ch.c.isalnum() else latex


def _native_math_run_to_latex(glyphs: Sequence[Char], *, depth: int = 0) -> str:
    vis = sorted((c for c in glyphs if c.c.strip()), key=lambda c: (c.bbox.x0, c.bbox.y0))
    if not vis:
        return ""
    max_size = max(c.size for c in vis)
    main_glyphs = [c for c in vis if c.size > 0.85 * max_size] or vis
    main_size = statistics.median(c.size for c in main_glyphs)
    main_cy = statistics.median(c.bbox.center[1] for c in main_glyphs)
    items: list[tuple[str, Char, bool]] = []
    i = 0
    while i < len(vis):
        ch = vis[i]
        if ch.size <= 0.85 * main_size:
            items.append((_native_glyph_latex(ch), ch, False))
            i += 1
            continue
        sym = _native_glyph_latex(ch)
        j = i + 1
        while j < len(vis) and vis[j].size <= 0.85 * main_size:
            j += 1
        script = vis[i + 1 : j]
        lower = [g for g in script if g.bbox.center[1] >= main_cy]
        upper = [g for g in script if g.bbox.center[1] < main_cy]
        sub = ""
        sup = ""
        if lower:
            sub_body = (
                _native_math_run_to_latex(lower, depth=depth + 1)
                if depth < 2
                else "".join(_native_glyph_latex(g) for g in lower)
            )
            if sub_body:
                sub = f"_{{{sub_body}}}"
        if upper:
            sup_body = (
                _native_math_run_to_latex(upper, depth=depth + 1)
                if depth < 2
                else "".join(_native_glyph_latex(g) for g in upper)
            )
            if sup_body:
                sup = f"^{{{sup_body}}}"
        items.append((f"{sym}{sub}{sup}", ch, bool(sub or sup)))
        i = j
    if not items:
        return ""
    out = [items[0][0]]
    for (prev_tok, prev_ch, prev_script), (tok, ch, has_script) in pairwise(items):
        if depth > 0:
            sep = " " if _TRAILING_TEX_COMMAND.search(prev_tok) and tok[:1].isalpha() else ""
        else:
            tight_digits = (
                not prev_script
                and not has_script
                and prev_tok.isdigit()
                and tok.isdigit()
                and ch.bbox.x0 - prev_ch.bbox.x1 <= 0.25 * main_size
            )
            sep = "" if tight_digits else " "
        out.append(sep + tok)
    return "".join(out)


def _has_omitted_math_signal(run: Sequence[Char]) -> bool:
    if len(run) == 1:
        ch = run[0]
        return _calligraphic_letter(ch) is not None
    if len(run) < 3:
        return False
    return any(
        ch.c in _OMITTED_MATH_OP_CHARS or (bool(re.search(r"CMEX", ch.font, re.I)) and ch.c in _CMEX_BIG_OPS)
        for ch in run
    )


def _replace_math_hole(
    span: LayoutSpan, glyphs: Sequence[Char], start: int, end: int, latex: str, *, accent: bool = False
) -> list[LayoutSpan] | None:
    """要求整个片段在缺口以外逐字对齐，再用确切的原生字形框补公式。"""
    plain = RICH_TAG.sub("", span.content)
    offsets = [(i, c) for i, ch in enumerate(plain) for c in unicodedata.normalize("NFKC", ch) if not c.isspace()]
    wanted = "".join(c for _, c in offsets)
    prefix = "".join(_native_letters(glyphs[:start]).split())
    suffix = "".join(_native_letters(glyphs[end:]).split())
    punct = ""
    if suffix[:1] in {",", ";"} and not wanted.endswith(suffix):
        punct, suffix = suffix[0], suffix[1:]
    # 两层经位置核实的重音足以识别短行末尾的变量，仍须对齐缺口外的正文。
    stacked = accent and len({_ACCENT_COMMANDS[g.c] for g in glyphs[start:end] if g.c in _ACCENT_COMMANDS}) > 1
    if (
        len(prefix) + len(suffix) < (1 if stacked else 8)
        or len(prefix) + len(suffix) > len(wanted)
        or not wanted.startswith(prefix)
        or not wanted.endswith(suffix)
    ):
        return None
    stop = len(wanted) - len(suffix)
    retained = wanted[len(prefix) : stop]
    native = "".join("".join(unicodedata.normalize("NFKC", c.c).split()) for c in glyphs[start:end])
    if retained == native:
        return None
    remaining = iter(native)
    supported = not (Counter(retained) - Counter(native)) if accent else all(c in remaining for c in retained)
    if not supported:
        return None
    left = offsets[len(prefix) - 1][0] + 1 if prefix else 0
    right = offsets[stop][0] if stop < len(offsets) else len(plain)
    replacement = []
    if prefix:
        replacement.append(span.model_copy(update={"content": _rich_slice(span.content, 0, left),
                                                   "bbox": _box(glyphs[:start])}))  # fmt: skip
    replacement.append(LayoutSpan(kind="inline_formula", content=latex, bbox=_box(glyphs[start:end])))
    if end < len(glyphs):
        content = (punct + " " if punct else "") + _rich_slice(span.content, right, len(plain))
        replacement.append(span.model_copy(update={"content": content, "bbox": _box(glyphs[end:])}))
    return replacement


def _recover_dash_subscript(
    span: LayoutSpan, glyphs: Sequence[Char], base: list[int], size: float, baseline: float | None
) -> list[LayoutSpan] | None:
    """用紧贴基字的原生小字校正仅识别出横杠的下标。"""
    if baseline is None:
        return None
    for mark in _DASH_SUBSCRIPT.finditer(span.content):
        head, tail = span.content[: mark.start()], span.content[mark.end() :]
        prefix = "".join(unicodedata.normalize("NFKC", RICH_TAG.sub("", head)).split())
        for start, end in pairwise([*base, len(glyphs)]):
            atom = glyphs[start]
            if (
                end <= start + 1
                or not atom.c.isalpha()
                or not _has_recovery_math_glyph(atom)
                or any(c.origin_y is None or c.origin_y <= baseline for c in glyphs[start + 1 : end])
                or any(b.bbox.x0 - a.bbox.x1 > 0.25 * size for a, b in pairwise(glyphs[start:end]))
                or _native_letters(glyphs[: start + 1]) != prefix
            ):
                continue
            cleaned = span.model_copy(update={"content": head + tail})
            if parts := _replace_math_hole(cleaned, glyphs, start, end, _native_math_run_to_latex(glyphs[start:end])):
                return parts
    return None


def _recover_partially_omitted_math(
    span: LayoutSpan, glyphs: Sequence[Char], space_before: Sequence[bool], size: float, baseline: float | None
) -> list[LayoutSpan] | None:
    scripts = [
        c.c.isalnum()
        and c.size <= 0.85 * size
        and baseline is not None
        and c.origin_y is not None
        and abs(c.origin_y - baseline) >= 0.12 * size
        for c in glyphs
    ]
    base = [i for i, script in enumerate(scripts) if not script]
    if (parts := _recover_dash_subscript(span, glyphs, base, size, baseline)) is not None:
        return parts
    text = "".join(glyphs[i].c for i in base)
    for equation in _SCRIPTED_EQUATION.finditer(text):
        start = base[equation.start()]
        end = base[equation.end()] if equation.end() < len(base) else len(glyphs)
        if not any(scripts[start:end]) or not any(_RECOVERY_MATH_FONT.search(c.font) for c in glyphs[start:end]):
            continue
        if (
            (start and glyphs[start - 1].c.isalnum() and not space_before[start])
            or (end < len(glyphs) and glyphs[end].c.isalnum() and not space_before[end])
            or any(b.bbox.x0 - a.bbox.x1 > 0.8 * size for a, b in pairwise(glyphs[start:end]))
        ):
            continue
        expr_end = base[equation.start("constant")] if equation["constant"] else end
        latex = _native_math_run_to_latex(glyphs[start:expr_end])
        if constant := equation["constant"]:
            latex += rf" \mathrm{{{constant}}}"
        if parts := _replace_math_hole(span, glyphs, start, end, latex):
            return parts

    for match in _MEMBERSHIP_GROUP.finditer(text):
        start, relation = base[match.start()], base[match.start() + 1]
        end = base[match.end() - 1] + 1
        if (
            not _has_recovery_math_glyph(glyphs[relation])
            or (start and glyphs[start - 1].c.isalnum() and not space_before[start])
            or any(b.bbox.x0 - a.bbox.x1 > 0.8 * size for a, b in pairwise(glyphs[start:end]))
        ):
            continue
        head = _native_math_run_to_latex(glyphs[start:relation])
        operator = _SET_RELATIONS[glyphs[relation].c]
        group = match[0][2:].translate(_GROUP_ESCAPE)
        if parts := _replace_math_hole(span, glyphs, start, end, f"{head} {operator} {group}"):
            return parts

    for i, (start, end) in enumerate(pairwise(base)):
        ch = glyphs[start]
        if (
            not ch.c.isalpha() or not _has_recovery_math_glyph(ch) or end == start + 1
            or baseline is None or not all((c.origin_y or 0) > baseline for c in glyphs[start + 1 : end])
            or space_before[start + 1] or (start and glyphs[start - 1].c.isalnum() and not space_before[start])
        ):  # fmt: skip
            continue
        args = _FUNCTION_ARGS.match(text, i + 1)
        if args and not space_before[end]:
            end = base[args.end() - 1] + 1
        elif not _calligraphic_letter(ch):
            continue
        if (end < len(glyphs) and glyphs[end].c.isalnum() and not space_before[end]) or any(
            b.bbox.x0 - a.bbox.x1 > 0.5 * size for a, b in pairwise(glyphs[start:end])
        ):
            continue
        latex = _native_math_run_to_latex(glyphs[start:end])
        if parts := _replace_math_hole(span, glyphs, start, end, latex):
            return parts

    for start, ch in enumerate(glyphs[:-1]):
        if not ((ch.italic and ch.c.isalpha()) or ch.c == "◦"):
            continue
        end = start + 1
        while end < len(glyphs):
            mark = glyphs[end]
            if (
                mark.c not in _ACCENT_COMMANDS
                or not _RECOVERY_MATH_FONT.search(mark.font)
                or mark.bbox.x0 < ch.bbox.x0
                or mark.bbox.x1 > ch.bbox.x1 + 0.1 * size
                or mark.bbox.center[1] > ch.bbox.center[1] + 0.1 * size
            ):
                break
            end += 1
        if end == start + 1 or end > start + 3:
            continue
        if ch.c.isalpha() and (
            (start and glyphs[start - 1].c.isalnum() and not space_before[start])
            or (end < len(glyphs) and glyphs[end].c.isalnum() and not space_before[end])
        ):
            continue
        latex = _native_glyph_latex(ch)
        for mark in sorted(glyphs[start + 1 : end], key=lambda c: c.bbox.y0, reverse=True):
            latex = f"{_ACCENT_COMMANDS[mark.c]}{{{latex}}}"
        if (
            end + 1 < len(glyphs)
            and glyphs[end].c in {"=", "≤", "≥", "≪", "≫"}
            and _RECOVERY_MATH_FONT.search(glyphs[end].font)
            and glyphs[end + 1].c.isdecimal()
            and glyphs[end].bbox.x0 - ch.bbox.x1 <= 0.5 * size
        ):
            relation = glyphs[end]
            end += 1
            number_start = end
            while end < len(glyphs) and (glyphs[end].c.isdecimal() or glyphs[end].c == "."):
                if end > number_start and space_before[end]:
                    break
                end += 1
            if number := _native_letters(glyphs[number_start:end]).rstrip("."):
                end = number_start + len(number)
                latex = f"{latex} {_native_glyph_latex(relation)} {number}"
                # 只吸收与数值紧邻的完整复合单位，避免把后面的正文词和标点纳入裁图。
                unit_end = next((i for i in range(end + 1, len(glyphs)) if space_before[i]), len(glyphs))
                if unit := _RATE_UNIT.match(_native_letters(glyphs[end:unit_end])):
                    end += unit.end()
                    latex += rf"\,\mathrm{{{unit[0]}}}"
        if parts := _replace_math_hole(span, glyphs, start, end, latex, accent=True):
            return parts
    return None


def _recover_caption_equalities(
    span: LayoutSpan, glyphs: Sequence[Char], space_before: Sequence[bool], size: float, baseline: float | None
) -> list[LayoutSpan] | None:
    """仅当单字变量和数值均对齐、等号由数学字体绘制时，切出图注等式。"""
    positions = [
        (i, c) for i, glyph in enumerate(glyphs) for c in unicodedata.normalize("NFKC", glyph.c) if not c.isspace()
    ]
    native = "".join(c for _, c in positions)
    candidates = list(_CAPTION_EQUALITY.finditer(native))
    if not candidates:
        return None
    plain = RICH_TAG.sub("", span.content)
    offsets = [(i, c) for i, ch in enumerate(plain) for c in unicodedata.normalize("NFKC", ch) if not c.isspace()]
    wanted = "".join(c for _, c in offsets)
    aligned = {
        i + k: j + k
        for i, j, count in difflib.SequenceMatcher(None, native, wanted, autojunk=False).get_matching_blocks()
        for k in range(count)
    }
    cuts: list[tuple[int, int, int, int, str]] = []
    for match in candidates:
        lo, hi = match.span()
        start, end = positions[lo][0], positions[hi - 1][0] + 1
        run = glyphs[start:end]
        if (
            len(run) != hi - lo
            or not run[0].italic
            or run[1].c != "="
            or not _RECOVERY_MATH_FONT.search(run[1].font)
            or (start and glyphs[start - 1].c.isalnum() and not space_before[start])
            or (end < len(glyphs) and glyphs[end].c.isalnum() and not space_before[end])
            or any(space_before[start + 3 : end])
            or any(script_glyph(c, size, baseline) for c in run)
            or any(b.bbox.x0 - a.bbox.x1 > 0.8 * size for a, b in pairwise(run))
        ):
            continue
        left = aligned.get(lo)
        if left is None or lo + 1 in aligned or any(aligned.get(i) != left + i - lo - 1 for i in range(lo + 2, hi)):
            continue
        latex = f"{_native_glyph_latex(run[0])} = {match[2]}"
        cuts.append((start, end, left, left + hi - lo - 1, latex))
    if not cuts:
        return None

    spans = []
    glyph_start = text_start = 0
    for start, end, left, right, latex in [*cuts, (len(glyphs), len(glyphs), len(wanted), len(wanted), "")]:
        chunk = glyphs[glyph_start:start]
        text = wanted[text_start:left]
        if bool(chunk) != bool(text):
            return None
        if chunk:
            first = offsets[text_start][0]
            last = offsets[left - 1][0] + 1
            content = _rich_slice(span.content, first, last)
            prose = span.model_copy(update={"content": content, "bbox": _box(chunk)})
            if text == "".join(_native_letters(chunk).split()):
                spans.append(prose)
            elif parts := _recover_partially_omitted_math(
                prose, chunk, space_before[glyph_start:start], size, baseline
            ):
                spans.extend(parts)
            else:
                return None  # 未对齐的剩余正文不能用已定位的等号作补字依据。
        if latex:
            spans.append(LayoutSpan(kind="inline_formula", content=latex, bbox=_box(glyphs[start:end])))
        glyph_start, text_start = end, right
    return spans


def _definition_symbol(span: LayoutSpan, glyphs: list[Char]) -> list[LayoutSpan] | None:
    """逐行符号释义中，按原生字形恢复等号左侧被误拆或丢失的基字和上下标。"""
    plain = RICH_TAG.sub("", span.content)
    lhs, mark, gloss = plain.partition("=")
    if not mark or not re.match(r"\s*[A-Za-z]{2,}", gloss):
        return None
    eq = next((i for i, c in enumerate(glyphs[:6]) if c.c == "="), 0)
    if eq < 2:
        return None
    base, *scripts = glyphs[:eq]
    if not base.c.isalpha() or not (base.italic or _is_math_glyph(base)):
        return None
    if any(
        not ch.c.isalnum() or ch.size > 0.85 * base.size or ch.bbox.x0 - prev.bbox.x1 > 0.35 * base.size
        for prev, ch in pairwise([base, *scripts])
    ):
        return None
    parsed = "".join(lhs.split())
    native = _native_letters(glyphs[:eq])
    if parsed != _native_letters(scripts) and (
        len(parsed) != len(native) or any(a != b and not is_pua(a) for a, b in zip(parsed, native, strict=True))
    ):
        return None
    if not text_of(glyphs[eq + 1 :]).startswith(gloss.strip().split()[0]):
        return None
    return [
        LayoutSpan(kind="inline_formula", content=_native_math_run_to_latex(glyphs[:eq]), bbox=_box(glyphs[:eq])),
        span.model_copy(update={"content": _rich_slice(span.content, len(lhs), len(plain)), "bbox": _box(glyphs[eq:])}),
    ]


def _recover_omitted_math_in_span(
    span: LayoutSpan, row: Sequence[Char], size: float, baseline: float | None, *, caption: bool
) -> list[LayoutSpan]:
    raw_glyphs = sorted(
        (
            c
            for c in row
            if span.bbox.x0 - 0.5 <= c.bbox.center[0] <= span.bbox.x1 + 0.5
            and (span.bbox.contains_point(*c.bbox.center, 0.5) or script_glyph(c, size, baseline))
        ),
        key=lambda c: (c.bbox.x0, c.bbox.y0),
    )
    vis: list[Char] = []
    space_before: list[bool] = []
    saw_space = False
    for ch in raw_glyphs:
        if not ch.c.strip():
            saw_space = True
        else:
            vis.append(ch)
            space_before.append(saw_space)
            saw_space = False
    # 纯文本补字已能处理的简单等式沿用文字，避免改变已有图注的排版。
    if (
        caption
        and any(c.c == "=" for c in vis)
        and recover_dropped_chars(span.content, text_of(raw_glyphs)) == span.content
        and (equalities := _recover_caption_equalities(span, vis, space_before, size, baseline))
    ):
        return equalities
    if len(vis) < 5:
        return [span]
    if not caption and (parts := _definition_symbol(span, vis)):
        return parts
    if parts := _recover_partially_omitted_math(span, vis, space_before, size, baseline):
        return parts

    runs: list[tuple[int, int]] = []
    idx = 0
    while idx < len(vis):
        if not MATH_FONT.search(vis[idx].font):
            idx += 1
            continue
        end = idx + 1
        while end < len(vis) and MATH_FONT.search(vis[end].font):
            if vis[end].bbox.x0 - vis[end - 1].bbox.x1 > 2.5 * size:
                break
            end += 1
        if _has_omitted_math_signal(vis[idx:end]):
            runs.append((idx, end))
        idx = end
    if not runs:
        return [span]

    plain = RICH_TAG.sub("", span.content)
    spans: list[LayoutSpan] = []
    cur_text_pos = 0
    cur_glyph_idx = 0
    pending_prefix = ""

    def append_text(content: str, lo: int, hi: int) -> None:
        remaining = span.model_copy(update={"content": content, "bbox": _box(vis[lo:hi])})
        spans.extend(_recover_partially_omitted_math(remaining, vis[lo:hi], space_before[lo:hi], size, baseline)
                     or [remaining])  # fmt: skip

    for ms, me in runs:
        if ms < cur_glyph_idx:
            continue
        li = ms - 1
        left_punct = ""
        if li >= cur_glyph_idx and vis[li].c in {",", ";"} and not MATH_FONT.search(vis[li].font):
            left_punct = vis[li].c
            li -= 1
        l_start = li + 1
        while l_start > cur_glyph_idx:
            cand = vis[l_start - 1]
            if MATH_FONT.search(cand.font) or not cand.c.isalpha():
                break
            if l_start <= li and (space_before[l_start] or vis[l_start].bbox.x0 - cand.bbox.x1 > 0.4 * size):
                break
            l_start -= 1
        left_word = _native_letters(vis[l_start : li + 1])

        ri = me
        right_punct = ""
        if ri < len(vis) and vis[ri].c in {",", ";"} and not MATH_FONT.search(vis[ri].font):
            right_punct = vis[ri].c
            ri += 1
        r_end = ri
        while r_end < len(vis):
            cand = vis[r_end]
            if MATH_FONT.search(cand.font) or not cand.c.isalpha():
                break
            if r_end > ri and (space_before[r_end] or cand.bbox.x0 - vis[r_end - 1].bbox.x1 > 0.4 * size):
                break
            r_end += 1
        right_word = _native_letters(vis[ri:r_end])

        if len(left_word) < 2 or len(right_word) < 2:
            continue
        pattern = rf"(?<![A-Za-z]){re.escape(left_word)}(?P<gap>[\s,;]*){re.escape(right_word)}(?![A-Za-z])"
        matches = list(re.finditer(pattern, plain[cur_text_pos:]))
        if len(matches) != 1:
            continue
        match = matches[0]
        gap_start = cur_text_pos + match.start("gap")
        gap_end = cur_text_pos + match.end("gap")
        left_glyphs = vis[cur_glyph_idx:ms]
        math_glyphs = vis[ms:me]
        latex = _native_math_run_to_latex(math_glyphs)
        if not latex or not left_glyphs or not math_glyphs:
            continue
        left_content = _rich_slice(span.content, cur_text_pos, gap_start)
        if pending_prefix:
            if not RICH_TAG.sub("", left_content).lstrip().startswith(pending_prefix.strip()):
                left_content = pending_prefix + left_content
            pending_prefix = ""
        if left_punct and not RICH_TAG.sub("", left_content).rstrip().endswith(left_punct):
            left_content += left_punct
        if RICH_TAG.sub("", left_content).strip():
            append_text(left_content, cur_glyph_idx, ms)
        spans.append(LayoutSpan(kind="inline_formula", content=latex, bbox=_box(math_glyphs), located=True))
        cur_text_pos = gap_end
        cur_glyph_idx = me
        pending_prefix = f"{right_punct} " if right_punct else ""

    if not spans:
        return [span]
    rest_content = _rich_slice(span.content, cur_text_pos, len(plain))
    if pending_prefix and not RICH_TAG.sub("", rest_content).lstrip().startswith(pending_prefix.strip()):
        rest_content = pending_prefix + rest_content
    rest_glyphs = vis[cur_glyph_idx:]
    if RICH_TAG.sub("", rest_content).strip() and rest_glyphs:
        append_text(rest_content, cur_glyph_idx, len(vis))
    return spans


def recover_omitted_native_math_spans(block: LayoutBlock, chars: Sequence[Char]) -> LayoutBlock:
    """从原生正文、脚注和图注中补回有字形证据的行内数学公式。"""
    if block.type not in (BlockType.TEXT, BlockType.FOOTNOTE, BlockType.CAPTION) or not block.lines:
        return block
    if not any(_has_recovery_math_glyph(c) or c.c == "=" for c in chars):
        return block
    rows = visual_lines(chars)
    centers = [statistics.median(c.bbox.center[1] for c in row) for row in rows]
    lines = block.lines.copy()
    changed = False
    for i, line in enumerate(lines):
        if not any(s.kind == "text" and s.located for s in line.spans):
            continue
        idx = _line_row(line, chars, centers)
        row = rows[idx]
        if not any(_has_recovery_math_glyph(c) or c.c == "=" for c in row):
            continue
        size, baseline = main_metrics(row)
        existing = [s.bbox for s in line.spans if s.kind == "inline_formula" and s.located]
        available = [c for c in row if not any(box.contains_point(*c.bbox.center, 0.5) for box in existing)]
        spans: list[LayoutSpan] = []
        added: list[int] = []
        for span in line.spans:
            if span.kind == "text" and span.located:
                # 宽文本框偶尔罩住独立短片段。对齐缺字时只用本片段独占的字形。
                siblings = [
                    s.bbox
                    for s in line.spans
                    if s.kind == "text"
                    and s is not span
                    and s.located
                    and s.bbox.width < span.bbox.width
                    and span.bbox.intersection(s.bbox)
                ]
                own = [c for c in available if not any(b.contains_point(*c.bbox.center, 1) for b in siblings)]
                parts = _recover_omitted_math_in_span(
                    span, own, size, baseline, caption=block.type is BlockType.CAPTION
                )
                if len(parts) > 1 or parts[0] is not span:
                    added.extend(k for k, part in enumerate(parts, len(spans)) if part.kind == "inline_formula")
                spans.extend(parts)
            else:
                spans.append(span)
        if added:
            lines[i] = _clamp_line_formulas(
                line.model_copy(update={"spans": spans}), chars, centers, rows, indices=added
            )
            changed = True
    return block.model_copy(update={"lines": lines}) if changed else block


def promote_native_math_spans(block: LayoutBlock, chars: Sequence[Char]) -> LayoutBlock:
    """用黑板体加关系符或实测上标识别正文片段中的向量空间记号。"""
    if block.type is not BlockType.TEXT or not block.lines or not any(_blackboard_letter(c) for c in chars):
        return block
    rows = visual_lines(chars)
    centers = [statistics.median(c.bbox.center[1] for c in row) for row in rows]
    lines = block.lines.copy()
    changed = False
    for i, line in enumerate(lines):
        if not any(s.kind == "text" and s.located for s in line.spans):
            continue
        idx = _line_row(line, chars, centers)
        row = rows[idx]
        if not any(_blackboard_letter(c) for c in row):
            continue
        size, baseline = main_metrics(row)
        existing = [s.bbox for s in line.spans if s.kind == "inline_formula" and s.located]
        available = [c for c in row if not any(box.contains_point(*c.bbox.center) for box in existing)]
        spans: list[LayoutSpan] = []
        promoted: list[int] = []
        for span in line.spans:
            if span.kind == "text" and span.located:
                parts = _promote_text_span(span, available, size, baseline, centers[idx])
                promoted.extend(i for i, part in enumerate(parts, len(spans)) if part.kind == "inline_formula")
                spans.extend(parts)
            else:
                spans.append(span)
        if promoted:
            lines[i] = _clamp_line_formulas(
                line.model_copy(update={"spans": spans}), chars, centers, rows, indices=promoted
            )
            changed = True
    return block.model_copy(update={"lines": lines}) if changed else block


def clean_formula_lines(block: LayoutBlock, chars: Sequence[Char]) -> LayoutBlock:
    """MinerU 已给行级公式时，只重新定位确实吞字的行，其余沿用原坐标。"""
    block_rows = visual_lines(chars)
    block_centers = [statistics.median(c.bbox.center[1] for c in row) for row in block_rows]

    def finish(line: LayoutLine) -> LayoutLine:
        if block_rows and any(s.kind == "inline_formula" for s in line.spans):
            row = block_rows[_line_row(line, chars, block_centers)]
            line = _repair_native_formula_edges(line, row)
        return _clamp_line_formulas(line, chars, block_centers, block_rows)

    lines: list[LayoutLine] = []
    for li, line in enumerate(block.lines):
        next_line = block.lines[li + 1] if li + 1 < len(block.lines) else None
        if len(line.spans) >= 3 and chars:
            line = merge_torn_formulas(line, chars)
        if chars and any(s.kind == "inline_formula" and s.located for s in line.spans):
            row = block_rows[_line_row(line, chars, block_centers)]
            line = _split_native_if_formulas(line, chars, block_centers, block_rows)
            line = _recover_right_blackboard_codomain(line, row)
            line = _restore_native_mapping_arrow(line, chars)
            line = _recover_left_grazed_word(line, chars)
            line = _expand_math_token_bounds(line, row)
            line = _trim_trailing_prose_punct(line, row)
            line = _recover_left_underscore_identifier(line, row)
            line = _trim_trailing_citation_brackets(line, row)
            line = _restore_split_numeric_groups(line, row, next_line)
            line = _sanitize_native_formula_spans(line, chars, row)
        if not any(span.kind == "inline_formula" for span in line.spans) or any(
            span.kind == "text" and "$" in span.content for span in line.spans
        ):
            lines.append(finish(line))
            continue
        next_text = (
            next_line.spans[0].content if next_line and next_line.spans and next_line.spans[0].kind == "text" else ""
        )
        content = " ".join(
            f"${span.content.strip()}$" if span.kind == "inline_formula" else span.content
            for span in line.spans
            if span.kind == "text" or span.content.strip()
        )
        unchanged: dict[int, int] = {}
        cleaned = _content_parts(content, unchanged, trailing_after=next_text)
        if cleaned == _FORMULA.split(content):
            lines.append(finish(line))
            continue
        line_chars = chars_in(chars, line.bbox, tol=1.0)
        if chars and block_rows:
            seen_ids = {id(c) for c in line_chars}
            row = block_rows[_line_row(line, chars, block_centers)]
            extras = [
                c
                for c in row
                if id(c) not in seen_ids
                and line.bbox.x0 - 1.0 <= c.bbox.center[0] <= line.bbox.x1 + 1.0
                and c.bbox.y1 > line.bbox.y0
                and c.bbox.y0 < line.bbox.y1
            ]
            if extras:
                line_chars = sorted([*line_chars, *extras], key=lambda c: (c.line, c.bbox.x0))
        refined, total, found = refine_block(
            block.model_copy(update={"bbox": line.bbox, "content": content}),
            line_chars,
            block_centers=block_centers,
            block_rows=block_rows,
            trailing_after=next_text,
        )
        # 原框仍比无锚点的猜测可靠，扫描页则保留新分出的文字和公式。
        scripts = _script_payloads(cleaned[::2])
        restored = _script_payloads(s.content for row in refined.lines for s in row.spans if s.kind == "text")
        orig_rel = _relation_counts(s.content for s in line.spans if s.kind == "text")
        clean_rel = _relation_counts(cleaned[::2])
        restored_rel = _relation_counts(s.content for row in refined.lines for s in row.spans if s.kind == "text")
        relation_missed = any(
            clean_rel[op] > orig_rel[op] and restored_rel[op] < clean_rel[op] for op in _RELATION_CHARS
        )
        if line_chars and (total != found or scripts != restored or relation_missed):
            lines.append(finish(line))
            continue
        originals = [s for s in line.spans if s.kind == "inline_formula" and s.content.strip()]
        index = 0
        for new_line in refined.lines:
            for j, span in enumerate(new_line.spans):
                if span.kind == "inline_formula":
                    if index in unchanged:
                        new_line.spans[j] = originals[unchanged[index]]
                    index += 1
        lines.extend(finish(row) for row in refined.lines)
    return block.model_copy(update={"lines": lines})


_INTEGRAL_HEAD = re.compile(r"^\\(?:i{1,3}nt|oint)\b\s*(?:\\(?:no)?limits\b\s*)?")


def restore_detached_integral_limits(block: LayoutBlock, chars: Sequence[Char]) -> LayoutBlock:
    """把被误拆成小字行的积分域归回唯一相邻积分，使用实际字形框补全裁图。"""
    if len(block.lines) < 2 or not any(
        span.kind == "inline_formula" and _INTEGRAL_HEAD.match(span.content)
        for line in block.lines for span in line.spans
    ):  # fmt: skip
        return block
    rows = [row for row in visual_lines(chars) if any(c.c.strip() for c in row)]
    if not rows:
        return block
    centers = [statistics.median(c.bbox.center[1] for c in row) for row in rows]
    lines = block.lines.copy()
    consumed: set[int] = set()
    for i, fragment in enumerate(lines):
        if len(fragment.spans) != 1 or fragment.spans[0].kind != "text":
            continue
        literal = "".join(RICH_TAG.sub("", fragment.spans[0].content).split())
        if not literal or len(literal) > 8 or not literal.isalnum():
            continue
        row = rows[_line_row(fragment, chars, centers)]
        glyphs = [c for c in row if c.c.strip() and fragment.bbox.x0 - 1 <= c.bbox.center[0] <= fragment.bbox.x1 + 1]
        if not glyphs or len(glyphs) > 8 or not all(c.c.isalnum() for c in glyphs):
            continue
        native = "".join(c.c for c in glyphs)
        if not native.startswith(literal):
            continue
        bounds = _box(glyphs)
        limit_size, limit_base = main_metrics(glyphs)
        if limit_base is None:
            continue
        candidates = []
        for j in (i - 1, i + 1):
            if j < 0 or j >= len(lines):
                continue
            host = lines[j]
            host_row = rows[_line_row(host, chars, centers)]
            size, baseline = main_metrics(host_row)
            if baseline is None or limit_size > 0.85 * size or bounds.width > 2.5 * size:
                continue
            delta = limit_base - baseline
            if not 0.55 * size <= abs(delta) <= 1.55 * size:
                continue
            marker = "_" if delta > 0 else "^"
            for k, span in enumerate(host.spans):
                match = _INTEGRAL_HEAD.match(span.content) if span.kind == "inline_formula" and span.located else None
                if (
                    match
                    and not span.content[match.end() :].startswith(("_", "^"))
                    and span.bbox.x0 - 0.6 * size <= bounds.x0 <= span.bbox.x0 + 0.6 * size
                    and bounds.x1 <= span.bbox.x1
                ):
                    candidates.append((j, k, match.end(), marker))
        if len(candidates) != 1:
            continue
        j, k, split, marker = candidates[0]
        host = lines[j]
        spans = host.spans.copy()
        formula = spans[k]
        limit = _native_math_run_to_latex(glyphs)
        latex = f"{formula.content[:split].rstrip()}{marker}{{{limit}}} {formula.content[split:]}"
        spans[k] = formula.model_copy(update={"content": latex, "bbox": _union_box(formula.bbox, bounds)})
        lines[j] = host.model_copy(update={"spans": spans})
        consumed.add(i)
    return (
        block.model_copy(update={"lines": [line for i, line in enumerate(lines) if i not in consumed]})
        if consumed
        else block
    )


_SCRIPTS = re.compile(r"<(sup|sub)>([^<>]+)</\1>")


def _script_payloads(parts: Iterable[str]) -> list[tuple[str, str]]:
    return [(match[1], "".join(match[2].split())) for part in parts for match in _SCRIPTS.finditer(part)]


def _tagged_chars(
    content: str,
    chars: list[Char],
    owner: dict[int, int],
    rows: dict[int, int],
    *,
    trailing_after: str = "",
) -> dict[int, str]:
    """用清洗后的正文锚定上下标字形，再将标签写回重建的文字片段。"""
    plain = ""
    scripts: list[tuple[int, int, str]] = []
    for part in _content_parts(content, trailing_after=trailing_after)[::2]:
        text = re.sub(r"</?[bi]>", "", part)
        start = 0
        for match in _SCRIPTS.finditer(text):
            plain += "".join(text[start : match.start()].split())
            payload = "".join(match[2].split())
            scripts.append((len(plain), len(plain) + len(payload), match[1]))
            plain += payload
            start = match.end()
        plain += "".join(text[start:].split())
    if not scripts:
        return {}
    indices = [i for i, c in enumerate(chars) if i not in owner and not c.c.isspace()]
    actual = "".join(chars[k].c for k in indices)
    mapping = {
        a + i: indices[b + i]
        for a, b, count in difflib.SequenceMatcher(None, plain, actual, autojunk=False).get_matching_blocks()
        for i in range(count)
    }
    tagged: dict[int, str] = {}
    for lo, hi, tag in scripts:
        mapped = [mapping.get(i) for i in range(lo, hi)]
        if not mapped or any(i is None for i in mapped):
            continue
        glyphs = [k for k in mapped if k is not None]
        first, last = glyphs[0], glyphs[-1]
        if rows[id(chars[first])] != rows[id(chars[last])] or any(k in owner for k in range(first, last)):
            continue
        tagged[first] = f"<{tag}>" + chars[first].c
        tagged[last] = tagged.get(last, chars[last].c) + f"</{tag}>"
    return tagged


def refine_block(
    block: LayoutBlock,
    chars: Sequence[Char],
    *,
    block_centers: Sequence[float] | None = None,
    block_rows: Sequence[Sequence[Char]] | None = None,
    trailing_after: str = "",
) -> tuple[LayoutBlock, int, int]:
    """块级结果 → 带行与片段的块。返回（新块, 公式总数, 找到位置的公式数）。"""
    content = block.content or ""
    visible = [c for c in chars if not c.c.isspace()]
    if not visible:  # 扫描页等没有可用于定位的字符，仍按顺序保留公式与正文。
        parts = _content_parts(content, trailing_after=trailing_after)
        spans = [
            LayoutSpan(
                kind="inline_formula" if i % 2 else "text",
                content=part.strip() if i % 2 else part,
                bbox=block.bbox,
                located=False,
            )
            for i, part in enumerate(parts)
            if part.strip()
        ]
        return (
            block.model_copy(update={"lines": [LayoutLine(bbox=block.bbox, spans=spans)]}),
            sum(span.kind == "inline_formula" for span in spans),
            0,
        )

    rows = visual_lines(chars)
    centers = [statistics.median(c.bbox.center[1] for c in row) for row in rows]
    ordered = [c for row in rows for c in row]
    row_of = {id(c): n for n, row in enumerate(rows) for c in row}
    located = locate_formulas(content, ordered, [row_of[id(c)] for c in ordered], trailing_after=trailing_after)
    owner = {k: n for n, f in enumerate(located) for k in f.chars}  # PDF 字符下标 → 公式编号
    tagged = (
        _tagged_chars(content, ordered, owner, row_of, trailing_after=trailing_after)
        if _SCRIPTS.search(content) or ";" in content
        else {}
    )
    use_block_centers = block_centers is not None and len(block_centers) >= 2

    lines: list[LayoutLine] = []
    emitted: set[int] = set()
    for line_no in range(len(rows)):
        idx = [k for k, c in enumerate(ordered) if row_of[id(c)] == line_no]
        spans: list[LayoutSpan] = []
        run: list[Char] = []
        for k in idx:
            n = owner.get(k)
            if n is None:
                run.append(ordered[k].model_copy(update={"c": tagged[k]}) if k in tagged else ordered[k])
                continue
            _flush_text(run, spans)
            if n not in emitted:  # 跨行的公式只在第一行出一个片段，框取它在这一行的部分
                # 片段只放在首行，但裁剪框必须覆盖公式在后续视觉行中的字符，
                # 否则分式、矩阵等上下延伸公式会在导出时被截掉。
                part = [ordered[j] for j in located[n].chars]
                last_row = row_of[id(part[-1])]
                if use_block_centers and block_centers is not None:
                    first_idx = _nearest_center(block_centers, centers[line_no])
                    last_idx = _nearest_center(block_centers, centers[last_row])
                    bbox = _formula_box(
                        part, block_centers, min(first_idx, last_idx), max(first_idx, last_idx), block_rows
                    )
                else:
                    bbox = _formula_box(part, centers, line_no, last_row, rows)
                spans.append(LayoutSpan(kind="inline_formula", content=located[n].latex, bbox=bbox))
                emitted.add(n)
        _flush_text(run, spans)
        line_chars = [ordered[k] for k in idx if not ordered[k].c.isspace()]
        if spans and line_chars:
            lines.append(LayoutLine(bbox=_box(line_chars), spans=spans))
    found = sum(1 for f in located if f.chars)
    return block.model_copy(update={"lines": lines}), len(located), found
