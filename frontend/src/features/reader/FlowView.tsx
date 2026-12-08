/**
 * 逐段阅读主容器：
 * - 顶部固定挂载 FlowSubbar（章节跳转下拉、三态语言、中英上下顺序、全中文阅读设置、等宽页码）；
 * - 消费 DocumentOut.flow，采用流式活跃窗口 + 上下占位块虚拟化（零重叠、DOM 节点受控）；
 * - 支持中英对照 / 仅译文 / 仅原文三态、译文在上/原文在上互换、卡片虚线/简洁无框、高清原图灯箱与可折叠可筛选参考文献组；
 * - 任何跳转、搜索、链接、术语定位或选中落入参考文献组时自动展开并清空筛选词。
 */
import {
  useCallback,
  useEffect,
  useImperativeHandle,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type CSSProperties,
  type Ref,
} from "react";

import type { DocumentData, FlowDocumentData, FlowLinkData, OutlineData } from "@/shared/api/client";
import { hasOpenModal } from "@/shared/feedback/ConfirmDialog";
import { interceptMathSelectionCopy } from "@/shared/math/clipboard";

import {
  buildFlowIndex,
  findFigureMediaForSegment,
  flowNodePrimaryBlockId,
  flowNodeY0,
  resolveFlowTarget,
  type ReadingAnchor,
  type TopFlowItem,
} from "./flowAnchor";
import { FlowLightbox, type FlowLightboxPayload } from "./FlowLightbox";
import { FlowNodeCard, type FlowCardCallbacks, type FlowCardContext } from "./FlowNodeCard";
import { FlowRefGroup } from "./FlowRefGroup";
import { FlowSubbar } from "./FlowSubbar";
import {
  activeFlowOutlineIndex,
  buildFlowLayout,
  captureFlowViewportAnchor,
  estimateFlowNodeHeight,
  FLOW_ANCHOR_OFFSET_PX,
  FLOW_NODE_GAP,
  FLOW_OUTLINE_ANCHOR_PX,
  FLOW_OVERSCAN_PX,
  flowNodeIndexAt,
  restoreFlowViewportAnchor,
  visibleFlowRange,
  type FlowViewportAnchor,
} from "./flowVirtual";
import {
  FLOW_FONT_MAX_STEP,
  FLOW_FONT_MIN_STEP,
  flowFontSizePx,
  type FlowCardStyle,
  type FlowMode,
  type FlowOrder,
} from "./prefs";
import type { SearchHit } from "./search";

export interface FlowViewHandle {
  jumpToNode: (nodeId: string, options?: { flash?: boolean; smooth?: boolean; expandSource?: boolean }) => boolean;
  jumpToPage: (page: number, smooth?: boolean) => boolean;
  jumpToSegment: (segmentId: string, options?: { flash?: boolean; expandSource?: boolean }) => boolean;
  jumpToOutline: (item: OutlineData, index: number) => { pickedScrollTop: number | null };
  jumpToSearchHit: (hit: SearchHit, query: string) => void;
  captureAnchor: () => ReadingAnchor;
  prepareFontStepChange: () => void;
  getScroller: () => HTMLDivElement | null;
}

interface Props {
  ref?: Ref<FlowViewHandle>;
  doc: DocumentData;
  flow: FlowDocumentData;
  jobId: string;
  flowMode: FlowMode;
  flowOrder: FlowOrder;
  flowCardStyle: FlowCardStyle;
  flowFontStep: number;
  onFlowModeChange: (nextMode: FlowMode) => void;
  onFlowOrderChange: (nextOrder: FlowOrder) => void;
  onFlowCardStyleChange: (nextStyle: FlowCardStyle) => void;
  onFlowFontStepChange: (nextStep: number) => void;
  onFontHud: (label: string) => void;
  outline: readonly OutlineData[];
  activeOutlineIndex: number;
  showOutline: boolean;
  isNarrowViewport: boolean;
  onGoOutline: (item: OutlineData) => void;
  currentPageOrder: number;
  totalPages: number;
  initialAnchor: ReadingAnchor;
  selectedSegment: string | null;
  editingOpen: boolean;
  onSelectSegment?: (id: string) => void;
  onEditSegment?: (id: string) => void;
  onClearSelection?: () => void;
  marked?: ReadonlySet<string>;
  searchHits: readonly SearchHit[];
  currentSearchHit: SearchHit | null;
  searchQuery: string;
  searchOpen: boolean;
  spot?: { id: string; n: number; term?: { source: string; target: string } } | null;
  revealKey: number;
  onOpenOriginalPage: (page: number, y?: number) => void;
  onCurrentPageChange: (page: number) => void;
  onScrollOutlineChange: (index: number) => void;
  onUserScroll?: (scrollTop: number) => void;
  onScrollerElement?: (el: HTMLDivElement | null) => void;
}

const DEFAULT_VIEWPORT_HEIGHT = 800;

