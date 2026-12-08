/**
 * 保版式译文块：使用内联 --block-ink 自定义属性与纸面 --sheet-ink-override 协同，
 * 保留非黑语义色块与学术蓝超链接，同时让近黑正文自动跟随 5 套纸面的柔墨色板。
 */
import { useLayoutEffect, useMemo, useRef, useState, type CSSProperties } from "react";

import { headingAlign, layoutBox, roleOf, type BlockText } from "@/entities/document/model";
import { formulaUrl, type BlockData, type LinkData } from "@/shared/api/client";
import { fitElement } from "@/shared/fit/fit";
import { InlineMathText, type InlineLink } from "@/shared/math/inline";
import { countCompact } from "@/shared/text/links";
import { splitCaptionNo } from "@/shared/text/script";
import { dropFakeScripts, keyActivate, shortLabel, spaceCjkLatin, wantsIndent } from "@/shared/text/typeset";

/** 判断块颜色是否为近黑默认正文墨色（近黑留给纸面 --sheet-ink，非黑语义色写入 --block-ink）。 */
export function semanticBlockInk(color: number): string | undefined {
  if (!Number.isFinite(color) || color <= 0) return undefined;
  const clamped = Math.min(0xffffff, Math.max(0, Math.round(color)));
  const r = (clamped >> 16) & 0xff;
  const g = (clamped >> 8) & 0xff;
  const b = clamped & 0xff;
  const max = Math.max(r, g, b);
  const min = Math.min(r, g, b);
  if (max <= 44 && max - min <= 16) return undefined;
  return `#${clamped.toString(16).padStart(6, "0")}`;
}

export function OverlayBlock({
  item,
  pageBlocks,
  pageWidth,
  className,
  scale,
  fontsVersion,
  onHover,
  onSelect,
  onEdit,
  links,
  highlight,
  onJump,
}: {
  item: BlockText;
  pageBlocks: readonly BlockData[];
  pageWidth: number;
  className: string;
  scale: number;
  fontsVersion: number;
  onHover: (id: string | null) => void;
  onSelect?: (id: string) => void;
  onEdit?: (id: string) => void;
  links: LinkData[] | undefined;
  highlight?: string;
  onJump: (page: number, top: number) => void;
}) {
  const { block, segment, text, translated, first } = item;
  const box = useRef<HTMLDivElement>(null);
  const inner = useRef<HTMLDivElement>(null);
  const [overflow, setOverflow] = useState(false);
  const role = roleOf(block, translated);
  const renderBlock = item.renderBox ? { ...block, bbox: item.renderBox } : block;
  const rect = layoutBox(renderBlock, pageBlocks, pageWidth, item.sourceText);
  const width = rect.x1 - rect.x0;
  const height = rect.y1 - rect.y0;
  // 排版规则（clreq）：中西文之间加空格、正文段首缩进两字；没有译文时显示原文，不做处理
  const normalized = dropFakeScripts(text);
  const shown = translated ? spaceCjkLatin(normalized) : normalized;
  const indent = translated && wantsIndent(block, segment, first);
  const [captionNo, rest] = role === "caption" && first ? splitCaptionNo(shown) : ["", shown];
  // 图注编号单独渲染，链接的“第几处”要扣掉编号里的出现次数
  const inline = useMemo<InlineLink[]>(
    () =>
      (links ?? []).map((l) => ({
        text: l.text,
        nth: l.nth - countCompact(captionNo, l.text),
        href: l.uri || undefined,
        onActivate: l.dest_page !== null ? () => onJump(l.dest_page ?? 0, l.dest_top) : undefined,
      })),
    [links, captionNo, onJump],
  );

  // 内容（含 KaTeX）渲染后拟合字号。直接按显示尺寸排版（1pt = scale 像素），不用 transform 缩放：
  // 先排小字再放大，或先排大字再缩小，浏览器都会把字宽对齐到像素，英文字母之间出现空隙。
  useLayoutEffect(() => {
    if (box.current && inner.current) {
      setOverflow(fitElement(box.current, inner.current, block.font_size * scale).overflow);
    }
  }, [text, block.font_size, width, height, scale, fontsVersion]);

  const blockInk = semanticBlockInk(block.color);
  const style: CSSProperties & { "--block-ink"?: string } = {
    left: rect.x0 * scale,
    top: rect.y0 * scale,
    width: width * scale,
    height: height * scale,
    textAlign: block.type === "title" ? headingAlign(block, pageWidth, item.sourceText) : undefined,
    ...(blockInk ? { "--block-ink": blockInk } : {}),
  };

  return (
    <div
      ref={box}
      className={`tblock role-${role}${translated ? "" : " untranslated"}${overflow ? " overflow" : ""}${className}`}
      style={style}
      title={overflow ? (onSelect ? "译文放不下，点击查看全文" : "译文放不下") : undefined}
      onMouseEnter={() => onHover(segment.id)}
      onMouseLeave={() => onHover(null)}
      onClick={
        onSelect &&
        (() => {
          if (!window.getSelection()?.toString()) onSelect(segment.id);
        })
      }
      onDoubleClick={
        onEdit &&
        ((e) => {
          e.stopPropagation();
          onEdit(segment.id);
        })
      }
      tabIndex={onSelect ? (first ? 0 : -1) : undefined}
      role={onSelect ? "button" : undefined}
      aria-label={`段落：${shortLabel(segment.source)}`}
      data-seg={first ? segment.id : undefined}
      onKeyDown={(onEdit ?? onSelect) && keyActivate(() => (onEdit ?? onSelect)?.(segment.id))}
      onFocus={() => onHover(segment.id)}
      onBlur={() => onHover(null)}
    >
      <div ref={inner} className={indent ? "indent" : undefined}>
        {captionNo && (
          <span className="no">
            <InlineMathText text={captionNo} formulas={{}} fallbackUrl={() => ""} />
          </span>
        )}
        <InlineMathText
          text={rest}
          formulas={segment.formulas}
          fallbackUrl={(k) => formulaUrl(segment.id, k)}
          links={inline}
          highlight={highlight}
        />
      </div>
    </div>
  );
}
