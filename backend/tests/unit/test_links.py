"""链接文字在译文里的定位：引用编号、作者-年份、断词、图表编号、跨块、网址。"""

from collections import Counter
from pathlib import Path

import pymupdf
import pytest

from pdftr.domain.geometry import Rect
from pdftr.domain.ir import Block, BlockStyle, BlockType, Document, Page, Segment, SegmentStatus
from pdftr.rendering.export import _rects, export_pdf_to_path, place_links
from pdftr.rendering.links import PdfLink, _link_anchor, _text_lines, _TextLine, compact, extract_links, locate
from pdftr.rendering.typesetter import Placed


def _link(anchor: str, kind: str = "cite", block: str = "b1", y: float = 0, x: float = 0, uri: str = "") -> PdfLink:
    return PdfLink(page=0, rect=Rect(x0=x, y0=y, x1=x + 5, y1=y + 5), anchor=anchor, kind=kind, block_id=block,
                   uri=uri, dest_page=None if uri else 3)  # fmt: skip


def _found(links: list[PdfLink]) -> list[tuple[str, int]]:
    return [(x.text, x.nth) for x in links]


@pytest.mark.parametrize("uri", [r"https://example.test/data\part(a)", "https://example.test/材料(1)"])
def test_dual_export_preserves_uri_pdf_string_characters(tmp_path: Path, uri: str) -> None:
    src, out = tmp_path / "source.pdf", tmp_path / "dual.pdf"
    with pymupdf.open() as pdf:
        pdf.new_page(width=150, height=100)
        pdf.save(src)
    doc = Document(job_id="synthetic", pages=[Page(index=0, width=150, height=100)])
    link = PdfLink(page=0, rect=Rect.of((20, 20, 60, 40)), uri=uri)
    export_pdf_to_path(src, src, doc, [], mode="dual", links=[link], out=out)
    with pymupdf.open(out) as pdf:
        assert [link["uri"] for link in pdf[0].get_links()] == [uri, uri]


def test_citation_numbers_only_inside_brackets():
    # 正文里的 22 层不能配给引用 [22]；“[22,”“21]”带着标点
    pieces = {"b1": "我们用 22 层网络，见文献 [22, 21]。"}
    got = locate([_link("[22,", x=0), _link("21]", x=10)], pieces)
    text = compact(pieces["b1"])
    assert (
        _found(got) == [("22", 1), ("21", 0)]
        and text.find("[22") + 1 == [i for i in range(len(text)) if text.startswith("22", i)][1]
    )


def _short_named_links(pdf: Path, source: str, anchors: tuple[str, ...], *, superscript: str = "") -> list[PdfLink]:
    with pymupdf.open() as src:
        src.new_page(width=300, height=200)
        src.new_page(width=300, height=200)
        page = src[0]
        page.insert_text((20, 40), source)
        if superscript:
            page.insert_text((20 + pymupdf.get_text_length(source), 36), superscript, fontsize=7)
        src.xref_set_key(
            src.pdf_catalog(), "Names", f"<< /Dests << /Names [(r21) [{src.page_xref(1)} 0 R /XYZ 20 160 0]] >> >>"
        )
        annotations = []
        for text in anchors:
            (rect,) = page.search_for(text)
            box = rect * ~pymupdf.Matrix(page.transformation_matrix)
            xref = src.get_new_xref()
            src.update_object(
                xref,
                f"<< /Type /Annot /Subtype /Link /Rect [{box.x0} {box.y0} {box.x1} {box.y1}] "
                "/A << /S /GoTo /D (r21) >> >>",
            )
            annotations.append(f"{xref} 0 R")
        src.xref_set_key(page.xref, "Annots", f"[{' '.join(annotations)}]")
        src.save(pdf)

    block = Block(
        id="b1",
        page=0,
        type=BlockType.TEXT,
        bbox=Rect.of((18, 25, 220, 50)),
        order=0,
        style=BlockStyle(font_size=11),
        translatable=True,
    )
    doc = Document(job_id="synthetic", pages=[Page(index=0, width=300, height=200, blocks=[block])])
    return extract_links(pdf, doc, [block.id])


