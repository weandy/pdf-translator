/**
 * 保版式虚拟化阅读容器（对照 / 译文 / 原文）：
 * 将 usePdf 与 PageRow 下沉至本组件内部；当 ReaderView 切换至「逐段 (flow)」视图时整棵卸载本组件，
 * 立即释放 pdf.js 引用、清空活体 <canvas> 显存并触发 page.cleanup()。
 */
import type { PDFDocumentProxy } from "pdfjs-dist/legacy/build/pdf.mjs";
import {
  memo,
  useCallback,
  useEffect,
  useImperativeHandle,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
  type Ref,
} from "react";

import { blockTexts, layoutBox, type BlockText } from "@/entities/document/model";
import {
  fileUrl,
  type BlockData,
  type DocumentData,
  type LinkData,
  type OutlineData,
  type PageData,
} from "@/shared/api/client";
import { hasOpenModal } from "@/shared/feedback/ConfirmDialog";
import { interceptMathSelectionCopy } from "@/shared/math/clipboard";
import { PdfCanvas, PdfTextLayer, usePdf } from "@/shared/pdf/pdf";

import { FigureLayer } from "./FigureLayer";
import { capturePdfReadingAnchor, type ReadingAnchor } from "./flowAnchor";
import { groupLinks, JumpMarker, LinkLayer, type JumpTarget } from "./LinkLayer";
import { OverlayBlock } from "./OverlayBlock";
import {
  activeOutlineIndex,
  buildPageLayout,
  captureScrollAnchor,
  CURRENT_PAGE_ANCHOR_PX,
  currentPageAt,
  DEFAULT_OVERSCAN_PX,
  hitBlockAt,
  PAGE_ROW_GAP,
  pageJumpTop,
  restoreScrollAnchor,
  visiblePageRange,
  type ScrollAnchor,
} from "./virtual";
import { AUTO_ZOOM, computeScale, MAX_MANUAL_ZOOM, MIN_MANUAL_ZOOM, NARROW, SPINE, type ZoomSpec } from "./zoom";

export type PdfViewMode = "both" | "translated" | "original";

export interface PdfPagesViewHandle {
  goTo: (page: number, top?: number, smooth?: boolean, inset?: number) => void;
  jump: (page: number, top: number, bbox?: BlockData["bbox"]) => void;
  goOutline: (item: OutlineData) => { pickedScrollTop: number | null };
  captureAnchor: () => ReadingAnchor;
  prepareRelayout: () => void;
  getScroller: () => HTMLDivElement | null;
  highlightPage: (page: number | null) => void;
}

interface Props {
  ref?: Ref<PdfPagesViewHandle>;
  doc: DocumentData;
  jobId: string;
  mode: PdfViewMode;
  side: "left" | "right";
  zoom: ZoomSpec;
  onZoomChange: (nextZoom: ZoomSpec) => void;
  onZoomHud: (label: string) => void;
  backgroundUrl?: string;
  initialAnchor: ReadingAnchor;
  selectedSegment: string | null;
  editingOpen: boolean;
  onSelectSegment?: (id: string) => void;
  onEditSegment?: (id: string) => void;
  onClearSelection?: () => void;
  flash: string | null;
  marked?: ReadonlySet<string>;
  searchSegmentIds?: ReadonlySet<string>;
  currentSearchId: string | null;
  spot?: { id: string; n: number; term?: { source: string; target: string } } | null;
  revealKey: number;
  onCurrentPageChange: (page: number) => void;
  onScrollOutlineChange: (index: number) => void;
  onUserScroll?: (scrollTop: number) => void;
  onScaleChange: (scale: number, fitWidthScale: number) => void;
  onScrollerElement?: (el: HTMLDivElement | null) => void;
}

const DEFAULT_VIEWPORT_HEIGHT = 800;
const DRAG_THRESHOLD_PX = 5;
const EMPTY_BLOCKS: readonly BlockData[] = [];

function scrollerPaddingTop(el: HTMLElement | null): number {
  if (!el) return 0;
  return Number.parseFloat(window.getComputedStyle(el).paddingTop) || 0;
}

/** 网页字体加载完成的次数：字体换上后要重新拟合字号（先用后备字体测出的结果不准）。 */
function useFontsVersion(): number {
  const [version, setVersion] = useState(0);
  useEffect(() => {
    const fonts = document.fonts as FontFaceSet | undefined;
    if (!fonts) return;
    const bump = () => setVersion((v) => v + 1);
    fonts.addEventListener("loadingdone", bump);
    return () => fonts.removeEventListener("loadingdone", bump);
  }, []);
  return version;
}

