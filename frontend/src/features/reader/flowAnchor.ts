/**
 * 保版式视图与逐段视图之间的统一结构索引与双向锚点解析（纯函数，无 DOM 副作用）。
 * - 将连续出现的顶层 role === "reference" 节点归并为一个可折叠参考文献分组渲染项（非连续不强行合并）；
 * - 任意叶子节点（含图注与参考文献条目）均可反向映射到其所属顶层渲染项。
 */
import type {
  BlockData,
  DocumentData,
  FlowMediaNodeData,
  FlowNodeData,
  FlowSegmentNodeData,
  FlowTextNodeData,
  SegmentData,
} from "@/shared/api/client";

export type FlowReferenceNodeData = FlowSegmentNodeData | FlowTextNodeData;

export function isReferenceNode(node: FlowNodeData): node is FlowReferenceNodeData {
  return (node.kind === "segment" || node.kind === "text") && node.role === "reference";
}

export interface ReadingAnchor {
  nodeId?: string;
  segmentId?: string;
  blockId?: string;
  page: number;
  /** 距物理页顶的 PDF pt 坐标 */
  y: number;
  /** 逐段节点内相对纵坐标比例 0..1 */
  ratioInNode?: number;
}

export interface TopFlowItem {
  /** 顶层渲染项唯一键：普通节点为 node.id，连续参考文献组为 `ref-group-${first.id}` */
  id: string;
  /** 代表节点（参考文献组取首条文献节点，供页码、锚点与坐标回退使用） */
  node: FlowNodeData;
  /** 仅连续参考文献分组非空：组内全部连续 role === "reference" 节点 */
  refNodes?: readonly FlowReferenceNodeData[];
  inFrontMatter: boolean;
  index: number;
}

export interface FlowIndex {
  blockById: Map<string, BlockData>;
  segmentById: Map<string, SegmentData>;
  /** 全部节点（含顶层、参考文献组内条目与 media.before / after 嵌套图注） */
  nodeById: Map<string, FlowNodeData>;
  /** 任意节点 ID（含嵌套图注与参考文献条目）映射到其所属顶层渲染项 */
  topNodeById: Map<string, TopFlowItem>;
  nodeByBlock: Map<string, FlowNodeData>;
  nodeBySegment: Map<string, FlowSegmentNodeData>;
  nodesByPage: Map<number, TopFlowItem[]>;
  topItems: TopFlowItem[];
  topIndexById: Map<string, number>;
  mediaByPage: Map<number, FlowMediaNodeData[]>;
}

