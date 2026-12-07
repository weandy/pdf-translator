"""分批与结果校验。

S7：约 1500 token 一批，比逐段请求或小批次省约 64% 输入；“编号|原文”紧凑格式，只要求输出译文。
"""

import re
import unicodedata
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from decimal import Decimal, InvalidOperation
from difflib import SequenceMatcher
from typing import NamedTuple

from pdftr.domain.ir import BlockType
from pdftr.domain.text import ILLEGAL_CONTROL, RICH_TAG

BATCH_TOKENS = 1500
VALIDATION_VERSION = 16
_PLACEHOLDER = re.compile(r"<m\d+/>")
_SPACED_FORMULA_PLACEHOLDER = re.compile(r"<(m\d+)\s+/>")
_RICH_TAG = re.compile(r"<(/?)(b|i|sup|sub)>")
_SINGLE_SYMBOL_ITALIC = re.compile(r"<i>\s*(\S)\s*</i>")


def normalize_formula_placeholders(text: str) -> str:
    """仅将无属性纯空格自闭合形式 <m1 /> 规范化为 <m1/>，不放行带属性或未闭合的非法标签。"""
    return _SPACED_FORMULA_PLACEHOLDER.sub(r"<\1/>", text)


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


def estimate_tokens(text: str) -> int:
    """粗估 token：英文约 4 字符 1 token，中日韩字符约 1 字 1 token。够用于分批和费用预估。"""
    cjk = len(re.findall(r"[\u3000-\u9fff\uff00-\uffef]", text))
    return cjk + (len(text) - cjk) // 4 + 1


def make_batches[T](
    items: Sequence[T],
    sizes: Sequence[int],
    limit: int = BATCH_TOKENS,
    *,
    sections: Sequence[str] | None = None,
    roles: Sequence[BlockType | None] | None = None,
) -> list[list[T]]:
    batches: list[list[T]] = []
    cur: list[T] = []
    total = 0
    cur_section = ""
    for item, size, section, role in zip(
        items,
        sizes,
        sections if sections is not None else ("",) * len(items),
        roles if roles is not None else (None,) * len(items),
        strict=True,
    ):
        new_section = role is BlockType.TITLE or (cur_section and section and section != cur_section)
        if cur and (total + size > limit or new_section):
            batches.append(cur)
            cur, total = [], 0
            cur_section = ""
        cur.append(item)
        total += size
        cur_section = section or cur_section
    if cur:
        batches.append(cur)
    return batches


class NumberedResponseError(ValueError):
    """模型返回的编号无法可靠地匹配输入。"""


_NUMBERED = re.compile(r"^(\d+)\s*[|｜]\s*(.*)$")
_PIPE_CONTINUATION = re.compile(r"^\d+\s+[|｜]\s+")
_START_TRANSLATIONS = re.compile(r"^<translations\s*>\s*", re.I)
# 只消费完整的响应边界，段内残缺标签交给译文校验重试。
_END_TRANSLATIONS = re.compile(r"</translations\s*>", re.I)


def control_character_problems(text: str) -> list[str]:
    if control := ILLEGAL_CONTROL.search(text):
        return [f"译文包含非法控制字符 U+{ord(control[0]):04X}，请移除该字符并重新输出"]
    if "\ufffd" in text:
        return ["译文包含 Unicode 替换字符 U+FFFD，请恢复该处译文并重新输出"]
    return []


def parse_numbered(text: str, *, batch_size: int | None = None, sources: Sequence[str] | None = None) -> dict[int, str]:
    """解析「编号|译文」。没有编号的行视为上一行的续行（模型偶尔会在段内换行）。"""
    # splitlines 和 strip 会吞掉部分非法控制符，必须在拆行前检查。
    # 替换字符不会影响拆行和段号，留给单段校验，避免重译同批的正常段落。
    if ILLEGAL_CONTROL.search(text):
        raise NumberedResponseError(control_character_problems(text)[0])
    out: dict[int, str] = {}
    last: int | None = None
    for raw in text.splitlines():
        line = _START_TRANSLATIONS.sub("", raw.strip())
        end_match = _END_TRANSLATIONS.search(line)
        stop = end_match is not None
        if end_match is not None:
            line = line[: end_match.start()].strip()
        if not line or line.startswith("```"):
            if stop:
                break
            continue
        match = _NUMBERED.match(line)
        if match:
            digits = match[1]
            # 防止极长的数字触发 Python 的整数转换限制。
            if len(digits) > 12:
                raise NumberedResponseError("编号越界")
            number = int(digits)
            out_of_bounds = number < 1 or (batch_size is not None and number > batch_size)
            if not (
                last is not None
                and (number <= last or out_of_bounds)
                and _PIPE_CONTINUATION.match(line)
                and sources is not None
                and last <= len(sources)
                and ("|" in sources[last - 1] or "｜" in sources[last - 1])
            ):
                if out_of_bounds:
                    raise NumberedResponseError(f"编号 {number} 越界")
                if number in out:
                    raise NumberedResponseError(f"编号 {number} 重复")
                if last is not None and number < last:
                    raise NumberedResponseError(f"编号 {number} 乱序")
                last = number
                out[last] = match[2].strip()
                if stop:
                    break
                continue
        if last is not None:
            previous = out[last]
            space = " " if re.search(r"[A-Za-z0-9]$", previous) and re.match(r"[A-Za-z0-9]", line) else ""
            out[last] = f"{previous}{space}{line}"
        if stop:
            break
    return out


def placeholders_match(source: str, target: str) -> bool:
    return Counter(_PLACEHOLDER.findall(source)) == Counter(_PLACEHOLDER.findall(target))


def placeholder_problems(source: str, target: str) -> list[str]:
    """译文与原文的公式占位符不一致时，逐条说明（面向用户）；一致时返回空列表。"""
    want, got = Counter(_PLACEHOLDER.findall(source)), Counter(_PLACEHOLDER.findall(target))
    problems = []
    for tag in sorted(set(want) | set(got), key=lambda t: int(re.sub(r"\D", "", t) or 0)):
        n = tag[2:-2]  # <m2/> → 2
        if got[tag] < want[tag]:
            problems.append(f"少了公式 {n}（{tag}）")
        elif got[tag] > want[tag]:
            problems.append(f"公式 {n}（{tag}）出现了 {got[tag]} 次" if want[tag] else f"多了不存在的公式占位 {tag}")
    return problems


def _single_symbol_italic_count(text: str) -> int:
    return sum(unicodedata.category(char).startswith(("P", "S")) for char in _SINGLE_SYMBOL_ITALIC.findall(text))


def _emphasis_problems(source: str, target: str, *, tag: str, label: str) -> list[str]:
    """上下标固定对数，局部粗斜体允许调整跨度。"""
    expected = source.count(f"<{tag}>")
    opened, closed = target.count(f"<{tag}>"), target.count(f"</{tag}>")
    if not expected:
        if opened or closed:
            if opened != closed:
                return [f"译文新增{label}标记且未完整配对"]
            return [f"译文新增{label}标记：原文没有{label}，实际 {opened} 对"]
        return []
    if opened != closed:
        return [f"{label}标记未完整配对"]
    actual = opened
    if tag == "i":
        # 乘号等孤立符号的字体样式可随译法省略，标签结构仍按完整译文校验。
        expected -= _single_symbol_italic_count(source)
        actual -= _single_symbol_italic_count(target)
    script = tag in ("sup", "sub")
    required = expected if script else min(expected, 1)
    if actual < required:
        return [f"{label}标记丢失：至少需要 {required} 对，实际 {actual} 对"]
    if script and opened > expected:
        return [f"{label}标记多出：需要 {expected} 对，实际 {opened} 对"]
    if problems := rich_text_problems(target, tag=tag):
        return problems
    if not expected and actual:
        return [f"译文新增{label}标记：原文仅有符号斜体，请勿将斜体扩展到其他内容"]
    if required and not script:
        outside = _outside_emphasis(source, tag)
        words = re.findall(r"[A-Za-z]{2,}", _PLACEHOLDER.sub(" ", outside))
        outside_words = sum(w.lower() not in _EMPHASIS_STOP_WORDS for w in words) + len(_PLACEHOLDER.findall(outside))
        if outside_words >= 2 and not _EMPHASIS_PUNCTUATION.sub("", _outside_emphasis(target, tag)):
            return [f"{label}覆盖了整段正文"]
    return []


_TAG_LABELS = {"b": "粗体", "i": "斜体", "sup": "上标", "sub": "下标"}
_EMPHASIS_STOP_WORDS = {
    "a", "an", "the", "in", "on", "of", "to", "for", "and", "or", "is", "are", "was", "were", "be", "by", "at", "as",
}  # fmt: skip
_EMPHASIS_PUNCTUATION = re.compile(r"""[\s，。、；：？！（）()\[\]「」『』“”"'—–,.;:?!-]""")


def _outside_emphasis(text: str, tag: str) -> str:
    outside = []
    depth = cursor = 0
    for match in _RICH_TAG.finditer(text):
        if match[2] != tag:
            continue
        if not match[1]:
            if depth == 0:
                outside.append(text[cursor : match.start()])
            depth += 1
        elif depth:
            depth -= 1
            if depth == 0:
                cursor = match.end()
    if depth == 0:
        outside.append(text[cursor:])
    return " ".join(RICH_TAG.sub("", part) for part in outside)


def rich_text_problems(target: str, *, tag: str | None = None) -> list[str]:
    """人工编辑检查整个栈，模型验收也可检查某一种标签的结构。"""
    stack: list[tuple[str, int]] = []
    for match in _RICH_TAG.finditer(target):
        closing, current = match.group(1), match.group(2)
        if not closing:
            if tag == current and tag in ("b", "i") and any(t == tag for t, _ in stack):
                return [f"{_TAG_LABELS[current]}标记不能自我嵌套"]
            stack.append((current, match.end()))
            continue
        if stack and stack[-1][0] == current:
            _, start = stack.pop()
            if tag in (None, current) and not _RICH_TAG.sub("", target[start : match.start()]).strip():
                return [f"{_TAG_LABELS[current]}标记内没有内容"]
        elif tag in (None, current) or any(t == tag for t, _ in stack):
            label = _TAG_LABELS[tag or current]
            problem = "嵌套错误" if stack or f"<{current}>" in target else "未完整配对"
            return [f"{label}标记{problem}"]
    for current, _ in stack:
        if tag in (None, current):
            return [f"{_TAG_LABELS[current]}标记未完整配对"]
    return []


