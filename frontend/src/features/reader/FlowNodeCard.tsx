/**
 * 逐段阅读单个节点卡片（消费 segment / text / media / page_gap 四种判别节点）：
 * - 支持中英对照 / 仅译文 / 仅原文三态，双语默认译文在上、原文在下（支持一键互换），卡片虚线 / 简洁无框两档；
 * - 零哈希链接门禁：渲染链接前严格校验 nodeKey !== null && link.render_key === nodeKey；
 * - 媒体裁图采用近视口 IntersectionObserver + fetch -> Blob URL + 503 Retry-After 退避重试，支持点击放大灯箱，卸载立即 abort/revoke。
 */
import { memo, useEffect, useMemo, useRef, useState } from "react";

import {
  formulaUrl,
  type BlockData,
  type FlowLinkData,
  type FlowMediaNodeData,
  type FlowNodeData,
  type FlowPageGapNodeData,
  type FlowSegmentNodeData,
  type FlowTextNodeData,
  type SegmentData,
} from "@/shared/api/client";
import { useToast } from "@/shared/feedback/Toast";
import { copyFormula } from "@/shared/math/clipboard";
import { InlineMathText, renderLatex, type InlineCpLink } from "@/shared/math/inline";
import { captionNoCpLen } from "@/shared/text/flowText";
import { dropFakeScripts, keyActivate, shortLabel, spaceCjkLatin } from "@/shared/text/typeset";

import { copyBlockImagePng, fetchBlockImageBlob, versionedBlockImageUrl } from "./FigureLayer";
import type { FlowIndex } from "./flowAnchor";
import type { FlowLightboxPayload } from "./FlowLightbox";
import type { FlowCardStyle, FlowMode, FlowOrder } from "./prefs";

export interface FlowCardCallbacks {
  onSelectSegment?: (id: string) => void;
  onEditSegment?: (id: string) => void;
  onToggleSource: (nodeId: string) => void;
  onActivateLink: (link: FlowLinkData) => void;
  onOpenOriginalPage: (page: number, y?: number) => void;
  onOpenLightbox: (payload: FlowLightboxPayload) => void;
}

export interface FlowCardContext {
  jobId: string;
  contentVersion?: number;
  flowMode: FlowMode;
  flowOrder: FlowOrder;
  flowCardStyle: FlowCardStyle;
  editingOpen: boolean;
  index: FlowIndex;
  selectedSegment: string | null;
  flashNodeId: string | null;
  marked?: ReadonlySet<string>;
  searchNodeIds?: ReadonlySet<string>;
  currentSearchNodeId: string | null;
  expandedSources: ReadonlySet<string>;
  autoExpandedNode: string | null;
  sourceHighlightByNode: ReadonlyMap<string, string>;
  targetHighlightByNode: ReadonlyMap<string, string>;
}

const GAP_REASON_LABEL: Record<FlowPageGapNodeData["reason"], string> = {
  not_published: "本页尚未翻译发布",
  missing_layout: "本页未返回版面解析结果，暂无法重排展示",
  unreadable: "本页扫描质量较低，暂无法提取逐段正文",
  empty: "本页无正文或图表内容",
};

function hasPairedTranslation(seg: SegmentData | undefined): boolean {
  if (!seg) return false;
  return (
    Boolean(seg.target && seg.target.trim()) &&
    (seg.status === "done" || seg.status === "edited") &&
    seg.target !== seg.source
  );
}

/** 零哈希链接门禁：仅放行 render_key 与节点当前侧 render_key 完全相等的链接。 */
function verifiedCpLinks(
  links: readonly FlowLinkData[],
  side: "source" | "target",
  nodeKey: string | null,
  onActivateLink: (link: FlowLinkData) => void,
): InlineCpLink[] | undefined {
  if (nodeKey === null || links.length === 0) return undefined;
  const out: InlineCpLink[] = [];
  for (const link of links) {
    if (link.side !== side || link.render_key !== nodeKey) continue;
    const isExternal = Boolean(link.uri);
    const hasDest = Boolean(link.dest_node_id || link.dest_block_id || link.dest_page !== null);
    if (!isExternal && !hasDest) continue;
    out.push({
      from_cp: link.from_cp,
      to_cp: link.to_cp,
      href: link.uri || undefined,
      onActivate: isExternal ? undefined : () => onActivateLink(link),
    });
  }
  return out.length > 0 ? out : undefined;
}

