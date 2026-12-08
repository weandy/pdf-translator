/**
 * 网页一键复制重组 Markdown Hook（见设计文档 §2.5 & §4.3）：
 * - 按 (jobId, mode, markdownVersion) 内存 LRU 缓存（上限 4 条，切换任务清空旧任务缓存），同键在途 Promise 复用；
 * - 进入逐段视图空闲 600ms 或打开导出菜单时静默预取；
 * - 点击复制：缓存命中同步 writeText；冷请求优先在点击回调内同步提交 ClipboardItem Blob Promise；
 *   若浏览器不支持或抛 NotAllowedError，则数据就绪后切换高对比「已就绪，再点一次复制」态供二次同步点击；
 * - 遇 markdownVersion === null 或 409 Conflict 时调用 onRefreshDocument 刷新 /document 并最多自动重试 1 次。
 */
import { useCallback, useEffect, useRef, useState } from "react";

import { api, ApiError, type ExportMode } from "@/shared/api/client";
import { useToast } from "@/shared/feedback/Toast";

export type MarkdownCopyStatus = "idle" | "loading" | "ready-to-copy" | "copied" | "error";

const MAX_CACHE_ENTRIES = 4;
const PREFETCH_IDLE_MS = 600;

const markdownCache = new Map<string, string>();
const inFlightRequests = new Map<string, Promise<string>>();
let cachedJobId: string | null = null;

function cacheKey(jobId: string, mode: ExportMode, version: string): string {
  return `${jobId}:${mode}:${version}`;
}

function syncCacheJob(jobId: string): void {
  if (cachedJobId !== null && cachedJobId !== jobId) {
    markdownCache.clear();
    inFlightRequests.clear();
  }
  cachedJobId = jobId;
}

function getCached(jobId: string, mode: ExportMode, version: string | null): string | null {
  if (!version) return null;
  syncCacheJob(jobId);
  const key = cacheKey(jobId, mode, version);
  const hit = markdownCache.get(key);
  if (hit === undefined) return null;
  // LRU 触活
  markdownCache.delete(key);
  markdownCache.set(key, hit);
  return hit;
}

function putCached(jobId: string, mode: ExportMode, version: string, text: string): void {
  syncCacheJob(jobId);
  const key = cacheKey(jobId, mode, version);
  if (markdownCache.has(key)) markdownCache.delete(key);
  markdownCache.set(key, text);
  while (markdownCache.size > MAX_CACHE_ENTRIES) {
    const oldest = markdownCache.keys().next().value;
    if (oldest === undefined) break;
    markdownCache.delete(oldest);
  }
}

/** 供单元测试或切任务时清空模块级 Markdown 缓存与在途索引。 */
export function clearMarkdownCopyCache(): void {
  markdownCache.clear();
  inFlightRequests.clear();
  cachedJobId = null;
}

function fetchDedup(jobId: string, mode: ExportMode, version: string): Promise<string> {
  syncCacheJob(jobId);
  const hit = getCached(jobId, mode, version);
  if (hit !== null) return Promise.resolve(hit);
  const key = cacheKey(jobId, mode, version);
  const existing = inFlightRequests.get(key);
  if (existing) return existing;

  const task = api
    .flowMarkdown(jobId, { mode, v: version })
    .then((text) => {
      putCached(jobId, mode, version, text);
      return text;
    })
    .finally(() => {
      if (inFlightRequests.get(key) === task) inFlightRequests.delete(key);
    });

  inFlightRequests.set(key, task);
  return task;
}

interface Options {
  jobId: string;
  mode: ExportMode;
  markdownVersion: string | null;
  inFlowView?: boolean;
  menuOpen?: boolean;
  enabled?: boolean;
  onRefreshDocument?: () => Promise<string | null>;
}

