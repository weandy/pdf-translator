"""译文排版规则（W3C《中文排版需求》clreq），网页阅读器与导出 PDF 共用（前端 shared/text/typeset.ts 与此一致）。

- §6.3.3 汉字与西文、数字之间留四分之一个汉字宽的间距；标点、括号旁不加。
  网页插入空格（西文空格约 0.25 字宽），导出 PDF 由排版器作为间距处理（rendering/typesetter.py）。
- §6.2.1.1 段首缩进两个汉字：只用于正文段落；列表项不缩进。
- §6.2 正文两端对齐，末行左对齐。
"""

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


def _merge_math_spans(spans: list[tuple[str, str]]) -> list[tuple[str, str]]:
    merged: list[tuple[str, str]] = []
    for text, script in spans:
        if not text:
            continue
        if merged and merged[-1][1] == script:
            merged[-1] = (merged[-1][0] + text, script)
        else:
            merged.append((text, script))
    while merged:
        text, script = merged[0]
        stripped = text.lstrip()
        if stripped:
            merged[0] = (stripped, script)
            break
        merged.pop(0)
    while merged:
        text, script = merged[-1]
        stripped = text.rstrip()
        if stripped:
            merged[-1] = (stripped, script)
            break
        merged.pop()
    return merged


def latex_to_math_spans(latex: str) -> list[tuple[str, str]]:
    """将没有原文坐标的简单公式拆成结构化 `(文字, 上下标角色)` 片段，避免字面 `<sup/sub>` 被误解析为标签。"""
    environments = {
        "matrix": ("", ""), "pmatrix": ("(", ")"), "bmatrix": ("[", "]"), "Bmatrix": ("{", "}"),
        "vmatrix": ("|", "|"), "Vmatrix": ("‖", "‖"), "smallmatrix": ("", ""),
        "cases": ("{ ", ""), "aligned": ("", ""), "alignedat": ("", ""), "array": ("", ""),
        "gathered": ("", ""), "split": ("", ""),
        "equation": ("", ""), "equation*": ("", ""), "align": ("", ""), "align*": ("", ""),
    }  # fmt: skip
    entities = {"&amp;": r"\&", "&gt;": ">", "&lt;": "<"}
    latex = re.sub(r"&(?:amp|gt|lt);", lambda m: entities[m[0]], latex)
    if any(name not in environments for name in re.findall(r"\\begin\s*\{([^{}]+)\}", latex)):
        text = latex.strip()
        return [(text, "")] if text else []
    tokens = _MATH_TOKENS.findall(latex)
    active: list[str] = []
    pos = 0

    def raw_argument(opening: str = "{") -> str:
        nonlocal pos
        start = pos
        while pos < len(tokens) and tokens[pos].isspace():
            pos += 1
        if pos == len(tokens) or tokens[pos] != opening:
            pos = start
            return ""
        pairs = {"{": "}", "[": "]"}
        closing: list[str] = []
        while pos < len(tokens):
            token = tokens[pos]
            pos += 1
            if closing and token == closing[-1]:
                closing.pop()
            elif token == "{" or (opening == "[" and token == "[" and "}" not in closing):
                closing.append(pairs[token])
            if not closing:
                break
        return "".join(tokens[start:pos])

    def argument(depth: int) -> list[tuple[str, str]]:
        nonlocal pos
        while pos < len(tokens) and tokens[pos].isspace():
            pos += 1
        return atom(depth) if pos < len(tokens) and tokens[pos] != "}" else []

    def factor(spans: list[tuple[str, str]]) -> list[tuple[str, str]]:
        plain = "".join(text for text, script in spans if not script).strip()
        return [("(", ""), *spans, (")", "")] if _MATH_GROUP_OP.search(plain) else spans

    def atom(depth: int) -> list[tuple[str, str]]:
        nonlocal pos
        token = tokens[pos]
        pos += 1
        if depth > 32:
            pos = len(tokens)
            return [("…", "")]
        if token == "{":
            parts: list[tuple[str, str]] = []
            while pos < len(tokens) and tokens[pos] != "}":
                parts.extend(atom(depth + 1))
            if pos < len(tokens):
                pos += 1
            return parts
        if token in "$}":
            return []
        if token in "_^":
            tag = "sub" if token == "_" else "sup"
            body = argument(depth + 1)
            return [(text, script or tag) for text, script in body if text]
        if not token.startswith("\\"):
            return [("  " if token == "&" and active else token, "")]
        command = token[1:]
        if command in {"frac", "dfrac", "tfrac"}:
            num, den = argument(depth + 1), argument(depth + 1)
            return [*factor(num), ("/", ""), *factor(den)] if num and den else num or den
        if command == "sqrt":
            return [("√", ""), *factor(argument(depth + 1))]
        if command in {"begin", "end"}:
            raw = raw_argument()
            name = raw.strip().removeprefix("{").removesuffix("}")
            if name not in environments:
                return [(token + raw, "")]
            left, right = environments[name]
            if command == "begin":
                active.append(name)
                if name in {"array", "alignedat"}:
                    raw_argument("[")
                    raw_argument()
                return [(left, "")] if left else []
            if active and active[-1] == name:
                active.pop()
            return [(right, "")] if right else []
        if command in _MATH_WRAPPERS or command in {"(", ")", "[", "]", "!"}:
            if command in {"left", "right"} and pos < len(tokens) and tokens[pos] == ".":
                pos += 1
            return []
        if command == "\\":
            if active:
                raw_argument("[")
                return [("; ", "")]
            return [(" ", "")]
        if command in {",", ";", ":", " ", "quad", "qquad"}:
            return [(" ", "")]
        if command in {"&", "%", "#", "_", "{", "}", "$", "|", ">", "<"}:
            return [(command, "")]
        if symbol := _MATH_SYMBOLS.get(command):
            return [(symbol, "")]
        # 未支持的命令保留反斜杠及其参数，避免破坏可读的 LaTeX。
        args = []
        while raw := raw_argument() or raw_argument("["):
            args.append(raw)
        return [(token + "".join(args), "")]

    parts: list[tuple[str, str]] = []
    while pos < len(tokens):
        parts.extend(atom(0))
    return _merge_math_spans(parts)


def latex_to_rich_text(latex: str) -> str:
    """将没有原文坐标的简单公式降级为可读的 Unicode 和富文本上下标。"""
    return "".join(f"<{script}>{text}</{script}>" if script else text for text, script in latex_to_math_spans(latex))


def wants_indent(block: Block, segment: Segment, first: bool) -> bool:
    """段首缩进两字：普通正文的第一块；列表项、标题和图注不缩进。"""
    if block.list_item or block.type is not BlockType.TEXT or not first:
        return False
    source = segment.source.lstrip()
    return not _LIST_ITEM.match(source)