def bold_problems(source: str, target: str) -> list[str]:
    """校验局部粗体的拆合、配对及整段覆盖。"""
    return _emphasis_problems(source, target, tag="b", label="粗体")


def italic_problems(source: str, target: str) -> list[str]:
    """校验局部斜体的拆合、配对及整段覆盖。"""
    return _emphasis_problems(source, target, tag="i", label="斜体")


def script_problems(source: str, target: str) -> list[str]:
    return _emphasis_problems(source, target, tag="sup", label="上标") + _emphasis_problems(
        source, target, tag="sub", label="下标"
    )


_FULLWIDTH_DIGITS = str.maketrans("０１２３４５６７８９", "0123456789")
_PARENTHESIS = re.compile(r"[()（）]")
_OPEN_PARENS = {")": "(", "）": "（"}
_AUTHOR_YEAR_PUNCTUATION = _FULLWIDTH_DIGITS | str.maketrans("，；：’", ",;:'")
_LATIN_UPPER = "A-ZÀ-ÖØ-Þ"
_LATIN_LETTERS = "A-Za-zÀ-ÖØ-öø-ÿ"
_AUTHOR_NAME = rf"[{_LATIN_UPPER}][{_LATIN_LETTERS}]*(?:['-][{_LATIN_LETTERS}]+)*"
_AUTHOR = rf"{_AUTHOR_NAME}(?: {_AUTHOR_NAME})*"
_AUTHOR_YEAR = r"(?:19|20)[0-9]{2}[A-Za-z]?"
_AUTHOR_YEAR_ITEM = (
    rf"{_AUTHOR}(?:(?: and |,){_AUTHOR})*(?: et al\.)?[, :]"
    rf"{_AUTHOR_YEAR}(?:,(?:{_AUTHOR_YEAR}|[A-Za-z]))*"
)
_AUTHOR_YEAR_GROUP = re.compile(rf"{_AUTHOR_YEAR_ITEM}(?:;{_AUTHOR_YEAR_ITEM})*")
# 从原文括号内部切出单条引文。单字母年份后缀不能吃掉后面的单词，避免把 “, or” 收进去。
_AUTHOR_YEAR_ITEM_RAW = re.compile(
    rf"{_AUTHOR}(?:(?: and | & |,){_AUTHOR})*(?: et al\.)?\s*[,:]\s*"
    rf"{_AUTHOR_YEAR}(?:,\s*(?:{_AUTHOR_YEAR}|[A-Za-z](?![A-Za-z])))*"
)
_LOCALIZED_ET_AL = re.compile(rf"(?<=[{_LATIN_LETTERS}]) *等(?:人)?")
_AUTHOR_JOIN = re.compile(rf"(?<=[{_LATIN_LETTERS}]) *(?:和|&) *(?=[{_LATIN_UPPER}])")
_CITATION_PUNCTUATION_SPACE = re.compile(r" *([,;:]) *")
_ITEM_SPLIT = re.compile(rf"^(?P<head>.*?)\s*[,:]\s*(?P<years>{_AUTHOR_YEAR}(?:,\s*(?:{_AUTHOR_YEAR}|[A-Za-z]))*)$")


def _parenthetical_spans(text: str) -> Iterator[tuple[int, int]]:
    opens: list[tuple[str, int]] = []
    for mark in _PARENTHESIS.finditer(text):
        char = mark[0]
        if char in "(（":
            opens.append((char, mark.start()))
        elif opens:
            opener, start = opens.pop()
            if opener == _OPEN_PARENS[char]:
                yield start, mark.end()


def _citation_body_key(content: str) -> str | None:
    content = " ".join(content.translate(_AUTHOR_YEAR_PUNCTUATION).split())
    content = _LOCALIZED_ET_AL.sub(" et al.", content)
    content = _AUTHOR_JOIN.sub(" and ", content)
    content = _CITATION_PUNCTUATION_SPACE.sub(r"\1", content)
    if _AUTHOR_YEAR_GROUP.fullmatch(content):
        return content
    return None


def _author_year_key(group: str) -> str | None:
    return _citation_body_key(group[1:-1])


def _name_pattern(name: str) -> str:
    return re.sub(r"['’]", "['’]", re.escape(name))


def _flexible_item_pattern(item: str) -> re.Pattern[str] | None:
    """匹配同一条引文的中英文括号写法，不匹配更长的年份或紧随的单词。"""
    split = _ITEM_SPLIT.fullmatch(item.strip())
    if split is None:
        return None
    head, years = split["head"], split["years"]
    et_al = head.endswith(" et al.")
    if et_al:
        head = head[:-7].rstrip()
    authors = re.split(r" and | & ", head)
    if not authors or any(not author for author in authors):
        return None
    name = r"\s*(?:and|&|和)\s*".join(_name_pattern(author) for author in authors)
    if et_al:
        name += r"\s*(?:et al\.|等(?:人)?)"
    year = r"\s*[,，]\s*".join(re.escape(part) for part in re.split(r",\s*", years))
    return re.compile(rf"(?<![A-Za-z]){name}\s*[,，:]\s*{year}(?![A-Za-z0-9])")


def _restore_items_inside(inner: str, items: dict[str, str]) -> tuple[str, bool]:
    patterns = [
        (pattern, item)
        for item in sorted(items.values(), key=len, reverse=True)
        if (pattern := _flexible_item_pattern(item)) is not None
    ]
    found: list[tuple[int, int, str]] = []
    occupied: list[tuple[int, int]] = []
    for pattern, item in patterns:
        for match in pattern.finditer(inner):
            span = match.span()
            if any(start < span[1] and span[0] < end for start, end in occupied):
                continue
            occupied.append(span)
            if match.group() != item:
                found.append((span[0], span[1], item))
    if not found:
        return inner, False
    parts: list[str] = []
    offset = 0
    for start, end, item in sorted(found):
        parts.extend((inner[offset:start], item))
        offset = end
    parts.append(inner[offset:])
    return "".join(parts), True


def restore_parenthetical_citations(source: str, target: str) -> str:
    """还原括号内的作者年份引用，不改写括号外的叙述，也不补回模型漏掉的另一条引文。"""
    groups: dict[str, str] = {}
    items: dict[str, str] = {}
    for start, end in _parenthetical_spans(source):
        group = source[start:end]
        if key := _author_year_key(group):
            groups.setdefault(key, group)
        for match in _AUTHOR_YEAR_ITEM_RAW.finditer(group[1:-1]):
            item = match.group()
            if item_key := _citation_body_key(item):
                items.setdefault(item_key, item)
    if not groups and not items:
        return target

    def original_citation(body: str) -> str | None:
        key = _citation_body_key(body)
        if key is not None and key in groups:
            return groups[key]
        if key is not None and key in items:
            return f"({items[key]})"
        return None

    parts: list[str] = []
    offset = 0
    for start, end in _parenthetical_spans(target):
        if start < offset:
            continue
        group = target[start:end]
        inner = group[1:-1]
        if original := original_citation(inner):
            parts.extend((target[offset:start], original))
            offset = end
            continue
        if any(char in "()（）" for char in inner):
            continue
        replaced, changed = _restore_items_inside(inner, items)
        if changed:
            restored = original_citation(replaced) or group[0] + replaced + group[-1]
            parts.extend((target[offset:start], restored))
            offset = end
    parts.append(target[offset:])
    return "".join(parts)


_URL = r"(?i:https?://|www\.)\S+"
_URL_RE = re.compile(_URL)
_CITATION_BOUNDARY = re.compile(rf"{_URL}|{_PLACEHOLDER.pattern}")
_SOURCE_BRACKETS = re.compile(r"\[([0-9０-９\s,;\-–—]{1,60})\]")
_TARGET_BRACKETS = re.compile(r"\[([0-9０-９\s,;，、；\-–—]{1,60})\]|［([0-9０-９\s,;，、；\-–—]{1,60})］")
_LOCATOR_EN = (
    r"(?:Prop(?:osition)?|Thm|Theorem|Lem(?:ma)?|Cor(?:ollary)?|Def(?:inition)?|"
    r"Eq(?:uation)?s?|Sec(?:tion)?s?|Chap(?:ter)?s?|Ch|App(?:endix)?|Fig(?:ure)?s?|"
    r"Tab(?:le)?s?|Alg(?:orithm)?|Rem(?:ark)?|Ex(?:ample)?|Fact|Claim|Assumption|"
    r"Condition|Property|Problem|Part|Step|Case|Note|Footnote|Pages?|pp?)(?![A-Za-z])\.?|§"
)
_LOCATOR_ZH = (
    r"(?:命题|定理|引理|推论|定义|公式|方程|式|"
    r"第\s*[0-9０-９一二三四五六七八九十A-Za-z]+\s*[章节页步部分]|"
    r"节|章|附录|图|表|算法|注|例|事实|断言|假设|条件|性质|问题|脚注|页)"
)
_SOURCE_LOCATOR_BRACKET = re.compile(rf"\[(\s*[0-9０-９]{{1,4}})\s*[,;]\s*(?:{_LOCATOR_EN})[^\[\]]{{0,80}}\]", re.I)
_TARGET_LOCATOR_BRACKET = re.compile(
    rf"\[(\s*[0-9０-９]{{1,4}})\s*[,;，、；]\s*(?:{_LOCATOR_EN}|{_LOCATOR_ZH})[^\[\]［］]{{0,80}}\]|"
    rf"［(\s*[0-9０-９]{{1,4}})\s*[,;，、；]\s*(?:{_LOCATOR_EN}|{_LOCATOR_ZH})[^\[\]［］]{{0,80}}］",
    re.I,
)
_CITATION_SEPARATORS = re.compile(r"[,;，、；]")
_CITATION_ITEM = re.compile(r"\s*([0-9]{1,4})(?:\s*[-–—]\s*([0-9]{1,4}))?\s*")
_CITATION_PREFIX = re.compile(r"(?:(?<![A-Za-z])(?:Refs?\.|Citation)|参考文献|文献)$", re.I)
_INDEX_NAMES = {
    "arr", "vec", "mat", "seq", "idx", "dim", "buf", "mem", "ptr", "reg", "tab", "row", "col", "node", "edge", "tensor",
    "layer",
}  # fmt: skip
_DATA_NAMES = {
    "interval", "intervals", "range", "ranges", "vector", "vectors", "list", "lists", "array", "arrays",
    "matrix", "matrices", "tuple", "tuples", "shape", "shapes", "size", "sizes", "dim", "dims",
    "dimension", "dimensions", "kernel", "kernels", "stride", "strides",
}  # fmt: skip
_MATH_IN_SUBJECTS = {"value", "values", "lie", "lies", "lying", "fall", "falls", "falling", "sampled", "uniform"}
_DATA_NAMES_ZH = ("区间", "范围", "数组", "向量", "矩阵")
_ZH_INTERVAL_PREFIX = ("在", "位于", "落于", "落在", "处于", "属于")
_ZH_INTERVAL_SUFFIX = re.compile(r"^(?:之?内|之间|区间|范围|中(?:随机|均匀|采样|抽样|取值|选取))")
_ASCII_IDENTIFIER = re.compile(r"[A-Za-z0-9_]")
_SUP_CITATION_TAG = re.compile(r"<sup>([^<>]{1,60})</sup>")
_SUP_SOURCE_CONTENT = re.compile(r"^[0-9０-９\s,;\-–—]+$")
_SUP_TARGET_CONTENT = re.compile(r"^[0-9０-９\s,;，、；\-–—]+$")
_SUP_LEADING_SIGN = re.compile(r"^\s*[+\-−–—－]")
_SUP_PUNCT_BEFORE = set(".,;:?!)'\"”’。，、；：？！）》」』…—–")
_SUP_OP_BEFORE = set("=+-*/([<>\x00")
_SUP_OP_AFTER = set("=+-*/<>×·≤≥≈")
_SUP_PREFIX_SYMBOL = re.compile(r"[A-Z][a-z]?(?![A-Za-z])")

