import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterAll, afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import type { DocumentData, FlowDocumentData } from "@/shared/api/client";
import { ToastProvider } from "@/shared/feedback/Toast";

import { remove } from "@/shared/storage/local";

import { buildFlowIndex, capturePdfReadingAnchor, resolveFlowTarget, resolvePdfTargetFromAnchor } from "./flowAnchor";
import { semanticBlockInk } from "./OverlayBlock";
import { ReaderView } from "./ReaderView";

const pdfSpy = vi.hoisted(() => ({
  usePdfCalls: [] as Array<string | null>,
  canvasCount: 0,
}));

vi.mock("@/shared/pdf/pdf", () => ({
  usePdf: (url: string | null) => {
    pdfSpy.usePdfCalls.push(url);
    return { doc: url ? { fake: url } : null, error: null };
  },
  PdfCanvas: () => <canvas data-testid="mock-pdf-canvas" />,
  PdfTextLayer: () => null,
}));

function makeFlowDoc(overrides?: {
  targetRenderKey?: string | null;
  markdownVersion?: string | null;
}): DocumentData {
  const targetRenderKey =
    overrides && "targetRenderKey" in overrides ? (overrides.targetRenderKey ?? null) : "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
  const flow: FlowDocumentData = {
    content_version: 2,
    text_protocol: "flow-text-v1",
    markdown_version: overrides?.markdownVersion ?? "0123456789abcdef",
    translated_pages: [0, 1],
    front_matter: [
      {
        kind: "segment",
        id: "s-s0",
        segment_id: "s0",
        page: 0,
        role: "title",
        level: 0,
        source_render_key: null,
        target_render_key: null,
        links: [],
      },
    ],
    nodes: [
      {
        kind: "segment",
        id: "s-s1",
        segment_id: "s1",
        page: 0,
        role: "paragraph",
        level: null,
        source_render_key: "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
        target_render_key: targetRenderKey,
        links: [
          {
            side: "target",
            source_block_id: "b1",
            from_cp: 2,
            to_cp: 4,
            render_key: "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            uri: null,
            dest_page: 1,
            dest_y: 80,
            dest_block_id: "b2",
            dest_node_id: "s-s2",
          },
          {
            side: "target",
            source_block_id: "b1",
            from_cp: 6,
            to_cp: 9,
            render_key: "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            uri: null,
            dest_page: 1,
            dest_y: 260,
            dest_block_id: "b-ref2",
            dest_node_id: "s-ref2",
          },
        ],
      },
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
            source_render_key: null,
            target_render_key: null,
            links: [],
          },
        ],
      },
      {
        kind: "media",
        id: "b-eq1",
        block_id: "eq1",
        page: 0,
        media_type: "formula",
        raw_text: null,
        latex: "E = mc^2",
        formula_number: "(1)",
        before: [],
        after: [],
      },
      {
        kind: "segment",
        id: "s-s2",
        segment_id: "s2",
        page: 1,
        role: "heading",
        level: 1,
        source_render_key: null,
        target_render_key: null,
        links: [],
      },
      {
        kind: "segment",
        id: "s-same",
        segment_id: "same",
        page: 1,
        role: "paragraph",
        level: null,
        source_render_key: null,
        target_render_key: null,
        links: [],
      },
      {
        kind: "segment",
        id: "s-ref1",
        segment_id: "ref1",
        page: 1,
        role: "reference",
        level: null,
        source_render_key: null,
        target_render_key: null,
        links: [],
      },
      {
        kind: "segment",
        id: "s-ref2",
        segment_id: "ref2",
        page: 1,
        role: "reference",
        level: null,
        source_render_key: null,
        target_render_key: null,
        links: [],
      },
      {
        kind: "page_gap",
        id: "p-2",
        page: 2,
        reason: "missing_layout",
      },
    ],
    outline_targets: ["s-s0", "s-s2"],
  };

  return {
    job: { content_version: 2 } as DocumentData["job"],
    title: "合成论文",
    links: [],
    outline: [
      { title: "Title", translated: "标题", level: 1, page: 0, top: 40, segment_id: "s0" },
      { title: "1 Introduction", translated: "1 引言", level: 1, page: 1, top: 80, segment_id: "s2" },
    ],
    pages: [
      {
        index: 0,
        width: 600,
        height: 800,
        kind: "native",
        missing_layout: false,
        blocks: [
          {
            id: "b0",
            page: 0,
            type: "title",
            bbox: { x0: 40, y0: 40, x1: 560, y1: 80 },
            font_size: 16,
            color: 0,
            bold: true,
            italic: false,
            serif: true,
            translatable: true,
            list_item: false,
          },
          {
            id: "b1",
            page: 0,
            type: "text",
            bbox: { x0: 40, y0: 120, x1: 560, y1: 180 },
            font_size: 11,
            color: 0x1b4f8a,
            bold: false,
            italic: false,
            serif: true,
            translatable: true,
            list_item: false,
          },
          {
            id: "fig1",
            page: 0,
            type: "figure",
            bbox: { x0: 80, y0: 200, x1: 520, y1: 420 },
            font_size: 10,
            color: 0,
            bold: false,
            italic: false,
            serif: true,
            translatable: false,
            list_item: false,
          },
          {
            id: "ft1",
            page: 0,
            type: "figure_text",
            bbox: { x0: 140, y0: 260, x1: 260, y1: 280 },
            font_size: 9,
            color: 0,
            bold: false,
            italic: false,
            serif: false,
            translatable: true,
            list_item: false,
          },
          {
            id: "cap1b",
            page: 0,
            type: "caption",
            bbox: { x0: 80, y0: 430, x1: 520, y1: 455 },
            font_size: 9,
            color: 0,
            bold: false,
            italic: false,
            serif: true,
            translatable: true,
            list_item: false,
          },
          {
            id: "eq1",
            page: 0,
            type: "formula",
            bbox: { x0: 150, y0: 480, x1: 450, y1: 520 },
            font_size: 11,
            color: 0,
            bold: false,
            italic: false,
            serif: true,
            translatable: false,
            list_item: false,
          },
        ],
      },
      {
        index: 1,
        width: 600,
        height: 800,
        kind: "native",
        missing_layout: false,
        blocks: [
          {
            id: "b2",
            page: 1,
            type: "title",
            bbox: { x0: 40, y0: 80, x1: 400, y1: 110 },
            font_size: 13,
            color: 0,
            bold: true,
            italic: false,
            serif: true,
            translatable: true,
            list_item: false,
          },
          {
            id: "b3",
            page: 1,
            type: "text",
            bbox: { x0: 40, y0: 140, x1: 560, y1: 180 },
            font_size: 11,
            color: 0,
            bold: false,
            italic: false,
            serif: true,
            translatable: true,
            list_item: false,
          },
          {
            id: "b-ref1",
            page: 1,
            type: "text",
            bbox: { x0: 40, y0: 210, x1: 560, y1: 240 },
            font_size: 10,
            color: 0,
            bold: false,
            italic: false,
            serif: true,
            translatable: true,
            list_item: false,
          },
          {
            id: "b-ref2",
            page: 1,
            type: "text",
            bbox: { x0: 40, y0: 260, x1: 560, y1: 290 },
            font_size: 10,
            color: 0,
            bold: false,
            italic: false,
            serif: true,
            translatable: true,
            list_item: false,
          },
        ],
      },
      {
        index: 2,
        width: 600,
        height: 800,
        kind: "native",
        missing_layout: true,
        blocks: [],
      },
    ],
    segments: [
      {
        id: "s0",
        block_ids: ["b0"],
        parts: [{ block_id: "b0", chars: 20 }],
        source: "Synthetic Paper Title",
        target: "合成论文标题",
        status: "done",
        quality: "default",
        formulas: {},
        translation_attempts: 1,
        failure_reason: "",
      },
      {
        id: "s1",
        block_ids: ["b1"],
        parts: [{ block_id: "b1", chars: 36 }],
        source: "Hidden English Keyword in Section 1.",
        target: "详见引言部分[2]讨论。",
        status: "done",
        quality: "default",
        formulas: {},
        translation_attempts: 1,
        failure_reason: "",
      },
      {
        id: "cap1",
        block_ids: ["cap1b"],
        parts: [{ block_id: "cap1b", chars: 22 }],
        source: "Figure 1: Architecture.",
        target: "图 1：系统架构。",
        status: "done",
        quality: "default",
        formulas: {},
        translation_attempts: 1,
        failure_reason: "",
      },
      {
        id: "s2",
        block_ids: ["b2"],
        parts: [{ block_id: "b2", chars: 14 }],
        source: "1 Introduction",
        target: "1 引言",
        status: "done",
        quality: "default",
        formulas: {},
        translation_attempts: 1,
        failure_reason: "",
      },
      {
        id: "same",
        block_ids: ["b3"],
        parts: [{ block_id: "b3", chars: 12 }],
        source: "IdenticalText",
        target: "IdenticalText",
        status: "done",
        quality: "default",
        formulas: {},
        translation_attempts: 1,
        failure_reason: "",
      },
      {
        id: "ref1",
        block_ids: ["b-ref1"],
        parts: [{ block_id: "b-ref1", chars: 36 }],
        source: "[1] Alice Chen, 2024. Synthetic Attention Study.",
        target: "[1] Alice Chen，2024。合成注意力研究。",
        status: "done",
        quality: "default",
        formulas: {},
        translation_attempts: 1,
        failure_reason: "",
      },
      {
        id: "ref2",
        block_ids: ["b-ref2"],
        parts: [{ block_id: "b-ref2", chars: 38 }],
        source: "[2] Bob Lin, 2025. Reflow Typography Benchmark.",
        target: "[2] Bob Lin，2025。重排排版基准测试。",
        status: "done",
        quality: "default",
        formulas: {},
        translation_attempts: 1,
        failure_reason: "",
      },
      {
        id: "figtext",
        block_ids: ["ft1"],
        parts: [{ block_id: "ft1", chars: 8 }],
        source: "Encoder",
        target: "编码器",
        status: "done",
        quality: "default",
        formulas: {},
        translation_attempts: 1,
        failure_reason: "",
      },
    ],
    flow,
  };
}

