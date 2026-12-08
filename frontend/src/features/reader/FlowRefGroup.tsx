/**
 * 可折叠且支持实时筛选的参考文献分组卡片：
 * - 连续出现的顶层 role === "reference" 节点自动归组，默认折叠展示「参考文献（共 N 条）▾」；
 * - 展开后顶部提供实时关键词筛选（同时匹配原文与译文），支持一键清空与匹配计数；
 * - 内部每条文献复用 FlowTextEntry，完整保留双语切换、跳转高亮、链接门禁与双击编辑能力。
 */
import { memo, useEffect, useMemo, useRef } from "react";

import type { FlowReferenceNodeData } from "./flowAnchor";
import { FlowTextEntry, type FlowCardCallbacks, type FlowCardContext } from "./FlowNodeCard";
import { searchableText } from "./search";

interface Props {
  groupId: string;
  nodes: readonly FlowReferenceNodeData[];
  inFrontMatter: boolean;
  expanded: boolean;
  filterQuery: string;
  onToggle: (groupId: string) => void;
  onFilterChange: (groupId: string, query: string) => void;
  ctx: FlowCardContext;
  callbacks: FlowCardCallbacks;
  onMeasure?: (itemId: string, height: number) => void;
}

export const FlowRefGroup = memo(function FlowRefGroup({
  groupId,
  nodes,
  inFrontMatter,
  expanded,
  filterQuery,
  onToggle,
  onFilterChange,
  ctx,
  callbacks,
  onMeasure,
}: Props) {
  const rootRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    const el = rootRef.current;
    if (!el || !onMeasure) return;
    const report = () => {
      const h = el.getBoundingClientRect().height || el.offsetHeight;
      if (h > 0) onMeasure(groupId, h);
    };
    report();
    if (typeof ResizeObserver !== "function") return;
    const ro = new ResizeObserver(report);
    ro.observe(el);
    return () => ro.disconnect();
  }, [groupId, expanded, filterQuery, onMeasure]);

  const pageRangeLabel = useMemo(() => {
    const firstPage = nodes[0]?.page;
    const lastPage = nodes[nodes.length - 1]?.page;
    if (firstPage === undefined) return "";
    const firstTag = `P${String(firstPage + 1).padStart(2, "0")}`;
    if (lastPage === undefined || lastPage === firstPage) return firstTag;
    return `${firstTag}–P${String(lastPage + 1).padStart(2, "0")}`;
  }, [nodes]);

  const trimmedNeedle = useMemo(() => searchableText(filterQuery), [filterQuery]);

  const filteredNodes = useMemo(() => {
    if (!trimmedNeedle) return nodes;
    return nodes.filter((node) => {
      if (node.kind === "segment") {
        const seg = ctx.index.segmentById.get(node.segment_id);
        const src = searchableText(seg?.source ?? "");
        const tgt = searchableText(seg?.target ?? "");
        return src.includes(trimmedNeedle) || tgt.includes(trimmedNeedle);
      }
      return searchableText(node.raw_text).includes(trimmedNeedle);
    });
  }, [nodes, trimmedNeedle, ctx.index.segmentById]);

  return (
    <section
      ref={rootRef}
      className={`flow-node flow-ref-group${inFrontMatter ? " flow-front-matter" : ""}${expanded ? " open" : ""}`}
      data-top-node-id={groupId}
      data-ref-group-id={groupId}
      aria-label={`参考文献（共 ${nodes.length} 条）`}
    >
      <button
        type="button"
        className="flow-ref-toggle"
        aria-expanded={expanded}
        onClick={() => onToggle(groupId)}
      >
        <span className="flow-ref-toggle-label">
          <span>参考文献（共 {nodes.length} 条）</span>
          <span className="flow-ref-caret" aria-hidden="true">
            {expanded ? "▴" : "▾"}
          </span>
        </span>
        {pageRangeLabel && <span className="flow-pg-badge num">{pageRangeLabel}</span>}
      </button>

      {expanded && (
        <div className="flow-ref-body">
          <div className="flow-ref-filter">
            <input
              type="search"
              aria-label="筛选参考文献"
              placeholder="筛选参考文献（作者、年份、标题）…"
              value={filterQuery}
              onChange={(e) => onFilterChange(groupId, e.target.value)}
            />
            {filterQuery.trim() && (
              <>
                <span className="flow-ref-count num">
                  匹配 {filteredNodes.length} / {nodes.length} 条
                </span>
                <button
                  type="button"
                  className="quiet flow-ref-clear"
                  onClick={() => onFilterChange(groupId, "")}
                >
                  清空
                </button>
              </>
            )}
          </div>

          {filteredNodes.length === 0 ? (
            <div className="flow-ref-empty">
              <span>未找到匹配「{filterQuery.trim()}」的参考文献</span>
              <button type="button" className="quiet" onClick={() => onFilterChange(groupId, "")}>
                显示全部 {nodes.length} 条
              </button>
            </div>
          ) : (
            <div className="flow-ref-list">
              {filteredNodes.map((refNode) => (
                <FlowTextEntry
                  key={refNode.id}
                  node={refNode}
                  ctx={ctx}
                  callbacks={callbacks}
                  inRefGroup
                />
              ))}
            </div>
          )}
        </div>
      )}
    </section>
  );
});