def test_short_named_citations_keep_grouped_and_repeated_links(tmp_path: Path) -> None:
    links = _short_named_links(
        tmp_path / "numbered-references.pdf", "See [15, 21, 41] and stability [21].", ("21,", "[21]")
    )
    assert [link.anchor for link in links] == ["21,", "[21]"]
    assert all(link.dest_page == 1 for link in links)
    target = "见表21。参见[15, 21, 41]和稳定性[21]。"
    assert _found(locate(links, {"b1": target})) == [("21", 1), ("21", 2)]


@pytest.mark.parametrize(
    ("target", "expected"),
    [
        ("见表21。另见[21]", ("21", 0)),
        ("见表21", ("21", 0)),
        ("另见[21]", ("", 0)),
        ("（见表21）", ("21", 0)),
        ("(see Table 21)", ("21", 0)),
        ("(see <i>Table</i> 21)", ("21", 0)),
        ("[21]（见表21）", ("21", 1)),
        ("(see Table 21 [21])", ("21", 0)),
        ("（见图21）", ("21", 0)),
        ("(see Fig. 21)", ("21", 0)),
        ("（见第21节）", ("21", 0)),
        ("（见公式21）", ("21", 0)),
        ("（21 节）", ("21", 0)),
        ("（见第21章）", ("21", 0)),
        ("21 measurements, see Tables 21", ("21", 1)),
        ("(stab 21, see<m1/><b>Tabs.</b> 21)", ("21", 1)),
        ("(21)", ("", 0)),
        ("（21）", ("", 0)),
        ("(15, 21)", ("", 0)),
        ("（例如：21）", ("", 0)),
        ("（文献21）", ("", 0)),
        ("(notable 21)", ("", 0)),
        ("(stab 21)", ("", 0)),
        ("(no<i>table</i> 21)", ("", 0)),
        ("［21］", ("", 0)),
        ("<sup>21</sup>", ("", 0)),
        ("（参见[21]）", ("", 0)),
        ("(Smith, 2021)", ("", 0)),
        ("［见图21］（表<sup>21</sup>）（文献21节）", ("", 0)),
        ("[see [1] and Table 21]", ("", 0)),
        ("(see (details), 21)", ("", 0)),
        ("共计21次", ("21", 0)),
    ],
)
def test_untyped_short_named_link_uses_target_context(tmp_path: Path, target: str, expected: tuple[str, int]) -> None:
    links = _short_named_links(tmp_path / "numbered-destination.pdf", "See 21", ("21",))
    assert [(link.anchor, link.kind, link.dest_page) for link in links] == [("21", "r21", 1)]
    assert _found(locate(links, {"b1": target})) == [expected]


@pytest.mark.parametrize(
    ("kind", "target"), [("r21", "[21]"), ("cite", "仅见[12]"), ("page", "第21页"), ("Hfootnote", "正文21")]
)
def test_whole_link_respects_filtered_numbers(kind: str, target: str) -> None:
    link = _link("21", kind=kind).model_copy(update={"whole": True})
    assert _found(locate([link], {"b1": target})) == [("", 0)]


def test_short_named_citation_uses_source_superscript(tmp_path: Path) -> None:
    links = _short_named_links(tmp_path / "superscript.pdf", "See earlier work.", ("21",), superscript="21")
    assert [link.anchor for link in links] == ["21"]
    assert _found(locate(links, {"b1": "见表21。另见<sup>21</sup>"})) == [("21", 1)]


def test_extract_link_kind_from_number_only_annotation(tmp_path: Path) -> None:
    links = _short_named_links(tmp_path / "figure.pdf", "Shown in Figure 21.", ("21.",))
    assert [(link.anchor, link.kind) for link in links] == [("21.", "figure")]
    target = "参照式(21)计算，结果见图21。"
    assert _found(locate(links, {"b1": target})) == [("21", 1)]
    assert _found(locate(links, {"b1": "参照式(21)计算。"})) == [("", 0)]


