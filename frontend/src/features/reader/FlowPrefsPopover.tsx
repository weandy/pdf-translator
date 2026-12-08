/**
 * 逐段阅读「阅读设置」悬浮面板（全中文直白选项，零 A+/A-/Aa 缩写）：
 * - 文字大小：小 / 标准 / 大 / 特大（四档直白预设，兼容快捷键 -2..+4 步进）；
 * - 对照样式：卡片虚线 / 简洁无框；
 * - 中英顺序：译文在上 / 原文在上（与子工具条一键互换完全同步）；
 * - 纸面配色与深浅模式直接复用右上角「显示与设置」，不重复建立主题状态。
 */
import { useCallback, useLayoutEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";

import { useAnchoredMenu } from "@/shared/feedback/useAnchoredMenu";

import {
  FLOW_FONT_PRESETS,
  flowFontSizePx,
  type FlowCardStyle,
  type FlowOrder,
} from "./prefs";

interface Props {
  flowFontStep: number;
  flowCardStyle: FlowCardStyle;
  flowOrder: FlowOrder;
  onFlowFontStepChange: (nextStep: number) => void;
  onFlowCardStyleChange: (nextStyle: FlowCardStyle) => void;
  onFlowOrderChange: (nextOrder: FlowOrder) => void;
}

export function FlowPrefsPopover({
  flowFontStep,
  flowCardStyle,
  flowOrder,
  onFlowFontStepChange,
  onFlowCardStyleChange,
  onFlowOrderChange,
}: Props) {
  const [open, setOpen] = useState(false);
  const root = useRef<HTMLDivElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const close = useCallback(() => setOpen(false), []);
  const menu = useAnchoredMenu(open, trigger, close, "right", root);

  useLayoutEffect(() => {
    if (open) menu.current?.querySelector<HTMLElement>("button:not(:disabled)")?.focus({ preventScroll: true });
  }, [open, menu]);

  const currentPx = flowFontSizePx(flowFontStep);

  return (
    <div className="flow-prefs-anchor" ref={root}>
      <button
        ref={trigger}
        type="button"
        className={open ? "flow-sub-btn on" : "flow-sub-btn"}
        aria-haspopup="dialog"
        aria-expanded={open}
        aria-label="阅读设置"
        onClick={() => setOpen((v) => !v)}
      >
        <span>阅读设置</span>
        <span className="flow-sub-caret" aria-hidden="true">
          ▾
        </span>
      </button>
      {open &&
        createPortal(
          <div
            ref={menu}
            className="flow-prefs-pop"
            role="dialog"
            aria-label="阅读设置"
            style={{ position: "fixed" }}
          >
            <div className="flow-prefs-group">
              <div className="flow-prefs-head">
                <span className="flow-prefs-title">文字大小</span>
                <span className="flow-prefs-meta num">{currentPx}px</span>
              </div>
              <div className="flow-prefs-grid cols-4" role="group" aria-label="文字大小">
                {FLOW_FONT_PRESETS.map((preset) => {
                  const active = flowFontStep === preset.step;
                  return (
                    <button
                      key={preset.id}
                      type="button"
                      className={active ? "flow-prefs-opt on" : "flow-prefs-opt"}
                      aria-pressed={active}
                      onClick={() => onFlowFontStepChange(preset.step)}
                    >
                      {preset.label}
                    </button>
                  );
                })}
              </div>
            </div>

            <div className="flow-prefs-group">
              <span className="flow-prefs-title">对照样式</span>
              <div className="flow-prefs-grid cols-2" role="group" aria-label="对照样式">
                <button
                  type="button"
                  className={flowCardStyle === "card" ? "flow-prefs-opt on" : "flow-prefs-opt"}
                  aria-pressed={flowCardStyle === "card"}
                  onClick={() => onFlowCardStyleChange("card")}
                >
                  卡片虚线
                </button>
                <button
                  type="button"
                  className={flowCardStyle === "plain" ? "flow-prefs-opt on" : "flow-prefs-opt"}
                  aria-pressed={flowCardStyle === "plain"}
                  onClick={() => onFlowCardStyleChange("plain")}
                >
                  简洁无框
                </button>
              </div>
            </div>

            <div className="flow-prefs-group">
              <span className="flow-prefs-title">中英顺序</span>
              <div className="flow-prefs-grid cols-2" role="group" aria-label="中英顺序">
                <button
                  type="button"
                  className={flowOrder === "target-first" ? "flow-prefs-opt on" : "flow-prefs-opt"}
                  aria-pressed={flowOrder === "target-first"}
                  onClick={() => onFlowOrderChange("target-first")}
                >
                  译文在上
                </button>
                <button
                  type="button"
                  className={flowOrder === "source-first" ? "flow-prefs-opt on" : "flow-prefs-opt"}
                  aria-pressed={flowOrder === "source-first"}
                  onClick={() => onFlowOrderChange("source-first")}
                >
                  原文在上
                </button>
              </div>
            </div>

            <p className="flow-prefs-hint">纸面配色与深浅模式可在右上角「显示与设置」中切换</p>
          </div>,
          document.body,
        )}
    </div>
  );
}
