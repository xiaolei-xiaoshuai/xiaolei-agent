// SessionList.jsx — 左侧会话列表 + 新建(普通/自动审批) + 删除
import React from "react";

export default function SessionList({ sessions, currentId, onPick, onNew, onNewAuto, onDelete }) {
  return (
    <aside className="w-64 shrink-0 border-r border-[#1c2130] bg-[#0e1119] flex flex-col">
      <div className="p-3 border-b border-[#1c2130]">
        <h1 className="text-[15px] font-semibold text-slate-200">小雷 Web Agent</h1>
        <p className="text-[11px] text-slate-500 mt-0.5">Agnes 引擎 · SSE 流式 · 审批门</p>
      </div>

      <div className="flex gap-2 p-3">
        <button
          onClick={onNew}
          className="flex-1 rounded-lg bg-[#1a1f31] px-2 py-2 text-[12px] text-slate-300 hover:bg-[#20263c]"
        >
          + 新会话
        </button>
        <button
          onClick={onNewAuto}
          title="新会话 + 自动批准所有工具(危险)"
          className="flex-1 rounded-lg bg-[#2a1f1f] px-2 py-2 text-[12px] text-amber-300 hover:bg-[#3a2626]"
        >
          + 自动审批
        </button>
      </div>

      <div className="flex-1 overflow-y-auto px-2 pb-2 space-y-1">
        {sessions.length === 0 && (
          <div className="text-[12px] text-slate-600 px-2 py-4 text-center">暂无会话</div>
        )}
        {sessions.map((s) => (
          <div
            key={s.id}
            onClick={() => onPick(s.id)}
            className={`group relative rounded-lg px-3 py-2 cursor-pointer ${
              s.id === currentId ? "bg-[#1e2438]" : "hover:bg-[#161b29]"
            }`}
          >
            <div className="text-[13px] text-slate-200 truncate pr-5">
              {s.status === "running" ? (
                <span className="text-[#8ea2ff]">● 运行中 · </span>
              ) : (
                <span className="text-slate-600">○ </span>
              )}
              {s.title || s.id}
            </div>
            <div className="text-[10px] text-slate-500 mt-0.5">
              {s.turns} 轮 · {s.model || "agnes"}
              {s.forked_from ? ` · 分叉自 ${s.forked_from}` : ""}
            </div>
            <button
              onClick={(e) => {
                e.stopPropagation();
                onDelete(s.id);
              }}
              className="absolute right-2 top-1/2 -translate-y-1/2 text-slate-600 hover:text-rose-400 opacity-0 group-hover:opacity-100"
              title="删除会话"
            >
              ×
            </button>
          </div>
        ))}
      </div>
    </aside>
  );
}
