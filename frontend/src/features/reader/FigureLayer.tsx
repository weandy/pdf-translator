/**
 * MinerU 识别的论文插图/表格悬浮操作层与带 503 Retry-After 退避重试的裁图拉取辅助（供保版式与逐段媒体卡共用）。
 */
import { useEffect, useRef, useState } from "react";

import { blockImageUrl, type BlockData } from "@/shared/api/client";
import { useToast } from "@/shared/feedback/Toast";

export const CROP_MAX_RETRIES = 3;
const DEFAULT_RETRY_AFTER_S = 2;
const MIN_RETRY_AFTER_S = 1;
const MAX_RETRY_AFTER_S = 10;
const RETRY_JITTER_MS = 350;

export class CropFetchError extends Error {
  constructor(
    readonly status: number,
    message: string,
  ) {
    super(message);
  }
}

/** 解析 Retry-After 响应头（支持秒数，钳位至 1–10 秒，缺省 2 秒）。 */
export function parseRetryAfterMs(headerValue: string | null | undefined, random: () => number = Math.random): number {
  let seconds = DEFAULT_RETRY_AFTER_S;
  if (headerValue) {
    const trimmed = headerValue.trim();
    const numeric = Number(trimmed);
    if (Number.isFinite(numeric) && numeric > 0) {
      seconds = numeric;
    } else {
      const parsedDate = Date.parse(trimmed);
      if (Number.isFinite(parsedDate)) {
        seconds = Math.max(0, (parsedDate - Date.now()) / 1000);
      }
    }
  }
  const clamped = Math.min(MAX_RETRY_AFTER_S, Math.max(MIN_RETRY_AFTER_S, seconds));
  const jitter = Math.floor(Math.max(0, Math.min(1, random())) * RETRY_JITTER_MS);
  return Math.round(clamped * 1000) + jitter;
}

function waitAbortable(ms: number, signal?: AbortSignal): Promise<void> {
  if (signal?.aborted) {
    return Promise.reject(signal.reason ?? new DOMException("Aborted", "AbortError"));
  }
  return new Promise((resolve, reject) => {
    const onAbort = () => {
      clearTimeout(timer);
      reject(signal?.reason ?? new DOMException("Aborted", "AbortError"));
    };
    const timer = setTimeout(() => {
      signal?.removeEventListener("abort", onAbort);
      resolve();
    }, ms);
    signal?.addEventListener("abort", onAbort, { once: true });
  });
}

/**
 * 拉取高清裁图 PNG Blob：
 * - 遇到 503 时按 Retry-After（钳位 1–10s + 随机抖动）自动重试最多 3 次；
 * - 传 signal 时支持卸载或切任务立即中止在途请求与退避等待。
 */
export async function fetchBlockImageBlob(
  url: string,
  options?: {
    signal?: AbortSignal;
    maxRetries?: number;
    label?: string;
    random?: () => number;
  },
): Promise<Blob> {
  const signal = options?.signal;
  const maxRetries = options?.maxRetries ?? CROP_MAX_RETRIES;
  const label = options?.label ?? "图片";
  const random = options?.random ?? Math.random;

  for (let attempt = 0; attempt <= maxRetries; attempt += 1) {
    if (signal?.aborted) {
      throw signal.reason ?? new DOMException("Aborted", "AbortError");
    }
    const res = signal ? await fetch(url, { signal }) : await fetch(url);
    if (res.ok) {
      return await res.blob();
    }
    if (res.status === 503 && attempt < maxRetries) {
      const retryHeader = typeof res.headers?.get === "function" ? res.headers.get("Retry-After") : null;
      const delayMs = parseRetryAfterMs(retryHeader, random);
      await waitAbortable(delayMs, signal);
      continue;
    }
    throw new CropFetchError(res.status, `获取${label}失败（${res.status}）`);
  }
  throw new CropFetchError(503, `获取${label}失败（503）`);
}

/** 构造带 content_version 的裁图 URL（未提供版本时省略 v，兼容测试与旧数据）。 */
export function versionedBlockImageUrl(
  jobId: string,
  blockId: string,
  options?: { v?: number; download?: boolean },
): string {
  const v = typeof options?.v === "number" ? options.v : undefined;
  const download = Boolean(options?.download);
  if (v === undefined && !download) return blockImageUrl(jobId, blockId);
  return blockImageUrl(jobId, blockId, { ...(v !== undefined ? { v } : {}), ...(download ? { download: true } : {}) });
}