type _Citation = int | tuple[int, int]


class _CitationScan(NamedTuple):
    confirmed: Counter[_Citation]
    excluded: Counter[_Citation]
    orders: set[tuple[int, ...]]
    spaced_alnum: Counter[tuple[str, _Citation]]


def _citation_numbers(content: str) -> list[tuple[int, int | None]]:
    parsed = []
    for part in _CITATION_SEPARATORS.split(content.translate(_FULLWIDTH_DIGITS)):
        item = _CITATION_ITEM.fullmatch(part)
        if not item:
            return []
        start, end = int(item[1]), int(item[2]) if item[2] else None
        if end is not None and end <= start:
            return []
        parsed.append((start, end))
    return parsed


def _is_call_result_before(text: str, pos: int) -> bool:
    """仅当紧邻的半角闭括号对应开括号前紧贴 ASCII 标识符且括号内非纯自然语言短语时，判定为函数调用下标。"""
    if text[pos] != ")":
        return False
    depth = 0
    for idx in range(pos, -1, -1):
        ch = text[idx]
        if ch == ")":
            depth += 1
        elif ch == "(":
            depth -= 1
            if depth == 0:
                if idx == 0 or _ASCII_IDENTIFIER.fullmatch(text[idx - 1]) is None:
                    return False
                inside = text[idx + 1 : pos].strip()
                # 如 Linux(Seccomp Notify)[18]：去空格后括号内是空格分隔的自然语言词组而非代码参数。
                return not (re.search(r"[A-Za-z]\s+[A-Za-z]", inside) and not re.search(r"[,=+\-*/<>.:()\[\]]", inside))
    return False


def _citation_context(
    text: str,
    start: int,
    end: int,
    *,
    target: bool,
    interval_like: bool = False,
    single_positive: bool = False,
) -> tuple[bool, bool, int, str]:
    left, right = start, end
    while left and text[left - 1].isspace():
        left -= 1
    while right < len(text) and text[right].isspace():
        right += 1
    first, last = text[right : right + 1], text[left - 1 : left] if left else ""
    word_start = left
    while word_start and _ASCII_IDENTIFIER.fullmatch(text[word_start - 1]):
        word_start -= 1
    word = text[word_start:left]
    name = word.lower()
    call_index = left == start and last in (")", "）") and _is_call_result_before(text, left - 1)
    index = (
        (bool(word and not word[0].isdigit()) and (len(word) == 1 or "_" in word))
        or (left == start and name in _INDEX_NAMES)
        or call_index
    )
    math_in = False
    if name == "in" and interval_like:
        prev_end = word_start
        while prev_end and text[prev_end - 1].isspace():
            prev_end -= 1
        if prev_end and text[prev_end - 1] == "\x00":
            math_in = True
        else:
            prev_start = prev_end
            while prev_start and _ASCII_IDENTIFIER.fullmatch(text[prev_start - 1]):
                prev_start -= 1
            prev_word = text[prev_start:prev_end]
            math_in = bool(prev_word and not prev_word[0].isdigit()) and (
                len(prev_word) == 1 or "_" in prev_word or prev_word.lower() in _MATH_IN_SUBJECTS
            )
    data_name = not single_positive and name in _DATA_NAMES
    zh_data_name = target and not single_positive and text.endswith(_DATA_NAMES_ZH, 0, left)
    zh_interval = (
        target
        and interval_like
        and text.endswith(_ZH_INTERVAL_PREFIX, 0, left)
        and (text.endswith("属于", 0, left) or _ZH_INTERVAL_SUFFIX.match(text, right) is not None)
    )
    # 左括号也会排除替换 URL 后留下的 Markdown 链接目标。
    hard_excluded = (
        index
        or data_name
        or math_in
        or first in ("=", "[", "［", "(")
        or last in ("=", "+", "-", "*", "/", "∈", "⊂", "⊆")
    )
    soft_zh_excluded = zh_data_name or zh_interval
    explicit = _CITATION_PREFIX.search(text, max(0, left - 12), left) is not None
    alnum_name = name if not hard_excluded and word and not word[0].isdigit() and any(c.isdigit() for c in word) else ""
    return hard_excluded, soft_zh_excluded, 9999 if explicit else 999, alnum_name


def _expand_citation_items(numbers: Sequence[tuple[int, int | None]]) -> list[_Citation]:
    anchors: list[_Citation] = []
    for a, b in numbers:
        if b is None:
            anchors.append(a)
        elif b - a <= 30:
            anchors.extend(range(a, b + 1))
        else:
            anchors.append((a, b))
    return anchors


def _citation_anchors(text: str, *, source: _CitationScan | None = None) -> _CitationScan:
    target = source is not None
    view = _CITATION_BOUNDARY.sub("\x00", RICH_TAG.sub("", text))
    pattern = _TARGET_BRACKETS if target else _SOURCE_BRACKETS
    locator_pattern = _TARGET_LOCATOR_BRACKET if target else _SOURCE_LOCATOR_BRACKET
    groups = [(m.start(), m.end(), _citation_numbers(m[1] or m[2])) for m in pattern.finditer(view)]
    groups.extend(
        (m.start(), m.end(), _citation_numbers(m[1] or (m[2] if m.lastindex and m.lastindex >= 2 else "")))
        for m in locator_pattern.finditer(view)
    )
    groups.sort(key=lambda item: item[0])
    confirmed: Counter[_Citation] = Counter()
    excluded: Counter[_Citation] = Counter()
    orders: set[tuple[int, ...]] = set()
    spaced_alnum: Counter[tuple[str, _Citation]] = Counter()
    remaining_spaced = source.spaced_alnum.copy() if source is not None else Counter()
    i = 0
    while i < len(groups):
        start, end, numbers = groups[i]
        i += 1
        if not numbers:
            continue
        # 相邻数字括号可表示多条引文，先合看两侧以区分多维索引和 [1][2]。
        chain = [numbers]
        while i < len(groups) and groups[i][0] == end and groups[i][2]:
            _, end, numbers = groups[i]
            chain.append(numbers)
            i += 1
        interval_like = (
            len(chain) == 1
            and len(chain[0]) == 2
            and chain[0][0][1] is None
            and chain[0][1][1] is None
            and chain[0][0][0] < chain[0][1][0]
        )
        single_positive = len(chain) == 1 and len(chain[0]) == 1 and chain[0][0][1] is None and chain[0][0][0] >= 1
        hard_blocked, soft_zh_blocked, upper, alnum_name = _citation_context(
            view, start, end, target=target, interval_like=interval_like, single_positive=single_positive
        )
        anchor_groups = [
            (_expand_citation_items(numbers), all(1 <= a <= (b if b is not None else a) <= upper for a, b in numbers))
            for numbers in chain
        ]
        if alnum_name and not view[start - 1].isspace():
            # 紧贴含数字标识符的括号链默认按下标处理，整条链须有同名引文额度才放行。
            needed = Counter((alnum_name, a) for anchors, _ in anchor_groups for a in anchors)
            hard_blocked = (
                source is None
                or not all(valid for _, valid in anchor_groups)
                or not all(a in source.confirmed and a not in source.excluded for _, a in needed)
                or not needed <= remaining_spaced
            )
            if not hard_blocked:
                remaining_spaced.subtract(needed)

        accepted: list[list[_Citation]] = []
        for anchors, valid in anchor_groups:
            blocked = hard_blocked or (
                soft_zh_blocked and not (source is not None and all(a in source.confirmed for a in anchors))
            )
            if valid and not blocked:
                confirmed.update(anchors)
                accepted.append(anchors)
                if source is None and alnum_name:
                    spaced_alnum.update((alnum_name, a) for a in anchors)
            else:
                excluded.update(anchors)

        if alnum_name and len(accepted) > 1:
            accepted.append([a for anchors in accepted for a in anchors])
        for anchors in accepted:
            if 2 <= len(anchors) <= 15 and len(set(anchors)) == len(anchors):
                seq = tuple(a for a in anchors if isinstance(a, int))
                if len(seq) == len(anchors):
                    orders.add(seq)
    return _CitationScan(confirmed, excluded, orders, spaced_alnum)