export function PdfPagesView({
  ref,
  doc,
  jobId,
  mode,
  side,
  zoom,
  onZoomChange,
  onZoomHud,
  backgroundUrl,
  initialAnchor,
  selectedSegment,
  editingOpen,
  onSelectSegment,
  onEditSegment,
  onClearSelection,
  flash,
  marked,
  searchSegmentIds,
  currentSearchId,
  spot = null,
  revealKey,
  onCurrentPageChange,
  onScrollOutlineChange,
  onUserScroll,
  onScaleChange,
  onScrollerElement,
}: Props) {
  const firstPageIndex = doc.pages[0]?.index ?? 0;
  const resolvedInitialPage = doc.pages.some((p) => p.index === initialAnchor.page)
    ? initialAnchor.page
    : firstPageIndex;
  const resolvedInitialY = Math.max(0, initialAnchor.y);

  const [width, setWidth] = useState(1200);
  const [viewportHeight, setViewportHeight] = useState(DEFAULT_VIEWPORT_HEIGHT);
  // 缩放无关的阅读锚点：scale / mode / 宽度变化时首帧即能挂载正确页，不跳页、不闪白
  const [windowAnchor, setWindowAnchor] = useState<ScrollAnchor>(() => ({
    pageIndex: resolvedInitialPage,
    offsetInPt: resolvedInitialY,
  }));
  const [pinnedPage, setPinnedPage] = useState<number | null>(null);
  const [failedTextPages, setFailedTextPages] = useState<ReadonlySet<number>>(() => new Set());
  const [hovered, setHovered] = useState<string | null>(null);
  const [jumpTarget, setJumpTarget] = useState<JumpTarget | null>(null);
  const [highlightedPage, setHighlightedPage] = useState<number | null>(null);

  const scroller = useRef<HTMLDivElement>(null);
  const layoutScrollRef = useRef(0);
  const anchorRef = useRef<ScrollAnchor>({ pageIndex: resolvedInitialPage, offsetInPt: resolvedInitialY });
  const frame = useRef(0);
  const syncFrame = useRef(0);
  const jumpTimer = useRef<ReturnType<typeof setTimeout>>(undefined);
  const pinTimer = useRef<ReturnType<typeof setTimeout>>(undefined);
  const pageHighlightTimer = useRef<ReturnType<typeof setTimeout>>(undefined);

  // 只加载当前显示方式用得到的 PDF；本组件卸载（切到 flow）时 usePdf cleanup 自动释放文档与显存。
  const original = usePdf(mode === "both" || mode === "original" ? fileUrl(jobId, "original.pdf") : null);
  const background = usePdf(
    mode === "both" || mode === "translated"
      ? (backgroundUrl ?? fileUrl(jobId, "background.pdf", doc.job.content_version ?? 1))
      : null,
  );

  const texts = useMemo(() => blockTexts(doc), [doc]);
  const { byPage, byBlock } = useMemo(() => groupLinks(doc.links), [doc.links]);
  const fontsVersion = useFontsVersion();
  const contentVersion = typeof doc.job?.content_version === "number" ? doc.job.content_version : undefined;

  // 按文档预构建结构索引，避免交互和滚动时反复全量遍历
  const { blockById, blocksByPage, pagesBySegment, firstPageBySegment, formulasByPage, mediaByPage } = useMemo(() => {
    const bById = new Map<string, BlockData>();
    const bByPage = new Map<number, BlockData[]>();
    const pBySeg = new Map<string, Set<number>>();
    const firstBySeg = new Map<string, number>();
    const fByPage = new Map<number, Array<{ id: string; latex: string; bbox: BlockData["bbox"] }>>();
    const mByPage = new Map<number, BlockData[]>();
    for (const page of doc.pages) {
      const pageBlocks: BlockData[] = [];
      const pageMedia: BlockData[] = [];
      for (const b of page.blocks) {
        bById.set(b.id, b);
        if (
          (b.type === "figure" || b.type === "table") &&
          b.bbox.x1 - b.bbox.x0 >= 24 &&
          b.bbox.y1 - b.bbox.y0 >= 24
        ) {
          pageMedia.push(b);
        }
        const bt = texts.get(b.id);
        if (bt) {
          pageBlocks.push(bt.renderBox ? { ...b, bbox: bt.renderBox } : b);
          const segId = bt.segment.id;
          let set = pBySeg.get(segId);
          if (!set) {
            set = new Set();
            pBySeg.set(segId, set);
          }
          set.add(page.index);
        }
      }
      bByPage.set(page.index, pageBlocks);
      if (pageMedia.length > 0) mByPage.set(page.index, pageMedia);
    }
    for (const seg of doc.segments) {
      const firstBlock = bById.get(seg.block_ids[0] ?? "");
      if (firstBlock) firstBySeg.set(seg.id, firstBlock.page);
      for (const [key, f] of Object.entries(seg.formulas)) {
        if (f.page === null || !f.bbox || !f.latex) continue;
        const list = fByPage.get(f.page) ?? [];
        list.push({ id: `${seg.id}:${key}`, latex: f.latex, bbox: f.bbox });
        fByPage.set(f.page, list);
      }
    }
    return {
      blockById: bById,
      blocksByPage: bByPage,
      pagesBySegment: pBySeg,
      firstPageBySegment: firstBySeg,
      formulasByPage: fByPage,
      mediaByPage: mByPage,
    };
  }, [doc, texts]);

  const maxPageWidth = useMemo(
    () => (doc.pages.length ? Math.max(...doc.pages.map((p) => p.width)) : 600),
    [doc.pages],
  );
  const columns = mode === "both" ? 2 : 1;
  const { scale, fitWidthScale } = computeScale({ contentWidth: width, columns, maxPageWidth, zoom });
  const layout = useMemo(() => buildPageLayout(doc.pages, scale, PAGE_ROW_GAP), [doc.pages, scale]);
  const contentMinWidth = maxPageWidth * scale * columns + (columns - 1) * SPINE;

  useEffect(() => {
    onScaleChange(scale, fitWidthScale);
  }, [scale, fitWidthScale, onScaleChange]);

  const windowLayoutScroll = useMemo(
    () => restoreScrollAnchor(layout, windowAnchor, scale, 0) ?? 0,
    [layout, windowAnchor, scale],
  );
  const [visibleStart, visibleEnd] = useMemo(
    () => visiblePageRange(layout, windowLayoutScroll, viewportHeight, DEFAULT_OVERSCAN_PX),
    [layout, windowLayoutScroll, viewportHeight],
  );
  const visibleRangeRef = useRef<[number, number]>([visibleStart, visibleEnd]);
  const layoutRef = useRef(layout);
  const scaleRef = useRef(scale);
  const fitWidthScaleRef = useRef(fitWidthScale);
  const viewportHeightRef = useRef(viewportHeight);
  const outlineRef = useRef(doc.outline);
  const prevScaleRef = useRef<number | null>(null);
  const docRef = useRef(doc);

  useEffect(() => {
    visibleRangeRef.current = [visibleStart, visibleEnd];
    layoutRef.current = layout;
    scaleRef.current = scale;
    fitWidthScaleRef.current = fitWidthScale;
    viewportHeightRef.current = viewportHeight;
    outlineRef.current = doc.outline;
    docRef.current = doc;
  }, [visibleStart, visibleEnd, layout, scale, fitWidthScale, viewportHeight, doc]);

  useEffect(() => {
    const id = requestAnimationFrame(() => {
      onScrollOutlineChange(
        activeOutlineIndex(
          outlineRef.current,
          layoutRef.current,
          layoutScrollRef.current,
          scaleRef.current,
          CURRENT_PAGE_ANCHOR_PX,
        ),
      );
    });
    return () => cancelAnimationFrame(id);
  }, [doc.outline, onScrollOutlineChange]);

  // 缩放或切换显示方式导致 scale 变化时，在绘制前把真实 scrollTop 同步回锚点对应的文档位置
  useLayoutEffect(() => {
    if (prevScaleRef.current === scale) return;
    prevScaleRef.current = scale;
    const el = scroller.current;
    if (!el) return;
    const paddingTop = scrollerPaddingTop(el);
    const restoredScrollTop = restoreScrollAnchor(layout, anchorRef.current, scale, paddingTop);
    if (restoredScrollTop === null) return;
    el.scrollTop = restoredScrollTop;
    const actualLayoutScroll = Math.max(0, el.scrollTop - paddingTop);
    layoutScrollRef.current = actualLayoutScroll;
    const clampedAnchor = captureScrollAnchor(layout, actualLayoutScroll, scale);
    if (clampedAnchor) anchorRef.current = clampedAnchor;
    if (syncFrame.current) cancelAnimationFrame(syncFrame.current);
    syncFrame.current = requestAnimationFrame(() => {
      syncFrame.current = 0;
      const synced = captureScrollAnchor(layoutRef.current, layoutScrollRef.current, scaleRef.current);
      if (synced) setWindowAnchor(synced);
      onCurrentPageChange(currentPageAt(layoutRef.current, layoutScrollRef.current, CURRENT_PAGE_ANCHOR_PX));
      onScrollOutlineChange(
        activeOutlineIndex(
          outlineRef.current,
          layoutRef.current,
          layoutScrollRef.current,
          scaleRef.current,
          CURRENT_PAGE_ANCHOR_PX,
        ),
      );
    });
  }, [layout, scale, onCurrentPageChange, onScrollOutlineChange]);

  useEffect(() => {
    const el = scroller.current;
    onScrollerElement?.(el);
    if (!el) return;
    const ro = new ResizeObserver(([entry]) => {
      if (!entry) return;
      const nextWidth = entry.contentRect.width;
      const nextHeight = entry.contentRect.height;
      if (nextWidth > 0) {
        setWindowAnchor(anchorRef.current);
        setWidth(nextWidth);
      }
      if (nextHeight > 0) setViewportHeight(nextHeight);
    });
    ro.observe(el);
    return () => {
      ro.disconnect();
      onScrollerElement?.(null);
    };
  }, [onScrollerElement]);

  useEffect(() => {
    return () => {
      clearTimeout(jumpTimer.current);
      clearTimeout(pinTimer.current);
      clearTimeout(pageHighlightTimer.current);
      if (frame.current) cancelAnimationFrame(frame.current);
      if (syncFrame.current) cancelAnimationFrame(syncFrame.current);
    };
  }, []);

  const searchIdsByPage = useMemo(() => {
    const map = new Map<number, Set<string>>();
    if (!searchSegmentIds || searchSegmentIds.size === 0) return map;
    for (const segId of searchSegmentIds) {
      const pages = pagesBySegment.get(segId);
      if (!pages) continue;
      for (const pageIdx of pages) {
        let set = map.get(pageIdx);
        if (!set) {
          set = new Set();
          map.set(pageIdx, set);
        }
        set.add(segId);
      }
    }
    return map;
  }, [searchSegmentIds, pagesBySegment]);

  const markedByPage = useMemo(() => {
    const map = new Map<number, Set<string>>();
    if (!marked || marked.size === 0) return map;
    for (const segId of marked) {
      const pages = pagesBySegment.get(segId);
      if (!pages) continue;
      for (const pageIdx of pages) {
        let set = map.get(pageIdx);
        if (!set) {
          set = new Set();
          map.set(pageIdx, set);
        }
        set.add(segId);
      }
    }
    return map;
  }, [marked, pagesBySegment]);

  const handleTextLayerError = useCallback((pageIndex: number) => {
    setFailedTextPages((prev) => {
      if (prev.has(pageIndex)) return prev;
      const next = new Set(prev);
      next.add(pageIndex);
      return next;
    });
  }, []);

  const actualPageScale = useCallback(
    (el: HTMLElement | null, page: number): number | undefined => {
      if (!el) return undefined;
      const pageWidth = doc.pages.find((p) => p.index === page)?.width;
      const shownWidth = el
        .querySelector<HTMLElement>(`.page-row[data-page="${page}"] .page`)
        ?.getBoundingClientRect().width;
      return pageWidth && shownWidth ? shownWidth / pageWidth : undefined;
    },
    [doc.pages],
  );

  // 跳到某页的某个位置（top 为离页顶的 PDF 点），不依赖目标页已挂载
  const goTo = useCallback(
    (page: number, top = 0, smooth = true, inset = 56) => {
      const el = scroller.current;
      if (!el) return;
      const paddingTop = scrollerPaddingTop(el);
      const actualScale = actualPageScale(el, page);
      const targetScrollTop = pageJumpTop(layout, page, top, scale, inset, paddingTop, actualScale);
      if (targetScrollTop === null) return;
      const currentScrollTop = paddingTop + layoutScrollRef.current;
      const distance = Math.abs(targetScrollTop - currentScrollTop);
      // 远距离跳转不做跨几十页的长平滑动画，直接落位避免闪白与无谓挂载
      const useSmooth = smooth && distance <= viewportHeightRef.current * 1.5;
      el.scrollTo({ top: targetScrollTop, behavior: useSmooth ? "smooth" : "auto" });

      const targetLayoutScroll = Math.max(0, targetScrollTop - paddingTop);
      const targetAnchor = captureScrollAnchor(layout, targetLayoutScroll, scale);
      if (useSmooth) {
        setPinnedPage(page);
        clearTimeout(pinTimer.current);
        pinTimer.current = setTimeout(() => setPinnedPage(null), 900);
      } else {
        layoutScrollRef.current = targetLayoutScroll;
        if (targetAnchor) {
          anchorRef.current = targetAnchor;
          setWindowAnchor(targetAnchor);
        }
        setPinnedPage(null);
        onCurrentPageChange(page);
        onScrollOutlineChange(
          activeOutlineIndex(doc.outline, layout, targetLayoutScroll, scale, CURRENT_PAGE_ANCHOR_PX),
        );
      }
    },
    [layout, scale, actualPageScale, doc.outline, onCurrentPageChange, onScrollOutlineChange],
  );

  const jump = useCallback(
    (page: number, top: number, bbox?: BlockData["bbox"]) => {
      goTo(page, top);
      setJumpTarget({ page, top, bbox });
      clearTimeout(jumpTimer.current);
      jumpTimer.current = setTimeout(() => setJumpTarget(null), 2400);
    },
    [goTo],
  );

  const goToRef = useRef(goTo);
  useEffect(() => {
    goToRef.current = goTo;
  }, [goTo]);

  useImperativeHandle(
    ref,
    () => ({
      goTo,
      jump,
      goOutline: (item: OutlineData) => {
        const seg = item.segment_id ? doc.segments.find((s) => s.id === item.segment_id) : undefined;
        const block = seg ? blockById.get(seg.block_ids[0] ?? "") : undefined;
        const targetTop = block && block.page === item.page ? block.bbox.y0 : item.top;
        const el = scroller.current;
        const paddingTop = scrollerPaddingTop(el);
        const actualScale = actualPageScale(el, item.page);
        const rawTarget = pageJumpTop(layout, item.page, targetTop, scale, 56, paddingTop, actualScale);
        const maxScroll = el ? Math.max(0, el.scrollHeight - el.clientHeight) : 0;
        const pickedScrollTop =
          rawTarget === null ? null : maxScroll > 0 ? Math.min(rawTarget, maxScroll) : rawTarget;
        jump(item.page, targetTop, block?.bbox);
        return { pickedScrollTop };
      },
      captureAnchor: () => {
        const current = anchorRef.current;
        return capturePdfReadingAnchor(docRef.current, current.pageIndex, current.offsetInPt);
      },
      prepareRelayout: () => setWindowAnchor(anchorRef.current),
      getScroller: () => scroller.current,
      highlightPage: (page: number | null) => {
        clearTimeout(pageHighlightTimer.current);
        setHighlightedPage(page);
        if (page !== null) {
          pageHighlightTimer.current = setTimeout(() => setHighlightedPage(null), 2400);
        }
      },
    }),
    [goTo, jump, doc.segments, blockById, actualPageScale, layout, scale],
  );

  // 从别处（如修改记录）打开的段落不在视野里时，按统一布局坐标滚到它所在的页
  useEffect(() => {
    if (!selectedSegment) return;
    const pageIndex = firstPageBySegment.get(selectedSegment);
    if (pageIndex === undefined) return;
    const metric = layoutRef.current.byPageIndex.get(pageIndex);
    if (!metric) return;
    const viewTop = layoutScrollRef.current;
    const viewBottom = viewTop + viewportHeightRef.current;
    if (metric.bottom < viewTop || metric.top > viewBottom) {
      goToRef.current(pageIndex, 0, false, 0);
    }
  }, [selectedSegment, firstPageBySegment, revealKey]);

  // 从术语面板定位：滚到术语所在位置（只在 spot 变化时跳）
  useEffect(() => {
    if (!spot) return;
    const d = docRef.current;
    const seg = d.segments.find((s) => s.id === spot.id);
    if (!seg) return;
    const block = spot.term
      ? seg.block_ids
          .map((id) => ({ block: blockById.get(id), text: texts.get(id) }))
          .find(({ text }) => {
            if (!text) return false;
            const source = spot.term?.source.trim().toLowerCase();
            const target = spot.term?.target.trim().toLowerCase();
            return Boolean(
              (source && text.sourceText.toLowerCase().includes(source)) ||
                (target && text.text.toLowerCase().includes(target)),
            );
          })?.block
      : blockById.get(seg.block_ids[0] ?? "");
    if (!block) return;
    let nextFrame = 0;
    const raf = requestAnimationFrame(() => {
      nextFrame = requestAnimationFrame(() => {
        goToRef.current(block.page, block.bbox.y0, true, window.innerWidth < NARROW ? 12 : 56);
      });
    });
    return () => {
      cancelAnimationFrame(raf);
      cancelAnimationFrame(nextFrame);
    };
  }, [spot, texts, blockById]);

  // 拦截 Ctrl/Cmd + 滚轮（含触控板双指捏合）以及 Ctrl/Cmd + +/-/0，只缩放 PDF 纸面
  useEffect(() => {
    const el = scroller.current;
    if (!el) return;
    const stepZoom = (delta: number) => {
      const minScale = Math.min(MIN_MANUAL_ZOOM, fitWidthScaleRef.current);
      const next = Math.min(MAX_MANUAL_ZOOM, Math.max(minScale, Math.round((scaleRef.current + delta) * 100) / 100));
      setWindowAnchor(anchorRef.current);
      onZoomChange({ kind: "fixed", value: next });
      onZoomHud(`${Math.round(next * 100)}%`);
    };
    const onWheel = (e: WheelEvent) => {
      if (!(e.ctrlKey || e.metaKey) || e.deltaY === 0) return;
      e.preventDefault();
      const delta = Math.abs(e.deltaY) < 25 ? -e.deltaY * 0.008 : e.deltaY < 0 ? 0.12 : -0.12;
      stepZoom(delta);
    };
    const onZoomKey = (e: KeyboardEvent) => {
      if (e.defaultPrevented || e.isComposing || !(e.ctrlKey || e.metaKey) || e.altKey || hasOpenModal()) return;
      const active = document.activeElement;
      if (active?.closest('input, textarea, select, [contenteditable]:not([contenteditable="false"])')) return;
      if (e.key === "=" || e.key === "+") {
        e.preventDefault();
        stepZoom(0.15);
      } else if (e.key === "-") {
        e.preventDefault();
        stepZoom(-0.15);
      } else if (e.key === "0") {
        e.preventDefault();
        setWindowAnchor(anchorRef.current);
        onZoomChange(AUTO_ZOOM);
        onZoomHud(`${Math.round(fitWidthScaleRef.current * 100)}%`);
      }
    };
    el.addEventListener("wheel", onWheel, { passive: false });
    document.addEventListener("keydown", onZoomKey);
    return () => {
      el.removeEventListener("wheel", onWheel);
      document.removeEventListener("keydown", onZoomKey);
    };
  }, [onZoomChange, onZoomHud]);

  const onScroll = () => {
    if (frame.current) return;
    frame.current = requestAnimationFrame(() => {
      frame.current = 0;
      const el = scroller.current;
      if (!el) return;
      const paddingTop = scrollerPaddingTop(el);
      const layoutScroll = Math.max(0, el.scrollTop - paddingTop);
      layoutScrollRef.current = layoutScroll;
      const nextAnchor = captureScrollAnchor(layout, layoutScroll, scale);
      if (nextAnchor) anchorRef.current = nextAnchor;

      const [prevStart, prevEnd] = visibleRangeRef.current;
      const [nextStart, nextEnd] = visiblePageRange(layout, layoutScroll, viewportHeight, DEFAULT_OVERSCAN_PX);
      if ((nextStart !== prevStart || nextEnd !== prevEnd) && nextAnchor) {
        setWindowAnchor(nextAnchor);
      }
      const page = currentPageAt(layout, layoutScroll, CURRENT_PAGE_ANCHOR_PX);
      onCurrentPageChange(page);
      onScrollOutlineChange(
        activeOutlineIndex(outlineRef.current, layout, layoutScroll, scaleRef.current, CURRENT_PAGE_ANCHOR_PX),
      );
      onUserScroll?.(el.scrollTop);
      setHovered((prev) => (prev === null ? prev : null));
      if (pinnedPage !== null) {
        const pinnedMetric = layout.byPageIndex.get(pinnedPage);
        if (pinnedMetric && pinnedMetric.order >= nextStart && pinnedMetric.order <= nextEnd) {
          setPinnedPage(null);
        }
      }
    });
  };

  const mountedPages = useMemo(() => {
    const list: PageData[] = [];
    const seen = new Set<number>();
    if (visibleEnd >= visibleStart) {
      for (let i = visibleStart; i <= visibleEnd; i++) {
        const p = doc.pages[i];
        if (p && !seen.has(p.index)) {
          seen.add(p.index);
          list.push(p);
        }
      }
    }
    if (pinnedPage !== null && !seen.has(pinnedPage)) {
      const metric = layout.byPageIndex.get(pinnedPage);
      const pinned = metric ? doc.pages[metric.order] : undefined;
      if (pinned) list.push(pinned);
    }
    return list;
  }, [doc.pages, visibleStart, visibleEnd, pinnedPage, layout]);

  return (
    <div
      className="pages"
      ref={scroller}
      tabIndex={-1}
      onScroll={onScroll}
      onCopy={(e) => {
        interceptMathSelectionCopy(e);
      }}
    >
      {(original.error || background.error) && (
        <p className="error">PDF 加载失败：{original.error ?? background.error}</p>
      )}
      <div className="pages-canvas" style={{ height: layout.totalHeight, minWidth: contentMinWidth }}>
        {mountedPages.map((page) => {
          const metric = layout.byPageIndex.get(page.index);
          const pageTop = metric?.top ?? 0;
          const pageHeight = metric?.height ?? page.height * scale;
          const pageHovered = hovered && pagesBySegment.get(hovered)?.has(page.index) ? hovered : null;
          const pageSelected =
            selectedSegment && pagesBySegment.get(selectedSegment)?.has(page.index) ? selectedSegment : null;
          const pageFlash = flash && pagesBySegment.get(flash)?.has(page.index) ? flash : null;
          const pageCurrentSearch =
            currentSearchId && pagesBySegment.get(currentSearchId)?.has(page.index) ? currentSearchId : null;
          return (
            <PageRow
              key={page.index}
              page={page}
              highlighted={highlightedPage === page.index}
              top={pageTop}
              rowHeight={pageHeight}
              blocks={blocksByPage.get(page.index) ?? EMPTY_BLOCKS}
              scale={scale}
              mode={mode}
              original={original.doc}
              background={background.doc}
              textLayerFailed={failedTextPages.has(page.index)}
              onTextLayerError={handleTextLayerError}
              texts={texts}
              hovered={pageHovered}
              flash={pageFlash}
              marked={markedByPage.get(page.index)}
              selected={pageSelected}
              fontsVersion={fontsVersion}
              side={side}
              searchIds={searchIdsByPage.get(page.index)}
              currentSearchId={pageCurrentSearch}
              onHover={setHovered}
              onSelect={onSelectSegment}
              onEdit={onEditSegment}
              editingOpen={editingOpen}
              onClearSelection={onClearSelection}
              pageLinks={byPage.get(page.index)}
              blockLinks={byBlock}
              pageFormulas={formulasByPage.get(page.index)}
              mediaBlocks={mediaByPage.get(page.index)}
              jobId={jobId}
              contentVersion={contentVersion}
              jumpTarget={jumpTarget?.page === page.index ? jumpTarget : null}
              term={spot?.term}
              onJump={jump}
            />
          );
        })}
      </div>
    </div>
  );
}