/** 一次遍历构建全部块、段落与逐段节点索引（合并连续顶层参考文献，递归纳入嵌套图注）。 */
export function buildFlowIndex(doc: DocumentData): FlowIndex {
  const blockById = new Map<string, BlockData>();
  for (const page of doc.pages) {
    for (const block of page.blocks) {
      blockById.set(block.id, block);
    }
  }

  const segmentById = new Map<string, SegmentData>();
  for (const segment of doc.segments) {
    segmentById.set(segment.id, segment);
  }

  const nodeById = new Map<string, FlowNodeData>();
  const topNodeById = new Map<string, TopFlowItem>();
  const nodeByBlock = new Map<string, FlowNodeData>();
  const nodeBySegment = new Map<string, FlowSegmentNodeData>();
  const nodesByPage = new Map<number, TopFlowItem[]>();
  const topItems: TopFlowItem[] = [];
  const topIndexById = new Map<string, number>();
  const mediaByPage = new Map<number, FlowMediaNodeData[]>();

  const flow = doc.flow;
  if (!flow) {
    return {
      blockById,
      segmentById,
      nodeById,
      topNodeById,
      nodeByBlock,
      nodeBySegment,
      nodesByPage,
      topItems,
      topIndexById,
      mediaByPage,
    };
  }

  const addPageRef = (page: number, item: TopFlowItem) => {
    const pageList = nodesByPage.get(page);
    if (pageList) {
      if (pageList[pageList.length - 1] !== item) pageList.push(item);
    } else {
      nodesByPage.set(page, [item]);
    }
  };

  const registerLeaf = (node: FlowSegmentNodeData | FlowTextNodeData, owner: TopFlowItem) => {
    nodeById.set(node.id, node);
    topNodeById.set(node.id, owner);
    if (node.kind === "segment") {
      nodeBySegment.set(node.segment_id, node);
      const seg = segmentById.get(node.segment_id);
      if (seg) {
        for (const bid of seg.block_ids) {
          if (!nodeByBlock.has(bid)) nodeByBlock.set(bid, node);
        }
      }
    } else {
      nodeByBlock.set(node.block_id, node);
    }
  };

  const registerSingleTop = (node: FlowNodeData, inFrontMatter: boolean) => {
    const item: TopFlowItem = { id: node.id, node, inFrontMatter, index: topItems.length };
    topItems.push(item);
    topIndexById.set(item.id, item.index);
    nodeById.set(node.id, node);
    topNodeById.set(node.id, item);
    addPageRef(node.page, item);

    if (node.kind === "segment" || node.kind === "text") {
      registerLeaf(node, item);
    } else if (node.kind === "media") {
      nodeByBlock.set(node.block_id, node);
      const mList = mediaByPage.get(node.page);
      if (mList) mList.push(node);
      else mediaByPage.set(node.page, [node]);
      for (const child of node.before) registerLeaf(child, item);
      for (const child of node.after) registerLeaf(child, item);
    }
  };

  const registerRefGroup = (group: FlowReferenceNodeData[], inFrontMatter: boolean) => {
    const first = group[0];
    if (!first) return;
    const id = `ref-group-${first.id}`;
    const item: TopFlowItem = {
      id,
      node: first,
      refNodes: group,
      inFrontMatter,
      index: topItems.length,
    };
    topItems.push(item);
    topIndexById.set(id, item.index);
    topNodeById.set(id, item);
    for (const refNode of group) {
      registerLeaf(refNode, item);
      addPageRef(refNode.page, item);
    }
  };

  const ingestList = (nodes: readonly FlowNodeData[], inFrontMatter: boolean) => {
    let refBuffer: FlowReferenceNodeData[] = [];
    const flushRefs = () => {
      if (refBuffer.length > 0) {
        registerRefGroup(refBuffer, inFrontMatter);
        refBuffer = [];
      }
    };
    for (const node of nodes) {
      if (isReferenceNode(node)) {
        refBuffer.push(node);
      } else {
        flushRefs();
        registerSingleTop(node, inFrontMatter);
      }
    }
    flushRefs();
  };

  ingestList(flow.front_matter, true);
  ingestList(flow.nodes, false);

  return {
    blockById,
    segmentById,
    nodeById,
    topNodeById,
    nodeByBlock,
    nodeBySegment,
    nodesByPage,
    topItems,
    topIndexById,
    mediaByPage,
  };
}

/** 获取节点在原 PDF 可视页的纵坐标 y0（PDF pt），从 blockById 派生。 */
export function flowNodeY0(node: FlowNodeData, index: FlowIndex): number {
  if (node.kind === "segment") {
    const seg = index.segmentById.get(node.segment_id);
    if (seg) {
      for (const bid of seg.block_ids) {
        const block = index.blockById.get(bid);
        if (block) return block.bbox.y0;
      }
    }
    return 0;
  }
  if (node.kind === "text" || node.kind === "media") {
    return index.blockById.get(node.block_id)?.bbox.y0 ?? 0;
  }
  return 0;
}

/** 获取节点的代表 blockId（用于逐段切回保版式时的精确锚定）。 */
export function flowNodePrimaryBlockId(node: FlowNodeData, index: FlowIndex): string | undefined {
  if (node.kind === "segment") {
    const seg = index.segmentById.get(node.segment_id);
    return seg?.block_ids.find((bid) => index.blockById.has(bid)) ?? seg?.block_ids[0];
  }
  if (node.kind === "text" || node.kind === "media") return node.block_id;
  return undefined;
}

