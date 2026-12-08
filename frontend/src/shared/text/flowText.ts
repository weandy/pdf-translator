/**
 * flow-text-v1 可见码点流协议：前后端共享的紧凑可见文本索引、公式硬屏障校验与图注编号长度计算。
 *
 * 规则要点（见 docs/16-interleaved-view-typography-export-design.md §2.2 & §3.2）：
 * 1. 先按 <m[0-9]+/> 拆分公式占位符，再解析精确小写白名单 <b>/<i>/<sup>/<sub>；
 * 2. 不做 HTML 实体解码，不做 Unicode NFC/NFKC 归一化；
 * 3. <m[0-9]+/> 占 0 个码点，并在当前紧凑码点位置记下硬屏障，严禁链接跨越屏障；
 * 4. 跳过统一空白全并集（占 0 个码点），免疫中西文空格插入/删除；
 * 5. 按 Unicode 码点迭代映射到 (leafIndex, utf16Start, utf16End)，保留锚点内空格且不劈裂代理对。
 */
import type { LinkRange } from "@/shared/text/links";
import { CAPTION_NO, FLOW_WHITESPACE_CLASS } from "@/shared/text/script";
import { balanceRichParts, parseRich, tokenize, type Piece, type RichNode } from "@/shared/text/split";

export { FLOW_WHITESPACE_CLASS };

/** 单个统一空白字符匹配正则（Unicode 模式）。 */
export const FLOW_WHITESPACE_CHAR = new RegExp(`^[${FLOW_WHITESPACE_CLASS}]$`, "u");

/** 连续统一空白字符全局匹配正则（用于生成紧凑可见文本）。 */
export const FLOW_WHITESPACE_GLOBAL = new RegExp(`[${FLOW_WHITESPACE_CLASS}]+`, "gu");

const FORMULA_PLACEHOLDER = /<m[0-9]+\/>/;

export interface CpPosition {
  leafIndex: number;
  utf16Start: number;
  utf16End: number;
}

export interface CpLinkSpan {
  from_cp: number;
  to_cp: number;
}

export interface LeafSliceRange {
  leafIndex: number;
  start: number;
  end: number;
}

export interface ParsedFlowPiece {
  piece: Piece;
  rich: RichNode[];
}

export interface FlowLeafIndex {
  /** 跳过全部统一空白后的紧凑可见串 */
  compact: string;
  /** 紧凑可见码点数（按 Unicode 码点计数） */
  cpLen: number;
  /** 第 k 个非空白码点对应的 (leafIndex, utf16Start, utf16End) */
  positions: CpPosition[];
}

export interface FlowTextAnalysis extends FlowLeafIndex {
  pieces: ParsedFlowPiece[];
  leaves: string[];
  /** <mN/> 公式硬屏障对应的紧凑码点位置（升序去重） */
  formulaBoundaries: number[];
}

function collectLeaves(nodes: RichNode[], out: string[]): void {
  for (const node of nodes) {
    if (typeof node === "string") out.push(node);
    else collectLeaves(node.children, out);
  }
}

/** 统计字符串去除统一空白后的 Unicode 码点数。 */
export function countNonSpaceCodePoints(text: string): number {
  let count = 0;
  for (const ch of text) {
    if (!FLOW_WHITESPACE_CHAR.test(ch)) count += 1;
  }
  return count;
}

/**
 * 按码点迭代文本叶，构建每个非空白码点到 (leafIndex, utf16Start, utf16End) 的精确映射表。
 * 使用 for..of 迭代码点，确保非 BMP 数学符号等代理对按单个码点计且 UTF-16 边界完整。
 */
export function indexFlowLeaves(leaves: readonly string[]): FlowLeafIndex {
  const positions: CpPosition[] = [];
  const compactChars: string[] = [];
  for (let leafIndex = 0; leafIndex < leaves.length; leafIndex += 1) {
    const leaf = leaves[leafIndex] ?? "";
    let utf16 = 0;
    for (const ch of leaf) {
      const nextUtf16 = utf16 + ch.length;
      if (!FLOW_WHITESPACE_CHAR.test(ch)) {
        positions.push({ leafIndex, utf16Start: utf16, utf16End: nextUtf16 });
        compactChars.push(ch);
      }
      utf16 = nextUtf16;
    }
  }
  return {
    compact: compactChars.join(""),
    cpLen: positions.length,
    positions,
  };
}

/**
 * 按 flow-text-v1 解析完整富文本：产出可渲染的 pieces、线性文本叶、码点位置映射与公式硬屏障集合。
 */
