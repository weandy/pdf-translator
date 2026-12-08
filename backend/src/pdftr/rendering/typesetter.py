"""导出 PDF 的中文排版器：按 W3C《中文排版需求》（clreq）断行、对齐，直接写字形，不经过 HTML 排版。

为什么不用 MuPDF 的 HTML 排版（Story）：它两端对齐时只拉宽空格，中英混排的行里空格很少，
剩余空间全压在一两个空格上（如“LLM　　能够”）；汉字之间的空隙它不分配。这里自己断行：
- 两端对齐（§6.2）：剩余空间均分到所有可伸缩处（汉字之间、空格、中西文间距），段落末行不拉伸；
- 中西文间距（§6.3.3）：四分之一个汉字宽，作为排版间距处理，不插入空格字符（复制出来的文字不多空格）；
- 行首行尾禁则（§6.1.1）：点号、结束括号引号不出现在行首（悬挂在上一行行尾），开始括号引号不出现在行尾；
- 段首缩进两字（§6.2.1.1）、行距由调用方给定；上下标缩小并升降，行内公式以图片排入。
"""

import re
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from itertools import pairwise
from pathlib import Path

import pymupdf

from pdftr.rendering import fonts
from pdftr.rendering.flow_text import WHITESPACE
from pdftr.rendering.typeset import latex_to_math_spans

