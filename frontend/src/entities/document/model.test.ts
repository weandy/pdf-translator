import { describe, expect, it } from "vitest";

import { blockTexts, progressOf, roleOf, withSegment } from "@/entities/document/model";
import type { DocumentData, SegmentData } from "@/shared/api/client";

const block = (id: string, page: number) => ({
  id, page, type: "text", bbox: { x0: 0, y0: 0, x1: 100, y1: 20 }, font_size: 10, bold: false, italic: false,
  serif: true, color: 0, translatable: true, list_item: false,
}); // prettier-ignore

const seg = (over: Partial<SegmentData>): SegmentData => ({
  id: "s", block_ids: ["p0-b0"], parts: [{ block_id: "p0-b0", chars: 10 }], source: "src", target: "译文",
  status: "done", quality: "default", formulas: {}, translation_attempts: 0, failure_reason: "", ...over,
}); // prettier-ignore

const doc = (segments: SegmentData[]): DocumentData => ({
  job: {} as DocumentData["job"],
  title: "T",
  links: [],
  outline: [],
  pages: [
    {
      index: 0,
      width: 600,
      height: 800,
      kind: "native",
      missing_layout: false,
      blocks: [block("p0-b0", 0), block("p0-b1", 0)],
    },
    { index: 1, width: 600, height: 800, kind: "native", missing_layout: false, blocks: [block("p1-b0", 1)] },
  ],
  segments,
});

describe("blockTexts", () => {
  it("跨页段落的译文拆到各块", () => {
    const s = seg({
      id: "a", block_ids: ["p0-b1", "p1-b0"],
      parts: [{ block_id: "p0-b1", chars: 50 }, { block_id: "p1-b0", chars: 50 }],
      target: "前半段的译文内容，后半段的译文内容。",
    }); // prettier-ignore
    const map = blockTexts(doc([s]));
    const a = map.get("p0-b1")?.text ?? "";
    const b = map.get("p1-b0")?.text ?? "";
    expect(a + b).toBe(s.target);
    expect(a.length).toBeGreaterThan(0);
    expect(b.length).toBeGreaterThan(0);
  });

  it("失败的段落显示原文并标记未翻译", () => {
    const map = blockTexts(doc([seg({ status: "failed", target: null, source: "Original" })]));
    expect(map.get("p0-b0")).toMatchObject({ text: "Original", translated: false });
  });

  it("统计进度", () => {
    expect(progressOf(doc([seg({}), seg({ id: "b", status: "failed" }), seg({ id: "c", status: "edited" })]))).toEqual({
      done: 2,
      failed: 1,
      total: 3,
    });
  });
});

describe("roleOf", () => {
  it("整块粗体正文的译文使用正文角色，回退原文保留粗体角色", () => {
    const boldBody = { ...block("p0-b0", 0), bold: true };
    expect(roleOf(boldBody)).toBe("body");
    expect(roleOf(boldBody, false)).toBe("heading");
    expect(roleOf({ ...boldBody, type: "title" })).toBe("heading");
  });
});

describe("withSegment 逐段失效闭环", () => {
  it("改译文时递归置空 front_matter/nodes/media 图注的 target_render_key 与 markdown_version，纯改公式保持 target_render_key 零闪烁", () => {
    const baseSeg = seg({
      id: "cap1",
      target: "图 1：结果 <m1/>。",
      status: "done",
      formulas: { m1: { latex: "x", page: 0, bbox: null } },
    });
    const d: DocumentData = {
      ...doc([baseSeg]),
      flow: {
        content_version: 1,
        text_protocol: "flow-text-v1",
        markdown_version: "0123456789abcdef",
        translated_pages: [0],
        front_matter: [],
        nodes: [
          {
            kind: "media",
            id: "b-fig1",
            block_id: "fig1",
            page: 0,
            media_type: "figure",
            raw_text: null,
            latex: null,
            formula_number: null,
            before: [],
            after: [
              {
                kind: "segment",
                id: "s-cap1",
                segment_id: "cap1",
                page: 0,
                role: "caption",
                level: null,
                source_render_key: "11111111111111111111111111111111",
                target_render_key: "22222222222222222222222222222222",
                links: [],
              },
            ],
          },
        ],
        outline_targets: [],
      },
    };

    // 纯改公式：markdown_version 置 null，但 target_render_key 与 source_render_key 均保持不变（零闪烁）
    const formulaEdited = withSegment(d, {
      ...baseSeg,
      formulas: { m1: { latex: "x^2", page: 0, bbox: null } },
    });
    expect(formulaEdited.flow?.markdown_version).toBeNull();
    const afterCap1 = formulaEdited.flow?.nodes[0]?.kind === "media" ? formulaEdited.flow.nodes[0].after[0] : null;
    expect(afterCap1?.kind === "segment" && afterCap1.target_render_key).toBe("22222222222222222222222222222222");

    // 改译文文本：markdown_version 与 target_render_key 均置 null，source_render_key 不受影响
    const textEdited = withSegment(d, { ...baseSeg, target: "图 1：新结果 <m1/>。", status: "edited" });
    expect(textEdited.flow?.markdown_version).toBeNull();
    const afterCap2 = textEdited.flow?.nodes[0]?.kind === "media" ? textEdited.flow.nodes[0].after[0] : null;
    expect(afterCap2?.kind === "segment" && afterCap2.target_render_key).toBeNull();
    expect(afterCap2?.kind === "segment" && afterCap2.source_render_key).toBe("11111111111111111111111111111111");
  });
});
