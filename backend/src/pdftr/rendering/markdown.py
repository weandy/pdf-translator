"""逐段阅读的 Markdown 序列化与含图 ZIP 导出。"""

import re
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from urllib.parse import quote
from zipfile import ZIP_STORED, ZipFile

from pdftr.domain.ids import ARTIFACT_BLOCK_ID
from pdftr.domain.reflow import FlowContent, FlowNode, MediaNode, PageGap, TextNode
from pdftr.domain.zip_names import markdown_filename
from pdftr.rendering.artifacts import pdf_destination
from pdftr.rendering.export import ExportMode
from pdftr.rendering.flow_text import RICH_TOKEN, FlowSide, caption_number, compact_text, visible_stream
from pdftr.rendering.links import FlowLink, allowed_uri

_BACKTICKS = re.compile(r"\x60+")
CropProvider = Callable[[MediaNode], Path | None]


def _quote(text: str) -> str:
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    return "\n".join(f"> {line}" if line else ">" for line in lines)


def _as_inline(raw: str, formulas: Mapping[str, str], stack: list[str], bold_number: bool) -> str:
    out: list[str] = []
    emitted: list[str] = []

    def emit(text: str) -> None:
        nonlocal emitted
        if not text:
            return
        active = [tag for tag in stack if tag != "b" or not bold_number]
        same = 0
        while same < min(len(emitted), len(active)) and emitted[same] == active[same]:
            same += 1
        out.extend(f"</{tag}>" for tag in reversed(emitted[same:]))
        out.extend(f"<{tag}>" for tag in active[same:])
        out.append(text)
        emitted = active

    def literal(text: str) -> str:
        return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    pos = 0
    for token in RICH_TOKEN.finditer(raw):
        emit(literal(raw[pos : token.start()]))
        pos = token.end()
        name = token[0][1:-1]
        if name.endswith("/"):
            key = name[:-1]
            emit("$" + formulas[key] + "$" if formulas.get(key) else literal(token[0]))
        elif name.startswith("/"):
            name = name[1:]
            if name in stack:
                stack.pop(len(stack) - 1 - stack[::-1].index(name))
        else:
            stack.append(name)
    emit(literal(raw[pos:]))
    out.extend(f"</{tag}>" for tag in reversed(emitted))
    return "".join(out)


def _inline(
    raw: str, formulas: Mapping[str, str], side: FlowSide, links: Sequence[FlowLink], *, caption: bool = False
) -> str:
    number = caption_number(raw) if caption else ""
    external = [link for link in links if link.side == side and link.uri and allowed_uri(link.uri)]
    stack: list[str] = []
    if not number and not external:
        return _as_inline(raw, formulas, stack, False).strip()

    stream = visible_stream(raw, positions=True)
    cp = len(compact_text(number))
    caption_end = stream.positions[cp - 1] + 1 if cp else 0

    def fragment(lo: int, hi: int) -> str:
        if hi <= lo:
            return ""
        if lo < caption_end:
            split = min(hi, caption_end)
            prefix = _as_inline(raw[lo:split], formulas, stack, True).lstrip()
            return (f"**{prefix}**" if prefix else "") + _as_inline(raw[split:hi], formulas, stack, False)
        return _as_inline(raw[lo:hi], formulas, stack, False)

    chunks: list[str] = []
    pos = 0
    for link in external:
        if not stream.valid_range(link.from_cp, link.to_cp) or link.uri is None:
            continue
        lo, hi = stream.positions[link.from_cp], stream.positions[link.to_cp - 1] + 1
        if lo < pos:
            continue
        chunks.append(fragment(pos, lo))
        label = fragment(lo, hi).replace("[", r"\[").replace("]", r"\]")
        uri = quote(link.uri, safe=":/?#@!$&'*+,;=%-._~")
        chunks.append(f"[{label}]({uri})")
        pos = hi
    chunks.append(fragment(pos, len(raw)))
    return "".join(chunks).strip()


