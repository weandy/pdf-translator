/**
 * 逐段阅读视图变高虚拟化计算、字号步进锚点保持与目录高亮追踪（纯函数，无 DOM 副作用）。
 */
import type { FlowNodeData } from "@/shared/api/client";

import type { FlowIndex, TopFlowItem } from "./flowAnchor";
import type { FlowMode } from "./prefs";

export const FLOW_NODE_GAP = 14;
export const FLOW_OVERSCAN_PX = 1000;
export const FLOW_ANCHOR_OFFSET_PX = 24;
export const FLOW_OUTLINE_ANCHOR_PX = 80;

export interface FlowMetric {
  id: string;
  index: number;
  page: number;
  top: number;
  height: number;
  bottom: number;
}

export interface FlowLayout {
  items: FlowMetric[];
  byId: Map<string, FlowMetric>;
  totalHeight: number;
}

export interface FlowViewportAnchor {
  nodeId: string;
  /** 锚点在该节点内部的相对纵坐标比例 0..1 */
  ratioInNode: number;
}

function estimateTextHeight(textLen: number, fontSizePx: number, lineWidthPx: number, role: string): number {
  const safeWidth = Math.max(240, lineWidthPx);
  const scale =
    role === "title"
      ? 1.5
      : role === "heading"
        ? 1.25
        : role === "caption" || role === "footnote" || role === "reference"
          ? 0.88
          : 1;
  const charWidth = Math.max(8, fontSizePx * scale * 0.92);
  const charsPerLine = Math.max(12, Math.floor(safeWidth / charWidth));
  const lines = Math.max(1, Math.ceil(Math.max(1, textLen) / charsPerLine));
  const lineHeight = fontSizePx * scale * (role === "title" || role === "heading" ? 1.38 : 1.75);
  return Math.round(lines * lineHeight + (role === "title" ? 20 : role === "heading" ? 26 : 12));
}

function estimateSingleNodeHeight(
  node: FlowNodeData,
  index: FlowIndex,
  fontSizePx: number,
  flowMode: FlowMode,
  contentWidthPx: number,
): number {
  if (node.kind === "page_gap") return 76;

  if (node.kind === "text") {
    return Math.max(36, estimateTextHeight(node.raw_text.length, fontSizePx * 0.9, contentWidthPx, node.role));
  }

  if (node.kind === "segment") {
    const seg = index.segmentById.get(node.segment_id);
    const hasPaired =
      Boolean(seg?.target && seg.target.trim()) &&
      (seg?.status === "done" || seg?.status === "edited") &&
      seg?.target !== seg?.source;
    const sourceLen = seg?.source.length ?? 60;
    if (flowMode === "source") {
      return Math.max(38, estimateTextHeight(sourceLen, fontSizePx, contentWidthPx, node.role));
    }
    const targetLen = seg?.target?.length ?? sourceLen;
    const targetH = estimateTextHeight(targetLen, fontSizePx, contentWidthPx, node.role);
    if (flowMode === "dual" && hasPaired) {
      const sourceH = estimateTextHeight(sourceLen, fontSizePx * 0.88, contentWidthPx - 24, node.role);
      return Math.max(64, sourceH + targetH + 28);
    }
    return Math.max(38, targetH);
  }

  // media 节点：按块宽高比派生图高，加上 before / after 图注高度
  const block = index.blockById.get(node.block_id);
  let bodyHeight = node.media_type === "formula" ? 72 : node.media_type === "code" ? 140 : 260;
  if (block && node.media_type !== "formula" && node.media_type !== "code") {
    const bw = Math.max(1, block.bbox.x1 - block.bbox.x0);
    const bh = Math.max(1, block.bbox.y1 - block.bbox.y0);
    const displayW = Math.min(Math.max(260, contentWidthPx - 24), Math.max(200, bw * 1.35));
    bodyHeight = Math.min(720, Math.max(120, Math.round((displayW * bh) / bw)));
  } else if (node.media_type === "code" && node.raw_text) {
    const lines = node.raw_text.split("\n").length;
    bodyHeight = Math.min(560, Math.max(72, lines * 21 + 32));
  }

  let captionHeight = 0;
  for (const child of [...node.before, ...node.after]) {
    captionHeight += estimateSingleNodeHeight(child, index, fontSizePx, flowMode, contentWidthPx);
  }
  return Math.max(88, bodyHeight + captionHeight + 24);
}

