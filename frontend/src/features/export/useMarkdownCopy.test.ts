import { act, createElement } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterAll, afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import { api, ApiError, type ExportMode } from "@/shared/api/client";
import { ToastProvider } from "@/shared/feedback/Toast";

import { clearMarkdownCopyCache, useMarkdownCopy } from "./useMarkdownCopy";

interface HarnessProps {
  jobId: string;
  mode: ExportMode;
  markdownVersion: string | null;
  inFlowView?: boolean;
  menuOpen?: boolean;
  onRefreshDocument?: () => Promise<string | null>;
}

function Harness(props: HarnessProps) {
  const { status, error, copy } = useMarkdownCopy(props);
  return createElement(
    "div",
    null,
    createElement("span", { "data-testid": "status" }, status),
    createElement("span", { "data-testid": "error" }, error),
    createElement("button", { type: "button", "data-testid": "copy", onClick: () => void copy() }, "复制"),
  );
}

describe("useMarkdownCopy 缓存、预取、降级复制与 409 重试", () => {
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
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    host.remove();
    clearMarkdownCopyCache();
    vi.restoreAllMocks();
    vi.useRealTimers();
  });

  async function render(props: HarnessProps) {
    await act(async () => {
      root.render(createElement(ToastProvider, null, createElement(Harness, props)));
    });
  }

  it("进入逐段视图空闲 600ms 静默预取并命中缓存同步 writeText", async () => {
    const flowMd = vi.spyOn(api, "flowMarkdown").mockResolvedValue("# 合成文档\n");
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText } });

    await render({ jobId: "job-1", mode: "dual", markdownVersion: "aaaa1111bbbb2222", inFlowView: true });
    expect(flowMd).not.toHaveBeenCalled();

    await act(async () => {
      await vi.advanceTimersByTimeAsync(600);
    });
    expect(flowMd).toHaveBeenCalledTimes(1);
    expect(flowMd).toHaveBeenCalledWith("job-1", { mode: "dual", v: "aaaa1111bbbb2222" });

    // 命中缓存：点击同步写入剪贴板，不重复请求接口
    await act(async () => {
      host.querySelector<HTMLButtonElement>('[data-testid="copy"]')!.click();
    });
    expect(flowMd).toHaveBeenCalledTimes(1);
    expect(writeText).toHaveBeenCalledWith("# 合成文档\n");
    expect(host.querySelector('[data-testid="status"]')?.textContent).toBe("copied");
  });

  it("冷请求支持 ClipboardItem 时在点击回调内同步提交 Blob Promise", async () => {
    let resolveMd!: (text: string) => void;
    vi.spyOn(api, "flowMarkdown").mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveMd = resolve;
        }),
    );
    const write = vi.fn().mockResolvedValue(undefined);
    const FakeClipboardItem = vi.fn(function (this: Record<string, unknown>, items: Record<string, unknown>) {
      this.items = items;
    });
    Object.defineProperty(navigator, "clipboard", { configurable: true, value: { write } });
    Object.defineProperty(window, "ClipboardItem", { configurable: true, value: FakeClipboardItem });

    await render({ jobId: "job-cold", mode: "mono", markdownVersion: "1111222233334444" });
    await act(async () => {
      host.querySelector<HTMLButtonElement>('[data-testid="copy"]')!.click();
    });
    // 点击同步提交了 ClipboardItem，且传入了 Promise
    expect(FakeClipboardItem).toHaveBeenCalledTimes(1);
    expect(write).toHaveBeenCalledTimes(1);

    await act(async () => {
      resolveMd("正文内容\n");
      await Promise.resolve();
    });
    expect(host.querySelector('[data-testid="status"]')?.textContent).toBe("copied");
  });

  it("ClipboardItem 拒权时切换为 ready-to-copy，再点一次同步复制成功", async () => {
    vi.spyOn(api, "flowMarkdown").mockResolvedValue("二次点击复制内容\n");
    const write = vi.fn().mockRejectedValue(new DOMException("NotAllowed", "NotAllowedError"));
    const writeText = vi.fn().mockResolvedValue(undefined);
    const FakeClipboardItem = vi.fn(function (this: Record<string, unknown>, items: Record<string, unknown>) {
      this.items = items;
    });
    Object.defineProperty(navigator, "clipboard", { configurable: true, value: { write, writeText } });
    Object.defineProperty(window, "ClipboardItem", { configurable: true, value: FakeClipboardItem });

    await render({ jobId: "job-fallback", mode: "dual", markdownVersion: "5555666677778888" });
    await act(async () => {
      host.querySelector<HTMLButtonElement>('[data-testid="copy"]')!.click();
    });
    expect(host.querySelector('[data-testid="status"]')?.textContent).toBe("ready-to-copy");

    // 第二次点击命中缓存，走同步 writeText 成功
    await act(async () => {
      host.querySelector<HTMLButtonElement>('[data-testid="copy"]')!.click();
    });
    expect(writeText).toHaveBeenCalledWith("二次点击复制内容\n");
    expect(host.querySelector('[data-testid="status"]')?.textContent).toBe("copied");
  });

  it("遇 markdownVersion=null 或 409 Conflict 时刷新 /document 并最多自动重试 1 次", async () => {
    const flowMd = vi
      .spyOn(api, "flowMarkdown")
      .mockRejectedValueOnce(new ApiError(409, "快照已过期"))
      .mockResolvedValueOnce("最新快照内容\n");
    const refresh = vi.fn().mockResolvedValue("9999aaaabbbbcccc");
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText } });
    Object.defineProperty(window, "ClipboardItem", { configurable: true, value: undefined });

    await render({
      jobId: "job-409",
      mode: "dual",
      markdownVersion: "0000111122223333",
      onRefreshDocument: refresh,
    });
    await act(async () => {
      host.querySelector<HTMLButtonElement>('[data-testid="copy"]')!.click();
    });
    expect(refresh).toHaveBeenCalledTimes(1);
    expect(flowMd).toHaveBeenCalledTimes(2);
    expect(flowMd).toHaveBeenLastCalledWith("job-409", { mode: "dual", v: "9999aaaabbbbcccc" });
    expect(writeText).toHaveBeenCalledWith("最新快照内容\n");
    expect(host.querySelector('[data-testid="status"]')?.textContent).toBe("copied");

    // 连续两次 409 不会无限重试
    clearMarkdownCopyCache();
    flowMd.mockReset();
    flowMd.mockRejectedValue(new ApiError(409, "仍过期"));
    refresh.mockClear();
    await act(async () => {
      host.querySelector<HTMLButtonElement>('[data-testid="copy"]')!.click();
    });
    expect(refresh).toHaveBeenCalledTimes(1);
    expect(flowMd).toHaveBeenCalledTimes(2);
    expect(host.querySelector('[data-testid="status"]')?.textContent).toBe("error");
  });
});
