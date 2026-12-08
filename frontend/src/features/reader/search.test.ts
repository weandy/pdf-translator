import { describe, expect, it } from "vitest";

import { buildSearchIndex, querySearchIndex, searchableText, searchDocument } from "./search";
import type { DocumentData } from "@/shared/api/client";

const doc = {
  title: "",
  pages: [
    {
      index: 2,
      width: 600,
      height: 800,
      kind: "native",
      blocks: [
        {
          id: "b1",
          page: 2,
          type: "text",
          bbox: { x0: 0, y0: 0, x1: 100, y1: 20 },
          font_size: 10,
          bold: false,
          italic: false,
          serif: true,
          color: 0,
          translatable: true,
          list_item: false,
        },
        {
          id: "b2",
          page: 2,
          type: "text",
          bbox: { x0: 0, y0: 30, x1: 100, y1: 50 },
          font_size: 10,
          bold: false,
          italic: false,
          serif: true,
          color: 0,
          translatable: true,
          list_item: false,
        },
      ],
    },
  ],
  segments: [
    {
      id: "s1",
      block_ids: ["b1"],
      parts: [{ block_id: "b1", chars: 10 }],
      source: "A <m1/> useful method",
      target: "一个有用的方法",
      status: "done",
      quality: "default",
      formulas: {},
    },
    {
      id: "s2",
      block_ids: ["b2"],
      parts: [{ block_id: "b2", chars: 12 }],
      source: "<b>Attention</b> mechanism",
      target: "注意力机制",
      status: "done",
      quality: "default",
      formulas: {},
    },
  ],
  links: [],
  outline: [],
  job: {} as DocumentData["job"],
} as unknown as DocumentData;

describe("reader search", () => {
  it("removes formula placeholders and normalizes whitespace", () => {
    expect(searchableText(" A  <m1/> useful\nmethod ")).toBe("a useful method");
  });

  it("finds both source and translated text and keeps page location and match side", () => {
    expect(searchDocument(doc, "有用")).toEqual([
      {
        segmentId: "s1",
        nodeId: "s-s1",
        page: 2,
        source: "A <m1/> useful method",
        target: "一个有用的方法",
        matchedIn: "target",
      },
    ]);
  });

  it("supports prebuilt search index across repeated queries and FlowTextNodeOut raw_text", () => {
    const withFlow: DocumentData = {
      ...doc,
      flow: {
        content_version: 1,
        text_protocol: "flow-text-v1",
        markdown_version: "0123456789abcdef",
        translated_pages: [2],
        front_matter: [
          {
            kind: "text",
            id: "b-author",
            block_id: "author",
            page: 2,
            role: "paragraph",
            level: null,
            source_render_key: null,
            links: [],
            raw_text: "Jane Doe, Synthetic Lab",
            formulas: {},
          },
        ],
        nodes: [],
        outline_targets: [],
      },
    };
    const index = buildSearchIndex(withFlow);
    expect(querySearchIndex(index, "")).toEqual([]);
    expect(querySearchIndex(index, "  attention ")).toEqual([
      {
        segmentId: "s2",
        nodeId: "s-s2",
        page: 2,
        source: "<b>Attention</b> mechanism",
        target: "注意力机制",
        matchedIn: "source",
      },
    ]);
    expect(querySearchIndex(index, "useful method")).toEqual([
      {
        segmentId: "s1",
        nodeId: "s-s1",
        page: 2,
        source: "A <m1/> useful method",
        target: "一个有用的方法",
        matchedIn: "source",
      },
    ]);
    expect(querySearchIndex(index, "Synthetic Lab")).toEqual([
      {
        segmentId: "",
        nodeId: "b-author",
        blockId: "author",
        page: 2,
        source: "Jane Doe, Synthetic Lab",
        target: "",
        matchedIn: "source",
      },
    ]);
  });
});