@pytest.mark.parametrize(
    ("kind", "label"),
    [("figure", "Fig. 3"), ("equation", "方程（3）"), ("table", "表3"), ("section", "第3节")],
)
def test_numbered_link_ignores_other_reference_types(kind: str, label: str) -> None:
    links = [_link("3", kind=kind)]
    before = "、".join(item for item in ("Fig. 3", "方程（3）", "表3", "第3节") if item != label)
    assert _found(locate(links, {"b1": before})) == [("", 0)]
    assert _found(locate(links, {"b1": before + "，见" + label})) == [("3", 3)]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("See Fig. 6a", ("6", 0)),
        ("参见图6b", ("6", 0)),
        ("(see Figs. 3 and 6)", ("6", 0)),
        ("（见图3、6）", ("6", 0)),
        ("（见表3、6）", ("", 0)),
        ("not Fig. 6abc", ("", 0)),
    ],
)
def test_short_figure_link_accepts_panel_letters_and_coordinated_numbers(text: str, expected: tuple[str, int]) -> None:
    assert _found(locate([_link("6", kind="figure")], {"b1": text})) == [expected]


def test_labelled_reference_can_move_past_bare_number_to_a_sibling() -> None:
    links = [_link("3", kind="figure"), _link("Eq. (3)", kind="", x=10)]
    target = {"b1": "重复3次，见式(3)。", "b2": "结果见Figure 3。"}
    got = locate(links, target, {"b1": ["b1", "b2"]})
    assert [(link.block_id, link.text, link.nth) for link in got] == [("b2", "3", 0), ("b1", "式(3)", 0)]


def test_author_year_split_links_and_hyphenation():
    pieces = {"b1": "与以往工作（Peters et al., 2018a; Radford et al., 2018）不同"}
    got = locate([_link("Peters et al.", x=0), _link("2018a;", x=10), _link("Rad-", x=20), _link("ford et al.,", y=10),
                  _link("2018)", y=10, x=10)], pieces)  # fmt: skip
    assert _found(got) == [("Petersetal", 0), ("2018a", 0), ("Rad", 0), ("fordetal", 0), ("2018", 1)]


def test_narrative_author_year_accepts_chinese_et_al_for_publisher_links() -> None:
    link = _link("Han-Smith et al.", kind="publisher")
    assert _found(locate([link], {"b1": "见Han-Smith 等（2025）的结果。"})) == [("Han-Smith等", 0)]
    for text in ("P-Han-Smith等（2025）", "Han-Smith 等多项工作", "Han-Smith等（2025）和Han-Smith等（2026）"):
        assert _found(locate([link], {"b1": text})) == [("", 0)]


def test_equation_link_can_follow_a_moved_exact_reference_into_an_adjacent_segment() -> None:
    a = Block(id="a", page=0, order=0, type=BlockType.TEXT, bbox=Rect.of([10, 40, 180, 60]),
              style=BlockStyle(font_size=10), translatable=True)  # fmt: skip
    b = Block(id="b", page=0, order=2, type=BlockType.TEXT, bbox=Rect.of([10, 100, 150, 120]),
              style=BlockStyle(font_size=10), translatable=True)  # fmt: skip
    blocks = Page(index=0, width=300, height=400, blocks=[a, b])
    doc = Document(job_id="job", pages=[blocks])
    first = Segment(id="first", job_id="job", block_ids=["a"], source="The resulting value",
                    target="由平衡式（72）得到的结果", status=SegmentStatus.DONE)  # fmt: skip
    next_seg = Segment(id="next", job_id="job", block_ids=["b"], source="satisfies the relation (72).",
                       target="满足该关系。", status=SegmentStatus.DONE)  # fmt: skip
    link = _link("(72)", kind="equation", block="b")
    (moved,) = place_links([link], doc, [first, next_seg])
    assert (moved.block_id, moved.text) == ("a", "（72）")
    assert moved.dest_page == link.dest_page and moved.rect == link.rect

    for source, target in (
        ("The value derived from (72)", "由平衡式（72）得到的结果"),
        ("The resulting value", "结果是72"),
        ("The resulting value", "式（72）和(72)"),
        ("The text above is complete.", "本段已经给出式（72）。"),
    ):
        candidate = first.model_copy(update={"source": source, "target": target})
        (unmatched,) = place_links([link], doc, [candidate, next_seg])
        assert not unmatched.text and unmatched.block_id == "b"


