"""验证纯 Markdown 与含图 ZIP 的单一序列化规则。"""

from zipfile import ZIP_STORED, ZipFile

from pdftr.domain.geometry import Rect
from pdftr.domain.ir import Block, BlockStyle, BlockType, Segment, SegmentStatus
from pdftr.domain.reflow import FlowContent, MediaNode, TextNode
from pdftr.domain.zip_names import markdown_filename
from pdftr.rendering.flow_text import visible_stream
from pdftr.rendering.links import FlowLink
from pdftr.rendering.markdown import export_markdown, serialize_markdown


def block(bid, kind=BlockType.TEXT):
    return Block(
        id=bid, page=0, type=kind, bbox=Rect.of((0, 0, 120, 100)), order=0,
        style=BlockStyle(font_size=10), translatable=True,
    )  # fmt: skip


def node(role, source, target, *, level=None, formulas=None, status=SegmentStatus.DONE):
    return TextNode(
        block(role), role, level,
        Segment(id=role, job_id="x", block_ids=[role], source=source, target=target, status=status,
                formulas=formulas or {}),
    )  # fmt: skip


def test_bilingual_translation_first_for_every_paired_markdown_role():
    title = node("title", "Source title", "译文标题", level=0)
    heading = node("heading", "Subsection", "章节", level=2)
    body = node("paragraph", "Read manual\r\n\r\nSee [1] <m1/>", "读取手册 <m1/> [1]", formulas={"m1": r"x^2"})
    footnote = node("footnote", "Source note", "脚注")
    reference = node("reference", "[1] Author", "作者")
    unchanged = TextNode(block("b-ref"), "reference", raw_text="Same reference")
    failed = TextNode(block("failed"), "paragraph", segment=Segment(
        id="failed", job_id="x", block_ids=["failed"], source="Source retained",
        target="Ignored failed result", status=SegmentStatus.FAILED,
    ))  # fmt: skip
    figure = MediaNode(block("figure-1", BlockType.FIGURE), after=[
        node("caption", "Fig. 1. Caption", "<b>图 1.</b> 合成图"),
    ])  # fmt: skip
    equation = MediaNode(block("equation", BlockType.FORMULA), latex=r"x=1", formula_number="(2)")
    backticks = chr(96) * 3
    code = MediaNode(block("code", BlockType.CODE), raw_text=f"a = '{backticks}'\n  print(a)")
    flow = FlowContent(
        [title], [heading, body, footnote, reference, unchanged, failed, figure, equation, code], [0], {}
    )
    cp = visible_stream(body.source).compact
    start = cp.index("manual")
    links = {body.id: [
        FlowLink("source", body.block.id, start, start+6, "x", uri="https://example.test/path(资料)"),
        FlowLink("source", body.block.id, cp.index("[1]"), cp.index("[1]")+3, "x", dest_node_id=reference.id),
    ]}  # fmt: skip
    text = serialize_markdown(flow, "dual", links)
    assert text.startswith("# 译文标题\n\n> Source title\n\n### 章节\n\n> Subsection")
    assert (
        "读取手册 $x^2$ [1]\n\n> Read [manual](https://example.test/path%28%E8%B5%84%E6%96%99%29)"
        "\n>\n> See [1] $x^2$" in text
    )
    assert "> 脚注\n>\n> Source note" in text
    assert "- 作者\n\n  [1] Author\n\n- Same reference" in text
    assert "[图，原 PDF 第 1 页]\n\n**图 1.** 合成图\n\n> Fig. 1. Caption" in text
    assert "$$\nx=1\n\\tag{2}\n$$" in text and f"{backticks}{chr(96)}\na = " in text
    assert "Source retained" in text and "Ignored failed result" not in text
    assert "\r" not in text and text.endswith("\n") and not text.endswith("\n\n")
    assert "#s-" not in text and "<a id=" not in text
    mono = serialize_markdown(flow, "mono", links)
    assert "Source title" not in mono and "# 译文标题" in mono and "Same reference" in mono


def test_zip_limits_name_stores_png_and_falls_back_on_missing_crop(tmp_path):
    a = MediaNode(block("ok-1", BlockType.FIGURE))
    b = MediaNode(block("missing-2", BlockType.TABLE))
    out = tmp_path / "download.zip"
    pure = tmp_path / "document.md"
    png = tmp_path / "synthetic.png"
    png.write_bytes(b"\x89PNG\r\n\x1a\n")
    name = "合成测试" * 70 + ".pdf"
    flow = FlowContent([], [a, b], [], {})
    export_markdown(out, flow, "dual", {}, name=name, crop=lambda node: png if node is a else None)
    export_markdown(pure, flow, "dual", {}, name=name)
    root = markdown_filename(name)
    assert len(root.encode()) <= 80 and root.endswith(".md")
    assert markdown_filename(" .pdf") == "document.md" and markdown_filename("CON.pdf") == "_CON.md"
    with ZipFile(out) as archive:
        assert set(archive.namelist()) == {root, "assets/ok-1.png"}
        assert all(item.compress_type == ZIP_STORED == 0 for item in archive.infolist())
        assert archive.read(root).decode("utf-8") == (
            "![图，原 PDF 第 1 页](assets/ok-1.png)\n\n[表，原 PDF 第 1 页]\n"
        )
    assert pure.read_bytes() == "[图，原 PDF 第 1 页]\n\n[表，原 PDF 第 1 页]\n".encode()
