import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { api, ApiError, blockImageUrl, exportUrl, setAuthHeaders, subscribeJob } from "@/shared/api/client";

it("父任务已完成但补翻仍在运行时，继续接收 SSE 直到补翻结束", () => {
  class MockEventSource {
    static current: MockEventSource;
    close = vi.fn();
    onmessage?: (event: MessageEvent) => void;

    constructor(public readonly url: string) {
      MockEventSource.current = this;
    }
  }
  vi.stubGlobal("EventSource", MockEventSource);
  try {
    const onJob = vi.fn();
    subscribeJob("synthetic", onJob);
    const stream = MockEventSource.current;
    expect(stream.url).toBe("/api/jobs/synthetic/events");
    const running = { status: "done", active_expansion: { status: "running", progress: 0.2 } };
    const progress = { ...running, active_expansion: { status: "running", progress: 0.7 } };
    const complete = { status: "done", active_expansion: null };
    for (const job of [running, progress]) {
      stream.onmessage?.(new MessageEvent("message", { data: JSON.stringify(job) }));
      expect(stream.close).not.toHaveBeenCalled();
    }
    stream.onmessage?.(new MessageEvent("message", { data: JSON.stringify(complete) }));
    expect(stream.close).toHaveBeenCalledOnce();
    expect(onJob.mock.calls).toEqual([[running], [progress], [complete]]);
  } finally {
    vi.unstubAllGlobals();
  }
});

function headerKeys(call: unknown[]): string[] {
  const init = (call[1] ?? {}) as RequestInit;
  const headers = new Headers(init.headers);
  return [...headers.keys()].map((key) => key.toLowerCase());
}

function hasLlmHeader(call: unknown[]): boolean {
  return headerKeys(call).some((key) => key.startsWith("x-llm-"));
}

function hasPersonalCredentialHeader(call: unknown[]): boolean {
  return headerKeys(call).some(
    (key) => key.startsWith("x-llm-") || key.startsWith("x-parser-") || key.startsWith("x-paddle-"),
  );
}

