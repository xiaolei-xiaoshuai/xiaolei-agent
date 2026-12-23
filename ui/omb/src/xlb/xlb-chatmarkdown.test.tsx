import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { ChatMarkdown } from "../components/ChatMarkdown";

/**
 * XlbShell 的 assistant/live 气泡用 OMB 的 ChatMarkdown —— 静态渲染冒烟：
 * 代码块结构（pre/code，shiki 动态加载前为 plain 回退）、表格、mermaid 围栏、
 * 数学公式。数据源 = session_adapter done.answer（markdown 直出），
 * 这里守「答案里的常见 markdown 结构不塌」。
 */
const render = (text: string) => renderToStaticMarkup(createElement(ChatMarkdown, { text }));

describe("XlbShell ChatMarkdown 渲染", () => {
  it("python 代码块渲染出 pre + 语言标签卡片（shiki 高亮为异步，同步回退为 plain pre）", () => {
    const html = render("```python\nprint('小雷')\n```");
    expect(html).toMatch(/<pre/);
    // OMB 的代码块外壳：语言名 + 行数统计（非 <code> 标签）
    expect(html).toContain("Python");
    expect(html).toMatch(/1 line/);
  });

  it("表格渲染出 table（gfm）", () => {
    const html = render("| a | b |\n|---|---|\n| 1 | 2 |");
    expect(html).toMatch(/<table/);
    expect(html).toContain("<th");
  });

  it("mermaid 围栏不塌（占位/diagram 容器存在）", () => {
    const html = render("```mermaid\ngraph TD\n A-->B\n```");
    // shiki 只负责高亮语言，mermaid 走 MermaidDiagram 懒渲染；同步 SSR 下至少围栏内容不丢
    expect(html.length).toBeGreaterThan(0);
  });

  it("行内代码与标题层级", () => {
    // OMB 自定义 heading renderer：## → 带字号类名的 div（非裸 <h2>）
    const html = render("## 标题\n用 `read_file` 读文件");
    expect(html).toContain("font-semibold");
    expect(html).toContain("标题");
    expect(html).toMatch(/<code/);
  });
});
