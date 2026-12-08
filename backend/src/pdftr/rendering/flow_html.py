"""将逐段阅读快照序列化为可离线打开的自包含 HTML。"""

from __future__ import annotations

from base64 import b64encode
from collections import defaultdict
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from hashlib import sha256
from html import escape
from itertools import groupby
from pathlib import Path
from urllib.parse import quote

import pymupdf

from pdftr.domain.ir import OutlineItem
from pdftr.domain.reflow import FlowContent, FlowNode, MediaNode, PageGap, TextNode
from pdftr.rendering.artifacts import pdf_destination
from pdftr.rendering.export import ExportMode, _formula_images
from pdftr.rendering.flow_text import FORMULA, RICH_TOKEN, FlowSide, caption_number, compact_text, visible_stream
from pdftr.rendering.links import FlowLink, allowed_uri
from pdftr.rendering.markdown import CropProvider
from pdftr.rendering.typeset import latex_to_math_spans

_GAP_LABELS = {
    "not_published": "未发布",
    "missing_layout": "缺少版面",
    "unreadable": "无法读取",
    "empty": "无可显示内容",
}
_MEDIA_LABELS = {"figure": "插图", "table": "表格", "formula": "公式", "code": "代码"}


def _asset(suffix: str) -> tuple[str, str]:
    source = Path(__file__).with_suffix(suffix).read_text(encoding="utf-8")
    return source, b64encode(sha256(source.encode("utf-8")).digest()).decode("ascii")


_CSS, _STYLE_HASH = _asset(".css")
_JS, _SCRIPT_HASH = _asset(".js")
# 下载到本地后 HTTP 响应头不再生效，文件自身只放行内嵌图片与这两段静态资源。
_CSP = (
    f"default-src 'none'; base-uri 'none'; form-action 'none'; img-src data:; "
    f"style-src 'sha256-{_STYLE_HASH}'; script-src 'sha256-{_SCRIPT_HASH}'"
)


def _page(node: FlowNode) -> int:
    return node.page if isinstance(node, PageGap) else node.block.page


def _page_label(page: int) -> str:
    return f"P{page + 1:02d}"


def _fragment(anchor: str) -> str:
    return f"#{escape(quote(anchor, safe=''), quote=True)}"


def _plain(raw: str) -> str:
    return " ".join(RICH_TOKEN.sub("", raw).split())


def _image(data: bytes, alt: str, *, inline: bool = False) -> str:
    encoded = b64encode(data).decode("ascii")
    style = ' class="inline-formula"' if inline else ' loading="lazy"'
    return f'<img{style} src="data:image/png;base64,{escape(encoded, quote=True)}" alt="{escape(alt, quote=True)}">'


def _math(latex: str) -> str:
    shown: list[str] = []
    for text, script in latex_to_math_spans(latex):
        tag = script if script in ("sup", "sub") else "i"
        shown.append(f"<{tag}>{escape(text, quote=True)}</{tag}>")
    return '<span class="math-expression">' + "".join(shown) + "</span>"


def _rich_fragment(raw: str, formulas: Mapping[str, str], active: list[str], *, bold_number: bool = False) -> str:
    out: list[str] = []
    opened: list[str] = []

    def emit(markup: str) -> None:
        nonlocal opened
        if not markup:
            return
        # 编号整体加粗时，合并原始富文本已带的粗体。
        tags = [tag for tag in active if tag != "b" or not bold_number]
        same = 0
        while same < min(len(tags), len(opened)) and tags[same] == opened[same]:
            same += 1
        out.extend(f"</{tag}>" for tag in reversed(opened[same:]))
        out.extend(f"<{tag}>" for tag in tags[same:])
        out.append(markup)
        opened = tags

    pos = 0
    for token in RICH_TOKEN.finditer(raw):
        emit(escape(raw[pos : token.start()], quote=True))
        pos = token.end()
        name = token[0][1:-1]
        if name.endswith("/"):
            emit(formulas.get(name[:-1], escape(token[0], quote=True)))
        elif name.startswith("/"):
            name = name[1:]
            if name in active:
                active.pop(len(active) - 1 - active[::-1].index(name))
        else:
            active.append(name)
    emit(escape(raw[pos:], quote=True))
    out.extend(f"</{tag}>" for tag in reversed(opened))
    return "".join(out)


@dataclass(slots=True)
class _Chapter:
    label: str
    page: int
    level: int
    anchor: str
    children: list[_Chapter] = field(default_factory=list)


