"""用合成文档核验离线精读导出的内容、导航和安全边界。"""

import os
import re
import time
from base64 import b64encode
from hashlib import sha256
from html import escape
from html.parser import HTMLParser
from pathlib import Path
from typing import Literal

import pymupdf

from pdftr.domain.geometry import Rect
from pdftr.domain.ir import Block, BlockStyle, BlockType, FormulaRef, OutlineItem, Segment, SegmentStatus
from pdftr.domain.job import Job
from pdftr.domain.reflow import FlowContent, FlowRole, MediaNode, PageGap, TextNode
from pdftr.domain.zip_names import html_filename
from pdftr.pipeline.usecases import _cleanup_exports, _Export
from pdftr.rendering.flow_html import export_html, serialize_html
from pdftr.rendering.flow_text import compact_text, visible_stream
from pdftr.rendering.links import FlowLink


def _block(bid: str, kind: BlockType = BlockType.TEXT, page: int = 0) -> Block:
    return Block(
        id=bid, page=page, type=kind, bbox=Rect.of((20, 20, 140, 75)), order=0,
        style=BlockStyle(font_size=10), translatable=True,
    )  # fmt: skip


def _text(
    bid: str,
    source: str,
    target: str | None = None,
    *,
    role: FlowRole = "paragraph",
    level: Literal[0, 1, 2, 3, 4] | None = None,
    page: int = 0,
    formulas: dict[str, str] | None = None,
    refs: dict[str, FormulaRef] | None = None,
) -> TextNode:
    segment = Segment(
        id=bid, job_id="synthetic", block_ids=[bid], source=source, target=target,
        status=SegmentStatus.DONE, formulas=formulas or {}, formula_refs=refs or {},
    )  # fmt: skip
    return TextNode(_block(bid, page=page), role, level, segment)


def _target_link(node: TextNode, label: str, **destination) -> FlowLink:
    assert node.target is not None
    first = visible_stream(node.target).compact.index(compact_text(label))
    return FlowLink("target", node.block.id, first, first + len(compact_text(label)), "key", **destination)


class _Tags(HTMLParser):
    def __init__(self, document: str) -> None:
        super().__init__()
        self.tags: list[tuple[str, dict[str, str | None]]] = []
        self.feed(document)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.append((tag, dict(attrs)))


def test_dual_default_and_mono_omits_original_on_every_translated_surface():
    title = _text("title", "Original paper title", "合成论文标题", role="title")
    heading = _text("chapter", "Original chapter title", "第一章", role="heading", level=1)
    body = _text("body", "Original paragraph", "译文<b>强调</b><i>斜体</i><sup>2</sup><sub>3</sub>")
    fallback = _text("untranslated", "Preserved unpaired text")
    content = FlowContent([title], [heading, body, fallback], [0], {})
    outline = [OutlineItem(title=heading.source, level=1, page=0, segment_id="chapter")]

    dual = serialize_html(content, "dual", {}, title="Original document metadata", outline=outline)
    assert '<body data-view="dual" data-order="target" data-compare="card">' in dual
    assert 'class="target">合成论文标题</h1>' in dual
    assert dual.index("合成论文标题") < dual.index("Original paper title")
    assert dual.index("译文<b>强调</b><i>斜体</i><sup>2</sup><sub>3</sub>") < dual.index("Original paragraph")
    assert "中英对照" in dual and "译文在上 ⇅" in dual and "展开原文</button>" in dual

    mono = serialize_html(content, "mono", {}, title="Original document metadata", outline=outline)
    assert "<title>合成论文标题</title>" in mono
    assert "第一章" in mono and "Preserved unpaired text" in mono
    assert "Original " not in mono
    tags = _Tags(mono).tags
    assert {attrs["data-setting"] for tag, attrs in tags if tag == "select" and "data-setting" in attrs} == {
        "size",
        "theme",
    }
    assert not any(
        tag == "button" and ("data-view" in attrs or attrs.get("class") == "reveal-source") for tag, attrs in tags
    )
    assert all(theme in mono for theme in ("原白纸", "柔灰纸", "护眼绿", "暗夜纸", "护眼柔纸", "文字大小"))


