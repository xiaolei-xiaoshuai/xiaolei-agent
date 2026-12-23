"""Fleet View — 三区智能体活动视图渲染层 (纯函数, 零终端库依赖)。

三区 (对齐 Hermes执行记录-2026-10-12-多智能体分屏TUI前两件设计与代码摸底.md 的扩展):
  - main: 主代理最近步骤 (bus drain_recent(MAIN_AGENT_SID): 工具 ✓/✗ + 当前步 + 轮次)
  - sub:  子代理卡片 (bus.agents(), 排除 main 与 orch: 伪 sid; 光标选中 + ENTER 展开活动流)
  - orch: 编排协作 DAG (卡片 orch 元数据按 batch 分组, 节点 状态/依赖/当前动作)

契约: render() 返回**逐行样式段** — List[List[Tuple[style, text]]], style 是 prompt_toolkit
类名 (如 "class:fleet_ok"); 展平成 FormattedText 由 pt_app 负责。本模块只 import
core.multi_agent_v2.agents.subagent.events — 任何渲染器 (TUI / REPL 文本) 都可消费同一数据。

红线: 纯读 bus 快照, 不 publish / 不改快照; 事件缺字段一律安全降级 (None→"-")。
"""
from __future__ import annotations

import re
import unicodedata
from typing import Any, Dict, List, Optional, Tuple

from core.multi_agent_v2.agents.subagent.events import (
    MAIN_AGENT_SID,
    EventKind,
    _EXPAND_LINES,
    _EXPAND_LINE_CAP,
    _think_seconds,
    AgentEvent,
    AgentEventBus,
    main_spawn_segment,
    status_line,
)

AREAS = ("main", "sub", "orch")

# 工具方块内宽上限 (行总宽 = 内宽 + 2 边框列; CJK 按 2 列算) — 收进 80 列终端不越界
_BLOCK_WIDTH_CAP = 52

# 状态图标 (子区/编排区共用)
_STATE_ICON = {
    "pending": "○",
    "running": "●",
    "completed": "✓",
    "error": "✗",
    "idle_timeout": "⏸",
    "interrupted": "⏸",
}

# detail 头条状态人话 (2026-10-18 P2 头条化) — 与状态图标一一对应
_STATE_HUMAN = {
    "pending": "待启动",
    "running": "运行中",
    "completed": "已完成",
    "error": "失败",
    "idle_timeout": "超时",
    "interrupted": "已打断",
}

# 状态"完成度"排序 — 编排区节点归并伪/真卡片时取更终的 (同 rank 保先到, 不跳变)
_STATE_RANK = {
    "pending": 1, "running": 2,
    "completed": 3, "error": 3, "idle_timeout": 3, "interrupted": 3,
}


def _icon(state: Any) -> str:
    return _STATE_ICON.get(str(state or "running"), "●")


def _clip(s: Any, n: int) -> str:
    text = " ".join(str(s or "").split()) or "-"
    return text if len(text) <= n else text[: n - 1] + "…"


def _sub_cards(bus: AgentEventBus) -> List[Dict[str, Any]]:
    """子区卡片 — 排除 orch: 伪 sid (那属于编排区); main 已被 bus.agents() 排除。"""
    return [c for c in bus.agents() if not str(c.get("sid", "")).startswith("orch:")]


def sub_cards(bus: AgentEventBus) -> List[Dict[str, Any]]:
    """子区卡片公开入口 — pt_app 光标/展开与守卫测试共用 (与 _sub_cards 同一数据)。"""
    return _sub_cards(bus)


def sub_status_line(bus: AgentEventBus) -> str:
    """M3 子区/编排区第二行 — 全体子代理状态栏 (排除 main/orch 伪 sid, 与 _sub_cards 同口径)。

    口径 (纯快照读, 数字全部来自 bus.stats() 事件累加):
      思考 Xs      全体子代理 think_s 累加
      工具 N 次    全体子代理 tool_total 累加
      成功 a/失败 b 全体子代理 tool_ok / tool_fail 累加
      子代理 x/y   与主段同一口径 — **共享 events.main_spawn_segment() 直接取值**
                   (2026-10-18 P2: 原正则反解析主段串, 字符串契约变即静默 0/0;
                   现单一来源, 与主段永远一致, 零字符串解析)
    """
    think_all, t_total, t_ok, t_fail = 0.0, 0, 0, 0
    stats = bus.stats()
    for c in _sub_cards(bus):
        s = stats.get(str(c.get("sid", ""))) or {}
        try:
            think_all += float(s.get("think_s", 0.0) or 0.0)
        except (TypeError, ValueError):
            pass
        t_total += int(s.get("tool_total", 0) or 0)
        t_ok += int(s.get("tool_ok", 0) or 0)
        t_fail += int(s.get("tool_fail", 0) or 0)
    # 主/子段单一来源: 直接取共享 helper (不经任何字符串中转/正则)
    sub_seg = main_spawn_segment(bus)
    return (f"思考{_think_seconds(think_all)} · 工具{t_total}次 · "
            f"成功{t_ok}/失败{t_fail} · {sub_seg}")


def _last_tool(events: List[AgentEvent]) -> Tuple[str, str]:
    """最近工具动作 → (tool, 人话摘要)。

    TOOL_END 事件不带 args_summary (tool_executor 只发 tool/ok/result_summary),
    摘要回补自同工具名最近一次 TOOL_START — 当前动作行才有内容可读。
    """
    start_args: Dict[str, str] = {}
    for e in events:
        if e.kind == "tool_start":
            start_args[str(e.data.get("tool", ""))] = str(e.data.get("args_summary", ""))
    for e in reversed(events):
        if e.kind not in ("tool_start", "tool_end"):
            continue
        tool = str(e.data.get("tool", ""))
        return tool, str(e.data.get("args_summary", "")) or start_args.get(tool, "")
    return "", ""


