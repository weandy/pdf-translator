/**
 * 译文块排版拟合（与导出 PDF 的 rendering/export.py 一致）：按原字号依次尝试 1.5→1.2 倍行距，
 * 都放不下时用最紧的行距二分查找字号，下限为原字号的 70%。
 */
import { LINE_HEIGHTS } from "@/shared/text/typeset";

export const MIN_SCALE = 0.7;

export interface FitResult {
  fontSize: number;
  lineHeight: number;
  overflow: boolean;
}

type Fits = (size: number, lineHeight: number) => boolean;

function measureFit(base: number, fits: Fits): { result: FitResult; exactSize?: number } {
  for (const lh of LINE_HEIGHTS) {
    if (fits(base, lh)) return { result: { fontSize: base, lineHeight: lh, overflow: false } };
  }
  const lh = LINE_HEIGHTS[LINE_HEIGHTS.length - 1] ?? 1.05;
  const min = base * MIN_SCALE;
  let lo = min;
  let hi = base;
  if (!fits(min, lh)) return { result: { fontSize: min, lineHeight: lh, overflow: true } };
  for (let i = 0; i < 8; i++) {
    const mid = (lo + hi) / 2;
    if (fits(mid, lh)) lo = mid;
    else hi = mid;
  }
  // 窄框里的很小一次向上取整也可能触发换行。
  const fontSize = Math.max(min, Math.floor(lo * 100) / 100);
  return { result: { fontSize, lineHeight: lh, overflow: false }, exactSize: lo };
}

/** fits(fontSize, lineHeight) 判断内容是否放得下（由调用方测量）。 */
export function searchFit(base: number, fits: Fits): FitResult {
  return measureFit(base, fits).result;
}

/** 在真实 DOM 上拟合：容器高度固定，测量内层内容高度。 */
export function fitElement(box: HTMLElement, inner: HTMLElement, base: number): FitResult {
  const height = box.getBoundingClientRect().height || box.clientHeight;
  const fits: Fits = (size, lh) => {
    box.style.fontSize = `${size}px`;
    box.style.lineHeight = String(lh);
    return inner.scrollHeight <= height + 0.5;
  };
  const { result, exactSize } = measureFit(base, fits);
  const overflow = !fits(result.fontSize, result.lineHeight);
  if (overflow && exactSize !== undefined && exactSize !== result.fontSize) {
    // 回写后以实际布局为准，截断值放不下时再测二分通过的字号。
    return { ...result, fontSize: exactSize, overflow: !fits(exactSize, result.lineHeight) };
  }
  return { ...result, overflow };
}
