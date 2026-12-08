/**
 * 手动修改记录：每次保存修改、重翻、精修、撤回各一条。撤回某一步 = 这一段恢复到那一步之前，
 * 这一段在那之后的修改一并作废；不同段落互不影响（后端 revert_revision）。
 * 支持对比 before_formulas / after_formulas（逐 key KaTeX 视觉对比 + LaTeX 源码差异）及透传恢复公式。
 */
import { useLayoutEffect, useMemo, useRef, useState } from "react";

import type { Revision } from "@/shared/api/client";
import { useConfirm } from "@/shared/feedback/ConfirmDialog";
import { useToast } from "@/shared/feedback/Toast";
import { renderLatex } from "@/shared/math/inline";
import { diffPreview, diffText, type TextChange } from "@/shared/text/diff";

import "./revisions.css";

const ACTIONS: Record<Revision["action"], string> = {
  edit: "手动修改",
  retranslate: "重翻",
  careful: "精修",
  revert: "撤回",
};

const FORMULA_TAG_RE = /<m\d+\/>/;

export interface FormulaDiffItem {
  key: string;
  before: string;
  after: string;
}

interface Props {
  revisions: Revision[];
  /** 段落 id → 简短说明（如“第 3 页：Large Language Models…”）；只看一段的记录时不传 */
  labels?: Record<string, string>;
  /** 段落 id → 当前生效译文（用于判断某历史版本是否与当前不同并标注当前生效版本） */
  currentTargets?: Record<string, string | null>;
  /** 段落 id → 当前生效公式 LaTeX 映射（用于判断仅公式不同的历史版本是否可恢复） */
  currentFormulas?: Record<string, Record<string, string>>;
  onRevert: (rev: Revision) => Promise<void>;
  /** 非破坏性恢复任意历史版本（或撤销撤回 / Redo），追加新记录而不丢失时间线 */
  onRestore?: (rev: Revision, target: string, formulas?: Record<string, string>) => Promise<void>;
  readOnly?: boolean;
  onOpen?: (segmentId: string) => void;
}

function compareFormulaKeys(a: string, b: string): number {
  const na = Number(a.slice(1));
  const nb = Number(b.slice(1));
  if (Number.isFinite(na) && Number.isFinite(nb) && na !== nb) return na - nb;
  return a.localeCompare(b);
}

function sameFormulaMap(
  a: Record<string, string> | null | undefined,
  b: Record<string, string> | null | undefined,
): boolean {
  if (!a || !b) return true;
  const keysA = Object.keys(a);
  const keysB = Object.keys(b);
  if (keysA.length !== keysB.length) return false;
  for (const key of keysA) {
    if ((a[key] ?? "") !== (b[key] ?? "")) return false;
  }
  return true;
}

function diffFormulas(
  before: Record<string, string> | null | undefined,
  after: Record<string, string> | null | undefined,
): { legacyUnknown: boolean; items: FormulaDiffItem[] } {
  if (before == null && after == null) {
    return { legacyUnknown: true, items: [] };
  }
  const bMap = before ?? {};
  const aMap = after ?? {};
  const keys = [...new Set([...Object.keys(bMap), ...Object.keys(aMap)])].sort(compareFormulaKeys);
  const items: FormulaDiffItem[] = [];
  for (const key of keys) {
    const bv = bMap[key] ?? "";
    const av = aMap[key] ?? "";
    if (bv !== av) items.push({ key, before: bv, after: av });
  }
  return { legacyUnknown: false, items };
}

function MarkedText({ changes, side }: { changes: TextChange[]; side?: "before" | "after" }) {
  return changes.map((change, index) => {
    if (change.kind === "removed")
      return side === "after" ? null : (
        <del key={index} className="revision-removed">
          {change.text}
        </del>
      );
    if (change.kind === "added")
      return side === "before" ? null : (
        <ins key={index} className="revision-added">
          {change.text}
        </ins>
      );
    return <span key={index}>{change.text}</span>;
  });
}

function FormulaVisual({ latex }: { latex: string }) {
  const html = useMemo(() => (latex.trim() ? renderLatex(latex.trim()) : null), [latex]);
  if (!latex.trim()) return <span className="muted">（空）</span>;
  if (html) return <span className="revision-formula-katex" dangerouslySetInnerHTML={{ __html: html }} />;
  return <code className="revision-formula-raw">{latex}</code>;
}