def _tool_lines(events: List[AgentEvent], limit: int,
                expanded: Optional[set] = None,
                aggregate: str = "", agg_tool: str = "orchestrate") -> List[List[Tuple[str, str]]]:
    """工具事件 → 逐次 ✓/✗/进行中方块 (start 与紧随的 end 配对, 未配对 = 正在跑)。

    M3/TUI 设计稿§1「折叠方块」: 每次已配对工具执行渲染为一个矩形方块, 默认收起
    (顶栏 ⌄ + 底栏, 不铺原文); 传入 expanded 集合 (稳定 key=ts:tool) 时命中的方块
    就地展开 (顶栏 ⌃ + RAW/OUTPUT 内框)。进行中步骤仍走下方 ▸ 单行。expanded=None
    /空 → 全折叠, 行为向后兼容。"""
    expanded = expanded or set()
    lines: List[List[Tuple[str, str]]] = []
    pending: Optional[AgentEvent] = None
    for e in events:
        if e.kind == "tool_start":
            if pending is not None:
                # M3/TUI: 被新步骤挤掉的上一条进行中 → 同样按意图渲染
                _p_intent = " ".join(str(pending.data.get("intent", "") or "").split())
                _p_head = (_p_intent[:40] + "…") if len(_p_intent) > 40 else (_p_intent or str(pending.data.get("tool", "")))
                lines.append([("class:fleet_run", f"▸ {_p_head} · 进行中")])
            pending = e
        elif e.kind == "tool_end":
            tool = str(e.data.get("tool", ""))
            if pending is not None and str(pending.data.get("tool", "")) == tool:
                start, pending = pending, None
            else:
                start = e  # 只收到 end (中途进入视图) — 自成一行
            ok = bool(e.data.get("ok", e.data.get("success", False)))
            key = f"{float(start.ts):.6f}:{tool}"
            # M3/TUI 设计稿§1「意图先于命令」: 每次工具执行 → 一个可折叠方块。
            # 默认收起 (顶栏 ⌄ + 底栏, 不铺原文); key∈expanded 时 ⌃ 就地展开露出
            # RAW/OUTPUT 内框。原文收进方块内, 不再散在标题外 → 折叠/展开真正可切换。
            lines.extend(_tool_block(start, e, ok, key, expanded,
                                     aggregate=(aggregate if str(e.data.get("tool", "")) == agg_tool else "")))
    if pending is not None:
        # M3/TUI: 进行中步骤按意图渲染(要干嘛), 无意图退回工具名
        _p_intent = " ".join(str(pending.data.get("intent", "") or "").split())
        _p_head = (_p_intent[:40] + "…") if len(_p_intent) > 40 else (_p_intent or str(pending.data.get("tool", "")))
        lines.append([("class:fleet_run", f"▸ {_p_head} · 进行中")])
    return lines[-limit:] if limit > 0 else lines


def _dw(s: str) -> int:
    """显示宽度 — CJK/全角 = 2 列, 其它 = 1 列 (方块等宽对齐用)。"""
    return sum(2 if unicodedata.east_asian_width(ch) in ("F", "W") else 1 for ch in s)


# ── 卡片块面化 (2026-10-17 视觉提升): 圆角边框 + 选中左高亮条, 像 UI 卡片非纯文本行 ──
# 块面内宽随 render_sub(width) 走 (分屏右栏传窄宽防 fit_segs 截断破框); 全宽口径 52。
# 选中卡左侧 2 列高亮条 (▏▏ + fleet_sel 深蓝底), 非选中留白对齐; 边框 class:fleet_dim。
# 文本契约不变: 头行 "▶ ● [label] task (sid)" 仍保留, 测试 "▶ ●"/sid/当前动作 照样命中。
_CARD_W = 52


def _trunc_w(s: str, w: int) -> str:
    """按显示宽度 w 截断 (CJK 感知), 超宽尾部 … ; w<=0 返回空。"""
    if w <= 0:
        return ""
    if _dw(s) <= w:
        return s
    out, used = [], 0
    for ch in s:
        cw = 2 if unicodedata.east_asian_width(ch) in ("F", "W") else 1
        if used + cw > w - 1:
            break
        out.append(ch)
        used += cw
    return "".join(out) + "…"


def _pad_segs(segs: List[Tuple[str, str]], w: int) -> List[Tuple[str, str]]:
    """右侧补空格 (显示宽度感知) 到 w, 逐段保留样式。"""
    d = sum(_dw(t) for _, t in segs)
    segs = list(segs)
    if d < w:
        segs.append(("", " " * (w - d)))
    return segs


def _wrap_texts(text: str, cap_w: int = _BLOCK_WIDTH_CAP) -> List[str]:
    """原文按 _EXPAND_LINE_CAP 折段 (超 _EXPAND_LINES 段截断 + …), 每段再按显示宽度
    cap_w (CJK 感知) 收边 — 保证单行原文永不突破方块内宽 (长命令不会撑破矩形边框)。"""
    text = " ".join(str(text or "").split())
    if not text:
        return []
    chunks = [text[i: i + _EXPAND_LINE_CAP]
              for i in range(0, len(text), _EXPAND_LINE_CAP)]
    if len(chunks) > _EXPAND_LINES:
        chunks = chunks[:_EXPAND_LINES]
        chunks[-1] = chunks[-1][: _EXPAND_LINE_CAP - 1] + "…"
    # 折段按字符数, 但 CJK/边框按显示宽度算 → 逐段收边到 cap_w, 超长尾部 …
    return [_trunc_w(c, cap_w) for c in chunks]


def _wrap_lines(text: str) -> List[List[Tuple[str, str]]]:
    """一行文本按 _EXPAND_LINE_CAP 折段, 超 _EXPAND_LINES 段截断 + … (M2 展开块限长)。"""
    text = " ".join(str(text or "").split())
    if not text:
        return []
    chunks: List[str] = []
    for i in range(0, len(text), _EXPAND_LINE_CAP):
        chunks.append(text[i: i + _EXPAND_LINE_CAP])
    if len(chunks) > _EXPAND_LINES:
        chunks = chunks[:_EXPAND_LINES]
        chunks[-1] = chunks[-1][: _EXPAND_LINE_CAP - 1] + "…"
    return [[("class:fleet_dim", c)] for c in chunks]


def _indent(lines: List[List[Tuple[str, str]]]) -> List[List[Tuple[str, str]]]:
    return [[(s, "      " + t if t else "      ") for s, t in seg] for seg in lines]


