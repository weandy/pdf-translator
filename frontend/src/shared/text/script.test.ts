import { describe, expect, it } from "vitest";

import { CAPTION_NO, splitCaptionNo, splitScript } from "@/shared/text/script";

describe("splitScript", () => {
  it("中文与西文分开，中文引号归中文", () => {
    expect(splitScript("使用 Transformer 模型，“注意力”β1")).toEqual([
      { text: "使用", cjk: true },
      { text: " Transformer ", cjk: false },
      { text: "模型，“注意力”", cjk: true },
      { text: "β1", cjk: false },
    ]);
  });
});

describe("splitCaptionNo", () => {
  it("拆出中英文图表、算法、方案与罗马/全角编号", () => {
    expect(splitCaptionNo("图 4. 模型性能")).toEqual(["图 4.", " 模型性能"]);
    expect(splitCaptionNo("表2：结果")).toEqual(["表2：", "结果"]);
    expect(splitCaptionNo("附图 S1(a)：说明")).toEqual(["附图 S1(a)：", "说明"]);
    expect(splitCaptionNo("附表 IX：对比")).toEqual(["附表 IX：", "对比"]);
    expect(splitCaptionNo("表 ２．１：全角")).toEqual(["表 ２．１：", "全角"]);
    expect(splitCaptionNo("算法 1. 优化")).toEqual(["算法 1.", " 优化"]);
    expect(splitCaptionNo("方案IV 路线")).toEqual(["方案IV", " 路线"]);
    expect(splitCaptionNo("Fig.1a: Overview")).toEqual(["Fig.1a:", " Overview"]);
    expect(splitCaptionNo("Fig. S2.1(a): Result")).toEqual(["Fig. S2.1(a):", " Result"]);
    expect(splitCaptionNo("TABLE IV. Summary")).toEqual(["TABLE IV.", " Summary"]);
    expect(splitCaptionNo("Table 1B: Ablation")).toEqual(["Table 1B:", " Ablation"]);
    expect(splitCaptionNo("Scheme 1. Pathway")).toEqual(["Scheme 1.", " Pathway"]);
  });

  it("拒绝正文引用与易误判的英文词或非法后缀", () => {
    const negatives = [
      "如图 4 所示",
      "TABLE IS SHOWN",
      "Fig. IVth",
      "Fig. MIXED",
      "FigureIV",
      "Fig. 1abc",
      "Table 1a_var",
      "Tables 1 and 2",
      "Fig. iv.",
      "Fig. 1a.2",
      "Table II.1",
    ];
    for (const sample of negatives) {
      expect(splitCaptionNo(sample)).toEqual(["", sample]);
      expect(CAPTION_NO.test(sample)).toBe(false);
    }
  });
});