interface RowProps {
  page: PageData;
  highlighted: boolean;
  top: number;
  rowHeight: number;
  blocks: readonly BlockData[];
  scale: number;
  mode: PdfViewMode;
  original: PDFDocumentProxy | null;
  background: PDFDocumentProxy | null;
  textLayerFailed: boolean;
  onTextLayerError: (pageIndex: number) => void;
  texts: Map<string, BlockText>;
  hovered: string | null;
  flash: string | null;
  marked: ReadonlySet<string> | undefined;
  selected: string | null;
  fontsVersion: number;
  side: "left" | "right";
  searchIds: ReadonlySet<string> | undefined;
  currentSearchId: string | null;
  onHover: (id: string | null) => void;
  onSelect?: (id: string) => void;
  onEdit?: (id: string) => void;
  editingOpen: boolean;
  onClearSelection?: () => void;
  pageLinks: LinkData[] | undefined;
  blockLinks: Map<string, LinkData[]>;
  pageFormulas: ReadonlyArray<{ id: string; latex: string; bbox: BlockData["bbox"] }> | undefined;
  mediaBlocks: readonly BlockData[] | undefined;
  jobId: string;
  contentVersion?: number;
  jumpTarget: JumpTarget | null;
  term: { source: string; target: string } | undefined;
  onJump: (page: number, top: number) => void;
}

