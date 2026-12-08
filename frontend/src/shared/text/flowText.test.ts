import { describe, expect, it } from "vitest";

import {
  analyzeFlowText,
  captionNoCpLen,
  FLOW_WHITESPACE_CHAR,
  isValidCpSpan,
  linkRangesByCp,
  matchCaptionNoPrefix,
} from "@/shared/text/flowText";
import { spaceCjkLatin } from "@/shared/text/typeset";

import rawFixture from "./flow-text.fixture.json?raw";

interface LinkCheck {
  from_cp: number;
  to_cp: number;
  valid: boolean;
  leaf_texts: string[] | null;
}

interface VisibleStreamCase {
  name: string;
  raw: string;
  alt_raw?: string;
  compact: string;
  cp_len: number;
  formula_boundaries: number[];
  link_checks: LinkCheck[];
}

interface CaptionNoCase {
  name: string;
  raw: string;
  matched: string;
  cp_len: number;
}

interface FlowTextFixture {
  protocol: string;
  whitespace_pattern: string;
  visible_stream: VisibleStreamCase[];
  caption_no: CaptionNoCase[];
}

const fixture = JSON.parse(rawFixture) as FlowTextFixture;

describe("flow-text-v1 共享夹具", () => {
  it("夹具元信息与用例规模满足契约要求", () => {
    expect(fixture.protocol).toBe("flow-text-v1");
    expect(fixture.visible_stream.length).toBeGreaterThanOrEqual(8);
    expect(fixture.caption_no.length).toBeGreaterThanOrEqual(33);
  });

  it("统一空白字符集与夹具声明完全一致，且不误伤零宽非空白字符", () => {
    const fixtureWs = new RegExp(`^${fixture.whitespace_pattern}$`, "u");
    const samples = [
      "\u0009",
      "\u000A",
      "\u000B",
      "\u000C",
      "\u000D",
      "\u001C",
      "\u001D",
      "\u001E",
      "\u001F",
      "\u0020",
      "\u0085",
      "\u00A0",
      "\u1680",
      "\u2000",
      "\u2001",
      "\u2002",
      "\u2003",
      "\u2004",
      "\u2005",
      "\u2006",
      "\u2007",
      "\u2008",
      "\u2009",
      "\u200A",
      "\u2028",
      "\u2029",
      "\u202F",
      "\u205F",
      "\u3000",
      "\uFEFF",
    ];
    for (const ch of samples) {
      expect(FLOW_WHITESPACE_CHAR.test(ch)).toBe(true);
      expect(fixtureWs.test(ch)).toBe(true);
    }
    // 零宽空格/连字/变体选择符与组合重音均不属于空白，按码点计入可见流
    for (const ch of ["\u200B", "\u200D", "\uFE0F", "\u0301", "A", "中", "𝔛"]) {
      expect(FLOW_WHITESPACE_CHAR.test(ch)).toBe(false);
    }
  });

  describe("visible_stream", () => {
    it.each(fixture.visible_stream)("$name", (vector) => {
      const analyzed = analyzeFlowText(vector.raw);
      expect(analyzed.compact).toBe(vector.compact);
      expect(analyzed.cpLen).toBe(vector.cp_len);
      expect([...analyzed.compact].length).toBe(vector.cp_len);
      expect(analyzed.formulaBoundaries).toEqual(vector.formula_boundaries);

      // 校验每个非空白码点映射出的 UTF-16 切片都严格还原对应单个码点
      const rebuilt = analyzed.positions
        .map((p) => (analyzed.leaves[p.leafIndex] ?? "").slice(p.utf16Start, p.utf16End))
        .join("");
      expect(rebuilt).toBe(vector.compact);

      if (vector.alt_raw !== undefined) {
        const alt = analyzeFlowText(vector.alt_raw);
        expect(alt.compact).toBe(vector.compact);
        expect(alt.cpLen).toBe(vector.cp_len);
        expect(alt.formulaBoundaries).toEqual(vector.formula_boundaries);
      }

      for (const check of vector.link_checks) {
        expect(isValidCpSpan(check.from_cp, check.to_cp, analyzed.cpLen, analyzed.formulaBoundaries)).toBe(check.valid);
        const ranges = linkRangesByCp(analyzed.leaves, analyzed.formulaBoundaries, [
          { from_cp: check.from_cp, to_cp: check.to_cp },
        ]);
        const texts = ranges.flatMap((leafRanges, leafIndex) =>
          leafRanges.map((r) => (analyzed.leaves[leafIndex] ?? "").slice(r.start, r.end)),
        );
        if (check.valid) {
          expect(texts).toEqual(check.leaf_texts);
        } else {
          expect(texts).toEqual([]);
        }
      }
    });

    it("spaceCjkLatin 处理前后码点流与链接落位保持完全等价", () => {
      const raw = "使用Transformer模型见Fig. 1与<m1/>后文[12]。";
      const spaced = spaceCjkLatin(raw);
      expect(spaced).not.toBe(raw);
      const a = analyzeFlowText(raw);
      const b = analyzeFlowText(spaced);
      expect(b.compact).toBe(a.compact);
      expect(b.cpLen).toBe(a.cpLen);
      expect(b.formulaBoundaries).toEqual(a.formulaBoundaries);

      const links = [
        { from_cp: 16, to_cp: 21 },
        { from_cp: 24, to_cp: 28 },
      ];
      const textA = linkRangesByCp(a.leaves, a.formulaBoundaries, links).flatMap((rs, i) =>
        rs.map((r) => (a.leaves[i] ?? "").slice(r.start, r.end)),
      );
      const textB = linkRangesByCp(b.leaves, b.formulaBoundaries, links).flatMap((rs, i) =>
        rs.map((r) => (b.leaves[i] ?? "").slice(r.start, r.end)),
      );
      expect(textA).toEqual(["Fig. 1", "[12]"]);
      expect(textB).toEqual(["Fig. 1", "[12]"]);
    });

    it("重叠链接区间按先后顺序保留前者并丢弃后者", () => {
      const analyzed = analyzeFlowText("参见 Fig. 1 和 Fig. 2");
      const ranges = linkRangesByCp(analyzed.leaves, analyzed.formulaBoundaries, [
        { from_cp: 2, to_cp: 7 },
        { from_cp: 5, to_cp: 9 },
        { from_cp: 8, to_cp: 13 },
      ]);
      const texts = ranges.flatMap((rs, i) =>
        rs.map((r) => ({ link: r.link, text: (analyzed.leaves[i] ?? "").slice(r.start, r.end) })),
      );
      expect(texts).toEqual([
        { link: 0, text: "Fig. 1" },
        { link: 2, text: "Fig. 2" },
      ]);
    });
  });

  describe("caption_no", () => {
    it.each(fixture.caption_no)("$name", (vector) => {
      expect(matchCaptionNoPrefix(vector.raw)).toBe(vector.matched);
      expect(captionNoCpLen(vector.raw)).toBe(vector.cp_len);
    });
  });
});