function roleClassName(role: FlowSegmentNodeData["role"], level: FlowSegmentNodeData["level"]): string {
  if (role === "title") return "role-title";
  if (role === "heading") return `role-heading flow-level-${level ?? 1}`;
  if (role === "caption") return "role-caption";
  if (role === "footnote") return "role-footnote";
  if (role === "reference") return "role-reference";
  return "role-paragraph";
}

export function FlowTextEntry({
  node,
  ctx,
  callbacks,
  nested = false,
  inRefGroup = false,
}: {
  node: FlowSegmentNodeData | FlowTextNodeData;
  ctx: FlowCardContext;
  callbacks: FlowCardCallbacks;
  nested?: boolean;
  inRefGroup?: boolean;
}) {
  const isSegment = node.kind === "segment";
  const segment = isSegment ? ctx.index.segmentById.get(node.segment_id) : undefined;
  const paired = isSegment && hasPairedTranslation(segment);

  const isSelected = Boolean(isSegment && ctx.selectedSegment === node.segment_id);
  const isMarked = Boolean(isSegment && ctx.marked?.has(node.segment_id));
  const isSearchHit = Boolean(ctx.searchNodeIds?.has(node.id));
  const isCurrentSearch = ctx.currentSearchNodeId === node.id;
  const isFlashed = ctx.flashNodeId === node.id;

  const manualExpanded = ctx.expandedSources.has(node.id);
  const autoExpanded = ctx.autoExpandedNode === node.id;
  const showMonoToggle = paired && ctx.flowMode === "mono";

  const renderBoth =
    paired &&
    (ctx.flowMode === "dual" ||
      (ctx.flowMode === "mono" && (manualExpanded || autoExpanded)) ||
      (ctx.flowMode === "source" && autoExpanded));
  const renderTargetOnly = paired && ctx.flowMode === "mono" && !renderBoth;
  const isTempPaired = renderBoth && ctx.flowMode !== "dual";

  const sourceRaw = isSegment ? (segment?.source ?? "") : node.raw_text;
  const sourceShown = dropFakeScripts(sourceRaw);
  const targetRaw = paired ? (segment?.target ?? "") : "";
  const targetShown = paired ? spaceCjkLatin(dropFakeScripts(targetRaw)) : "";

  const formulas = useMemo(() => {
    if (node.kind === "segment") {
      return ctx.index.segmentById.get(node.segment_id)?.formulas ?? {};
    }
    const mapped: Record<string, { latex: string; bbox: null }> = {};
    for (const [k, latex] of Object.entries(node.formulas)) {
      mapped[k] = { latex, bbox: null };
    }
    return mapped;
  }, [node, ctx.index.segmentById]);

  const fallbackFormulaUrl = (key: string) => (isSegment ? formulaUrl(node.segment_id, key) : "");

  const sourceLinks = useMemo(
    () => verifiedCpLinks(node.links, "source", node.source_render_key, callbacks.onActivateLink),
    [node.links, node.source_render_key, callbacks.onActivateLink],
  );
  const targetLinks = useMemo(
    () =>
      node.kind === "segment"
        ? verifiedCpLinks(node.links, "target", node.target_render_key, callbacks.onActivateLink)
        : undefined,
    [node, callbacks.onActivateLink],
  );

  const sourceCaptionLen = node.role === "caption" ? captionNoCpLen(sourceRaw) : 0;
  const targetCaptionLen = node.role === "caption" && paired ? captionNoCpLen(targetRaw) : 0;

  const firstBlock: BlockData | undefined = isSegment
    ? segment?.block_ids.map((bid) => ctx.index.blockById.get(bid)).find((b): b is BlockData => Boolean(b))
    : ctx.index.blockById.get(node.block_id);

  const sourceHighlight = ctx.sourceHighlightByNode.get(node.id);
  const targetHighlight = ctx.targetHighlightByNode.get(node.id);

  const isTopHeading = !nested && !inRefGroup && node.role === "heading" && (node.level == null || node.level <= 1);
  const isStructuralHeading = node.role === "title" || node.role === "heading";
  const useDualPairBox =
    ctx.flowMode === "dual" && paired && !nested && !inRefGroup && !isStructuralHeading;

  const cls =
    `flow-item ${roleClassName(node.role, node.level)}` +
    (nested ? " flow-caption-item" : "") +
    (inRefGroup ? " flow-ref-entry" : "") +
    (useDualPairBox ? (ctx.flowCardStyle === "card" ? " flow-pair-card" : " flow-pair-plain") : "") +
    (isTempPaired ? " flow-temp-paired" : "") +
    (isSelected ? " selected" : "") +
    (isFlashed ? " flash" : isMarked ? " marked" : "") +
    (isSearchHit ? " search-hit" : "") +
    (isCurrentSearch ? " search-current" : "") +
    (isSegment && segment?.status === "failed" ? " untranslated" : "");

  const editable = Boolean(isSegment && callbacks.onSelectSegment);
  const canOpenEditor = Boolean(isSegment && callbacks.onEditSegment);

  const handleClick = (e: React.MouseEvent<HTMLElement>) => {
    if (!editable || !isSegment) return;
    if ((e.target as HTMLElement).closest("a, button")) return;
    if (window.getSelection()?.toString()) return;
    callbacks.onSelectSegment?.(node.segment_id);
  };

  const handleDoubleClick = (e: React.MouseEvent<HTMLElement>) => {
    if (!canOpenEditor || !isSegment) return;
    if ((e.target as HTMLElement).closest("a, button")) return;
    e.stopPropagation();
    callbacks.onEditSegment?.(node.segment_id);
  };

  const handleKeyDown = (e: React.KeyboardEvent<HTMLElement>) => {
    if (showMonoToggle && !e.ctrlKey && !e.metaKey && !e.altKey && e.key.toLowerCase() === "o") {
      e.preventDefault();
      e.stopPropagation();
      callbacks.onToggleSource(node.id);
      return;
    }
    if (isSegment && (callbacks.onEditSegment ?? callbacks.onSelectSegment)) {
      keyActivate(() => (callbacks.onEditSegment ?? callbacks.onSelectSegment)?.(node.segment_id))(e);
    }
  };

  const hasFloatingChips = showMonoToggle || (isSelected && !ctx.editingOpen && canOpenEditor);
  const floatingChips = hasFloatingChips ? (
    <div
      className={isTopHeading ? "flow-sec-inline-chips" : "flow-item-bar"}
      onClick={(e) => e.stopPropagation()}
      onDoubleClick={(e) => e.stopPropagation()}
    >
      {showMonoToggle && (
        <button
          type="button"
          className={manualExpanded || autoExpanded ? "flow-chip on" : "flow-chip"}
          aria-pressed={manualExpanded || autoExpanded}
          onClick={() => callbacks.onToggleSource(node.id)}
          title="原地展开或收起该段原文（快捷键 O）"
        >
          {manualExpanded || autoExpanded ? "收起原文" : "原文"}
        </button>
      )}
      {isSelected && !ctx.editingOpen && canOpenEditor && isSegment && (
        <button
          type="button"
          className="seg-quick-btn flow-edit-chip"
          onClick={() => callbacks.onEditSegment?.(node.segment_id)}
          title="打开段落编辑抽屉（也可直接双击段落）"
        >
          <svg className="ui-icon" viewBox="0 0 24 24" aria-hidden="true">
            <path d="M12 20h9" />
            <path d="M16.5 3.5a2.121 2.121 0 0 1 3 3L7 19l-4 1 1-4L16.5 3.5z" />
          </svg>
          <span>校对译文</span>
        </button>
      )}
    </div>
  ) : null;

  const renderTargetSide = (isSecond: boolean) => (
    <div className={`flow-target${isSecond ? " flow-second-side" : ""}`} data-side="target">
      <InlineMathText
        text={targetShown}
        formulas={formulas}
        fallbackUrl={fallbackFormulaUrl}
        cpLinks={targetLinks}
        captionNoCpLen={targetCaptionLen}
        highlight={targetHighlight}
      />
    </div>
  );

  const renderSourceSide = (isSecond: boolean) => (
    <div className={`flow-source${isSecond ? " flow-second-side" : ""}`} lang="en" data-side="source">
      <InlineMathText
        text={sourceShown}
        formulas={formulas}
        fallbackUrl={fallbackFormulaUrl}
        cpLinks={sourceLinks}
        captionNoCpLen={sourceCaptionLen}
        highlight={sourceHighlight}
      />
    </div>
  );

  return (
    <div
      className={cls}
      data-node-id={node.id}
      data-page={node.page}
      data-seg={isSegment ? node.segment_id : undefined}
      tabIndex={editable ? 0 : undefined}
      role={editable ? "button" : undefined}
      aria-label={isSegment ? `段落：${shortLabel(sourceRaw)}` : undefined}
      onClick={handleClick}
      onDoubleClick={handleDoubleClick}
      onKeyDown={editable || showMonoToggle ? handleKeyDown : undefined}
    >
      {isTopHeading && (
        <div
          className="flow-sec-meta"
          onClick={(e) => e.stopPropagation()}
          onDoubleClick={(e) => e.stopPropagation()}
        >
          <span className="flow-pg-badge num">P{String(node.page + 1).padStart(2, "0")}</span>
          <div className="flow-sec-meta-right">
            {floatingChips}
            <button
              type="button"
              className="flow-origin-btn"
              onClick={() => callbacks.onOpenOriginalPage(node.page, firstBlock?.bbox.y0)}
            >
              查看原页 →
            </button>
          </div>
        </div>
      )}

      {!isTopHeading && floatingChips}

      {renderBoth ? (
        ctx.flowOrder === "source-first" ? (
          <>
            {renderSourceSide(false)}
            {renderTargetSide(true)}
          </>
        ) : (
          <>
            {renderTargetSide(false)}
            {renderSourceSide(true)}
          </>
        )
      ) : renderTargetOnly ? (
        renderTargetSide(false)
      ) : (
        <div className="flow-source-only" lang="en" data-side="source">
          <InlineMathText
            text={sourceShown}
            formulas={formulas}
            fallbackUrl={fallbackFormulaUrl}
            cpLinks={sourceLinks}
            captionNoCpLen={sourceCaptionLen}
            highlight={sourceHighlight ?? targetHighlight}
          />
        </div>
      )}
    </div>
  );
}

