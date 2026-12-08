(() => {
  "use strict";

  const body = document.body;
  const root = document.documentElement;
  const toolbar = document.querySelector(".toolbar");
  if ("ResizeObserver" in window) {
    new ResizeObserver(() => {
      root.style.setProperty("--toolbar-height", toolbar.offsetHeight + "px");
    }).observe(toolbar);
  }

  const tocToggle = document.getElementById("toc-toggle");
  if (tocToggle) {
    tocToggle.addEventListener("click", () => {
      const collapsed = body.classList.toggle("toc-collapsed");
      tocToggle.setAttribute("aria-expanded", String(!collapsed));
    });
  }

  const viewButtons = document.querySelectorAll(".view-options button");
  for (const button of viewButtons) {
    button.addEventListener("click", () => {
      body.dataset.view = button.dataset.view;
      for (const peer of viewButtons) {
        peer.setAttribute("aria-pressed", String(peer === button));
      }
    });
  }
  const orderToggle = document.getElementById("order-toggle");
  if (orderToggle) {
    orderToggle.addEventListener("click", () => {
      const sourceFirst = body.dataset.order === "target";
      body.dataset.order = sourceFirst ? "source" : "target";
      orderToggle.textContent = sourceFirst ? "原文在上 ⇅" : "译文在上 ⇅";
    });
  }
  for (const control of document.querySelectorAll("[data-setting]")) {
    control.addEventListener("change", () => {
      const setting = control.dataset.setting;
      (setting === "compare" ? body : root).dataset[setting] = control.value;
    });
  }

  for (const group of document.querySelectorAll(".ref-group")) {
    const input = group.querySelector("input");
    const items = group.querySelectorAll(".ref-list > li");
    const badge = group.querySelector(".count-badge");
    const empty = group.querySelector(".ref-empty");
    input.addEventListener("input", () => {
      const query = input.value.trim().toLocaleLowerCase();
      let matched = 0;
      for (const item of items) {
        const sides = Array.from(item.querySelectorAll(".target, .source"), (side) => side.textContent);
        item.hidden = !sides.join(" ").toLocaleLowerCase().includes(query);
        if (!item.hidden) matched += 1;
      }
      badge.textContent = query ? `${matched} / ${items.length} 条` : `${items.length} 条`;
      empty.hidden = matched !== 0;
    });
  }

  function openAnchor(fragment) {
    let target;
    try {
      target = document.getElementById(decodeURIComponent(fragment.slice(1)));
    } catch {
      return null;
    }
    const group = target?.closest(".ref-group");
    if (group) {
      group.open = true;
      if (target.closest(".ref-list > li")?.hidden) {
        const filter = group.querySelector("input");
        filter.value = "";
        filter.dispatchEvent(new Event("input"));
      }
    }
    return target;
  }

  const jump = document.getElementById("chapter-jump");
  jump?.addEventListener("change", () => {
    if (!jump.value) return;
    if (location.hash === jump.value) openAnchor(jump.value)?.scrollIntoView();
    else location.hash = jump.value;
  });
  const followHash = () => openAnchor(location.hash)?.scrollIntoView();
  window.addEventListener("hashchange", followHash);
  if (location.hash) followHash();

  const lightbox = document.getElementById("lightbox");
  const enlarged = lightbox.querySelector("img");
  document.getElementById("close-lightbox").addEventListener("click", () => lightbox.close());
  lightbox.addEventListener("click", (event) => {
    if (event.target === lightbox) lightbox.close();
  });
  lightbox.addEventListener("close", () => enlarged.removeAttribute("src"));

  async function copyText(text) {
    try {
      if (navigator.clipboard) {
        await navigator.clipboard.writeText(text);
        return true;
      }
    } catch {
      // 本地文件上的剪贴板权限取决于浏览器，尝试通过选区复制。
    }
    const previousFocus = document.activeElement;
    const buffer = document.createElement("textarea");
    buffer.value = text;
    buffer.readOnly = true;
    buffer.className = "clipboard-buffer";
    body.append(buffer);
    buffer.select();
    try {
      return document.execCommand("copy");
    } catch {
      return false;
    } finally {
      buffer.remove();
      previousFocus?.focus();
    }
  }

  const feedback = document.getElementById("copy-status");
  let feedbackTimer;
  document.addEventListener("click", async (event) => {
    if (!(event.target instanceof Element)) return;
    const link = event.target.closest('a[href^="#"]');
    if (link) openAnchor(link.hash);

    const button = event.target.closest("button");
    if (!button) return;
    if (button.classList.contains("reveal-source")) {
      const expanded = button.closest(".paired").toggleAttribute("data-source-open");
      button.setAttribute("aria-expanded", String(expanded));
      button.textContent = expanded ? "收起原文" : "展开原文";
    } else if (button.classList.contains("zoom")) {
      const image = button.querySelector("img");
      enlarged.src = image.src;
      enlarged.alt = image.alt;
      lightbox.showModal();
    } else if (button.hasAttribute("data-latex") || button.hasAttribute("data-copy-code")) {
      const text = button.dataset.latex ?? button.closest(".code-block").querySelector("code").textContent;
      feedback.textContent = (await copyText(text)) ? "已复制" : "复制失败";
      clearTimeout(feedbackTimer);
      feedbackTimer = setTimeout(() => { feedback.textContent = ""; }, 2000);
    }
  });
})();
