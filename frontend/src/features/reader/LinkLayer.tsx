/**
 * 保版式页面链接热区层与跳转定位闪烁框。
 */
import type { BlockData, LinkData } from "@/shared/api/client";

export interface JumpTarget {
  page: number;
  top: number;
  bbox?: BlockData["bbox"];
}

export function groupLinks(links: LinkData[]): {
  byPage: Map<number, LinkData[]>;
  byBlock: Map<string, LinkData[]>;
} {
  const byPage = new Map<number, LinkData[]>();
  const byBlock = new Map<string, LinkData[]>();
  for (const l of links) {
    const pageList = byPage.get(l.page);
    if (pageList) pageList.push(l);
    else byPage.set(l.page, [l]);
    if (l.block_id && l.text) {
      const blockList = byBlock.get(l.block_id);
      if (blockList) blockList.push(l);
      else byBlock.set(l.block_id, [l]);
    }
  }
  return { byPage, byBlock };
}

/** 按原位置铺在页面上的链接热区（canvas 上的链接无法直接点击）。 */
export function LinkLayer({
  links,
  scale,
  onJump,
}: {
  links: LinkData[];
  scale: number;
  onJump: (p: number, t: number) => void;
}) {
  return (
    <>
      {links.map((l, i) => (
        <a
          key={i}
          className="pdf-link"
          href={l.uri || "#"}
          target={l.uri ? "_blank" : undefined}
          rel="noreferrer"
          title={l.uri || (l.dest_page !== null ? `跳到第 ${l.dest_page + 1} 页` : undefined)}
          style={{
            left: l.rect.x0 * scale,
            top: l.rect.y0 * scale,
            width: (l.rect.x1 - l.rect.x0) * scale,
            height: (l.rect.y1 - l.rect.y0) * scale,
          }}
          onClick={(e) => {
            e.stopPropagation();
            if (!l.uri) {
              e.preventDefault();
              if (l.dest_page !== null) onJump(l.dest_page, l.dest_top);
            }
          }}
        />
      ))}
    </>
  );
}

/** 跳转目标的短暂高亮定位框（2.4s 淡出）。 */
export function JumpMarker({ target, scale, pageWidth }: { target: JumpTarget; scale: number; pageWidth: number }) {
  const padY = 4;
  if (target.bbox) {
    const padX = 6;
    const left = Math.max(4, target.bbox.x0 * scale - padX);
    const width = Math.min(
      pageWidth * scale - left - 4,
      Math.max(24, (target.bbox.x1 - target.bbox.x0) * scale + padX * 2),
    );
    const top = Math.max(2, target.bbox.y0 * scale - padY);
    const height = Math.max(18, (target.bbox.y1 - target.bbox.y0) * scale + padY * 2);
    return <div className="page-jump-flash" style={{ left, top, width, height }} aria-hidden="true" />;
  }
  const marginX = Math.max(16, pageWidth * scale * 0.08);
  return (
    <div
      className="page-jump-flash"
      style={{
        left: marginX,
        right: marginX,
        top: Math.max(2, target.top * scale - padY),
        height: Math.max(20, 22 * scale) + padY,
      }}
      aria-hidden="true"
    />
  );
}