def _indent_block(lines: List[List[Tuple[str, str]]]) -> List[List[Tuple[str, str]]]:
    """块感知缩进 — 每行只在**首段**前缀 6 空格 (整行等宽右移, 保方块矩形对齐);
    单段普通行同首段前缀 (与旧 _indent 对单段行等价)。多段方块行若逐段前缀会把
    边框/彩色段间垫进空格 → 矩形错位, 故只垫首段。"""
    out: List[List[Tuple[str, str]]] = []
    for seg in lines:
        r = list(seg)
        if r and r[0][1]:
            r[0] = (r[0][0], "      " + r[0][1])
        out.append(r)
    return out


def _tool_block(start: AgentEvent, end: AgentEvent, ok: bool, key: str,
                expanded: set, aggregate: str = "") -> List[List[Tuple[str, str]]]:
    """一次已配对工具执行 → 一个矩形方块 (TUI 设计稿§1 折叠方块)。

    折叠 (key∉expanded): 顶栏 + 底栏 2 行, 顶栏末 ⌄, 不吐原文。
    展开 (key∈expanded): 顶栏 (⌃) + RAW/OUTPUT 正文行 + 底栏; 全行等宽对齐。
    边框 dim, 图标 ✓绿/✗红, 正文 dim。对外子串不变: 顶栏含 '✓ {head}' 与 ⌃/⌄;
    展开态正文含 'RAW'/'OUTPUT' 标签 + 原文 (测试 _tool_lines 断言源)。

    2026-10-18 P3: 头行 fallback 链 intent → args_summary (events.args_summary 的
    确定性人话名) → 裸工具名 — 此前 intent 缺失直接露英文工具名, 浪费已有的
    人话摘要。aggregate 非空时在方块 tail 挂一行 `└ {aggregate}` (把 block 帧内
    貌似免费的摘要 (且只有 o 循环) 直接读名; 供 orchestrate 失败聚合)。
    """
    intent = " ".join(str(start.data.get("intent", "") or "").split())
    args_sum = " ".join(str(start.data.get("args_summary", "") or "").split())
    tool = str(start.data.get("tool", ""))
    if intent:
        head = (intent[:40] + "…") if len(intent) > 40 else intent
    elif args_sum:
        head = (args_sum[:40] + "…") if len(args_sum) > 40 else args_sum
    else:
        head = tool
    detail = str(end.data.get("result_summary", ""))
    dur = float(end.ts) - float(start.ts)
    icon = "✓" if ok else "✗"
    icolor = "class:fleet_ok" if ok else "class:fleet_err"
    open_box = bool(expanded) and (key in expanded)
    marker = "⌃" if open_box else "⌄"

    # 正文行 (仅展开): RAW/OUTPUT 标签 + 原文折段
    raw = str(start.data.get("raw_args", "") or "")
    out = str(end.data.get("raw_output", "") or "")
    body_texts: List[str] = []
    if open_box:
        if raw:
            body_texts.append("RAW")
            body_texts.extend(_wrap_texts(raw))
        if out:
            body_texts.append("OUTPUT")
            body_texts.extend(_wrap_texts(out))

    # 顶栏文本 (图标 + 意图标题 + 摘要 + 耗时 + 折叠标记)
    icon_t = f"{icon} "
    # marker 独立于截断区: 正文超宽时先截正文, marker 始终贴角不残缺
    core = f"{head}" + (f" — {detail}" if detail else "") + f" · {dur:.1f}s"
    # 内宽 = max(顶栏, 各正文行), 封顶 _BLOCK_WIDTH_CAP; 顶栏超 cap 时截断 core
    W = max(min(_dw(icon_t) + _dw(core) + 2, _BLOCK_WIDTH_CAP),
            min(max((_dw(b) for b in body_texts), default=0), _BLOCK_WIDTH_CAP))
    W = max(W, 6)
    core_w = W - _dw(icon_t) - 2  # 留 1 空格 + marker 1 列
    if _dw(core) > core_w:
        core = _trunc_w(core, core_w)
    top_segs: List[Tuple[str, str]] = [(icolor, icon_t),
                                       ("class:fleet_dim", core + f" {marker}")]

    def row(bl: str, br: str, segs: List[Tuple[str, str]]) -> List[Tuple[str, str]]:
        return ([("class:fleet_dim", bl)] + _pad_segs(segs, W)
                + [("class:fleet_dim", br)])

    rows: List[List[Tuple[str, str]]] = [row("╭", "╮", top_segs)]
    for bt in body_texts:
        style = "class:fleet_muted" if bt in ("RAW", "OUTPUT") else "class:fleet_dim"
        rows.append(row("│", "│", [(style, bt)]))
    rows.append([("class:fleet_dim", "╰" + "─" * W + "╯")])
    if aggregate:
        # 2026-10-18 P3 编排失败聚合: 直接挂在块尾 (恒可见, 不进方块内部 —
        # 免得折叠时被吞), `└` 与设计稿 "[展开日志] └ 失败原因" 摘要罗纹同型。
        style = "class:fleet_err" if not ok else "class:fleet_dim"
        rows.append([(style, f"└ {aggregate}")])
    return rows



def _tool_keys(events: List[AgentEvent]) -> set:
    """已配对工具行的稳定 key 集合 — 全展开时喂给 _tool_lines (与展开判定同源)。"""
    keys: set = set()
    pending: Optional[AgentEvent] = None
    for e in events:
        if e.kind == "tool_start":
            if pending is not None:
                keys.add(f"{float(pending.ts):.6f}:{pending.data.get('tool', '')}")
            pending = e
        elif e.kind == "tool_end":
            tool = str(e.data.get("tool", ""))
            if pending is not None and str(pending.data.get("tool", "")) == tool:
                start, pending = pending, None
            else:
                start = e
            keys.add(f"{float(start.ts):.6f}:{tool}")
    return keys


