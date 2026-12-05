/**
 * 使用指南：简洁明朗地说明直接翻译/自备模型、阅读校对、图表公式与隐私期限。
 */
import { useQuery } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { Link } from "react-router";

import { TermsModal } from "@/features/legal/TermsModal";
import { api } from "@/shared/api/client";

const SECTIONS = [
  ["start", "快速开始"],
  ["upload", "上传与排队"],
  ["read", "双栏阅读与护眼"],
  ["media", "图表与公式"],
  ["edit", "逐段校对与术语"],
  ["download", "导出 PDF"],
  ["privacy", "保留期限与隐私"],
  ["faq", "常见问题"],
] as const;

export function GuidePage() {
  const { data: config } = useQuery({
    queryKey: ["config"],
    queryFn: api.config,
  });
  const [termsOpen, setTermsOpen] = useState(false);

  useEffect(() => {
    document.title = "使用指南";
  }, []);

  return (
    <main className="guide">
      <nav className="guide-nav" aria-label="指南目录">
        <strong>使用指南</strong>
        <ol>
          {SECTIONS.map(([id, title]) => (
            <li key={id}>
              <a href={`#${id}`}>{title}</a>
            </li>
          ))}
        </ol>
      </nav>

      <article className="guide-body">
        <h1>使用指南</h1>
        <p className="lead">上传英文论文 PDF，按原版式对照阅读中文译文，支持逐段校对、图表与公式复制及双语导出。</p>

        <section id="start">
          <h2>快速开始</h2>
          <ul>
            <li>
              <strong>直接翻译</strong>：本站开放内置通道时无需填写 API Key，上传公开论文即可体验。
            </li>
            <li>
              <strong>推荐使用自备模型</strong>。点击右上角“设置”接入 DeepSeek 即可使用，也兼容 OpenAI 和 Anthropic
              接口。翻译效果更好，可在站点页数上限内翻译整篇论文。API Key 仅保存在当前浏览器。
            </li>
            <li>
              <strong>解析服务</strong>：默认使用云端 MinerU 识别公式、图表与多栏版面；本站已提供共享解析额度时无需再填
              MinerU Token。
            </li>
            <li>
              <strong>先看效果</strong>：首页左侧双页预览卡支持直接点开真实示例论文，先体验阅读与复制功能。
            </li>
          </ul>
        </section>

        <section id="upload">
          <h2>上传与排队</h2>
          <ul>
            <li>首页可拖入或批量选择最多 10 篇 PDF，原生电子版与扫描版均支持；选单篇时可指定页码范围（如 <code>1-10, 15</code>）。</li>
            <li>自备模型在提交前展示费用与用时预估；未全部翻译的文档可在阅读器顶栏继续“补翻其余页”。</li>
            <li>支持随时取消，失败或取消后点击重试会从中断阶段继续，已完成部分复用缓存，不重复计费。</li>
          </ul>
        </section>

        <section id="read">
          <h2>双栏阅读与护眼</h2>
          <ul>
            <li>
              <strong>视图与对齐</strong>：支持“对照”（原文与译文并排）、“只看译文”与“只看原文”；悬停或选中译文段落可联动高亮原文位置。
            </li>
            <li>
              <strong>三档护眼与深色</strong>：顶栏“显示与设置”提供<strong>原白纸 / 柔灰纸 / 护眼绿</strong>三档浅色纸面、深色模式与暗夜护眼背景，支持切换清晰黑体或印刷宋体，也可调整译文在左或右。
            </li>
            <li>
              <strong>导航与检索</strong>：支持左侧章节目录跳转、页码定位、中英全文搜索，以及文内引用和超链接直接点击；关闭后再次打开自动回到上次阅读位置。
            </li>
          </ul>
        </section>

        <section id="media">
          <h2>图表与公式</h2>
          <ul>
            <li>
              <strong>图表外置操作</strong>：将鼠标移至论文插图或表格上时，复制与保存按钮会轻量浮现在图框外侧（不遮挡图表内容），支持一键复制高清图到剪贴板或下载
              PNG。
            </li>
            <li>
              <strong>行内与独立公式</strong>：按原位置重渲；点击任意公式可直接复制 LaTeX 源码或高清图片，也支持在编辑抽屉内微调。
            </li>
          </ul>
        </section>

        <section id="edit">
          <h2>逐段校对与术语</h2>
          <ul>
            <li>
              <strong>轻聚焦再编辑</strong>：纯阅读时单击译文段仅作聚焦提示，点击浮动“校对译文”或“定位问题段落”才打开右侧编辑抽屉，保持页面排版稳定。
            </li>
            <li>
              <strong>精修、重翻与撤回</strong>：编辑时公式占位符（如 <code>&lt;m1/&gt;</code>）与格式标记会实时校验；支持修改后保存、AI
              单段重翻/按指令精修，并在“修改记录”中随时对照前后差异或按步撤回。
            </li>
            <li>
              <strong>术语统一</strong>：在顶部“术语库”可管理个人术语（优先于自动抽取与公共词库），阅读器“术语”面板可排查未按推荐译法翻译的段落并批量重翻。
            </li>
            <li>
              <span className="swatch untranslated" aria-hidden="true" />
              灰色虚线提示该段暂未生成译文，
              <span className="swatch overflow" aria-hidden="true" />
              橙色点线提示译文篇幅超出原栏框。
            </li>
          </ul>
        </section>

        <section id="download">
          <h2>导出 PDF</h2>
          <ul>
            <li>翻译完成后点击顶栏“下载 PDF”，或从首页任务卡片直接导出“中文版”或“双语对照版”（左右侧按当前设置生成）。</li>
            <li>导出的 PDF 完整保留你的手动修改、重排字体与原文超链接，并支持下载中断后断点续传。</li>
          </ul>
        </section>

        <section id="privacy">
          <h2>保留期限与隐私</h2>
          <ul>
            <li>原文、译文与导出缓存默认在服务器保留 24 小时，到期后每 10 分钟巡检自动清理，请及时下载保存本地。</li>
            <li>你的 API Key、MinerU Token、自定义术语库、历史任务索引与阅读位置均只保存在当前浏览器本地。</li>
            <li>
              上传的 PDF 需发送至云端版面解析与翻译接口，<strong>请勿上传涉密或包含敏感个人隐私的文档</strong>；详细条款与数据处理边界请阅读{" "}
              <button type="button" className="link" onClick={() => setTermsOpen(true)}>
                《服务条款与隐私说明》
              </button>
              。
            </li>
          </ul>
        </section>

        <section id="faq">
          <h2>常见问题</h2>
          <dl>
            <dt>直接翻译与自备模型有什么区别？</dt>
            <dd>
              本工具本身不收费。直接翻译免填 Key，适合浏览公开论文。自备模型建议接入 DeepSeek，也兼容 OpenAI 和 Anthropic
              接口，翻译效果更好，且不受直译通道的额外页数限制。单篇 PDF 须符合站点上传页数上限。
            </dd>
            <dt>解析或个别段落失败怎么办？</dt>
            <dd>可先检查网络或个人 Key 状态后点击重试（已完成的阶段和译文不会重复计费），或在阅读器中定位问题段落单独重翻、手动补全。</dd>
            <dt>如何自行部署？</dt>
            <dd>
              项目以 AGPL-3.0 开源，部署步骤与环境变量说明见{" "}
              <a href="https://github.com/weandy/pdf-translator" target="_blank" rel="noreferrer">
                GitHub 源代码仓库
              </a>
              。
            </dd>
          </dl>
        </section>

        <p className="guide-back">
          <Link to="/">回到首页开始翻译</Link>
        </p>
      </article>

      {termsOpen && <TermsModal config={config} onClose={() => setTermsOpen(false)} />}
    </main>
  );
}
