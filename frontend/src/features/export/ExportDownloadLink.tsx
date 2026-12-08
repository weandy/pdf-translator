import { useEffect, useId, useRef, useState, type MouseEvent, type ReactNode } from "react";

import { exportUrl, type ExportFormat, type ExportMode } from "@/shared/api/client";

import { downloadNative, preparePdfExport } from "./prepareExport";

export type ExportDownloadState = "idle" | "preparing" | "started" | "error";

interface Props {
  jobId: string;
  mode: ExportMode;
  side?: "left" | "right";
  format?: ExportFormat;
  children: ReactNode;
  role?: "menuitem";
  className?: string;
  disabled?: boolean;
  showStatus?: boolean;
  onStateChange?: (state: ExportDownloadState, message: string, pages: number[]) => void;
  renderOverflowPage?: (page: number) => ReactNode;
  onPreparingChange?: (preparing: boolean) => void;
}

/** 先准备服务端导出文件（原版式 PDF / 重排 PDF / 精读网页 / Markdown / 含图 ZIP），再启动浏览器下载，避免慢生成时用户重复点击。 */
export function ExportDownloadLink(props: Props) {
  return (
    <DownloadLink
      key={`${props.jobId}:${props.format ?? "pdf"}:${props.mode}:${props.side ?? "right"}`}
      {...props}
    />
  );
}

function preparingMessage(format: ExportFormat | undefined): string {
  if (format === "html") return "正在准备精读网页…";
  if (format === "markdown" || format === "markdown_zip") return "正在准备 Markdown…";
  return "正在准备 PDF…";
}

function DownloadLink({
  jobId,
  mode,
  side = "right",
  format,
  children,
  role,
  className,
  disabled = false,
  showStatus = true,
  onStateChange,
  onPreparingChange,
  renderOverflowPage,
}: Props) {
  const statusId = useId();
  const [feedback, setFeedback] = useState<{ state: ExportDownloadState; message: string; pages: number[] }>({
    state: "idle",
    message: "",
    pages: [],
  });
  const active = useRef<AbortController | null>(null);
  const releasePreparing = useRef<(() => void) | null>(null);
  const preparing = feedback.state === "preparing";
  const blocked = disabled || preparing;

  useEffect(
    () => () => {
      active.current?.abort();
      releasePreparing.current?.();
    },
    [],
  );

  const report = (state: ExportDownloadState, message = "", pages: number[] = []) => {
    setFeedback({ state, message, pages });
    onStateChange?.(state, message, pages);
  };

  const start = async (event: MouseEvent<HTMLAnchorElement>) => {
    event.preventDefault();
    if (blocked || releasePreparing.current) return;

    const controller = new AbortController();
    active.current = controller;
    const release = () => {
      if (releasePreparing.current !== release) return;
      releasePreparing.current = null;
      active.current = null;
      onPreparingChange?.(false);
      if (controller.signal.aborted) onStateChange?.("idle", "", []);
    };
    releasePreparing.current = release;
    onPreparingChange?.(true);
    report("preparing", preparingMessage(format));
    try {
      const prepared = await preparePdfExport({ jobId, mode, side, format }, controller.signal);
      controller.signal.throwIfAborted();
      downloadNative(prepared.download_url, prepared.filename);
      report("started", "", prepared.overflow_pages ?? []);
    } catch (cause) {
      if (!controller.signal.aborted) {
        const fallback =
          format === "html"
            ? "精读网页准备失败，请重试"
            : format === "markdown" || format === "markdown_zip"
              ? "Markdown 准备失败，请重试"
              : "PDF 准备失败，请重试";
        report("error", cause instanceof Error ? cause.message : fallback);
      }
    } finally {
      release();
    }
  };

  return (
    <>
      <a
        role={role}
        className={`${className ?? ""}${blocked ? " disabled" : ""}`}
        href={exportUrl(jobId, mode, side, format)}
        download
        aria-busy={preparing}
        aria-disabled={blocked || undefined}
        aria-describedby={showStatus ? statusId : undefined}
        onClick={start}
      >
        {children}
      </a>
      {showStatus && <ExportDownloadStatus id={statusId} {...feedback} renderOverflowPage={renderOverflowPage} />}
    </>
  );
}

export function ExportDownloadStatus({
  id,
  state,
  message,
  pages = [],
  renderOverflowPage,
}: {
  id: string;
  state: ExportDownloadState;
  message: string;
  pages?: number[];
  renderOverflowPage?: (page: number) => ReactNode;
}) {
  const statusText = {
    idle: "",
    preparing: message || "正在准备 PDF…",
    started: message || "已开始下载",
    error: message || "下载失败，请重试",
  }[state];

  return (
    <small
      id={id}
      className={`export-download-status${state === "error" ? " error" : ""}`}
      role="status"
      aria-atomic="true"
    >
      {statusText}
      {state === "started" && pages.length > 0 && (
        <span>
          ，第{" "}
          {pages.slice(0, 8).map((page, index) => (
            <span key={page}>
              {index > 0 && "、"}
              {renderOverflowPage?.(page) ?? page}
            </span>
          ))}{" "}
          页{pages.length > 8 && `等共 ${pages.length} 页`}部分译文未写入 PDF
        </span>
      )}
    </small>
  );
}