/** 根据节点类型、文本长度、图片宽高比、当前字号、语言模式与文献折叠态估算顶层渲染项高度（px）。 */
export function estimateFlowNodeHeight(
  item: TopFlowItem,
  index: FlowIndex,
  fontSizePx: number,
  flowMode: FlowMode,
  contentWidthPx = 700,
  expandedRefGroups?: ReadonlySet<string>,
): number {
  if (item.refNodes) {
    if (!expandedRefGroups?.has(item.id)) return 52;
    let total = 96;
    for (const refNode of item.refNodes) {
      total += estimateSingleNodeHeight(refNode, index, fontSizePx, flowMode, contentWidthPx);
    }
    return Math.max(96, total);
  }
  return estimateSingleNodeHeight(item.node, index, fontSizePx, flowMode, contentWidthPx);
}

/** 按实测高度表 + 估算高度构建逐段节点的纵向前缀和布局。 */
export function buildFlowLayout(
  items: readonly TopFlowItem[],
  measuredHeights: ReadonlyMap<string, number>,
  estimatedHeights: readonly number[],
  gap = FLOW_NODE_GAP,
): FlowLayout {
  const safeGap = Number.isFinite(gap) && gap >= 0 ? gap : 0;
  const metrics: FlowMetric[] = [];
  const byId = new Map<string, FlowMetric>();
  let cursor = 0;
  for (let i = 0; i < items.length; i += 1) {
    const item = items[i]!;
    if (i > 0) cursor += safeGap;
    const measured = measuredHeights.get(item.id);
    const rawH = measured && measured > 0 ? measured : (estimatedHeights[i] ?? 80);
    const height = Math.max(24, Math.round(rawH));
    const metric: FlowMetric = {
      id: item.id,
      index: i,
      page: item.node.page,
      top: cursor,
      height,
      bottom: cursor + height,
    };
    metrics.push(metric);
    byId.set(item.id, metric);
    cursor = metric.bottom;
  }
  return { items: metrics, byId, totalHeight: cursor };
}

/** 二分查找与视口 + 上下缓冲区相交的顶层节点闭区间 [start, end]；空列表返回 [0, -1]。 */
export function visibleFlowRange(
  layout: FlowLayout,
  scrollTop: number,
  viewportHeight: number,
  overscan = FLOW_OVERSCAN_PX,
): [number, number] {
  const { items } = layout;
  const n = items.length;
  if (n === 0) return [0, -1];
  const safeScroll = Math.max(0, scrollTop);
  const safeViewport = Math.max(0, viewportHeight);
  const safeOverscan = Math.max(0, overscan);
  const minY = Math.max(0, safeScroll - safeOverscan);
  const maxY = Math.max(minY, safeScroll + safeViewport + safeOverscan);

  let lo = 0;
  let hi = n - 1;
  let start = n - 1;
  while (lo <= hi) {
    const mid = (lo + hi) >>> 1;
    if (items[mid]!.bottom >= minY) {
      start = mid;
      hi = mid - 1;
    } else {
      lo = mid + 1;
    }
  }

  lo = start;
  hi = n - 1;
  let end = start;
  while (lo <= hi) {
    const mid = (lo + hi) >>> 1;
    if (items[mid]!.top <= maxY) {
      end = mid;
      lo = mid + 1;
    } else {
      hi = mid - 1;
    }
  }

  return [start, end];
}

/** 查找当前锚点线（scrollTop + anchorOffset）命中的顶层节点下标。 */
export function flowNodeIndexAt(
  layout: FlowLayout,
  scrollTop: number,
  anchorOffset = FLOW_ANCHOR_OFFSET_PX,
): number {
  const { items } = layout;
  if (items.length === 0) return -1;
  const y = Math.max(0, scrollTop) + anchorOffset;
  let lo = 0;
  let hi = items.length - 1;
  let found = 0;
  while (lo <= hi) {
    const mid = (lo + hi) >>> 1;
    if (items[mid]!.top <= y) {
      found = mid;
      lo = mid + 1;
    } else {
      hi = mid - 1;
    }
  }
  return found;
}

