from decimal import Decimal

import pytest

from pdftr.domain.ir import BlockType
from pdftr.translation.batching import (
    _extract_percentages,
    _sup_citation_anchors,
    citation_problems,
    percentage_problems,
    prose_problems,
)
from pdftr.translation.service import _target_problems


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("73.4, 9.6, 11.4, and 5.6%", ("73.4", "9.6", "11.4", "5.6")),
        ("76.1, 7.2, 11.4, and 5.4%", ("76.1", "7.2", "11.4", "5.4")),
        ("76.1, 7.2, 11.4 and 5.4%", ("76.1", "7.2", "11.4", "5.4")),
        ("10, 20 and 30%", ("10", "20", "30")),
        ("10, 20, or 30 percent", ("10", "20", "30")),
        ("1,000, 20, or 30 percent", ("1000", "20", "30")),
        ("groups 1, 2, and 50% of group 3", ("50",)),
        ("groups 1, 2 and 50% of group 3", ("50",)),
        ("In 2020, 15% of cells", ("15",)),
        ("In 2018, 2019, and 2020, 15%", ("15",)),
        ("Table 2, 15%", ("15",)),
        ("Of the 76,800 leaves, 5.6%", ("5.6",)),
        ("10 m, 20 m, and 30%", ("30",)),
        ("The label lists F1, 5, and 10%.", ("10",)),
        ("0.1% Triton X-100、0.05%叠氮化钠", ("0.05", "0.1")),
        ("0.1% Triton X-100和0.05%叠氮化钠", ("0.05", "0.1")),
        ("0.1% Tween 20、0.05%叠氮化钠", ("0.05", "0.1")),
        ("Tween-20至0.05%；IL‑6到0.1%；X–100、0.05%", ("0.05", "0.1", "0.05")),
        ("X-100%", ("100",)),
        ("5-10%", ("5", "10")),
        (" -5%", ("-5",)),
        ("-5% 至 -2%", ("-5", "-2")),
        ("5、10%", ("10",)),
        ("5和10%", ("5", "10")),
        ("5与10%、5及10%、5或10%", ("5", "10", "5", "10", "5", "10")),
        ("5、10、20%", ("5", "10", "20")),
        ("2、5和10百分站位", ("2", "5", "10")),
    ],
)
def test_shared_percentages_extract_only_the_confirmed_values(source: str, expected: tuple[str, ...]) -> None:
    assert sorted(value for _, value in _extract_percentages(source)) == sorted(map(Decimal, expected))


def test_shared_percentages_accept_elife_lists_and_report_an_omitted_item() -> None:
    source = "The proportions were 73.4, 9.6, 11.4, and 5.6%, and 76.1, 7.2, 11.4, and 5.4%, respectively."
    target = "两组比例分别为73.4%、9.6%、11.4%和5.6%，以及76.1、7.2、11.4和5.4%。"
    assert percentage_problems(source, target) == []
    assert percentage_problems(source, target.replace("9.6%、", "")) == ["译文遗漏了原文百分数 9.6%"]


@pytest.mark.parametrize("reagent", ["Triton X-100、", "Triton X-100和", "Tween 20、"])
def test_reagent_names_do_not_turn_micrometre_ranges_into_percentages(reagent: str) -> None:
    source = "Sections were 50 to 100 μm thick and stained with 0.1% detergent and 0.05% sodium azide."
    target = f"切片厚度为50至100 μm，含0.1% {reagent}0.05%叠氮化钠。"
    assert not percentage_problems(source, target)
    assert len(percentage_problems(source, target.replace("50至100 μm", "50至100%"))) == 2
    issues = percentage_problems(source, target.replace("50至100 μm", "50 μm至100%"))
    assert len(issues) == 1 and "新增" in issues[0] and "100%" in issues[0]