export function FlowView({
  ref,
  doc,
  flow,
  jobId,
  flowMode,
  flowOrder,
  flowCardStyle,
  flowFontStep,
  onFlowModeChange,
  onFlowOrderChange,
  onFlowCardStyleChange,
  onFlowFontStepChange,
  onFontHud,
  outline,
  activeOutlineIndex,
  showOutline,
  isNarrowViewport,
  onGoOutline,
  currentPageOrder,
  totalPages,
  initialAnchor,
  selectedSegment,
  editingOpen,
  onSelectSegment,
  onEditSegment,
  onClearSelection,
  marked,
  searchHits,
  currentSearchHit,
  searchQuery,
  searchOpen,
  spot = null,
  revealKey,
  onOpenOriginalPage,
  onCurrentPageChange,
  onScrollOutlineChange,
  onUserScroll,
  onScrollerElement,
}: Props) {
  const index = useMemo(() => buildFlowIndex(doc), [doc]);
  const fontSizePx = flowFontSizePx(flowFontStep);
  const contentVersion = typeof doc.job?.content_version === "number" ? doc.job.content_version : undefined;

  const scrollerRef = useRef<HTMLDivElement>(null);
  const [viewportHeight, setViewportHeight] = useState(DEFAULT_VIEWPORT_HEIGHT);
  const [contentWidth, setContentWidth] = useState(720);

  // 首帧锚点若直接落入某参考文献组，初始化即展开该组
  const [expandedRefGroups, setExpandedRefGroups] = useState<ReadonlySet<string>>(() => {
    const initial = resolveFlowTarget(index, initialAnchor);
    const owner = initial ? index.topItems[initial.topIndex] : undefined;
    if (owner?.refNodes) return new Set([owner.id]);
    return new Set();
  });
  const [refFilters, setRefFilters] = useState<ReadonlyMap<string, string>>(() => new Map());
  const [lightbox, setLightbox] = useState<FlowLightboxPayload | null>(null);

  // 当外部选中的段落落入折叠的参考文献组时，立即自动展开该组并清空筛选词
  const [prevSelectedSegment, setPrevSelectedSegment] = useState(selectedSegment);
  if (selectedSegment !== prevSelectedSegment) {
    setPrevSelectedSegment(selectedSegment);
    if (selectedSegment) {
      const segNode = index.nodeBySegment.get(selectedSegment);
      const owner = segNode ? index.topNodeById.get(segNode.id) : undefined;
      if (owner?.refNodes) {
        if (!expandedRefGroups.has(owner.id)) {
          const next = new Set(expandedRefGroups);
          next.add(owner.id);
          setExpandedRefGroups(next);
        }
        if (refFilters.has(owner.id)) {
          const nextFilters = new Map(refFilters);
          nextFilters.delete(owner.id);
          setRefFilters(nextFilters);
        }
      }
    }
  }

  const layoutKey = `${flowFontStep}:${flowMode}:${flowCardStyle}`;
  const [heightStore, setHeightStore] = useState<{ key: string; map: ReadonlyMap<string, number> }>(() => ({
    key: layoutKey,
    map: new Map(),
  }));
  const measuredHeights = useMemo(
    () => (heightStore.key === layoutKey ? heightStore.map : new Map<string, number>()),
    [heightStore, layoutKey],
  );

  // 估算各顶层节点高度（随字号、语言模式、内容宽度与参考文献展开态更新）
  const estimatedHeights = useMemo(
    () =>
      index.topItems.map((item) =>
        estimateFlowNodeHeight(item, index, fontSizePx, flowMode, contentWidth, expandedRefGroups),
      ),
    [index, fontSizePx, flowMode, contentWidth, expandedRefGroups],
  );

  const layout = useMemo(
    () => buildFlowLayout(index.topItems, measuredHeights, estimatedHeights, FLOW_NODE_GAP),
    [index.topItems, measuredHeights, estimatedHeights],
  );

  const [initialScroll] = useState(() => {
    const resolved = resolveFlowTarget(index, initialAnchor);
    if (!resolved) return { top: 0, anchor: null as FlowViewportAnchor | null, page: doc.pages[0]?.index ?? 0 };
    const metric = layout.items[resolved.topIndex];
    if (!metric) return { top: 0, anchor: null as FlowViewportAnchor | null, page: doc.pages[0]?.index ?? 0 };
    const ratio = initialAnchor.ratioInNode ?? 0;
    const top = Math.max(0, Math.round(metric.top + metric.height * ratio - FLOW_ANCHOR_OFFSET_PX));
    return { top, anchor: { nodeId: metric.id, ratioInNode: ratio }, page: metric.page };
  });

  const [scrollTop, setScrollTop] = useState(initialScroll.top);
  const [pinnedIndex, setPinnedIndex] = useState<number | null>(null);
  const [expandedSources, setExpandedSources] = useState<ReadonlySet<string>>(() => new Set());
  const [autoExpandedNode, setAutoExpandedNode] = useState<string | null>(null);
  const [flashNodeId, setFlashNodeId] = useState<string | null>(null);

  const effectiveAutoExpandedNode =
    (flowMode === "mono" || flowMode === "source") && (searchOpen || Boolean(spot)) ? autoExpandedNode : null;

  const flashTimer = useRef<ReturnType<typeof setTimeout>>(undefined);
  const pinTimer = useRef<ReturnType<typeof setTimeout>>(undefined);
  const frameRef = useRef(0);
  const syncFrameRef = useRef(0);
  const refRevealFrameRef = useRef(0);
  const scrollTopRef = useRef(initialScroll.top);
  const viewportAnchorRef = useRef<FlowViewportAnchor | null>(initialScroll.anchor);
  const pendingFontAnchorRef = useRef<FlowViewportAnchor | null>(null);
  const initialRestoredRef = useRef(false);
  const prevFontStepRef = useRef(flowFontStep);
  const prevFlowModeRef = useRef(flowMode);
  const prevFlowOrderRef = useRef(flowOrder);
  const prevFlowCardStyleRef = useRef(flowCardStyle);

  const layoutRef = useRef(layout);
  const indexRef = useRef(index);
  const flowRef = useRef(flow);
  const flowModeRef = useRef(flowMode);
  const flowFontStepRef = useRef(flowFontStep);
  const selectedSegmentRef = useRef(selectedSegment);

  useEffect(() => {
    layoutRef.current = layout;
    indexRef.current = index;
    flowRef.current = flow;
    flowModeRef.current = flowMode;
    flowFontStepRef.current = flowFontStep;
    selectedSegmentRef.current = selectedSegment;
  }, [layout, index, flow, flowMode, flowFontStep, selectedSegment]);

  const triggerFlash = useCallback((nodeId: string) => {
    setFlashNodeId(nodeId);
    clearTimeout(flashTimer.current);
    flashTimer.current = setTimeout(() => setFlashNodeId((cur) => (cur === nodeId ? null : cur)), 2400);
  }, []);

  const ensureRefGroupVisible = useCallback((owner: TopFlowItem | undefined): boolean => {
    if (!owner?.refNodes) return false;
    const gid = owner.id;
    setExpandedRefGroups((prev) => {
      if (prev.has(gid)) return prev;
      const next = new Set(prev);
      next.add(gid);
      return next;
    });
    setRefFilters((prev) => {
      if (!prev.has(gid)) return prev;
      const next = new Map(prev);
      next.delete(gid);
      return next;
    });
    return true;
  }, []);

  const scrollToTopIndex = useCallback(
    (topIdx: number, targetNodeId: string, options?: { smooth?: boolean; flash?: boolean; inset?: number }) => {
      const owner = indexRef.current.topItems[topIdx];
      const isRefGroup = ensureRefGroupVisible(owner);
      const el = scrollerRef.current;
      const metric = layoutRef.current.items[topIdx];
      if (!metric) return false;
      const inset = options?.inset ?? 48;
      const targetScroll = Math.max(0, metric.top - inset);
      if (el) {
        const dist = Math.abs(targetScroll - el.scrollTop);
        const useSmooth = Boolean(options?.smooth) && dist <= viewportHeight * 1.5;
        if (useSmooth && typeof el.scrollTo === "function") {
          el.scrollTo({ top: targetScroll, behavior: "smooth" });
        } else {
          el.scrollTop = targetScroll;
        }
      }
      scrollTopRef.current = targetScroll;
      setScrollTop(targetScroll);
      viewportAnchorRef.current = { nodeId: metric.id, ratioInNode: 0 };
      setPinnedIndex(topIdx);
      clearTimeout(pinTimer.current);
      pinTimer.current = setTimeout(() => setPinnedIndex(null), 900);

      onCurrentPageChange(metric.page);
      onScrollOutlineChange(
        activeFlowOutlineIndex(
          flowRef.current.outline_targets,
          indexRef.current.topNodeById,
          layoutRef.current,
          targetScroll,
          FLOW_OUTLINE_ANCHOR_PX,
        ),
      );
      if (options?.flash) triggerFlash(targetNodeId);

      // 若目标位于刚展开的参考文献组内部，下一帧对齐到具体文献条目的真实几何位置
      if (isRefGroup && targetNodeId && targetNodeId !== metric.id) {
        if (refRevealFrameRef.current) cancelAnimationFrame(refRevealFrameRef.current);
        refRevealFrameRef.current = requestAnimationFrame(() => {
          refRevealFrameRef.current = 0;
          const scroller = scrollerRef.current;
          if (!scroller) return;
          const targetEl = scroller.querySelector<HTMLElement>(`[data-node-id="${CSS.escape(targetNodeId)}"]`);
          if (!targetEl) return;
          const tRect = targetEl.getBoundingClientRect();
          const sRect = scroller.getBoundingClientRect();
          if (tRect.height <= 0 || sRect.height <= 0) return;
          const desired = Math.max(0, Math.round(scroller.scrollTop + (tRect.top - sRect.top) - inset));
          scroller.scrollTop = desired;
          scrollTopRef.current = desired;
          setScrollTop(desired);
        });
      }
      return true;
    },
    [viewportHeight, onCurrentPageChange, onScrollOutlineChange, triggerFlash, ensureRefGroupVisible],
  );

  // 首帧挂载时按 initialScroll 同步 DOM scrollTop 与当前页/目录状态
  useLayoutEffect(() => {
    if (initialRestoredRef.current) return;
    initialRestoredRef.current = true;
    if (scrollerRef.current) scrollerRef.current.scrollTop = initialScroll.top;
    onCurrentPageChange(initialScroll.page);
    onScrollOutlineChange(
      activeFlowOutlineIndex(
        flow.outline_targets,
        index.topNodeById,
        layout,
        initialScroll.top,
        FLOW_OUTLINE_ANCHOR_PX,
      ),
    );
  }, [initialScroll, flow.outline_targets, index.topNodeById, layout, onCurrentPageChange, onScrollOutlineChange]);

  // 字号步进、语言模式、中英顺序或卡片样式变化时按 { nodeId, ratioInNode } 精确恢复视口，避免跳动
  useLayoutEffect(() => {
    const styleChanged =
      prevFontStepRef.current !== flowFontStep ||
      prevFlowModeRef.current !== flowMode ||
      prevFlowOrderRef.current !== flowOrder ||
      prevFlowCardStyleRef.current !== flowCardStyle;
    if (styleChanged) {
      prevFontStepRef.current = flowFontStep;
      prevFlowModeRef.current = flowMode;
      prevFlowOrderRef.current = flowOrder;
      prevFlowCardStyleRef.current = flowCardStyle;
      if (!pendingFontAnchorRef.current && viewportAnchorRef.current) {
        pendingFontAnchorRef.current = viewportAnchorRef.current;
      }
    }
    const anchor = pendingFontAnchorRef.current;
    if (!anchor) return;
    pendingFontAnchorRef.current = null;
    const el = scrollerRef.current;
    if (!el) return;
    const domNode = el.querySelector<HTMLElement>(`[data-top-node-id="${CSS.escape(anchor.nodeId)}"]`);
    let targetScroll: number | null;
    if (domNode && domNode.offsetHeight > 0) {
      targetScroll = Math.max(
        0,
        Math.round(domNode.offsetTop + domNode.offsetHeight * anchor.ratioInNode - FLOW_ANCHOR_OFFSET_PX),
      );
    } else {
      targetScroll = restoreFlowViewportAnchor(layout, anchor, FLOW_ANCHOR_OFFSET_PX);
    }
    if (targetScroll !== null) {
      el.scrollTop = targetScroll;
      scrollTopRef.current = targetScroll;
      viewportAnchorRef.current = anchor;
      if (syncFrameRef.current) cancelAnimationFrame(syncFrameRef.current);
      const nextScroll = targetScroll;
      syncFrameRef.current = requestAnimationFrame(() => {
        syncFrameRef.current = 0;
        setScrollTop(nextScroll);
      });
    }
  }, [flowFontStep, flowMode, flowOrder, flowCardStyle, layout]);

  // 监测滚动容器尺寸变化
  useEffect(() => {
    const el = scrollerRef.current;
    onScrollerElement?.(el);
    if (!el) return;
    const updateSize = () => {
      if (el.clientHeight > 0) setViewportHeight(el.clientHeight);
      if (el.clientWidth > 0) setContentWidth(Math.min(760, Math.max(280, el.clientWidth - 48)));
    };
    updateSize();
    if (typeof ResizeObserver !== "function") {
      return () => onScrollerElement?.(null);
    }
    const ro = new ResizeObserver(([entry]) => {
      if (!entry) return;
      if (entry.contentRect.height > 0) setViewportHeight(entry.contentRect.height);
      if (entry.contentRect.width > 0) setContentWidth(Math.min(760, Math.max(280, entry.contentRect.width - 48)));
    });
    ro.observe(el);
    return () => {
      ro.disconnect();
      onScrollerElement?.(null);
    };
  }, [onScrollerElement]);

  useEffect(() => {
    return () => {
      clearTimeout(flashTimer.current);
      clearTimeout(pinTimer.current);
      if (frameRef.current) cancelAnimationFrame(frameRef.current);
      if (syncFrameRef.current) cancelAnimationFrame(syncFrameRef.current);
      if (refRevealFrameRef.current) cancelAnimationFrame(refRevealFrameRef.current);
    };
  }, []);

  // 逐段快捷键：Ctrl/Cmd + +/-/0 调节字号，mono 态按 O 展开/收起当前选中段原文
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.defaultPrevented || e.isComposing || e.altKey || hasOpenModal()) return;
      const active = document.activeElement;
      if (active?.closest('input, textarea, select, [contenteditable]:not([contenteditable="false"])')) return;

      if (e.ctrlKey || e.metaKey) {
        if (e.key === "=" || e.key === "+") {
          e.preventDefault();
          const next = Math.min(FLOW_FONT_MAX_STEP, flowFontStepRef.current + 1);
          if (next !== flowFontStepRef.current) {
            pendingFontAnchorRef.current =
              viewportAnchorRef.current ??
              captureFlowViewportAnchor(layoutRef.current, scrollTopRef.current, FLOW_ANCHOR_OFFSET_PX);
            onFlowFontStepChange(next);
          }
          onFontHud(`${flowFontSizePx(next)}px`);
          return;
        }
        if (e.key === "-") {
          e.preventDefault();
          const next = Math.max(FLOW_FONT_MIN_STEP, flowFontStepRef.current - 1);
          if (next !== flowFontStepRef.current) {
            pendingFontAnchorRef.current =
              viewportAnchorRef.current ??
              captureFlowViewportAnchor(layoutRef.current, scrollTopRef.current, FLOW_ANCHOR_OFFSET_PX);
            onFlowFontStepChange(next);
          }
          onFontHud(`${flowFontSizePx(next)}px`);
          return;
        }
        if (e.key === "0") {
          e.preventDefault();
          if (flowFontStepRef.current !== 0) {
            pendingFontAnchorRef.current =
              viewportAnchorRef.current ??
              captureFlowViewportAnchor(layoutRef.current, scrollTopRef.current, FLOW_ANCHOR_OFFSET_PX);
            onFlowFontStepChange(0);
          }
          onFontHud(`${flowFontSizePx(0)}px`);
          return;
        }
      }

      if (!e.ctrlKey && !e.metaKey && e.key.toLowerCase() === "o" && flowModeRef.current === "mono") {
        const focusedNode = active?.closest<HTMLElement>("[data-node-id]")?.dataset.nodeId;
        const targetId =
          focusedNode ?? (selectedSegmentRef.current ? `s-${selectedSegmentRef.current}` : null);
        if (!targetId || !indexRef.current.nodeById.has(targetId)) return;
        e.preventDefault();
        setExpandedSources((prev) => {
          const next = new Set(prev);
          if (next.has(targetId)) next.delete(targetId);
          else next.add(targetId);
          return next;
        });
      }
    };
    document.addEventListener("keydown", onKeyDown);
    return () => document.removeEventListener("keydown", onKeyDown);
  }, [onFlowFontStepChange, onFontHud]);

  // 术语面板 spot 跳转（支持命中隐藏原文/译文自动临时展开、文献组自动展开、figure_text 落位同页 media）
  useEffect(() => {
    if (!spot) return;
    const raf = requestAnimationFrame(() => {
      const segNode = index.nodeBySegment.get(spot.id);
      if (segNode) {
        const owner = index.topNodeById.get(segNode.id);
        if (!owner) return;
        const seg = index.segmentById.get(spot.id);
        const srcNeedle = spot.term?.source.trim().toLowerCase() ?? "";
        const tgtNeedle = spot.term?.target.trim().toLowerCase() ?? "";
        const hitInSource = Boolean(srcNeedle && seg?.source.toLowerCase().includes(srcNeedle));
        const hitInTarget = Boolean(tgtNeedle && seg?.target?.toLowerCase().includes(tgtNeedle));
        const onlyHiddenSide =
          (flowModeRef.current === "mono" && hitInSource && !hitInTarget) ||
          (flowModeRef.current === "source" && hitInTarget && !hitInSource);
        setAutoExpandedNode(onlyHiddenSide ? segNode.id : null);
        scrollToTopIndex(owner.index, segNode.id, {
          smooth: true,
          flash: !hitInSource && !hitInTarget,
        });
        return;
      }
      const figMedia = findFigureMediaForSegment(spot.id, index);
      if (figMedia) {
        const owner = index.topNodeById.get(figMedia.id);
        if (owner) {
          setAutoExpandedNode(null);
          scrollToTopIndex(owner.index, figMedia.id, { smooth: true, flash: true });
        }
      }
    });
    return () => cancelAnimationFrame(raf);
  }, [spot, index, scrollToTopIndex]);

  // 修改记录 / 切段触发 revealKey 时滚入视野（若在文献组内也自动展开）
  useEffect(() => {
    if (!selectedSegment || revealKey === 0) return;
    const raf = requestAnimationFrame(() => {
      const resolved = resolveFlowTarget(index, { segmentId: selectedSegment, page: 0, y: 0 });
      if (!resolved) return;
      const owner = index.topItems[resolved.topIndex];
      const metric = layoutRef.current.items[resolved.topIndex];
      if (!metric) return;
      const viewTop = scrollTopRef.current;
      const viewBottom = viewTop + viewportHeight;
      if (owner?.refNodes || metric.bottom < viewTop || metric.top > viewBottom) {
        scrollToTopIndex(resolved.topIndex, resolved.targetNodeId, { smooth: false });
      }
    });
    return () => cancelAnimationFrame(raf);
  }, [selectedSegment, revealKey, index, viewportHeight, scrollToTopIndex]);

  const onToggleSource = useCallback((nodeId: string) => {
    setAutoExpandedNode((cur) => (cur === nodeId ? null : cur));
    setExpandedSources((prev) => {
      const next = new Set(prev);
      if (next.has(nodeId)) next.delete(nodeId);
      else next.add(nodeId);
      return next;
    });
  }, []);

  const onToggleRefGroup = useCallback((groupId: string) => {
    setExpandedRefGroups((prev) => {
      const next = new Set(prev);
      if (next.has(groupId)) next.delete(groupId);
      else next.add(groupId);
      return next;
    });
  }, []);

  const onRefFilterChange = useCallback((groupId: string, query: string) => {
    setRefFilters((prev) => {
      const next = new Map(prev);
      if (query) next.set(groupId, query);
      else next.delete(groupId);
      return next;
    });
  }, []);

  const onActivateLink = useCallback(
    (link: FlowLinkData) => {
      if (link.dest_node_id) {
        const owner = indexRef.current.topNodeById.get(link.dest_node_id);
        if (owner) {
          scrollToTopIndex(owner.index, link.dest_node_id, { smooth: true, flash: true });
          return;
        }
      }
      if (link.dest_block_id) {
        const node = indexRef.current.nodeByBlock.get(link.dest_block_id);
        const owner = node ? indexRef.current.topNodeById.get(node.id) : undefined;
        if (owner && node) {
          scrollToTopIndex(owner.index, node.id, { smooth: true, flash: true });
          return;
        }
      }
      if (link.dest_page !== null && link.dest_page !== undefined) {
        onOpenOriginalPage(link.dest_page, link.dest_y ?? 0);
      }
    },
    [scrollToTopIndex, onOpenOriginalPage],
  );

  const onMeasure = useCallback(
    (itemId: string, height: number) => {
      const rounded = Math.max(24, Math.round(height));
      setHeightStore((prev) => {
        const base = prev.key === layoutKey ? prev.map : new Map<string, number>();
        const existing = base.get(itemId);
        if (existing !== undefined && Math.abs(existing - rounded) <= 1) return prev;
        const next = new Map(base);
        next.set(itemId, rounded);
        return { key: layoutKey, map: next };
      });
    },
    [layoutKey],
  );

  useImperativeHandle(
    ref,
    () => ({
      jumpToNode: (nodeId, options) => {
        const owner = indexRef.current.topNodeById.get(nodeId);
        if (!owner) return false;
        if (options?.expandSource && (flowModeRef.current === "mono" || flowModeRef.current === "source")) {
          setAutoExpandedNode(nodeId);
        }
        return scrollToTopIndex(owner.index, nodeId, {
          smooth: options?.smooth ?? true,
          flash: options?.flash ?? true,
        });
      },
      jumpToPage: (page, smooth = true) => {
        const samePage = indexRef.current.nodesByPage.get(page);
        const first = samePage?.[0];
        if (!first) return false;
        return scrollToTopIndex(first.index, first.node.id, { smooth, flash: false, inset: 24 });
      },
      jumpToSegment: (segmentId, options) => {
        const resolved = resolveFlowTarget(indexRef.current, { segmentId, page: 0, y: 0 });
        if (!resolved) return false;
        if (options?.expandSource && (flowModeRef.current === "mono" || flowModeRef.current === "source")) {
          setAutoExpandedNode(resolved.targetNodeId);
        }
        return scrollToTopIndex(resolved.topIndex, resolved.targetNodeId, {
          smooth: true,
          flash: options?.flash ?? true,
        });
      },
      jumpToOutline: (item, outlineIdx) => {
        const targetNodeId = flowRef.current.outline_targets[outlineIdx] ?? null;
        let owner = targetNodeId ? indexRef.current.topNodeById.get(targetNodeId) : undefined;
        let resolvedNodeId = targetNodeId ?? "";
        if (!owner && item.segment_id) {
          const segNode = indexRef.current.nodeBySegment.get(item.segment_id);
          if (segNode) {
            owner = indexRef.current.topNodeById.get(segNode.id);
            resolvedNodeId = segNode.id;
          }
        }
        if (!owner) {
          const fallback = resolveFlowTarget(indexRef.current, { page: item.page, y: item.top });
          if (fallback) {
            owner = indexRef.current.topItems[fallback.topIndex];
            resolvedNodeId = fallback.targetNodeId;
          }
        }
        if (!owner) return { pickedScrollTop: null };
        const metric = layoutRef.current.items[owner.index];
        const targetScroll = metric ? Math.max(0, metric.top - 48) : null;
        scrollToTopIndex(owner.index, resolvedNodeId || owner.node.id, { smooth: true, flash: true });
        return { pickedScrollTop: targetScroll };
      },
      jumpToSearchHit: (hit) => {
        const targetNodeId = hit.nodeId ?? (hit.segmentId ? `s-${hit.segmentId}` : undefined);
        const resolved = resolveFlowTarget(indexRef.current, {
          nodeId: targetNodeId,
          segmentId: hit.segmentId || undefined,
          blockId: hit.blockId,
          page: hit.page,
          y: 0,
        });
        if (!resolved) return;
        const onlyHiddenSide =
          (flowModeRef.current === "mono" && hit.matchedIn === "source") ||
          (flowModeRef.current === "source" && hit.matchedIn === "target");
        setAutoExpandedNode(onlyHiddenSide ? resolved.targetNodeId : null);
        scrollToTopIndex(resolved.topIndex, resolved.targetNodeId, { smooth: true, flash: true });
      },
      captureAnchor: () => {
        const curLayout = layoutRef.current;
        const idx = flowNodeIndexAt(curLayout, scrollTopRef.current, FLOW_ANCHOR_OFFSET_PX);
        const item = idx >= 0 ? indexRef.current.topItems[idx] : indexRef.current.topItems[0];
        if (!item) return { page: doc.pages[0]?.index ?? 0, y: 0 };
        const metric = curLayout.items[item.index];
        const ratio =
          metric && metric.height > 0
            ? Math.min(1, Math.max(0, (scrollTopRef.current + FLOW_ANCHOR_OFFSET_PX - metric.top) / metric.height))
            : 0;
        const node = item.node;
        return {
          nodeId: node.id,
          segmentId: node.kind === "segment" ? node.segment_id : undefined,
          blockId: flowNodePrimaryBlockId(node, indexRef.current),
          page: node.page,
          y: flowNodeY0(node, indexRef.current),
          ratioInNode: ratio,
        };
      },
      prepareFontStepChange: () => {
        pendingFontAnchorRef.current =
          viewportAnchorRef.current ??
          captureFlowViewportAnchor(layoutRef.current, scrollTopRef.current, FLOW_ANCHOR_OFFSET_PX);
      },
      getScroller: () => scrollerRef.current,
    }),
    [doc.pages, scrollToTopIndex],
  );

  const onScroll = () => {
    if (frameRef.current) return;
    frameRef.current = requestAnimationFrame(() => {
      frameRef.current = 0;
      const el = scrollerRef.current;
      if (!el) return;
      const nextTop = el.scrollTop;
      scrollTopRef.current = nextTop;
      setScrollTop(nextTop);
      const anchor = captureFlowViewportAnchor(layoutRef.current, nextTop, FLOW_ANCHOR_OFFSET_PX);
      if (anchor) viewportAnchorRef.current = anchor;
      const idx = flowNodeIndexAt(layoutRef.current, nextTop, FLOW_OUTLINE_ANCHOR_PX);
      const item = idx >= 0 ? indexRef.current.topItems[idx] : undefined;
      if (item) onCurrentPageChange(item.node.page);
      onScrollOutlineChange(
        activeFlowOutlineIndex(
          flowRef.current.outline_targets,
          indexRef.current.topNodeById,
          layoutRef.current,
          nextTop,
          FLOW_OUTLINE_ANCHOR_PX,
        ),
      );
      onUserScroll?.(nextTop);
    });
  };

  // 构建搜索高亮与术语高亮按节点索引表
  const { searchNodeIds, currentSearchNodeId, sourceHighlightByNode, targetHighlightByNode } = useMemo(() => {
    const hitIds = new Set<string>();
    const srcHl = new Map<string, string>();
    const tgtHl = new Map<string, string>();
    const trimmedQuery = searchOpen ? searchQuery.trim() : "";

    for (const hit of searchHits) {
      const nid = hit.nodeId ?? (hit.segmentId ? `s-${hit.segmentId}` : "");
      if (!nid) continue;
      hitIds.add(nid);
      if (trimmedQuery) {
        if (hit.matchedIn === "source" || hit.matchedIn === "both") srcHl.set(nid, trimmedQuery);
        if (hit.matchedIn === "target" || hit.matchedIn === "both") tgtHl.set(nid, trimmedQuery);
      }
    }

    if (spot?.term) {
      const segNode = index.nodeBySegment.get(spot.id);
      if (segNode) {
        if (spot.term.source.trim()) srcHl.set(segNode.id, spot.term.source.trim());
        if (spot.term.target.trim()) tgtHl.set(segNode.id, spot.term.target.trim());
      }
    }

    const curId = currentSearchHit
      ? (currentSearchHit.nodeId ?? (currentSearchHit.segmentId ? `s-${currentSearchHit.segmentId}` : null))
      : null;

    return {
      searchNodeIds: hitIds,
      currentSearchNodeId: curId,
      sourceHighlightByNode: srcHl,
      targetHighlightByNode: tgtHl,
    };
  }, [searchHits, currentSearchHit, searchQuery, searchOpen, spot, index]);

  const [visibleStart, visibleEnd] = useMemo(
    () => visibleFlowRange(layout, scrollTop, viewportHeight, FLOW_OVERSCAN_PX),
    [layout, scrollTop, viewportHeight],
  );

  // 合并活跃窗口与刚跳转的 pinnedIndex，以连续区间渲染保证流式零重叠
  const [renderStart, renderEnd] = useMemo(() => {
    if (layout.items.length === 0 || visibleEnd < visibleStart) return [0, -1];
    let s = visibleStart;
    let e = visibleEnd;
    if (pinnedIndex !== null && pinnedIndex >= 0 && pinnedIndex < layout.items.length) {
      if (pinnedIndex < s && s - pinnedIndex <= 12) s = pinnedIndex;
      else if (pinnedIndex > e && pinnedIndex - e <= 12) e = pinnedIndex;
    }
    return [s, e];
  }, [layout.items.length, visibleStart, visibleEnd, pinnedIndex]);

  const topSpacerHeight = useMemo(() => {
    if (renderStart <= 0 || layout.items.length === 0) return 0;
    return layout.items[renderStart]?.top ?? 0;
  }, [renderStart, layout.items]);

  const bottomSpacerHeight = useMemo(() => {
    if (renderEnd < 0 || renderEnd >= layout.items.length - 1) return 0;
    const lastRendered = layout.items[renderEnd];
    if (!lastRendered) return 0;
    return Math.max(0, layout.totalHeight - lastRendered.bottom);
  }, [renderEnd, layout.items, layout.totalHeight]);

  const mountedItems = useMemo(() => {
    if (renderEnd < renderStart) return [];
    return index.topItems.slice(renderStart, renderEnd + 1);
  }, [index.topItems, renderStart, renderEnd]);

  const closeLightbox = useCallback(() => setLightbox(null), []);

  const callbacks = useMemo<FlowCardCallbacks>(
    () => ({
      onSelectSegment,
      onEditSegment,
      onToggleSource,
      onActivateLink,
      onOpenOriginalPage,
      onOpenLightbox: setLightbox,
    }),
    [onSelectSegment, onEditSegment, onToggleSource, onActivateLink, onOpenOriginalPage],
  );

  const cardContext = useMemo<FlowCardContext>(
    () => ({
      jobId,
      contentVersion,
      flowMode,
      flowOrder,
      flowCardStyle,
      editingOpen,
      index,
      selectedSegment,
      flashNodeId,
      marked,
      searchNodeIds,
      currentSearchNodeId,
      expandedSources,
      autoExpandedNode: effectiveAutoExpandedNode,
      sourceHighlightByNode,
      targetHighlightByNode,
    }),
    [
      jobId,
      contentVersion,
      flowMode,
      flowOrder,
      flowCardStyle,
      editingOpen,
      index,
      selectedSegment,
      flashNodeId,
      marked,
      searchNodeIds,
      currentSearchNodeId,
      expandedSources,
      effectiveAutoExpandedNode,
      sourceHighlightByNode,
      targetHighlightByNode,
    ],
  );

  const sheetStyle: CSSProperties & { "--flow-font-size"?: string } = {
    "--flow-font-size": `${fontSizePx}px`,
  };

  return (
    <div className="flow-shell">
      <FlowSubbar
        outline={outline}
        activeOutlineIndex={activeOutlineIndex}
        showOutline={showOutline}
        isNarrowViewport={isNarrowViewport}
        onGoOutline={onGoOutline}
        flowMode={flowMode}
        flowOrder={flowOrder}
        flowCardStyle={flowCardStyle}
        flowFontStep={flowFontStep}
        onFlowModeChange={onFlowModeChange}
        onFlowOrderChange={onFlowOrderChange}
        onFlowCardStyleChange={onFlowCardStyleChange}
        onFlowFontStepChange={onFlowFontStepChange}
        currentPageOrder={currentPageOrder}
        totalPages={totalPages}
      />

      <div
        className="flow-scroller"
        ref={scrollerRef}
        tabIndex={-1}
        onScroll={onScroll}
        onCopy={(e) => {
          interceptMathSelectionCopy(e);
        }}
        onClick={(e) => {
          if (e.target === e.currentTarget) onClearSelection?.();
        }}
      >
        <article
          className={`flow-sheet flow-doc flow-mode-${flowMode} flow-order-${flowOrder} flow-card-${flowCardStyle}`}
          style={sheetStyle}
          aria-label="逐段阅读视图"
          onClick={(e) => {
            if (e.target === e.currentTarget) onClearSelection?.();
          }}
        >
          {topSpacerHeight > 0 && <div className="flow-spacer" style={{ height: topSpacerHeight }} aria-hidden="true" />}
          <div className="flow-stream">
            {mountedItems.map((item) =>
              item.refNodes ? (
                <FlowRefGroup
                  key={item.id}
                  groupId={item.id}
                  nodes={item.refNodes}
                  inFrontMatter={item.inFrontMatter}
                  expanded={expandedRefGroups.has(item.id)}
                  filterQuery={refFilters.get(item.id) ?? ""}
                  onToggle={onToggleRefGroup}
                  onFilterChange={onRefFilterChange}
                  ctx={cardContext}
                  callbacks={callbacks}
                  onMeasure={onMeasure}
                />
              ) : (
                <FlowNodeCard
                  key={item.id}
                  node={item.node}
                  inFrontMatter={item.inFrontMatter}
                  ctx={cardContext}
                  callbacks={callbacks}
                  onMeasure={onMeasure}
                />
              ),
            )}
          </div>
          {bottomSpacerHeight > 0 && (
            <div className="flow-spacer" style={{ height: bottomSpacerHeight }} aria-hidden="true" />
          )}
        </article>
      </div>

      <FlowLightbox payload={lightbox} onClose={closeLightbox} onOpenOriginalPage={onOpenOriginalPage} />
    </div>
  );
}
