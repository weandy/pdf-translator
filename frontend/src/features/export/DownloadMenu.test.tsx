import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterAll, afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import { api } from "@/shared/api/client";
import { ToastProvider } from "@/shared/feedback/Toast";

import { DownloadFormatSelect } from "./DownloadChoice";
import { DownloadMenu } from "./DownloadMenu";
import { clearMarkdownCopyCache } from "./useMarkdownCopy";

function fireClick(el: HTMLElement) {
  el.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true }));
}

describe("导出菜单（复制 Markdown + 正交 4 格式）与首页 2 项零回归", () => {
  let host: HTMLDivElement;
  let root: Root;

  beforeAll(() => Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true }));
  afterAll(() => Reflect.deleteProperty(globalThis, "IS_REACT_ACT_ENVIRONMENT"));

  beforeEach(() => {
    vi.useFakeTimers();
    clearMarkdownCopyCache();
    host = document.createElement("div");
    document.body.appendChild(host);
    root = createRoot(host);
    vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    host.remove();
    clearMarkdownCopyCache();
    vi.restoreAllMocks();
    vi.useRealTimers();
  });

  it("顶栏按钮文案为「导出」，菜单首项置顶复制 Markdown 并支持正交 PDF/重排/Markdown 导出", async () => {
    vi.spyOn(api, "flowMarkdown").mockResolvedValue("# 预取内容\n");
    const startExport = vi.spyOn(api, "startExport").mockResolvedValue({
      status: "ready",
      detail: "",
      snapshot: "abcdef0123456789",
      filename: "paper-reflow.pdf",
      download_url: "/api/jobs/job-x/export?format=reflow_pdf&mode=dual&snapshot=abcdef0123456789",
      size_bytes: 512,
    });

    await act(async () => {
      root.render(
        <ToastProvider>
          <DownloadMenu jobId="job-x" defaultMarkdownMode="dual" markdownVersion="abcdef0123456789" />
        </ToastProvider>,
      );
    });

    const trigger = host.querySelector<HTMLButtonElement>("button.toolbar-download-btn")!;
    expect(trigger.textContent?.trim()).toBe("导出");

    await act(async () => trigger.click());
    const menu = document.querySelector<HTMLDivElement>('.download-menu[role="menu"]')!;
    expect(menu).not.toBeNull();

    const menuItems = [...menu.querySelectorAll<HTMLElement>('[role="menuitem"]')];
    // 1 复制 Markdown + 5 下载 PDF (保版式 3 + 重排 2) + 1 离线精读网页 (.html) + 2 下载 Markdown (.md / .zip) = 9 项
    expect(menuItems).toHaveLength(9);
    expect(menuItems[0]!.textContent).toContain("复制 Markdown");

    // 点击「单栏重排 PDF（双语）」触发 format="reflow_pdf"，副文案为译文在上、原文在下
    const reflowDual = menuItems.find((el) => el.textContent?.includes("单栏重排 PDF（双语）"))!;
    expect(reflowDual.textContent).toContain("A4 单栏重排，译文在上、原文在下");
    await act(async () => fireClick(reflowDual));
    expect(startExport).toHaveBeenCalledWith("job-x", "dual", "right", expect.any(AbortSignal), "reflow_pdf");

    // 点击「逐段精读网页（.html）」触发 format="html"
    const flowHtml = menuItems.find((el) => el.textContent?.includes("逐段精读网页（.html）"))!;
    expect(flowHtml).toBeDefined();
    expect(flowHtml.textContent).toContain("离线单文件，含目录、图表放大与双语切换");
    await act(async () => fireClick(flowHtml));
    expect(startExport).toHaveBeenLastCalledWith("job-x", "dual", "right", expect.any(AbortSignal), "html");

    // 切菜单内 Markdown 开关为「仅译文」后点 Markdown 含图包 (.zip)
    const monoToggle = [...menu.querySelectorAll<HTMLButtonElement>(".download-menu-copy-head button")].find(
      (b) => b.textContent === "仅译文",
    )!;
    await act(async () => monoToggle.click());
    const mdZip = [...menu.querySelectorAll<HTMLElement>('[role="menuitem"]')].find((el) =>
      el.textContent?.includes("Markdown 含图包（.zip）"),
    )!;
    await act(async () => fireClick(mdZip));
    expect(startExport).toHaveBeenLastCalledWith("job-x", "mono", "right", expect.any(AbortSignal), "markdown_zip");
  });

  it("逐段精读网页（.html）导出展示专属准备文案与失效兜底文案", async () => {
    vi.spyOn(api, "flowMarkdown").mockResolvedValue("# 预取内容\n");
    let resolveStart!: (value: Awaited<ReturnType<typeof api.startExport>>) => void;
    vi.spyOn(api, "startExport").mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveStart = resolve;
        }),
    );

    await act(async () => {
      root.render(
        <ToastProvider>
          <DownloadMenu jobId="job-html" defaultMarkdownMode="dual" markdownVersion="abcdef0123456789" />
        </ToastProvider>,
      );
    });
    await act(async () => host.querySelector<HTMLButtonElement>("button.toolbar-download-btn")!.click());
    const flowHtml = [...document.querySelectorAll<HTMLElement>('.download-menu [role="menuitem"]')].find((el) =>
      el.textContent?.includes("逐段精读网页（.html）"),
    )!;
    await act(async () => fireClick(flowHtml));
    expect(host.querySelector('[role="status"]')?.textContent).toContain("正在准备精读网页…");

    // 服务端返回非 preparing/ready 且无 detail 时，回退「精读网页准备失效，请重新下载」
    await act(async () => {
      resolveStart({ status: "failed", detail: "", snapshot: "snap-html" });
      await Promise.resolve();
    });
    expect(host.querySelector('[role="status"]')?.textContent).toContain("精读网页准备失效，请重新下载");
  });

  it("冷请求剪贴板拒权后保持菜单打开并聚焦「已就绪，再点一次复制」，二次点击同步复制成功", async () => {
    let resolveMd!: (text: string) => void;
    vi.spyOn(api, "flowMarkdown").mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveMd = resolve;
        }),
    );
    const write = vi.fn().mockRejectedValue(new DOMException("NotAllowed", "NotAllowedError"));
    const writeText = vi.fn().mockResolvedValue(undefined);
    const FakeClipboardItem = vi.fn(function (this: Record<string, unknown>, items: Record<string, unknown>) {
      this.items = items;
    });
    Object.defineProperty(navigator, "clipboard", { configurable: true, value: { write, writeText } });
    Object.defineProperty(window, "ClipboardItem", { configurable: true, value: FakeClipboardItem });

    await act(async () => {
      root.render(
        <ToastProvider>
          <DownloadMenu jobId="job-copy-ui" defaultMarkdownMode="dual" markdownVersion="abcdef0123456789" />
        </ToastProvider>,
      );
    });

    // 打开菜单触发在途预取（尚未完成），点击复制复用同一在途冷请求
    await act(async () => host.querySelector<HTMLButtonElement>("button.toolbar-download-btn")!.click());
    const copyBtn = document.querySelector<HTMLButtonElement>(".download-copy-btn")!;
    await act(async () => copyBtn.click());
    await act(async () => {
      resolveMd("# 内容\n");
      await Promise.resolve();
    });

    // 菜单保持打开，按钮切换高对比态并聚焦
    expect(document.querySelector('.download-menu[role="menu"]')).not.toBeNull();
    expect(copyBtn.classList.contains("ready")).toBe(true);
    expect(copyBtn.textContent).toContain("已就绪，再点一次复制");
    expect(document.activeElement).toBe(copyBtn);

    // 二次点击命中缓存，走同步 writeText 成功
    await act(async () => copyBtn.click());
    expect(writeText).toHaveBeenCalledWith("# 内容\n");
    expect(copyBtn.textContent).toContain("已复制 Markdown");
  });

  it("异步导出轮询：expired 自动重启一次、ready 严格用服务端 download_url、failed 展示 detail", async () => {
    vi.spyOn(api, "flowMarkdown").mockResolvedValue("# 内容\n");
    const startExport = vi
      .spyOn(api, "startExport")
      .mockResolvedValueOnce({ status: "preparing", detail: "", snapshot: "snap1" })
      .mockResolvedValueOnce({
        status: "ready",
        detail: "",
        snapshot: "snap2",
        filename: "paper.md",
        download_url: "/api/jobs/job-poll/flow/markdown?mode=dual&v=snap2&download=true",
        size_bytes: 64,
      });
    vi.spyOn(api, "exportStatus").mockResolvedValueOnce({ status: "expired", detail: "", snapshot: "snap1" });

    await act(async () => {
      root.render(
        <ToastProvider>
          <DownloadMenu jobId="job-poll" defaultMarkdownMode="dual" markdownVersion="abcdef0123456789" />
        </ToastProvider>,
      );
    });
    await act(async () => host.querySelector<HTMLButtonElement>("button.toolbar-download-btn")!.click());
    const mdPlain = [...document.querySelectorAll<HTMLElement>('.download-menu [role="menuitem"]')].find((el) =>
      el.textContent?.includes("Markdown 纯文本（.md）"),
    )!;
    await act(async () => {
      fireClick(mdPlain);
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1600);
    });

    expect(startExport).toHaveBeenCalledTimes(2);
    const clickMock = vi.mocked(HTMLAnchorElement.prototype.click);
    expect(clickMock).toHaveBeenCalledTimes(1);
    expect((clickMock.mock.contexts[0] as HTMLAnchorElement).getAttribute("href")).toBe(
      "/api/jobs/job-poll/flow/markdown?mode=dual&v=snap2&download=true",
    );

    // failed 展示服务端 detail
    startExport.mockResolvedValueOnce({ status: "failed", detail: "磁盘空间不足", snapshot: "snap3" });
    await act(async () => fireClick(mdPlain));
    expect(host.querySelector('[role="status"]')?.textContent).toContain("磁盘空间不足");
  });

  it("P2 回归守卫：首页 DownloadFormatSelect 保持仅 2 项（双语 / 仅译文）", async () => {
    await act(async () => {
      root.render(<DownloadFormatSelect mode="dual" onChange={() => {}} />);
    });
    const options = [...host.querySelectorAll("select option")].map((opt) => ({
      value: (opt as HTMLOptionElement).value,
      label: opt.textContent,
    }));
    expect(options).toEqual([
      { value: "dual", label: "双语（左原文·右译文）" },
      { value: "mono", label: "仅译文" },
    ]);
  });
});