def _sup_citation_anchors(
    text: str, *, target: bool = False, expected: Mapping[_Citation, int] | None = None
) -> Counter[_Citation]:
    """提取紧贴标点、词尾或公式占位符的无括号上标数字引文（排除数字/单位/单字母幂次与电荷）。"""
    view = _PLACEHOLDER.sub("\x01", _URL_RE.sub("\x00", _SCRIPT_STYLES.sub("", text)))
    content_re = _SUP_TARGET_CONTENT if target else _SUP_SOURCE_CONTENT
    anchors: Counter[_Citation] = Counter()
    for match in _SUP_CITATION_TAG.finditer(view):
        raw = match[1].strip()
        if not raw or _SUP_LEADING_SIGN.match(raw) or not content_re.fullmatch(raw):
            continue
        numbers = _citation_numbers(raw)
        if not numbers or not all(1 <= a <= (b if b is not None else a) <= 999 for a, b in numbers):
            continue
        left = match.start()
        single_val = len(numbers) == 1 and numbers[0][1] is None
        # 核素和耦合常数的前置上标紧贴右侧符号，左侧没有直接相连的词尾。
        prev_ch = view[left - 1 : left]
        if single_val and not (prev_ch.isascii() and prev_ch.isalpha()) and _SUP_PREFIX_SYMBOL.match(view, match.end()):
            continue
        if left > 0 and view[left - 1] in (" ", "\t", "\u00a0"):
            left -= 1
        if left == 0:
            continue
        prev_ch = view[left - 1]
        if prev_ch in _SUP_OP_BEFORE or prev_ch.isdigit():
            continue
        if (
            prev_ch in _SUP_PUNCT_BEFORE
            or _HAN.fullmatch(prev_ch)
            or view.endswith(("%", "％", "°C", "°F", "℃", "℉"), 0, left)
        ):
            accepted = True
        elif prev_ch == "\x01":
            if not single_val:
                accepted = True
            elif target:
                accepted = expected is not None and numbers[0][0] in expected
            else:
                right = match.end()
                while right < len(view) and view[right] in (" ", "\t", "\u00a0"):
                    right += 1
                next_ch = view[right] if right < len(view) else ""
                accepted = numbers[0][0] >= 10 and next_ch not in _SUP_OP_AFTER
        elif _ASCII_IDENTIFIER.fullmatch(prev_ch):
            word_start = left
            while word_start and _ASCII_IDENTIFIER.fullmatch(view[word_start - 1]):
                word_start -= 1
            word = view[word_start:left]
            if not single_val:
                accepted = bool(word and not word[0].isdigit())
            else:
                accepted = (
                    len(word) >= 2 and not word[0].isdigit() and _SUP_BASE.search(view, max(0, left - 5), left) is None
                )
        else:
            accepted = False
        if accepted:
            anchors.update(_expand_citation_items(numbers))
    return anchors


def _citation_sort_key(anchor: _Citation) -> tuple[int, int]:
    return anchor if isinstance(anchor, tuple) else (anchor, anchor)


def _format_citation(anchor: _Citation) -> str:
    return f"{anchor[0]}–{anchor[1]}" if isinstance(anchor, tuple) else str(anchor)


def citation_problems(source: str, target: str) -> list[str]:
    """比对原文可确认引文（方括号、混合定位及上标数字引文），并处理与数学/代码共用的歧义编号。"""
    problems: list[str] = []
    source_scan = _citation_anchors(source)
    want, excluded, source_orders, _ = source_scan
    if want:
        got, _, target_orders, _ = _citation_anchors(target, source=source_scan)
        for anchor in excluded.keys() - want.keys():
            got.pop(anchor, None)
        for anchor in sorted(want.keys() | got.keys(), key=_citation_sort_key):
            low = want[anchor]
            high = low + excluded[anchor] if low else 0
            actual = got[anchor]
            if actual < low:
                problems.append(f"缺少引文 [{_format_citation(anchor)}]（{low - actual} 次）")
            elif actual > high:
                problems.append(f"多出引文 [{_format_citation(anchor)}]（{actual - high} 次）")
        source_groups = {tuple(sorted(seq)) for seq in source_orders}
        for seq in sorted(target_orders - source_orders):
            if tuple(sorted(seq)) in source_groups:
                problems.append(f"引文编号顺序与原文不一致：[{', '.join(map(str, seq))}] 应保持原文顺序")
        if source_orders:
            view = _CITATION_BOUNDARY.sub("\x00", RICH_TAG.sub("", target)).translate(_FULLWIDTH_DIGITS)
            for match in _TARGET_BRACKETS.finditer(view):
                raw = match[1] or match[2]
                if not re.fullmatch(r"\s*\d{1,4}(?:\s+\d{1,4})+\s*", raw):
                    continue
                seq = tuple(map(int, raw.split()))
                if tuple(sorted(seq)) in source_groups:
                    hard, soft, _, alnum_name = _citation_context(
                        view, *match.span(), target=True, interval_like=len(seq) == 2
                    )
                    if not (hard or soft or (alnum_name and not view[match.start() - 1].isspace())):
                        problems.append(f"引文 {match[0]} 缺少编号之间的分隔符，请保持原文分隔")

    sup_want = _sup_citation_anchors(source)
    if sup_want:
        sup_got = _sup_citation_anchors(target, target=True, expected=sup_want)
        quant_sups = {int(value) for tag, _base, value in _script_values(source) if tag == "sup" and value.isdigit()}
        for num in quant_sups - sup_want.keys():
            sup_got.pop(num, None)
        for counts, detail in ((sup_want - sup_got, "缺少"), (sup_got - sup_want, "多出")):
            for anchor, count in counts.items():
                problems.append(f"{detail}上标引文 <sup>{_format_citation(anchor)}</sup>（{count} 次）")
    return problems


_SCRIPT_STYLES = re.compile(r"</?[bi]>")
_SCRIPT = re.compile(r"<(sup|sub)>([^<>]*)</\1>")
_SCRIPT_TRANSLATION = _FULLWIDTH_DIGITS | str.maketrans("−–—－", "----")
_SCRIPT_VALUE = re.compile(r"[+-]?[0-9]+(?:\.[0-9]+)?")
_SUB_BASE = re.compile(r"(?<![A-Za-z])[A-Za-z]{1,2}$")
_SUP_BASE = re.compile(r"(?<![A-Za-z])(?:m|cm|mm|km|s|ms|ns|Hz|kHz|MHz|GHz|kg|g|mg|K|Pa|R)$|[0-9]$")
_YEAR_END = re.compile(r"(?:19|20)[0-9]{2}$")

type _ScriptValue = tuple[str, str | None, str]


def _script_values(text: str) -> Counter[_ScriptValue]:
    view = _SCRIPT_STYLES.sub("", text).translate(_SCRIPT_TRANSLATION)
    values: Counter[_ScriptValue] = Counter()
    for match in _SCRIPT.finditer(view):
        tag, payload = match[1], "".join(match[2].split())
        if not _SCRIPT_VALUE.fullmatch(payload):
            continue
        end = match.start()
        start = max(0, end - 5)
        value = payload.removeprefix("+")
        if tag == "sub":
            base = _SUB_BASE.search(view, start, end)
            values[tag, base[0] if base else None, value] += 1
        elif payload.startswith(("+", "-")) or (
            any(c in "123456789" for c in payload)
            and _SUP_BASE.search(view, start, end)
            and not _YEAR_END.search(view, start, end)
        ):
            values[tag, None, value] += 1
    return values


def script_value_problems(source: str, target: str) -> list[str]:
    """结构校验通过后，比对具有明确定量语义的上下标。"""
    want, got = _script_values(source), _script_values(target)
    problems = []
    for counts, detail in ((want - got, "缺少"), (got - want, "多出")):
        for (tag, base, value), count in counts.items():
            anchor = f"{base or ''}<{tag}>{value}</{tag}>"
            problems.append(f"{detail}{_TAG_LABELS[tag]}数值 {anchor}（{count} 次）")
    return problems


