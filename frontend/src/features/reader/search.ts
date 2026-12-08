/**
 * 文档全文搜索索引与匹配：同时索引全部已切分 segments 与逐段流中未进入 segments 的 FlowTextNodeOut.raw_text，
 * 并标注命中侧（source / target / both），以便逐段 mono 态命中隐藏原文时自动临时展开。
 */
import type { DocumentData, FlowNodeData, FlowTextNodeData } from "@/shared/api/client";

export type SearchMatchSide = "source" | "target" | "both";

export interface SearchHit {
  segmentId: string;
  nodeId?: string;
  blockId?: string;
  page: number;
  source: string;
  target: string;
  matchedIn: SearchMatchSide;
}

export interface SearchEntry {
  segmentId: string;
  nodeId?: string;
  blockId?: string;
  page: number;
  source: string;
  target: string;
  sourceNorm: string;
  targetNorm: string;
}

export interface SearchIndex {
  entries: SearchEntry[];
}

/** 搜索时去掉公式、格式标记和多余空白，保留用户可理解的正文。 */
export function searchableText(text: string): string {
  return text
    .replace(/<m\d+\/>/g, " ")
    .replace(/<\/?(?:sup|sub|b|i)>/g, "")
    .replace(/\s+/g, " ")
    .trim()
    .toLowerCase();
}

function collectFlowTextNodes(nodes: readonly FlowNodeData[], out: FlowTextNodeData[]): void {
  for (const node of nodes) {
    if (node.kind === "text") {
      out.push(node);
    } else if (node.kind === "media") {
      for (const child of node.before) {
        if (child.kind === "text") out.push(child);
      }
      for (const child of node.after) {
        if (child.kind === "text") out.push(child);
      }
    }
  }
}

/** 预构建文档搜索索引，仅在文档变化时清洗一次全部段落、未译文本节点与页号映射。 */
export function buildSearchIndex(doc: DocumentData): SearchIndex {
  const pageByBlock = new Map(doc.pages.flatMap((p) => p.blocks.map((b) => [b.id, p.index] as const)));
  const fallbackPage = doc.pages[0]?.index ?? 0;
  const entries: SearchEntry[] = doc.segments.map((segment) => {
    const target = segment.target ?? "";
    const matchedPage = segment.block_ids.map((id) => pageByBlock.get(id)).find((p) => p !== undefined);
    return {
      segmentId: segment.id,
      nodeId: `s-${segment.id}`,
      page: matchedPage ?? fallbackPage,
      source: segment.source,
      target,
      sourceNorm: searchableText(segment.source),
      targetNorm: searchableText(target),
    };
  });

  if (doc.flow) {
    const textNodes: FlowTextNodeData[] = [];
    collectFlowTextNodes(doc.flow.front_matter, textNodes);
    collectFlowTextNodes(doc.flow.nodes, textNodes);
    const seen = new Set<string>();
    for (const node of textNodes) {
      if (seen.has(node.id) || !node.raw_text.trim()) continue;
      seen.add(node.id);
      entries.push({
        segmentId: "",
        nodeId: node.id,
        blockId: node.block_id,
        page: node.page,
        source: node.raw_text,
        target: "",
        sourceNorm: searchableText(node.raw_text),
        targetNorm: "",
      });
    }
  }

  return { entries };
}

/** 基于预构建索引执行纯子串匹配，并标注命中侧。 */
export function querySearchIndex(index: SearchIndex, query: string): SearchHit[] {
  const q = searchableText(query);
  if (!q) return [];
  const hits: SearchHit[] = [];
  for (const entry of index.entries) {
    const hitSource = entry.sourceNorm.includes(q);
    const hitTarget = entry.targetNorm.includes(q);
    if (!hitSource && !hitTarget) continue;
    const matchedIn: SearchMatchSide = hitSource && hitTarget ? "both" : hitSource ? "source" : "target";
    const hit: SearchHit = {
      segmentId: entry.segmentId,
      ...(entry.nodeId ? { nodeId: entry.nodeId } : {}),
      ...(entry.blockId ? { blockId: entry.blockId } : {}),
      page: entry.page,
      source: entry.source,
      target: entry.target,
      matchedIn,
    };
    hits.push(hit);
  }
  return hits;
}

export function searchDocument(doc: DocumentData, query: string): SearchHit[] {
  return querySearchIndex(buildSearchIndex(doc), query);
}