def _toc(chapters: Sequence[_Chapter]) -> tuple[str, str]:
    if not chapters:
        return "", ""
    roots: list[_Chapter] = []
    parents: list[_Chapter] = []
    options = ['<option value="">跳转章节</option>']
    for chapter in chapters:
        while parents and parents[-1].level >= chapter.level:
            parents.pop()
        (parents[-1].children if parents else roots).append(chapter)
        parents.append(chapter)
        indent = "　" * (len(parents) - 1)
        options.append(
            f'<option value="{_fragment(chapter.anchor)}">'
            f"{indent}{escape(_page_label(chapter.page), quote=True)} {escape(chapter.label, quote=True)}</option>"
        )

    def tree(items: Sequence[_Chapter]) -> str:
        if not items:
            return ""
        entries = [
            f'<li><a href="{_fragment(item.anchor)}">'
            f'<span class="page-badge">{escape(_page_label(item.page), quote=True)}</span>'
            f"<span>{escape(item.label, quote=True)}</span></a>{tree(item.children)}</li>"
            for item in items
        ]
        return "<ul>" + "".join(entries) + "</ul>"

    controls = (
        '<button type="button" id="toc-toggle" aria-controls="contents" aria-expanded="true">目录</button>'
        '<select id="chapter-jump" aria-label="跳转章节">' + "".join(options) + "</select>"
    )
    return controls, f'<nav id="contents" aria-label="章节目录">{tree(roots)}</nav>'


