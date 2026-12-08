/**
 * 目录侧栏（以原文为准）：每项显示原文标题，下面小字是译文；点一项跳到对应位置。
 */
import { useEffect, useRef } from "react";

import type { OutlineData } from "@/shared/api/client";

interface Props {
  items: OutlineData[];
  activeIndex: number; // 当前高亮的目录下标，-1 表示无高亮
  onGo: (item: OutlineData) => void;
  onClose: () => void;
}

export function OutlinePanel({ items, activeIndex, onGo, onClose }: Props) {
  const activeBtnRef = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    activeBtnRef.current?.scrollIntoView?.({ block: "nearest" });
  }, [activeIndex]);
  return (
    <nav className="outline" aria-label="目录">
      <div className="outline-head">
        <strong>目录</strong>
        <span className="spacer" />
        <button type="button" className="quiet" onClick={onClose}>
          收起
        </button>
      </div>
      <ol>
        {items.map((it, i) => (
          <li key={i} style={{ paddingLeft: `${(Math.min(it.level, 4) - 1) * 14}px` }}>
            <button
              ref={i === activeIndex ? activeBtnRef : undefined}
              type="button"
              className={`outline-item${i === activeIndex ? " on" : ""}`}
              aria-current={i === activeIndex ? "location" : undefined}
              onClick={() => onGo(it)}
            >
              <span className="outline-title">{it.title}</span>
              {it.translated && <small>{it.translated}</small>}
              <small className="outline-page num">P{String(it.page + 1).padStart(2, "0")}</small>
            </button>
          </li>
        ))}
      </ol>
    </nav>
  );
}