def render_main(bus: AgentEventBus, log_limit: int = 15,
                expanded: Optional[set] = None) -> List[List[Tuple[str, str]]]:
    """主对话区 — 主代理最近工具步骤 + 轮次行; expanded=逐行展开 key 集合。"""
    all_main = bus.drain_recent(200, MAIN_AGENT_SID)
    ev = [e for e in all_main if e.kind in ("tool_start", "tool_end", "round")]
    lines: List[List[Tuple[str, str]]] = [[("class:fleet_title", "■ 主代理 · 主对话区")]]
    # M3/TUI 设计稿§1: 目标行 — 一眼看到本轮要干嘛 (主事件 agent_task 字段=task_description, 无则省略)
    # 2026-10-18: 只取最近 SESSION_START 之后的 agent_task, 防止旧 run 残留显示 (移交卡 #2)
    _session_start_idx = None
    for _i in range(len(all_main) - 1, -1, -1):
        if all_main[_i].kind == EventKind.SESSION_START:
            _session_start_idx = _i
            break
    _goal_candidates = all_main[_session_start_idx + 1:] if _session_start_idx is not None else all_main
    goal = next((str(getattr(e, "agent_task", "") or "").strip()
                 for e in _goal_candidates if str(getattr(e, "agent_task", "") or "").strip()), "")
    if goal:
        lines.append([("class:fleet_run", f"▸ 目标 · {_clip(goal, 80)}")])
    tool_ev = [e for e in ev if e.kind in ("tool_start", "tool_end")]
    # M2 默认折叠: expanded=None → 空集合 (全折叠 ⌄); 传入集合 → 命中行展开
    # 2026-10-18 P3: orchestrate tool_end 块挂失败聚合行 (从编排卡片终态算, 纯读)
    step_lines = _tool_lines(tool_ev, log_limit, expanded,
                             aggregate=orch_failure_summary(bus))
    lines.extend(step_lines or [[("class:fleet_dim", "（本会话主代理尚无工具活动）")]])
    for e in reversed(ev):
        if e.kind == "round":
            lines.append([("class:fleet_dim",
                           f"轮次 {e.data.get('rounds_done', '?')}/{e.data.get('max_rounds', '?')}")])
            break
    # 2026-10-18 P2 状态栏去重: 主段状态行由调用方统一挂 (覆盖层 _redraw fixed 行 /
    # pt_app 面板补行) — 此前渲染层内置一份 + _redraw fixed 一份, split 里同一串
    # 数字出现两次 (左栏还被 fit_segs 剪半), 违设计稿§3 原则④"底部一行"。
    return lines


def render_sub(bus: AgentEventBus, cursor: int = 0,
               expanded_sid: str = "", log_limit: int = 10,
               expanded_keys: Optional[set] = None,
               expand_all: bool = False,
               width: Optional[int] = None) -> List[List[Tuple[str, str]]]:
    """子代理区 — 卡片列表 (最近活动倒序) + 选中卡展开活动流 + 逐行 RAW/OUTPUT。

    M2 逐行展开: expand_all=True 时选中卡活动流所有已配对工具行就地展开;
    expanded_keys 集合命中时仅展开对应行; 其余行默认折叠 (⌄ 标记, 不插块)。

    2026-10-17 卡片块面化: 每卡包进圆角块 (╭─╮/│/╰─╯), 选中卡左高亮条 (▏▏ + fleet_sel)。
    width 指定块面内宽 (分屏右栏需传右栏宽, 防块面在 36 列右栏被 fit_segs 截断破框;
    不传用 _CARD_W=52 全宽口径)。"""
    cards = _sub_cards(bus)
    lines: List[List[Tuple[str, str]]] = [[("class:fleet_title", "■ 子代理区")],
                                           [("class:fleet_dim", "（最近活动在上）")]]
    if not cards:
        # 2026-10-17 空态占位块面化: 未派子代理时不再孤零零一行字, 包进虚化占位框,
        # 区可见、有呼吸感 (回应"没用子代理看不到子代理区" — 现在空态也有区框)。
        cw = _CARD_W if width is None else max(20, min(_CARD_W, int(width)))
        dim = "class:fleet_dim"
        lines.append([(dim, "╭" + "─" * cw + "╮")])
        ph = "◇ 暂无子代理 — 主代理派 task/orchestrate 后此处出现活动卡"
        pw = min(cw, _dw(ph))
        lines.append([(dim, "│ " + _trunc_w(ph, cw - 2))])
        lines.append([(dim, "╰" + "─" * cw + "╯")])
        return lines
    card_w = _CARD_W if width is None else max(20, min(_CARD_W, int(width)))
    cursor = max(0, min(cursor, len(cards) - 1))
    for i, c in enumerate(cards):
        sid = str(c.get("sid", ""))
        selected = i == cursor
        expanded = selected and (expand_all or expanded_sid == sid)
        head = _trunc_w(f"{_icon(c.get('state'))} [{c.get('label') or '-'}] {c.get('task') or '-'} ({sid[:6]})", max(8, card_w - 4))
        cur_tool, cur_args = _last_tool(bus.drain_recent(50, sid))
        status_bits = [str(c.get("state") or "?")]
        if c.get("rounds") or c.get("max_rounds"):
            status_bits.append(f"轮次 {c.get('rounds')}/{c.get('max_rounds')}")
        if cur_tool:
            status_bits.append(f"当前: {cur_tool} {cur_args}".strip())
        if c.get("error"):
            status_bits.append(_clip(c.get("error"), 40))
        # 卡片块面化 (2026-10-17): 头行(▶/● + 任务) + 状态行 包进圆角块, 选中卡左高亮条。
        # 文本契约不变: 头行仍是 "▶ ● [label] task (sid)", 测试 "▶ ●"/sid/当前动作 照样命中。
        head_segs = [[("class:fleet_sel" if selected else "class:fleet_run",
                       ("▶ " if selected else "   ") + head)]]
        status_segs = [[("class:fleet_dim", "      " + " · ".join(status_bits))]]
        block_rows: List[List[Tuple[str, str]]] = []
        ev_expanded: List[List[Tuple[str, str]]] = []
        if expanded:
            ev = [e for e in bus.drain_recent(60, sid) if e.kind in ("tool_start", "tool_end")]
            keys = _tool_keys(ev) if expand_all else (expanded_keys or set())
            ev_expanded = _indent_block(_tool_lines(ev, log_limit, keys))
        # 顶边 + 头行(含高亮条) + 状态行(含高亮条) [+ 展开流缩进] + 底边
        dim = "class:fleet_dim"
        bar_sel = ("class:fleet_sel", "▏▏") if selected else ("", "   ")
        block_rows.append([(dim, "╭" + "─" * card_w + "╮")])
        for seg in (head_segs[0], status_segs[0]) + tuple(ev_expanded):
            txt_w = sum(_dw(t) for _, t in seg)
            padded = list(seg)
            if txt_w < card_w:
                padded.append(("", " " * (card_w - txt_w)))
            block_rows.append([bar_sel] + padded + [(dim, "│")])
        block_rows.append([(dim, "╰" + "─" * card_w + "╯")])
        lines.extend(block_rows)
        lines.append([("", " ")])
    return lines


