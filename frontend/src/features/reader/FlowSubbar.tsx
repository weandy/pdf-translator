/**
 * 逐段阅读专属吸顶子工具条（位于滚动正文区上方，独立于虚拟滚动容器，稳定无抖动）：
 * - 左侧：目录收起或窄屏 (< 1024px) 时自动亮出章节跳转下拉框 + 三态语言分段按钮 + 双语一键上下互换；
 * - 右侧：全中文「阅读设置」悬浮面板入口 + 只读等宽页码进度。
 */
import type { OutlineData } from "@/shared/api/client";

import { FlowPrefsPopover } from "./FlowPrefsPopover";
import type { FlowCardStyle, FlowMode, FlowOrder } from "./prefs";

interface Props {
  outline: readonly OutlineData[];
  activeOutlineIndex: number;
  showOutline: boolean;
  isNarrowViewport: boolean;
  onGoOutline: (item: OutlineData) => void;
  flowMode: FlowMode;
  flowOrder: FlowOrder;
  flowCardStyle: FlowCardStyle;
  flowFontStep: number;
  onFlowModeChange: (nextMode: FlowMode) => void;
  onFlowOrderChange: (nextOrder: FlowOrder) => void;
  onFlowCardStyleChange: (nextStyle: FlowCardStyle) => void;
  onFlowFontStepChange: (nextStep: number) => void;
  currentPageOrder: number;
  totalPages: number;
}

const LANG_OPTIONS: readonly { mode: FlowMode; label: string }[] = [
  { mode: "dual", label: "中英对照" },
  { mode: "mono", label: "仅译文" },
  { mode: "source", label: "仅原文" },
];

export function FlowSubbar({
  outline,
  activeOutlineIndex,
  showOutline,
  isNarrowViewport,
  onGoOutline,
  flowMode,
  flowOrder,
  flowCardStyle,
  flowFontStep,
  onFlowModeChange,
  onFlowOrderChange,
  onFlowCardStyleChange,
  onFlowFontStepChange,
  currentPageOrder,
  totalPages,
}: Props) {
  const showOutlineSelect = outline.length > 0 && (!showOutline || isNarrowViewport);
  const selectedOutlineValue =
    activeOutlineIndex >= 0 && activeOutlineIndex < outline.length ? String(activeOutlineIndex) : "";

  return (
    <div className="flow-subbar" role="region" aria-label="逐段阅读控制条">
      <div className="flow-subbar-left">
        {showOutlineSelect && (
          <select
            className="flow-toc-select"
            aria-label="章节跳转"
            value={selectedOutlineValue}
            onChange={(e) => {
              const idx = Number(e.target.value);
              const item = outline[idx];
              if (item) onGoOutline(item);
            }}
          >
            {selectedOutlineValue === "" && (
              <option value="" disabled>
                选择章节…
              </option>
            )}
            {outline.map((item, i) => {
              const pageTag = `P${String(item.page + 1).padStart(2, "0")}`;
              const label = item.translated || item.title;
              return (
                <option key={`${item.page}-${i}`} value={String(i)}>
                  {pageTag} {label}
                </option>
              );
            })}
          </select>
        )}

        <div className="segmented segmented-compact flow-lang-switch" role="group" aria-label="逐段语言模式">
          {LANG_OPTIONS.map((opt) => (
            <button
              key={opt.mode}
              type="button"
              className={flowMode === opt.mode ? "on" : undefined}
              aria-pressed={flowMode === opt.mode}
              onClick={() => onFlowModeChange(opt.mode)}
            >
              {opt.label}
            </button>
          ))}
        </div>

        {flowMode === "dual" && (
          <button
            type="button"
            className="flow-sub-btn flow-order-btn"
            aria-label="切换中英上下顺序"
            title="一键互换中英文上下顺序"
            onClick={() => onFlowOrderChange(flowOrder === "target-first" ? "source-first" : "target-first")}
          >
            {flowOrder === "target-first" ? "译文在上 ⇅" : "原文在上 ⇅"}
          </button>
        )}
      </div>

      <div className="flow-subbar-right">
        <FlowPrefsPopover
          flowFontStep={flowFontStep}
          flowCardStyle={flowCardStyle}
          flowOrder={flowOrder}
          onFlowFontStepChange={onFlowFontStepChange}
          onFlowCardStyleChange={onFlowCardStyleChange}
          onFlowOrderChange={onFlowOrderChange}
        />
        {totalPages > 0 && (
          <span className="flow-page-status num">
            第 {currentPageOrder + 1} / {totalPages} 页
          </span>
        )}
      </div>
    </div>
  );
}
