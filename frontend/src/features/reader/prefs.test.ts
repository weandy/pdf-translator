import { afterEach, describe, expect, it } from "vitest";

import { remove } from "@/shared/storage/local";

import {
  clampFlowFontStep,
  defaultViewMode,
  FLOW_FONT_MAX_STEP,
  FLOW_FONT_MIN_STEP,
  FLOW_FONT_PRESETS,
  flowFontSizePx,
  readFullReaderPrefs,
  resolveViewMode,
  viewportSlot,
  writeFullReaderPrefs,
} from "./prefs";
import { AUTO_ZOOM } from "./zoom";

afterEach(() => {
  localStorage.clear();
  remove("pdftr.readerPrefs.v1");
});

describe("阅读器三槽视口断点与逐段偏好 prefs.ts", () => {
  it("759/760/1023/1024px 精确映射至 mobile / tablet / wide 三槽", () => {
    expect(viewportSlot(390)).toBe("mobile");
    expect(viewportSlot(759)).toBe("mobile");
    expect(viewportSlot(760)).toBe("tablet");
    expect(viewportSlot(1023)).toBe("tablet");
    expect(viewportSlot(1024)).toBe("wide");
    expect(viewportSlot(1440)).toBe("wide");
  });

  it("无本地显式偏好时按 P1 规则选择默认视图，无 flow 时手机端安全降级为 translated", () => {
    const empty = readFullReaderPrefs();
    expect(localStorage.getItem("pdftr.readerPrefs.v1")).toBeNull();
    expect(defaultViewMode("mobile", true)).toBe("flow");
    expect(defaultViewMode("mobile", false)).toBe("translated");
    expect(defaultViewMode("tablet", true)).toBe("translated");
    expect(defaultViewMode("wide", true)).toBe("both");

    expect(resolveViewMode(empty, "mobile", true)).toBe("flow");
    expect(resolveViewMode(empty, "mobile", false)).toBe("translated");
    expect(resolveViewMode(empty, "tablet", true)).toBe("translated");
    expect(resolveViewMode(empty, "wide", true)).toBe("both");
  });

  it("显式保存为 flow 但当前文档无 flow 数据时自动降级为保版式视图", () => {
    writeFullReaderPrefs({ modeBySlot: { mobile: "flow", tablet: "flow", wide: "flow" } });
    const prefs = readFullReaderPrefs();
    expect(resolveViewMode(prefs, "mobile", true)).toBe("flow");
    expect(resolveViewMode(prefs, "mobile", false)).toBe("translated");
    expect(resolveViewMode(prefs, "tablet", false)).toBe("translated");
    expect(resolveViewMode(prefs, "wide", false)).toBe("both");
  });

  it("旧 pdftr.readerPrefs.v1 的 narrow 平滑迁移到 tablet 且绝不覆盖 mobile", () => {
    localStorage.setItem(
      "pdftr.readerPrefs.v1",
      JSON.stringify({ modeBySlot: { narrow: "original", wide: "translated" }, zoom: { kind: "fixed", value: 1.25 } }),
    );
    const prefs = readFullReaderPrefs();
    expect(prefs.modeBySlot).toEqual({ tablet: "original", wide: "translated" });
    expect(resolveViewMode(prefs, "tablet", true)).toBe("original");
    // 手机槽位不被旧 narrow 覆盖，依然享受 P1 默认逐段视图
    expect(resolveViewMode(prefs, "mobile", true)).toBe("flow");
    expect(resolveViewMode(prefs, "wide", true)).toBe("translated");
    expect(prefs.zoom).toEqual({ kind: "fixed", value: 1.25 });
  });

  it("持久化 flowMode 三态、flowOrder、flowCardStyle 与 flowFontStep（-2..+4 对应 14–23px），非法值回退默认", () => {
    const initial = readFullReaderPrefs();
    expect(initial.flowMode).toBe("dual");
    expect(initial.flowOrder).toBe("target-first");
    expect(initial.flowCardStyle).toBe("card");
    expect(initial.flowFontStep).toBe(0);
    expect(flowFontSizePx(FLOW_FONT_MIN_STEP)).toBe(14);
    expect(flowFontSizePx(0)).toBe(16);
    expect(flowFontSizePx(FLOW_FONT_MAX_STEP)).toBe(23);
    expect(clampFlowFontStep(-99)).toBe(-2);
    expect(clampFlowFontStep(99)).toBe(4);
    expect(FLOW_FONT_PRESETS.map((p) => p.label)).toEqual(["小", "标准", "大", "特大"]);

    writeFullReaderPrefs({
      flowMode: "source",
      flowOrder: "source-first",
      flowCardStyle: "plain",
      flowFontStep: 3,
    });
    expect(readFullReaderPrefs()).toMatchObject({
      flowMode: "source",
      flowOrder: "source-first",
      flowCardStyle: "plain",
      flowFontStep: 3,
      zoom: AUTO_ZOOM,
    });

    // 向后兼容老存储：缺少 flowOrder / flowCardStyle 时补默认
    localStorage.setItem(
      "pdftr.readerPrefs.v1",
      JSON.stringify({ flowMode: "mono", flowFontStep: 2 }),
    );
    expect(readFullReaderPrefs()).toEqual({
      modeBySlot: {},
      zoom: AUTO_ZOOM,
      flowMode: "mono",
      flowOrder: "target-first",
      flowCardStyle: "card",
      flowFontStep: 2,
    });

    localStorage.setItem(
      "pdftr.readerPrefs.v1",
      JSON.stringify({
        flowMode: "invalid",
        flowOrder: "bad",
        flowCardStyle: "bad",
        flowFontStep: 99,
        modeBySlot: { mobile: "bad" },
      }),
    );
    expect(readFullReaderPrefs()).toEqual({
      modeBySlot: {},
      zoom: AUTO_ZOOM,
      flowMode: "dual",
      flowOrder: "target-first",
      flowCardStyle: "card",
      flowFontStep: 0,
    });
  });
});