def _batch_of(card: Dict[str, Any]) -> str:
    orch = card.get("orch") or {}
    if orch.get("batch"):
        return str(orch["batch"])
    sid = str(card.get("sid", ""))
    if sid.startswith("orch:") and ":" in sid[5:]:
        return sid.split(":")[1]
    return "?"


def orch_cards(bus: AgentEventBus) -> List[Dict[str, Any]]:
    """编排区卡片公开入口 — 按 batch 归组的 DAG 节点 (伪 sid 节点 ∪ 真 sid 接管节点),
    与 render_orch 同源 (fleet_live 默认区判定 / 守卫测试共用)。"""
    cards: List[Dict[str, Any]] = []
    for c in bus.agents():
        sid = str(c.get("sid", ""))
        if sid.startswith("orch:") or c.get("orch"):
            cards.append(c)
    return cards


# 失败归因关键词 (设计稿"硬杀/超时"口径 — 实跑日志回到这些短语)
_KILL_RE = re.compile(r"硬杀|kill_plan")
_TIMEOUT_RE = re.compile(r"超时|timeout", re.IGNORECASE)
_FAILED_STATES = ("error", "idle_timeout", "interrupted")

def orch_failure_summary(bus: AgentEventBus) -> str:
    """编排 tool_end 块下的失败聚合行 (2026-10-18 P3, 设计稿缺陷③)。

    纯读编排卡片快照按终态分类: `✓{done} · ●{running} · ✗{failed} · 硬杀{d} · 超时{t}`
    (零值段自动省略)。无编排卡片 → "" (调方不挂行)。
    失败归因: error 文本命中 硬杀/kill_plan → 硬杀; 超时/timeout 或 state=idle_timeout → 超时;
    其余 → 其他。无主代理 orchestrate tool_end 时不挂 (避免纯子代理视图误挂)。
    """
    try:
        cards = orch_cards(bus)
        if not cards:
            return ""
        # 调用面裁决: 主代理最近确有 orchestrate TOOL_END 才挂 (SUB 视图文案免噪声)
        main_events = bus.drain_recent(200, MAIN_AGENT_SID)
        if not any(e.kind == "tool_end" and str(e.data.get("tool", "")) == "orchestrate"
                   for e in main_events):
            return ""
        done = running = failed = killed = timed = other = 0
        for c in cards:
            st = str(c.get("state") or "pending")
            if st == "completed":
                done += 1
            elif st == "running":
                running += 1
            elif st in _FAILED_STATES:
                failed += 1
                err = str(c.get("error", "") or "")
                if _KILL_RE.search(err):
                    killed += 1
                elif st == "idle_timeout" or _TIMEOUT_RE.search(err):
                    timed += 1
                else:
                    other += 1
        bits = [f"✓{done}", f"●{running}", f"✗{failed}"]
        parts = [b for b in bits if not b.endswith("0")]
        if killed:
            parts.append(f"硬杀{killed}")
        if timed:
            parts.append(f"超时{timed}")
        if other:
            parts.append(f"其他{other}")
        return " · ".join(parts)
    except Exception:
        return ""


def render_orch(bus: AgentEventBus, log_limit: int = 6) -> List[List[Tuple[str, str]]]:
    """编排协作区 — 按 batch 分组的 DAG 节点 (伪 sid 节点 ∪ 真 sid 接管节点)。"""
    cards = orch_cards(bus)
    lines: List[List[Tuple[str, str]]] = [[("class:fleet_title", "■ 编排协作区 (DAG)")]]
    if not cards:
        lines.append([("class:fleet_dim", "（暂无编排任务 — 主代理调用 orchestrate 工具后此处可见各节点状态）")])
        return lines
    batches: Dict[str, List[Dict[str, Any]]] = {}
    for c in cards:
        batches.setdefault(_batch_of(c), []).append(c)
    for batch, members in batches.items():
        nodes: Dict[str, Dict[str, Any]] = {}
        for c in members:
            orch = c.get("orch") or {}
            sid = str(c.get("sid", ""))
            if sid.startswith("orch:"):
                tid = str(orch.get("task_id") or sid.rsplit(":", 1)[-1])
            else:
                tid = str(orch.get("task_id") or sid[:6])
            node = nodes.setdefault(tid, {
                "tid": tid, "desc": "", "agent": "",
                "depends_on": [], "level": 0,
                "state": "pending", "rank": 0,
                "cur": "", "cur_args": "",
            })
            for k_src, k_dst in (("description", "desc"), ("agent", "agent")):
                v = orch.get(k_src)
                if v and not node[k_dst]:
                    node[k_dst] = v
            if orch.get("depends_on") and not node["depends_on"]:
                node["depends_on"] = list(orch["depends_on"])
            if orch.get("level") and not node["level"]:
                node["level"] = int(orch["level"])
            rank = _STATE_RANK.get(str(c.get("state")), 1)
            if rank > node["rank"]:
                node["state"], node["rank"] = str(c.get("state") or "pending"), rank
            # 当前动作只认真卡片 (伪 sid 无工具事件流)
            if not sid.startswith("orch:"):
                cur_tool, cur_args = _last_tool(bus.drain_recent(30, sid))
                if cur_tool:
                    node["cur"], node["cur_args"] = cur_tool, cur_args
        done = sum(1 for n in nodes.values() if n["state"] == "completed")
        running = sum(1 for n in nodes.values() if n["state"] == "running")
        failed = sum(1 for n in nodes.values()
                     if n["state"] in ("error", "idle_timeout", "interrupted"))
        summary = f"批次 {batch} · {len(nodes)} 节点 (✓{done} ●{running} ✗{failed})"
        lines.append([("class:fleet_title", summary)])
        for n in sorted(nodes.values(), key=lambda x: (x["level"], x["tid"])):
            style = ("class:fleet_ok" if n["state"] == "completed"
                     else "class:fleet_err" if n["state"] in ("error", "idle_timeout", "interrupted")
                     else "class:fleet_run")
            lines.append([(style, f"   {_icon(n['state'])} {n['tid']} [{n['agent'] or '-'}] {_clip(n['desc'], 30)}")])
            bits = [n["state"]]
            if n["cur"]:
                bits.append(f"当前: {n['cur']} {n['cur_args']}".strip())
            if n["depends_on"]:
                bits.append("依赖: " + ", ".join(n["depends_on"]))
            lines.append([("class:fleet_dim", "      " + " · ".join(bits))])
        lines.append([("", " ")])
    return lines