_PCT_NUMBER = r"[+-]?(?:\d+(?:[.,]\d+)?|\.\d+)"
_PCT_VALUE = re.compile(_PCT_NUMBER)
# 左边界排除标识符后缀，保留与中文相连的数字。
_PCT_LEFT_BOUNDARY = r"(?<![A-Za-z0-9_.])"
_PCT_HYPHEN = r"[-‐‑–]"
_PCT_GROUP_START = rf"{_PCT_LEFT_BOUNDARY}(?<![A-Za-z]{_PCT_HYPHEN})"
_EN_PERCENT = r"per[\s\-‐‑–]*cent(?![A-Za-z0-9_])"
_PCT_EN_MARK = rf"[%％](?!\s*分位(?!\s*于))|(?:{_PCT_HYPHEN}\s*)?{_EN_PERCENT}"
_PCT_MARK = rf"\s*(?:{_PCT_EN_MARK}|百分(?![之点比率位制号表尺]))"
_PCT_EN_LIST = rf"{_PCT_NUMBER}(?:,\s+{_PCT_NUMBER})+(?:,\s+|\s+)(?:and|or)\s+{_PCT_NUMBER}"
_PCT_ZH_LIST = (
    rf"{_PCT_NUMBER}(?:(?:\s*、\s*{_PCT_NUMBER})*\s*[和与及或]\s*{_PCT_NUMBER}|(?:\s*、\s*{_PCT_NUMBER}){{2,}})"
)
_PCT_HANGING_LIST = rf"(?:{_PCT_NUMBER}\s*{_PCT_HYPHEN}\s*,\s*(?:(?:and|or)\s+)?)+{_PCT_NUMBER}"
_PCT_SERIES = re.compile(
    rf"{_PCT_GROUP_START}(?:(?P<english>{_PCT_EN_LIST})\s*(?:{_PCT_EN_MARK})"
    rf"|(?P<other>{_PCT_HANGING_LIST}|{_PCT_ZH_LIST}){_PCT_MARK})",
    re.I,
)
_PCT_NUMBERED_ENTITIES = re.compile(r"\b(?:groups?|fig(?:ure)?s?\.?|tables?)\s+$", re.I)
_PCT_RANGE = re.compile(
    rf"{_PCT_GROUP_START}({_PCT_NUMBER})(?:{_PCT_MARK})?(?:\s*[-‐‑–—~～至到]\s*|\s+(?:and|or|to)\s+)"
    rf"({_PCT_NUMBER}){_PCT_MARK}",
    re.I,
)
_PCT_SINGLE = re.compile(rf"{_PCT_LEFT_BOUNDARY}({_PCT_NUMBER}){_PCT_MARK}", re.I)
_EN_SMALL = [
    "zero",
    "one",
    "two",
    "three",
    "four",
    "five",
    "six",
    "seven",
    "eight",
    "nine",
    "ten",
    "eleven",
    "twelve",
    "thirteen",
    "fourteen",
    "fifteen",
    "sixteen",
    "seventeen",
    "eighteen",
    "nineteen",
]
_EN_TENS = ["twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety"]
_EN_NUMBER_VALUES = dict(zip(_EN_TENS, range(20, 100, 10), strict=True)) | {
    word: value for value, word in enumerate(_EN_SMALL)
}
_EN_ONES = "|".join(_EN_SMALL[1:10])
_EN_TWO_DIGITS = rf"(?:(?:{'|'.join(_EN_TENS)})(?:[\s\-‐‑–]+(?:{_EN_ONES}))?|{'|'.join(_EN_SMALL)})"
_EN_HUNDREDS = rf"(?:(?:a|{_EN_ONES})[\s\-‐‑–]+)?hundred(?:\s+(?:and\s+)?{_EN_TWO_DIGITS})?"
_PCT_EN_WORD = re.compile(rf"\b({_EN_HUNDREDS}|{_EN_TWO_DIGITS}){_PCT_MARK}", re.I)
_ZH_DIGITS = "零〇一二两三四五六七八九"
_ZH_NUMBER = rf"(?:{_PCT_NUMBER}|[{_ZH_DIGITS}十百千]+(?:点[{_ZH_DIGITS}]+)?)"
_PCT_ZH_RANGE = re.compile(rf"百分之\s*({_ZH_NUMBER})\s*(?:[-–—~～]|至|到)\s*(?:百分之\s*)?({_ZH_NUMBER})")
_PCT_ZH_SINGLE = re.compile(rf"百分之\s*({_ZH_NUMBER})")
_PCT_ZH_HUNDRED = re.compile(r"百分百")
_PCT_TRANSLATION = _FULLWIDTH_DIGITS | str.maketrans("−－＋．", "--+.")
_PCT_ZH_TRANSLATION = str.maketrans(_ZH_DIGITS, "001223456789")
_TOTAL_PERCENT_MODIFIER = re.compile(rf"{_PCT_LEFT_BOUNDARY}100\s*{_PCT_HYPHEN}\s*{_EN_PERCENT}(?=\s+[A-Za-z])", re.I)
_ZH_TOTALITY = re.compile(r"(?:完全|全部|(?:^|[与和是为在，。；：（、])\s*(?:全|纯)[\u3400-\u9fff])")
_DECIMAL_TOKEN = re.compile(r"(?<!\d)(\d+[.,]\d+|\.\d+)(?!\d)")
_FORMULA_DIGIT_SPACE = re.compile(r"(?<=\d)\s+(?=\d)")
_FORMULA_DEC_SPACE = re.compile(r"(?<=\d)\s*([.,])\s*(?=\d)")
_FORMULA_PCT_ESCAPE = re.compile(r"(?<=\d)\s*\\%")


def _parse_decimal(raw: str) -> Decimal | None:
    cleaned = raw.strip()
    if not cleaned:
        return None
    if "," in cleaned and "." not in cleaned:
        parts = cleaned.split(",")
        if len(parts) == 2 and parts[0].lstrip("+-").isdigit() and parts[1].isdigit():
            grouped = len(parts[1]) == 3 and abs(int(parts[0])) >= 1
            cleaned = cleaned.replace(",", "" if grouped else ".")
        else:
            return None
    try:
        return Decimal(cleaned)
    except InvalidOperation:
        return None


def _parse_percent_number(raw: str) -> Decimal | None:
    if raw[0] not in _ZH_DIGITS + "十百千":
        return _parse_decimal(raw)
    integer, point, fraction = raw.translate(_PCT_ZH_TRANSLATION).partition("点")
    total = 0
    for unit, scale in (("千", 1000), ("百", 100), ("十", 10)):
        high, sep, rest = integer.partition(unit)
        if sep:
            if high and not high.isdecimal():
                return None
            total += int(high or "1") * scale
            integer = rest
    if integer and not integer.isdecimal():
        return None
    return Decimal(f"{total + int(integer or '0')}{'.' if point else ''}{fraction}")


def _collapse_formula_numbers(latex: str) -> str:
    """折叠公式 LaTeX 中数字与小数点/百分号间的空格（如 '0 . 0 5' -> '0.05'）。"""
    collapsed = _FORMULA_PCT_ESCAPE.sub("%", latex)
    collapsed = _FORMULA_DEC_SPACE.sub(r"\1", collapsed)
    return _FORMULA_DIGIT_SPACE.sub("", collapsed)


def _extract_percentages(text: str) -> list[tuple[str, Decimal]]:
    view = _URL_RE.sub(" ", RICH_TAG.sub("", _PLACEHOLDER.sub(" ", text))).translate(_PCT_TRANSLATION)
    found: list[tuple[str, Decimal]] = []
    consumed: list[tuple[int, int]] = []

    def add(raw: str) -> None:
        val = _parse_percent_number(raw)
        if val is not None:
            found.append((raw, val))

    def overlaps_consumed(start: int, end: int) -> bool:
        return any(a < end and start < b for a, b in consumed)

    # 单位只写在末项时，也要记录前面的并列站位或范围端点。
    for match in _PCT_SERIES.finditer(view):
        values = _PCT_VALUE.findall(match["english"] or match["other"])
        # 编号实体与百分数可能出现在同一列表，只有带单位的末项确定为百分数。
        if match["english"] and _PCT_NUMBERED_ENTITIES.search(view, 0, match.start()):
            values = values[-1:]
        for raw in values:
            add(raw)
        consumed.append(match.span())

    for pattern in (_PCT_RANGE, _PCT_ZH_RANGE):
        for match in pattern.finditer(view):
            if not overlaps_consumed(*match.span()):
                add(match[1])
                add(match[2])
                consumed.append(match.span())

    for pattern in (_PCT_SINGLE, _PCT_ZH_SINGLE):
        for match in pattern.finditer(view):
            if overlaps_consumed(match.start(), match.end()):
                continue
            add(match.group(1))

    for match in _PCT_EN_WORD.finditer(view):
        value = 0
        for word in re.findall(r"[a-z]+", match[1].lower()):
            if word == "hundred":
                value = (value or 1) * 100
            else:
                value += _EN_NUMBER_VALUES.get(word, 0)
        found.append((str(value), Decimal(value)))

    for match in _PCT_ZH_HUNDRED.finditer(view):
        if not overlaps_consumed(match.start(), match.end()):
            found.append(("100", Decimal("100")))
    return found


def _extract_decimals(text: str) -> set[Decimal]:
    view = _URL_RE.sub(" ", RICH_TAG.sub("", _PLACEHOLDER.sub(" ", text))).translate(_FULLWIDTH_DIGITS)
    decimals: set[Decimal] = set()
    for match in _DECIMAL_TOKEN.finditer(view):
        val = _parse_decimal(match.group(1))
        if val is not None:
            decimals.add(val)
    return decimals


def percentage_problems(source: str, target: str, *, formulas: Mapping[str, str] | None = None) -> list[str]:
    """校验百分数事实锚点：拦截译文凭空新增或遗漏的百分数，允许与原文精确小数或 1-α 补数等价的写法。"""
    src_items = _extract_percentages(source)
    tgt_items = _extract_percentages(target)
    if not src_items and not tgt_items:
        return []

    formula_text = " ".join(_collapse_formula_numbers(v) for v in (formulas or {}).values())
    src_allowed_pcts = {val for _, val in src_items}
    if formula_text:
        src_allowed_pcts.update(val for _, val in _extract_percentages(formula_text))
    src_decimals = _extract_decimals(source)
    if formula_text:
        src_decimals.update(_extract_decimals(formula_text))
    # 确认属于降低语境的倍数也可用剩余比例或降低百分比表达。
    src_decimals.update(1 / factor for factor in _source_reduction_values(source) if factor > 1)

    tgt_pcts = {val for _, val in tgt_items}
    tgt_decimals = _extract_decimals(target)
    hundred = Decimal(100)
    problems: list[str] = []

    reported_extra: set[Decimal] = set()
    for raw, val in tgt_items:
        if val in src_allowed_pcts or val in reported_extra:
            continue
        ratio = val / hundred
        complement = (hundred - val) / hundred
        if ratio in src_decimals or (0 < val < hundred and complement in src_decimals):
            continue
        reported_extra.add(val)
        problems.append(f"译文新增了原文不存在的百分数 {raw}%，请严格忠实原文数值")

    reported_missing: set[Decimal] = set()
    for raw, val in src_items:
        if val in tgt_pcts or val in reported_missing:
            continue
        if (val / hundred) in tgt_decimals:
            continue
        # 复合形容词里的 100-percent 可以对应中文全量修饰语。
        if val == hundred and _TOTAL_PERCENT_MODIFIER.search(source) and _ZH_TOTALITY.search(target):
            continue
        reported_missing.add(val)
        problems.append(f"译文遗漏了原文百分数 {raw}%")

    return problems