_HAN = re.compile("[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
_CJK = fonts.CJK_RUN  # 汉字与全角标点、中文引号等：逐字断行，用中文字体
# 不能出现在行首的符号（悬挂到上一行行尾）；不能出现在行尾的符号（移到下一行行首）
_NO_START = set("，。、；：？！）》」』】〕〉”’…—,.;:?!)]}%")
_NO_END = set("（《「『【〔〈“‘([{")
_IMAGE_TRAILING_PUNCT = frozenset("，。；：、！？")
_TOKEN = re.compile(r"<(/?)(sup|sub|b|i)>|<(m[0-9]+)/>")
_SCRIPT_SCALE = 0.7  # 上下标字号
_WORD_BREAK = re.compile(r"(?<=[A-Za-z0-9][/_\-–])(?=[A-Za-z0-9])")
_SHORT_PARENS = re.compile(r"[A-Za-z0-9_]{0,10}\((?:[^()]|\([^()]*\))*\)[,.;:!?%]*")
MAX_JUSTIFY_EXTRA = 0.25  # 超过四分之一个字号的额外字距会造成明显断层


@dataclass
class FontSet:
    """排版用到的字体：按角色取中文、西文字体；缺字时退到 MuPDF 内置的中文字体。"""

    song: pymupdf.Font
    hei: pymupdf.Font
    times: pymupdf.Font
    times_bold: pymupdf.Font
    song_bold: pymupdf.Font
    hei_bold: pymupdf.Font
    fallback: pymupdf.Font = field(default_factory=lambda: pymupdf.Font("cjk"))
    # 西文斜体；中文没有独立斜体字形，沿用对应的宋体/黑体字形。
    times_italic: pymupdf.Font | None = None
    times_bold_italic: pymupdf.Font | None = None

    @classmethod
    def load(cls, font_dir: Path | None) -> "FontSet":
        if font_dir is not None and fonts.available(font_dir):
            f = fonts.FILES
            loaded = {key: pymupdf.Font(fontfile=str(font_dir / filename)) for key, filename in f.items()}
            return cls(
                loaded["song"],
                loaded["hei"],
                loaded["times"],
                loaded["times-bold"],
                loaded["song-bold"],
                loaded["hei-bold"],
                times_italic=loaded["times-italic"],
                times_bold_italic=loaded["times-bold-italic"],
            )
        cjk = pymupdf.Font("cjk")  # 没有字体文件时（开发环境）用内置字体，排版规则不变
        return cls(cjk, cjk, pymupdf.Font("tiro"), pymupdf.Font("tibo"), cjk, cjk, cjk)


@dataclass
class Style:
    """一段文字的样式：role 为 heading/caption/body/label，no 表示图表编号，script 为上下标。"""

    role: str
    bold: bool = False
    italic: bool = False
    no: bool = False
    script: str = ""  # "sup" / "sub" / ""


@dataclass
class Run:
    """同一字体、同一字号的一段字形。"""

    text: str
    font: pymupdf.Font
    size: float
    rise: float  # 基线上移量（上标为正）
    width: float


@dataclass
class Token:
    """断行的最小单位：一个汉字或全角标点、一个西文词、一个空格、一张公式图。"""

    kind: str  # "cjk" / "word" / "space" / "image"
    runs: list[Run] = field(default_factory=list)
    width: float = 0.0
    height: float = 0.0  # 图片高度
    image: str = ""  # 公式占位符
    char: str = ""  # 汉字或全角标点；空格中保留换行标记供括号分组判断。
    attach: bool = False  # 紧接上一个 token（同一个词在 / 或连字符后拆开的部分）：不加间距、不拉伸，但可在此断行
    track_links: bool = True  # 公式占位符在匹配链接时视为空。
    joined_prev: bool = False  # 跨样式且无空白，仍是同一串西文。


def _token_text(tok: Token) -> str:
    return "".join(run.text for run in tok.runs) or tok.char


def _is_no_start(tok: Token) -> bool:
    if tok.kind == "word":
        text = _token_text(tok)
        return bool(text) and all(ch in _NO_START for ch in text)
    return tok.kind == "cjk" and tok.char in _NO_START


def _is_no_end(tok: Token) -> bool:
    if tok.kind == "word":
        text = _token_text(tok)
        return bool(text) and all(ch in _NO_END for ch in text)
    return tok.kind == "cjk" and tok.char in _NO_END


def _group_short_parens(tokens: list[Token], width: float, size: float) -> list[list[Token]]:
    groups: list[list[Token]] = []
    start = 0
    while start < len(tokens):
        first = tokens[start]
        end = start + 1
        # 换样式或下划线断词点会把函数名前缀与开括号分到不同词中。
        prefix = _token_text(first) if first.kind == "word" else ""
        if prefix and (
            "(" in prefix
            or (end < len(tokens) and (tokens[end].joined_prev or (prefix.endswith("_") and tokens[end].attach)))
        ):
            plain = ""
            advance = 0.0
            for i in range(start, len(tokens)):
                tok = tokens[i]
                if tok.kind not in ("word", "space") or not tok.track_links or tok.char == "\n":
                    break
                if i > start and tok.kind == tokens[i - 1].kind == "word" and not (tok.joined_prev or tok.attach):
                    break
                plain += _token_text(tok)
                advance += tok.width  # 组内只有西文和原有空格，没有中西文附加间距。
                if len(plain) > 16 or advance > 0.75 * width:
                    break
                if _SHORT_PARENS.fullmatch(plain):
                    end = i + 1
                    break
        groups.append(tokens[start:end])
        start = end
    return groups


@dataclass
class Placed:
    """画在页面上的一段文字：起点（基线）与字体，用来算其中某几个字的位置。"""

    text: str
    x: float
    baseline: float
    font: pymupdf.Font
    size: float

    line: int = 0
    track_links: bool = True

    def span(self, start: int, end: int) -> pymupdf.Rect:
        """第 start 到 end 个字（不含 end）占的矩形。"""
        x0 = self.x + self.font.text_length(self.text[:start], fontsize=self.size)  # pyright: ignore[reportArgumentType]
        x1 = self.x + self.font.text_length(self.text[:end], fontsize=self.size)  # pyright: ignore[reportArgumentType]
        return pymupdf.Rect(x0, self.baseline - self.size * 0.9, x1, self.baseline + self.size * 0.25)


@dataclass(frozen=True, slots=True)
class PlacedImage:
    key: str
    box: pymupdf.Rect


@dataclass
class Line:
    tokens: list[Token]
    glue: list[float]  # 每个 token 之前的固定间距（中西文间距），与 tokens 等长
    last: bool = False  # 段落末行：不拉伸


ImageSize = Callable[[str], tuple[float, float] | None]


class Typesetter:
    def __init__(self, font_set: FontSet) -> None:
        self.f = font_set

    # ---- 字体选择 ----
    def _font_for(self, ch: str, style: Style) -> pymupdf.Font:
        cjk = bool(_CJK.fullmatch(ch))
        emphasized = style.role == "heading" or style.no or style.bold
        italic = bool(style.italic and not cjk)
        times_italic = self.f.times_italic or self.f.times
        times_bold_italic = self.f.times_bold_italic or self.f.times_bold
        if style.role == "label":
            first = self.f.hei_bold if style.bold else self.f.hei
        elif cjk:
            first = (self.f.hei_bold if style.role == "heading" or style.no
                     else self.f.song_bold if style.bold else self.f.song)  # fmt: skip
        else:
            first = (
                times_bold_italic
                if emphasized and italic
                else times_italic
                if italic
                else self.f.times_bold
                if emphasized
                else self.f.times
            )
        # 缺字时优先在同一字重的字体族中寻找，避免粗体字符悄悄退回普通字形。
        # 最后的内置 fallback 可能没有对应字重，但至少能保证字符可见。
        if italic and emphasized:
            alternatives = (times_bold_italic, self.f.song_bold, self.f.hei_bold, self.f.times_bold)
        elif italic:
            alternatives = (times_italic, self.f.song, self.f.hei, self.f.times)
        elif emphasized:
            alternatives = (self.f.song_bold, self.f.hei_bold, self.f.times_bold)
        elif style.role == "label":
            alternatives = (self.f.song, self.f.times, self.f.hei)
        else:
            alternatives = (self.f.song, self.f.hei, self.f.times)
        for font in (first, *alternatives, self.f.fallback):
            if font.has_glyph(ord(ch)):
                return font
        return self.f.fallback

    def _runs(self, text: str, style: Style, size: float) -> list[Run]:
        if style.script:
            size, rise = size * _SCRIPT_SCALE, (0.35 if style.script == "sup" else -0.15) * size
        else:
            rise = 0.0
        runs: list[Run] = []
        for ch in text:
            font = self._font_for(ch, style)
            if runs and runs[-1].font is font:
                runs[-1].text += ch
            else:
                runs.append(Run(ch, font, size, rise, 0.0))
        for r in runs:
            r.width = r.font.text_length(r.text, fontsize=r.size)  # pyright: ignore[reportArgumentType]  字号可为小数
        return runs

    # ---- 切分 ----
    def tokenize(
        self,
        text: str,
        role: str,
        size: float,
        image_size: ImageSize,
        caption_no: str = "",
        *,
        formulas: Mapping[str, str] | None = None,
        located_formulas: Collection[str] = (),
    ) -> list[Token]:
        """把译文（含 <sup>/<sub>/<b>/<i> 与 <mN/> 占位符）切成 token。caption_no 为开头的图表编号（黑体）。"""
        tokens: list[Token] = []
        stack: list[str] = []
        pos = 0
        depth = 0
        after_tag = False
        remaining = len(caption_no)

        def append_leaf(leaf: str) -> None:
            nonlocal remaining, depth
            style = self._style(role, stack)
            n = min(len(leaf), remaining)
            if n:
                depth = self._append_text_tokens(
                    tokens, leaf[:n], replace(style, no=True), size, depth=depth, after_tag=after_tag
                )
                remaining -= n
            depth = self._append_text_tokens(tokens, leaf[n:], style, size, depth=depth, after_tag=after_tag or n > 0)

        for m in _TOKEN.finditer(text):
            append_leaf(text[pos : m.start()])
            pos = m.end()
            after_tag = not m.group(3)
            if key := m.group(3):
                wh = image_size(key)
                if wh:
                    tokens.append(Token("image", width=wh[0], height=wh[1], image=key))
                elif formulas is not None and key in formulas and key not in located_formulas:
                    runs = self._math_runs(latex_to_math_spans(formulas[key]), self._style(role, stack), size)
                    if runs:
                        tokens.append(Token("word", runs, sum(r.width for r in runs), track_links=False))
                else:
                    fallback = f"${formulas[key]}$" if formulas is not None and key in formulas else m.group(0)
                    self._append_text_tokens(tokens, fallback, self._style(role, stack), size, track_links=False)
            elif m.group(1):
                if m.group(2) in stack:
                    stack.remove(m.group(2))
            else:
                stack.append(m.group(2))
        append_leaf(text[pos:])
        return tokens

    def _math_runs(self, spans: Sequence[tuple[str, str]], style: Style, size: float) -> list[Run]:
        runs: list[Run] = []
        for text, script in spans:
            runs.extend(self._runs(text, replace(style, script=script or style.script), size))
        return runs

    @staticmethod
    def _style(role: str, stack: list[str]) -> Style:
        script = next((t for t in reversed(stack) if t in ("sup", "sub")), "")
        return Style(role, bold="b" in stack, italic="i" in stack, script=script)

    def _append_text_tokens(
        self,
        out: list[Token],
        text: str,
        style: Style,
        size: float,
        *,
        depth: int = 0,
        after_tag: bool = False,
        track_links: bool = True,
    ) -> int:
        start = len(out)
        attached = False
        word = ""

        def flush() -> None:
            nonlocal word, attached
            # 长词（如 Python/OR-Tools）允许在 / 与连字符后断行，否则整行放不下时上一行字距会被拉得很开
            for i, piece in enumerate(p for p in _WORD_BREAK.split(word) if p):
                runs = self._runs(piece, style, size)
                joined = (
                    after_tag
                    and len(out) == start
                    and start > 0
                    and out[-1].kind == "word"
                    and out[-1].track_links == track_links
                )
                out.append(
                    Token(
                        "word",
                        runs,
                        sum(r.width for r in runs),
                        attach=i > 0 or attached or joined,
                        track_links=track_links,
                        joined_prev=joined,
                    )
                )
            word = ""
            attached = False

        for ch in text:
            if WHITESPACE.fullmatch(ch):
                flush()
                if out and out[-1].kind != "space":
                    runs = self._runs(" ", style, size)
                    out.append(Token("space", runs, sum(r.width for r in runs), track_links=track_links))
                if out and ch in "\r\n\u2028\u2029":
                    out[-1].char = "\n"
            elif _CJK.fullmatch(ch):
                flush()
                runs = self._runs(ch, style, size)
                out.append(Token("cjk", runs, sum(r.width for r in runs), char=ch, track_links=track_links))
            else:
                word += ch
                if ch == "(":
                    depth += 1
                elif ch == ")":
                    depth = max(depth - 1, 0)
                elif ch == "," and depth:
                    flush()
                    attached = True
        flush()
        return depth

    # ---- 断行 ----
    @staticmethod
    def _glue_before(prev: Token | None, tok: Token, size: float) -> float:
        """汉字与西文、数字、公式之间四分之一个汉字宽；公式图紧接中文标点时微补间距，已有空格时不加。"""
        if prev is None or prev.kind == "space" or tok.kind == "space" or tok.attach:
            return 0.0
        han = lambda t: t.kind == "cjk" and bool(_HAN.fullmatch(t.char))  # noqa: E731
        latin = lambda t: t.kind in ("word", "image")  # noqa: E731
        if (han(prev) and latin(tok)) or (latin(prev) and han(tok)):
            return size / 4
        if prev.kind == "image" and tok.kind == "cjk" and tok.char in _IMAGE_TRAILING_PUNCT:
            return 0.08 * size
        return 0.0

    def break_lines(self, tokens: list[Token], width: float, size: float, indent: float) -> list[Line]:
        lines: list[Line] = []
        cur: list[Token] = []
        glue: list[float] = []
        used = indent

        def append(tok: Token) -> None:
            nonlocal used
            if tok.kind != "space" or cur:
                g = self._glue_before(cur[-1] if cur else None, tok, size)
                cur.append(tok)
                glue.append(g)
                used += g + tok.width

        for group in _group_short_parens(tokens, width, size):
            first = group[0]
            g = self._glue_before(cur[-1] if cur else None, first, size)
            fits = used + g + sum(t.width for t in group) <= width + 0.01
            if cur and first.kind != "space" and not fits and not _is_no_start(first):
                cut = len(cur)
                while cut and (cur[cut - 1].kind == "space" or _is_no_end(cur[cut - 1])):
                    cut -= 1
                if cut:
                    lines.append(Line(cur[:cut], glue[:cut]))
                    carry = cur[cut:]
                    cur, glue, used = [], [], 0.0
                    for tok in carry:
                        append(tok)
            for tok in group:
                append(tok)
        while cur and cur[-1].kind == "space":
            cur.pop()
            glue.pop()
        if cur:
            lines.append(Line(cur, glue, last=True))
        elif lines:
            lines[-1].last = True
        return lines

    def _balance_heading(self, lines: list[Line], width: float, size: float, indent: float) -> None:
        if len(lines) < 2:
            return
        previous, last = lines[-2:]
        han = sum(bool(_HAN.fullmatch(token.char)) for token in last.tokens)
        if not 1 <= han <= 2 or any(
            token.kind == "image" or not token.track_links or (token.kind == "word" and token.width > 2 * size)
            for token in last.tokens
        ):
            return

        def bounds(tokens: list[Token]) -> tuple[str, str]:
            start, end = tokens[0], tokens[-1]
            return (
                start.runs[0].text[:1] if start.runs else start.char,
                end.runs[-1].text[-1:] if end.runs else end.char,
            )

        for count in (1, 2):
            if len(previous.tokens) - count < 3:
                continue
            moved = previous.tokens[-count:]
            if not all(token.kind == "cjk" and token.track_links for token in moved):
                continue
            if han + sum(bool(_HAN.fullmatch(token.char)) for token in moved) < 3:
                continue
            left, right = previous.tokens[:-count], moved + last.tokens
            left_start, left_end = bounds(left)
            right_start, right_end = bounds(right)
            if (
                left[-1].kind == "space"
                or left_start in _NO_START
                or right_start in _NO_START
                or left_end in _NO_END
                or right_end in _NO_END
            ):
                continue
            glue = [0.0, *(self._glue_before(a, b, size) for a, b in pairwise(right))]
            previous_glue = previous.glue[:-count]
            left_width = sum(t.width for t in left) + sum(previous_glue) + (indent if len(lines) == 2 else 0.0)
            right_width = sum(t.width for t in right) + sum(glue)
            if max(left_width, right_width) <= width + 0.01:
                lines[-2:] = [Line(left, previous_glue), Line(right, glue, last=True)]
                return

    def _line_metrics(self, lines: list[Line], size: float, line_height: float) -> tuple[list[float], float]:
        baselines: list[float] = []
        y = 0.0
        for line in lines:
            img = max((t.height for t in line.tokens if t.kind == "image"), default=0.0)
            pitch = max(size * line_height, img + size * (line_height - 1))
            ascent = size * 0.88 + (pitch - size * line_height) + (line_height - 1) * size / 2
            baselines.append(y + ascent)
            y += pitch
        return baselines, y

    @staticmethod
    def _is_orphan_cjk_line(line: Line, size: float) -> bool:
        han = sum(bool(_HAN.fullmatch(token.char)) for token in line.tokens)
        return 1 <= han <= 2 and not any(
            token.kind == "image" or not token.track_links or (token.kind == "word" and token.width > 2 * size)
            for token in line.tokens
        )

    def _balance_caption(
        self,
        lines: list[Line],
        tokens: list[Token],
        width: float,
        size: float,
        line_height: float,
        indent: float,
    ) -> list[Line]:
        """图注末行仅剩 1-2 个汉字孤字时，先尝试末两行挪字，再温和微调断行宽度，绝不增加行数或导致溢出。"""
        if len(lines) < 2 or not self._is_orphan_cjk_line(lines[-1], size):
            return lines
        self._balance_heading(lines, width, size, indent)
        if not self._is_orphan_cjk_line(lines[-1], size):
            return lines
        _, base_height = self._line_metrics(lines, size, line_height)
        for factor in (0.96, 0.93, 0.90):
            cand = self.break_lines(tokens, width * factor, size, indent)
            if len(cand) != len(lines) or self._is_orphan_cjk_line(cand[-1], size):
                continue
            _, cand_height = self._line_metrics(cand, size, line_height)
            if cand_height > base_height + 0.01:
                continue
            max_line_w = max(
                (
                    (indent if idx == 0 else 0.0) + sum(line.glue) + sum(t.width for t in line.tokens)
                    for idx, line in enumerate(cand)
                ),
                default=0.0,
            )
            if max_line_w <= width + 0.01:
                return cand
        return lines

    # ---- 排版与绘制 ----
    def layout(
        self,
        tokens: list[Token],
        width: float,
        size: float,
        line_height: float,
        indent: bool,
        *,
        balance_heading: bool = False,
        balance_caption: bool = False,
    ) -> tuple[list[Line], list[float], float]:
        """返回（行，各行基线位置，总高度）。行高取 line_height 倍字号与本行最高的公式图中较大者。"""
        lead_indent = 2 * size if indent else 0.0
        lines = self.break_lines(tokens, width, size, lead_indent)
        if balance_heading:
            self._balance_heading(lines, width, size, lead_indent)
        elif balance_caption:
            lines = self._balance_caption(lines, tokens, width, size, line_height, lead_indent)
        baselines, y = self._line_metrics(lines, size, line_height)
        return lines, baselines, y

    def draw(
        self,
        page: pymupdf.Page,
        writer: pymupdf.TextWriter,
        origin: tuple[float, float],
        width: float,
        lines: list[Line],
        baselines: list[float],
        size: float,
        align: str,
        indent: bool,
        image_bytes: Callable[[str], bytes | None],
        scale: float = 1.0,
        placed: list[Placed] | None = None,
        placed_images: dict[str, list[pymupdf.Rect]] | None = None,
    ) -> None:
        """把排好的行写到页面上。scale < 1 时整体缩小（放不下时缩小字号）。

        placed 不为 None 时，按书写顺序记下每段文字画在页面上的位置（给译文里的链接定位用）。
        placed_images 不为 None 时，记录每个公式占位符实际绘出的页面矩形（给公式内热点链接映射用）。
        """
        for item in self.position(origin, width, lines, baselines, size, align, indent, scale):
            if isinstance(item, PlacedImage):
                if data := image_bytes(item.key):
                    page.insert_image(item.box, stream=data)
                    if placed_images is not None:
                        placed_images.setdefault(item.key, []).append(item.box)
            else:
                writer.append((item.x, item.baseline), item.text, font=item.font, fontsize=item.size)  # pyright: ignore[reportArgumentType]
                if placed is not None and item.track_links:
                    placed.append(item)

    def position(
        self,
        origin: tuple[float, float],
        width: float,
        lines: Sequence[Line],
        baselines: Sequence[float],
        size: float,
        align: str,
        indent: bool,
        scale: float = 1.0,
    ) -> Iterator[Placed | PlacedImage]:
        """以最终位置和阅读顺序产出文字与公式图，由调用方按同一落位计算着色和热区。"""
        x0, y0 = origin
        for n, (line, base) in enumerate(zip(lines, baselines, strict=True)):
            lead = 2 * size if indent and n == 0 else 0.0
            natural = lead + sum(line.glue) + sum(t.width for t in line.tokens)
            extra, offset = 0.0, 0.0
            gaps = sum(1 for t in line.tokens[1:] if not t.attach)
            if align == "justify" and not line.last and gaps > 0:
                raw_extra = max(width - natural, 0.0) / gaps
                if raw_extra <= MAX_JUSTIFY_EXTRA * size:
                    extra = raw_extra
            elif align == "center":
                offset = max(width - natural, 0.0) / 2
            x = lead + offset
            for i, tok in enumerate(line.tokens):
                x += line.glue[i] + (extra if i > 0 and not tok.attach else 0.0)
                if tok.kind == "image":
                    top = base + size * 0.15 - tok.height
                    rect = pymupdf.Rect(x, top, x + tok.width, top + tok.height)
                    yield PlacedImage(tok.image, _scaled(rect, scale, x0, y0))
                else:
                    rx = x
                    for run in tok.runs:
                        yield Placed(
                            run.text,
                            x0 + rx * scale,
                            y0 + (base - run.rise) * scale,
                            run.font,
                            run.size * scale,
                            n,
                            tok.track_links,
                        )
                        rx += run.width
                x += tok.width


def _scaled(rect: pymupdf.Rect, scale: float, x0: float, y0: float) -> pymupdf.Rect:
    return pymupdf.Rect(x0 + rect.x0 * scale, y0 + rect.y0 * scale, x0 + rect.x1 * scale, y0 + rect.y1 * scale)


Color = tuple[float, float, float]
LINK_BLUE: Color = (27 / 255, 79 / 255, 138 / 255)
LinkRange = tuple[int, int, int]


def link_slices(
    drawn: Sequence[Placed | PlacedImage], ranges: Sequence[LinkRange], offset: int = 0
) -> Iterator[tuple[int, int, int, int]]:
    """按阅读顺序给出 (落位索引, 段内字形起点, 终点, 链接索引)。"""
    pos = offset
    active = 0
    for i, run in enumerate(drawn):
        if not isinstance(run, Placed) or not run.track_links:
            continue
        start: int | None = None
        for j, ch in enumerate(run.text):
            while active < len(ranges) and pos >= ranges[active][1]:
                if start is not None:
                    yield i, start, j, ranges[active][2]
                    start = None
                active += 1
            if active == len(ranges):
                return
            lo = ranges[active][0]
            space = WHITESPACE.fullmatch(ch) is not None
            if (pos > lo if space else pos >= lo) and start is None:
                start = j
            if not space:
                pos += 1
        if start is not None:
            yield i, start, len(run.text), ranges[active][2]


def link_rectangles(
    drawn: Sequence[Placed | PlacedImage], slices: Iterable[tuple[int, int, int, int]]
) -> dict[int, list[pymupdf.Rect]]:
    rectangles: dict[int, dict[int, pymupdf.Rect]] = {}
    for index, lo, hi, key in slices:
        item = drawn[index]
        assert isinstance(item, Placed)
        rect = item.span(lo, hi)
        lines = rectangles.setdefault(key, {})
        lines[item.line] = lines[item.line] | rect if item.line in lines else rect
    return {key: list(lines.values()) for key, lines in rectangles.items()}


class OrderedTextWriter:
    """只在换色、插图或页末提交同色的连续字形。"""

    def __init__(self, page: pymupdf.Page) -> None:
        self.page = page
        self.writer: pymupdf.TextWriter | None = None
        self.color: Color = (0, 0, 0)

    def flush(self) -> None:
        if self.writer is not None:
            self.writer.write_text(self.page, color=self.color)
            self.writer = None

    def image(self, box: pymupdf.Rect, data: bytes) -> None:
        self.flush()
        self.page.insert_image(box, stream=data)

    def _append(self, run: Placed, lo: int, hi: int, color: Color) -> None:
        if hi <= lo:
            return
        if self.writer is None or color != self.color:
            self.flush()
            self.writer = pymupdf.TextWriter(self.page.rect)
            self.color = color
        x = run.x if lo == 0 else run.span(lo, lo).x0
        self.writer.append((x, run.baseline), run.text[lo:hi], font=run.font, fontsize=run.size)  # pyright: ignore[reportArgumentType]

    def draw(
        self,
        drawn: Sequence[Placed | PlacedImage],
        color: Color,
        image_bytes: Callable[[str], bytes | None],
        ranges: Sequence[LinkRange] = (),
        offset: int = 0,
    ) -> dict[int, list[pymupdf.Rect]]:
        slices = list(link_slices(drawn, ranges, offset)) if ranges else []
        pending = iter(slices)
        next_slice = next(pending, None)
        for i, item in enumerate(drawn):
            if isinstance(item, PlacedImage):
                if data := image_bytes(item.key):
                    self.image(item.box, data)
                continue
            lo = 0
            while next_slice is not None and next_slice[0] == i:
                _, start, end, _ = next_slice
                self._append(item, lo, start, color)
                self._append(item, start, end, LINK_BLUE)
                lo = end
                next_slice = next(pending, None)
            self._append(item, lo, len(item.text), color)
        return link_rectangles(drawn, slices)
