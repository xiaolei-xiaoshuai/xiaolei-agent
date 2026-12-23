"""外层循环跨会话续接 — 基于 JSONL 账本（Hermes 模式）。

把外层循环的运行状态（迭代数、待办任务、触发条件、退出原因、done 标记等）
持久化为 kind="outer_loop" JSONL 条目，并支持 -c/--continue 跨会话续接。

持久化格式：
  kind="outer_loop"，meta 里带 loop_id / iteration / tasks / conditions /
  exit_reason / done / max_iterations / _stuck（卡死计数，字符串键兼容 JSON）
  / watch（是否为事件触发型循环，见 cli/loop_trigger.py）。

读路径：
  - load_loop_state(loop_id, user_id)：按 loop_id 取最新一条状态；
  - list_loops(user_id)：列出用户全部循环（各 loop_id 保留最新一条）；
  - resume_loop(loop_id, user_id, new_session_id)：跨会话续接，返回可用于
    初始化 LoopManager 的参数字典（保留旧迭代/待办/条件，标记 resumed）。

账本条目本身的 session_id 字段记录状态首次落盘的会话；resume_loop
会把 new_session_id 绑定到返回的初始化参数里，让新会话接着旧断点干。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Optional

import core.memory.conversation_ledger as _cl

KIND = "outer_loop"

# recent() 默认只取最新 20 条；扫描一个用户的全部外层循环条目时给一个足够大的
# 上限，避免把较早的循环截掉。
_SCAN_LIMIT = 10000


def _entry_content(state: Dict[str, Any]) -> str:
    """把状态压成人类可读的一行，存进账本的 content 字段。"""
    parts = [
        f"loop_id={state.get('loop_id', '')}",
        f"iteration={int(state.get('iteration', 0) or 0)}",
        f"done={bool(state.get('done', False))}",
        f"exit_reason={state.get('exit_reason', '')}",
    ]
    tasks = state.get("tasks") or []
    if tasks:
        parts.append("tasks=" + ", ".join(str(t) for t in tasks))
    conditions = state.get("conditions") or []
    if conditions:
        parts.append("conditions=" + ", ".join(str(c) for c in conditions))
    return "外层循环状态 · " + "  │  ".join(parts)


def _stuck_to_json(stuck: Any) -> Dict[str, int]:
    """卡死计数 dict[int,int] → JSON 友好的 dict[str,int]。"""
    out: Dict[str, int] = {}
    for k, v in dict(stuck or {}).items():
        try:
            out[str(int(k))] = int(v)
        except (TypeError, ValueError):
            continue
    return out


def _stuck_from_json(stuck: Any) -> Dict[int, int]:
    """JSON 里的 dict[str,int] → LoopManager 用的 dict[int,int]；旧账本无该键 → {}。"""
    out: Dict[int, int] = {}
    for k, v in dict(stuck or {}).items():
        try:
            out[int(k)] = int(v)
        except (TypeError, ValueError):
            continue
    return out


def _meta_from_state(state: Dict[str, Any]) -> Dict[str, Any]:
    """构造 kind="outer_loop" 条目的 meta 字段。"""
    return {
        "loop_id": str(state.get("loop_id", "")),
        "iteration": int(state.get("iteration", 0) or 0),
        "tasks": list(state.get("tasks") or []),
        "conditions": list(state.get("conditions") or []),
        "process_constraints": list(state.get("process_constraints") or []),
        "exit_reason": str(state.get("exit_reason", "")),
        "done": bool(state.get("done", False)),
        "max_iterations": int(state.get("max_iterations", 0) or 0),
        "_stuck": _stuck_to_json(state.get("_stuck") or state.get("stuck") or {}),
        "watch": bool(state.get("watch", False)),
    }


def _state_from_entry(entry: Dict[str, Any]) -> Dict[str, Any]:
    """从账本条目还原外层循环状态字典。"""
    meta = entry.get("meta") or {}
    return {
        "loop_id": str(meta.get("loop_id", "")),
        "session_id": str(entry.get("session_id", "")),
        "iteration": int(meta.get("iteration", 0) or 0),
        "tasks": list(meta.get("tasks") or []),
        "conditions": list(meta.get("conditions") or []),
        "process_constraints": list(meta.get("process_constraints") or []),
        # 2026-11-29 (D 组第 5 坑): 最近一次重驱的用户回复正文（旧账本缺键 → ""）
        "latest_user_reply": str(meta.get("latest_user_reply", "") or ""),
        "exit_reason": str(meta.get("exit_reason", "")),
        "done": bool(meta.get("done", False)),
        "max_iterations": int(meta.get("max_iterations", 0) or 0),
        "_stuck": _stuck_from_json(meta.get("_stuck") or meta.get("stuck")),
        "watch": bool(meta.get("watch", False)),
        "saved_at": str(entry.get("ts", "")),
        "content": str(entry.get("content", "")),
    }


def _all_loop_entries(user_id: str) -> List[Dict[str, Any]]:
    """返回用户全部 kind="outer_loop" 账本条目（按时间正序）。"""
    out: List[Dict[str, Any]] = []
    for e in _cl.recent(user_id, limit=_SCAN_LIMIT):
        if e.get("kind") == KIND:
            out.append(e)
    return out


def save_loop_state(loop_id: str, user_id: str, session_id: str,
                    state: Dict[str, Any]) -> None:
    """把外层循环状态持久化为 kind="outer_loop" JSONL 条目。

    状态里的 loop_id / session_id 会被强制覆盖为调用方传入的值，确保
    索引键与账本条目一致；saved_at 记录写入时刻。
    """
    state = dict(state or {})
    state["loop_id"] = loop_id
    state["session_id"] = session_id
    state["saved_at"] = state.get("saved_at") or datetime.now().isoformat(timespec="seconds")

    _cl.append_entry(
        user_id=user_id,
        session_id=session_id,
        role="system",
        content=_entry_content(state),
        task=str(state.get("task", ""))[:200],
        kind=KIND,
        meta=_meta_from_state(state),
    )


def load_loop_state(loop_id: str, user_id: str) -> Optional[Dict[str, Any]]:
    """从账本加载最新的外层循环状态。

    同一个 loop_id 可能在多个会话/多条条目里出现，返回 ts 最新的一条；
    没有匹配条目时返回 None。
    """
    latest: Optional[Dict[str, Any]] = None
    latest_ts = ""
    for e in _all_loop_entries(user_id):
        meta = e.get("meta") or {}
        if str(meta.get("loop_id", "")) != str(loop_id):
            continue
        ts = str(e.get("ts", "") or "")
        # 条目按写入顺序（时间正序）迭代：相同秒内多次写入时，取最后写的那条；
        # 否则取 ts 最大的一条（最新）。
        if ts >= latest_ts:
            latest_ts = ts
            latest = _state_from_entry(e)
    return latest


def list_loops(user_id: str) -> List[Dict[str, Any]]:
    """列出用户的所有外层循环。

    每个 loop_id 只保留最新一条状态，条目含
    loop_id / session_id / iteration / exit_reason / done / watch，按 saved_at 从新到旧排序。
    """
    loops: Dict[str, Dict[str, Any]] = {}
    for e in _all_loop_entries(user_id):
        meta = e.get("meta") or {}
        lid = str(meta.get("loop_id", ""))
        if not lid:
            continue
        ts = str(e.get("ts", "") or "")
        cur: Dict[str, Any] = {
            "loop_id": lid,
            "session_id": str(e.get("session_id", "")),
            "iteration": int(meta.get("iteration", 0) or 0),
            "exit_reason": str(meta.get("exit_reason", "")),
            "done": bool(meta.get("done", False)),
            "watch": bool(meta.get("watch", False)),
            "saved_at": ts,
        }
        existing = loops.get(lid)
        if existing is None or ts >= str(existing.get("saved_at", "")):
            loops[lid] = cur
    return sorted(loops.values(),
                  key=lambda d: str(d.get("saved_at", "")),
                  reverse=True)


def resume_loop(loop_id: str, user_id: str,
                new_session_id: str) -> Optional[Dict[str, Any]]:
    """跨会话续接：加载旧状态，返回可继续的 LoopManager 初始化参数。

    返回的字典可直接用于构造新会话里的 LoopManager：保留旧迭代数、待办
    任务、触发条件、最大迭代数，并把 session_id 绑定到 new_session_id，
    额外标记 resumed=True 与 resumed_from_session（旧会话），供上层决策
    是否需要从头重做还是只补缺。
    """
    old = load_loop_state(loop_id, user_id)
    if not old:
        return None
    return {
        "loop_id": old["loop_id"],
        "user_id": user_id,
        "session_id": new_session_id,
        "iteration": old.get("iteration", 0),
        "tasks": old.get("tasks", []),
        "conditions": old.get("conditions", []),
        "exit_reason": old.get("exit_reason", ""),
        "done": old.get("done", False),
        "max_iterations": old.get("max_iterations", 0),
        "_stuck": old.get("_stuck", {}),   # dict[int,int]：卡死计数跨会话恢复
        "watch": old.get("watch", False),  # 是否事件触发型循环
        "resumed": True,
        "resumed_from_session": old.get("session_id", ""),
        "saved_at": old.get("saved_at", ""),
    }


def list_pending_loops(user_id: str, watch_only: bool = True) -> List[Dict[str, Any]]:
    """列出未完成的循环（done==False），供启动续接/事件触发裁决。

    list_loops 已按 loop_id 取最新状态；这里过滤 done==False。
    watch_only=True（默认）时只返回事件触发型（watch==True）循环——
    启动自动续接只认 /loop 注册的循环，不碰 /goal 一次性自检。
    返回按 saved_at 从新到旧排序。
    """
    out: List[Dict[str, Any]] = []
    for lp in list_loops(user_id):
        if lp.get("done"):
            continue
        if watch_only and not lp.get("watch", False):
            continue
        out.append(lp)
    return out