_FACTOR_NUMBER = r"[0-9]+(?:\.[0-9]+)?"
_FACTOR_VALUE = re.compile(_FACTOR_NUMBER)
_FACTOR_SIGN = r"(?:×|[xX](?![A-Za-z_]))"
_FACTOR_SUFFIX = rf"(?:\s*{_FACTOR_SIGN}(?!\s*[0-9])|\s+times\b|[- ]fold\b)"
_FACTOR_ITEM = rf"{_FACTOR_NUMBER}{_FACTOR_SUFFIX}"
_FACTOR_SERIES = rf"{_FACTOR_ITEM}(?:(?:\s*,\s*(?:(?:and|or)\s+)?|\s+(?:and|or)\s+){_FACTOR_ITEM})*"
_TRAILING_FACTOR_SIGN = rf"{_FACTOR_SIGN}(?!\s*(?:[A-Za-z0-9_(\[^]|{_PLACEHOLDER.pattern}))"
_FACTOR_TRANSLATION = _FULLWIDTH_DIGITS | str.maketrans("．／ｘＸ", "./xX")
_REDUCTION_VERB = (
    r"(?:reduc(?:e[ds]?|ing)|cut(?:s|ting)?|decreas(?:e[ds]?|ing)|lower(?:s|ed|ing)?|"
    r"shrink(?:s|ing)?|shrank|shrunk|sav(?:e[ds]?|ing)|compress(?:es|ed|ing)?)"
)
# 允许「内存和参数」这样的宾语并列，遇到另一个增益谓词或数量介词就停止。
_FACTOR_OBJECT = (
    r"(?:(?!\b(?:by|from|to|while|whereas|but)\b|"
    r"\b(?:and|or)(?:\s+[A-Za-z]+){0,3}\s+(?:accelerat|boost|expand|improv|increas|rais|speed)\w*\b)"
    r"[^,.;:!?\n]){0,100}?"
)
_REDUCTION_PREFIX = rf"\b{_REDUCTION_VERB}\b{_FACTOR_OBJECT}\b"
_SOURCE_REDUCTION_FACTORS = tuple(
    re.compile(pattern, re.I)
    for pattern in (
        rf"{_REDUCTION_PREFIX}(?:by\s+(?:(?:up\s+to|around|about|approximately)\s+)?|up\s+to\s+)"
        rf"({_FACTOR_SERIES})",
        rf"{_REDUCTION_PREFIX}by\s+(?:a\s+)?factor\s+of\s+({_FACTOR_NUMBER})\b",
        rf"(?<![\w./])({_FACTOR_NUMBER}){_FACTOR_SUFFIX}\s+(?:smaller|lower|less)\b",
        rf"(?<![\w./])({_FACTOR_SERIES})\s+(?:(?!(?:and|or|while|than)\b)[A-Za-z]+(?:-[A-Za-z]+)?[ \t]+){{0,3}}"
        r"(?:reduction|decrease|shrinkage|compression|savings?)\b",
        # 并列的加速倍数与降低倍数有时都省略乘号。孤立的 by 1.7 也可能是绝对差值。
        rf"\b(?:speed(?:s|ing)?|sped)\s+up\b{_FACTOR_OBJECT}\bby\s+{_FACTOR_NUMBER}(?:\s*{_FACTOR_SIGN})?\s+and\s+"
        rf"{_REDUCTION_PREFIX}by\s+({_FACTOR_NUMBER})(?=\s*(?:[,;!?)]|\.(?![0-9])|$))",
    )
)
_ZH_REDUCTION = r"(?:降低|下降|减少|缩减|压缩|缩小|节省)"
_ZH_FACTOR = rf"{_FACTOR_NUMBER}\s*(?:倍|{_TRAILING_FACTOR_SIGN})"
_TARGET_REDUCTION_FACTORS = (
    re.compile(
        rf"(?:降[至到]|{_ZH_REDUCTION}(?:了|至|到|为)?)\s*"
        rf"(?:(?:大约|约|高达|最高|最多|至多|多达|近|至少|超过)\s*)?"
        rf"({_ZH_FACTOR}(?:\s*(?:和|与|及|或|、)\s*{_ZH_FACTOR})*)"
    ),
    re.compile(rf"(?<![0-9./])({_ZH_FACTOR})\s*的(?:(?!并|且|以及|而)[\w \t-]){{0,24}}?{_ZH_REDUCTION}"),
)
_MALFORMED_RECIPROCAL = re.compile(rf"(?<![A-Za-z0-9_./])1\s*/\s*({_FACTOR_NUMBER})\s*{_TRAILING_FACTOR_SIGN}")


def _source_reduction_values(source: str) -> set[Decimal]:
    source = RICH_TAG.sub("", _URL_RE.sub(" ", source)).translate(_FACTOR_TRANSLATION)
    return {
        Decimal(value)
        for pattern in _SOURCE_REDUCTION_FACTORS
        for m in pattern.finditer(source)
        for value in _FACTOR_VALUE.findall(m[1])
    }


def reduction_factor_problems(source: str, target: str) -> list[str]:
    """拦截倒数后缀的乘号，以及与原文降低倍数对应的中文倍数歧义。"""
    target = RICH_TAG.sub("", _URL_RE.sub(" ", target)).translate(_FACTOR_TRANSLATION)
    malformed = _MALFORMED_RECIPROCAL.search(target)
    reductions = [
        (m[0], _FACTOR_VALUE.findall(m[1]))
        for pattern in _TARGET_REDUCTION_FACTORS
        for m in pattern.finditer(target)
        if not target[: m.start()].rstrip().endswith("/")
    ]
    if not malformed and not reductions:
        return []

    problems = []
    if malformed and malformed[0] not in RICH_TAG.sub("", _URL_RE.sub(" ", source)).translate(_FACTOR_TRANSLATION):
        problems.append(f"译文的倒数「{malformed[0]}」多出倍数符号，请写成「1/{malformed[1]}」")
    if reductions:
        factors = _source_reduction_values(source)
        problems.extend(
            f"译文「{phrase}」未明确降低方向，请按原文写成"
            + "、".join(f"「降至原来的 1/{value}」" for value in matched)
            + "等倒数形式"
            for phrase, values in reductions
            if (matched := [value for value in values if Decimal(value) in factors])
        )
    return problems


_ENGLISH_WORD = re.compile(r"[A-Za-z]{2,}(?:'[A-Za-z]+)?")
_ENGLISH_TOKEN = re.compile(r"\b[A-Za-z]+(?:['’][A-Za-z]+)?\b", re.ASCII)
_PROSE_WORDS = {
    "a", "an", "and", "are", "as", "at", "be", "by", "can", "for", "from", "has", "have", "in", "is", "of",
    "on", "or", "so", "that", "the", "their", "this", "to", "was", "were", "when", "which", "with",
}  # fmt: skip
_NON_PROSE = re.compile(
    r"\b(?:https?://|www\.)[^\s<>()]+|"
    r"(?<![\w./\\])(?:[A-Za-z]:[\\/]|(?:\.{1,2}|~)[\\/])[A-Za-z0-9_.-]+(?:[\\/][A-Za-z0-9_.-]+)*|"
    r"(?<![\w./\\])[A-Za-z0-9_.-]*(?:[\\/][A-Za-z0-9_.-]+){2,}|"
    r"(?<![\w./\\])[A-Za-z0-9_.-]*[\\/][A-Za-z0-9_.-]+\.(?i:csv|html|json|md|pdf|png|py|tex|tsv|txt|xml|ya?ml)\b|"
    r"\[\s*\d+(?:\s*[,;–-]\s*\d+)*\s*\]|"
    r"\([A-Z][A-Za-z'’.-]+(?:\s+(?:et al\.|and [A-Z][A-Za-z'’.-]+)|\s*&\s*[A-Z][A-Za-z'’.-]+)?"
    r",?\s+(?:19|20)\d{2}[a-z]?\)"
)
_LEAKED_COMMON_WORDS = frozenset({
    "algorithms", "approaches", "architectures", "datasets", "equations", "experiments",
    "layers", "lemmas", "methods", "models", "networks", "problems", "properties",
    "representations", "results", "strategies", "structures", "systems", "techniques", "theorems",
})  # fmt: skip
_PROTECTED_ENGLISH_SPAN = re.compile(
    r"`[^`\r\n]+`|（[^（）\r\n]{1,120}）|\([^()\r\n]{1,120}\)|\[[^\[\]\r\n]{1,120}\]|"
    r"“[^“”\r\n]{1,120}”|\"[^\"\r\n]{1,120}\"|‘[^‘’\r\n]{1,120}’|「[^「」\r\n]{1,120}」|『[^『』\r\n]{1,120}』"
)
_LEAKED_WORD_CANDIDATE = re.compile(
    r"(?<![A-Za-z0-9_/\\-])(?<![A-Za-z0-9_]\.)([a-z]{5,})(?![A-Za-z0-9_/\\-])(?!\.[A-Za-z0-9_])"
)
_CHINESE_BOUNDARY_PUNCT = set("，。、；：？！—–….,;:?!")


def _plain_prose(text: str) -> str:
    return _NON_PROSE.sub(" ", _RICH_TAG.sub("", _PLACEHOLDER.sub(" ", text)))


_REFERENCE_TRANSLATION = _FULLWIDTH_DIGITS | str.maketrans("（）．", "().")
_REFERENCE_NUMBER = r"[0-9]+(?:\.[0-9]+)*"
_REFERENCE_VALUE = re.compile(_REFERENCE_NUMBER)
_EQUATION_LABEL = r"(?:\b(?i:eq(?:uation)?s?)\.?|公式|方程|式)\s*"
_EQUATION_REFERENCE = re.compile(
    rf"(?:{_EQUATION_LABEL}|(?<![A-Za-z0-9_]))\(\s*({_REFERENCE_NUMBER})\s*\)"
    rf"|{_EQUATION_LABEL}({_REFERENCE_NUMBER})(?![0-9]|\.[0-9])"
)
_APPENDIX_REFERENCE = re.compile(r"(?:\b(?i:appendix)\s+|附录\s*)([A-Z]|\d+)(?![A-Za-z0-9])")
_ENGLISH_CLAUSE = re.compile(r"\b[A-Za-z][A-Za-z'-]*(?:\s+[A-Za-z][A-Za-z'-]*){5,}\b")
_CODE_PROSE = re.compile(r"(?m)^\s*(?:[$#>]|(?:def|class|import|return|print)\s)|[{}_\x60\\]|==|:=|=>")
_SENTENCE_TAIL = re.compile(r"""[.!?。！？．](?:\s*['"’”»）)\]】」』》}])*\s*$""")
_ABBREVIATION_TAIL = re.compile(r"""\b(?:i\.e\.|e\.g\.|cf\.|(?:figs?|eqs?|refs?)\.)['"’”)\]]*\s*$""", re.I)
_NUMBERED_REFERENCE = re.compile(
    rf"\b(?:fig(?:ure)?s?|tables?|eq(?:uation)?s?)\.?\s*\(?({_REFERENCE_NUMBER})[a-z]?(?!\w|\.\d)",
    re.I,
)
_PAIRED_PUNCTUATION = (("(", ")"), ("[", "]"), ("【", "】"), ("“", "”"), ("「", "」"), ("『", "』"))