class _Reader:
    def __init__(
        self,
        flow: FlowContent | None,
        mode: ExportMode,
        links: Mapping[str, Sequence[FlowLink]],
        crop: CropProvider | None,
        original: pymupdf.Document | None,
    ) -> None:
        self.nodes = (*flow.front_matter, *flow.nodes) if flow is not None else ()
        self.text_nodes = {node.id: node for node in flow.iter_text()} if flow is not None else {}
        self.pages = {_page(node) for node in self.nodes} | {_page(node) for node in self.text_nodes.values()}
        self.node_ids = {node.id for node in self.nodes} | self.text_nodes.keys()
        self.marked_pages: set[int] = set()
        self.mode = mode
        self.links = links
        self.crop = crop
        self.original = original

    def title(self, title: str) -> str:
        if self.mode == "dual" and title:
            return title
        return (
            " ".join(
                _plain(node.target or node.source) for node in self.text_nodes.values() if node.role == "title"
            ).strip()
            or "论文精读"
        )

    def chapters(self, outline: Sequence[OutlineItem]) -> list[_Chapter]:
        headings: dict[int, list[TextNode]] = defaultdict(list)
        fallback: list[_Chapter] = []
        for node in self.text_nodes.values():
            if node.role == "heading":
                page = node.block.page
                headings[page].append(node)
                fallback.append(_Chapter(_plain(node.target or node.source), page, node.level or 1, f"node-{node.id}"))
        chapters: list[_Chapter] = []
        for item in outline:
            direct = self.text_nodes.get(f"s-{item.segment_id}") if item.segment_id is not None else None
            if direct is None and item.page not in self.pages:
                continue
            node = direct or min(headings[item.page], key=lambda n: abs(n.block.bbox.y0 - item.top), default=None)
            label = item.translated
            if not label:
                if self.mode == "dual":
                    label = item.title
                elif node is not None:
                    label = node.target or node.source
            shown = _plain(label) or f"第 {item.page + 1} 页"
            anchor = f"node-{node.id}" if node is not None else f"page-{item.page}"
            chapters.append(_Chapter(shown, item.page, min(4, max(1, item.level)), anchor))
        return chapters or fallback

    def page_anchor(self, page: int) -> str:
        if page in self.marked_pages:
            return ""
        self.marked_pages.add(page)
        return f'<span class="page-anchor" id="{escape(f"page-{page}", quote=True)}" aria-hidden="true"></span>'

    def link_attrs(self, link: FlowLink) -> str:
        if link.uri is not None:
            if uri := allowed_uri(link.uri):
                return f'href="{escape(uri, quote=True)}" target="_blank" rel="noopener noreferrer"'
        elif link.dest_node_id in self.node_ids:
            return f'href="{_fragment(f"node-{link.dest_node_id}")}"'
        elif link.dest_page in self.pages:
            return f'href="{_fragment(f"page-{link.dest_page}")}"'
        return ""

    def inline(self, node: TextNode, raw: str, side: FlowSide, formulas: Mapping[str, str]) -> str:
        number = caption_number(raw) if node.role == "caption" else ""
        links = self.links.get(node.id, ())
        active: list[str] = []
        if not number and not links:
            return _rich_fragment(raw, formulas, active).strip()

        stream = visible_stream(raw, positions=True)
        cp = len(compact_text(number))
        caption_end = stream.positions[cp - 1] + 1 if cp else 0

        def fragment(lo: int, hi: int) -> str:
            if lo >= caption_end or lo >= hi:
                return _rich_fragment(raw[lo:hi], formulas, active)
            split = min(hi, caption_end)
            prefix = _rich_fragment(raw[lo:split], formulas, active, bold_number=True).lstrip()
            return f"<b>{prefix}</b>" + _rich_fragment(raw[split:hi], formulas, active)

        chunks: list[str] = []
        pos = 0
        for link in sorted(links, key=lambda item: item.from_cp):
            if link.side != side or not stream.valid_range(link.from_cp, link.to_cp):
                continue
            lo, hi = stream.positions[link.from_cp], stream.positions[link.to_cp - 1] + 1
            if lo < pos or not (attrs := self.link_attrs(link)):
                continue
            chunks.append(fragment(pos, lo))
            chunks.append(f'<a class="flow-link" {attrs}>{fragment(lo, hi)}</a>')
            pos = hi
        chunks.append(fragment(pos, len(raw)))
        return "".join(chunks).strip()

    def inline_formulas(self, node: TextNode, *raw: str) -> dict[str, str]:
        keys = {m[1] for text in raw for m in FORMULA.finditer(text)}
        if not keys:
            return {}
        images = _formula_images(self.original, node.segment) if self.original is not None and node.segment else {}
        values = node.formula_values
        return {
            key: _image(images[key][0], values.get(key) or "行内公式", inline=True)
            if key in images
            else _math(values[key])
            for key in keys
            if key in images or values.get(key)
        }

    def text(self, node: TextNode, *, reference: bool = False) -> str:
        target = node.target
        source = node.source if target is None or self.mode == "dual" else ""
        pair = target is not None and bool(source.strip())
        primary = target if target is not None else source
        formulas = self.inline_formulas(node, primary, source if pair else "")
        side: FlowSide = "target" if target is not None else "source"
        level = (node.level or 1) if node.role == "heading" else 0
        tag = "h1" if node.role == "title" else f"h{level + 1}" if level else "p"
        wrap = "li" if reference else "div"
        classes = f"flow-text role-{node.role} level-{level}" + (" paired" if pair else "")
        anchor = self.page_anchor(node.block.page)
        badge = (
            f'<span class="page-badge">{escape(_page_label(node.block.page), quote=True)}</span>' if level == 1 else ""
        )
        first = self.inline(node, primary, side, formulas)
        single = "" if pair else " single"
        lang = ' lang="en"' if side == "source" else ""
        out = [
            f'<{wrap} class="{escape(classes, quote=True)}" id="{escape(f"node-{node.id}", quote=True)}">',
            anchor,
            badge,
            f'<{tag} class="{side}{single}"{lang}>{first}</{tag}>',
        ]
        if pair:
            source_id = escape(f"source-{node.id}", quote=True)
            second = self.inline(node, source, "source", formulas)
            out.extend(
                (
                    f'<{tag} class="source" lang="en" id="{source_id}">{second}</{tag}>',
                    f'<button type="button" class="reveal-source" aria-controls="{source_id}" aria-expanded="false">'
                    "展开原文</button>",
                )
            )
        return "".join(out) + f"</{wrap}>"

    def crop_image(self, node: MediaNode, alt: str) -> str:
        if self.crop is not None and (path := self.crop(node)) is not None:
            with suppress(OSError):
                data = path.read_bytes()
                if data.startswith(b"\x89PNG\r\n\x1a\n"):
                    return _image(data, alt)
        return ""

    def media(self, node: MediaNode) -> str:
        page = node.block.page
        anchor = self.page_anchor(page)
        before = "".join(self.text(child) for child in node.before)
        after = "".join(self.text(child) for child in node.after)
        if node.latex:
            formula = self.crop_image(node, node.latex) or _math(node.latex)
            number = escape(node.formula_number or "", quote=True)
            controls = (
                f'<span class="formula-number">{number}</span>' if number else ""
            ) + f'<button type="button" data-latex="{escape(node.latex, quote=True)}">复制公式</button>'
            content = (
                f'<div class="formula-block"><div class="formula-content">{formula}</div>'
                f'<div class="media-actions">{controls}</div></div>'
            )
        elif node.raw_text:
            content = (
                '<div class="code-block"><button type="button" data-copy-code>复制代码</button>'
                f"<pre><code>{escape(node.raw_text, quote=True)}</code></pre></div>"
            )
        else:
            label = f"原 PDF 第 {page + 1} 页的{_MEDIA_LABELS[node.media_type]}"
            if image := self.crop_image(node, label):
                content = (
                    f'<button type="button" class="zoom" aria-label="{escape(f"{label}，点击放大原件", quote=True)}">'
                    f'{image}<span class="zoom-hint">点击放大原件</span></button>'
                )
            else:
                content = f'<p class="media-placeholder">{escape(label, quote=True)}暂无法显示</p>'
        node_id = escape(f"node-{node.id}", quote=True)
        return f'<div class="flow-media" id="{node_id}">{anchor}{before}{content}{after}</div>'

    def body(self) -> str:
        chunks: list[str] = []
        for references, group in groupby(self.nodes, lambda n: isinstance(n, TextNode) and n.role == "reference"):
            if references:
                items = [self.text(node, reference=True) for node in group if isinstance(node, TextNode)]
                entries = "".join(items)
                chunks.append(
                    '<details class="ref-group"><summary>参考文献 '
                    f'<span class="count-badge">{escape(str(len(items)), quote=True)} 条</span></summary>'
                    '<label class="ref-filter">筛选参考文献 <input type="search" placeholder="输入关键词"></label>'
                    f'<ul class="ref-list">{entries}</ul><p class="ref-empty" hidden>没有匹配的条目</p></details>'
                )
                continue
            for node in group:
                if isinstance(node, TextNode):
                    chunks.append(self.text(node))
                elif isinstance(node, MediaNode):
                    chunks.append(self.media(node))
                else:
                    note = f"原 PDF 第 {node.page + 1} 页，{_GAP_LABELS[node.reason]}"
                    chunks.append(
                        f'<div class="page-gap" id="{escape(f"node-{node.id}", quote=True)}">'
                        f"{self.page_anchor(node.page)}{escape(note, quote=True)}</div>"
                    )
        return "\n".join(chunks) or "<p>暂无可阅读内容。</p>"


