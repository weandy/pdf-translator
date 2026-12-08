/**
 * 阅读器三槽视口偏好与逐段视图持久化配置（见设计文档 §1 P1/P3 与 §4.3）：
 * - 三槽断点：mobile (< 760px)、tablet (760–1023px)、wide (>= 1024px)
 * - 无显式偏好默认：mobile 且 flow 可用 -> "flow"（否则 "translated"），tablet -> "translated"，wide -> "both"
 * - 旧 pdftr.readerPrefs.v1 的 narrow 平滑迁入 tablet，绝不覆盖 mobile，让手机老访客也能享受到默认逐段视图
 * - 持久化 flowMode ("dual" | "mono" | "source"，默认 "dual")、
 *   flowOrder ("target-first" | "source-first"，默认 "target-first")、
 *   flowCardStyle ("card" | "plain"，默认 "card") 与
 *   flowFontStep (-2..+4，默认 0，对应 14–23px)
 */
import { readJSON, writeJSON } from "@/shared/storage/local";

import { AUTO_ZOOM, MAX_MANUAL_ZOOM, MIN_FIT_WIDTH_SCALE, NARROW, WIDE_DEFAULT_PX, type ZoomSpec } from "./zoom";

export const MOBILE_BREAKPOINT_PX = NARROW;
export const WIDE_BREAKPOINT_PX = WIDE_DEFAULT_PX;

export type ViewMode = "both" | "translated" | "original" | "flow";
export type ViewportSlot = "mobile" | "tablet" | "wide";
export type FlowMode = "dual" | "mono" | "source";
export type FlowOrder = "target-first" | "source-first";
export type FlowCardStyle = "card" | "plain";

export const FLOW_FONT_MIN_STEP = -2;
export const FLOW_FONT_MAX_STEP = 4;
/** 7 档逐段正文字号（px），对应步进 -2..+4，默认 step=0 为 16px。 */
export const FLOW_FONT_SIZES = [14, 15, 16, 17.5, 19, 21, 23] as const;

export interface FlowFontPreset {
  readonly id: "sm" | "md" | "lg" | "xl";
  readonly label: string;
  readonly step: number;
}

/** 面向用户的 4 档直白中文正文字号预设（与快捷键 -2..+4 步进兼容）。 */
export const FLOW_FONT_PRESETS: readonly FlowFontPreset[] = [
  { id: "sm", label: "小", step: -1 },
  { id: "md", label: "标准", step: 0 },
  { id: "lg", label: "大", step: 2 },
  { id: "xl", label: "特大", step: 3 },
] as const;

export interface FullReaderPrefs {
  modeBySlot: Partial<Record<ViewportSlot, ViewMode>>;
  zoom: ZoomSpec;
  flowMode: FlowMode;
  flowOrder: FlowOrder;
  flowCardStyle: FlowCardStyle;
  flowFontStep: number;
}

export interface ReaderPrefsPatch {
  modeBySlot?: Partial<Record<ViewportSlot, ViewMode>>;
  zoom?: ZoomSpec;
  flowMode?: FlowMode;
  flowOrder?: FlowOrder;
  flowCardStyle?: FlowCardStyle;
  flowFontStep?: number;
}

interface StoredReaderPrefs {
  modeBySlot?: Partial<Record<ViewportSlot | "narrow", unknown>>;
  zoom?: unknown;
  flowMode?: unknown;
  flowOrder?: unknown;
  flowCardStyle?: unknown;
  flowFontStep?: unknown;
}

const KEY = "pdftr.readerPrefs.v1";

export function viewportSlot(width: number): ViewportSlot {
  if (width < MOBILE_BREAKPOINT_PX) return "mobile";
  if (width < WIDE_BREAKPOINT_PX) return "tablet";
  return "wide";
}

export function clampFlowFontStep(step: number): number {
  if (!Number.isFinite(step)) return 0;
  return Math.min(FLOW_FONT_MAX_STEP, Math.max(FLOW_FONT_MIN_STEP, Math.round(step)));
}

export function flowFontSizePx(step: number): number {
  const index = clampFlowFontStep(step) - FLOW_FONT_MIN_STEP;
  return FLOW_FONT_SIZES[index] ?? 16;
}

function isValidViewMode(value: unknown): value is ViewMode {
  return value === "both" || value === "translated" || value === "original" || value === "flow";
}

function isValidFlowMode(value: unknown): value is FlowMode {
  return value === "dual" || value === "mono" || value === "source";
}

function isValidFlowOrder(value: unknown): value is FlowOrder {
  return value === "target-first" || value === "source-first";
}

function isValidFlowCardStyle(value: unknown): value is FlowCardStyle {
  return value === "card" || value === "plain";
}