def test_figure_numbers_prefer_chinese_labels_and_skip_decimals():
    pieces = {"b1": "准确率 6.43%（见表 6 与图 2）"}
    got = locate([_link("6)", kind="table"), _link("2", kind="figure", x=10)], pieces)
    text = compact(pieces["b1"])
    assert [text[text.index("表") + 1]] == ["6"] and _found(got) == [("6", 1), ("2", 0)]


@pytest.mark.parametrize(
    ("anchor", "label"),
    [
        ("Table 5.", "表5"),
        ("Tab. 5,", "表5"),
        ("Fig. 3", "图3"),
        ("Figure 3", "图3"),
        ("Section 4.2", "第4.2节"),
        ("Sec. 4.2", "4.2节"),
        ("Section 4.2", "节4.2"),
        ("Alg. 2", "算法2"),
        ("Eq. 7", "式7"),
        ("Equation 7", "公式7"),
        ("Eq. 7", "方程7"),
        ("App. A.1", "附录A.1"),
        ("Thm. 9", "定理9"),
        ("Lemma 1", "引理1"),
        ("Prop. 6", "命题6"),
        ("Def. 8", "定义8"),
        ("Cor. 2", "推论2"),
    ],
)
def test_labelled_cross_reference(anchor: str, label: str) -> None:
    assert _found(locate([_link(anchor, kind="")], {"b1": "见" + label + "。"})) == [(label, 0)]


def test_cross_reference_number_boundary_and_mixed_labels() -> None:
    pieces = {"b1": "表50、表5.1、表5a。第14.2节、4.20节。见表5、表5和第4.2节、节4.2。"}
    links = [_link(a, kind="") for a in ("Table 5", "Table 5", "Section 4.2", "Sec. 4.2")]
    assert _found(locate(links, pieces)) == [("表5", 3), ("表5", 4), ("第4.2节", 0), ("节4.2", 0)]
    assert _found(locate([_link("Fig. 3", kind="cite")], {"b1": "图3"})) == [("", 0)]


def test_footnotes_skipped_and_missing_text_left_empty():
    got = locate([_link("s1,", kind="Hfootnote"), _link("[99]")], {"b1": "没有这条引用 [12]"})
    assert _found(got) == [("", 0), ("", 0)]


def test_falls_back_to_sibling_blocks_of_the_same_paragraph():
    # 跨栏段落拆块后，引用落进了上一块的译文
    pieces = {"b1": "……（Howard and Ruder,", "b2": "2018）。"}
    got = locate([_link("(Howard and Ruder,", block="b2")], pieces, {"b1": ["b1", "b2"], "b2": ["b1", "b2"]})
    assert got[0].block_id == "b1" and got[0].text == "HowardandRuder"


def test_urls_cut_by_line_breaks_match_the_full_address():
    link = _link("http://mscoco.org/dataset/#de", kind="", uri="http://mscoco.org/dataset/#detections-challenge2015")
    pieces = {"b1": "见 http://mscoco.org/dataset/#detections-challenge2015。"}
    assert locate([link], pieces)[0].text == "http://mscoco.org/dataset/#detections-challenge2015"
    footnote = _link("1http://image-net.org/", kind="", uri="http://image-net.org/")  # 原文字带着脚注编号
    assert locate([footnote], {"b1": "1http://image-net.org/ 与"})[0].text == "http://image-net.org/"
    trailing = _link("google-research/bert.", kind="", uri="https://github.com/google-research/bert")
    assert locate([trailing], {"b1": "代码见 https://github.com/google-research/bert。"})[0].text == trailing.uri


def test_publisher_citation_dests_mailto_and_whole_block_links():
    # 出版社排版：引用跳转名是 CIT0057 一类（extract_links 归为 cite），年份在圆括号里
    got = locate([_link("2026)", kind="cite")], {"b1": "（Yao et al. 2026）。在 2026 年"})
    assert _found(got) == [("2026", 0)]
    mail = _link("a@b.cn\nc of", kind="", uri="mailto:a@b.cn")
    assert locate([mail], {"b1": "作者：A a@b.cn 某大学"})[0].text == "a@b.cn"
    button = _link("View related articles", kind="", uri="https://x.org/r").model_copy(update={"whole": True})
    assert locate([button], {"b1": "查看相关文章"})[0].text == "查看相关文章"