function highlightPlainText(text: string, needle: string | undefined, key: string): ReactNode {
  const value = needle?.trim();
  if (!value) return text;
  const escaped = value.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  const re = new RegExp(escaped, "gi");
  const parts: ReactNode[] = [];
  let at = 0;
  let match: RegExpExecArray | null;
  let index = 0;
  while ((match = re.exec(text))) {
    if (match.index > at) parts.push(text.slice(at, match.index));
    parts.push(
      <mark className="term-highlight" key={`${key}-${index}`}>
        {match[0]}
      </mark>,
    );
    at = match.index + match[0].length;
    index += 1;
  }
  return at === 0 ? text : [...parts, text.slice(at)];
}

const PageRow = memo(function PageRow({
  page,
  top,
  rowHeight,
  blocks,
  scale,
  mode,
  original,
  background,
  textLayerFailed,
  onTextLayerError,
  texts,
  hovered,
  flash,
  marked,
  selected,
  fontsVersion,
  side,
  searchIds,
  currentSearchId,
  onHover,
  onSelect,
  onEdit,
  editingOpen,
  onClearSelection,
  pageLinks,
  blockLinks,
  pageFormulas,
  mediaBlocks,
  jobId,
  contentVersion,
  jumpTarget,
  highlighted,
  term,
  onJump,
}: RowProps) {
  const pageWidthPx = Math.max(1, Math.round(page.width * scale));
  const pageHeightPx = Math.max(1, Math.round(page.height * scale));
  const size = { width: pageWidthPx, height: pageHeightPx };
  const hoveredSegRef = useRef<string | null>(null);
  const pointerDownRef = useRef<{ x: number; y: number } | null>(null);
  const mark = (segId: string) =>
    (segId === selected ? " selected" : segId === hovered ? " hovered" : "") +
    (segId === flash ? " flash" : marked?.has(segId) ? " marked" : "") +
    (searchIds?.has(segId) ? " search-hit" : "") +
    (currentSearchId === segId ? " search-current" : "");

  const useNativeTextLayer = Boolean(original && page.kind === "native" && !textLayerFailed);
  const handleError = useCallback(() => onTextLayerError(page.index), [onTextLayerError, page.index]);

  const segmentAtPointer = (e: React.MouseEvent<HTMLDivElement>): string | null => {
    const rect = e.currentTarget.getBoundingClientRect();
    const effectiveScale = page.width > 0 && rect.width > 0 ? rect.width / page.width : scale;
    if (effectiveScale <= 0) return null;
    const xPt = (e.clientX - rect.left) / effectiveScale;
    const yPt = (e.clientY - rect.top) / effectiveScale;
    const block = hitBlockAt(blocks, xPt, yPt);
    return block ? (texts.get(block.id)?.segment.id ?? null) : null;
  };

  const onOriginalPointerDown = (e: React.PointerEvent<HTMLDivElement>) => {
    pointerDownRef.current = { x: e.clientX, y: e.clientY };
  };

  const onOriginalMouseMove = (e: React.MouseEvent<HTMLDivElement>) => {
    const segId = segmentAtPointer(e);
    if (segId === hoveredSegRef.current) return;
    hoveredSegRef.current = segId;
    onHover(segId);
  };

  const onOriginalMouseLeave = () => {
    pointerDownRef.current = null;
    if (hoveredSegRef.current === null && hovered === null) return;
    hoveredSegRef.current = null;
    onHover(null);
  };

  const onOriginalClick = (e: React.MouseEvent<HTMLDivElement>) => {
    const down = pointerDownRef.current;
    pointerDownRef.current = null;
    if (down && Math.hypot(e.clientX - down.x, e.clientY - down.y) > DRAG_THRESHOLD_PX) return;
    if (window.getSelection()?.toString()) return;
    const segId = segmentAtPointer(e);
    if (segId) onSelect?.(segId);
    else onClearSelection?.();
  };

  const onOriginalDoubleClick = (e: React.MouseEvent<HTMLDivElement>) => {
    const segId = segmentAtPointer(e);
    if (segId) onEdit?.(segId);
  };

  const quickAnchorBlock =
    selected && !editingOpen && onEdit
      ? (blocks.find((b) => texts.get(b.id)?.segment.id === selected && texts.get(b.id)?.first) ??
        blocks.find((b) => texts.get(b.id)?.segment.id === selected) ??
        null)
      : null;
  const quickAnchorRect = quickAnchorBlock
    ? (() => {
        const t = texts.get(quickAnchorBlock.id);
        const renderBlock = t?.renderBox ? { ...quickAnchorBlock, bbox: t.renderBox } : quickAnchorBlock;
        return t ? layoutBox(renderBlock, page.blocks, page.width, t.sourceText) : quickAnchorBlock.bbox;
      })()
    : null;
  const quickBar =
    selected && quickAnchorRect && onEdit ? (
      <div
        className="seg-quick-bar"
        style={{
          left: Math.min(Math.max(8, quickAnchorRect.x1 * scale - 92), Math.max(8, page.width * scale - 102)),
          top: Math.max(6, quickAnchorRect.y0 * scale - 32),
        }}
        onClick={(e) => e.stopPropagation()}
        onDoubleClick={(e) => e.stopPropagation()}
      >
        <button
          type="button"
          className="seg-quick-btn"
          onClick={() => onEdit(selected)}
          title="打开段落编辑抽屉（也可直接双击段落）"
        >
          <svg className="ui-icon" viewBox="0 0 24 24" aria-hidden="true">
            <path d="M12 20h9" />
            <path d="M16.5 3.5a2.121 2.121 0 0 1 3 3L7 19l-4 1 1-4L16.5 3.5z" />
          </svg>
          <span>校对译文</span>
        </button>
      </div>
    ) : null;

  const isDisplayFormula = (bbox: BlockData["bbox"]) =>
    !blocks.some(
      (b) => bbox.y0 >= b.bbox.y0 - 4 && bbox.y1 <= b.bbox.y1 + 4 && bbox.x0 >= b.bbox.x0 - 4 && bbox.x1 <= b.bbox.x1 + 4,
    );
  const displayFormulas = pageFormulas?.filter((f) => isDisplayFormula(f.bbox));

  return (
    <div
      className={`page-row${mode === "both" ? "" : " single"}${side === "left" ? " side-left" : ""}${highlighted ? " page-located" : ""}`}
      data-page={page.index}
      style={{ height: Math.round(rowHeight), top: Math.round(top) }}
    >
      {mode !== "translated" && (
        <div
          className="page"
          style={size}
          aria-label={`原文第 ${page.index + 1} 页`}
          onPointerDown={onOriginalPointerDown}
          onMouseMove={onOriginalMouseMove}
          onMouseLeave={onOriginalMouseLeave}
          onClick={onOriginalClick}
          onDoubleClick={onOriginalDoubleClick}
        >
          {original && <PdfCanvas doc={original} page={page.index} scale={scale} />}
          <div className="hit-layer" aria-hidden="true">
            {blocks.map((b) => {
              const t = texts.get(b.id);
              if (!t) return null;
              return (
                <div
                  key={b.id}
                  className={`hit${mark(t.segment.id)}`}
                  style={{
                    left: b.bbox.x0 * scale,
                    top: b.bbox.y0 * scale,
                    width: (b.bbox.x1 - b.bbox.x0) * scale,
                    height: (b.bbox.y1 - b.bbox.y0) * scale,
                  }}
                />
              );
            })}
          </div>
          {useNativeTextLayer && original ? (
            <PdfTextLayer
              doc={original}
              page={page.index}
              scale={scale}
              highlight={term?.source}
              onError={handleError}
            />
          ) : (
            <div className="source-text-layer" aria-label={`原文第 ${page.index + 1} 页文字`}>
              {blocks.map((b) => {
                const t = texts.get(b.id);
                return t ? (
                  <div
                    key={b.id}
                    className="source-text"
                    style={{
                      left: b.bbox.x0 * scale,
                      top: b.bbox.y0 * scale,
                      width: (b.bbox.x1 - b.bbox.x0) * scale,
                      height: (b.bbox.y1 - b.bbox.y0) * scale,
                      fontSize: b.font_size * scale,
                    }}
                    aria-label={t.sourceText}
                  >
                    {highlightPlainText(
                      t.sourceText.replace(/<m\d+\/>/g, "[公式]").replace(/<\/?(?:sup|sub|b|i)>/g, ""),
                      term?.source,
                      `source-${b.id}`,
                    )}
                  </div>
                ) : null;
              })}
            </div>
          )}
          {pageFormulas && pageFormulas.length > 0 && (
            <div className="formula-select-layer" aria-label={`原文第 ${page.index + 1} 页公式`}>
              {pageFormulas.map((f) => {
                const display = isDisplayFormula(f.bbox);
                return (
                  <span
                    key={f.id}
                    className="formula-select"
                    data-latex={f.latex}
                    data-display={display ? "true" : undefined}
                    title="可划选或复制该公式（自动适配 Markdown LaTeX 与 Word 原生公式）"
                    style={{
                      left: f.bbox.x0 * scale,
                      top: f.bbox.y0 * scale,
                      width: Math.max(8, (f.bbox.x1 - f.bbox.x0) * scale),
                      height: Math.max(10, (f.bbox.y1 - f.bbox.y0) * scale),
                    }}
                  >
                    {display ? `$$${f.latex}$$` : `$${f.latex}$`}
                  </span>
                );
              })}
            </div>
          )}
          {pageLinks && <LinkLayer links={pageLinks} scale={scale} onJump={onJump} />}
          {mediaBlocks && mediaBlocks.length > 0 && (
            <FigureLayer
              jobId={jobId}
              contentVersion={contentVersion}
              blocks={mediaBlocks}
              scale={scale}
              pageHeight={page.height}
            />
          )}
          {jumpTarget && <JumpMarker target={jumpTarget} scale={scale} pageWidth={page.width} />}
          {mode === "original" && quickBar}
        </div>
      )}
      {mode !== "original" && (
        <div
          className="page"
          style={size}
          aria-label={`译文第 ${page.index + 1} 页`}
          onClick={(e) => {
            if (e.target === e.currentTarget) onClearSelection?.();
          }}
        >
          {background && <PdfCanvas doc={background} page={page.index} scale={scale} />}
          {jumpTarget && <JumpMarker target={jumpTarget} scale={scale} pageWidth={page.width} />}
          <div
            className="overlay"
            style={size}
            onClick={(e) => {
              if (e.target === e.currentTarget) onClearSelection?.();
            }}
          >
            {blocks.map((b) => {
              const t = texts.get(b.id);
              return t ? (
                <OverlayBlock
                  key={b.id}
                  item={t}
                  pageBlocks={page.blocks}
                  pageWidth={page.width}
                  className={mark(t.segment.id)}
                  scale={scale}
                  fontsVersion={fontsVersion}
                  onHover={onHover}
                  onSelect={onSelect}
                  onEdit={onEdit}
                  links={blockLinks.get(b.id)}
                  highlight={term?.target}
                  onJump={onJump}
                />
              ) : null;
            })}
          </div>
          {displayFormulas && displayFormulas.length > 0 && (
            <div className="formula-select-layer" aria-label={`译文第 ${page.index + 1} 页独立公式`}>
              {displayFormulas.map((f) => (
                <span
                  key={f.id}
                  className="formula-select"
                  data-latex={f.latex}
                  data-display="true"
                  title="可划选或复制该公式（自动适配 Markdown LaTeX 与 Word 原生公式）"
                  style={{
                    left: f.bbox.x0 * scale,
                    top: f.bbox.y0 * scale,
                    width: Math.max(8, (f.bbox.x1 - f.bbox.x0) * scale),
                    height: Math.max(10, (f.bbox.y1 - f.bbox.y0) * scale),
                  }}
                >
                  {`$$${f.latex}$$`}
                </span>
              ))}
            </div>
          )}
          {quickBar}
          {mediaBlocks && mediaBlocks.length > 0 && (
            <FigureLayer
              jobId={jobId}
              contentVersion={contentVersion}
              blocks={mediaBlocks}
              scale={scale}
              pageHeight={page.height}
            />
          )}
          {pageLinks && <LinkLayer links={pageLinks.filter((l) => !l.block_id)} scale={scale} onJump={onJump} />}
        </div>
      )}
    </div>
  );
});