@pytest.mark.parametrize(
    ("source", "target"),
    [
        ("Use LY6C1 [3].", "使用LY6C1[3]。"),
        ("Use LY6C1 [3] and LY6C1 [3].", "先用ly6c1[3]，再用LY6C1[3]。"),
        ("Use ResNet50 [1, 2].", "使用ResNet50[1,2]。"),
        ("Use ResNet50 [1, 2].", "使用ResNet50［１，２］。"),
        ("Use ResNet50 [1, 2].", "使用ResNet50[1][2]。"),
        ("Use GPT4 [12].", "使用GPT4[12]。"),
        ("See [3]. Use arr[3], x[1], and f(x)[3][4].", "数组arr[3]、x[1]和f(x)[3][4]，见[3]。"),
    ],
)
def test_attached_citations_match_source_identifier_and_count(source: str, target: str) -> None:
    assert citation_problems(source, target) == []


@pytest.mark.parametrize(
    ("source", "target", "expected"),
    [
        ("See [3].", "使用tensor2[3]。", "缺少引文 [3]"),
        ("Use LY6C1 [3].", "使用GPT4[3]。", "缺少引文 [3]"),
        ("Use LY6C1 [3].", "使用LY6C1[4]。", "缺少引文 [3]"),
        ("See [3] and [4].", "使用tensor2[3][4]。", "缺少引文 [4]"),
        ("Use LY6C1 [3]. Also see [3].", "前用LY6C1[3]，后用LY6C1[3]。", "缺少引文 [3]（1 次）"),
        ("Use LY6C1 [3]. Also see [3].", "使用LY6C1[3,3]。", "缺少引文 [3]（2 次）"),
        ("Use LY6C1 [3]. Also see [3].", "使用LY6C1[3][3]。", "缺少引文 [3]（2 次）"),
        ("Use ResNet50 [1, 2].", "使用ResNet50[2][1]。", "引文编号顺序"),
        ("Use ResNet50 [1, 2].", "使用ResNet50[1][3]。", "缺少引文 [1]"),
        ("Given [21] in this paper.", "本文给出v2[21]。", "缺少引文 [21]"),
        ("Given [21] in this paper.", "本文给出arr[21]。", "缺少引文 [21]"),
        ("Use v2 [21] and compute v2[21].", "本文给出v2[21]。", "缺少引文 [21]"),
        ("Use Rev_2 [3] and see [3].", "使用Rev_2[3]。", "缺少引文 [3]"),
        ("Use x [3] and see [3].", "使用x[3]。", "缺少引文 [3]"),
        ("Use f(x) [3].", "使用f(x)[3]。", "缺少引文 [3]"),
    ],
)
def test_attached_indices_cannot_satisfy_unrelated_or_extra_citations(source: str, target: str, expected: str) -> None:
    assert any(expected in issue for issue in citation_problems(source, target))


@pytest.mark.parametrize(
    ("source", "target"),
    [
        ("80th percentile", "第80百分位"),
        ("80th percentile", "第80百分位数"),
        ("80th percentile", "80百分位"),
        ("80th percentile", "80分位数"),
        ("80th percentile", "80%分位"),
        ("80th percentile", "第八十百分位数"),
        ("80th percentile", "0.8分位数"),
        ("the eightieth percentile", "第80百分位"),
        ("5–95th percentile range", "5–95百分位区间"),
        ("5–95th percentile range", "第5至95百分位"),
        ("the 5th and 95th percentile", "第5和第95百分位"),
        ("the 80th and 90th percentiles", "第80和第90百分位"),
        ("80th percentile and the median", "第80和第50百分位"),
        ("50th percentile", "中位数"),
        ("25th and 75th percentiles", "下四分位数和上四分位数"),
    ],
)
def test_percentile_notation_is_not_a_percentage(source: str, target: str) -> None:
    assert not _extract_percentages(target)
    assert percentage_problems(source, target) == []


@pytest.mark.parametrize("target", ["低于80%", "80%分位于A组", "80％ 分位 于A组"])
def test_percentile_cannot_be_replaced_with_an_explicit_percentage(target: str) -> None:
    issues = percentage_problems("Below the 80th percentile.", target)
    assert len(issues) == 1 and "新增" in issues[0] and "80%" in issues[0]