def test_extract_links_reuses_textpage_only_on_pages_with_retained_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    pdf = tmp_path / "synthetic-links.pdf"
    with pymupdf.open() as src:
        for _ in range(4):
            src.new_page(width=300, height=200)
        first = src[0]
        first.insert_text((20, 40), "Reference [1]")
        first.insert_text((20, 70), "Project website")
        first.insert_link(
            {
                "kind": pymupdf.LINK_GOTO,
                "from": first.search_for("Reference [1]")[0],
                "page": 1,
                "to": pymupdf.Point(0, 20),
            }
        )
        first.insert_link(
            {
                "kind": pymupdf.LINK_URI,
                "from": first.search_for("Project website")[0],
                "uri": "https://example.com/project",
            }
        )
        # 无链接页不应创建 TextPage。
        src[1].insert_text((20, 40), "No links")
        src[2].insert_text((20, 40), "Also no links")
        last = src[3]
        last.insert_text((20, 40), "Contact author")
        last_rect = last.search_for("Contact author")[0]
        last.insert_link({"kind": pymupdf.LINK_URI, "from": last_rect, "uri": "mailto:author@example.com"})
        src.save(pdf)

    def block(block_id: str, page: int, box: pymupdf.Rect) -> Block:
        return Block(
            id=block_id,
            page=page,
            type=BlockType.TEXT,
            bbox=Rect(x0=box.x0, y0=box.y0, x1=box.x1, y1=box.y1),
            order=0,
            style=BlockStyle(font_size=11),
            translatable=True,
        )

    doc = Document(
        job_id="synthetic",
        pages=[
            Page(index=0, width=300, height=200, blocks=[block("b0", 0, pymupdf.Rect(10, 20, 250, 90))]),
            Page(index=1, width=300, height=200),
            Page(index=2, width=300, height=200),
            Page(index=3, width=300, height=200, blocks=[block("b3", 3, last_rect)]),
        ],
    )
    # 原来逐链接解析的锚点作为基准，确保复用不改变文字提取语义。
    with pymupdf.open(pdf) as src:
        expected_anchors = [src[0].get_textbox(raw["from"]).strip() for raw in src[0].get_links()]
        expected_anchors += [src[3].get_textbox(raw["from"]).strip() for raw in src[3].get_links()]

    calls: Counter[int] = Counter()
    get_textpage = pymupdf.Page.get_textpage

    def counted(page, *args, **kwargs):
        calls[page.number] += 1
        return get_textpage(page, *args, **kwargs)

    monkeypatch.setattr(pymupdf.Page, "get_textpage", counted)
    links = extract_links(pdf, doc, ["b0", "b3"])
    assert calls == {0: 1, 3: 1}
    assert [link.anchor for link in links] == expected_anchors == ["Reference [1]", "Project website", "Contact author"]
    assert [link.block_id for link in links] == ["b0", "b0", "b3"]
    assert [link.page for link in links] == [0, 0, 3]
    assert links[0].dest_page == 1 and links[0].uri == ""
    assert links[1].uri == "https://example.com/project" and links[1].dest_page is None
    assert links[2].uri == "mailto:author@example.com" and links[2].whole