def _reference_text(text: str) -> str:
    return RICH_TAG.sub("", _PLACEHOLDER.sub(" ", _URL_RE.sub(" ", text))).translate(_REFERENCE_TRANSLATION)


def _equation_references(text: str) -> set[str]:
    return {m[1] or m[2] for m in _EQUATION_REFERENCE.finditer(text)}


def equation_reference_problems(source: str, target: str) -> list[str]:
    references = _equation_references(_reference_text(source))
    if not references:
        return []
    present = set(_REFERENCE_VALUE.findall(_reference_text(target)))
    return [f"译文遗漏了原文编号 ({number})" for number in sorted(references - present)]


def incomplete_prose_problems(source: str, target: str) -> list[str]:
    """只对长英文完整句检查截断，避免将标点省略或正常续段判为漏译。"""
    original = _plain_prose(source).strip()
    if not _SENTENCE_TAIL.search(original) or _ABBREVIATION_TAIL.search(original):
        return []
    words = _ENGLISH_WORD.findall(original)
    if len(words) < 35 or len(_PROSE_WORDS.intersection(original.lower().split())) < 2:
        return []
    translated = _plain_prose(target).strip()
    if not _HAN.search(translated):
        return []

    ratio = len("".join(translated.split())) / len("".join(original.split()))
    src, dst = map(_reference_text, (source, target))
    dangling = any(dst.count(a) > dst.count(b) and src.count(a) <= src.count(b) for a, b in _PAIRED_PUNCTUATION)
    # 只在编号本身消失时用作证据，允许译文写成「见图 2 和 3」等共享标签形式。
    late_references = {m[1] for m in _NUMBERED_REFERENCE.finditer(src, len(src) // 2)}
    missing_reference = bool(late_references - set(_REFERENCE_VALUE.findall(dst)))
    unfinished = not _SENTENCE_TAIL.search(translated)
    if (
        ratio <= 0.12
        or (unfinished and (ratio <= 0.22 or dangling or missing_reference))
        or (dangling and (ratio <= 0.22 or missing_reference))
    ):
        return ["译文疑似截断或遗漏尾句，请完整翻译至原文结尾"]
    return []


def next_segment_problems(source: str, target: str, next_source: str, next_target: str) -> list[str]:
    """用下一段独有的显式引用或大段复述，定位应拆出重试的当前段。"""
    if not next_source:
        return []
    src, dst, following = map(_reference_text, (source, target, next_source))
    new_numbers = _equation_references(following) - set(_REFERENCE_VALUE.findall(src))
    new_appendices = set(_APPENDIX_REFERENCE.findall(following)) - set(_APPENDIX_REFERENCE.findall(src))
    if new_numbers & _equation_references(dst) or new_appendices.intersection(_APPENDIX_REFERENCE.findall(dst)):
        return ["译文混入了后一段的引用，请仅翻译当前段"]

    original, next_original = (" ".join(view.casefold().split()) for view in (src, following))
    for phrase in _ENGLISH_CLAUSE.findall(" ".join(dst.casefold().split())):
        if len(phrase) >= 30 and phrase in next_original and phrase not in original:
            return ["译文疑似照抄了后一段原文，请仅翻译当前段"]

    current, adjacent = ("".join(_HAN.findall(view)) for view in (dst, _reference_text(next_target)))
    if min(len(current), len(adjacent)) < 16:
        return []
    left, right = (set(_ENGLISH_WORD.findall(view)) - _PROSE_WORDS for view in (original, next_original))
    if len(left & right) * 2 >= min(len(left), len(right)):
        return []
    similarity = SequenceMatcher(None, current, adjacent, autojunk=False)
    shared = similarity.find_longest_match().size
    if (shared >= 20 and shared * 4 >= len(current) * 3) or (
        similarity.quick_ratio() >= 0.8 and similarity.ratio() >= 0.8
    ):
        return ["译文与后一段高度重复，请仅翻译当前段"]
    return []


def _leaked_watch_words(translated_terms: Mapping[str, str] | None) -> frozenset[str]:
    del translated_terms
    return _LEAKED_COMMON_WORDS


def _unrelated_english(original: str, translated: str) -> bool:
    tokens = _ENGLISH_TOKEN.findall(original)
    words = {word.lower() for word in tokens}
    return (
        len(tokens) >= 3
        and bool(_PROSE_WORDS & words)
        and any(word.islower() and word not in _PROSE_WORDS for word in tokens)
        and not _CODE_PROSE.search(original)
        and len(words.intersection(_ENGLISH_TOKEN.findall(translated.lower()))) * 3 < len(words)
    )


def _leaked_english_words(
    original: str, translated: str, *, translated_terms: Mapping[str, str] | None = None
) -> list[str]:
    """检测孤立夹杂在中文句子中的纯小写普通英文漏译词（对专名/代码/缩写/括号注释保持 0 误报）。"""
    if len(_HAN.findall(translated)) < 4:
        return []
    source_lower_words = set(_LEAKED_WORD_CANDIDATE.findall(original))
    watch = _leaked_watch_words(translated_terms) & source_lower_words
    if not watch:
        return []
    cleaned = _PROTECTED_ENGLISH_SPAN.sub(" ", translated)
    leaked: list[str] = []
    for match in _LEAKED_WORD_CANDIDATE.finditer(cleaned):
        word = match.group(1)
        if word not in watch:
            continue
        left = match.start()
        if left > 0 and cleaned[left - 1] in (" ", "\t", "\u00a0"):
            left -= 1
        right = match.end()
        if right < len(cleaned) and cleaned[right] in (" ", "\t", "\u00a0"):
            right += 1
        before = cleaned[left - 1] if left > 0 else ""
        after = cleaned[right] if right < len(cleaned) else ""
        before_han = bool(before and _HAN.fullmatch(before))
        after_han = bool(after and _HAN.fullmatch(after))
        before_ok = before_han or not before or before in _CHINESE_BOUNDARY_PUNCT
        after_ok = after_han or not after or after in _CHINESE_BOUNDARY_PUNCT
        if (before_han or after_han) and before_ok and after_ok and word not in leaked:
            leaked.append(word)
    return leaked


_BIB_NOTE = re.compile(r"^\s*(?:<sup>\s*(\d+)\s*</sup>|(\d+)(?:[.)]\s*|\s+))\s*")
_BIB_SIGNAL = re.compile(
    r"^(?:(?:see(?:\s+(?:also|generally))?|compare|accord|contra|but\s+see|(?:but\s+)?cf\.)"
    r"(?:\s*,\s*e\.g\.)?|e\.g\.)(?=[,\s]|$)[,\s]*",
    re.I,
)
_BIB_HAN_PREFIX = re.compile(rf"^(?:\s|[，、：,:])*{_HAN.pattern}(?:{_HAN.pattern}|\s|[，、：,:])*")
_BIB_PAIRS = {"(": ")", '"': '"', "'": "'", "“": "”", "‘": "’", "「": "」", "『": "』", "《": "》"}
_BIB_HAN_AUTHOR = re.compile(rf"^{_HAN.pattern}+(?:[· ]{_HAN.pattern}+)*\s*[:,：]\s*")
_BIB_HAN_SIGNAL = re.compile(r"^(?:例如参见|另可参见|参见|另见|但见|可见|见|比较|对照|参照)\s*[,：:、]?\s*")
_BIB_INSTITUTION = re.compile(
    r"\b(?:agency|association|bank|commission|council|department|foundation|government|institute|ministry|"
    r"organisation|organization|parliament|secretariat)\b",
    re.I,
)
_BIB_TEXT_TRANSLATION = _REFERENCE_TRANSLATION | str.maketrans("，。", ",.")
_BIB_QUOTE_TRANSLATION = str.maketrans("‘’“”「」『』", '\'\'""""""')
_BIB_WORD = re.compile(r"[^\W\d_]+")
_BIB_YEAR = r"(?<!\d)(?:1[0-9]{3}|20[0-9]{2})(?!\d)"
_BIB_PUBLICATION = re.compile(rf"\((?:[A-Za-z]{{3,9}}\.?\s+\d{{1,2}},\s+)?({_BIB_YEAR})[a-z]?(?:\s*年)?\)")
_BIB_JOURNAL = re.compile(
    r""",["”’'」』]?\s*\d+(?:\s*\(\d+\))?\s+[A-Z][^\W\d_]*(?:[ .&’'\-–]+[^\W\d_]+)*\.?"""
    r"(?:\s+\d+(?:\s*[,–-]\s*\d+)*)?\s*$"
)
_BIB_PAGES = r"\d+(?:\s*[-–]\s*\d+)?"
_BIB_URL = re.compile(
    r"https?://[^\s<>()、，。；;,]+"
    r"(?:(?<=-)\s+[\w%.-]+[./?][^\s<>()、，。；;,]*|(?<=[?&])\s+[\w.%-]+=[^\s<>()、，。；;,]+)*",
    re.I,
)
_BIB_LOCATOR = re.compile(
    rf"(?:\s*,\s*|\s+)(?:{_BIB_URL.pattern}|(?:doi:\s*)?10\.\d{{4,9}}/\S+|(?:(?:at|pp?\.?)\s+)?{_BIB_PAGES})",
    re.I,
)
_BIB_CROSSREF = re.compile(
    rf"(?:(?:supra|infra)\s+note\s+\d+(?:,?\s+at\s+{_BIB_PAGES})?|(?:id|ibid)\.(?:\s+at\s+{_BIB_PAGES})?)"
    r"(?=\s|[.,(]|$)",
    re.I,
)
_BIB_COMMENTARY = re.compile(
    r"(?:[,(]\s*|\.\s+)(?:however\b|(?:who|which)\s+(?:argues?|claims?|contends?)\s+that\b|"
    r"(?:arguing|noting|observing|holding|claiming|stating)\s+that\b)",
    re.I,
)


class _BibliographyEntry(NamedTuple):
    reference: str
    commentary: str
    signal: str


def _bibliography_parts(text: str) -> tuple[str, list[str]]:
    view = _SCRIPT_STYLES.sub("", text).translate(_BIB_TEXT_TRANSLATION)
    note = ""
    if marker := _BIB_NOTE.match(view):
        note = marker[1] or marker[2]
        view = view[marker.end() :]
    view = _RICH_TAG.sub("", view)
    parts: list[str] = []
    pending: list[str] = []
    start = 0
    for i, char in enumerate(view):
        # 姓氏和题名中的撇号不算引号，且题名引号内的括号、分号不参与切分。
        if char in "'’" and i and view[i - 1].isalnum() and view[i + 1 : i + 2].isalnum():
            continue
        if pending and char == pending[-1]:
            pending.pop()
        elif pending and pending[-1] != ")":
            continue
        elif char in _BIB_PAIRS:
            if char != "'" or not (i and view[i - 1].isalnum()):
                pending.append(_BIB_PAIRS[char])
        elif char == ")":
            return note, []
        elif char in ";；" and not pending:
            parts.append(view[start:i].strip())
            start = i + 1
    if pending:
        return note, []
    parts.append(view[start:].strip())
    return note, parts


def _bibliography_author(text: str) -> bool:
    words = _BIB_WORD.findall(text)
    names = [word for word in words if word.casefold() not in _PROSE_WORDS]
    return (
        1 <= len(words) <= 10
        and bool(names)
        and re.search(r"[^\w\s.&'’\-‐‑–]|[\d_]", text) is None
        and sum(word[0].isupper() for word in names) * 5 >= len(names) * 4
    )


def _bibliography_prefix(text: str, *, localized: bool = False) -> tuple[str, str]:
    if crossref := _BIB_CROSSREF.match(text):
        return text[: crossref.end()], text[crossref.end() :].strip(" .,")
    author, comma, title = text.partition(",")
    han_author = _BIB_HAN_AUTHOR.match(text) if localized else None
    if han_author:
        body = text[han_author.end() :]
    elif comma and _bibliography_author(author):
        body = title.lstrip()
    else:
        return "", text
    title_start = len(text) - len(body)
    if crossref := _BIB_CROSSREF.match(body):
        end = title_start + crossref.end()
        return text[:end], text[end:].strip(" .,")
    journal_end = book_end = 0
    for publication in _BIB_PUBLICATION.finditer(text, title_start):
        title_and_venue = text[title_start : publication.start()].strip()
        if not title_and_venue or _BIB_COMMENTARY.search(title_and_venue):
            continue
        end = publication.end()
        locator = _BIB_LOCATOR.match(text, end)
        if locator:
            end = locator.end()
        if _BIB_JOURNAL.search(title_and_venue):
            journal_end = end
            break
        if book_end:
            continue
        words = [word for word in _BIB_WORD.findall(title_and_venue) if word.casefold() not in _PROSE_WORDS]
        # 机构题名、书名号和出版年份后的网址都能独立于英文标题大小写确认书目。
        linked = locator is not None and _BIB_URL.search(locator[0]) is not None
        institutional = (
            _BIB_INSTITUTION.search(author) and len(words) >= 2 and all(word[0].isupper() for word in words[:2])
        )
        localized_title = (
            han_author and title_and_venue.startswith("《") and title_and_venue.rstrip(", ").endswith("》")
        )
        english_title = (
            words
            and sum(word[0].isupper() for word in words) * 5 >= len(words) * 4
            and not re.search(r"\b(?:[a-z]+\s+){3}[a-z]+\b", title_and_venue)
        )
        if linked or institutional or localized_title or english_title:
            book_end = end
    if end := journal_end or book_end:
        return text[:end], text[end:].strip(" .,")
    return "", text


def _bibliography_entries(parts: list[str], *, target: bool = False) -> list[_BibliographyEntry]:
    entries: list[_BibliographyEntry] = []
    for part in parts:
        han = _BIB_HAN_PREFIX.match(part) if target else None
        start = han.end() if han else 0
        if english := _BIB_SIGNAL.match(part[start:]):
            start += english.end()
        reference, commentary = _bibliography_prefix(part[start:])
        if target and not reference:
            signal = _BIB_HAN_SIGNAL.match(part)
            start = signal.end() if signal else 0
            reference, commentary = _bibliography_prefix(part[start:], localized=True)
        if reference:
            entries.append(_BibliographyEntry(reference, commentary, part[:start]))
        elif not entries:
            return []
        elif part:
            previous = entries[-1]
            entries[-1] = previous._replace(commentary="；".join(filter(None, (previous.commentary, part))))
    return entries


def _bibliography_url(reference: str) -> str:
    url = _BIB_URL.search(reference)
    return "".join(url[0].split()).rstrip(".,") if url else ""


def _bibliography_key(reference: str) -> str:
    normalized = _BIB_URL.sub(lambda m: "".join(m[0].split()), reference)
    view = " ".join(normalized.translate(_BIB_QUOTE_TRANSLATION).casefold().split())
    return re.sub(r"\s*([,()])\s*", r"\1", view)


def _bibliography_problems(source: str, target: str, translated_terms: Mapping[str, str] | None) -> list[str] | None:
    source_note, source_parts = _bibliography_parts(source)
    entries = _bibliography_entries(source_parts)
    if not entries:
        return None
    target_note, target_parts = _bibliography_parts(target)
    if source_note and source_note != target_note:
        return ["译文遗漏或改变了书目前导脚注号"]
    translated = _bibliography_entries(target_parts, target=True)
    paired = len(entries) == len(translated)
    if not paired and len(entries) != len(target_parts):
        return ["译文书目条目数量与原文不一致"]

    # 可证明原样保留的部分才豁免照抄检查，书目之外的评述仍走正文守卫。
    keys = [_bibliography_key(entry.reference) for entry in entries]
    authors = [key.partition(",")[0] for key in keys]
    urls = [_bibliography_url(entry.reference) for entry in entries]
    retained = paired
    for i, entry in enumerate(entries):
        candidate = translated[i] if paired else None
        part = candidate.reference if candidate else target_parts[i]
        years = _BIB_PUBLICATION.findall(entry.reference)
        if candidate:
            same_years = years == _BIB_PUBLICATION.findall(candidate.reference)
        else:
            same_years = Counter(years) <= Counter(re.findall(_BIB_YEAR, part))
        if not same_years:
            return ["译文书目出版年份或条目顺序与原文不一致"]
        han_prefix = _BIB_HAN_PREFIX.match(part) if candidate is None else None
        if entry.signal:
            signal = candidate.signal if candidate else han_prefix[0] if han_prefix else ""
            if not _BIB_HAN_PREFIX.fullmatch(signal) or (not candidate and _BIB_SIGNAL.match(part[len(signal) :])):
                return ["译文书目遗漏了中文引注引导语"]
        key = _bibliography_key(part[han_prefix.end() :] if han_prefix else part)
        author = key.partition(",")[0]
        url = _bibliography_url(part)
        if (
            (key != keys[i] and key in keys)
            or (author != authors[i] and author in authors)
            or (url and url != urls[i] and url in urls)
        ):
            return ["译文书目条目顺序与原文不一致"]
        if candidate is None:
            continue
        retained &= key == keys[i]
        if entry.commentary:
            if not candidate.commentary:
                return ["译文遗漏了书目外的评述"]
            original_words = _ENGLISH_WORD.findall(entry.commentary.lower())
            if original_words and (
                not _HAN.search(candidate.commentary)
                or original_words == _ENGLISH_WORD.findall(candidate.commentary.lower())
            ):
                return ["译文疑似照抄书目外的评述"]
            if problems := prose_problems(entry.commentary, candidate.commentary, translated_terms=translated_terms):
                return problems
        elif candidate.commentary:
            return ["译文书目夹杂原文没有的评述"]
    return [] if retained else None


def prose_problems(
    source: str, target: str, *, translated_terms: Mapping[str, str] | None = None, role: BlockType | None = None
) -> list[str]:
    """只对足够明确的英文正文应用低误报筛查。"""
    original = _plain_prose(source)
    tokens = _ENGLISH_WORD.findall(original)
    words = [word.lower() for word in tokens]
    letters = sum(map(len, words))
    source_han = len(_HAN.findall(original))
    translated = _plain_prose(target)
    han = len(_HAN.findall(translated))
    content_words = [word for word in tokens if word.lower() not in _PROSE_WORDS]
    # 专名、引用和代码经常保留英文；短正文只在没有汉字且几乎没保留原文措辞时打回。
    if not han and not source_han and _unrelated_english(original, translated):
        return ["译文没有汉字且与原文措辞不符，疑似错段或未翻译"]
    if role in (BlockType.FOOTNOTE, BlockType.REFERENCE):
        bibliography = _bibliography_problems(source, target, translated_terms)
        if bibliography is not None:
            return bibliography
    if source_han * 5 < max(len(words), 1) and (
        leaked := _leaked_english_words(original, translated, translated_terms=translated_terms)
    ):
        return [f"译文夹杂未翻译的英文普通词：{', '.join(leaked)}，请译为中文"]
    if len(words) < 8 or letters < 35 or source_han * 5 >= len(words) or len(_PROSE_WORDS.intersection(words)) < 2:
        return []
    # 短标题常用实词首字母大写，配置名与这类标题都可能沿用原文。
    if (
        len(words) <= 14
        and content_words
        and sum(word[0].isupper() for word in content_words) * 4 >= len(content_words) * 3
    ):
        return []
    english = _ENGLISH_WORD.findall(translated.lower())
    if han <= max(2, len(words) // 10):
        similarity = SequenceMatcher(None, words, english)
        if similarity.quick_ratio() >= 0.85 and similarity.ratio() >= 0.85:
            return ["疑似未翻译（照抄原文）"]
    # 忽略简短的中文引导语时，要求后面保留了完整的英文词序列。
    if 0 < han <= 4 and english == words and not _HAN.search(re.split(r"[A-Za-z]", translated, maxsplit=1)[-1]):
        return ["疑似未翻译（照抄原文）"]
    if len(words) >= 20 and letters >= 90:
        visible = sum(c.isalnum() for c in translated)
        if visible < max(6, letters * 0.055):
            return ["译文严重缩水，疑似漏译"]
        if visible > letters * 2.2:
            return ["译文长度异常暴涨，疑似复读"]
    if han >= 24 and re.fullmatch(r"(.{12,}?)\1{3,}", "".join(translated.split())):
        return ["译文疑似复读"]
    return []
