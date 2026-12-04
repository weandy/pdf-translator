"""译文排版规则（W3C《中文排版需求》clreq），网页阅读器与导出 PDF 共用（前端 shared/text/typeset.ts 与此一致）。

- §6.3.3 汉字与西文、数字之间留四分之一个汉字宽的间距；标点、括号旁不加。
  网页插入空格（西文空格约 0.25 字宽），导出 PDF 由排版器作为间距处理（rendering/typesetter.py）。
- §6.2.1.1 段首缩进两个汉字：只用于正文段落；列表项不缩进。
- §6.2 正文两端对齐，末行左对齐。
"""

import html
import re

from pdftr.domain.ir import Block, BlockType, Segment

_LIST_ITEM = re.compile(r"^\s*(?:[•·▪◦‣\-–—*]|\(?\d+\)|\d+[.)、]|\[\d+\]|[a-z][.)]\s)")

# 阈值与前端相同，空白集合和长度均按 Unicode 码点计算。
_SCRIPT = re.compile(r"<(sup|sub)>([^<]{13,})</\1>")
_SCRIPT_SPACE = re.compile(r"[ \t\r\n\f\v\u00a0\u3000]")
_CJK_SENTENCE = re.compile(r"^[\u3400-\u9fff]{20,}[。！？]$")

# 行距：放得下时优先宽松（英译中一般会省出空间），依次收紧，最后才缩小字号
LINE_HEIGHTS = (1.5, 1.4, 1.3, 1.2)


_HAN = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U000323af]")
_WESTERN = r"(?:[A-Za-z0-9]|<m\d+/>)"
_FORMAT_TAGS = r"(?:</?(?:b|i|sup|sub)>)*"
_MIXED_SPACE = re.compile(
    rf"({_HAN.pattern}{_FORMAT_TAGS})[ \t\u00a0](?={_FORMAT_TAGS}{_WESTERN})"
    rf"|({_WESTERN}{_FORMAT_TAGS})[ \t\u00a0](?={_FORMAT_TAGS}{_HAN.pattern})"
)
_LEADING_LABEL = re.compile(
    rf"^([ \t\u00a0]*{_FORMAT_TAGS}"
    rf"(?:(?:图|表|公式|算法|定理|引理|命题|推论|定义|注){_FORMAT_TAGS}[ \t\u00a0]*{_FORMAT_TAGS}[A-Z]?\.?\d+(?:\.\d+)*"
    rf"|[1-9]\d?(?:\.\d+)*"
    rf"|[A-Z](?:\.\d+)+"
    rf"|[A-Z](?={_FORMAT_TAGS}[ \t\u00a0]+{_FORMAT_TAGS}附录))"
    rf"{_FORMAT_TAGS})([ \t\u00a0])(?={_FORMAT_TAGS}{_HAN.pattern})"
)


def _strip_mixed_space(text: str) -> str:
    return _MIXED_SPACE.sub(lambda match: match.group(1) or match.group(2), text)


def normalize_cjk_spacing(text: str) -> str:
    """移除汉字与西文、数字、公式间的单个横向空格，保留富文本标签与行首章节/图表编号分隔空格。"""
    if not text:
        return text
    out: list[str] = []
    for line in text.splitlines(keepends=True):
        if m := _LEADING_LABEL.match(line):
            out.append(f"{_strip_mixed_space(m.group(1))}{m.group(2)}{_strip_mixed_space(line[m.end() :])}")
        else:
            out.append(_strip_mixed_space(line))
    return "".join(out)


def drop_fake_scripts(text: str) -> str:
    """去掉明显覆盖整行或句子的上下标，保留技术标识符。"""

    def strip_fake(match: re.Match[str]) -> str:
        content = match.group(2)
        return content if _SCRIPT_SPACE.search(content) or _CJK_SENTENCE.fullmatch(content) else match.group(0)

    return _SCRIPT.sub(strip_fake, text)