def test_unsupported_link_actions_do_not_parse_text(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    pdf = tmp_path / "synthetic-actions.pdf"
    with pymupdf.open() as src:
        src.new_page()
        src.save(pdf)
    # MuPDF 对不支持动作的返回结构；不能误把它作为网页或页内跳转保留。
    monkeypatch.setattr(
        pymupdf.Page, "get_links", lambda _: [{"kind": pymupdf.LINK_LAUNCH, "from": pymupdf.Rect(0, 0, 20, 20)}]
    )

    def forbidden(*args, **kwargs):
        pytest.fail("不支持的链接不应触发页面文字解析")

    monkeypatch.setattr(pymupdf.Page, "get_textpage", forbidden)
    assert extract_links(pdf, Document(job_id="synthetic", pages=[]), []) == []


def test_link_owner_uses_overlap_when_link_center_is_outside_block(tmp_path: Path):
    pdf = tmp_path / "synthetic-cross-block-link.pdf"
    with pymupdf.open() as src:
        page = src.new_page(width=300, height=100)
        page.insert_text((20, 40), "Long linked text")
        page.insert_link(
            {"kind": pymupdf.LINK_URI, "from": pymupdf.Rect(15, 25, 280, 45), "uri": "https://example.com/long"}
        )
        src.save(pdf)
    box = Rect(x0=10, y0=20, x1=100, y1=50)
    block = Block(
        id="b0", page=0, type=BlockType.TEXT, bbox=box, order=0, style=BlockStyle(font_size=11), translatable=True
    )
    links = extract_links(
        pdf, Document(job_id="synthetic", pages=[Page(index=0, width=300, height=100, blocks=[block])]), ["b0"]
    )
    assert len(links) == 1 and links[0].block_id == "b0"


@pytest.mark.parametrize("suffix", ["22", "Fig. 10", "图 10"])
def test_numeric_reference_accepts_a_figure_qualifier_without_linking_its_number(suffix: str) -> None:
    links = [_link("[21,"), _link("[21]", x=10), _link("[10]", x=20)]
    pieces = {"b1": f"选项[参数21]，参见[21, {suffix}]，并对照[21]与图10。详见[10]。"}
    assert _found(locate(links, pieces)) == [("21", 1), ("21", 2), ("10", 2 if "10" in suffix else 1)]


def test_unnamed_goto_keeps_all_repeated_bracket_references(tmp_path: Path) -> None:
    src = tmp_path / "direct-references.pdf"
    with pymupdf.open() as pdf:
        pdf.new_page(width=300, height=200)
        pdf.new_page(width=300, height=200)
        page = pdf[0]
        page.insert_text((20, 40), "See [15, 21, 41] for details.")
        page.insert_text((20, 60), "The baseline in [21] was unstable.")
        for r in page.search_for("21"):
            page.insert_link({"kind": pymupdf.LINK_GOTO, "page": 1, "from": r})
        pdf.save(src)
    block = Block(id="b1", page=0, type=BlockType.TEXT, bbox=Rect.of((18, 25, 260, 70)),
                  order=0, style=BlockStyle(font_size=11), translatable=True)  # fmt: skip
    doc = Document(job_id="synthetic", pages=[Page(index=0, width=300, height=200, blocks=[block])])
    links = extract_links(src, doc, [block.id])
    assert [link.kind for link in links] == ["cite", "cite"]
    target = "见表21。参见文献[15, 21, 41]。方法[21]的基准不稳定。"
    assert _found(locate(links, {"b1": target})) == [("21", 1), ("21", 2)]


def test_link_anchor_does_not_swallow_drop_cap_at_next_line_year() -> None:
    year = "2019b"
    lines: list[_TextLine] = [
        ((20, 26, 45, 67), [((20, 26, 45, 67), "A", False)]),
        ((20, 62, 45, 72), [((x, 62, x + 5, 72), ch, False) for x, ch in zip(range(20, 45, 5), year, strict=True)]),
    ]
    assert _link_anchor(lines, pymupdf.Rect(20, 62, 45, 72)) == year
    links = [_link(year, kind="named-reference")]
    assert _found(locate(links, {"b1": "参见 Martin, 2019a 与 Li, 2019b。"})) == [(year, 0)]


def test_indexed_link_anchors_match_textbox_for_character_edges_lines_rotation_and_unicode():
    with pymupdf.open() as src:
        page = src.new_page(width=300, height=220)
        page.insert_text((20, 40), "Alpha beta gamma", fontsize=12)
        page.insert_text((20, 70), "Second line", fontsize=12)
        page.insert_text((220, 180), "Rotated label", fontsize=12, rotate=90)
        page.insert_text((20, 110), "示例链接", fontsize=12, fontname="china-s")
        textpage = page.get_textpage()
        lines = _text_lines(textpage)
        first_box = lines[0][1][0][0]
        rects = [
            page.search_for("Alpha beta")[0],
            # 框边横穿字形时仍取整字；仅贴边不应把左边的字选进来。
            pymupdf.Rect(first_box[2] - 0.25, first_box[1], first_box[2] + 0.25, first_box[3]),
            pymupdf.Rect(first_box[2], first_box[1], first_box[2] + 1, first_box[3]),
            pymupdf.Rect(10, 10, 200, 75),
            page.search_for("Rotated label")[0],
            page.search_for("示例链接")[0],
            pymupdf.Rect(280, 190, 290, 200),
        ]
        for rect in rects:
            assert _link_anchor(lines, rect) == page.get_textbox(rect, textpage=textpage).strip()
        assert _link_anchor(lines, rects[3]) == "Alpha beta gamma\nSecond line"
        assert _link_anchor(lines, rects[5]) == "示例链接"


def test_link_anchor_drops_grazed_letters_and_punctuation() -> None:
    lines = [
        (
            (0.0, 0.0, 23.0, 10.0),
            [
                ((0.0, 0.0, 8.0, 10.0), "x", False),
                ((8.0, 0.0, 14.0, 10.0), "1", True),
                ((14.0, 0.0, 20.0, 10.0), "2", True),
                ((20.0, 0.0, 23.0, 10.0), ".", False),
            ],
        )
    ]
    assert _link_anchor(lines, pymupdf.Rect(7.5, 0, 20.3, 10)) == "12"


def test_adjacent_reference_and_superscript_are_separate_hotspots() -> None:
    links = [_link("2.3.", kind="subsection"), _link(".8", kind="Hfootnote", x=10)]
    target = "见第12.3节和第2.3.<sup>8</sup>节，共8页。"
    assert _found(locate(links, {"b1": target})) == [("2.3", 1), ("8", 0)]
    untagged = target.replace("<sup>8</sup>", "8")
    assert _found(locate(links, {"b1": untagged})) == [("", 0), ("", 0)]
    assert _found(locate([_link("8", kind="figure")], {"b1": "仅见第2.3.<sup>8</sup>节。"})) == [("", 0)]


@pytest.mark.parametrize("host", ["docs.example", "docs,example", "docs example"])
def test_wrapped_uri_assigns_each_original_fragment(host: str) -> None:
    uri = "https://docs.example/manual"
    links = [_link("https://", uri=uri, x=80), _link("docs.example/manual.", uri=uri, y=10)]
    target = f"See http://unrelated.test or https:// {host}/manual for details."
    assert _found(locate(links, {"b1": target})) == [("https://", 0), (host.replace(" ", "") + "/manual", 0)]
    assert _found(locate(links, {"b1": target.replace("/manual", "/other")})) == [("", 0), ("", 0)]


def test_uri_punctuation_recovery_requires_one_complete_match() -> None:
    uri = "https://docs.example/manual"
    link = _link(uri + ".", uri=uri)
    variant = uri.replace(".", ",")
    assert _found(locate([link], {"b1": f"See {variant}."})) == [(variant, 0)]
    assert _found(locate([link], {"b1": f"See {variant} or {variant}."})) == [("", 0)]
    assert _found(locate([link], {"b1": f"See {variant}-other."})) == [("", 0)]
    assert _found(locate([_link("Project page", uri=uri)], {"b1": variant})) == [("", 0)]


def test_overlapping_figure_and_subfigure_links_use_distinct_parts() -> None:
    main = _link("5(", kind="figure").model_copy(update={"rect": Rect.of((20, 30, 28, 40)), "dest_page": 1})
    sub = _link("5(a)", kind="figure").model_copy(update={"rect": Rect.of((25, 30, 38, 40)), "dest_page": 2})
    target = "见图15(a)和图5（a），另见正文（a）。"
    assert _found(locate([main, sub], {"b1": target})) == [("5", 1), ("（a）", 0)]
    assert _found(locate([main, sub], {"b1": "见图15(a)和正文(a)。"})) == [("", 0), ("", 0)]


def test_export_occurrence_index_counts_overlapping_text() -> None:
    run = Placed("ababa", 20, 40, pymupdf.Font("helv"), 10)
    assert _rects([run], "aba", 1) == [run.span(2, 5)]