def _text(node: TextNode, mode: ExportMode, links: Sequence[FlowLink]) -> str:
    target = node.target
    pair = target is not None and mode == "dual" and bool(node.source.strip())
    primary = _inline(
        target if target is not None else node.source,
        node.formula_values,
        "target" if target is not None else "source",
        links,
        caption=node.role == "caption",
    )
    source = _inline(node.source, node.formula_values, "source", links) if pair else ""
    if node.role in ("title", "heading"):
        primary = f"{'#' * ((node.level or 0) + 1)} {' '.join(primary.splitlines())}"
    if node.role == "reference":

        def indent(text: str, first: str) -> str:
            lines = text.split("\n")
            return "\n".join([f"{first}{lines[0]}", *(f"  {line}" if line else "" for line in lines[1:])])

        return f"{indent(primary, '- ')}\n\n{indent(source, '  ')}" if pair else indent(primary, "- ")
    if node.role == "footnote":
        return f"{_quote(primary)}\n>\n{_quote(source)}" if pair else _quote(primary)
    return f"{primary}\n\n{_quote(source)}" if pair else primary


def _media(node: MediaNode, asset: Callable[[MediaNode], str | None]) -> str:
    if node.latex:
        latex = node.latex
        if (latex.startswith("$$") and latex.endswith("$$")) or (latex.startswith(r"\[") and latex.endswith(r"\]")):
            latex = latex[2:-2].strip()
        if node.formula_number:
            number = node.formula_number
            tag = rf"\tag{{{number[1:-1]}}}" if number.startswith("(") else rf"\tag*{{{number}}}"
            latex = f"{latex}\n{tag}"
        return f"$$\n{latex}\n$$"
    if node.raw_text:
        code = node.raw_text
        fence = chr(96) * max(3, max((len(m[0]) + 1 for m in _BACKTICKS.finditer(code)), default=0))
        return f"{fence}\n{code}\n{fence}"
    label = {"figure": "图", "table": "表", "formula": "公式", "code": "代码"}[node.media_type]
    place = f"{label}，原 PDF 第 {node.block.page + 1} 页"
    return f"![{place}]({path})" if (path := asset(node)) else f"[{place}]"


def serialize_markdown(
    flow: FlowContent | None,
    mode: ExportMode,
    links: Mapping[str, Sequence[FlowLink]],
    asset: Callable[[MediaNode], str | None] | None = None,
) -> str:
    chunks: list[str] = []

    def text(node: TextNode) -> str:
        return _text(node, mode, links.get(node.id, ()))

    def visit(node: FlowNode) -> None:
        if isinstance(node, TextNode):
            chunks.append(text(node))
        elif isinstance(node, MediaNode):
            chunks.extend(text(child) for child in node.before)
            chunks.append(_media(node, asset or (lambda _: None)))
            chunks.extend(text(child) for child in node.after)
        elif isinstance(node, PageGap):
            reason = {
                "not_published": "未发布",
                "missing_layout": "缺少版面",
                "unreadable": "无法读取",
                "empty": "无可显示内容",
            }[node.reason]
            chunks.append(f"[原 PDF 第 {node.page + 1} 页，{reason}]")

    if flow is not None:
        for node in (*flow.front_matter, *flow.nodes):
            visit(node)
    return "\n\n".join(chunk for chunk in chunks if chunk).replace("\r\n", "\n").replace("\r", "\n").rstrip("\n") + "\n"


def export_markdown(
    out: Path,
    flow: FlowContent | None,
    mode: ExportMode,
    links: Mapping[str, Sequence[FlowLink]],
    *,
    name: str,
    crop: CropProvider | None = None,
) -> None:
    with pdf_destination(out) as temp:
        if crop is None:
            temp.write_bytes(serialize_markdown(flow, mode, links).encode("utf-8"))
            return
        with ZipFile(temp, "w", compression=ZIP_STORED) as archive:
            exported: dict[str, str | None] = {}

            def asset(node: MediaNode) -> str | None:
                bid = node.block.id
                if not ARTIFACT_BLOCK_ID.fullmatch(bid):
                    return None
                if bid not in exported:
                    path = crop(node)
                    if path is not None and path.is_file():
                        name = f"assets/{bid}.png"
                        archive.write(path, name)
                        exported[bid] = name
                    else:
                        exported[bid] = None
                return exported[bid]

            markdown = serialize_markdown(flow, mode, links, asset)
            archive.writestr(markdown_filename(name), markdown.encode("utf-8"))
