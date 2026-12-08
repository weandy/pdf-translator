/**
 * 阅读器外壳（docs/03-mvp-design.md §4.2，docs/08，docs/16）：
 * - 统一管理四视图切换（对照 / 译文 / 原文 / 逐段）、目录侧栏、全文搜索与页码跳转；
 * - 切到「逐段 (flow)」时整棵卸载 PdfPagesView（零活体 <canvas>，释放 pdf.js 显存）；
 * - 切回保版式时经 flowAnchor.ts 保持双向段落/块/页锚点无缝落位。
 */
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from "react";

import "./fonts.css";

import type { BlockData, DocumentData, OutlineData } from "@/shared/api/client";
import { useToast } from "@/shared/feedback/Toast";
import { readJSON, writeJSON } from "@/shared/storage/local";
import { shortLabel } from "@/shared/text/typeset";
import { consumeLegacySansNotice } from "@/shared/theme/theme";

import {
  buildFlowIndex,
  resolvePdfTargetFromAnchor,
  type ReadingAnchor,
} from "./flowAnchor";
import { FlowView, type FlowViewHandle } from "./FlowView";
import { OutlinePanel } from "./OutlinePanel";
import { PdfPagesView, type PdfPagesViewHandle, type PdfViewMode } from "./PdfPagesView";
import {
  clampFlowFontStep,
  flowFontSizePx,
  readFullReaderPrefs,
  resolveViewMode,
  viewportSlot,
  writeFullReaderPrefs,
  type FlowCardStyle,
  type FlowMode,
  type FlowOrder,
  type ViewMode,
} from "./prefs";
import { buildSearchIndex, querySearchIndex, type SearchHit } from "./search";
import { useReaderShortcuts } from "./shortcuts";
import { MAX_MANUAL_ZOOM, MIN_MANUAL_ZOOM, NARROW, type ZoomSpec } from "./zoom";
import { ZoomMenu } from "./ZoomMenu";

export type { FlowCardStyle, FlowMode, FlowOrder, ViewMode } from "./prefs";

export interface LocatePage {
  page: number;
  seq: number;
  highlight?: boolean;
}

export interface ReaderViewState {
  mode: ViewMode;
  flowMode: FlowMode;
  flowOrder: FlowOrder;
  flowCardStyle: FlowCardStyle;
  flowFontStep: number;
  flowAvailable: boolean;
}

interface Props {
  doc: DocumentData;
  jobId: string;
  locatePage?: LocatePage | null;
  selectedSegment: string | null;
  onSelectSegment?: (id: string) => void;
  /** 右侧段落编辑抽屉是否正处于打开状态（打开时不再显示段首浮动「校对译文」胶囊） */
  editingOpen?: boolean;
  /** 双击段落或点击浮动「校对译文」胶囊时触发，正式打开编辑抽屉 */
  onEditSegment?: (id: string) => void;
  /** 点击页面空白处清除轻聚焦态 */
  onClearSelection?: () => void;
  backgroundUrl?: string;
  /** 工具栏左侧（标题等）与右侧（下载等），由页面组合 */
  heading?: ReactNode;
  actions?: ReactNode;
  /** 对照模式下译文在左边还是右边 */
  side?: "left" | "right";
  /** 每次变化时，若选中的段落不在视野里就滚过去（从修改记录打开段落时用） */
  revealKey?: number;
  /** 定位到术语所在词；n 变化时即使是同一段也再跳一次。 */
  spot?: { id: string; n: number; term?: { source: string; target: string } } | null;
  /** 淡淡标出的段落（术语面板里当前术语出现的段落） */
  marked?: ReadonlySet<string>;
  /** 右侧编辑/术语/记录抽屉是否打开，中等屏宽时自动避让左侧目录 */
  rightPanelOpen?: boolean;
  /** 向页面编排层同步当前视图模式与逐段阅读状态 */
  onViewStateChange?: (state: ReaderViewState) => void;
}