/** 近视口裁图加载组件：IntersectionObserver(600px) + fetch -> Blob URL + 503 Retry-After 退避重试 + 高清灯箱。 */
function FlowCropImage({
  jobId,
  contentVersion,
  blockId,
  page,
  mediaType,
  block,
  onOpenOriginalPage,
  onOpenLightbox,
}: {
  jobId: string;
  contentVersion?: number;
  blockId: string;
  page: number;
  mediaType: FlowMediaNodeData["media_type"];
  block: BlockData | undefined;
  onOpenOriginalPage: (page: number, y?: number) => void;
  onOpenLightbox: (payload: FlowLightboxPayload) => void;
}) {
  const toast = useToast();
  const hostRef = useRef<HTMLDivElement>(null);
  const [inView, setInView] = useState(() => typeof IntersectionObserver !== "function");
  const [retrySeq, setRetrySeq] = useState(0);
  const [fetchResult, setFetchResult] = useState<{
    key: string;
    status: "ready" | "error";
    blobUrl: string | null;
    blob: Blob | null;
    error: string;
  } | null>(null);
  const [copyBusy, setCopyBusy] = useState(false);
  const [copied, setCopied] = useState(false);
  const copiedTimer = useRef<ReturnType<typeof setTimeout>>(undefined);
  useEffect(() => () => clearTimeout(copiedTimer.current), []);

  const label =
    mediaType === "table" ? "表格" : mediaType === "formula" ? "公式" : mediaType === "code" ? "代码块" : "图片";
  const imageUrl = versionedBlockImageUrl(jobId, blockId, { v: contentVersion });
  const downloadUrl = versionedBlockImageUrl(jobId, blockId, { v: contentVersion, download: true });
  const requestKey = `${imageUrl}#${retrySeq}`;
  const state =
    fetchResult?.key === requestKey
      ? fetchResult
      : {
          status: inView ? ("loading" as const) : ("idle" as const),
          blobUrl: null,
          blob: null,
          error: "",
        };

  const aspectRatio = useMemo(() => {
    if (!block) return undefined;
    const w = block.bbox.x1 - block.bbox.x0;
    const h = block.bbox.y1 - block.bbox.y0;
    if (w > 4 && h > 4) return `${Math.round(w)} / ${Math.round(h)}`;
    return undefined;
  }, [block]);

  useEffect(() => {
    if (inView) return;
    const el = hostRef.current;
    if (!el || typeof IntersectionObserver !== "function") return;
    const io = new IntersectionObserver(
      (entries) => {
        if (entries.some((entry) => entry.isIntersecting)) {
          setInView(true);
          io.disconnect();
        }
      },
      { rootMargin: "600px 0px" },
    );
    io.observe(el);
    return () => io.disconnect();
  }, [inView, jobId, contentVersion, blockId]);

  useEffect(() => {
    if (!inView) return;
    const controller = new AbortController();
    let createdUrl: string | null = null;
    let alive = true;

    void fetchBlockImageBlob(imageUrl, { signal: controller.signal, label })
      .then((blob) => {
        if (!alive || controller.signal.aborted) return;
        createdUrl = URL.createObjectURL(blob);
        setFetchResult({ key: requestKey, status: "ready", blobUrl: createdUrl, blob, error: "" });
      })
      .catch((err: unknown) => {
        if (!alive || controller.signal.aborted) return;
        if (err instanceof DOMException && err.name === "AbortError") return;
        setFetchResult({
          key: requestKey,
          status: "error",
          blobUrl: null,
          blob: null,
          error: err instanceof Error ? err.message : `加载${label}失败`,
        });
      });

    return () => {
      alive = false;
      controller.abort();
      if (createdUrl) URL.revokeObjectURL(createdUrl);
    };
  }, [inView, imageUrl, label, requestKey]);

  const handleCopy = async () => {
    if (copyBusy) return;
    setCopyBusy(true);
    try {
      const outcome = await copyBlockImagePng(jobId, blockId, label, {
        v: contentVersion,
        cachedBlob: state.blob,
      });
      if (outcome === "copied") {
        setCopied(true);
        clearTimeout(copiedTimer.current);
        copiedTimer.current = setTimeout(() => setCopied(false), 1800);
        toast.success(`已复制高清${label}，可直接粘贴到 PPT、Word 或笔记`);
      } else {
        toast.info("当前浏览器不支持直接复制图片，已为你下载高清 PNG");
      }
    } catch (err) {
      toast.error(err instanceof Error ? err.message : `复制${label}失败，请尝试点击保存`);
    } finally {
      setCopyBusy(false);
    }
  };

  const openLightbox = () => {
    if (state.status !== "ready" || !state.blobUrl) return;
    onOpenLightbox({
      blobUrl: state.blobUrl,
      blob: state.blob,
      jobId,
      contentVersion,
      blockId,
      page,
      label,
      downloadUrl,
      isFormulaFallback: mediaType === "formula",
      y0: block?.bbox.y0,
    });
  };

  return (
    <div
      ref={hostRef}
      className={`flow-media-stage${mediaType === "formula" ? " flow-formula-fallback-stage" : ""}${state.status === "ready" ? " ready" : ""}`}
      style={state.status !== "ready" && aspectRatio ? { aspectRatio } : undefined}
    >
      {state.status === "ready" && state.blobUrl ? (
        <>
          <img
            className={mediaType === "formula" ? "flow-media-img flow-formula-fallback" : "flow-media-img"}
            src={state.blobUrl}
            alt={`第 ${page + 1} 页${label}`}
            onClick={openLightbox}
          />
          <span className="flow-zoom-pill" aria-hidden="true">
            点击放大
          </span>
          <div className="flow-media-toolbar">
            <button
              type="button"
              className="figure-btn"
              onClick={openLightbox}
              aria-label={`放大${label}`}
            >
              <span>放大</span>
            </button>
            <button
              type="button"
              className={copied ? "figure-btn done" : "figure-btn"}
              disabled={copyBusy}
              onClick={() => void handleCopy()}
              aria-label={`复制${label}`}
            >
              <span>{copyBusy ? "处理中…" : copied ? "已复制" : `复制${label}`}</span>
            </button>
            <a className="figure-btn" href={downloadUrl} download={`${blockId}.png`} aria-label={`保存${label} PNG`}>
              <span>保存</span>
            </a>
            <button
              type="button"
              className="figure-btn"
              onClick={() => onOpenOriginalPage(page, block?.bbox.y0)}
              aria-label="查看原页"
            >
              <span>查看原页</span>
            </button>
          </div>
        </>
      ) : state.status === "error" ? (
        <div className="flow-media-error" role="alert">
          <p>{state.error || `${label}暂时无法加载`}</p>
          <div className="flow-media-error-actions">
            <button type="button" className="quiet" onClick={() => setRetrySeq((n) => n + 1)}>
              重试加载
            </button>
            <button type="button" className="quiet" onClick={() => onOpenOriginalPage(page, block?.bbox.y0)}>
              查看原页
            </button>
          </div>
        </div>
      ) : (
        <div className="flow-media-placeholder" aria-busy="true">
          <span>正在加载高清{label}…</span>
        </div>
      )}
    </div>
  );
}