function setInputValue(input: HTMLInputElement, value: string): void {
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")?.set;
  setter?.call(input, value);
  input.dispatchEvent(new Event("input", { bubbles: true }));
}

describe("逐段阅读视图全链路交互", () => {
  let host: HTMLDivElement;
  let root: Root;
  let ioCallback: IntersectionObserverCallback | null = null;
  let revokeSpy: ReturnType<typeof vi.spyOn>;

  beforeAll(() => Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true }));
  afterAll(() => Reflect.deleteProperty(globalThis, "IS_REACT_ACT_ENVIRONMENT"));

  beforeEach(() => {
    vi.useFakeTimers();
    localStorage.clear();
    remove("pdftr.readerPrefs.v1");
    remove("pdftr.pos.v1");
    pdfSpy.usePdfCalls.length = 0;
    ioCallback = null;
    Object.defineProperty(window, "innerWidth", { configurable: true, value: 1280 });
    vi.stubGlobal(
      "ResizeObserver",
      class {
        observe() {}
        disconnect() {}
      },
    );
    vi.stubGlobal(
      "IntersectionObserver",
      class {
        constructor(cb: IntersectionObserverCallback) {
          ioCallback = cb;
        }
        observe() {}
        disconnect() {}
      },
    );
    vi.stubGlobal("requestAnimationFrame", (cb: FrameRequestCallback) => setTimeout(() => cb(0), 16));
    vi.stubGlobal("cancelAnimationFrame", (id: number) => clearTimeout(id));
    vi.spyOn(URL, "createObjectURL").mockReturnValue("blob:mock-crop");
    revokeSpy = vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => {});
    host = document.createElement("div");
    document.body.appendChild(host);
    root = createRoot(host);
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    host.remove();
    localStorage.clear();
    remove("pdftr.readerPrefs.v1");
    remove("pdftr.pos.v1");
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
    vi.useRealTimers();
  });

  async function renderReader(
    doc: DocumentData = makeFlowDoc(),
    extra: Partial<Parameters<typeof ReaderView>[0]> = {},
  ) {
    await act(async () => {
      root.render(
        <ToastProvider>
          <ReaderView doc={doc} jobId="flow-job" selectedSegment={null} {...extra} />
        </ToastProvider>,
      );
    });
  }

  function clickMode(label: string) {
    const btn = [...host.querySelectorAll<HTMLButtonElement>(".view-segmented button")].find(
      (b) => b.textContent === label,
    )!;
    expect(btn, `找不到视图按钮 ${label}`).toBeDefined();
    return act(async () => {
      btn.click();
    });
  }

  function clickFlowLang(label: string) {
    const btn = [...host.querySelectorAll<HTMLButtonElement>(".flow-lang-switch button")].find(
      (b) => b.textContent === label,
    )!;
    expect(btn, `找不到逐段语言按钮 ${label}`).toBeDefined();
    return act(async () => {
      btn.click();
    });
  }

  it("切换至逐段视图卸载 PdfPagesView（活体 canvas 归零），默认译文在上、顶栏瘦身且无 A+/A-，一级章节带 P02 徽章与查看原页", async () => {
    await renderReader();
    expect(host.querySelectorAll('[data-testid="mock-pdf-canvas"]').length).toBeGreaterThan(0);
    expect(host.querySelector(".page-jump")).not.toBeNull();
    const pdfCallsBefore = pdfSpy.usePdfCalls.length;

    await clickMode("逐段");
    expect(host.querySelectorAll('[data-testid="mock-pdf-canvas"]').length).toBe(0);
    expect(host.querySelector(".flow-sheet")).not.toBeNull();
    expect(pdfSpy.usePdfCalls.length).toBe(pdfCallsBefore);

    // 顶栏瘦身：隐藏 .page-jump，且全局不出现 A- / A+ / Aa 暗号控件
    expect(host.querySelector(".page-jump")).toBeNull();
    expect(host.textContent).not.toContain("A-");
    expect(host.textContent).not.toContain("A+");
    expect(host.textContent).not.toContain("Aa");

    // 逐段子工具条页码进度展示
    expect(host.querySelector(".flow-page-status")?.textContent).toBe("第 1 / 3 页");

    // 验证双语默认 DOM 顺序：译文在上 (.flow-target)，原文在下 (.flow-source)，且默认卡片样式无 2em 缩进
    const nodeS1 = host.querySelector<HTMLElement>('[data-node-id="s-s1"]')!;
    const sides = [...nodeS1.querySelectorAll<HTMLElement>("[data-side]")].map((el) => el.dataset.side);
    expect(sides).toEqual(["target", "source"]);
    expect(nodeS1.classList.contains("flow-pair-card")).toBe(true);
    expect(nodeS1.querySelector(".flow-target")?.classList.contains("indent")).toBe(false);
    expect(nodeS1.querySelector(".flow-source")?.textContent).toContain("Hidden English Keyword");
    expect(nodeS1.querySelector(".flow-target")?.textContent).toContain("详见引言部分");

    // 一级章节带 P02 微徽章与「查看原页 →」，点击可切回保版式
    const nodeH1 = host.querySelector<HTMLElement>('[data-node-id="s-s2"]')!;
    expect(nodeH1.classList.contains("flow-pair-card")).toBe(false);
    expect(nodeH1.querySelector(".flow-pg-badge")?.textContent).toBe("P02");
    expect(nodeH1.querySelector(".flow-origin-btn")?.textContent).toContain("查看原页");

    // 独立公式 KaTeX + 式号旁排
    expect(host.querySelector(".flow-formula-num")?.textContent).toBe("(1)");
    expect(host.querySelector('.flow-display-formula-body[data-latex="E = mc^2"]')).not.toBeNull();

    // 图注编号 .no 渲染
    expect(host.querySelector('[data-node-id="s-cap1"] .flow-target .no')?.textContent).toBe("图 1：");

    // 原译完全相同的段落只展示一次原文，不重复展示两遍
    const nodeSame = host.querySelector<HTMLElement>('[data-node-id="s-same"]')!;
    expect(nodeSame.querySelectorAll("[data-side]")).toHaveLength(1);
    expect(nodeSame.textContent).toBe("IdenticalText");
  });

  it("支持中英顺序一键互换、全中文阅读设置面板（四档字号/卡片无框/顺序同步）与目录收起自动显示章节下拉框", async () => {
    await renderReader();
    await clickMode("逐段");

    // 宽屏默认展开左侧目录，子工具条暂不重复显示章节下拉框
    expect(host.querySelector(".outline")).not.toBeNull();
    expect(host.querySelector('select[aria-label="章节跳转"]')).toBeNull();

    // 收起左侧目录后，子工具条自动亮出章节跳转下拉框并可跳转
    const collapseOutline = host.querySelector<HTMLButtonElement>(".outline-head button")!;
    await act(async () => collapseOutline.click());
    const tocSelect = host.querySelector<HTMLSelectElement>('select[aria-label="章节跳转"]')!;
    expect(tocSelect).not.toBeNull();
    expect([...tocSelect.options].map((o) => o.textContent)).toContain("P02 1 引言");
    await act(async () => {
      tocSelect.value = "1";
      tocSelect.dispatchEvent(new Event("change", { bubbles: true }));
    });
    expect(host.querySelector('[data-node-id="s-s2"]')?.classList.contains("flash")).toBe(true);

    // 点击子栏一键互换按钮：译文在上 ⇅ -> 原文在上 ⇅，DOM 顺序翻转为 ["source", "target"]
    const orderBtn = host.querySelector<HTMLButtonElement>('button[aria-label="切换中英上下顺序"]')!;
    expect(orderBtn.textContent).toContain("译文在上");
    await act(async () => orderBtn.click());
    expect(orderBtn.textContent).toContain("原文在上");
    const nodeS1 = host.querySelector<HTMLElement>('[data-node-id="s-s1"]')!;
    expect([...nodeS1.querySelectorAll<HTMLElement>("[data-side]")].map((el) => el.dataset.side)).toEqual([
      "source",
      "target",
    ]);

    // 打开全中文「阅读设置」弹窗
    const prefsBtn = host.querySelector<HTMLButtonElement>('button[aria-label="阅读设置"]')!;
    await act(async () => prefsBtn.click());
    const pop = document.querySelector<HTMLDivElement>('.flow-prefs-pop[role="dialog"]')!;
    expect(pop).not.toBeNull();
    expect(pop.textContent).not.toContain("A-");
    expect(pop.textContent).not.toContain("A+");
    expect(pop.textContent).not.toContain("Aa");
    expect(pop.textContent).toContain("纸面配色与深浅模式可在右上角「显示与设置」中切换");

    // 切换四档字号「大」：更新 --flow-font-size 为 19px 并弹出 HUD
    const largeBtn = [...pop.querySelectorAll<HTMLButtonElement>(".flow-prefs-opt")].find(
      (b) => b.textContent === "大",
    )!;
    await act(async () => largeBtn.click());
    expect(host.querySelector<HTMLElement>(".flow-sheet")?.style.getPropertyValue("--flow-font-size")).toBe("19px");
    expect(host.querySelector(".zoom-hud")?.textContent).toBe("19px");

    // 切换对照样式「简洁无框」
    const plainBtn = [...pop.querySelectorAll<HTMLButtonElement>(".flow-prefs-opt")].find(
      (b) => b.textContent === "简洁无框",
    )!;
    await act(async () => plainBtn.click());
    expect(nodeS1.classList.contains("flow-pair-plain")).toBe(true);
    expect(nodeS1.classList.contains("flow-pair-card")).toBe(false);

    // 面板中「译文在上」与子工具条一键按钮双向同步
    const targetFirstBtn = [...pop.querySelectorAll<HTMLButtonElement>(".flow-prefs-opt")].find(
      (b) => b.textContent === "译文在上",
    )!;
    await act(async () => targetFirstBtn.click());
    expect(orderBtn.textContent).toContain("译文在上");
    expect([...nodeS1.querySelectorAll<HTMLElement>("[data-side]")].map((el) => el.dataset.side)).toEqual([
      "target",
      "source",
    ]);

    // Esc 关闭阅读设置面板
    await act(async () => {
      window.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true }));
    });
    expect(document.querySelector(".flow-prefs-pop")).toBeNull();
  });

  it("仅译文与仅原文态去掉卡片外框，仅译文支持段首按钮/O键展开原文，搜索命中隐藏侧自动临时展开并在关闭后收起", async () => {
    await renderReader();
    await clickMode("逐段");

    await clickFlowLang("仅译文");
    // 仅译文态不显示中英顺序一键按钮，且自动去掉卡片外框
    expect(host.querySelector('button[aria-label="切换中英上下顺序"]')).toBeNull();
    const nodeS1 = host.querySelector<HTMLElement>('[data-node-id="s-s1"]')!;
    expect(nodeS1.classList.contains("flow-pair-card")).toBe(false);
    expect(nodeS1.querySelector(".flow-source")).toBeNull();

    // 点击段首「原文」按钮原地展开（遵守默认 target-first）
    const toggleBtn = nodeS1.querySelector<HTMLButtonElement>(".flow-chip")!;
    await act(async () => toggleBtn.click());
    expect([...nodeS1.querySelectorAll<HTMLElement>("[data-side]")].map((el) => el.dataset.side)).toEqual([
      "target",
      "source",
    ]);

    // 焦点在节点上按 O 键收起原文
    nodeS1.focus();
    await act(async () => {
      nodeS1.dispatchEvent(new KeyboardEvent("keydown", { key: "o", bubbles: true, cancelable: true }));
    });
    expect(nodeS1.querySelector(".flow-source")).toBeNull();

    // 仅译文态全文搜索仅命中隐藏原文：自动临时展开原文并高亮，关闭搜索后收起
    const searchBtn = host.querySelector<HTMLButtonElement>('button[title="搜索已索引段落的原文和译文"]')!;
    await act(async () => searchBtn.click());
    const input = host.querySelector<HTMLInputElement>('input[aria-label="搜索原文或译文"]')!;
    await act(async () => {
      setInputValue(input, "Hidden English");
      await vi.advanceTimersByTimeAsync(180);
    });
    const hitBtn = host.querySelector<HTMLButtonElement>(".search-result")!;
    await act(async () => hitBtn.click());
    expect(nodeS1.querySelector(".flow-source")).not.toBeNull();
    expect(nodeS1.querySelector(".flow-source mark.term-highlight")?.textContent).toBe("Hidden English");

    const closeSearch = host.querySelector<HTMLButtonElement>('button[aria-label="关闭搜索"]')!;
    await act(async () => closeSearch.click());
    expect(nodeS1.querySelector(".flow-source")).toBeNull();

    // 切换到「仅原文」态：无卡片框、只渲染原文；搜索仅命中隐藏译文时自动临时展开译文并高亮
    await clickFlowLang("仅原文");
    expect(nodeS1.querySelector(".flow-target")).toBeNull();
    expect(nodeS1.querySelector(".flow-source-only")?.textContent).toContain("Hidden English Keyword");

    await act(async () => searchBtn.click());
    const input2 = host.querySelector<HTMLInputElement>('input[aria-label="搜索原文或译文"]')!;
    await act(async () => {
      setInputValue(input2, "讨论");
      await vi.advanceTimersByTimeAsync(180);
    });
    const hitBtn2 = host.querySelector<HTMLButtonElement>(".search-result")!;
    await act(async () => hitBtn2.click());
    expect(nodeS1.querySelector(".flow-target")).not.toBeNull();
    expect(nodeS1.querySelector(".flow-target mark.term-highlight")?.textContent).toBe("讨论");

    await act(async () => host.querySelector<HTMLButtonElement>('button[aria-label="关闭搜索"]')!.click());
    expect(nodeS1.querySelector(".flow-target")).toBeNull();
  });

  it("连续参考文献默认折叠，支持实时中英关键词筛选，且文内链接跳转时自动展开并清空筛选词", async () => {
    await renderReader();
    await clickMode("逐段");

    // 2 条连续参考文献被合并为 1 个分组，默认折叠
    const refGroup = host.querySelector<HTMLElement>(".flow-ref-group")!;
    expect(refGroup).not.toBeNull();
    const toggle = refGroup.querySelector<HTMLButtonElement>(".flow-ref-toggle")!;
    expect(toggle.getAttribute("aria-expanded")).toBe("false");
    expect(toggle.textContent).toContain("参考文献（共 2 条）");
    expect(host.querySelector('[data-node-id="s-ref1"]')).toBeNull();
    expect(host.querySelector('[data-node-id="s-ref2"]')).toBeNull();

    // 手动展开后，同时支持按英文与中文关键词实时筛选
    await act(async () => toggle.click());
    expect(toggle.getAttribute("aria-expanded")).toBe("true");
    expect(host.querySelector('[data-node-id="s-ref1"]')).not.toBeNull();
    expect(host.querySelector('[data-node-id="s-ref2"]')).not.toBeNull();

    const filterInput = refGroup.querySelector<HTMLInputElement>('input[aria-label="筛选参考文献"]')!;
    await act(async () => setInputValue(filterInput, "Alice"));
    expect(refGroup.querySelector(".flow-ref-count")?.textContent).toBe("匹配 1 / 2 条");
    expect(host.querySelector('[data-node-id="s-ref1"]')).not.toBeNull();
    expect(host.querySelector('[data-node-id="s-ref2"]')).toBeNull();

    // 换中文关键词匹配译文
    await act(async () => setInputValue(filterInput, "重排排版"));
    expect(host.querySelector('[data-node-id="s-ref1"]')).toBeNull();
    expect(host.querySelector('[data-node-id="s-ref2"]')).not.toBeNull();

    // 先保留只命中 ref1 的筛选词并重新折叠，再通过 s-s1 的文内链接 [2] 跳到 s-ref2：必须自动展开且清空筛选词！
    await act(async () => setInputValue(filterInput, "Alice"));
    await act(async () => toggle.click());
    expect(toggle.getAttribute("aria-expanded")).toBe("false");

    const refLink = [...host.querySelectorAll<HTMLAnchorElement>('[data-node-id="s-s1"] .flow-target a.ref-link')].find(
      (a) => a.textContent === "[2]",
    )!;
    expect(refLink).toBeDefined();
    await act(async () => refLink.click());
    expect(toggle.getAttribute("aria-expanded")).toBe("true");
    expect(refGroup.querySelector<HTMLInputElement>('input[aria-label="筛选参考文献"]')?.value).toBe("");
    const ref2El = host.querySelector<HTMLElement>('[data-node-id="s-ref2"]');
    expect(ref2El).not.toBeNull();
    expect(ref2El?.classList.contains("flash")).toBe(true);

    // 再次折叠并填入筛选词后，用全文搜索命中 ref1：同样必须自动展开文献组并清空筛选词
    await act(async () => setInputValue(refGroup.querySelector<HTMLInputElement>('input[aria-label="筛选参考文献"]')!, "Bob"));
    await act(async () => toggle.click());
    expect(toggle.getAttribute("aria-expanded")).toBe("false");
    const searchBtn = host.querySelector<HTMLButtonElement>('button[title="搜索已索引段落的原文和译文"]')!;
    await act(async () => searchBtn.click());
    const searchInput = host.querySelector<HTMLInputElement>('input[aria-label="搜索原文或译文"]')!;
    await act(async () => {
      setInputValue(searchInput, "合成注意力");
      await vi.advanceTimersByTimeAsync(180);
    });
    const hitBtn = host.querySelector<HTMLButtonElement>(".search-result")!;
    await act(async () => hitBtn.click());
    expect(toggle.getAttribute("aria-expanded")).toBe("true");
    expect(refGroup.querySelector<HTMLInputElement>('input[aria-label="筛选参考文献"]')?.value).toBe("");
    expect(host.querySelector('[data-node-id="s-ref1"]')).not.toBeNull();
  });

  it("零哈希链接门禁校验 render_key，失效后立即停用、恢复后重新激活，且 page_gap 可一键切原页", async () => {
    const validDoc = makeFlowDoc();
    await renderReader(validDoc);
    await clickMode("逐段");

    const link = host.querySelector<HTMLAnchorElement>('[data-node-id="s-s1"] .flow-target a.ref-link');
    expect(link).not.toBeNull();
    expect(link?.textContent).toBe("引言");

    // 点击文内链接高亮目标节点 s-s2
    await act(async () => link!.click());
    expect(host.querySelector('[data-node-id="s-s2"]')?.classList.contains("flash")).toBe(true);

    // 模拟编辑后 target_render_key 置空 -> 链接立即停用
    await renderReader(makeFlowDoc({ targetRenderKey: null }));
    expect(host.querySelector('[data-node-id="s-s1"] .flow-target a.ref-link')).toBeNull();

    // 新快照带回匹配 render_key -> 链接恢复
    await renderReader(makeFlowDoc({ targetRenderKey: "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa" }));
    expect(host.querySelector('[data-node-id="s-s1"] .flow-target a.ref-link')).not.toBeNull();

    // page_gap 点击「查看原页」切回保版式
    const gapBtn = host.querySelector<HTMLButtonElement>(".flow-page-gap button")!;
    await act(async () => gapBtn.click());
    expect(host.querySelector(".flow-sheet")).toBeNull();
    expect(host.querySelector(".pages")).not.toBeNull();
  });

  it("近视口裁图遇 503 Retry-After 退避重试成功，点击图片或放大打开高清灯箱复用 blobUrl（不重发请求）且支持 Esc/遮罩关闭，卸载 abort 且 revoke", async () => {
    const fakeBlob = new Blob([new Uint8Array([137, 80, 78, 71])], { type: "image/png" });
    let capturedSignal: AbortSignal | undefined;
    const fetchSpy = vi
      .spyOn(globalThis, "fetch")
      .mockImplementationOnce(async (_url, init) => {
        capturedSignal = init?.signal ?? undefined;
        return new Response(JSON.stringify({ detail: "busy" }), {
          status: 503,
          headers: { "Retry-After": "1" },
        });
      })
      .mockImplementationOnce(async (_url, init) => {
        capturedSignal = init?.signal ?? undefined;
        return { ok: true, status: 200, blob: async () => fakeBlob } as Response;
      });

    await renderReader();
    await clickMode("逐段");

    // 触发 IntersectionObserver 进入近视口
    expect(ioCallback).not.toBeNull();
    await act(async () => {
      ioCallback!([{ isIntersecting: true } as IntersectionObserverEntry], {} as IntersectionObserver);
      await Promise.resolve();
    });
    expect(fetchSpy).toHaveBeenCalledTimes(1);
    expect(fetchSpy.mock.calls[0]?.[0]).toBe("/api/jobs/flow-job/blocks/fig1.png?v=2");

    // 推进退避时间（1s + 最多 350ms 抖动），自动重试第 2 次成功
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1500);
    });
    expect(fetchSpy).toHaveBeenCalledTimes(2);
    const img = host.querySelector<HTMLImageElement>(".flow-media-img")!;
    expect(img.src).toBe("blob:mock-crop");

    // 点击图片打开高清灯箱，复用 blobUrl 且不再发新 fetch
    await act(async () => img.click());
    const dialog = document.querySelector<HTMLDivElement>('.flow-lightbox-backdrop[role="dialog"][aria-modal="true"]')!;
    expect(dialog).not.toBeNull();
    expect(dialog.querySelector<HTMLImageElement>(".flow-lightbox-img")?.src).toBe("blob:mock-crop");
    expect(fetchSpy).toHaveBeenCalledTimes(2);

    // 按 Escape 关闭灯箱
    await act(async () => {
      window.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true }));
    });
    expect(document.querySelector(".flow-lightbox-backdrop")).toBeNull();

    // 点工具条「放大」再次打开灯箱，点半透明遮罩关闭
    const zoomBtn = host.querySelector<HTMLButtonElement>('button[aria-label="放大图片"]')!;
    await act(async () => zoomBtn.click());
    const dialog2 = document.querySelector<HTMLDivElement>(".flow-lightbox-backdrop")!;
    expect(dialog2).not.toBeNull();
    await act(async () => dialog2.click());
    expect(document.querySelector(".flow-lightbox-backdrop")).toBeNull();

    // 切回保版式卸载逐段视图：立即 abort 并 revokeObjectURL
    await clickMode("对照");
    expect(capturedSignal?.aborted).toBe(true);
    expect(revokeSpy).toHaveBeenCalledWith("blob:mock-crop");
  });

  it("术语命中 figure_text 段落落位同页 media(figure)，双向锚点与老用户 sans 提示正常工作", async () => {
    localStorage.setItem("pdftr.reader_font.v1", '"sans"');
    const doc = makeFlowDoc();
    await renderReader(doc);

    // 首次挂载触发老用户学术宋体统一提示且不删旧键
    expect(document.querySelector(".toast-stack")?.textContent).toContain("阅读字体已统一为学术宋体");
    expect(localStorage.getItem("pdftr.reader_font.v1")).toBe('"sans"');

    // 验证 OverlayBlock 语义色提取：非黑保留，黑墨交由纸面变量
    expect(semanticBlockInk(0)).toBeUndefined();
    expect(semanticBlockInk(0x1b4f8a)).toBe("#1b4f8a");

    // 双向锚点纯函数验证（含连续参考文献归组、非连续不强行合并）
    const index = buildFlowIndex(doc);
    expect(index.topNodeById.get("s-ref1")?.id).toBe("ref-group-s-ref1");
    expect(index.topNodeById.get("s-ref2")?.id).toBe("ref-group-s-ref1");
    const nonContigDoc = makeFlowDoc();
    nonContigDoc.flow!.nodes.push({
      kind: "text",
      id: "t-ref-late",
      block_id: "b3",
      page: 1,
      role: "reference",
      level: null,
      raw_text: "[3] Separate Reference.",
      formulas: {},
      source_render_key: null,
      links: [],
    });
    const nonContigIndex = buildFlowIndex(nonContigDoc);
    expect(nonContigIndex.topNodeById.get("s-ref1")?.id).toBe("ref-group-s-ref1");
    expect(nonContigIndex.topNodeById.get("t-ref-late")?.id).toBe("ref-group-t-ref-late");
    expect(nonContigIndex.topNodeById.get("t-ref-late")?.refNodes).toHaveLength(1);
    const pdfAnchor = capturePdfReadingAnchor(doc, 0, 125);
    expect(pdfAnchor.segmentId).toBe("s1");
    expect(resolveFlowTarget(index, pdfAnchor)?.targetNodeId).toBe("s-s1");
    // figure_text 段落落位同页对应 media(figure)
    expect(resolveFlowTarget(index, { segmentId: "figtext", page: 0, y: 0 })?.targetNodeId).toBe("b-fig1");
    const back = resolvePdfTargetFromAnchor(doc, index, { nodeId: "s-s2", segmentId: "s2", page: 1, y: 80 });
    expect(back).toMatchObject({ page: 1, y: 80 });

    // 逐段态术语 spot 命中 figure_text -> 高亮 b-fig1
    await clickMode("逐段");
    await renderReader(doc, { spot: { id: "figtext", n: 1, term: { source: "Encoder", target: "编码器" } } });
    await act(async () => vi.advanceTimersByTimeAsync(32));
    expect(host.querySelector('[data-node-id="b-fig1"]')?.classList.contains("flash")).toBe(true);
  });

  it("在阅读设置面板内切换样式或字号触发滚动重排时，设置面板保持打开不闪退", async () => {
    const doc = makeFlowDoc();
    await renderReader(doc);
    await clickMode("逐段");

    const trigger = host.querySelector<HTMLButtonElement>('button[aria-label="阅读设置"]')!;
    await act(async () => trigger.click());
    const pop = document.querySelector<HTMLDivElement>(".flow-prefs-pop")!;
    expect(pop).not.toBeNull();

    // 模拟切换样式同时正文滚动容器因重排锚点触发 scroll 事件
    const plainBtn = Array.from(pop.querySelectorAll<HTMLButtonElement>("button")).find(
      (btn) => btn.textContent?.trim() === "简洁无框",
    )!;
    await act(async () => {
      plainBtn.click();
      host.querySelector<HTMLDivElement>(".flow-scroller")?.dispatchEvent(new Event("scroll"));
    });

    // 面板保持打开，可继续切换回「卡片虚线」
    expect(document.querySelector(".flow-prefs-pop")).not.toBeNull();
    const cardBtn = Array.from(document.querySelectorAll<HTMLButtonElement>(".flow-prefs-pop button")).find(
      (btn) => btn.textContent?.trim() === "卡片虚线",
    )!;
    await act(async () => cardBtn.click());
    expect(cardBtn.getAttribute("aria-pressed")).toBe("true");
  });
});