function FormulaDiffSection({ items }: { items: readonly FormulaDiffItem[] }) {
  return (
    <div className="revision-formula-diff" aria-label="公式变化对比">
      {items.map((item) => {
        const latexDiff = diffText(item.before, item.after);
        const formulaLabel = /^m\d+$/.test(item.key) ? `公式 ${item.key.slice(1)}` : item.key;
        return (
          <div key={item.key} className="revision-formula-row">
            <span className="revision-formula-key">{formulaLabel}</span>
            <div className="revision-formula-visual">
              <span className="revision-formula-before" aria-label={`${formulaLabel}修改前渲染`}>
                <FormulaVisual latex={item.before} />
              </span>
              <span className="revision-formula-arrow" aria-hidden="true">
                →
              </span>
              <span className="revision-formula-after" aria-label={`${formulaLabel}修改后渲染`}>
                <FormulaVisual latex={item.after} />
              </span>
            </div>
            <code className="revision-formula-code" aria-label={`${formulaLabel} LaTeX 差异`}>
              <MarkedText changes={latexDiff.changes} />
            </code>
          </div>
        );
      })}
    </div>
  );
}

function RevisionDiff({
  before,
  after,
  before_formulas,
  after_formulas,
}: Pick<Revision, "before" | "after" | "before_formulas" | "after_formulas">) {
  const diff = useMemo(() => diffText(before, after), [before, after]);
  const textChanged = diff.changes.some((change) => change.kind !== "equal");
  const formulaDiff = useMemo(
    () => diffFormulas(before_formulas, after_formulas),
    [before_formulas, after_formulas],
  );
  const formulaCount = formulaDiff.items.length;
  const hasFormulaPlaceholder = FORMULA_TAG_RE.test(before ?? "") || FORMULA_TAG_RE.test(after ?? "");

  const summaryLabel =
    textChanged && formulaCount > 0
      ? `变化预览（含 ${formulaCount} 处公式修改）`
      : textChanged
        ? "变化预览"
        : formulaCount > 0
          ? `修改了 ${formulaCount} 处公式`
          : "译文内容未变化";

  return (
    <>
      <p className="revision-change-label">{summaryLabel}</p>
      {textChanged && (
        <p className="revision-preview" aria-label="译文变化预览">
          <MarkedText changes={diffPreview(diff.changes)} />
        </p>
      )}
      {formulaCount > 0 && <FormulaDiffSection items={formulaDiff.items} />}
      {formulaDiff.legacyUnknown && hasFormulaPlaceholder && (
        <p className="hint revision-formula-legacy">历史公式未记录</p>
      )}
      <details className="revision-comparison">
        <summary>展开完整前后对比</summary>
        {diff.coarse && <p className="hint">段落较长，按整块标记变化。</p>}
        {formulaDiff.legacyUnknown && <p className="hint revision-formula-legacy">历史公式未记录</p>}
        <div className="rev-diff revision-comparison-text">
          <div>
            <span className="revision-comparison-label">修改前</span>
            <p aria-label="修改前译文">{before ? <MarkedText changes={diff.changes} side="before" /> : "（空）"}</p>
          </div>
          <div>
            <span className="revision-comparison-label">修改后</span>
            <p aria-label="修改后译文">{after ? <MarkedText changes={diff.changes} side="after" /> : "（空）"}</p>
          </div>
        </div>
      </details>
    </>
  );
}