_LAW_FOOTNOTES = [
    "<sup>80</sup>See Frederick Schauer, Too Hard: Unconstitutional Conditions and the Chimera of "
    "Constitutional Consistency, 72 DENV. L. REV. 4 (1995); Mitchell Berman, Coercion, Compulsion, and the Medicaid "
    "Expansion: A Study in the Doctrine of Unconstitutional Conditions, 91 TEX. L. REV. (2013); Kathleen M. Sullivan, "
    "Unconstitutional Conditions, 102 HARy. L. REv. 1413 (1989)",
    "<sup>96</sup>See Friedrich Heinemann, Going for the Wallet?: Rule-of-Law Conditionality in the Next EU "
    "Multiannual Financial Framework, 53 INTERECONOMICS 297, 299 (2018).",
    "<sup>110</sup>See Anastasia Poulou, Financial Assistance Conditionality and Human Rights Protection: "
    "What is the Role of the EU Charter of Fundamental Rights?, 54 COMMON MKT. L. REV. 991 (2017).",
    "<sup>159</sup>See Iris Canor, My Brother’s Keeper? Horizontal Solange: "
    "“An Ever Closer Distrust Among the Peoples of Europe,” 50 COMMON MKT. L. REV. 383 (2013).",
]


@pytest.mark.parametrize("source", _LAW_FOOTNOTES, ids=["s127", "s145", "s165", "s233"])
def test_law_footnotes_can_keep_the_english_bibliographic_details(source: str) -> None:
    target = source.replace("See ", "参见 ", 1)
    assert _target_problems(source, target, role=BlockType.FOOTNOTE) == []
    assert _target_problems(source, target, role=BlockType.REFERENCE) == []
    assert "照抄" in _target_problems(source, target, role=BlockType.TEXT)[0]


_LAW_GERMANY = (
    "FEDERAL GOVERNMENT OF GERMANY, JOINT STATEMENT BY THE GERMAN GOVERNMENT AND THE GERMAN LÄNDER "
    "ON EU COHESION POLICY BEYOND 2020 (2017) "
    "https://www.bmwi.de/Redaktion/EN/Downloads/S-T/stellungnahme-bund- laneder-kohaesionspolitik.pdf? "
    "blob=publicationFile&y=2"
)
_LAW_ITALY_URL = "https://www.ifelcampania.it/wp-content/uploads/2018/04/Paper_QFP_FINAL_ita.pdf"
_LAW_ITALY = (
    "Italian Government, Il Ouadro Finanziario Pluriennale: uno strumento strategico al servizio degli "
    f"obiettivi dell’Unione Europea (2017), {_LAW_ITALY_URL}."
)
_LAW_GERMANY_ZH = (
    "德国联邦政府：《德国联邦政府与德国各州关于2020年后欧盟凝聚政策的联合声明》（2017年），"
    "https://www.bmwi.de/Redaktion/EN/Downloads/S-T/stellungnahme-bund-laneder-kohaesionspolitik.pdf?blob=publicationFile&y=2"
)
_LAW_ITALY_ZH = f"意大利政府：《多年度财政框架：服务欧盟目标的战略工具》（2017年），{_LAW_ITALY_URL}。"


def test_law_footnote_17_accepts_translated_and_retained_institutional_references() -> None:
    source = f"<sup>17</sup>{_LAW_GERMANY}; {_LAW_ITALY}"
    translated = f"<sup>17</sup>{_LAW_GERMANY_ZH}；{_LAW_ITALY_ZH}"
    assert _target_problems(source, translated, role=BlockType.FOOTNOTE) == []
    assert _target_problems(source, source, role=BlockType.FOOTNOTE) == []
    no_links = "<sup>17</sup>German Government, National Framework (2017); " + _LAW_ITALY.partition(", https")[0]
    no_links_zh = "<sup>17</sup>德国政府：《国家框架》（2017年）；" + _LAW_ITALY_ZH.partition("，https")[0]
    assert _target_problems(no_links, no_links_zh, role=BlockType.FOOTNOTE) == []


