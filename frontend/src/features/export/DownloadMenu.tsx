/**
 * 阅读台「导出」下拉菜单（见设计文档 §1 P3 & §2.5 & §4.3）：
 * 1. 首项置顶「复制 Markdown」（含双语｜仅译文紧凑切换，默认跟随当前逐段模式）；
 * 2. 下载 PDF（原版式中文/双语右/双语左 + 单栏重排仅译文/双语）；
 * 3. 离线精读网页（单文件 .html）；
 * 4. 下载 Markdown（纯文本 .md / 含图包 .zip）。
 */
import { useCallback, useEffect, useId, useLayoutEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";

import type { ExportMode } from "@/shared/api/client";
import { useAnchoredMenu } from "@/shared/feedback/useAnchoredMenu";

import { ExportDownloadLink, ExportDownloadStatus, type ExportDownloadState } from "./ExportDownloadLink";
import { useMarkdownCopy } from "./useMarkdownCopy";

interface Props {
  jobId: string;
  contentVersion?: number;
  onLocatePage?: (page: number) => void;
  /** 是否正处于逐段视图（空闲 600ms 静默预取 Markdown） */
  inFlowView?: boolean;
  /** 文档是否支持逐段 / 重组导出 */
  flowAvailable?: boolean;
  /** 复制 Markdown 默认跟随当前逐段视图的 dual / mono */
  defaultMarkdownMode?: ExportMode;
  markdownVersion?: string | null;
  onRefreshDocument?: () => Promise<string | null>;
}

export function DownloadMenu(props: Props) {
  return <JobDownloadMenu key={`${props.jobId}:${props.contentVersion ?? 1}`} {...props} />;
}

function JobDownloadMenu({
  jobId,
  onLocatePage,
  inFlowView = false,
  flowAvailable = true,
  defaultMarkdownMode = "dual",
  markdownVersion = null,
  onRefreshDocument,
}: Props) {
  const [open, setOpen] = useState(false);
  const [state, setState] = useState<ExportDownloadState>("idle");
  const [message, setMessage] = useState("");
  const [pages, setPages] = useState<number[]>([]);
  const [mdModeOverride, setMdModeOverride] = useState<ExportMode | null>(null);
  const mdMode: ExportMode = mdModeOverride ?? defaultMarkdownMode;

  const root = useRef<HTMLDivElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const copyButtonRef = useRef<HTMLButtonElement>(null);
  const statusId = useId();
  const close = useCallback(() => {
    setOpen(false);
    setMdModeOverride(null);
  }, []);
  const menu = useAnchoredMenu(open, trigger, close, "right", root);

  const mdCopy = useMarkdownCopy({
    jobId,
    mode: mdMode,
    markdownVersion,
    inFlowView,
    menuOpen: open,
    enabled: flowAvailable,
    onRefreshDocument,
  });

  useLayoutEffect(() => {
    if (open) menu.current?.querySelector<HTMLElement>('[role="menuitem"]:not(:disabled)')?.focus({ preventScroll: true });
  }, [open, menu]);

  // 当冷请求降级为二次同步点击时，保持菜单打开并将焦点移至「已就绪，再点一次复制」按钮
  useEffect(() => {
    if (mdCopy.status === "ready-to-copy" && open) {
      copyButtonRef.current?.focus({ preventScroll: true });
    }
  }, [mdCopy.status, open]);

  const onStateChange = (next: ExportDownloadState, detail: string, overflow: number[]) => {
    setPages(overflow);
    setState(next);
    setMessage(detail);
  };
  const busy = state === "preparing";
  const menuItemProps = { role: "menuitem" as const, jobId, disabled: busy, showStatus: false, onStateChange };

  const copyLabel = {
    idle: "复制 Markdown",
    loading: "正在准备 Markdown…",
    "ready-to-copy": "已就绪，再点一次复制",
    copied: "已复制 Markdown",
    error: "复制 Markdown（点击重试）",
  }[mdCopy.status];

  const mdModeText = mdMode === "dual" ? "双语（译文在上、原文在下）" : "仅译文";

  return (
    <div className="download" ref={root}>
      <button
        ref={trigger}
        type="button"
        className="primary toolbar-download-btn"
        disabled={busy}
        aria-expanded={open}
        aria-haspopup="menu"
        aria-busy={busy}
        aria-describedby={statusId}
        onClick={() => {
          setOpen((o) => {
            if (o) setMdModeOverride(null);
            return !o;
          });
        }}
      >
        <svg className="ui-icon" viewBox="0 0 24 24" aria-hidden="true">
          <path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4" />
          <polyline points="7 10 12 15 17 10" />
          <line x1="12" y1="15" x2="12" y2="3" />
        </svg>
        <span>导出</span>
      </button>
      <div className="download-status-anchor">
        <ExportDownloadStatus
          id={statusId}
          state={state}
          message={message}
          pages={pages}
          renderOverflowPage={
            onLocatePage &&
            ((page) => (
              <button
                type="button"
                className="link"
                aria-label={`定位到第 ${page} 页`}
                onClick={() => onLocatePage(page)}
              >
                {page}
              </button>
            ))
          }
        />
      </div>
      {(open || busy) &&
        createPortal(
          <div
            ref={menu}
            className="download-menu"
            role={open ? "menu" : undefined}
            hidden={!open}
            style={{ position: "fixed" }}
          >
            <div className="download-menu-copy-card">
              <div className="download-menu-copy-head">
                <span className="download-menu-group-title">快捷复制</span>
                <div className="segmented segmented-compact" role="group" aria-label="Markdown 导出语言">
                  <button
                    type="button"
                    className={mdMode === "dual" ? "on" : undefined}
                    aria-pressed={mdMode === "dual"}
                    disabled={!flowAvailable}
                    onClick={() => setMdModeOverride("dual")}
                  >
                    双语
                  </button>
                  <button
                    type="button"
                    className={mdMode === "mono" ? "on" : undefined}
                    aria-pressed={mdMode === "mono"}
                    disabled={!flowAvailable}
                    onClick={() => setMdModeOverride("mono")}
                  >
                    仅译文
                  </button>
                </div>
              </div>
              <button
                ref={copyButtonRef}
                type="button"
                role="menuitem"
                className={`download-copy-btn${mdCopy.status === "ready-to-copy" ? " ready" : ""}${mdCopy.status === "copied" ? " done" : ""}`}
                disabled={!flowAvailable || mdCopy.status === "loading"}
                aria-busy={mdCopy.status === "loading"}
                onClick={() => void mdCopy.copy()}
              >
                <span>{copyLabel}</span>
                <small>
                  {!flowAvailable
                    ? "当前文档暂不支持重组 Markdown"
                    : mdCopy.status === "error" && mdCopy.error
                      ? mdCopy.error
                      : `${mdModeText}，含标准 LaTeX 公式`}
                </small>
              </button>
            </div>

            <div className="download-menu-divider" role="separator" />
            <div className="download-menu-group-label" aria-hidden="true">
              下载 PDF
            </div>
            <ExportDownloadLink {...menuItemProps} format="pdf" mode="mono">
              <span>中文版（保版式）</span>
              <small>保留原版式，正文换成译文</small>
            </ExportDownloadLink>
            <ExportDownloadLink {...menuItemProps} format="pdf" mode="dual" side="right">
              <span>双语对照版（译文在右）</span>
              <small>每页左边原文、右边译文</small>
            </ExportDownloadLink>
            <ExportDownloadLink {...menuItemProps} format="pdf" mode="dual" side="left">
              <span>双语对照版（译文在左）</span>
              <small>每页左边译文、右边原文</small>
            </ExportDownloadLink>
            {flowAvailable && (
              <>
                <ExportDownloadLink {...menuItemProps} format="reflow_pdf" mode="mono">
                  <span>单栏重排 PDF（仅译文）</span>
                  <small>A4 单栏连续重排，适合阅读与打印</small>
                </ExportDownloadLink>
                <ExportDownloadLink {...menuItemProps} format="reflow_pdf" mode="dual">
                  <span>单栏重排 PDF（双语）</span>
                  <small>A4 单栏重排，译文在上、原文在下</small>
                </ExportDownloadLink>
              </>
            )}

            {flowAvailable && (
              <>
                <div className="download-menu-divider" role="separator" />
                <div className="download-menu-group-label" aria-hidden="true">
                  离线精读网页
                </div>
                <ExportDownloadLink {...menuItemProps} format="html" mode="dual">
                  <span>逐段精读网页（.html）</span>
                  <small>离线单文件，含目录、图表放大与双语切换</small>
                </ExportDownloadLink>
              </>
            )}

            {flowAvailable && (
              <>
                <div className="download-menu-divider" role="separator" />
                <div className="download-menu-group-label" aria-hidden="true">
                  下载 Markdown
                </div>
                <ExportDownloadLink {...menuItemProps} format="markdown" mode={mdMode}>
                  <span>Markdown 纯文本（.md）</span>
                  <small>{mdModeText}，含公式与外链</small>
                </ExportDownloadLink>
                <ExportDownloadLink {...menuItemProps} format="markdown_zip" mode={mdMode}>
                  <span>Markdown 含图包（.zip）</span>
                  <small>{mdModeText}，附论文高清图表 PNG</small>
                </ExportDownloadLink>
              </>
            )}
          </div>,
          document.body,
        )}
    </div>
  );
}