describe("接口客户端凭据隔离（默认不发送个人 Key）", () => {
  const fetchMock = vi.fn();

  beforeEach(() => {
    setAuthHeaders(() => ({
      "X-LLM-Protocol": "anthropic",
      "X-LLM-Base-URL": "https://personal.example.invalid",
      "X-LLM-Model": "claude-personal",
      "X-LLM-Key": "sk-personal-secret",
      "X-Parser-Key": "mineru-personal-token",
      "X-Parser-Base-URL": "https://mineru.net",
      "X-Paddle-Key": "paddle-personal-token",
    }));
    fetchMock.mockReset();
    fetchMock.mockImplementation(async (url: string) => {
      if (url.endsWith("/visits") || url.includes("/api/jobs/del-job")) {
        return new Response(null, { status: 204 });
      }
      return new Response(JSON.stringify({ ok: true, models: [], entries: [], segments: [] }), { status: 200 });
    });
    vi.stubGlobal("fetch", fetchMock);
  });

  afterEach(() => {
    setAuthHeaders(() => ({}));
    vi.unstubAllGlobals();
  });

  it("只读与非模型接口默认不发送任何 X-LLM-* 或 X-Parser-Key 头", async () => {
    await api.health();
    await api.config();
    await api.stats(7);
    await api.recordVisit({
      event_id: "00000000-0000-4000-8000-000000000001",
      visitor_id: "00000000-0000-4000-8000-000000000002",
    });
    await api.estimate(10, "default", "deepseek-flash");
    await api.job("job-1");
    await api.deleteJob("del-job");
    await api.cancelJob("job-1");
    await api.document("job-1");
    await api.editSegment("seg-1", "新译文");
    await api.jobTerms("job-1");
    await api.prepareExport("job-1", "mono");
    await api.revisions("job-1");
    await api.revert(1);

    expect(fetchMock).toHaveBeenCalledTimes(14);
    for (const call of fetchMock.mock.calls) {
      expect(hasLlmHeader(call), String(call[0])).toBe(false);
      expect(headerKeys(call), String(call[0])).not.toContain("x-parser-key");
    }
  });

  it("免费任务全生命周期（建任务、重试、单段重翻、批量重翻）与规则解析术语均不发送 X-LLM-* / X-Parser-* / X-Paddle-* 头", async () => {
    const file = new File(["pdf"], "paper.pdf", { type: "application/pdf" });
    const glossary = new File(["term,术语"], "terms.csv", { type: "text/csv" });
    const auth = vi.fn(() => ({ "X-LLM-Key": "synthetic-personal-key" }));
    setAuthHeaders(auth);

    await api.createJob(file, { cloud_consent: true }, { mode: "free" });
    await api.createJob(
      file,
      { cloud_consent: true },
      {
        mode: "free",
        headers: {
          "X-LLM-Key": "sk-explicit",
          "X-Parser-Key": "tok-explicit",
          "X-Parser-Base-URL": "https://mineru.net",
          "X-Paddle-Key": "pad-explicit",
        },
      },
    );
    await api.retryJob("job-free", { mode: "free" });
    await api.retryJob("job-free", { channelMode: "free" });
    await api.retranslate("seg-1", "default", { a: "甲" }, { mode: "free" });
    await api.retranslate("seg-1", "careful", { a: "甲" }, { channelMode: "free" });
    await api.retranslateMany("job-free", ["seg-1"], { a: "甲" }, { mode: "free" });
    await api.retranslateMany("job-free", ["seg-1"], { a: "甲" }, { channelMode: "free" });
    await api.parseGlossary(glossary, false);

    expect(fetchMock).toHaveBeenCalledTimes(9);
    expect(auth).not.toHaveBeenCalled();
    for (const call of fetchMock.mock.calls) {
      expect(hasLlmHeader(call), String(call[0])).toBe(false);
      expect(hasPersonalCredentialHeader(call), String(call[0])).toBe(false);
    }

    // 免费任务创建携带 X-Translation-Mode: free，但不携带任何个人解析头
    const createHeaders = new Headers(fetchMock.mock.calls[0]![1].headers);
    expect(createHeaders.get("X-Translation-Mode")).toBe("free");
    expect(createHeaders.get("X-Parser-Key")).toBeNull();
    expect(createHeaders.get("X-Parser-Base-URL")).toBeNull();

    const explicitFreeHeaders = new Headers(fetchMock.mock.calls[1]![1].headers);
    expect(explicitFreeHeaders.get("X-Translation-Mode")).toBe("free");
    expect(explicitFreeHeaders.get("X-Parser-Key")).toBeNull();
    expect(explicitFreeHeaders.get("X-Paddle-Key")).toBeNull();

    const retryHeaders = new Headers(fetchMock.mock.calls[2]![1].headers);
    expect(retryHeaders.get("X-Parser-Key")).toBeNull();
    expect(retryHeaders.get("X-Parser-Base-URL")).toBeNull();

    // 规则解析术语既不发 X-LLM-* 也不发 X-Parser-*
    expect(headerKeys(fetchMock.mock.calls[8]!)).not.toContain("x-parser-key");
  });

  it("补翻发送 JSON，免费任务不读取个人凭据", async () => {
    const auth = vi.fn(() => ({ "X-LLM-Key": "synthetic-personal-key" }));
    setAuthHeaders(auth);

    await api.expandPages("job-free", null, "free");
    await api.expandPages("job-byok", [2, 4], "byok");

    expect(auth).toHaveBeenCalledOnce();
    const [free, byok] = fetchMock.mock.calls;
    expect(free?.[0]).toBe("/api/jobs/job-free/expand-pages");
    expect(free?.[1]).toMatchObject({
      method: "POST", body: '{"pages":null}', headers: { "Content-Type": "application/json" },
    });
    expect(hasPersonalCredentialHeader(free!)).toBe(false);
    expect(byok?.[1]).toMatchObject({
      method: "POST", body: '{"pages":[2,4]}',
      headers: { "Content-Type": "application/json", "X-LLM-Key": "synthetic-personal-key" },
    });
  });

  it("BYOK 模式与 AI 解析术语正常携带浏览器中的 X-LLM-Key", async () => {
    const file = new File(["pdf"], "paper.pdf", { type: "application/pdf" });
    const glossary = new File(["term: 术语"], "terms.txt", { type: "text/plain" });

    await api.createJob(file, { cloud_consent: true }, { mode: "byok" });
    await api.retryJob("job-byok");
    await api.retryJob("job-byok", { channelMode: "byok" });
    await api.retranslate("seg-1", "default", { a: "甲" }, { channelMode: "byok" });
    await api.retranslateMany("job-byok", ["seg-1"], { a: "甲" }, { channelMode: "byok" });
    await api.parseGlossary(glossary, true);

    expect(fetchMock).toHaveBeenCalledTimes(6);
    for (const call of fetchMock.mock.calls) {
      const headers = new Headers(call[1].headers);
      expect(headers.get("X-LLM-Key"), String(call[0])).toBe("sk-personal-secret");
    }
  });

  it("支持正交导出 format、blockImageUrl 版本参数与 flowMarkdown 409 可区分错误", async () => {
    expect(exportUrl("job-1", "mono")).toBe("/api/jobs/job-1/export?mode=mono");
    expect(exportUrl("job-1", "dual", "left")).toBe("/api/jobs/job-1/export?mode=dual&side=left");
    expect(exportUrl("job-1", "dual", "right", "reflow_pdf")).toBe("/api/jobs/job-1/export?mode=dual&format=reflow_pdf");
    expect(exportUrl("job-1", "dual", "right", "html")).toBe("/api/jobs/job-1/export?mode=dual&format=html");
    expect(exportUrl("job-1", "mono", "right", "markdown_zip")).toBe("/api/jobs/job-1/export?mode=mono&format=markdown_zip");

    expect(blockImageUrl("job-1", "fig/1")).toBe("/api/jobs/job-1/blocks/fig%2F1.png");
    expect(blockImageUrl("job-1", "fig1", true)).toBe("/api/jobs/job-1/blocks/fig1.png?download=true");
    expect(blockImageUrl("job-1", "fig1", { v: 3, download: true })).toBe("/api/jobs/job-1/blocks/fig1.png?v=3&download=true");

    const controller = new AbortController();
    await api.startExport("job-1", "dual", "right", controller.signal, "reflow_pdf");
    expect(fetchMock.mock.calls.at(-1)?.[0]).toBe("/api/jobs/job-1/export/start?mode=dual&side=right&format=reflow_pdf");
    await api.startExport("job-1", "dual", "right", controller.signal, "html");
    expect(fetchMock.mock.calls.at(-1)?.[0]).toBe("/api/jobs/job-1/export/start?mode=dual&side=right&format=html");
    await api.exportStatus("job-1", "dual", "right", "snap-html", controller.signal, "html");
    expect(fetchMock.mock.calls.at(-1)?.[0]).toBe(
      "/api/jobs/job-1/export/status?mode=dual&side=right&snapshot=snap-html&format=html",
    );
    await api.exportStatus("job-1", "mono", "right", "snap1", controller.signal, "markdown");
    expect(fetchMock.mock.calls.at(-1)?.[0]).toBe(
      "/api/jobs/job-1/export/status?mode=mono&side=right&snapshot=snap1&format=markdown",
    );

    fetchMock.mockResolvedValueOnce(new Response("# 标题\n", { status: 200 }));
    const md = await api.flowMarkdown("job-1", { mode: "dual", v: "0123456789abcdef" });
    expect(md).toBe("# 标题\n");
    expect(fetchMock.mock.calls.at(-1)?.[0]).toBe("/api/jobs/job-1/flow/markdown?mode=dual&v=0123456789abcdef");

    fetchMock.mockResolvedValueOnce(new Response(JSON.stringify({ detail: "快照已过期" }), { status: 409 }));
    await expect(api.flowMarkdown("job-1", { mode: "mono", v: "0123456789abcdef" })).rejects.toMatchObject({
      status: 409,
      message: "快照已过期",
    });
    fetchMock.mockResolvedValueOnce(new Response(JSON.stringify({ detail: "stale" }), { status: 409 }));
    await expect(api.flowMarkdown("job-1", { mode: "mono", v: "0123456789abcdef" })).rejects.toBeInstanceOf(ApiError);
  });
});