def test_html_escapes_untrusted_text_attributes_and_keeps_resources_local():
    probe = '</script><script>" onclick="合成探针</script>'
    body = _text(
        'body" onclick="探针',
        "合成原文 " + probe,
        "过滤链接 安全链接 " + probe + " <m1/>",
        formulas={"m1": "x_1^2 " + probe},
    )
    formula = MediaNode(_block("display", BlockType.FORMULA), latex=probe, formula_number=probe)
    outline = [OutlineItem(title=probe, level=1, page=0, segment_id='body" onclick="探针')]
    allowed = 'https://example.test/?q=" onclick="合成探针&value=<script>'
    links = {
        body.id: [
            _target_link(body, "安全链接", uri=allowed),
            _target_link(body, "过滤链接", uri="javascript:alert(1)"),
        ]
    }
    flow = FlowContent([], [body, formula], [0], {})
    markup = serialize_html(flow, "dual", links, title=probe, outline=outline)
    assert f"<title>{escape(probe, quote=True)}</title>" in markup
    assert f'data-latex="{escape(probe, quote=True)}"' in markup
    assert f'href="{escape(allowed, quote=True)}"' in markup
    assert f'<span class="formula-number">{escape(probe, quote=True)}</span>' in markup
    assert "javascript:alert(1)" not in markup and probe not in markup
    assert "<sub>1</sub><sup>2</sup>" in markup

    tags = _Tags(markup).tags
    assert not any(name.startswith("on") for _, attrs in tags for name in attrs)
    assert [(tag, attrs) for tag, attrs in tags if tag in ("script", "style", "link")] == [
        ("style", {}),
        ("script", {}),
    ]
    (external,) = [attrs for tag, attrs in tags if tag == "a" and attrs.get("target") == "_blank"]
    assert external == {"class": "flow-link", "href": allowed, "target": "_blank", "rel": "noopener noreferrer"}
    csp = next(attrs["content"] for tag, attrs in tags if tag == "meta" and "http-equiv" in attrs)
    assert csp is not None and "default-src 'none'" in csp and "img-src data:" in csp
    for tag in ("script", "style"):
        (asset,) = re.findall(rf"<{tag}>(.*?)</{tag}>", markup, re.S)
        digest = b64encode(sha256(asset.encode("utf-8")).digest()).decode("ascii")
        assert f"{tag}-src 'sha256-{digest}'" in csp
        assert not re.search(r"https?://|@import|url\s*\(", asset, re.I)


def test_heading_tree_internal_links_and_contiguous_reference_groups():
    heading = _text("chapter", "Chapter", "第一章", role="heading", level=1)
    subsection = _text("section", "Section", "第一节", role="heading", level=2)
    body = _text("body", "Read references.", "看<b>引用与缺页</b>。")
    reference = _text("ref", "[1] First author", "[1] 第一位作者", role="reference")
    more = _text("ref2", "[2] Second author", "[2] 第二位作者", role="reference")
    later = _text("ref3", "[3] Independent entry", role="reference", page=2)
    links = {body.id: [
        _target_link(body, "引用", dest_node_id=reference.id),
        _target_link(body, "缺页", dest_page=1),
    ]}  # fmt: skip
    flow = FlowContent(
        [], [heading, subsection, body, reference, more, PageGap(1, "missing_layout"), later], [0, 2], {}
    )
    html = serialize_html(flow, "dual", links)
    assert '<nav id="contents" aria-label="章节目录"><ul><li><a href="#node-s-chapter">' in html
    assert '<span class="page-badge">P01</span><span>第一章</span></a><ul><li><a href="#node-s-section">' in html
    assert '<option value="#node-s-section">　P01 第一节</option>' in html
    assert 'class="flow-link" href="#node-s-ref"><b>引用</b></a>' in html
    assert 'class="flow-link" href="#page-1"><b>缺页</b></a>' in html
    assert 'id="node-s-ref"' in html and 'id="page-1"' in html and html.count('id="page-0"') == 1
    assert "原 PDF 第 2 页，缺少版面" in html
    assert html.count('<details class="ref-group">') == html.count('type="search"') == 2
    assert '<span class="count-badge">2 条</span>' in html and '<span class="count-badge">1 条</span>' in html
    assert "筛选参考文献" in html and "没有匹配的条目" in html

    outline = [
        OutlineItem(title="Preferred bookmark", translated="PDF 书签", level=1, page=0, segment_id="section"),
        OutlineItem(title="Page bookmark", translated="缺页书签", level=2, page=1),
    ]
    outlined = serialize_html(flow, "dual", links, outline=outline)
    assert '<option value="#node-s-section">P01 PDF 书签</option>' in outlined
    assert '<option value="#page-1">　P02 缺页书签</option>' in outlined
    assert '<option value="#node-s-chapter">' not in outlined