/**
 * 若某段落属于图内文字（figure_text）未进入逐段文本流，按其块坐标落位到同页最匹配的 media(figure) 节点。
 */
export function findFigureMediaForBlock(block: BlockData | undefined, index: FlowIndex): FlowMediaNodeData | null {
  if (!block) return null;
  const candidates = (index.mediaByPage.get(block.page) ?? []).filter((m) => m.media_type === "figure");
  if (candidates.length === 0) return null;
  const cx = (block.bbox.x0 + block.bbox.x1) / 2;
  const cy = (block.bbox.y0 + block.bbox.y1) / 2;

  let containing: FlowMediaNodeData | null = null;
  let containingArea = Infinity;
  let nearest: FlowMediaNodeData | null = null;
  let nearestDist = Infinity;

  for (const media of candidates) {
    const mb = index.blockById.get(media.block_id)?.bbox;
    if (!mb) continue;
    const pad = 8;
    if (cx >= mb.x0 - pad && cx <= mb.x1 + pad && cy >= mb.y0 - pad && cy <= mb.y1 + pad) {
      const area = Math.max(1, (mb.x1 - mb.x0) * (mb.y1 - mb.y0));
      if (area < containingArea) {
        containingArea = area;
        containing = media;
      }
    }
    const mcx = (mb.x0 + mb.x1) / 2;
    const mcy = (mb.y0 + mb.y1) / 2;
    const dist = Math.hypot(cx - mcx, cy - mcy);
    if (dist < nearestDist) {
      nearestDist = dist;
      nearest = media;
    }
  }
  return containing ?? nearest ?? candidates[0] ?? null;
}

export function findFigureMediaForSegment(segmentId: string, index: FlowIndex): FlowMediaNodeData | null {
  const seg = index.segmentById.get(segmentId);
  if (!seg) return null;
  for (const bid of seg.block_ids) {
    const block = index.blockById.get(bid);
    if (!block) continue;
    const found = findFigureMediaForBlock(block, index);
    if (found) return found;
  }
  return null;
}

/** 将统一阅读锚点解析到逐段视图的顶层渲染下标与具体目标节点 ID。 */
export function resolveFlowTarget(
  index: FlowIndex,
  anchor: ReadingAnchor,
): { topIndex: number; targetNodeId: string } | null {
  if (index.topItems.length === 0) return null;

  if (anchor.nodeId) {
    const owner = index.topNodeById.get(anchor.nodeId);
    if (owner) return { topIndex: owner.index, targetNodeId: anchor.nodeId };
  }

  if (anchor.segmentId) {
    const segNode = index.nodeBySegment.get(anchor.segmentId);
    if (segNode) {
      const owner = index.topNodeById.get(segNode.id);
      if (owner) return { topIndex: owner.index, targetNodeId: segNode.id };
    }
    const figMedia = findFigureMediaForSegment(anchor.segmentId, index);
    if (figMedia) {
      const owner = index.topNodeById.get(figMedia.id);
      if (owner) return { topIndex: owner.index, targetNodeId: figMedia.id };
    }
  }

  if (anchor.blockId) {
    const bNode = index.nodeByBlock.get(anchor.blockId);
    if (bNode) {
      const owner = index.topNodeById.get(bNode.id);
      if (owner) return { topIndex: owner.index, targetNodeId: bNode.id };
    }
    const figMedia = findFigureMediaForBlock(index.blockById.get(anchor.blockId), index);
    if (figMedia) {
      const owner = index.topNodeById.get(figMedia.id);
      if (owner) return { topIndex: owner.index, targetNodeId: figMedia.id };
    }
  }

  // 回退按 (page, y) 找同页最接近节点；同页无节点时找最近邻页
  const samePage = index.nodesByPage.get(anchor.page);
  if (samePage && samePage.length > 0) {
    let best = samePage[0]!;
    let bestDist = Infinity;
    for (const item of samePage) {
      const dist = Math.abs(flowNodeY0(item.node, index) - anchor.y);
      if (dist < bestDist) {
        bestDist = dist;
        best = item;
      }
    }
    return { topIndex: best.index, targetNodeId: best.node.id };
  }

  let closest = index.topItems[0]!;
  let minPageDist = Infinity;
  for (const item of index.topItems) {
    const dist = Math.abs(item.node.page - anchor.page);
    if (dist < minPageDist) {
      minPageDist = dist;
      closest = item;
    }
  }
  return { topIndex: closest.index, targetNodeId: closest.node.id };
}