# ── 设计稿 §2 交互视图 (split / detail) — 纯渲染, 供 fleet_live 覆盖层调用 ──

def _disp_w(s: str) -> int:
    """显示列宽 (CJK=2, 其余=1) — 分屏列对齐用, stdlib unicodedata。"""
    import unicodedata
    return sum(2 if unicodedata.east_asian_width(ch) in ("F", "W") else 1 for ch in s)


def _fit_segs(segs: List[Tuple[str, str]], width: int) -> List[Tuple[str, str]]:
    """把一段样式行按显示列宽截断/补齐到 width (逐字符切, 保留每段原样式)。

    超宽行裁到 width (不溢到邻列), 短行尾补空格 (无色) — 保证 split 两列齐整。
    """
    out: List[Tuple[str, str]] = []
    used = 0
    import unicodedata
    for style, text in segs:
        for ch in text:
            w = 2 if unicodedata.east_asian_width(ch) in ("F", "W") else 1
            if used + w > width:
                break
            out.append((style, ch))
            used += w
            if used >= width:
                break
        if used >= width:
            break
    if used < width:
        out.append(("", " " * (width - used)))
    return out


def render_sub_detail(bus: AgentEventBus, sid: str, log_limit: int = 15,
                      expanded: Optional[set] = None,
                      expand_all: bool = False) -> List[List[Tuple[str, str]]]:
    """设计稿§2 detail — 选中子代理接管全屏: 目标 + 意图先行的步骤日志 + 状态栏。

    复用 _tool_lines (与主区同一套步骤化渲染) + status_line(sid) (该子代理自身
    的统计段)。数据全部来自 bus.drain_recent(sid) 快照, 无副作用。
    """
    cards = {str(c.get("sid")): c for c in _sub_cards(bus)}
    c = cards.get(sid, {})
    all_ev = bus.drain_recent(120, sid)
    ev = [e for e in all_ev if e.kind in ("tool_start", "tool_end", "round")]
    goal = str(c.get("task") or "").strip()
    label = c.get("label") or "?"
    state = str(c.get("state") or "running")
    # 2026-10-18 P2 头条化: 头行给 label/(sid)/状态人话, 目标信息只保留在下方
    # "▸ 目标" 行 — 此前头条复读 goal, 与目标行同串出屏两次。文本契约不变:
    # 头行仍含 "(sid[:6])" (鼠标 _SID_RE 命中表依赖此格式) 与 label。
    state_human = _STATE_HUMAN.get(state, state)
    head = f"[{label}] ({sid[:6]}) {_icon(c.get('state'))} {state_human}".strip()
    lines: List[List[Tuple[str, str]]] = [
        [("class:fleet_title", "◄ 子代理详情 · 全屏接管")],
        [("class:fleet_run", _clip(head, 72))],
    ]
    if goal:
        lines.append([("class:fleet_run", f"▸ 目标 · {_clip(goal, 72)}")])
    tool_ev = [e for e in ev if e.kind in ("tool_start", "tool_end")]
    keys = _tool_keys(tool_ev) if expand_all else (expanded or set())
    steps = _tool_lines(tool_ev, log_limit, keys)
    lines.extend(steps or [[("class:fleet_dim", "（本子代理尚无工具活动）")]])
    for e in reversed(ev):
        if e.kind == "round":
            lines.append([("class:fleet_dim",
                           f"轮次 {e.data.get('rounds_done', '?')}/{e.data.get('max_rounds', '?')}")])
            break
    try:
        _sb = status_line(bus, sid)
        if _sb:
            lines.append([("class:fleet_dim", _sb)])
    except Exception:
        pass
    lines.append([("class:fleet_dim", "→ 返回分屏 · ↑↓ 换子代理 · ENTER 查看 · ESC 收起")])
    return lines


# ── 对话视图 (2026-10-29): 组对话式时间线 ─────────────────────────────────
# 背景 (用户: "它不能像组对话一样吗?"): 卡片视图只能画 label/轮次/当前工具名,
# 因为总线此前不带 assistant 文本 (SAY 事件是本轮补的)。这里按"说一句 → 调一次
# 工具 → 说结果"的时间线渲染, 每个智能体一段 (用户拍板"按子代理分段" —
# 4 个并行时不交错成一团)。
_CONV_W = 92             # 折行宽度 (终端 88~110 列都好读)
_CONV_ITEMS = 16         # 每段最多显示多少条目 (最近优先, 更早折叠计数)
_CONV_SCAN = 200         # 单段最多回扫多少条事件
_CONV_EMPTY = {
    "main": "（还没有对话 —— 主代理开始干活后, 这里逐轮长出它说的话和调的工具）",
    "sub":  "（暂无子代理 —— 主代理派 task/orchestrate 后, 这里按智能体分段显示对话）",
    "orch": "（还没有编排 —— 主代理跑 orchestrate 后, 这里按批显示各节点对话）",
}


def _wrap_display(text: Any, w: int = _CONV_W) -> List[str]:
    """按显示宽度折行 (CJK/全角算 2 列) — 渲染层自己折好, 面板高度才准。"""
    flat = " ".join(str(text or "").split())
    if not flat:
        return []
    out: List[str] = []
    line: List[str] = []
    used = 0
    for ch in flat:
        cw = 2 if unicodedata.east_asian_width(ch) in ("F", "W") else 1
        if used + cw > max(8, w):
            out.append("".join(line))
            line, used = [], 0
        line.append(ch)
        used += cw
    if line:
        out.append("".join(line))
    return out