def test_html_export_embeds_pngs_captions_equations_and_code(tmp_path: Path):
    original = tmp_path / "source.pdf"
    out = tmp_path / "exports" / "reading.html"
    png = tmp_path / "crop.png"
    with pymupdf.open() as doc:
        page = doc.new_page(width=160, height=100)
        page.insert_text((26, 50), "x+2")
        png.write_bytes(page.get_pixmap().tobytes("png"))
        doc.save(original)
    inline = _text(
        "inline", "Synthetic <m1/> and <m2/>.", "行内公式 <m1/> 和 <m2/>。",
        formulas={"m1": "x+2", "m2": "z_2^3"},
        refs={"m1": FormulaRef(page=0, bbox=Rect.of((24, 38, 49, 53)))},
    )  # fmt: skip
    figure = MediaNode(
        _block("figure", BlockType.FIGURE),
        before=[_text("caption", "Fig. 1. Before", "<b>图 1.</b> 上方图注", role="caption")],
        after=[_text("note", "After the figure", "下方图注", role="caption")],
    )
    formula = MediaNode(_block("equation", BlockType.FORMULA), latex=r"\alpha_2", formula_number="(7)")
    fallback = MediaNode(_block("fallback", BlockType.FORMULA), latex="a_2^3", formula_number="(8)")
    code = MediaNode(_block("code", BlockType.CODE), raw_text='if a < 2:\n    print("value")')
    table = MediaNode(_block("missing", BlockType.TABLE))
    flow = FlowContent([], [inline, figure, formula, fallback, code, table], [0], {})

    def crop(node: MediaNode) -> Path:
        return png if node is figure or node is formula else tmp_path / "missing.png"

    export_html(original, out, flow, "dual", {}, crop)
    markup = out.read_bytes().decode("utf-8")
    assert markup.startswith("<!doctype html>") and not list(out.parent.glob("*.part"))
    data_uri = "data:image/png;base64," + b64encode(png.read_bytes()).decode("ascii")
    images = [attrs for tag, attrs in _Tags(markup).tags if tag == "img" and "src" in attrs]
    assert all((image["src"] or "").startswith("data:image/png;base64,iVBOR") for image in images)
    assert len([image for image in images if image.get("class") == "inline-formula" and image["alt"] == "x+2"]) == 2
    assert len([image for image in images if image["src"] == data_uri]) == 2
    assert "<i>z</i><sub>2</sub><sup>3</sup>" in markup and "<i>a</i><sub>2</sub><sup>3</sup>" in markup
    assert '<span class="formula-number">(7)</span>' in markup and 'data-latex="\\alpha_2"' in markup
    assert f"<pre><code>{escape(code.raw_text or '', quote=True)}</code></pre>" in markup
    assert "复制公式" in markup and "复制代码" in markup and 'id="lightbox"' in markup
    assert markup.index("<b>图 1.</b> 上方图注") < markup.index(data_uri) < markup.index("下方图注")
    assert "<b>Fig. 1.</b> Before" in markup and "点击放大原件" in markup
    assert "原 PDF 第 1 页的表格暂无法显示" in markup


def test_html_filename_sanitizes_devices_and_clips_utf8():
    assert html_filename("CON.pdf") == "_CON_精读.html"
    assert html_filename("LPT².pdf", bilingual=False) == "_LPT2_仅译文.html"
    assert html_filename(" .pdf") == "document_精读.html"
    assert html_filename('示例/表:"1"?.PDF', bilingual=False) == "示例_表__1___仅译文.html"
    clipped = html_filename("合成论文" * 80 + ".pdf", bilingual=False)
    assert clipped.endswith("_仅译文.html") and len(clipped.encode("utf-8")) <= 80


def test_cleanup_preserves_html_sidecars_with_published_file(tmp_path: Path):
    current = tmp_path / "dual-right-current.pdf"
    html = tmp_path / "html-dual-synthetic.html"
    html.write_text("<!doctype html>", encoding="utf-8")
    valid = html.with_suffix(".meta.json")
    old_orphan = tmp_path / "html-dual-orphan.meta.json"
    fresh_orphan = tmp_path / "html-dual-new.meta.json"
    for meta in (valid, old_orphan, fresh_orphan):
        meta.write_text("{}", encoding="utf-8")
    old = time.time() - 901
    for meta in (valid, old_orphan):
        os.utime(meta, (old, old))

    job = Job(id="synthetic", filename="synthetic.pdf")
    _cleanup_exports(_Export(job, "dual", "right", [], current, "current", "pdf"))
    assert valid.is_file() and fresh_orphan.is_file()
    assert not old_orphan.exists()
