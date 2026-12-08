import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterAll, afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import type { Revision } from "@/shared/api/client";
import { ConfirmProvider } from "@/shared/feedback/ConfirmDialog";

import { RevisionList } from "./RevisionList";

const revision = (overrides: Partial<Revision> = {}): Revision => ({
  id: 1,
  segment_id: "synthetic",
  action: "retranslate",
  before: "采用旧方法求解。",
  after: "采用新方法求解。",
  before_status: "done",
  after_status: "done",
  reverts: null,
  reverted_by: null,
  created_at: "2026-01-01T00:00:00Z",
  ...overrides,
});

describe("修改记录的变化展示", () => {
  let host: HTMLDivElement;
  let root: Root;
  beforeAll(() => Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true }));
  afterAll(() => Reflect.deleteProperty(globalThis, "IS_REACT_ACT_ENVIRONMENT"));
  beforeEach(() => {
    host = document.createElement("div");
    root = createRoot(host);
  });
  afterEach(async () => {
    await act(async () => root.unmount());
    vi.restoreAllMocks();
  });

  async function render(revisions = [revision()], onRevert = vi.fn().mockResolvedValue(undefined), onOpen = vi.fn()) {
    await act(async () =>
      root.render(
        <ConfirmProvider><RevisionList
          revisions={revisions}
          labels={{ synthetic: "第 1 页：合成段落" }}
          onRevert={onRevert}
          onOpen={onOpen}
        /></ConfirmProvider>,
      ),
    );
    return { onRevert, onOpen };
  }

  it("折叠预览仅强调变化字符，完整前后对比保持相同内容普通显示", async () => {
    await render();
    const preview = host.querySelector('[aria-label="译文变化预览"]')!;
    expect(preview.querySelector("del")?.textContent).toBe("旧");
    expect(preview.querySelector("ins")?.textContent).toBe("新");
    expect(host.textContent).toContain("用粗体、浅底和点状下划线标记");
    expect(host.querySelector("details")?.open).toBe(false);
    await act(async () => host.querySelector("summary")!.click());
    expect(host.querySelector("details")?.open).toBe(true);
    expect(host.querySelector('[aria-label="修改前译文"]')?.textContent).toBe("采用旧方法求解。");
    expect(host.querySelector('[aria-label="修改后译文"]')?.textContent).toBe("采用新方法求解。");
    expect(host.querySelector('[aria-label="修改前译文"] ins')).toBeNull();
    expect(host.querySelector('[aria-label="修改后译文"] del')).toBeNull();
  });

  it("段尾变化直接出现在预览，完整对比不再截断到80字", async () => {
    const prefix = "合成的相同上下文".repeat(30);
    await render([revision({ before: `${prefix}旧段尾`, after: `${prefix}新段尾` })]);
    expect(host.querySelector('[aria-label="译文变化预览"]')?.textContent).toContain("旧新段尾");
    expect(host.querySelector('[aria-label="修改后译文"]')?.textContent).toBe(`${prefix}新段尾`);
  });

  it("失败重翻而内容未变时明确说明，不把整段都标为新增", async () => {
    await render([revision({ before: "上次有效译文", after: "上次有效译文" })]);
    expect(host.textContent).toContain("译文内容未变化");
    expect(host.querySelector('[aria-label="译文变化预览"]')).toBeNull();
    expect(host.querySelector('[aria-label="修改后译文"] ins')).toBeNull();
  });

  it("完整新增、删除及公式原样展示，文本中的HTML不作为标签执行", async () => {
    await render([revision({ before: null, after: "<m12/><img src=x onerror=alert(1)>" })]);
    expect(host.querySelector('[aria-label="修改前译文"]')?.textContent).toBe("（空）");
    expect(host.querySelector('[aria-label="修改后译文"] ins')?.textContent).toBe("<m12/><img src=x onerror=alert(1)>");
    expect(host.querySelector("img")).toBeNull();
    await render([revision({ before: "删除全文", after: null })]);
    expect(host.querySelector('[aria-label="修改前译文"] del')?.textContent).toBe("删除全文");
    expect(host.querySelector('[aria-label="修改后译文"]')?.textContent).toBe("（空）");
  });

  it("保留定位、撤回和已撤回状态的操作约束", async () => {
    const current = revision();
    const { onRevert, onOpen } = await render([current]);
    await act(async () => host.querySelector<HTMLButtonElement>(".rev-target")!.click());
    expect(onOpen).toHaveBeenCalledWith("synthetic");
    await act(async () => [...host.querySelectorAll("button")].find((b) => b.textContent === "撤回这一步")!.click());
    expect(onRevert).toHaveBeenCalledWith(current);
    await render([revision({ reverted_by: 2 })]);
    expect(host.querySelector("li.voided")).not.toBeNull();
    expect(host.textContent).toContain("已撤回");
    expect([...host.querySelectorAll("button")].some((b) => b.textContent === "撤回这一步")).toBe(false);
  });

  it("撤回有后续修改的步骤需要确认", async () => {
    const previous = revision();
    const { onRevert } = await render([previous, revision({ id: 2 }), revision({ id: 3 })]);
    const button = host.querySelectorAll<HTMLButtonElement>(".rev-head button")[2]!;
    await act(async () => button.click());
    expect(document.querySelector("dialog")?.textContent).toContain("还有 2 次修改");
    await act(async () => document.querySelector<HTMLButtonElement>("dialog button:first-child")!.click());
    expect(onRevert).not.toHaveBeenCalled();
    await act(async () => button.click());
    await act(async () => document.querySelector<HTMLButtonElement>("dialog button:last-child")!.click());
    expect(onRevert).toHaveBeenCalledExactlyOnceWith(previous);
  });

  it("长段落的完整对比说明按整块标记，空记录保持原提示", async () => {
    await render([revision({ before: "甲".repeat(1000), after: "乙".repeat(1000) })]);
    expect(host.textContent).toContain("段落较长，按整块标记变化");
    await render([]);
    expect(host.textContent).toBe("还没有手动修改。");
  });

  it("已撤回的历史版本支持恢复此版本，最新撤回记录支持撤销撤回", async () => {
    const onRestore = vi.fn().mockResolvedValue(undefined);
    const v1 = revision({ id: 1, before: "初始版", after: "版本一", reverted_by: 3 });
    const v2 = revision({ id: 2, before: "版本一", after: "版本二", reverted_by: 3 });
    const undo = revision({ id: 3, action: "revert", reverts: 1, before: "版本二", after: "初始版", reverted_by: null });
    await act(async () =>
      root.render(
        <ConfirmProvider>
          <RevisionList
            revisions={[v1, v2, undo]}
            currentTargets={{ synthetic: "初始版" }}
            onRevert={vi.fn().mockResolvedValue(undefined)}
            onRestore={onRestore}
          />
        </ConfirmProvider>,
      ),
    );
    expect(host.textContent).toContain("当前版本");
    const restoreBtns = [...host.querySelectorAll("button")].filter((b) => b.textContent === "恢复此版本");
    expect(restoreBtns).toHaveLength(2);
    // 逆序渲染：第一个「恢复此版本」对应 v2（版本二）
    await act(async () => restoreBtns[0]!.click());
    expect(onRestore).toHaveBeenCalledWith(v2, "版本二");

    const redoBtn = [...host.querySelectorAll("button")].find((b) => b.textContent === "撤销撤回")!;
    expect(redoBtn).toBeDefined();
    await act(async () => redoBtn.click());
    expect(onRestore).toHaveBeenCalledWith(undo, "版本二");
  });

  it("支持公式 diff（KaTeX 视觉对比 + LaTeX 源码差异）、仅改公式摘要、历史未记录提示及恢复透传 formulas", async () => {
    const onRestore = vi.fn().mockResolvedValue(undefined);
    const formulaOnlyRev = revision({
      id: 10,
      action: "edit",
      before: "能量为 <m1/> 且满足 <m2/>。",
      after: "能量为 <m1/> 且满足 <m2/>。",
      before_formulas: { m1: "E=mc", m2: "a+b" },
      after_formulas: { m1: "E=mc^2", m2: "a+b" },
      reverted_by: 11,
    });
    const undoFormulaRev = revision({
      id: 11,
      action: "revert",
      reverts: 10,
      before: "能量为 <m1/> 且满足 <m2/>。",
      after: "能量为 <m1/> 且满足 <m2/>。",
      before_formulas: { m1: "E=mc^2", m2: "a+b" },
      after_formulas: { m1: "E=mc", m2: "a+b" },
      reverted_by: null,
    });
    const legacyRev = revision({
      id: 1,
      before: "含公式 <m1/> 的旧记录",
      after: "修改后 <m1/> 的旧记录",
      before_formulas: null,
      after_formulas: null,
    });

    await act(async () =>
      root.render(
        <ConfirmProvider>
          <RevisionList
            revisions={[legacyRev, formulaOnlyRev, undoFormulaRev]}
            currentTargets={{ synthetic: "能量为 <m1/> 且满足 <m2/>。" }}
            currentFormulas={{ synthetic: { m1: "E=mc", m2: "a+b" } }}
            onRevert={vi.fn().mockResolvedValue(undefined)}
            onRestore={onRestore}
          />
        </ConfirmProvider>,
      ),
    );

    // 仅改公式时摘要展示「修改了 1 处公式」并渲染 KaTeX 与 LaTeX diff
    expect(host.textContent).toContain("修改了 1 处公式");
    expect(host.querySelectorAll(".revision-formula-katex").length).toBeGreaterThanOrEqual(2);
    expect(host.querySelector('[aria-label="公式 1 LaTeX 差异"]')?.textContent).toContain("^2");
    // 旧记录 null 清晰标注「历史公式未记录」
    expect(host.textContent).toContain("历史公式未记录");

    // 文本相同但公式不同，允许点击「恢复此版本」与「撤销撤回」并透传对应 formulas
    const restoreBtn = [...host.querySelectorAll("button")].find((b) => b.textContent === "恢复此版本")!;
    expect(restoreBtn).toBeDefined();
    await act(async () => restoreBtn.click());
    expect(onRestore).toHaveBeenCalledWith(formulaOnlyRev, "能量为 <m1/> 且满足 <m2/>。", {
      m1: "E=mc^2",
      m2: "a+b",
    });

    const redoBtn = [...host.querySelectorAll("button")].find((b) => b.textContent === "撤销撤回")!;
    expect(redoBtn).toBeDefined();
    await act(async () => redoBtn.click());
    expect(onRestore).toHaveBeenCalledWith(undoFormulaRev, "能量为 <m1/> 且满足 <m2/>。", {
      m1: "E=mc^2",
      m2: "a+b",
    });
  });
});