export function analyzeFlowText(rawText: string): FlowTextAnalysis {
  const raw = tokenize(rawText);
  const textParts = balanceRichParts(raw.flatMap((piece) => (piece.kind === "text" ? [piece.text] : [])));
  let textIndex = 0;
  const pieces: ParsedFlowPiece[] = raw.map((piece) => ({
    piece,
    rich: piece.kind === "text" ? parseRich(textParts[textIndex++] ?? "") : [],
  }));

  const leaves: string[] = [];
  const positions: CpPosition[] = [];
  const compactChars: string[] = [];
  const formulaBoundaries: number[] = [];

  for (const item of pieces) {
    if (item.piece.kind === "formula") {
      const pos = positions.length;
      if (formulaBoundaries[formulaBoundaries.length - 1] !== pos) {
        formulaBoundaries.push(pos);
      }
      continue;
    }
    const startLeaf = leaves.length;
    collectLeaves(item.rich, leaves);
    for (let leafIndex = startLeaf; leafIndex < leaves.length; leafIndex += 1) {
      const leaf = leaves[leafIndex] ?? "";
      let utf16 = 0;
      for (const ch of leaf) {
        const nextUtf16 = utf16 + ch.length;
        if (!FLOW_WHITESPACE_CHAR.test(ch)) {
          positions.push({ leafIndex, utf16Start: utf16, utf16End: nextUtf16 });
          compactChars.push(ch);
        }
        utf16 = nextUtf16;
      }
    }
  }

  return {
    pieces,
    leaves,
    compact: compactChars.join(""),
    cpLen: positions.length,
    positions,
    formulaBoundaries,
  };
}

/** 判断码点区间 [fromCp, toCp) 是否满足长度合法且不跨越任意公式硬屏障。 */
export function isValidCpSpan(
  fromCp: number,
  toCp: number,
  cpLen: number,
  formulaBoundaries: Iterable<number>,
): boolean {
  if (!Number.isInteger(fromCp) || !Number.isInteger(toCp)) return false;
  if (fromCp < 0 || fromCp >= toCp || toCp > cpLen) return false;
  for (const boundary of formulaBoundaries) {
    if (fromCp < boundary && boundary < toCp) return false;
  }
  return true;
}

/**
 * 将合法紧凑码点区间 [fromCp, toCp) 映射为各命中文本叶的 UTF-16 切片区间。
 * 每个叶子取首码点 utf16Start 至末码点 utf16End，锚点内部空白自然保留在单个区间内。
 */
export function cpSpanToLeafRanges(positions: readonly CpPosition[], fromCp: number, toCp: number): LeafSliceRange[] {
  if (fromCp < 0 || fromCp >= toCp || toCp > positions.length) return [];
  const out: LeafSliceRange[] = [];
  let current: LeafSliceRange | null = null;
  for (let cp = fromCp; cp < toCp; cp += 1) {
    const pos = positions[cp]!;
    if (current && current.leafIndex === pos.leafIndex) {
      current.end = pos.utf16End;
    } else {
      current = { leafIndex: pos.leafIndex, start: pos.utf16Start, end: pos.utf16End };
      out.push(current);
    }
  }
  return out;
}

/**
 * 按紧凑码点区间为各文本叶计算链接切片：
 * - 严格拒绝越界、空/逆序、跨公式硬屏障及与已占用码点重叠的区间；
 * - 同一叶子内取 [首码点 utf16Start, 末码点 utf16End)，保证锚点内空格完整留在单个 <a> 内。
 */
export function linkRangesByCp(
  leaves: readonly string[],
  formulaBoundaries: Iterable<number>,
  cpLinks: readonly CpLinkSpan[],
): LinkRange[][] {
  const out: LinkRange[][] = leaves.map(() => []);
  if (!cpLinks.length) return out;

  const { cpLen, positions } = indexFlowLeaves(leaves);
  const boundaries = Array.isArray(formulaBoundaries) ? formulaBoundaries : [...formulaBoundaries];
  const taken = new Uint8Array(cpLen);

  cpLinks.forEach((link, linkIndex) => {
    const fromCp = link.from_cp;
    const toCp = link.to_cp;
    if (!isValidCpSpan(fromCp, toCp, cpLen, boundaries)) return;

    for (let cp = fromCp; cp < toCp; cp += 1) {
      if (taken[cp]) return;
    }
    for (let cp = fromCp; cp < toCp; cp += 1) {
      taken[cp] = 1;
    }

    for (const slice of cpSpanToLeafRanges(positions, fromCp, toCp)) {
      out[slice.leafIndex]?.push({ start: slice.start, end: slice.end, link: linkIndex });
    }
  });

  out.forEach((ranges) => ranges.sort((a, b) => a.start - b.start));
  return out;
}

/**
 * 提取富文本在首个 <mN/> 之前的可见前缀（仅剥离白名单小写标签，不解码 HTML 实体），
 * 并按共享 CAPTION_NO 正则匹配图注编号原文。
 */
export function matchCaptionNoPrefix(rawText: string): string {
  const formulaMatch = FORMULA_PLACEHOLDER.exec(rawText);
  const prefixRaw = formulaMatch ? rawText.slice(0, formulaMatch.index) : rawText;
  if (!prefixRaw) return "";
  const leaves: string[] = [];
  collectLeaves(parseRich(prefixRaw), leaves);
  const visiblePrefix = leaves.join("");
  const match = CAPTION_NO.exec(visiblePrefix);
  return match ? match[0] : "";
}

/**
 * 计算图注编号在 flow-text-v1 紧凑可见码点流中占用的码点数。
 * 在首个 <mN/> 处截断可见前缀，避免跨公式误判。
 */
export function captionNoCpLen(rawText: string): number {
  const matched = matchCaptionNoPrefix(rawText);
  return matched ? countNonSpaceCodePoints(matched) : 0;
}