/** 复制裁图 PNG 到剪贴板（不支持 ClipboardItem 时回退下载），返回是否已直接复制到剪贴板。 */
export async function copyBlockImagePng(
  jobId: string,
  blockId: string,
  label: string,
  options?: { v?: number; signal?: AbortSignal; cachedBlob?: Blob | null },
): Promise<"copied" | "downloaded"> {
  const url = versionedBlockImageUrl(jobId, blockId, { v: options?.v });
  const blob = options?.cachedBlob ?? (await fetchBlockImageBlob(url, { signal: options?.signal, label }));
  const ClipboardItemCtor = (window as unknown as { ClipboardItem?: typeof ClipboardItem }).ClipboardItem;
  if (navigator.clipboard?.write && ClipboardItemCtor) {
    await navigator.clipboard.write([new ClipboardItemCtor({ "image/png": blob })]);
    return "copied";
  }
  const link = document.createElement("a");
  link.href = versionedBlockImageUrl(jobId, blockId, { v: options?.v, download: true });
  link.download = `${blockId}.png`;
  link.click();
  return "downloaded";
}

export function FigureLayer({
  jobId,
  contentVersion,
  blocks,
  scale,
  pageHeight,
}: {
  jobId: string;
  contentVersion?: number;
  blocks: readonly BlockData[];
  scale: number;
  pageHeight: number;
}) {
  const toast = useToast();
  const [busyId, setBusyId] = useState<string | null>(null);
  const [copiedId, setCopiedId] = useState<string | null>(null);
  const copyTimer = useRef<ReturnType<typeof setTimeout>>(undefined);
  useEffect(() => () => clearTimeout(copyTimer.current), []);

  const copyFigure = async (block: BlockData) => {
    if (busyId) return;
    setBusyId(block.id);
    const label = block.type === "table" ? "表格" : "图片";
    try {
      const outcome = await copyBlockImagePng(jobId, block.id, label, { v: contentVersion });
      if (outcome === "copied") {
        setCopiedId(block.id);
        clearTimeout(copyTimer.current);
        copyTimer.current = setTimeout(() => setCopiedId((cur) => (cur === block.id ? null : cur)), 1800);
        toast.success(`已复制高清${label}，可直接粘贴到 PPT、Word 或笔记`);
      } else {
        toast.info(`当前浏览器不支持直接复制图片，已为你下载高清 PNG`);
      }
    } catch (err) {
      toast.error(err instanceof Error ? err.message : `复制${label}失败，请尝试点击保存`);
    } finally {
      setBusyId(null);
    }
  };

  return (
    <div className="figure-layer" aria-label="论文图表快捷操作">
      {blocks.map((b) => {
        const isBusy = busyId === b.id;
        const isCopied = copiedId === b.id;
        const kindLabel = b.type === "table" ? "表格" : "图片";
        const topPx = b.bbox.y0 * scale;
        const bottomSpacePx = (pageHeight - b.bbox.y1) * scale;
        const rightPx = b.bbox.x1 * scale;
        const placement: "top" | "bottom" | "inside" =
          topPx >= 44 ? "top" : bottomSpacePx >= 44 ? "bottom" : "inside";
        const align: "right" | "left" = rightPx < 176 ? "left" : "right";
        return (
          <div
            key={b.id}
            className={`figure-box${isBusy ? " busy" : ""}${isCopied ? " copied" : ""}`}
            style={{
              left: b.bbox.x0 * scale,
              top: b.bbox.y0 * scale,
              width: (b.bbox.x1 - b.bbox.x0) * scale,
              height: (b.bbox.y1 - b.bbox.y0) * scale,
            }}
          >
            <div
              className="figure-actions"
              data-placement={placement}
              data-align={align}
              onClick={(e) => e.stopPropagation()}
              onDoubleClick={(e) => e.stopPropagation()}
            >
              <button
                type="button"
                className={isCopied ? "figure-btn done" : "figure-btn"}
                disabled={isBusy}
                onClick={() => void copyFigure(b)}
                aria-label={`复制${kindLabel}`}
                title={`复制高清${kindLabel}（PNG）到剪贴板`}
              >
                <svg className="ui-icon" viewBox="0 0 24 24" aria-hidden="true">
                  {isCopied ? (
                    <polyline points="20 6 9 17 4 12" />
                  ) : (
                    <>
                      <rect x="9" y="9" width="13" height="13" rx="2" ry="2" />
                      <path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1" />
                    </>
                  )}
                </svg>
                <span>{isBusy ? "裁剪中…" : isCopied ? "已复制" : `复制${kindLabel}`}</span>
              </button>
              <a
                className="figure-btn"
                href={versionedBlockImageUrl(jobId, b.id, { v: contentVersion, download: true })}
                download={`${b.id}.png`}
                aria-label={`保存${kindLabel} PNG`}
                title={`保存高清${kindLabel}为 PNG`}
              >
                <svg className="ui-icon" viewBox="0 0 24 24" aria-hidden="true">
                  <path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4" />
                  <polyline points="7 10 12 15 17 10" />
                  <line x1="12" y1="15" x2="12" y2="3" />
                </svg>
                <span>保存</span>
              </a>
            </div>
          </div>
        );
      })}
    </div>
  );
}
