import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterAll, afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import { InlineMathText } from "@/shared/math/inline";
import { captionNoCpLen } from "@/shared/text/flowText";
import { spaceCjkLatin } from "@/shared/text/typeset";

describe("行内公式两侧的富文本样式", () => {
  let host: HTMLDivElement;
  let root: Root;
  beforeAll(() => Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true }));
  afterAll(() => Reflect.deleteProperty(globalThis, "IS_REACT_ACT_ENVIRONMENT"));
  beforeEach(() => {
    host = document.createElement("div");
    root = createRoot(host);
  });
  afterEach(async () => act(async () => root.unmount()));

  it("长英文标识符只在词内斜杠与下划线后插入断行机会", async () => {
    const text = "long_variable/part _private";
    await act(async () => root.render(<InlineMathText text={text} formulas={{}} fallbackUrl={() => ""} />));
    expect(host.querySelectorAll("wbr")).toHaveLength(2);
    expect(host.textContent).toBe(text);
  });

  it("有原图坐标的空公式直接裁图", async () => {
    await act(async () =>
      root.render(
        <InlineMathText
          text="前文<m1/>后文"
          formulas={{ m1: { latex: "", bbox: { x0: 1, y0: 1, x1: 5, y1: 5 } } }}
          fallbackUrl={() => "/synthetic/symbol.png"}
        />,
      ),
    );
    expect(host.querySelector("img")?.getAttribute("src")).toBe("/synthetic/symbol.png");
    expect(host.querySelector(".katex")).toBeNull();
  });

  it("公式后的中文和西文保留粗体，格式结束后普通正文不被加粗", async () => {
    await act(async () =>
      root.render(
        <InlineMathText
          text="<b>前文Before<m1/>后文After</b>普通"
          formulas={{ m1: { latex: "x^2" } }}
          fallbackUrl={() => ""}
        />,
      ),
    );
    expect([...host.querySelectorAll("b")].map((b) => b.textContent)).toEqual(["前文Before", "后文After"]);
    expect(host.querySelectorAll("b .zh")).toHaveLength(2);
    expect(host.querySelectorAll(".math .katex")).toHaveLength(1);
    expect(host.querySelector(".math")?.closest("b")).toBeNull();
    expect(host.textContent?.endsWith("普通")).toBe(true);
  });

  it("跨公式嵌套样式与链接定位仍正确，未知HTML不会生成元素", async () => {
    const activate = vi.fn();
    await act(async () =>
      root.render(
        <InlineMathText
          text="<b><i>开始<m1/>见[12]</i>结束</b><script>合成</script>"
          formulas={{ m1: { latex: "x" } }}
          fallbackUrl={() => ""}
          links={[{ text: "[12]", nth: 0, onActivate: activate }]}
        />,
      ),
    );
    const link = host.querySelector("a");
    expect(link?.textContent).toBe("[12]");
    expect(link?.closest("i")?.closest("b")).not.toBeNull();
    await act(async () => link?.click());
    expect(activate).toHaveBeenCalledTimes(1);
    expect(host.querySelector("script")).toBeNull();
    expect(host.textContent).toContain("<script>合成</script>");
  });

  it("只包裹公式的样式不泄漏到后文，公式裁剪兜底保持可用", async () => {
    await act(async () =>
      root.render(
        <InlineMathText text="<b><m1/></b>普通" formulas={{}} fallbackUrl={(key) => `/synthetic/${key}.png`} />,
      ),
    );
    expect(host.querySelector("img")?.getAttribute("src")).toBe("/synthetic/m1.png");
    expect(host.querySelector("b")).toBeNull();
    expect(host.textContent).toBe("普通");
  });

  it("cpLinks 支持码点区间渲染、保留锚点内空格并拒绝跨公式屏障", async () => {
    const jump = vi.fn();
    const raw = "参见Fig. 1与<m1/>后文[12]";
    const spaced = spaceCjkLatin(raw);
    // 紧凑串: 参见Fig.1与后文[12] (公式屏障在 8 处)
    await act(async () =>
      root.render(
        <InlineMathText
          text={spaced}
          formulas={{ m1: { latex: "x" } }}
          fallbackUrl={() => ""}
          cpLinks={[
            { from_cp: 2, to_cp: 7, onActivate: jump },
            { from_cp: 7, to_cp: 9, href: "https://example.test/blocked" },
            { from_cp: 10, to_cp: 14, href: "https://example.test/ref" },
          ]}
        />,
      ),
    );
    const anchors = [...host.querySelectorAll<HTMLAnchorElement>("a.ref-link")];
    expect(anchors.map((a) => a.textContent)).toEqual(["Fig. 1", "[12]"]);
    expect(anchors[1]?.getAttribute("href")).toBe("https://example.test/ref");
    expect(anchors[1]?.getAttribute("target")).toBe("_blank");
    await act(async () => anchors[0]?.click());
    expect(jump).toHaveBeenCalledTimes(1);
  });

  it("cpLinks 在非 BMP 数学字符代理对与组合符文本中精确切片不断裂", async () => {
    await act(async () =>
      root.render(
        <InlineMathText
          text={"空间 𝔛 与 e\u0301 见 𝔛[1]"}
          formulas={{}}
          fallbackUrl={() => ""}
          cpLinks={[
            { from_cp: 2, to_cp: 3, href: "https://example.test/sym" },
            { from_cp: 7, to_cp: 11, href: "https://example.test/ref" },
          ]}
        />,
      ),
    );
    expect([...host.querySelectorAll("a.ref-link")].map((a) => a.textContent)).toEqual(["𝔛", "𝔛[1]"]);
  });

  it("captionNoCpLen 与 cpLinks 单趟渲染图注编号加粗与正文链接且零偏移", async () => {
    const raw = "图 4. 参见 Fig. 1 与 <m1/> 后文";
    // 紧凑串: 图4.参见Fig.1与后文，编号 "图4." 占 3 个码点，"Fig.1" 在 [5, 10)
    await act(async () =>
      root.render(
        <InlineMathText
          text={raw}
          formulas={{ m1: { latex: "y" } }}
          fallbackUrl={() => ""}
          captionNoCpLen={captionNoCpLen(raw)}
          cpLinks={[{ from_cp: 5, to_cp: 10, href: "https://example.test/fig1" }]}
          highlight="Fig. 1"
        />,
      ),
    );
    expect([...host.querySelectorAll("span.no")].map((el) => el.textContent)).toEqual(["图 4."]);
    const link = host.querySelector("a.ref-link");
    expect(link?.textContent).toBe("Fig. 1");
    expect(link?.querySelector("mark.term-highlight")?.textContent).toBe("Fig. 1");
  });

  it("图注编号跨标签或与链接重叠时不产生嵌套链接", async () => {
    const raw = "<i>Fig.</i> 1a: 见 [3]";
    // 紧凑串: Fig.1a:见[3]，编号 "Fig.1a:" 占 7 个码点，"[3]" 在 [8, 11)
    await act(async () =>
      root.render(
        <InlineMathText
          text={raw}
          formulas={{}}
          fallbackUrl={() => ""}
          captionNoCpLen={captionNoCpLen(raw)}
          cpLinks={[
            { from_cp: 4, to_cp: 6, href: "https://example.test/cap" },
            { from_cp: 8, to_cp: 11, href: "https://example.test/ref" },
          ]}
        />,
      ),
    );
    expect([...host.querySelectorAll("span.no")].map((el) => el.textContent)).toEqual(["Fig.", "1a", ":"]);
    const anchors = [...host.querySelectorAll<HTMLAnchorElement>("a.ref-link")];
    expect(anchors.map((a) => a.textContent)).toEqual(["1a", "[3]"]);
    expect(anchors[0]?.querySelector("span.no")?.textContent).toBe("1a");
    expect(host.querySelector("a a")).toBeNull();
  });
});
