"""直接使用冻结的跨端夹具验证逐段码点与图注编号。"""

import hashlib
import json
from pathlib import Path

import pytest

from pdftr.rendering.flow_text import (
    RICH_TOKEN,
    TEXT_PROTOCOL,
    WHITESPACE_PATTERN,
    caption_number,
    compact_text,
    compute_render_key,
    visible_stream,
)

FIXTURE = json.loads(
    (Path(__file__).parents[3] / "frontend/src/shared/text/flow-text.fixture.json").read_text(encoding="utf-8")
)


@pytest.mark.parametrize("case", FIXTURE["visible_stream"], ids=lambda case: case["name"])
def test_visible_stream(case):
    assert FIXTURE["protocol"] == TEXT_PROTOCOL
    assert FIXTURE["whitespace_pattern"] == WHITESPACE_PATTERN
    raw = case["raw"]
    stream = visible_stream(raw, positions=True)
    assert stream.compact == case["compact"]
    assert len(stream.compact) == case["cp_len"]
    assert list(stream.formula_boundaries) == case["formula_boundaries"]
    if alternate := case.get("alt_raw"):
        assert visible_stream(alternate) == visible_stream(raw)
    for check in case["link_checks"]:
        start, end = check["from_cp"], check["to_cp"]
        assert stream.valid_range(start, end) is check["valid"]
        if check["valid"]:
            section = raw[stream.positions[start] : stream.positions[end - 1] + 1]
            assert [leaf for leaf in RICH_TOKEN.split(section) if compact_text(leaf)] == check["leaf_texts"]


@pytest.mark.parametrize("case", FIXTURE["caption_no"], ids=lambda case: case["name"])
def test_caption_number(case):
    match = caption_number(case["raw"])
    assert match == case["matched"]
    assert len(compact_text(match)) == case["cp_len"]


def test_render_key_stable_serialization_and_exact_raw_text():
    raw = "<b>𝔛 &amp; 译</b><m2/>"
    payload = '["flow-text-v1","test-id",2,"s-4","target","<b>𝔛 &amp; 译</b><m2/>"]'
    expected = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]
    assert compute_render_key("test-id", 2, "s-4", "target", raw) == expected
    assert compute_render_key("test-id", 2, "s-4", "source", raw) != expected
    assert compute_render_key("test-id", 2, "s-4", "target", raw.replace("𝔛 ", "𝔛")) != expected