@pytest.mark.parametrize(
    ("target", "expected"),
    [
        (f"<sup>18</sup>{_LAW_GERMANY_ZH}；{_LAW_ITALY_ZH}", "脚注号"),
        (f"<sup>17</sup>{_LAW_GERMANY_ZH}；{_LAW_ITALY_ZH.replace('2017年', '2018年')}", "出版年份"),
        (f"<sup>17</sup>{_LAW_GERMANY_ZH}", "条目数量"),
        (f"<sup>17</sup>{_LAW_ITALY_ZH}；{_LAW_GERMANY_ZH}", "条目顺序"),
    ],
)
def test_law_footnote_17_rejects_structural_changes(target: str, expected: str) -> None:
    source = f"<sup>17</sup>{_LAW_GERMANY}; {_LAW_ITALY}"
    assert any(expected in issue for issue in prose_problems(source, target, role=BlockType.FOOTNOTE))


def test_translated_institutional_references_keep_signal_and_commentary() -> None:
    tail = " However, the report left this proposal unchanged."
    source = f"<sup>17</sup>See {_LAW_GERMANY}; {_LAW_ITALY}{tail}"
    target = f"<sup>17</sup>参见{_LAW_GERMANY_ZH}；{_LAW_ITALY_ZH}"
    assert any("评述" in issue for issue in prose_problems(source, target, role=BlockType.FOOTNOTE))
    assert any("照抄" in issue for issue in prose_problems(source, target + tail, role=BlockType.FOOTNOTE))
    target += "不过，该报告保留了这项提议。"
    assert prose_problems(source, target, role=BlockType.FOOTNOTE) == []
    assert any(
        "引导语" in issue for issue in prose_problems(source, target.replace("参见", ""), role=BlockType.FOOTNOTE)
    )


_BIB = "A. Smith, On the limits of judicial review in federal systems, 45 OXFORD J. LEGAL STUD. 12 (2020)"
_OTHER_BIB = "Jan-Werner Müller, “The Rule of Law (Part II; revisited): What comes next?,” 46(2) EUR. L. REV. (2020)"


def test_bibliography_accepts_nested_title_punctuation_sentence_case_and_crossrefs() -> None:
    source = f"12. See, e.g., {_BIB}; {_OTHER_BIB}; Cf. Smith, supra note 3, at 15; Id. at 19; Ibid."
    target = source.replace("See, e.g., ", "例如参见").replace("Cf. ", "比较").replace("; ", "；")
    assert _target_problems(source, target, role=BlockType.FOOTNOTE) == []
    assert prose_problems(_BIB, _BIB, role=BlockType.REFERENCE) == []
    assert prose_problems(_BIB, "A. Smith，论联邦司法审查的限度，45 OXFORD J. LEGAL STUD. 12（2020）") == []
    source = f"Compare {_BIB}, doi: 10.1234/example.01."
    target = f"比较{_BIB.replace(', ', '，')}，doi: 10.1234/example.01。"
    assert prose_problems(source, target, role=BlockType.REFERENCE) == []


@pytest.mark.parametrize(
    "source",
    [
        "See Why Courts Must Explain The Interpretation Of The Charter "
        "And The Limits Of Their Review In Federal Systems.",
        "See The Court Must Provide The Reasons For Its Decision "
        "And Explain The Effect Of The Charter On Review (2018).",
        "See The Court Cannot Ignore The Principles Of The Charter And Must Explain The Impact On Other Courts (2018).",
        "See the reasons of the court when it discussed the meaning of this provision in its former decision (2018).",
        "See In the light of the decision, the court considered "
        "the limits of its jurisdiction under the charter (2018).",
    ],
    ids=["A1", "A2", "A2b", "A8", "A9"],
)
def test_prose_footnotes_do_not_get_a_bibliography_exception(source: str) -> None:
    target = source.replace("See ", "参见 ", 1)
    assert any("照抄" in issue for issue in prose_problems(source, target, role=BlockType.FOOTNOTE))