const time = (iso: string) =>
  new Date(iso).toLocaleString("zh-CN", { month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit" });

export function RevisionList({
  revisions,
  labels,
  currentTargets,
  currentFormulas,
  onRevert,
  onRestore,
  onOpen,
  readOnly = false,
}: Props) {
  const [busy, setBusy] = useState<{ id: number; kind: "revert" | "restore" } | null>(null);
  const [error, setError] = useState<string | null>(null);
  const confirm = useConfirm();
  const toast = useToast();
  const latest = useRef(revisions);
  const locked = useRef(readOnly);
  const inFlight = useRef(false);
  useLayoutEffect(() => {
    latest.current = revisions;
    locked.current = readOnly;
  }, [revisions, readOnly]);
  // 记录每个段落最新一条历史 id，用于标示“当前生效”及控制“撤销撤回（Redo）”入口
  const latestIdBySegment = useMemo(() => {
    const map = new Map<string, number>();
    for (const r of revisions) {
      const prev = map.get(r.segment_id) ?? -1;
      if (r.id > prev) map.set(r.segment_id, r.id);
    }
    return map;
  }, [revisions]);
  if (revisions.length === 0) return <p className="muted revisions-empty">还没有手动修改。</p>;

  const revert = async (rev: Revision) => {
    const countLater = () =>
      latest.current.filter(
        (r) => r.segment_id === rev.segment_id && r.id > rev.id && r.action !== "revert" && r.reverted_by === null,
      ).length;
    const later = countLater();
    if (locked.current || inFlight.current) return;
    if (
      later > 0 &&
      !(await confirm({
        title: "撤回修改",
        message: `这一段在这一步之后还有 ${later} 次修改，会一并撤回（撤回后仍可在记录里随时恢复任一历史版本）。继续吗？`,
        confirmLabel: "确认撤回",
        tone: "danger",
      }))
    )
      return;
    if (
      locked.current ||
      inFlight.current ||
      countLater() > later ||
      !latest.current.some((r) => r.id === rev.id && r.reverted_by === null)
    )
      return;
    inFlight.current = true;
    setBusy({ id: rev.id, kind: "revert" });
    setError(null);
    try {
      await onRevert(rev);
      toast.success("已撤回修改");
    } catch (e) {
      const message = e instanceof Error ? e.message : String(e);
      setError(message);
      toast.error(message);
    } finally {
      inFlight.current = false;
      setBusy(null);
    }
  };

  const restore = async (
    rev: Revision,
    target: string,
    label: string,
    formulas?: Record<string, string> | null,
  ) => {
    if (!onRestore || locked.current || inFlight.current) return;
    inFlight.current = true;
    setBusy({ id: rev.id, kind: "restore" });
    setError(null);
    try {
      if (formulas != null) await onRestore(rev, target, formulas);
      else await onRestore(rev, target);
      toast.success(label);
    } catch (e) {
      const message = e instanceof Error ? e.message : String(e);
      setError(message);
      toast.error(message);
    } finally {
      inFlight.current = false;
      setBusy(null);
    }
  };

  return (
    <>
      {error && <p className="error">{error}</p>}
      <p className="revision-legend">
        <ins className="revision-added">新增或替换</ins>用粗体、浅底和点状下划线标记，
        <del className="revision-removed">删除内容</del>用删除线标记。
      </p>
      <ol className="revisions">
        {[...revisions].reverse().map((rev) => {
          const voided = rev.reverted_by !== null;
          const isLatestForSegment = latestIdBySegment.get(rev.segment_id) === rev.id;
          const activeTarget = currentTargets?.[rev.segment_id];
          const activeFormulas = currentFormulas?.[rev.segment_id];
          const afterDiffersFromCurrent =
            currentTargets === undefined ||
            rev.after !== activeTarget ||
            !sameFormulaMap(rev.after_formulas, activeFormulas);
          const beforeDiffersFromCurrent =
            currentTargets === undefined ||
            rev.before !== activeTarget ||
            !sameFormulaMap(rev.before_formulas, activeFormulas);

          const canRestoreVoided = Boolean(onRestore) && voided && Boolean(rev.after) && afterDiffersFromCurrent;
          const canRedoRevert =
            Boolean(onRestore) &&
            rev.action === "revert" &&
            isLatestForSegment &&
            Boolean(rev.before) &&
            beforeDiffersFromCurrent;

          return (
            <li key={rev.id} className={voided ? "voided" : isLatestForSegment ? "current-rev" : undefined}>
              <div className="rev-head">
                <span className={`tag ${rev.action === "revert" ? "" : "edited"}`}>{ACTIONS[rev.action]}</span>
                <span className="muted num">{time(rev.created_at)}</span>
                {voided && <span className="muted">已撤回</span>}
                {!voided && isLatestForSegment && <span className="rev-current-badge">当前版本</span>}
                <span className="spacer" />
                {rev.action !== "revert" && !voided && (
                  <button
                    type="button"
                    className="quiet"
                    disabled={readOnly || busy !== null}
                    onClick={() => void revert(rev)}
                    title="这一段恢复到这一步之前的译文与公式"
                  >
                    {busy?.id === rev.id && busy.kind === "revert" ? "撤回中…" : "撤回这一步"}
                  </button>
                )}
                {canRestoreVoided && rev.after && (
                  <button
                    type="button"
                    className="quiet rev-restore-btn"
                    disabled={readOnly || busy !== null}
                    onClick={() => void restore(rev, rev.after!, "已恢复到该历史版本", rev.after_formulas)}
                    title="把这一段恢复为这一步修改后的译文与公式（追加新记录，不丢失时间线）"
                  >
                    {busy?.id === rev.id && busy.kind === "restore" ? "恢复中…" : "恢复此版本"}
                  </button>
                )}
                {canRedoRevert && rev.before && (
                  <button
                    type="button"
                    className="quiet rev-restore-btn"
                    disabled={readOnly || busy !== null}
                    onClick={() => void restore(rev, rev.before!, "已撤销撤回并还原译文", rev.before_formulas)}
                    title="撤销这次撤回，恢复到撤回前的译文与公式"
                  >
                    {busy?.id === rev.id && busy.kind === "restore" ? "还原中…" : "撤销撤回"}
                  </button>
                )}
              </div>
              {labels && (
                <button
                  type="button"
                  className="link rev-target"
                  disabled={readOnly}
                  onClick={() => onOpen?.(rev.segment_id)}
                >
                  {labels[rev.segment_id] ?? "段落"}
                </button>
              )}
              <RevisionDiff
                before={rev.before}
                after={rev.after}
                before_formulas={rev.before_formulas}
                after_formulas={rev.after_formulas}
              />
            </li>
          );
        })}
      </ol>
    </>
  );
}
