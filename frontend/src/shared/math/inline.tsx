/**
 * 渲染含 <mN/> 占位符的译文：公式用 KaTeX 渲染，失败时用原文位置的裁剪图兜底（docs/01-tech-stack.md §5.2）。
 */
import katex from "katex";
import "katex/dist/katex.min.css";
import { memo, type ReactNode } from "react";

import {
  analyzeFlowText,
  cpSpanToLeafRanges,
  linkRangesByCp,
  type CpLinkSpan,
} from "@/shared/text/flowText";
import { linkRanges, type LinkTarget } from "@/shared/text/links";
import { splitScript } from "@/shared/text/script";
import { type RichNode } from "@/shared/text/split";

const cache = new Map<string, string | null>();
const mathmlCache = new Map<string, string | null>();

/** 返回 KaTeX 生成的 HTML；LaTeX 有误时返回 null。display 为独立公式（居中、大号）。 */
export function renderLatex(latex: string, display = false): string | null {
  const key = display ? `D:${latex}` : latex;
  const hit = cache.get(key);
  if (hit !== undefined) return hit;
  let html: string | null;
  try {
    html = katex.renderToString(latex, { throwOnError: true, displayMode: display, output: "html", strict: "ignore" });
  } catch {
    html = null;
  }
  cache.set(key, html);
  return html;
}

/** 返回标准 W3C MathML（供复制时写入 text/html，粘贴到 Word / WPS 自动识别为可编辑原生公式）。 */
export function renderMathml(latex: string, display = false): string | null {
  const key = display ? `D:${latex}` : latex;
  const hit = mathmlCache.get(key);
  if (hit !== undefined) return hit;
  let ml: string | null;
  try {
    const raw = katex.renderToString(latex, {
      throwOnError: true,
      displayMode: display,
      output: "mathml",
      strict: "ignore",
    });
    const match = raw.match(/<math[\s\S]*<\/math>/);
    ml = match ? match[0] : raw;
  } catch {
    ml = null;
  }
  mathmlCache.set(key, ml);
  return ml;
}

export interface LinkAction {
  href?: string;
  onActivate?: () => void;
}

/** 译文里的链接（保版式路径）：网址（href）在新标签页打开，页内跳转（onActivate）由阅读器滚动过去。 */
export interface InlineLink extends LinkTarget, LinkAction {}

/** 基于 flow-text-v1 紧凑可见码点区间的链接（逐段阅读路径，零偏移且严守公式硬屏障）。 */
export interface InlineCpLink extends CpLinkSpan, LinkAction {}

interface Props {
  text: string;
  /** bbox 为 null：公式没有原图位置（扫描页），渲染失败时显示 LaTeX 原文 */
  formulas: Record<string, { latex: string; bbox?: unknown }>;
  fallbackUrl: (key: string) => string;
  links?: InlineLink[];
  /** flow-text-v1 码点区间链接；传入时优先按严格码点映射与公式硬屏障渲染 */
  cpLinks?: InlineCpLink[];
  /** 图注编号在紧凑可见码点流中占用的码点数，单趟渲染为 .no 粗体且不偏移链接坐标 */
  captionNoCpLen?: number;
  /** 术语定位时只标出命中的词，不把整段当作定位目标。 */
  highlight?: string;
}

function anchor(link: LinkAction | undefined, children: ReactNode[], key: string): ReactNode {
  if (!link) return children;
  return (
    <a
      key={key}
      className="ref-link"
      href={link.href ?? "#"}
      target={link.href ? "_blank" : undefined}
      rel="noreferrer"
      onClick={(e) => {
        e.stopPropagation(); // 不触发段落选中
        if (!link.href) {
          e.preventDefault();
          link.onActivate?.();
        }
      }}
    >
      {children}
    </a>
  );
}

/** 长词（如 Python/OR-Tools）在 / 之后允许断行（与导出 PDF 一致；浏览器默认只在连字符后断）。 */
const SLASH_BREAK = /(?<=[A-Za-z0-9][/_])(?=[A-Za-z0-9])/;

function highlighted(text: string, key: string, needle: string): ReactNode[] {
  const value = needle.trim();
  if (!value) return scripts(text, key);
  const escaped = value.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  const re = new RegExp(escaped, "gi");
  const out: ReactNode[] = [];
  let at = 0;
  let match: RegExpExecArray | null;
  let index = 0;
  while ((match = re.exec(text))) {
    if (match.index > at) out.push(...scripts(text.slice(at, match.index), `${key}p${index}`));
    out.push(
      <mark className="term-highlight" key={`${key}h${index}`}>
        {scripts(match[0], `${key}h${index}`)}
      </mark>,
    );
    at = match.index + match[0].length;
    index += 1;
  }
  if (at === 0) return scripts(text, key);
  if (at < text.length) out.push(...scripts(text.slice(at), `${key}p${index}`));
  return out;
}