/** 从保版式视口顶部位置 (page, offsetInPt) 采集语义阅读锚点，供切往逐段视图无缝落位。 */
export function capturePdfReadingAnchor(doc: DocumentData, pageIndex: number, offsetInPt: number): ReadingAnchor {
  const page = doc.pages.find((p) => p.index === pageIndex);
  if (!page || page.blocks.length === 0) {
    return { page: pageIndex, y: Math.max(0, offsetInPt) };
  }

  const segByBlock = new Map<string, string>();
  for (const seg of doc.segments) {
    for (const bid of seg.block_ids) {
      if (!segByBlock.has(bid)) segByBlock.set(bid, seg.id);
    }
  }

  // 找第一个底部仍在视口下方且纵坐标最接近视口顶部的有内容块
  const candidates = page.blocks.filter(
    (b) => b.type !== "header" && b.type !== "footer" && b.bbox.y1 >= b.bbox.y0,
  );
  const list = candidates.length > 0 ? candidates : page.blocks;
  let picked: BlockData | null = null;
  let bestDist = Infinity;
  for (const block of list) {
    if (block.bbox.y1 < offsetInPt - 4) continue;
    const dist = Math.abs(block.bbox.y0 - offsetInPt);
    if (dist < bestDist) {
      bestDist = dist;
      picked = block;
    }
  }
  if (!picked) {
    picked = list[list.length - 1] ?? null;
  }
  if (!picked) return { page: pageIndex, y: Math.max(0, offsetInPt) };
  return {
    page: pageIndex,
    y: Math.max(0, offsetInPt),
    blockId: picked.id,
    segmentId: segByBlock.get(picked.id),
  };
}

/** 将逐段锚点解析回保版式视图的精确目标坐标。 */
export function resolvePdfTargetFromAnchor(
  doc: DocumentData,
  index: FlowIndex,
  anchor: ReadingAnchor,
): { page: number; y: number; bbox?: BlockData["bbox"] } {
  const validPages = new Set(doc.pages.map((p) => p.index));
  const fallbackPage = validPages.has(anchor.page) ? anchor.page : (doc.pages[0]?.index ?? 0);

  if (anchor.blockId) {
    const block = index.blockById.get(anchor.blockId);
    if (block && validPages.has(block.page)) {
      return { page: block.page, y: block.bbox.y0, bbox: block.bbox };
    }
  }
  if (anchor.segmentId) {
    const seg = index.segmentById.get(anchor.segmentId);
    const bid = seg?.block_ids.find((id) => index.blockById.has(id));
    const block = bid ? index.blockById.get(bid) : undefined;
    if (block && validPages.has(block.page)) {
      return { page: block.page, y: block.bbox.y0, bbox: block.bbox };
    }
  }
  if (anchor.nodeId) {
    const node = index.nodeById.get(anchor.nodeId);
    if (node) {
      const bid = flowNodePrimaryBlockId(node, index);
      const block = bid ? index.blockById.get(bid) : undefined;
      if (block && validPages.has(block.page)) {
        return { page: block.page, y: block.bbox.y0, bbox: block.bbox };
      }
      if (validPages.has(node.page)) {
        return { page: node.page, y: Math.max(0, anchor.y) };
      }
    }
  }
  return { page: fallbackPage, y: Math.max(0, anchor.y) };
}