def _conv_participants(bus: AgentEventBus, area: str) -> List[Dict[str, Any]]:
    """对话视图的参与者 (每个 = 一段)。main=只有主代理; sub=按最近活动倒序;
    orch=按 (batch, level) 排, 让 DAG 的先后顺序读得出来。"""
    if area == "main":
        return [{"sid": MAIN_AGENT_SID, "label": "主代理", "state": "", "error": ""}]
    if area == "orch":
        cards = orch_cards(bus)

        def _key(c: Dict[str, Any]):
            orch = c.get("orch") or {}
            return (str(orch.get("batch", "")), int(orch.get("level") or 0),
                    float(c.get("last_ts", 0.0) or 0.0))

        cards = sorted(cards, key=_key)
    else:
        cards = _sub_cards(bus)  # bus.agents() 已按 last_ts 倒序 = 最近活动在上
    return [{"sid": str(c.get("sid", "")),
             "label": str(c.get("label") or "?"),
             "state": str(c.get("state") or ""),
             "error": str(c.get("error") or "")} for c in cards]


def _conv_items(bus: AgentEventBus, sid: str,
                scan: int = _CONV_SCAN) -> List[tuple]:
    """该智能体的对话条目 (时间序) — ('say', 文本, None) / ('tool', start, end)。

    tool_start 与紧随的同名 tool_end 配对成一个"动作"条目 (进行中 = end 为 None),
    这样一行就能读出"调了什么 + 结果如何", 不用上下两行对着看。
    """
    items: List[tuple] = []
    pending: Optional[AgentEvent] = None
    for e in bus.drain_recent(scan, sid):
        if e.kind == EventKind.SAY:
            text = str(e.data.get("text", "") or "").strip()
            if text:
                items.append(("say", text, None))
        elif e.kind == "tool_start":
            if pending is not None:
                items.append(("tool", pending.data, None))
            pending = e
        elif e.kind == "tool_end":
            end_tool = str(e.data.get("tool", ""))
            if pending is not None and str(pending.data.get("tool", "")) == end_tool:
                items.append(("tool", pending.data, e.data))
                pending = None
            else:
                # 只收到 end (中途进视图) — 自成一行, 不丢信息
                items.append(("tool", {"tool": end_tool}, e.data))
    if pending is not None:
        items.append(("tool", pending.data, None))
    return items


def _conv_item_lines(kind: str, first: Any,
                     second: Any) -> List[List[Tuple[str, str]]]:
    """单个条目 → 样式段行 (say 用 ⏺, 工具用 ✓/✗/▸, 与主区符号一致)。"""
    if kind == "say":
        chunks = _wrap_display(first, _CONV_W - 2)
        if not chunks:
            return []
        out = [[("class:fleet_run", "⏺ " + chunks[0])]]
        out.extend([("", "  " + c)] for c in chunks[1:])
        return out
    tool = str((first or {}).get("tool", "") or "?")
    args = str((first or {}).get("args_summary", "") or "").strip()
    if second is None:
        head = f"▸ {tool} {args}".strip() + " · 进行中"
        return [[("class:fleet_run", c)] for c in _wrap_display(head, _CONV_W)]
    ok = bool((second or {}).get("ok", (second or {}).get("success", False)))
    res = str((second or {}).get("result_summary", "") or "").strip()
    head = f"{'✓' if ok else '✗'} {tool}"
    if args:
        head += f" {args}"
    if res:
        head += f" → {res}"
    style = "class:fleet_ok" if ok else "class:fleet_err"
    return [[(style, c)] for c in _wrap_display(head, _CONV_W)]


def _conv_result_lines(data: Optional[Dict[str, Any]]) -> List[List[Tuple[str, str]]]:
    """终态行 — 段落的"说完/挂了"那一句 (summary 与 error 合并成一行人话)。"""
    if not data:
        return []
    ok = bool(data.get("success", False))
    state = str(data.get("state") or ("completed" if ok else "error"))
    human = _STATE_HUMAN.get(state, state)
    summary = str(data.get("summary", "") or "").strip()
    error = str(data.get("error", "") or "").strip()
    detail = summary
    if error and not ok:
        detail = f"{detail} · {error}" if detail else error
    elif error and not detail:
        detail = error
    head = f"{_icon(state)} {human}"
    if detail:
        head += f" · {detail}"
    style = "class:fleet_ok" if ok else "class:fleet_err"
    return [[(style, c)] for c in _wrap_display(head, _CONV_W)]


def render_conversation(bus: AgentEventBus, area: str = "main",
                        cursor: int = 0,
                        scan: int = _CONV_SCAN,
                        item_limit: int = _CONV_ITEMS
                        ) -> List[List[Tuple[str, str]]]:
    """对话视图 — 按智能体分段的组对话时间线 (默认渲染模式, 2026-10-29)。

    纯读 bus 快照 (与 fleet_view 其它渲染器同红线): 不 publish / 不改快照。
    段序: sub 按最近活动倒序 (最近在上); orch 按 (batch, level) 还原 DAG 先后。
    选中段 (sub 区的 cursor) 段头用 fleet_sel 高亮 — 与卡片视图的选中语义一致。
    """
    area = area if area in AREAS else "main"
    title = {"main": "■ 对话 · 主代理",
             "sub": "■ 对话 · 按智能体分段",
             "orch": "■ 对话 · 按编排批分段"}[area]
    lines: List[List[Tuple[str, str]]] = [[("class:fleet_title", title)]]
    parts = _conv_participants(bus, area)
    if not parts:
        lines.append([("class:fleet_dim", _CONV_EMPTY.get(area, _CONV_EMPTY["main"]))])
        return lines
    cur = max(0, min(cursor, len(parts) - 1))
    for idx, p in enumerate(parts):
        if idx > 0:
            lines.append([("", "")])
        icon = _icon(p["state"]) if p["state"] else "●"
        human = _STATE_HUMAN.get(p["state"], p["state"]) if p["state"] else ""
        head = f"{icon} {p['label']} ({p['sid'][:6]})"
        if human:
            head += f" · {human}"
        if p["error"]:
            head += f" · {_clip(p['error'], 30)}"
        head_style = ("class:fleet_sel" if (area == "sub" and idx == cur)
                      else "class:fleet_title")
        lines.append([(head_style, _trunc_w(head, _CONV_W))])

        items = _conv_items(bus, p["sid"], scan=scan)
        result = None
        for e in bus.drain_recent(scan, p["sid"]):
            if e.kind == EventKind.RESULT:
                result = e.data
        if not items and result is None:
            lines.append([("class:fleet_dim", "  （这一段还没有内容）")])
            continue
        shown = items[-item_limit:] if item_limit > 0 else items
        if len(items) > len(shown):
            lines.append([("class:fleet_dim",
                           f"  … 更早 {len(items) - len(shown)} 条已折叠")])
        for it in shown:
            lines.extend(_conv_item_lines(*it))
        lines.extend(_conv_result_lines(result))
    return lines