function FlowMediaEntry({
  node,
  ctx,
  callbacks,
}: {
  node: FlowMediaNodeData;
  ctx: FlowCardContext;
  callbacks: FlowCardCallbacks;
}) {
  const toast = useToast();
  const block = ctx.index.blockById.get(node.block_id);
  const formulaHtml = useMemo(
    () => (node.media_type === "formula" && node.latex ? renderLatex(node.latex, true) : null),
    [node.media_type, node.latex],
  );
  const [copiedCode, setCopiedCode] = useState(false);
  const copiedTimer = useRef<ReturnType<typeof setTimeout>>(undefined);
  useEffect(() => () => clearTimeout(copiedTimer.current), []);

  const isFlashed = ctx.flashNodeId === node.id;

  const copyDisplayFormula = async () => {
    if (!node.latex) return;
    try {
      await copyFormula(node.latex, true);
      toast.success("已复制公式（支持 LaTeX 与 Word 公式）");
    } catch {
      toast.error("复制失败，请检查浏览器的剪贴板权限");
    }
  };

  const copyCode = async () => {
    if (!node.raw_text) return;
    try {
      await navigator.clipboard.writeText(node.raw_text);
      setCopiedCode(true);
      clearTimeout(copiedTimer.current);
      copiedTimer.current = setTimeout(() => setCopiedCode(false), 1600);
      toast.success("已复制代码块");
    } catch {
      toast.error("复制失败，请检查浏览器的剪贴板权限");
    }
  };

  const isFormulaBar = node.media_type === "formula" && Boolean(formulaHtml && node.latex);

  return (
    <figure
      className={`flow-media flow-media-${node.media_type}${isFormulaBar ? " flow-formula-bar" : ""}${isFlashed ? " flash" : ""}`}
      data-node-id={node.id}
      data-page={node.page}
      data-block-id={node.block_id}
    >
      {node.before.length > 0 && (
        <figcaption className="flow-media-captions flow-media-before">
          {node.before.map((child) => (
            <FlowTextEntry key={child.id} node={child} ctx={ctx} callbacks={callbacks} nested />
          ))}
        </figcaption>
      )}

      {isFormulaBar && formulaHtml && node.latex ? (
        <div className="flow-display-formula">
          <div
            className="flow-display-formula-body"
            data-latex={node.latex}
            data-display="true"
            dangerouslySetInnerHTML={{ __html: formulaHtml }}
          />
          <div className="flow-display-formula-meta">
            {node.formula_number && <span className="flow-formula-num num">{node.formula_number}</span>}
            <div className="flow-formula-actions">
              <button type="button" className="figure-btn" onClick={() => void copyDisplayFormula()}>
                <span>复制公式</span>
              </button>
              <button
                type="button"
                className="figure-btn"
                onClick={() => callbacks.onOpenOriginalPage(node.page, block?.bbox.y0)}
              >
                <span>查看原页</span>
              </button>
            </div>
          </div>
        </div>
      ) : node.media_type === "code" && node.raw_text ? (
        <div className="flow-code-wrap">
          <pre className="flow-code">
            <code>{node.raw_text}</code>
          </pre>
          <div className="flow-media-toolbar">
            <button type="button" className={copiedCode ? "figure-btn done" : "figure-btn"} onClick={() => void copyCode()}>
              <span>{copiedCode ? "已复制" : "复制代码"}</span>
            </button>
            <button
              type="button"
              className="figure-btn"
              onClick={() => callbacks.onOpenOriginalPage(node.page, block?.bbox.y0)}
            >
              <span>查看原页</span>
            </button>
          </div>
        </div>
      ) : (
        <FlowCropImage
          jobId={ctx.jobId}
          contentVersion={ctx.contentVersion}
          blockId={node.block_id}
          page={node.page}
          mediaType={node.media_type}
          block={block}
          onOpenOriginalPage={callbacks.onOpenOriginalPage}
          onOpenLightbox={callbacks.onOpenLightbox}
        />
      )}

      {node.after.length > 0 && (
        <figcaption className="flow-media-captions flow-media-after">
          {node.after.map((child) => (
            <FlowTextEntry key={child.id} node={child} ctx={ctx} callbacks={callbacks} nested />
          ))}
        </figcaption>
      )}
    </figure>
  );
}