const POSITIONS = "pdftr.pos.v1"; // 每篇文档上次读到的页（浏览器本地）
const SEARCH_DEBOUNCE_MS = 150;

function savedPage(jobId: string): number {
  return readJSON<Record<string, number>>(POSITIONS, {})[jobId] ?? 0;
}

function savePage(jobId: string, page: number): void {
  const all = readJSON<Record<string, number>>(POSITIONS, {});
  all[jobId] = page;
  const keys = Object.keys(all);
  if (keys.length > 100) for (const k of keys.slice(0, keys.length - 100)) delete all[k];
  writeJSON(POSITIONS, all);
}

function isImeComposing(e: React.KeyboardEvent): boolean {
  return e.nativeEvent.isComposing || e.keyCode === 229;
}

export function ReaderView({
  doc,
  jobId,
  locatePage,
  selectedSegment,
  onSelectSegment,
  editingOpen = false,
  onEditSegment,
  onClearSelection,
  backgroundUrl,
  heading,
  actions,
  side = "right",
  revealKey = 0,
  spot = null,
  marked,
  rightPanelOpen = false,
  onViewStateChange,
}: Props) {
  const toast = useToast();
  const firstPageIndex = doc.pages[0]?.index ?? 0;
  const flow = doc.flow ?? null;
  const flowAvailable = Boolean(flow && (flow.front_matter.length > 0 || flow.nodes.length > 0));

  const [initialPage] = useState(() => {
    const target = (locatePage?.page ?? 0) - 1;
    if (doc.pages.some((candidate) => candidate.index === target)) return target;
    const page = savedPage(jobId);
    return doc.pages.some((candidate) => candidate.index === page) ? page : firstPageIndex;
  });

  const [slot, setSlot] = useState(() => viewportSlot(window.innerWidth));
  const [prefs, setPrefs] = useState(readFullReaderPrefs);
  const mode = resolveViewMode(prefs, slot, flowAvailable);
  const zoom = prefs.zoom;
  const flowMode = prefs.flowMode;
  const flowOrder = prefs.flowOrder;
  const flowCardStyle = prefs.flowCardStyle;
  const flowFontStep = prefs.flowFontStep;

  // 记住最近一次保版式视图，供「查看原页」切回时使用
  const lastPdfModeRef = useRef<PdfViewMode>(slot === "wide" ? "both" : "translated");
  useEffect(() => {
    if (mode !== "flow") lastPdfModeRef.current = mode;
  }, [mode]);

  // 老用户从旧版黑体设置平滑迁移至全端学术宋体的一次性轻提示
  useEffect(() => {
    if (consumeLegacySansNotice()) {
      toast.info("阅读字体已统一为学术宋体，与导出 PDF 保持一致");
    }
  }, [toast]);

  const pdfRef = useRef<PdfPagesViewHandle>(null);
  const flowRef = useRef<FlowViewHandle>(null);

  useEffect(() => {
    onViewStateChange?.({ mode, flowMode, flowOrder, flowCardStyle, flowFontStep, flowAvailable });
  }, [mode, flowMode, flowOrder, flowCardStyle, flowFontStep, flowAvailable, onViewStateChange]);

  useEffect(() => {
    const resize = () => setSlot(viewportSlot(window.innerWidth));
    window.addEventListener("resize", resize);
    return () => window.removeEventListener("resize", resize);
  }, []);

  const [zoomOpen, setZoomOpen] = useState(false);
  const [hud, setHud] = useState<string | null>(null);
  const hudTimer = useRef<ReturnType<typeof setTimeout>>(undefined);
  const zoomTrigger = useRef<HTMLButtonElement>(null);
  const closeZoom = useCallback(() => setZoomOpen(false), []);
  const showHud = useCallback((label: string) => {
    setHud(label);
    clearTimeout(hudTimer.current);
    hudTimer.current = setTimeout(() => setHud(null), 900);
  }, []);

  const [scaleInfo, setScaleInfo] = useState({ scale: 1, fitWidthScale: 1 });
  const handleScaleChange = useCallback((scale: number, fitWidthScale: number) => {
    setScaleInfo((prev) =>
      prev.scale === scale && prev.fitWidthScale === fitWidthScale ? prev : { scale, fitWidthScale },
    );
  }, []);

  const [flash, setFlash] = useState<string | null>(null);
  const flashTimer = useRef<ReturnType<typeof setTimeout>>(undefined);
  const located = useRef<string | null>(null);
  const [showOutline, setShowOutline] = useState(() => window.innerWidth >= 1280 && doc.outline.length > 0);
  const [scrollOutline, setScrollOutline] = useState(-1);
  const [picked, setPicked] = useState<number | null>(null);
  const [prevOutline, setPrevOutline] = useState(doc.outline);
  if (doc.outline !== prevOutline) {
    setPrevOutline(doc.outline);
    setPicked(null);
  }
  const pickedScrollRef = useRef<number | null>(null);
  const pickedLockUntilRef = useRef(0);
  const [prevRightPanelOpen, setPrevRightPanelOpen] = useState(rightPanelOpen);
  if (rightPanelOpen !== prevRightPanelOpen) {
    setPrevRightPanelOpen(rightPanelOpen);
    if (rightPanelOpen && window.innerWidth < 1440) setShowOutline(false);
  }

  const [searchOpen, setSearchOpen] = useState(false);
  const [searchQuery, setSearchQuery] = useState("");
  const [debouncedQuery, setDebouncedQuery] = useState("");
  const [searchIndex, setSearchIndex] = useState(0);
  const [current, setCurrent] = useState(initialPage);
  const [pageDraft, setPageDraft] = useState<string | null>(null);

  // 跨视图双向阅读锚点（切视图时读写，确保保版式 <-> 逐段无缝衔接）
  const [viewAnchor, setViewAnchor] = useState<ReadingAnchor>(() => ({ page: initialPage, y: 0 }));
  const activeScrollerRef = useRef<HTMLDivElement | null>(null);
  const setActiveScroller = useCallback((el: HTMLDivElement | null) => {
    activeScrollerRef.current = el;
  }, []);
  const searchInput = useRef<HTMLInputElement>(null);
  const pendingSavePageRef = useRef<number | null>(null);
  const saveTimer = useRef<ReturnType<typeof setTimeout>>(undefined);
  const searchTimer = useRef<ReturnType<typeof setTimeout>>(undefined);

  const flowIndex = useMemo(() => buildFlowIndex(doc), [doc]);
  const blockById = flowIndex.blockById;
  const pageOrderByIndex = useMemo(() => {
    const map = new Map<number, number>();
    doc.pages.forEach((p, order) => map.set(p.index, order));
    return map;
  }, [doc.pages]);

  const scheduleSavePage = useCallback(
    (page: number) => {
      pendingSavePageRef.current = page;
      clearTimeout(saveTimer.current);
      saveTimer.current = setTimeout(() => {
        savePage(jobId, page);
        pendingSavePageRef.current = null;
      }, 500);
    },
    [jobId],
  );

  const handleCurrentPageChange = useCallback(
    (page: number) => {
      setCurrent(page);
      scheduleSavePage(page);
    },
    [scheduleSavePage],
  );

  const handleUserScroll = useCallback((scrollTop: number) => {
    if (picked !== null && Date.now() > pickedLockUntilRef.current) {
      if (pickedScrollRef.current === null || Math.abs(scrollTop - pickedScrollRef.current) > 24) {
        pickedScrollRef.current = null;
        setPicked(null);
      }
    }
  }, [picked]);

  useEffect(() => {
    const flushPage = () => {
      if (pendingSavePageRef.current !== null) {
        savePage(jobId, pendingSavePageRef.current);
        pendingSavePageRef.current = null;
      }
    };
    window.addEventListener("pagehide", flushPage);
    return () => {
      window.removeEventListener("pagehide", flushPage);
      flushPage();
      clearTimeout(flashTimer.current);
      clearTimeout(saveTimer.current);
      clearTimeout(searchTimer.current);
      clearTimeout(hudTimer.current);
    };
  }, [jobId]);

  const searchIndexData = useMemo(() => buildSearchIndex(doc), [doc]);
  const searchResults = useMemo(
    () => querySearchIndex(searchIndexData, debouncedQuery),
    [searchIndexData, debouncedQuery],
  );
  const activeSearchIndex = Math.min(searchIndex, Math.max(0, searchResults.length - 1));
  const currentSearchHit = searchResults[activeSearchIndex] ?? null;
  const currentSearchId = currentSearchHit?.segmentId || null;
  const searchSegmentIds = useMemo(() => {
    const set = new Set<string>();
    for (const hit of searchResults) {
      if (hit.segmentId) set.add(hit.segmentId);
    }
    return set;
  }, [searchResults]);

  const searchShortcuts = useReaderShortcuts({
    searchOpen,
    input: searchInput,
    pages: activeScrollerRef,
    openSearch: (selection) => {
      setSearchOpen(true);
      if (!selection) return;
      clearTimeout(searchTimer.current);
      setSearchQuery(selection);
      setDebouncedQuery(selection);
      setSearchIndex(0);
    },
    closeSearch: () => setSearchOpen(false),
  });

  // 术语定位时同步保版式的高亮 flash 状态
  useEffect(() => {
    if (!spot) return;
    const seg = doc.segments.find((s) => s.id === spot.id);
    if (!seg) return;
    const hasTerm = Boolean(
      spot.term &&
        ((spot.term.source && seg.source.toLowerCase().includes(spot.term.source.toLowerCase())) ||
          (spot.term.target && seg.target?.toLowerCase().includes(spot.term.target.toLowerCase()))),
    );
    const raf = requestAnimationFrame(() => {
      clearTimeout(flashTimer.current);
      setFlash(hasTerm ? null : spot.id);
      flashTimer.current = setTimeout(() => setFlash(null), 2400);
    });
    return () => cancelAnimationFrame(raf);
  }, [spot, doc.segments]);

  // 响应外部 locatePage（如导出溢出页定位或 URL ?page=N）
  const locateIndex = (locatePage?.page ?? 0) - 1;
  const locateSequence = locatePage?.seq;
  const highlightLocation = locatePage?.highlight;
  useLayoutEffect(() => {
    if (locateSequence === undefined) {
      located.current = null;
      return;
    }
    const key = `${locateIndex}:${locateSequence}`;
    if (located.current === key || !pageOrderByIndex.has(locateIndex)) return;
    located.current = key;
    if (mode === "flow") {
      flowRef.current?.jumpToPage(locateIndex, false);
    } else {
      pdfRef.current?.goTo(locateIndex, 0, false, 0);
      pdfRef.current?.highlightPage(highlightLocation ? locateIndex : null);
    }
    scheduleSavePage(locateIndex);
  }, [locateIndex, locateSequence, highlightLocation, pageOrderByIndex, mode, scheduleSavePage]);

  const jumpToPage = useCallback(
    (page: number) => {
      if (mode === "flow") {
        flowRef.current?.jumpToPage(page, true);
      } else {
        pdfRef.current?.goTo(page);
      }
      scheduleSavePage(page);
    },
    [mode, scheduleSavePage],
  );

  const openOriginalPageFromFlow = useCallback(
    (page: number, y = 0) => {
      const targetMode: PdfViewMode = lastPdfModeRef.current;
      setViewAnchor({ page, y });
      setPrefs(writeFullReaderPrefs({ modeBySlot: { [slot]: targetMode } }));
      setCurrent(page);
      scheduleSavePage(page);
    },
    [slot, scheduleSavePage],
  );

  const changeMode = (nextMode: ViewMode) => {
    if (nextMode === "flow" && !flowAvailable) return;
    if (nextMode === mode) return;
    if (mode !== "flow" && nextMode === "flow") {
      // 保版式 -> 逐段：采集精确语义锚点
      const anchor = pdfRef.current?.captureAnchor();
      if (anchor) setViewAnchor(anchor);
    } else if (mode === "flow" && nextMode !== "flow") {
      // 逐段 -> 保版式：解析锚点回精确 PDF 坐标
      const anchor = flowRef.current?.captureAnchor();
      if (anchor) {
        const pdfTarget = resolvePdfTargetFromAnchor(doc, flowIndex, anchor);
        setViewAnchor({
          ...anchor,
          page: pdfTarget.page,
          y: pdfTarget.y,
        });
      }
    } else if (mode !== "flow" && nextMode !== "flow") {
      pdfRef.current?.prepareRelayout();
    }
    setPrefs(writeFullReaderPrefs({ modeBySlot: { [slot]: nextMode } }));
  };

  const changeZoom = useCallback((nextZoom: ZoomSpec) => {
    pdfRef.current?.prepareRelayout();
    setPrefs(writeFullReaderPrefs({ zoom: nextZoom }));
  }, []);

  const changeFlowMode = useCallback((nextFlowMode: FlowMode) => {
    flowRef.current?.prepareFontStepChange();
    setPrefs(writeFullReaderPrefs({ flowMode: nextFlowMode }));
  }, []);

  const changeFlowOrder = useCallback((nextFlowOrder: FlowOrder) => {
    flowRef.current?.prepareFontStepChange();
    setPrefs(writeFullReaderPrefs({ flowOrder: nextFlowOrder }));
  }, []);

  const changeFlowCardStyle = useCallback((nextCardStyle: FlowCardStyle) => {
    flowRef.current?.prepareFontStepChange();
    setPrefs(writeFullReaderPrefs({ flowCardStyle: nextCardStyle }));
  }, []);

  const changeFlowFontStep = useCallback(
    (nextStep: number) => {
      const clamped = clampFlowFontStep(nextStep);
      flowRef.current?.prepareFontStepChange();
      setPrefs(writeFullReaderPrefs({ flowFontStep: clamped }));
      showHud(`${flowFontSizePx(clamped)}px`);
    },
    [showHud],
  );

  const jumpSearchHit = useCallback(
    (hit: SearchHit, index: number) => {
      setSearchIndex(index);
      if (mode === "flow") {
        flowRef.current?.jumpToSearchHit(hit, debouncedQuery || searchQuery);
        scheduleSavePage(hit.page);
        return;
      }
      let block: BlockData | undefined;
      if (hit.segmentId) {
        const segment = doc.segments.find((s) => s.id === hit.segmentId);
        block = blockById.get(segment?.block_ids[0] ?? "");
      } else if (hit.blockId) {
        block = blockById.get(hit.blockId);
      }
      if (!block) return;
      pdfRef.current?.jump(block.page, block.bbox.y0, block.bbox);
      scheduleSavePage(block.page);
      if (hit.segmentId) {
        setFlash(hit.segmentId);
        clearTimeout(flashTimer.current);
        flashTimer.current = setTimeout(() => setFlash(null), 2400);
      }
    },
    [mode, debouncedQuery, searchQuery, doc.segments, blockById, scheduleSavePage],
  );

  const onSearchChange = (value: string) => {
    setSearchQuery(value);
    setSearchIndex(0);
    clearTimeout(searchTimer.current);
    if (!value.trim()) {
      setDebouncedQuery("");
      return;
    }
    searchTimer.current = setTimeout(() => setDebouncedQuery(value), SEARCH_DEBOUNCE_MS);
  };

  const moveSearch = (delta: number, overrideHits?: SearchHit[]) => {
    const list = overrideHits ?? searchResults;
    if (!list.length) return;
    const base = overrideHits ? (delta > 0 ? -1 : 0) : activeSearchIndex;
    const next = (base + delta + list.length) % list.length;
    const hit = list[next];
    if (hit) jumpSearchHit(hit, next);
  };

  const goOutline = (item: OutlineData) => {
    const idx = doc.outline.indexOf(item);
    pickedLockUntilRef.current = Date.now() + 950;
    setPicked(idx);
    if (mode === "flow") {
      const res = flowRef.current?.jumpToOutline(item, idx);
      pickedScrollRef.current = res?.pickedScrollTop ?? null;
    } else {
      const res = pdfRef.current?.goOutline(item);
      pickedScrollRef.current = res?.pickedScrollTop ?? null;
      clearTimeout(flashTimer.current);
      setFlash(item.segment_id ?? null);
      flashTimer.current = setTimeout(() => setFlash(null), 2400);
    }
    scheduleSavePage(item.page);
    if (window.innerWidth < NARROW) setShowOutline(false);
  };

  const currentOrder = pageOrderByIndex.get(current) ?? 0;
  const missingPages = doc.pages.filter((page) => page.missing_layout).map((page) => page.index + 1);

  return (
    <div className={`reader${mode === "flow" ? " reader-flow" : ""}`}>
      <div className="toolbar">
        {heading}
        <div className="toolbar-tools">
          <div className="segmented view-segmented" role="group" aria-label="显示方式">
            {(
              [
                ["both", "对照"],
                ["translated", "译文"],
                ["original", "原文"],
                ["flow", "逐段"],
              ] as const
            ).map(([m, label]) => {
              const disabled = m === "flow" && !flowAvailable;
              return (
                <button
                  key={m}
                  type="button"
                  className={mode === m ? "on" : ""}
                  aria-pressed={mode === m}
                  disabled={disabled}
                  title={disabled ? "当前文档暂不支持逐段视图" : undefined}
                  onClick={() => changeMode(m)}
                >
                  {label}
                </button>
              );
            })}
          </div>
          {mode !== "flow" && (
            <>
              <div className="zoom" role="group" aria-label="缩放">
                <button
                  type="button"
                  className="quiet"
                  onClick={() =>
                    changeZoom({
                      kind: "fixed",
                      value: Math.max(Math.min(MIN_MANUAL_ZOOM, scaleInfo.fitWidthScale), scaleInfo.scale - 0.15),
                    })
                  }
                  aria-label="缩小"
                  title="缩小（Ctrl + 滚轮 / Ctrl + -）"
                >
                  <svg className="ui-icon" viewBox="0 0 24 24" aria-hidden="true">
                    <line x1="5" y1="12" x2="19" y2="12" />
                  </svg>
                </button>
                <ZoomMenu
                  zoom={zoom}
                  scale={scaleInfo.scale}
                  open={zoomOpen}
                  trigger={zoomTrigger}
                  onOpen={() => setZoomOpen(true)}
                  onClose={closeZoom}
                  onChange={changeZoom}
                />
                <button
                  type="button"
                  className="quiet"
                  onClick={() =>
                    changeZoom({ kind: "fixed", value: Math.min(MAX_MANUAL_ZOOM, scaleInfo.scale + 0.15) })
                  }
                  aria-label="放大"
                  title="放大（Ctrl + 滚轮 / Ctrl + +）"
                >
                  <svg className="ui-icon" viewBox="0 0 24 24" aria-hidden="true">
                    <line x1="12" y1="5" x2="12" y2="19" />
                    <line x1="5" y1="12" x2="19" y2="12" />
                  </svg>
                </button>
              </div>
              <label className="page-jump">
                <input
                  className="num"
                  inputMode="numeric"
                  aria-label="跳到第几页"
                  value={pageDraft ?? String(currentOrder + 1)}
                  onFocus={(e) => e.currentTarget.select()}
                  onChange={(e) => setPageDraft(e.target.value.replace(/\D/g, ""))}
                  onBlur={() => setPageDraft(null)}
                  onKeyDown={(e) => {
                    if (isImeComposing(e) || e.key !== "Enter") return;
                    const n = Number(pageDraft);
                    const targetPage = n >= 1 && n <= doc.pages.length ? doc.pages[n - 1] : undefined;
                    if (targetPage) jumpToPage(targetPage.index);
                    setPageDraft(null);
                    e.currentTarget.blur();
                  }}
                />
                <span>/ {doc.pages.length}</span>
              </label>
            </>
          )}
          <span className="toolbar-sep" aria-hidden="true" />
          {doc.outline.length > 0 && (
            <button
              type="button"
              className={showOutline ? "quiet toolbar-btn on" : "quiet toolbar-btn"}
              aria-label="目录"
              aria-pressed={showOutline}
              onClick={() => setShowOutline((v) => !v)}
            >
              <svg className="ui-icon" viewBox="0 0 24 24" aria-hidden="true">
                <line x1="4" y1="6" x2="20" y2="6" />
                <line x1="4" y1="12" x2="14" y2="12" />
                <line x1="4" y1="18" x2="18" y2="18" />
              </svg>
              <span className="toolbar-btn-label">目录</span>
            </button>
          )}
          <button
            type="button"
            className={searchOpen ? "quiet toolbar-btn on" : "quiet toolbar-btn"}
            aria-label="搜索"
            aria-pressed={searchOpen}
            onClick={(e) => (searchOpen ? searchShortcuts.hide() : searchShortcuts.show(e.currentTarget))}
            title="搜索已索引段落的原文和译文"
          >
            <svg className="ui-icon" viewBox="0 0 24 24" aria-hidden="true">
              <circle cx="11" cy="11" r="7" />
              <line x1="21" y1="21" x2="16.65" y2="16.65" />
            </svg>
            <span className="toolbar-btn-label">搜索</span>
          </button>
          {actions}
        </div>
      </div>
      {missingPages.length > 0 && (
        <p className="notice" role="status">
          第 {missingPages.join("、")} 页未返回版面解析结果，已保留原文。
        </p>
      )}
      <div className="reader-body">
        {showOutline && (
          <OutlinePanel
            items={doc.outline}
            activeIndex={picked ?? scrollOutline}
            onGo={goOutline}
            onClose={() => setShowOutline(false)}
          />
        )}
        <div className="pages-stage">
          {searchOpen && (
            <div className="reader-search" role="search" aria-label="搜索已索引段落">
              <label className="reader-search-input">
                <svg className="ui-icon" viewBox="0 0 24 24" aria-hidden="true">
                  <circle cx="11" cy="11" r="7" />
                  <line x1="21" y1="21" x2="16.65" y2="16.65" />
                </svg>
                <input
                  ref={searchInput}
                  type="search"
                  value={searchQuery}
                  placeholder="搜索原文或译文（Ctrl+F / ⌘F）…"
                  onChange={(e) => onSearchChange(e.target.value)}
                  onKeyDown={(e) => {
                    if (isImeComposing(e) || e.key !== "Enter") return;
                    e.preventDefault();
                    if (debouncedQuery !== searchQuery) {
                      clearTimeout(searchTimer.current);
                      setDebouncedQuery(searchQuery);
                      const immediate = querySearchIndex(searchIndexData, searchQuery);
                      moveSearch(e.shiftKey ? -1 : 1, immediate);
                    } else {
                      moveSearch(e.shiftKey ? -1 : 1);
                    }
                  }}
                  aria-label="搜索原文或译文"
                />
              </label>
              <span className="reader-search-count num" aria-live="polite">
                {debouncedQuery.trim()
                  ? searchResults.length
                    ? `${activeSearchIndex + 1} / ${searchResults.length}`
                    : "0 条"
                  : searchQuery.trim()
                    ? "…"
                    : ""}
              </span>
              <button
                type="button"
                className="quiet"
                onClick={() => moveSearch(-1)}
                disabled={!searchResults.length}
                aria-label="上一个结果"
              >
                ↑
              </button>
              <button
                type="button"
                className="quiet"
                onClick={() => moveSearch(1)}
                disabled={!searchResults.length}
                aria-label="下一个结果"
              >
                ↓
              </button>
              <button type="button" className="quiet" onClick={searchShortcuts.hide} aria-label="关闭搜索">
                关闭
              </button>
              {(doc.job.options?.pages != null || missingPages.length > 0 || !doc.job.options?.include_references) && (
                <p className="reader-search-scope hint">仅搜索已切分段落（未译页与纯图不含在内）</p>
              )}
              {searchResults.length > 0 && (
                <ol className="reader-search-results">
                  {searchResults.slice(0, 50).map((hit, index) => (
                    <li key={hit.nodeId ?? hit.segmentId}>
                      <button
                        type="button"
                        className={index === activeSearchIndex ? "search-result on" : "search-result"}
                        onClick={() => jumpSearchHit(hit, index)}
                      >
                        <span>第 {(pageOrderByIndex.get(hit.page) ?? hit.page) + 1} 页</span>
                        <strong>{shortLabel(hit.target || hit.source, 90)}</strong>
                      </button>
                    </li>
                  ))}
                </ol>
              )}
            </div>
          )}

          {mode === "flow" && flow ? (
            <FlowView
              ref={flowRef}
              doc={doc}
              flow={flow}
              jobId={jobId}
              flowMode={flowMode}
              flowOrder={flowOrder}
              flowCardStyle={flowCardStyle}
              flowFontStep={flowFontStep}
              onFlowModeChange={changeFlowMode}
              onFlowOrderChange={changeFlowOrder}
              onFlowCardStyleChange={changeFlowCardStyle}
              onFlowFontStepChange={changeFlowFontStep}
              onFontHud={showHud}
              outline={doc.outline}
              activeOutlineIndex={picked ?? scrollOutline}
              showOutline={showOutline}
              isNarrowViewport={slot !== "wide"}
              onGoOutline={goOutline}
              currentPageOrder={currentOrder}
              totalPages={doc.pages.length}
              initialAnchor={viewAnchor}
              selectedSegment={selectedSegment}
              editingOpen={editingOpen}
              onSelectSegment={onSelectSegment}
              onEditSegment={onEditSegment}
              onClearSelection={onClearSelection}
              marked={marked}
              searchHits={searchResults}
              currentSearchHit={currentSearchHit}
              searchQuery={debouncedQuery}
              searchOpen={searchOpen}
              spot={spot}
              revealKey={revealKey}
              onOpenOriginalPage={openOriginalPageFromFlow}
              onCurrentPageChange={handleCurrentPageChange}
              onScrollOutlineChange={setScrollOutline}
              onUserScroll={handleUserScroll}
              onScrollerElement={setActiveScroller}
            />
          ) : (
            <PdfPagesView
              ref={pdfRef}
              doc={doc}
              jobId={jobId}
              mode={mode === "flow" ? "translated" : mode}
              side={side}
              zoom={zoom}
              onZoomChange={changeZoom}
              onZoomHud={showHud}
              backgroundUrl={backgroundUrl}
              initialAnchor={viewAnchor}
              selectedSegment={selectedSegment}
              editingOpen={editingOpen}
              onSelectSegment={onSelectSegment}
              onEditSegment={onEditSegment}
              onClearSelection={onClearSelection}
              flash={flash}
              marked={marked}
              searchSegmentIds={searchSegmentIds}
              currentSearchId={currentSearchId}
              spot={spot}
              revealKey={revealKey}
              onCurrentPageChange={handleCurrentPageChange}
              onScrollOutlineChange={setScrollOutline}
              onUserScroll={handleUserScroll}
              onScaleChange={handleScaleChange}
              onScrollerElement={setActiveScroller}
            />
          )}

          {hud && (
            <div className="zoom-hud num" role="status" aria-live="polite">
              {hud}
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