/** 捕获当前逐段阅读视口锚点 { nodeId, ratioInNode }，用于字号步进零跳动与模式切换保位。 */
export function captureFlowViewportAnchor(
  layout: FlowLayout,
  scrollTop: number,
  anchorOffset = FLOW_ANCHOR_OFFSET_PX,
): FlowViewportAnchor | null {
  const idx = flowNodeIndexAt(layout, scrollTop, anchorOffset);
  if (idx < 0) return null;
  const metric = layout.items[idx];
  if (!metric) return null;
  const y = Math.max(0, scrollTop) + anchorOffset;
  const ratio = metric.height > 0 ? Math.min(1, Math.max(0, (y - metric.top) / metric.height)) : 0;
  return { nodeId: metric.id, ratioInNode: ratio };
}

/** 根据新布局将 { nodeId, ratioInNode } 还原为目标 scrollTop（px）。 */
export function restoreFlowViewportAnchor(
  layout: FlowLayout,
  anchor: FlowViewportAnchor,
  anchorOffset = FLOW_ANCHOR_OFFSET_PX,
): number | null {
  const metric = layout.byId.get(anchor.nodeId);
  if (!metric) return null;
  const ratio = Math.min(1, Math.max(0, anchor.ratioInNode));
  return Math.max(0, Math.round(metric.top + metric.height * ratio - anchorOffset));
}

/**
 * 优先按 flow.outline_targets 映射到顶层渲染项位置，二分/单调查找当前高亮目录下标。
 */
export function activeFlowOutlineIndex(
  outlineTargets: readonly (string | null)[],
  topNodeById: ReadonlyMap<string, TopFlowItem>,
  layout: FlowLayout,
  scrollTop: number,
  anchorOffset = FLOW_OUTLINE_ANCHOR_PX,
): number {
  if (outlineTargets.length === 0 || layout.items.length === 0) return -1;
  const targetY = Math.max(0, scrollTop) + anchorOffset + 12;

  const entries: Array<{ outlineIndex: number; top: number }> = [];
  for (let i = 0; i < outlineTargets.length; i += 1) {
    const nodeId = outlineTargets[i];
    if (!nodeId) continue;
    const owner = topNodeById.get(nodeId);
    if (!owner) continue;
    const metric = layout.byId.get(owner.id);
    if (!metric) continue;
    entries.push({ outlineIndex: i, top: metric.top });
  }
  if (entries.length === 0) return -1;

  // 若节点纵坐标按目录序单调非降，直接二分查找；否则退化为线性扫描确保乱序目录仍准确。
  let monotonic = true;
  for (let i = 1; i < entries.length; i += 1) {
    if (entries[i]!.top < entries[i - 1]!.top) {
      monotonic = false;
      break;
    }
  }
  if (monotonic) {
    let lo = 0;
    let hi = entries.length - 1;
    let found = -1;
    while (lo <= hi) {
      const mid = (lo + hi) >>> 1;
      if (entries[mid]!.top <= targetY) {
        found = mid;
        lo = mid + 1;
      } else {
        hi = mid - 1;
      }
    }
    return found >= 0 ? entries[found]!.outlineIndex : -1;
  }

  let active = -1;
  for (const entry of entries) {
    if (entry.top <= targetY) active = entry.outlineIndex;
  }
  return active;
}

/** 计算节点是否属于需要展示的配对翻译段（供估算和渲染共用）。 */
export function hasPairedSegmentTranslation(
  node: FlowNodeData,
  index: FlowIndex,
): boolean {
  if (node.kind !== "segment") return false;
  const seg = index.segmentById.get(node.segment_id);
  if (!seg) return false;
  return Boolean(seg.target && seg.target.trim()) && (seg.status === "done" || seg.status === "edited") && seg.target !== seg.source;
}