function FlowPageGapEntry({
  node,
  flashed,
  onOpenOriginalPage,
}: {
  node: FlowPageGapNodeData;
  flashed: boolean;
  onOpenOriginalPage: (page: number, y?: number) => void;
}) {
  return (
    <div
      className={`flow-page-gap${flashed ? " flash" : ""}`}
      data-node-id={node.id}
      data-page={node.page}
      role="note"
    >
      <span className="flow-page-gap-text">
        第 {node.page + 1} 页：{GAP_REASON_LABEL[node.reason]}
      </span>
      <button type="button" className="quiet" onClick={() => onOpenOriginalPage(node.page, 0)}>
        查看第 {node.page + 1} 页原页
      </button>
    </div>
  );
}

export const FlowNodeCard = memo(function FlowNodeCard({
  node,
  inFrontMatter,
  ctx,
  callbacks,
  onMeasure,
}: {
  node: FlowNodeData;
  inFrontMatter: boolean;
  ctx: FlowCardContext;
  callbacks: FlowCardCallbacks;
  onMeasure?: (nodeId: string, height: number) => void;
}) {
  const rootRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    const el = rootRef.current;
    if (!el || !onMeasure) return;
    const report = () => {
      const h = el.getBoundingClientRect().height || el.offsetHeight;
      if (h > 0) onMeasure(node.id, h);
    };
    report();
    if (typeof ResizeObserver !== "function") return;
    const ro = new ResizeObserver(report);
    ro.observe(el);
    return () => ro.disconnect();
  }, [node.id, onMeasure]);

  return (
    <div
      ref={rootRef}
      className={`flow-node${inFrontMatter ? " flow-front-matter" : ""}`}
      data-top-node-id={node.id}
    >
      {node.kind === "page_gap" ? (
        <FlowPageGapEntry
          node={node}
          flashed={ctx.flashNodeId === node.id}
          onOpenOriginalPage={callbacks.onOpenOriginalPage}
        />
      ) : node.kind === "media" ? (
        <FlowMediaEntry node={node} ctx={ctx} callbacks={callbacks} />
      ) : (
        <FlowTextEntry node={node} ctx={ctx} callbacks={callbacks} />
      )}
    </div>
  );
});