function parseZoom(raw: unknown): ZoomSpec {
  if (!raw || typeof raw !== "object") return AUTO_ZOOM;
  const candidate = raw as { kind?: unknown; value?: unknown };
  if (candidate.kind === "auto" || candidate.kind === "fit-width") {
    return { kind: candidate.kind };
  }
  if (
    candidate.kind === "fixed" &&
    typeof candidate.value === "number" &&
    Number.isFinite(candidate.value) &&
    candidate.value >= MIN_FIT_WIDTH_SCALE &&
    candidate.value <= MAX_MANUAL_ZOOM
  ) {
    return { kind: "fixed", value: candidate.value };
  }
  return AUTO_ZOOM;
}

export function defaultViewMode(slot: ViewportSlot, flowAvailable: boolean): ViewMode {
  if (slot === "mobile") return flowAvailable ? "flow" : "translated";
  if (slot === "tablet") return "translated";
  return "both";
}

/** 结合当前视口槽位与文档是否支持逐段，计算最终生效的阅读视图。 */
export function resolveViewMode(prefs: FullReaderPrefs, slot: ViewportSlot, flowAvailable: boolean): ViewMode {
  const explicit = prefs.modeBySlot[slot];
  if (explicit) {
    if (explicit === "flow" && !flowAvailable) {
      return slot === "wide" ? "both" : "translated";
    }
    return explicit;
  }
  return defaultViewMode(slot, flowAvailable);
}

/** 读取并归一化全部阅读器偏好（初始化只读，绝不主动落盘）。 */
export function readFullReaderPrefs(): FullReaderPrefs {
  const stored = readJSON<StoredReaderPrefs | null>(KEY, null);
  const modeBySlot: Partial<Record<ViewportSlot, ViewMode>> = {};
  const rawSlots = stored?.modeBySlot;
  if (rawSlots && typeof rawSlots === "object") {
    for (const slot of ["mobile", "tablet", "wide"] as const) {
      const candidate = rawSlots[slot];
      if (isValidViewMode(candidate)) modeBySlot[slot] = candidate;
    }
    // 兼容旧两槽数据：narrow 仅平滑迁入 tablet，绝不覆盖 mobile，让手机端仍默认使用逐段视图。
    if (!modeBySlot.tablet && isValidViewMode(rawSlots.narrow)) {
      modeBySlot.tablet = rawSlots.narrow;
    }
  }
  const zoom = parseZoom(stored?.zoom);
  const flowMode: FlowMode = isValidFlowMode(stored?.flowMode) ? stored.flowMode : "dual";
  const flowOrder: FlowOrder = isValidFlowOrder(stored?.flowOrder) ? stored.flowOrder : "target-first";
  const flowCardStyle: FlowCardStyle = isValidFlowCardStyle(stored?.flowCardStyle) ? stored.flowCardStyle : "card";
  const rawStep = stored?.flowFontStep;
  const flowFontStep =
    typeof rawStep === "number" && Number.isInteger(rawStep) && rawStep >= FLOW_FONT_MIN_STEP && rawStep <= FLOW_FONT_MAX_STEP
      ? rawStep
      : 0;
  return { modeBySlot, zoom, flowMode, flowOrder, flowCardStyle, flowFontStep };
}

/** 增量写入并持久化阅读器偏好。 */
export function writeFullReaderPrefs(patch: ReaderPrefsPatch): FullReaderPrefs {
  const current = readFullReaderPrefs();
  const nextModeBySlot: Partial<Record<ViewportSlot, ViewMode>> = { ...current.modeBySlot };
  if (patch.modeBySlot) {
    for (const slot of ["mobile", "tablet", "wide"] as const) {
      const value = patch.modeBySlot[slot];
      if (isValidViewMode(value)) nextModeBySlot[slot] = value;
    }
  }
  const next: FullReaderPrefs = {
    modeBySlot: nextModeBySlot,
    zoom: patch.zoom ? parseZoom(patch.zoom) : current.zoom,
    flowMode: patch.flowMode && isValidFlowMode(patch.flowMode) ? patch.flowMode : current.flowMode,
    flowOrder: patch.flowOrder && isValidFlowOrder(patch.flowOrder) ? patch.flowOrder : current.flowOrder,
    flowCardStyle:
      patch.flowCardStyle && isValidFlowCardStyle(patch.flowCardStyle) ? patch.flowCardStyle : current.flowCardStyle,
    flowFontStep: patch.flowFontStep !== undefined ? clampFlowFontStep(patch.flowFontStep) : current.flowFontStep,
  };
  writeJSON(KEY, next);
  return next;
}
