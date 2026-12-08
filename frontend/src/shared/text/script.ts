/**
 * 按文字种类切分：中文（汉字、全角标点、中文引号与破折号、省略号）用中文字体，其余用西文字体。
 * 与后端 rendering/fonts.py 的 CJK_RUN 一致，网页与导出 PDF 的字体分配相同。
 */
const CJK_RUN =
  /[\u2018\u2019\u201c\u201d\u2014\u2026\u3000-\u303f\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uff00-\uffef]+/g;

export interface ScriptRun {
  text: string;
  cjk: boolean;
}

export function splitScript(text: string): ScriptRun[] {
  const out: ScriptRun[] = [];
  let last = 0;
  for (const m of text.matchAll(CJK_RUN)) {
    if (m.index > last) out.push({ text: text.slice(last, m.index), cjk: false });
    out.push({ text: m[0], cjk: true });
    last = m.index + m[0].length;
  }
  if (last < text.length) out.push({ text: text.slice(last), cjk: false });
  return out;
}

/**
 * flow-text-v1 统一空白字符类（Python str.isspace() 与 JS \s 的精确全并集，共 30 个码点）。
 * 用于双端一致的紧凑可见码点流与图表编号前缀匹配。
 */
export const FLOW_WHITESPACE_CLASS =
  "\\u0009-\\u000D\\u001C-\\u0020\\u0085\\u00A0\\u1680\\u2000-\\u200A\\u2028\\u2029\\u202F\\u205F\\u3000\\uFEFF";

const CAPTION_W = `[${FLOW_WHITESPACE_CLASS}]`;
const CAPTION_D = "[0-9\\uFF10-\\uFF19]";
const CAPTION_SEP = "[.\\uFF0E\\-\\u2013]";
const CAPTION_ZH = "(?:附图|附表|算法|方案|图|表)";
const CAPTION_EN =
  "(?:[Ff][Ii][Gg](?:[Uu][Rr][Ee])?|[Tt][Aa][Bb](?:[Ll][Ee])?|[Aa][Ll][Gg](?:[Oo][Rr][Ii][Tt][Hh][Mm])?|[Ss][Cc][Hh][Ee][Mm][Ee])";
const CAPTION_A = `(?:[A-Za-z]${CAPTION_SEP}?)?${CAPTION_D}+(?:${CAPTION_SEP}${CAPTION_D}+)*(?:[A-Za-z]|\\([A-Za-z]\\)|（[A-Za-z]）)?`;
const CAPTION_R = "(?=[IVXLCDM])M{0,3}(?:CM|CD|D?C{0,3})(?:XC|XL|L?X{0,3})(?:IX|IV|V?I{0,3})";

/**
 * 图表标题开头的编号（中英文图/表/算法/方案 + 阿拉伯或大写罗马编号），按 GB/T 7713.2 用黑体。
 * 双端零 lookbehind 共享正则：不加 i 标志，确保小写英文单词不会被误判为罗马数字。
 */
export const CAPTION_NO = new RegExp(
  `^${CAPTION_W}*(?:${CAPTION_ZH}${CAPTION_W}*|${CAPTION_EN}(?:[.\\uFF0E]${CAPTION_W}*|${CAPTION_W}+|(?=(?:[A-Za-z]${CAPTION_SEP}?)?${CAPTION_D})))(?:${CAPTION_A}|${CAPTION_R})(?![A-Za-z0-9\\uFF10-\\uFF19_]|${CAPTION_SEP}${CAPTION_D})[.:：\\uFF0E。]?`,
  "u",
);

export function splitCaptionNo(text: string): [string, string] {
  const m = CAPTION_NO.exec(text);
  return m ? [m[0], text.slice(m[0].length)] : ["", text];
}
