// CommandInput.jsx — 斜杠命令输入 + 可过滤命令面板 (前几轮那套, DOM 键盘事件版)
// 交互: 输入 "/" 弹面板 → 逐字过滤 → ↑↓ 移动高亮 → Enter 回填到输入框 → 继续打参数
//       Escape 关掉面板(不清空输入) → 空格补全后自动收起来 → 无面板时 Enter 直接发送
import React, { useEffect, useMemo, useRef, useState } from "react";
import { api } from "../api";

export default function CommandInput({ onSend, running, busy, placeholder }) {
  const [text, setText] = useState("");
  const [dismissed, setDismissed] = useState(false); // Escape 后临时收起, 改动文本再恢复
  const [selected, setSelected] = useState(0);
  const [commands, setCommands] = useState([]);
  const inputRef = useRef(null);

  useEffect(() => {
    api.commands().then((c) => setCommands(c || [])).catch(() => {});
  }, []);

  const trimmed = text.trimStart();
  const isSlash = trimmed.startsWith("/");
  const query = isSlash ? trimmed.slice(1).split(/\s/)[0].toLowerCase() : "";
  const hasSpaceAfterSlash = isSlash && /\s/.test(trimmed.slice(1));

  // 面板开放条件: 在打斜杠命令、还没到空格、且没被 Escape 收起
  const open = isSlash && !hasSpaceAfterSlash && !dismissed;

  const filtered = useMemo(
    () =>
      open
        ? commands.filter((c) => c.cmd.toLowerCase().includes(query))
        : [],
    [open, commands, query]
  );

  useEffect(() => setSelected(0), [query]); // 过滤变化时重置高亮

  const pick = (cmd) => {
    // 回填: 整条命令进输入框, 光标在尾, 面板随之过滤到该命令(保持"活")
    setText(cmd);
    setDismissed(false);
  };

  const sendNow = () => {
    const msg = text.trim();
    if (!msg || running || busy) return;
    onSend(msg);
    setText("");
    setDismissed(false);
    setSelected(0);
  };

  const onKey = (e) => {
    // 2026-11-01 E 项: 中文输入法组词中的 Enter 是"确认候选"不是"发送"。
    // 旧实现 Enter 无 isComposing 守卫 —— 搜狗/百度输入"搜素百度"时按 Enter
    // 选词, 同一帧又命中发送分支 → 半成品命令直接发出去（网页版现场同坑）。
    // keyCode 229 = 旧版 IE 组词态 Enter 的兼容路径（isComposing 的等价信号）。
    if (e.key === "Enter" && (e.isComposing || e.keyCode === 229)) {
      return;
    }
    if (open && filtered.length) {
      if (e.key === "ArrowDown") {
        e.preventDefault();
        setSelected((i) => (i + 1) % filtered.length);
        return;
      }
      if (e.key === "ArrowUp") {
        e.preventDefault();
        setSelected((i) => (i - 1 + filtered.length) % filtered.length);
        return;
      }
      if (e.key === "Enter") {
        e.preventDefault();
        pick(filtered[selected]?.cmd);
        return;
      }
      if (e.key === "Escape") {
        e.preventDefault();
        setDismissed(true);
        return;
      }
    }
    // 无面板(或已被关掉): 回车发送
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      sendNow();
    }
  };

  return (
    <div className="relative">
      {/* 命令面板 — 悬浮在输入框上方 */}
      {open && filtered.length > 0 && (
        <div className="absolute bottom-full left-0 mb-2 w-full max-w-md rounded-xl border border-[#2a2f42] bg-[#141826] shadow-2xl overflow-hidden z-30">
          <div className="px-3 py-1.5 text-[11px] text-slate-500 border-b border-[#232842]">
            斜杠命令 · ↑↓ 选择 · Enter 回填 · Esc 收起
          </div>
          {filtered.map((c, i) => (
            <button
              key={c.cmd}
              onMouseEnter={() => setSelected(i)}
              onClick={() => pick(c.cmd)}
              className={`w-full text-left px-3 py-2 flex items-center gap-3 ${
                i === selected ? "bg-[#1e2438]" : "hover:bg-[#1a1f31]"
              }`}
            >
              <span
                className={`font-mono text-[13px] w-24 shrink-0 ${
                  i === selected ? "text-[#8ea2ff]" : "text-slate-300"
                }`}
              >
                {c.cmd}
              </span>
              <span className="text-[12px] text-slate-400 flex-1 truncate">{c.desc}</span>
              <span className="text-[10px] text-slate-600 uppercase">{c.category}</span>
            </button>
          ))}
        </div>
      )}

      <div className="flex items-end gap-2">
        <textarea
          ref={inputRef}
          value={text}
          rows={Math.min(5, Math.max(1, text.split("\n").length))}
          placeholder={placeholder || "输入消息, 或 / 调出命令… (Enter 发送)"}
          onChange={(e) => {
            setText(e.target.value);
            setDismissed(false);
          }}
          onKeyDown={onKey}
          className="flex-1 resize-none rounded-xl border border-[#2a2f42] bg-[#12151f] px-3.5 py-2.5 text-[14px] leading-relaxed outline-none focus:border-[#3d4a78] placeholder:text-slate-600"
        />
        <button
          onClick={sendNow}
          disabled={running || busy || !text.trim()}
          className="shrink-0 rounded-xl bg-[#4f5bd5] px-4 py-2.5 text-[14px] font-medium text-white disabled:opacity-40 disabled:cursor-not-allowed hover:bg-[#5d68e0]"
        >
          {running ? "运行中…" : "发送"}
        </button>
      </div>
    </div>
  );
}