_BILINGUAL_TOOLBAR = """\
<div class="view-options" role="group" aria-label="语言显示">
  <button type="button" data-view="dual" aria-pressed="true">中英对照</button>
  <button type="button" data-view="target" aria-pressed="false">仅译文</button>
  <button type="button" data-view="source" aria-pressed="false">仅原文</button>
</div>
<button type="button" id="order-toggle">译文在上 ⇅</button>"""

_COMPARE_SETTING = """\
<label>对照样式
  <select data-setting="compare">
    <option value="card">卡片虚线</option><option value="plain">简洁无框</option>
  </select>
</label>"""


def serialize_html(
    flow: FlowContent | None,
    mode: ExportMode,
    links: Mapping[str, Sequence[FlowLink]],
    crop: CropProvider | None = None,
    *,
    original: pymupdf.Document | None = None,
    title: str = "",
    outline: Sequence[OutlineItem] = (),
) -> str:
    reader = _Reader(flow, mode, links, crop, original)
    toc_controls, toc = _toc(reader.chapters(outline))
    layout = "layout with-toc" if toc else "layout"
    view = "dual" if mode == "dual" else "target"
    language_controls = _BILINGUAL_TOOLBAR if mode == "dual" else ""
    compare_setting = _COMPARE_SETTING if mode == "dual" else ""
    return f"""<!doctype html>
<html lang="zh-CN" data-theme="white" data-size="normal">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="{escape(_CSP, quote=True)}">
<title>{escape(reader.title(title), quote=True)}</title>
<style>{_CSS}</style>
</head>
<body data-view="{view}" data-order="target" data-compare="card">
<header class="toolbar">
  {toc_controls}
  {language_controls}
  <details class="settings">
    <summary>阅读设置 ▾</summary>
    <div class="settings-panel">
      <label>文字大小
        <select data-setting="size">
          <option value="small">小</option><option value="normal" selected>标准</option>
          <option value="large">大</option><option value="extra">特大</option>
        </select>
      </label>
      {compare_setting}
      <label>纸面主题
        <select data-setting="theme">
          <option value="white">原白纸</option><option value="gray">柔灰纸</option><option value="green">护眼绿</option>
          <option value="night">暗夜纸</option><option value="dim">护眼柔纸</option>
        </select>
      </label>
    </div>
  </details>
</header>
<div class="{layout}">
  {toc}
  <main class="reader">
    {reader.body()}
  </main>
</div>
<dialog id="lightbox" aria-label="原图预览">
  <div class="lightbox-content"><button type="button" id="close-lightbox">关闭原图</button><img alt=""></div>
</dialog>
<p id="copy-status" role="status"></p>
<script>{_JS}</script>
</body>
</html>
"""


def export_html(
    original: Path,
    out: Path,
    flow: FlowContent | None,
    mode: ExportMode,
    links: Mapping[str, Sequence[FlowLink]],
    crop: CropProvider,
    *,
    title: str = "",
    outline: Sequence[OutlineItem] = (),
) -> None:
    with pdf_destination(out) as temp, pymupdf.open(original) as source:
        text = serialize_html(flow, mode, links, crop, original=source, title=title, outline=outline)
        temp.write_bytes(text.encode("utf-8"))
