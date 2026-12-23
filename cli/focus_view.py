"""FocusView — 执行期「看子代理」窗口的内容渲染 (2026-10-30)。

与 `/agent enter` (切会话) 的分工:
  - `enter` = **切** —— 换 session, 命令要排队到本轮结束;
  - 本模块 = **看** —— 纯显示层, 执行期随时可开 (TUI 事件循环独立于 dispatch)。

红线 (与 stream_view / tui_chrome 同一条):
  渲染路径**只读内存快照** —— `bus.agents()` / `bus.drain_recent()` 都是纯内存,
  不查库、不读盘、不跑子进程、不起线程。0.3s 刷新走 `pt_app._fleet_watch_loop`。

数据面:
  - `bus.drain_recent(limit, sid)` 非破坏性、live、环形 1000 条 (events.py:377);
  - 工具起止按工具名配对 (TOOL_END 不带 args_summary, 回补同工具名最近一次 START)。

输出: 带 SGR 的纯文本行 —— 落进 `LogBuffer` 后由现成的 ANSI 解析器转样式段。
"""
from __future__ import annotations

import time
import unicodedata
from typing import Any, Dict, List, Optional, Tuple

_DIM = "\033[2m"
_END = "\033[0m"
_GREEN = "\033[32m"
_RED = "\033[31m"
_YELLOW = "\033[33m"
_CYAN = "\033[36m"
_PURPLE = "\033[35m"

_MAX_EVENTS = 400        # 只取最近这么多条 (环形 1000, 留余量)
_SAY_INDENT = "     "


# ── 宽度 (与 fleet_view._dw / stream_view._dw 同口径) ─────────────────

def _wide(ch: str) -> bool:
    try:
        return unicodedata.east_asian_width(ch) in ("F", "W")
    except Exception:
        return False


def _dw(text: str) -> int:
    return sum(2 if _wide(ch) else 1 for ch in str(text or ""))


def _trunc(text: str, cols: int) -> str:
    if cols <= 0:
        return ""
    if _dw(text) <= cols:
        return str(text)
    out, w = "", 0
    for ch in str(text):
        cw = 2 if _wide(ch) else 1
        if w + cw > cols - 1:
            return out + "…"
        out += ch
        w += cw
    return out


def _wrap(text: str, cols: int) -> List[str]:
    """按显示列宽折行 (CJK 感知)。纯函数。"""
    cols = max(8, cols)
    out: List[str] = []
    cur, w = "", 0
    for ch in str(text or ""):
        if ch == "\n":
            out.append(cur)
            cur, w = "", 0
            continue
        cw = 2 if _wide(ch) else 1
        if w + cw > cols:
            out.append(cur)
            cur, w = "", 0
        cur += ch
        w += cw
    if cur:
        out.append(cur)
    return out or [""]


def _hk(ts: float) -> str:
    try:
        return time.strftime("%H:%M:%S", time.localtime(float(ts)))
    except Exception:
        return "--:--:--"


# ── 数据面 (只读, 失败一律降级为空) ──────────────────────────────────

def _card(bus, sid: str) -> Dict[str, Any]:
    try:
        for c in bus.agents():
            if str(c.get("sid", "")) == sid:
                return dict(c)
    except Exception:
        pass
    return {}


def _events(bus, sid: str) -> List[Any]:
    try:
        return list(bus.drain_recent(_MAX_EVENTS, sid))
    except Exception:
        return []


def agent_name(bus, sid: str) -> str:
    """窗口标题用短名 — 任务切片优先, 退回 label / sid 前 8 位。"""
    card = _card(bus, sid)
    task = " ".join(str(card.get("task", "") or "").split())
    if task:
        for sep in ("，", "。", "；", ";", ",", "·", "：", ":", "（", "(", "\n"):
            i = task.find(sep)
            if 0 < i < 60:
                task = task[:i]
                break
        if task.strip():
            return _trunc(task.strip(), 18)
    label = str(card.get("label", "") or "").strip()
    return label or (sid[:8] if sid else "sub")


def focus_title(bus, sid: str) -> str:
    """底栏 / 分隔线一句话: `⛨ 看 分析models · running`。"""
    card = _card(bus, sid)
    state = str(card.get("state", "") or "").strip()
    name = agent_name(bus, sid)
    return f"⛨ 看 {name}" + (f" · {state}" if state else "")


def focus_fingerprint(bus, sid: str):
    """窗口内容指纹 — 变了才重排 (调用方 0.3s 轮询后用)。

    只读内存。`last_ts` 由 bus 在每次 publish 时刷新, 所以"有没有新事件"已经
    包含在指纹里, 不需要再数行数。
    """
    try:
        card = _card(bus, sid)
        if not card:
            return None
        return (
            str(card.get("state", "")),
            str(card.get("phase", "")),
            int(card.get("rounds", 0) or 0),
            round(float(card.get("last_ts", 0) or 0), 3),
            card.get("success") is True,
        )
    except Exception:
        return None


# ── 渲染 ─────────────────────────────────────────────────────────────