def split_view(bus: AgentEventBus, width: int = 100, cursor: int = 0,
               log_limit: int = 10, expanded_sid: str = "",
               expanded_keys: Optional[set] = None, expand_all: bool = False,
               ratio: float = 0.62) -> List[List[Tuple[str, str]]]:
    """设计稿§2 split — 左主对话 + 右子代理卡 并排 (CJK 感知列对齐, 中线分隔)。

    左列宽度按 ratio (默认 62%) 切, 两侧各自按显示列宽截断/补齐后中缝拼 "│"。
    纯渲染, 供 fleet_live 覆盖层 alt-screen 直接喂 lines_to_ansi。
    """
    left = render_main(bus, log_limit=log_limit, expanded=expanded_keys)
    width = max(40, int(width))
    left_w = max(8, int((width - 3) * ratio))
    right_w = max(8, width - 3 - left_w)
    # 2026-10-17 卡片块面化: 右栏传 render_sub(width=右栏宽), 块面自适应不破框
    # (fit_segs 截 36 列右栏时 52 宽块面右竖线必断 → 改自适应右栏宽)
    right = render_sub(bus, cursor=cursor, expanded_sid=expanded_sid,
                       log_limit=log_limit, expanded_keys=expanded_keys,
                       expand_all=expand_all, width=right_w)
    n = max(len(left), len(right))
    rows: List[List[Tuple[str, str]]] = []
    for i in range(n):
        lsegs = left[i] if i < len(left) else [("", "")]
        rsegs = right[i] if i < len(right) else [("", "")]
        lf = _fit_segs(lsegs, left_w)
        rf = _fit_segs(rsegs, right_w)
        # 中缝分隔线 + 两侧 1 格留白, 样式用 dim
        rows.append(lf + [("class:fleet_dim", "  │  ")] + rf)
    return rows


def render(area: str, bus: AgentEventBus, *, cursor: int = 0,
           expanded_sid: str = "", log_limit: int = 12,
           expanded_keys: Optional[set] = None, expand_all: bool = False,
           main_expanded: Optional[set] = None,
           mode: str = "cards") -> List[List[Tuple[str, str]]]:
    """三区统一入口 — 未知 area 回 main。M2: expanded_keys/expand_all 逐行展开。

    mode (2026-10-29): "chat" = 对话视图 (render_conversation, 产品默认 —
    FleetState.mode 默认 chat, 两个面板都显式传), "cards" = 旧仪表盘视图。
    本函数默认 cards 是**保守回退**: 不传 mode 的既有调用/测试行为零变化。
    """
    area = area if area in AREAS else "main"
    if mode == "chat":
        return render_conversation(bus, area=area, cursor=cursor)
    if area == "sub":
        return render_sub(bus, cursor=cursor, expanded_sid=expanded_sid,
                          log_limit=log_limit, expanded_keys=expanded_keys,
                          expand_all=expand_all)
    if area == "orch":
        return render_orch(bus, log_limit=log_limit)
    return render_main(bus, log_limit=log_limit, expanded=main_expanded)


# 面板底行提示 (pt_app 拼进 fleet 面板末行; total=子区卡片数)。2026-10-18 追加 PgUp/PgDn 滚动提示。
_SCROLL_HINT = "PgUp/PgDn 滚动"

# 视图 pill (2026-10-18 P2: 设计稿§2 footer 状态胶囊 — 当前视图一眼可见)
_VIEW_PILL = {
    "split": "[分屏]",
    "detail": "[子代理详情]",
}

def _view_pill(view: str, area: str) -> str:
    """当前视图 pill 文本 (orch 全屏 / 主对话兜底)。"""
    if view == "split" or view == "detail":
        return _VIEW_PILL[view]
    if area == "orch":
        return "[编排 DAG]"
    return "[主对话]"

def hint(area: str, total: int, cursor: int, view: str = "",
         mode: str = "") -> str:
    """面板底行提示 (pt_app 拼进 fleet 面板末行; total=子区卡片数)。

    2026-10-18 P2: 可选 view — 传入时行首挂当前视图 pill ([分屏]/[子代理详情]/[编排 DAG]/[主对话]),
    设计稿§2 footer 胶囊; 不传向后兼容 (pt_app 面板无 pill, 无签名破坏)。
    2026-10-29: 可选 mode — 挂 [对话]/[卡片] 并提示 v 键 (对话视图是新的产品默认)。
    """
    pill = f"{_view_pill(view, area)} " if view else ""
    if mode == "chat":
        pill = "[对话] " + pill
    elif mode == "cards":
        pill = "[卡片] " + pill
    key_hint = "v 对话/卡片 · "
    if area == "orch":
        return (f"{pill}编排 DAG · 1/2/3 切区 · 2 回子代理 · ←→/tab 循环 · {key_hint}"
                f"o 全展/全收 · {_SCROLL_HINT} · ESC 收起")
    if area == "sub":
        return (f"{pill}↑↓ 选 {min(cursor + 1, total or 1)}/{max(total, 1)} · ENTER 查看 · "
                f"{key_hint}o 全展/全收 · ←→/tab 切区 · {_SCROLL_HINT} · ESC 收起")
    return (f"{pill}1/2/3 或 ←→/tab 切区 · {key_hint}o 全展/全收 · "
            f"{_SCROLL_HINT} · ESC 收起")
