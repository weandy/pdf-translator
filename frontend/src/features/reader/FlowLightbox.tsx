/**
 * 逐段阅读图表高清放大灯箱：
 * - Portal 渲染（role="dialog" aria-modal="true"），复用已加载的 blobUrl 与 blob，不重复发网络请求；
 * - 支持 Escape 与点击遮罩关闭，关闭后恢复焦点；
 * - 底部提供「复制图片 / 保存 PNG / 查看原页 / 关闭」。
 */
import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";

import { useToast } from "@/shared/feedback/Toast";

import { copyBlockImagePng } from "./FigureLayer";

export interface FlowLightboxPayload {
  blobUrl: string;
  blob: Blob | null;
  jobId: string;
  contentVersion?: number;
  blockId: string;
  page: number;
  label: string;
  downloadUrl: string;
  isFormulaFallback?: boolean;
  y0?: number;
}

interface Props {
  payload: FlowLightboxPayload | null;
  onClose: () => void;
  onOpenOriginalPage: (page: number, y?: number) => void;
}

export function FlowLightbox({ payload, onClose, onOpenOriginalPage }: Props) {
  if (!payload) return null;
  return (
    <FlowLightboxDialog
      key={`${payload.blockId}:${payload.blobUrl}`}
      payload={payload}
      onClose={onClose}
      onOpenOriginalPage={onOpenOriginalPage}
    />
  );
}

function FlowLightboxDialog({
  payload,
  onClose,
  onOpenOriginalPage,
}: {
  payload: FlowLightboxPayload;
  onClose: () => void;
  onOpenOriginalPage: (page: number, y?: number) => void;
}) {
  const toast = useToast();
  const closeBtnRef = useRef<HTMLButtonElement>(null);
  const [copyBusy, setCopyBusy] = useState(false);
  const [copied, setCopied] = useState(false);
  const copiedTimer = useRef<ReturnType<typeof setTimeout>>(undefined);

  useEffect(() => () => clearTimeout(copiedTimer.current), []);

  useLayoutEffect(() => {
    const prevActive = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    const prevOverflow = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    closeBtnRef.current?.focus({ preventScroll: true });

    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key !== "Escape" || e.isComposing) return;
      e.preventDefault();
      e.stopImmediatePropagation();
      onClose();
    };
    window.addEventListener("keydown", onKeyDown, true);
    return () => {
      window.removeEventListener("keydown", onKeyDown, true);
      document.body.style.overflow = prevOverflow;
      if (prevActive?.isConnected) prevActive.focus({ preventScroll: true });
    };
  }, [onClose]);

  const handleCopy = async () => {
    if (copyBusy) return;
    setCopyBusy(true);
    try {
      const outcome = await copyBlockImagePng(payload.jobId, payload.blockId, payload.label, {
        v: payload.contentVersion,
        cachedBlob: payload.blob,
      });
      if (outcome === "copied") {
        setCopied(true);
        clearTimeout(copiedTimer.current);
        copiedTimer.current = setTimeout(() => setCopied(false), 1800);
        toast.success(`已复制高清${payload.label}，可直接粘贴到 PPT、Word 或笔记`);
      } else {
        toast.info("当前浏览器不支持直接复制图片，已为你下载高清 PNG");
      }
    } catch (err) {
      toast.error(err instanceof Error ? err.message : `复制${payload.label}失败，请尝试点击保存`);
    } finally {
      setCopyBusy(false);
    }
  };

  return createPortal(
    <div
      className="flow-lightbox-backdrop"
      role="dialog"
      aria-modal="true"
      aria-label={`第 ${payload.page + 1} 页${payload.label}放大预览`}
      onClick={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      <div className="flow-lightbox-card">
        <header className="flow-lightbox-head">
          <span className="flow-lightbox-title">
            <span className="flow-pg-badge num">P{String(payload.page + 1).padStart(2, "0")}</span>
            <span>高清{payload.label}预览</span>
          </span>
          <button
            ref={closeBtnRef}
            type="button"
            className="quiet flow-lightbox-close"
            aria-label="关闭放大预览"
            onClick={onClose}
          >
            关闭
          </button>
        </header>

        <div className="flow-lightbox-body">
          <img
            className={
              payload.isFormulaFallback ? "flow-lightbox-img flow-formula-fallback" : "flow-lightbox-img"
            }
            src={payload.blobUrl}
            alt={`第 ${payload.page + 1} 页${payload.label}`}
          />
        </div>

        <footer className="flow-lightbox-foot">
          <button
            type="button"
            className={copied ? "flow-sub-btn on" : "flow-sub-btn"}
            disabled={copyBusy}
            onClick={() => void handleCopy()}
          >
            {copyBusy ? "处理中…" : copied ? "已复制" : `复制${payload.label}`}
          </button>
          <a
            className="flow-sub-btn"
            href={payload.downloadUrl}
            download={`${payload.blockId}.png`}
          >
            保存 PNG
          </a>
          <button
            type="button"
            className="flow-sub-btn"
            onClick={() => {
              onClose();
              onOpenOriginalPage(payload.page, payload.y0);
            }}
          >
            查看原页
          </button>
          <span className="spacer" />
          <button type="button" className="flow-sub-btn" onClick={onClose}>
            关闭
          </button>
        </footer>
      </div>
    </div>,
    document.body,
  );
}