def focus_lines(bus, sid: str, width: int = 96,
                now: Optional[Any] = None) -> List[str]:
    """子代理运行窗口 → 带 SGR 的文本行。**纯内存, 可在渲染路径每帧调用。**"""
    width = max(40, int(width or 96))
    card = _card(bus, sid)
    name = agent_name(bus, sid)
    label = str(card.get("label", "") or "").strip()
    state = str(card.get("state", "") or "").strip() or "running"
    task = " ".join(str(card.get("task", "") or "").split())
    done = bool(card.get("success")) or state in ("completed", "done", "error",
                                                  "failed", "timeout", "cancelled")
    ok = bool(card.get("success"))

    out: List[str] = []

    # ① 标题: 它是谁 / 在干什么 / 怎么退出去
    head = f"{_PURPLE}⛨ {name}{_END}"
    if label and label != name:
        head += f"{_DIM} · {label}{_END}"
    head += f"{_DIM} ·{_END} {(_GREEN if ok else _CYAN) if done else _CYAN}{state}{_END}"
    out.append(head)
    out.append(f"{_DIM}{'─' * min(width, 96)}{_END}")
    out.append(f"{_DIM}任务: {_trunc(task, width - 8) or '(无)'}{_END}")

    events = _events(bus, sid)
    if events:
        started = float(getattr(events[0], "ts", 0) or 0)
        out.append(f"{_DIM}[{_hk(started)}] ● 已起跑{_END}")
    else:
        out.append(f"{_DIM}（还没有事件 —— 它可能刚起跑）{_END}")
    out.append("")

    out.extend(_event_lines(events, width))

    # ③ 收尾提示
    out.append("")
    if done:
        el = ""
        try:
            if events:
                el = f" · {float(events[-1].ts) - float(events[0].ts):.0f}s"
        except Exception:
            el = ""
        # 2026-10-31 (05e7ee0fe8df 现场): 交付物已在盘上、只缺自检 → 不写「✗ 未完成」
        # (用户看到 ✗ 会以为白干一场), 写清"交了什么、缺什么"。
        if ok:
            mark = f"{_GREEN}✓ 完成{_END}"
        elif str(card.get("delivery", "") or "") == "delivered_unverified":
            files = [str(f) for f in (card.get("files") or [])][:2]
            _where = f" · {', '.join(files)}" if files else ""
            mark = f"{_YELLOW}⚠ 已交付 · 缺自检{_END}{_DIM}{_where}{_END}"
        else:
            mark = f"{_RED}✗ 未完成{_END}"
        out.append(f"{mark}{_DIM}{el} · esc 返回主时间线{_END}")
    else:
        out.append(f"{_DIM}⠸ 进行中 · esc 返回主时间线 (主时间线仍在记录, 一行不丢){_END}")
    return out


def _event_lines(events: List[Any], width: int) -> List[str]:
    """事件流 → 行。工具 start/end 按工具名配对成一行 (✓/✗ + 耗时)。"""
    from core.multi_agent_v2.agents.subagent.events import EventKind

    lines: List[str] = []
    pending: Dict[str, Any] = {}       # tool -> START 事件
    body_w = max(20, width - 12)

    for ev in events:
        kind = getattr(ev, "kind", "")
        data = dict(getattr(ev, "data", {}) or {})
        ts = float(getattr(ev, "ts", 0) or 0)

        if kind == EventKind.SAY:
            text = " ".join(str(data.get("text", "") or "").split())
            if not text:
                continue
            for i, seg in enumerate(_wrap(text, body_w)):
                mark = f"{_DIM}▏{_END}" if i == 0 else " "
                lines.append(f"{_DIM}[{_hk(ts)}]{_END} {mark} {seg}")
            continue

        if kind == EventKind.MESSAGE:
            text = " ".join(str(data.get("text", "") or "").split())
            if not text:
                continue
            who = str(data.get("author", "") or "")
            tag = f"{who}: " if who else ""
            lines.append(f"{_DIM}[{_hk(ts)}]{_END} {_YELLOW}⇠{_END} "
                         f"{_DIM}{_trunc(tag + text, body_w)}{_END}")
            continue

        if kind == EventKind.TOOL_START:
            tool = str(data.get("tool", "") or "")
            pending[tool] = ev
            continue

        if kind == EventKind.TOOL_END:
            tool = str(data.get("tool", "") or "")
            ok = bool(data.get("ok", data.get("success", False)))
            start = pending.pop(tool, None)
            args = ""
            if start is not None:
                args = str((getattr(start, "data", {}) or {}).get("args_summary", "") or "")
            if not args:
                args = str(data.get("args_summary", "") or "")
            dur = ""
            try:
                if start is not None:
                    d = ts - float(start.ts)
                    if d >= 0:
                        dur = f" {d:.1f}s"
            except Exception:
                dur = ""
            icon = f"{_GREEN}✓{_END}" if ok else f"{_RED}✗{_END}"
            lines.append(
                f"{_DIM}[{_hk(ts)}]{_END} {_CYAN}◆{_END} "
                f"{tool:<10}{_trunc(args, body_w)}  {icon}{_DIM}{dur}{_END}")
            continue

        if kind == EventKind.ROUND:
            r = data.get("rounds_done", data.get("round", ""))
            mx = data.get("max", data.get("max_rounds", ""))
            tail = f"第 {r} 轮" + (f"/{mx}" if mx not in ("", None) else "")
            lines.append(f"{_DIM}[{_hk(ts)}] · {tail}{_END}")
            continue

        # phase / state / result / throttle 等: 窗口里不铺 (标题栏已表达状态)

    # 未配对的 start = 正在跑
    for tool, start in pending.items():
        args = str((getattr(start, "data", {}) or {}).get("args_summary", "") or "")
        try:
            d = time.time() - float(start.ts)
        except Exception:
            d = 0.0
        lines.append(
            f"{_DIM}[{_hk(float(start.ts))}]{_END} {_YELLOW}⠸{_END} "
            f"{tool:<10}{_trunc(args, body_w)}  {_DIM}进行中 · {d:.0f}s{_END}")
    return lines