function latin(text: string, key: string): ReactNode[] {
  return text.split(SLASH_BREAK).flatMap((piece, i) => (i ? [<wbr key={`${key}w${i}`} />, piece] : [piece]));
}

/** 中文片段包进 span.zh，由样式指定中文字体（西文用外层字体）。 */
function scripts(text: string, key: string): ReactNode[] {
  return splitScript(text).flatMap((run, i) =>
    run.cjk ? (
      <span key={`${key}:${i}`} className="zh">
        {run.text}
      </span>
    ) : (
      latin(run.text, `${key}:${i}`)
    ),
  );
}

type Leaf = (text: string, key: string) => ReactNode[];

function rich(nodes: RichNode[], key: string, leaf: Leaf = scripts): ReactNode[] {
  return nodes.flatMap((n, i) => {
    if (typeof n === "string") return leaf(n, `${key}.${i}`);
    const Tag = n.tag;
    const children = rich(n.children, `${key}.${i}`, leaf);
    return children.length ? <Tag key={`${key}.${i}`}>{children}</Tag> : [];
  });
}

export const InlineMathText = memo(function InlineMathText({
  text,
  formulas,
  fallbackUrl,
  links,
  cpLinks,
  captionNoCpLen,
  highlight,
}: Props) {
  // 统一复用 flow-text-v1 单趟解析：公式不参与格式标签解析，但两侧文字沿用同一格式栈。
  const { pieces, leaves, cpLen, positions, formulaBoundaries } = analyzeFlowText(text);

  const activeLinks: readonly LinkAction[] | undefined = cpLinks?.length ? cpLinks : links;
  const ranges = cpLinks?.length
    ? linkRangesByCp(leaves, formulaBoundaries, cpLinks)
    : links?.length
      ? linkRanges(leaves, links)
      : null;

  let captionByLeaf: Map<number, { start: number; end: number }> | null = null;
  if (captionNoCpLen && captionNoCpLen > 0) {
    const firstBoundary = formulaBoundaries[0] ?? cpLen;
    const safeLen = Math.min(Math.floor(captionNoCpLen), cpLen, firstBoundary);
    if (safeLen > 0) {
      captionByLeaf = new Map();
      for (const slice of cpSpanToLeafRanges(positions, 0, safeLen)) {
        captionByLeaf.set(slice.leafIndex, { start: slice.start, end: slice.end });
      }
    }
  }

  let next = 0;
  const renderLeaf = (s: string, key: string) => (highlight ? highlighted(s, key, highlight) : scripts(s, key));
  const renderSpan = (
    s: string,
    start: number,
    end: number,
    captionRange: { start: number; end: number } | undefined,
    key: string,
  ): ReactNode[] => {
    if (start >= end) return [];
    if (!captionRange || end <= captionRange.start || start >= captionRange.end) {
      return renderLeaf(s.slice(start, end), key);
    }
    const noStart = Math.max(start, captionRange.start);
    const noEnd = Math.min(end, captionRange.end);
    const out: ReactNode[] = [];
    if (noStart > start) out.push(...renderLeaf(s.slice(start, noStart), `${key}b`));
    if (noEnd > noStart) {
      out.push(
        <span key={`${key}n`} className="no">
          {renderLeaf(s.slice(noStart, noEnd), `${key}n`)}
        </span>,
      );
    }
    if (end > noEnd) out.push(...renderLeaf(s.slice(noEnd, end), `${key}a`));
    return out;
  };

  const leaf: Leaf = (s, key) => {
    const leafIndex = next++;
    const rs = ranges?.[leafIndex] ?? [];
    const captionRange = captionByLeaf?.get(leafIndex);
    if (!rs.length) return renderSpan(s, 0, s.length, captionRange, key);
    const out: ReactNode[] = [];
    let at = 0;
    rs.forEach((r, j) => {
      if (r.start > at) out.push(...renderSpan(s, at, r.start, captionRange, `${key}t${j}`));
      out.push(
        anchor(activeLinks?.[r.link], renderSpan(s, r.start, r.end, captionRange, `${key}a${j}`), `${key}l${j}`),
      );
      at = r.end;
    });
    if (at < s.length) out.push(...renderSpan(s, at, s.length, captionRange, `${key}t`));
    return out;
  };

  const nodes: ReactNode[] = pieces.map(({ piece, rich: parsed }, i) => {
    if (piece.kind === "text") return rich(parsed, String(i), leaf);
    const formula = formulas[piece.key];
    const latex = formula?.latex;
    const html = latex ? renderLatex(latex) : null;
    if (html) return <span key={i} className="math" data-latex={latex} dangerouslySetInnerHTML={{ __html: html }} />;
    if (latex && formula?.bbox === null) {
      return (
        <code key={i} className="math-raw" data-latex={latex}>
          {latex}
        </code>
      );
    }
    return (
      <img
        key={i}
        className="math-fallback"
        data-latex={latex ?? undefined}
        src={fallbackUrl(piece.key)}
        alt={latex ?? piece.key}
      />
    );
  });
  return <>{nodes}</>;
});