export function useMarkdownCopy({
  jobId,
  mode,
  markdownVersion,
  inFlowView = false,
  menuOpen = false,
  enabled = true,
  onRefreshDocument,
}: Options) {
  const toast = useToast();
  const [state, setState] = useState<{
    jobId: string;
    mode: ExportMode;
    version: string | null;
    status: MarkdownCopyStatus;
    error: string;
  }>({ jobId, mode, version: markdownVersion, status: "idle", error: "" });
  const readyTextRef = useRef<{ mode: ExportMode; version: string; text: string } | null>(null);
  const latestVersionRef = useRef(markdownVersion);
  const copiedTimer = useRef<ReturnType<typeof setTimeout>>(undefined);
  const activeOpRef = useRef(0);

  const isSameJob = state.jobId === jobId;
  const staleReady =
    state.status === "ready-to-copy" &&
    (state.mode !== mode || (markdownVersion !== null && state.version !== null && state.version !== markdownVersion));
  const status: MarkdownCopyStatus = !isSameJob || staleReady ? "idle" : state.status;
  const error = !isSameJob || staleReady ? "" : state.error;

  const updateState = useCallback(
    (nextStatus: MarkdownCopyStatus, nextError = "", versionOverride?: string | null) => {
      setState({
        jobId,
        mode,
        version: versionOverride !== undefined ? versionOverride : latestVersionRef.current,
        status: nextStatus,
        error: nextError,
      });
    },
    [jobId, mode],
  );

  useEffect(() => {
    latestVersionRef.current = markdownVersion;
  }, [markdownVersion]);

  useEffect(() => {
    syncCacheJob(jobId);
    readyTextRef.current = null;
  }, [jobId]);

  useEffect(() => {
    const ready = readyTextRef.current;
    if (ready && (ready.mode !== mode || (markdownVersion !== null && ready.version !== markdownVersion))) {
      readyTextRef.current = null;
    }
  }, [mode, markdownVersion]);

  useEffect(() => () => clearTimeout(copiedTimer.current), []);

  // 进入逐段视图空闲 600ms 静默预取
  useEffect(() => {
    if (!enabled || !inFlowView || !markdownVersion) return;
    if (getCached(jobId, mode, markdownVersion) !== null) return;
    const timer = setTimeout(() => {
      void fetchDedup(jobId, mode, markdownVersion).catch(() => undefined);
    }, PREFETCH_IDLE_MS);
    return () => clearTimeout(timer);
  }, [enabled, inFlowView, jobId, mode, markdownVersion]);

  // 打开导出菜单时立即静默预取当前模式
  useEffect(() => {
    if (!enabled || !menuOpen || !markdownVersion) return;
    if (getCached(jobId, mode, markdownVersion) !== null) return;
    void fetchDedup(jobId, mode, markdownVersion).catch(() => undefined);
  }, [enabled, menuOpen, jobId, mode, markdownVersion]);

  const markCopied = useCallback(
    (copiedMode: ExportMode) => {
      readyTextRef.current = null;
      updateState("copied", "");
      toast.success(copiedMode === "dual" ? "已复制双语 Markdown" : "已复制仅译文 Markdown");
      clearTimeout(copiedTimer.current);
      copiedTimer.current = setTimeout(() => {
        setState((cur) => (cur.status === "copied" ? { ...cur, status: "idle" } : cur));
      }, 1800);
    },
    [toast, updateState],
  );

  const loadWithRefreshRetry = useCallback(
    async (targetMode: ExportMode): Promise<{ text: string; version: string }> => {
      let version = latestVersionRef.current;
      if (!version) {
        if (!onRefreshDocument) {
          throw new Error("文档快照正在刷新，请稍后重试");
        }
        version = await onRefreshDocument();
        latestVersionRef.current = version;
        if (!version) {
          throw new Error("文档暂未就绪，请稍后重试");
        }
      }
      try {
        const text = await fetchDedup(jobId, targetMode, version);
        return { text, version };
      } catch (err) {
        if (err instanceof ApiError && err.status === 409 && onRefreshDocument) {
          const refreshed = await onRefreshDocument();
          latestVersionRef.current = refreshed;
          if (!refreshed) {
            throw new Error("译文刚刚更新，请稍后再试", { cause: err });
          }
          const text = await fetchDedup(jobId, targetMode, refreshed);
          return { text, version: refreshed };
        }
        throw err;
      }
    },
    [jobId, onRefreshDocument],
  );

  const copy = useCallback(async (): Promise<boolean> => {
    const op = ++activeOpRef.current;
    const currentVersion = latestVersionRef.current;
    const ready = readyTextRef.current;
    const cached =
      (ready && ready.mode === mode && (!currentVersion || ready.version === currentVersion) ? ready.text : null) ??
      getCached(jobId, mode, currentVersion);

    // 1. 缓存命中（含二次点击 ready-to-copy）：在点击回调内同步调用 writeText，保住浏览器手势权限
    if (cached !== null) {
      try {
        if (!navigator.clipboard?.writeText) throw new DOMException("Clipboard unavailable", "NotAllowedError");
        await navigator.clipboard.writeText(cached);
        if (activeOpRef.current !== op) return false;
        markCopied(mode);
        return true;
      } catch {
        if (activeOpRef.current !== op) return false;
        if (currentVersion) readyTextRef.current = { mode, version: currentVersion, text: cached };
        updateState("ready-to-copy", "浏览器未授予剪贴板权限，请再点一次复制", currentVersion);
        return false;
      }
    }

    // 2. 冷请求：优先在点击回调内同步提交 ClipboardItem Blob Promise
    updateState("loading", "");
    const fetchPromise = loadWithRefreshRetry(mode);
    const ClipboardItemCtor = (window as unknown as { ClipboardItem?: typeof ClipboardItem }).ClipboardItem;
    const canAsyncClipboardItem = Boolean(ClipboardItemCtor && typeof navigator.clipboard?.write === "function");

    if (canAsyncClipboardItem && ClipboardItemCtor) {
      let resolved: { text: string; version: string } | null = null;
      let fetchError: unknown = null;
      const guardedFetch = fetchPromise
        .then((res) => {
          resolved = res;
          return res;
        })
        .catch((err: unknown) => {
          fetchError = err;
          throw err;
        });
      // 防止未消费的 rejection 产生未捕获异常日志
      void guardedFetch.catch(() => undefined);

      try {
        const blobPromise = guardedFetch.then(({ text }) => new Blob([text], { type: "text/plain" }));
        const item = new ClipboardItemCtor({ "text/plain": blobPromise as unknown as Blob });
        await navigator.clipboard.write([item]);
        await guardedFetch;
        if (activeOpRef.current !== op) return false;
        markCopied(mode);
        return true;
      } catch {
        if (activeOpRef.current !== op) return false;
        // 如果网络请求本身失败，报错；如果是剪贴板拒权/不支持 Promise，数据就绪后切 ready-to-copy
        if (!resolved && !fetchError) {
          try {
            resolved = await guardedFetch;
          } catch (err) {
            fetchError = err;
          }
        }
        if (activeOpRef.current !== op) return false;
        if (resolved) {
          readyTextRef.current = { mode, version: resolved.version, text: resolved.text };
          updateState("ready-to-copy", "", resolved.version);
          return false;
        }
        const msg = fetchError instanceof Error ? fetchError.message : "准备 Markdown 失败，请重试";
        updateState("error", msg);
        toast.error(msg);
        return false;
      }
    }

    // 3. 不支持 ClipboardItem 的浏览器：先拉取文本缓存，再尝试 writeText，若拒权切 ready-to-copy
    try {
      const result = await fetchPromise;
      if (activeOpRef.current !== op) return false;
      try {
        if (!navigator.clipboard?.writeText) throw new DOMException("Clipboard unavailable", "NotAllowedError");
        await navigator.clipboard.writeText(result.text);
        if (activeOpRef.current !== op) return false;
        markCopied(mode);
        return true;
      } catch {
        if (activeOpRef.current !== op) return false;
        readyTextRef.current = { mode, version: result.version, text: result.text };
        updateState("ready-to-copy", "", result.version);
        return false;
      }
    } catch (err) {
      if (activeOpRef.current !== op) return false;
      const msg = err instanceof Error ? err.message : "准备 Markdown 失败，请重试";
      updateState("error", msg);
      toast.error(msg);
      return false;
    }
  }, [jobId, mode, loadWithRefreshRetry, markCopied, toast, updateState]);

  return {
    status,
    error,
    copy,
  };
}
