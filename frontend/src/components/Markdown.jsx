// Markdown.jsx — 助手消息渲染: Markdown + 带语言标签的可复制代码块
// 这是"高级感"核心: 裸 text 变终端感。代码块有 语言徽章 + 复制按钮 + 深色 monospace。
import React, { useState } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";

function CodeBlock({ language, children }) {
  const [copied, setCopied] = useState(false);
  const code = String(children).replace(/\n$/, "");
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(code);
      setCopied(true);
      setTimeout(() => setCopied(false), 1200);
    } catch (_) {
      /* clipboard 不可用时静默 */
    }
  };
  return (
    <div className="my-2 overflow-hidden rounded-lg border border-[#262c40] bg-[#0a0c12]">
      <div className="flex items-center justify-between px-3 py-1.5 border-b border-[#1c2130] bg-[#12151f]">
        <span className="text-[11px] font-mono text-slate-500 uppercase">
          {language || "text"}
        </span>
        <button
          onClick={copy}
          className="text-[11px] text-slate-400 hover:text-slate-100 transition-colors"
        >
          {copied ? "✓ 已复制" : "复制"}
        </button>
      </div>
      <pre className="px-3 py-2.5 text-[12.5px] leading-relaxed text-[#d7dcef] overflow-x-auto">
        <code>{code}</code>
      </pre>
    </div>
  );
}

export default function Markdown({ text }) {
  if (!text) return null;
  return (
    <div className="md">
      <ReactMarkdown
        remarkPlugins={[remarkGfm]}
        components={{
          code({ className, children, ...rest }) {
            const inline = !String(children).includes("\n");
            if (inline)
              return (
                <code className="rounded bg-[#1c2130] px-1.5 py-0.5 text-[0.88em] text-[#a7b4e8] font-mono">
                  {children}
                </code>
              );
            const lang = /language-(\w+)/.exec(className || "")?.[1];
            return <CodeBlock language={lang}>{children}</CodeBlock>;
          },
          pre({ children }) {
            return <>{children}</>;
          },
          a({ href, children }) {
            return (
              <a href={href} target="_blank" rel="noreferrer" className="text-[#8ea2ff] underline">
                {children}
              </a>
            );
          },
        }}
      >
        {text}
      </ReactMarkdown>
    </div>
  );
}