_GREEK_NAMES = (
    "alpha", "beta", "gamma", "delta", "epsilon", "zeta", "eta", "theta", "iota", "kappa", "lambda", "mu",
    "nu", "xi", "omicron", "pi", "rho", "sigma", "tau", "upsilon", "phi", "chi", "psi", "omega",
)  # fmt: skip
_MATH_SYMBOLS = {
    **dict(zip(_GREEK_NAMES, "αβγδεζηθικλμνξοπρστυφχψω", strict=True)),
    **dict(zip((name.capitalize() for name in _GREEK_NAMES), "ΑΒΓΔΕΖΗΘΙΚΛΜΝΞΟΠΡΣΤΥΦΧΨΩ", strict=True)),
    "varepsilon": "ϵ", "vartheta": "ϑ", "varpi": "ϖ", "varrho": "ϱ", "varsigma": "ς", "varphi": "ϕ",
    "times": "×", "cdot": "·", "pm": "±", "mp": "∓", "div": "÷",
    "le": "≤", "leq": "≤", "ge": "≥", "geq": "≥", "ne": "≠", "neq": "≠",
    "approx": "≈", "equiv": "≡", "infty": "∞", "partial": "∂", "nabla": "∇", "sim": "~", "circ": "°",
    "sum": "∑", "prod": "∏", "int": "∫", "in": "∈", "notin": "∉", "cup": "∪", "cap": "∩",
    "rightarrow": "→", "to": "→", "leftarrow": "←", "mapsto": "↦", "ldots": "…", "cdots": "⋯",
    "ell": "ℓ", "prime": "′", "langle": "⟨", "rangle": "⟩", "vert": "|", "mid": "|", "Vert": "‖",
}  # fmt: skip
_MATH_WRAPPERS = frozenset({
    "mathrm", "mathbf", "mathit", "mathsf", "mathbb", "mathcal", "mathfrak", "mathnormal", "mathtt", "boldsymbol", "bm",
    "text", "textbf", "textit", "textrm", "textsf", "textnormal", "operatorname",
    "left", "right", "big", "Big", "bigl", "bigr", "Bigl", "Bigr", "bigg", "Bigg", "biggl", "biggr", "Biggl", "Biggr",
    "displaystyle", "textstyle", "scriptstyle", "scriptscriptstyle", "limits", "nolimits",
})  # fmt: skip
_MATH_TOKENS = re.compile(r"\\(?:[A-Za-z]+|[\s\S])|[\s\S]")
_MATH_GROUP_OP = re.compile(r"[\s+\-−=*/×÷<>≤≥≈]")
_MATH_SCRIPTS = re.compile(r"<(?:sub|sup)>.*?</(?:sub|sup)>")


def latex_to_rich_text(latex: str) -> str:
    """将没有原文坐标的简单公式降级为可读的 Unicode 和富文本上下标。"""
    tokens = _MATH_TOKENS.findall(latex)
    pos = 0

    def argument(depth: int) -> str:
        nonlocal pos
        while pos < len(tokens) and tokens[pos].isspace():
            pos += 1
        return atom(depth) if pos < len(tokens) and tokens[pos] != "}" else ""

    def factor(rich: str) -> str:
        plain = html.unescape(_MATH_SCRIPTS.sub("", rich)).strip()
        return f"({rich})" if _MATH_GROUP_OP.search(plain) else rich

    def atom(depth: int) -> str:
        nonlocal pos
        token = tokens[pos]
        pos += 1
        if depth > 32:
            pos = len(tokens)
            return "…"
        if token == "{":
            parts = []
            while pos < len(tokens) and tokens[pos] != "}":
                parts.append(atom(depth + 1))
            if pos < len(tokens):
                pos += 1
            return "".join(parts)
        if token in "$}":
            return ""
        if token in "_^":
            tag = "sub" if token == "_" else "sup"
            body = argument(depth + 1)
            return f"<{tag}>{body}</{tag}>" if body else ""
        if not token.startswith("\\"):
            return html.escape(token)
        command = token[1:]
        if command in {"frac", "dfrac", "tfrac"}:
            num, den = argument(depth + 1), argument(depth + 1)
            return f"{factor(num)}/{factor(den)}" if num and den else num or den
        if command == "sqrt":
            return "√" + factor(argument(depth + 1))
        if command in {"begin", "end"}:
            argument(depth + 1)
            return ""
        if command in _MATH_WRAPPERS or command in {"(", ")", "[", "]", "!"}:
            if command in {"left", "right"} and pos < len(tokens) and tokens[pos] == ".":
                pos += 1
            return ""
        if command in {",", ";", ":", " ", "\\", "quad", "qquad"}:
            return " "
        return html.escape(_MATH_SYMBOLS.get(command) or command)

    parts = []
    while pos < len(tokens):
        parts.append(atom(0))
    return "".join(parts).strip()


def wants_indent(block: Block, segment: Segment, first: bool) -> bool:
    """段首缩进两字：普通正文的第一块；列表项、标题和图注不缩进。"""
    if block.list_item or block.type is not BlockType.TEXT or not first:
        return False
    source = segment.source.lstrip()
    return not _LIST_ITEM.match(source)