@pytest.mark.parametrize(
    ("tail", "translated"),
    [
        (
            ". However, the court emphasized that this conclusion did not resolve the appeal.",
            "。不过法院强调，该结论未解决上诉。",
        ),
        (", who argues that Courts Must Explain These Decisions In Full.", "，其主张法院须充分解释这些决定。"),
        (" (arguing that the court had no basis to exercise its jurisdiction).", "（他认为法院行使管辖权缺乏依据）。"),
        (
            "; The Court Must Explain The Basis Of Its Decision Before It Can Apply The Charter.",
            "。法院须先说明裁决依据才能适用宪章。",
        ),
    ],
    ids=["A3", "A4", "A5", "semicolon"],
)
def test_bibliography_commentary_must_be_translated(tail: str, translated: str) -> None:
    source = f"See also {_BIB}{tail}"
    target = f"另见{_BIB}"
    assert any("照抄" in issue for issue in prose_problems(source, target + tail, role=BlockType.FOOTNOTE))
    assert any("遗漏" in issue for issue in prose_problems(source, target, role=BlockType.FOOTNOTE))
    assert prose_problems(source, target + translated, role=BlockType.FOOTNOTE) == []


@pytest.mark.parametrize(
    ("target", "expected"),
    [
        (f"<sup>13</sup>参见{_BIB}; {_OTHER_BIB}", "脚注号"),
        (f"参见{_BIB}; {_OTHER_BIB}", "脚注号"),
        (f"<sup>12</sup>参见{_BIB.replace('(2020)', '(2021)')}; {_OTHER_BIB}", "出版年份"),
        (f"<sup>12</sup>参见{_BIB}", "条目数量"),
        (f"<sup>12</sup>参见{_OTHER_BIB}; {_BIB}", "条目顺序"),
        (f"<sup>12</sup>See {_BIB}; {_OTHER_BIB}", "中文引注"),
        (f"<sup>12</sup>译 See {_BIB}; {_OTHER_BIB}", "中文引注"),
    ],
)
def test_retained_bibliography_keeps_number_year_order_and_signal(target: str, expected: str) -> None:
    source = f"<sup>12</sup>See {_BIB}; {_OTHER_BIB}"
    assert any(expected in issue for issue in prose_problems(source, target, role=BlockType.FOOTNOTE))


def test_localized_cross_reference_with_commentary_passes() -> None:
    source = "See id. at point 15 (noting that the new rules would remain in force until the end of the year)."
    target = "参见同上，第15点（说明新规则将持续有效至年底）。"
    assert prose_problems(source, target, role=BlockType.FOOTNOTE) == []


def test_sup_citations_distinguish_units_and_scientific_prefixes() -> None:
    source = (
        "The <sup>1</sup>J coupling of (<sup>13</sup>C) was measured at 120 °C<sup>15</sup>, "
        "yielding 10.8%<sup>19</sup> as reported<sup>15</sup>."
    )
    target = (
        "（<sup>13</sup>C）的<sup>1</sup>J耦合在120℃<sup>15</sup>测得，"
        "产率为10.8％<sup>19</sup>（见报道<sup>15</sup>）。"
    )
    assert _sup_citation_anchors(source) == {15: 2, 19: 1}
    assert _sup_citation_anchors(target, target=True) == {15: 2, 19: 1}
    assert _target_problems(source, target) == []
    assert citation_problems(source, target.replace("℃<sup>15</sup>", "℃")) == ["缺少上标引文 <sup>15</sup>（1 次）"]
    assert citation_problems(source, target.replace("％<sup>19</sup>", "％")) == ["缺少上标引文 <sup>19</sup>（1 次）"]


def test_sup_citation_keeps_fahrenheit_and_does_not_capture_powers() -> None:
    assert citation_problems("Heat at 90 °F<sup>15</sup>.", "加热至90 ℉<sup>15</sup>。") == []
    assert _sup_citation_anchors("90 °F<sup>15</sup> or 95 ℉ <sup>16</sup>") == {15: 1, 16: 1}
    assert not _sup_citation_anchors(
        "Use <sup>1</sup>J, <sup>13</sup>C and <sup>23</sup>Na; m<sup>2</sup>, Å<sup>3</sup>, "
        "Å<sup>4</sup>/amu, 300 K<sup>2</sup>, 10<sup>4</sup> and O<sup>2−</sup>."
    )
