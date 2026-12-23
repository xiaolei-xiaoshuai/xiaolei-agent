"""StreamView — 方案 A「单流时间线」执行期渲染器 (2026-10-28, 用户拍板"就这么做")。

替代 cli/fleet_live.py 全屏覆盖层 (alt-screen + fd 级静音 dup2 + 键读线程 + 帧缓存
指纹 + 鼠标 SGR 命中表 — 四层补丁, 见 Hermes执行记录 2026-10-13/10-17/10-18)。

设计 (演示页 /Users/Admin/Desktop/小雷版Agent-TUI方案A-单流时间线演示.html 已验收):
  1. **不打断流**: 不开覆盖层、不静音 fd、不动 termios、不起键读线程。
     主打印流 (react_core M1 人话工具行 `◆ tool · 意图 · ✓` + 结果摘要行) 原样就是
     时间线本身, 零改动。
  2. **子代理 = 流内的行**:
     - 真实子代理起跑 (STATE state=running) → 落定标题行 `● [label] 任务 — 已起跑`;
     - 并发子代理/编排等待共用**一行活动线**, `\r` 原地重写:
       `[HH:MM:SS] ⠸ [analyze #1] 读 server/handlers.py · 2/15 · 31s | ⧗ [b1] 依赖分析`;
     - RESULT → 落地终态行 `✓ [name ✓完成] N 工具 · Xs · 交付: …` / `✗ … + 错误首行`。
  3. **撕屏控制 (替代 fd 静音的角色) — 单一书写者纪律**:
     - 活动线只在**前台窗口** (主代理阻塞在工具调用内: main TOOL_START 已 publish、
       TOOL_END 未到) 启用。bus publish → 订阅回调 → 主代理 print 同在 asyncio 单线程,
       顺序保证: main TOOL_END 先触发 _settle_park() 落定活动线, M1 行才打印。
     - 后台窗口 (main 空闲 while 后台子代理跑) → 子代理事件直接落定行, 不原地重写。
     - spinner (main 思考 8帧/秒 \r 帧) 与活动线同抢底部行: core/ui/spinner.py 增加
       活跃计数; spinner 活跃期零写屏 (只更新状态, 下一落定时机冲延迟队列)。
  4. **基础设施噪音降噪**: provider 429 已有结构化 bus 事件 (EventKind.THROTTLE,
     llm_backend 已发); 其余引擎 WARNING (全后端不可用/限速排队 fail-open/恢复重试)
     经 cli/logging_system._InfraNoiseFilter 在**活动存续期**汇入计数器, 与 THROTTLE
     合并为一条 `△ 基础设施事件 ×N (最新: …) — 详情见日志` 摘要, 随落定时机打印。
     文件日志照旧全量。**口径不重复**: 429 退避类日志消息不汇入 (THROTTLE 已计)。
  5. **状态口径唯一**: 每轮末 (main ROUND 事件) 一条 dim M3 行 (单一来源
     events.status_line); 收尾状态栏由 chat_handler._print_step_lines 只打一次。
  6. **时间锚**: 每行 `HH:MM:SS` — 重复调用与渲染 bug 一眼分清。

门控: 本工厂向非 TTY/CI 收敛为 no-op; XIAOLEI_STREAM_VIEW=0 → 外层
(chat_handler._fleet_live_guard) 回退 legacy 全屏覆盖层。

红线: 旁路失败绝不改变主流程 — _on_bus_event 全 try 包; bus.reset() 会清订阅者
(events.py 契约), 收尾/退订均已覆盖。测试注入 out/now 可无终端驱动。
"""
from __future__ import annotations

import asyncio
import os
import shutil
import sys
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from core.multi_agent_v2.agents.subagent import events as _sub_events
from core.multi_agent_v2.agents.subagent.events import MAIN_AGENT_SID, EventKind

# ── 样式 (对齐 react_core M1 行的 ANSI 习惯, 不引 Rich) ──
_DIM = "\033[2m"
_DIM_END = "\033[0m"
_GREEN = "\033[32m"
_RED = "\033[31m"
_YELLOW = "\033[33m"
_CYAN = "\033[36m"
_SPIN_FRAMES = ["⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏", "⠋"]

# 活动线重绘周期 (elapsed 刷新; 事件驱动为主, 定时器只补秒数)
_TICK_S = 1.0

# THROTTLE 合并行的说明尾巴
_INFRA_NOTE = "自动退避重试中 — 详情见日志"


def _is_wide(ch: str) -> bool:
    try:
        import unicodedata as _u
        return _u.east_asian_width(ch) in ("F", "W")
    except Exception:
        return False


def _dcol_trunc(text: str, max_cols: int) -> str:
    """CJK 感知截断至显示列宽 (宽字符=2), 超宽以 '…' 收尾。纯函数。"""
    if max_cols <= 0:
        return ""
    cols = 0
    for i, ch in enumerate(text):
        w = 2 if _is_wide(ch) else 1
        if cols + w > max_cols:
            return text[:i] + "…"
        cols += w
    return text


def _hk(now_fn: Callable[[], float]) -> str:
    """时间锚 HH:MM:SS (wall clock — 与 logging 时间戳同源口径)。"""
    try:
        return time.strftime("%H:%M:%S", time.localtime(now_fn()))
    except Exception:
        return "--:--:--"


def _clip(text: str, cap: int) -> str:
    flat = " ".join(str(text or "").split())
    if len(flat) <= cap:
        return flat
    return flat[:cap - 1] + "…"


def _dw(text: str) -> int:
    """显示宽度 — 与 _dcol_trunc 同口径 (CJK/全角 = 2)。"""
    return sum(2 if _is_wide(ch) else 1 for ch in str(text or ""))


def _padw(text: str, cols: int) -> str:
    """按显示列宽右补空格 (超宽先截断); 块面边框对齐的唯一来源。"""
    s = _dcol_trunc(str(text or ""), cols) if _dw(text) > cols else str(text or "")
    return s + " " * max(0, cols - _dw(s))


def _task_slice(task: str, fallback: str, cols: int = 18) -> str:
    """任务 → 块标题用的短名 (`分析 core/ 下所有…` 而非 profile 名 `general #2`)。

    只取第一分句 (逗号/句号/分号/项目符号), 再按显示列宽截断。纯函数, 零 I/O。
    """
    t = " ".join(str(task or "").split())
    if t:
        for sep in ("，", "。", "；", ";", ",", "·", "：", ":", "（", "(", "\n"):
            i = t.find(sep)
            if 0 < i < 60:
                t = t[:i]
                break
        t = t.strip()
    if not t:
        return str(fallback or "") or "sub"
    return _dcol_trunc(t, cols)


class StreamView:
    """执行期单流渲染器 — 纯旁路; 注入 out/now/bus 可无终端单测。

    终端纪律 (全部写出方同在事件循环线程):
      - 落定行 = 带 \n 的完整行 (永远安全);
      - 活动线 = 唯一无 \n 行, 且只在 main_tool_open>0 (主代理阻塞在工具内) 存在,
        spinner 活跃期不写屏。
      - 关闭时 (guard exit) 落定活动线 + 冲延迟队列 → 流零丢失。
    """

    def __init__(self, out: Optional[Any] = None, bus=None,
                 now: Optional[Callable[[], float]] = None) -> None:
        self._out = out if out is not None else sys.stdout
        self._now = now if now is not None else time.time
        self._bus = bus
        # 测试预外通道: 任一依赖被显式注入 → 门控跳过 TTY (见 _gate_ok)
        self._injected = (out is not None) or (bus is not None) or (now is not None)
        # 2026-10-30: TUI 日志桥接管 stdout 时, 即使当前 sys.stdout 不是 TTY,
        # 仍按"可活块"处理 (哨兵由 LogBuffer.feed 解析)。
        # 旧门控只看 isatty, 结果在 TUI 里全走 _NoopView, 块完全不画 (用户现场)。
        try:
            from cli import tui_bridge as _tb
            self._injected = self._injected or _tb.live_blocks_on()
        except Exception:
            pass
        self._active = False
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        # 短名 (label 重复 → "label #n" 去歧义, 对齐演示页 [analyze #1])
        self._short: Dict[str, str] = {}
        self._flow: Dict[str, Dict[str, Any]] = {}
        # 活动线状态
        self._parked = False
        self._parked_text = ""
        self._main_tool_open = 0
        # 延迟队列 (spinner 活跃期只攒不写)
        self._deferred: List[str] = []
        # 基础设施事件合并 (THROTTLE + logging 通道 note_infra)
        self._infra_n = 0
        self._infra_last = ""
        # tick 链
        self._tick_on = False

    # ── async CM ───────────────────────────────────────────────────

    async def __aenter__(self):
        if self._gate_ok():
            try:
                if self._bus is None:
                    from core.multi_agent_v2.agents.subagent.events import get_event_bus
                    self._bus = get_event_bus()
                self._bus.subscribe(self._on_bus_event)
            except Exception:
                self._bus = None
                return self
            self._active = True
            # 活块: TUI 日志桥接管 stdout 时, 块行存"引用"而非文本 (渲染时现算)。
            # 非 TUI 走静态块, 行为与以前一致。
            try:
                from cli import tui_bridge as _tb
                _tb.set_live_block_provider(self.block_line)
            except Exception:
                pass
            global _ACTIVE_VIEW
            if _ACTIVE_VIEW is None:
                _ACTIVE_VIEW = self
            try:
                self._loop = asyncio.get_running_loop()
            except RuntimeError:
                self._loop = None
            self._start_tick()
        return self

    async def __aexit__(self, exc_type, exc, tb):
        if not self._active:
            return False
        self._active = False
        global _ACTIVE_VIEW
        if _ACTIVE_VIEW is self:
            _ACTIVE_VIEW = None
        # 注销活块 provider → 已落账的 LiveRef 冻结在最后一次解析出的文本
        # (块不消失, 停在收尾状态)。
        try:
            from cli import tui_bridge as _tb
            _tb.set_live_block_provider(None)
        except Exception:
            pass
        # 收尾: 先关前台窗口 (防 _emit_settled 把活动线重新 park 成悬空 \r 行),
        # 再冲延迟队列 + 最后一条基础设施摘要 (收尾 LLM 调用期间的 429 常落在
        # 最后一个 main TOOL_END 之后 — 不冲就丢), 最后落定活动线。
        self._main_tool_open = 0
        self._flush_deferred(force=True)
        self._flush_infra()
        self._settle_park(final=True)
        self._stop_tick()
        if self._bus is not None:
            try:
                self._bus.unsubscribe(self._on_bus_event)
            except Exception:
                pass
        return False

    def _gate_ok(self) -> bool:
        """门控 (工厂与 __aenter__ 共用): posix + 双 TTY + bus 可导入。

        测试预外通道 (注入了 out/bus/now) 跳过 TTY 检查 — 单测可无终端驱动。
        """
        try:
            if os.name != "posix" and not self._injected:
                return False
            if not self._injected and not (sys.stdin.isatty() and sys.stdout.isatty()):
                return False
            if self._bus is None:
                from core.multi_agent_v2.agents.subagent.events import get_event_bus
                get_event_bus()
        except Exception:
            return False
        return True

    # ── bus 事件入口 (旁路红线: 异常全吞) ────────────────────────

    def _on_bus_event(self, ev) -> None:
        if not self._active:
            return
        try:
            self._dispatch(ev)
        except Exception:
            pass

    def _dispatch(self, ev) -> None:
        """事件 → 渲染决策。顺序红线: 任何 settle/print 之前先 flush 延迟。"""
        sid = str(getattr(ev, "agent_sid", "") or "")
        kind = getattr(ev, "kind", "")
        data = dict(getattr(ev, "data", {}) or {})
        if kind == EventKind.THROTTLE:
            # 429 限流退避 — llm_backend 固定以 "main" sid 发布, 不能依赖 sid 分支
            # (会被主代理事件路径吞掉), 事件一来源先摘走。
            self._note_throttle(data)
            return
        if sid == MAIN_AGENT_SID:
            if kind == EventKind.TOOL_START:
                self._flush_deferred()
                self._main_tool_open += 1
                self._settle_park()
            elif kind == EventKind.TOOL_END:
                self._main_tool_open = max(0, self._main_tool_open - 1)
                self._flush_deferred()
                self._flush_infra()
                self._settle_park()
            elif kind == EventKind.ROUND:
                self._flush_deferred()
                self._settle_park()
                self._print_round_status()
            else:
                # main STATE/RESULT/PHASE/MESSAGE: 安全落定即可
                self._flush_deferred()
                self._settle_park()
            return
        # ── 子代理 / 编排侧 ──
        if kind == EventKind.STATE:
            self._note_state(sid, ev, data)
        elif kind == EventKind.TOOL_START:
            self._note_tool(sid, ev, data, is_end=False)
        elif kind == EventKind.TOOL_END:
            self._note_tool(sid, ev, data, is_end=True)
        elif kind == EventKind.RESULT:
            self._note_result(sid, data)
        elif kind == EventKind.ROUND:
            self._note_round(sid, ev, data)
        # PHASE/MESSAGE of subs: 静默 (活动线/action 已覆盖)

    # ── 状态面 ─────────────────────────────────────────────────────

    def _register(self, sid: str, label: str, task: str,
                  orch: Optional[dict] = None) -> dict:
        """建短名 + 快照位; label 并发去歧义 'name #n'。"""
        base = " ".join(str(label or "").split()) or "sub"
        base = base.split(".")[-1] if base.endswith(".py") else base
        nth = 1 + sum(1 for v in self._short.values()
                      if v == base or str(v).startswith(base + " #"))
        short = base if nth == 1 else f"{base} #{nth}"
        self._flow[sid] = {
            "short": short, "label": str(label or ""), "task": str(task or ""),
            "first_ts": self._now(), "last_ts": self._now(),
            # 2026-10-30: 终态时刻 — done 块的秒数必须钉在这里, 不能继续 now-first_ts
            # (块是活块, 每次重绘都现算 → 一直涨到会话收尾: 实跑 300s 显示成 1038s)
            "ended_ts": None,
            "action": "", "rounds": 0, "max_rounds": 0,
            "tools_done": 0, "tools_ok": 0,
            "state": "", "orch": dict(orch) if orch else None,
            "announced": False, "done": False,
            "success": None, "summary": "", "error": "", "files": [],
        }
        self._short[sid] = short
        return self._flow[sid]

    def _entry(self, sid: str, ev=None, orch: Optional[dict] = None) -> Optional[dict]:
        e = self._flow.get(sid)
        if e is not None:
            return e
        if ev is None:
            return None
        return self._register(
            sid, str(getattr(ev, "agent_label", "") or ""),
            " ".join(str(getattr(ev, "agent_task", "") or "").split()), orch)

    # ── 子代理事件处理 ────────────────────────────────────────────

    def _is_pseudo(self, sid: str) -> bool:
        return sid.startswith("orch:")

    def _note_state(self, sid: str, ev, data: dict) -> None:
        orch = data.get("orch") if isinstance(data.get("orch"), dict) else None
        state = str(data.get("state", "") or "")
        e = self._flow.get(sid)
        if e is None:
            if self._is_pseudo(sid):
                return  # 伪卡: 编排 pending — 活动线里由 ⧗ 段呈现, 不占标题行
            e = self._register(
                sid, str(getattr(ev, "agent_label", "") or ""),
                " ".join(str(getattr(ev, "agent_task", "") or "").split()), orch)
        e["state"] = state or e["state"]
        e["last_ts"] = self._now()
        if state == "running" and not self._is_pseudo(sid) and not e["announced"]:
            e["announced"] = True
            # 2026-10-30: 起跑落一个块 (地标), 不再只是单行标题。
            # 只有前 3 个能拿到块位 (与活动线上限同口径) — 第 4 个起只留标题行,
            # 由活动线的 `+N` 段交代, 不静默消失。
            if self._box_slots_left():
                e["boxed"] = True
                self.print_block(self._block_lines(e, sid))
            else:
                e["no_box"] = True
                self._emit_settled(self._compose_heading(e, sid))

    def _note_tool(self, sid: str, ev, data: dict, is_end: bool) -> None:
        if self._is_pseudo(sid):
            return  # 编排伪卡没有工具事件 (真卡接管后才有)
        e = self._entry(sid, ev)
        if e is None:
            return
        e["last_ts"] = self._now()
        action = (" ".join(str(data.get("intent", "") or "").split())
                  or " ".join(str(data.get("args_summary", "") or "").split())
                  or str(data.get("tool", "") or "") or e["action"])
        if not is_end:
            e["action"] = action
            # 前台窗口 (main 阻塞在工具内) 才允许原地重写活动线; 后台窗口绝不 park
            # (main 的 print 时机不可预知, 会接在活动线后面撕行 — 布局红线的反面)。
            if self._main_tool_open > 0 and not self._spinner_busy():
                self._render_park()
            else:
                e["dirty"] = True   # 状态已记; END 落定行 / 下一个前台事件都会体现
            return
        # TOOL_END
        ok = bool(data.get("ok", data.get("success", False)))
        e["tools_done"] = int(e.get("tools_done", 0) or 0) + 1
        e["tools_ok"] = int(e.get("tools_ok", 0) or 0) + (1 if ok else 0)
        e["action"] = action or e["action"]
        if self._main_tool_open > 0 and not self._spinner_busy():
            self._render_park()
            return
        # 后台/spinner 忙 → 落定一行 (spinner 忙则进延迟队列)
        line = self._compose_tool_end(e, sid, data, ok)
        self._emit_settled(line)

    def _note_round(self, sid: str, ev, data: dict) -> None:
        """子代理轮末 → 活动线轮次段。

        2026-10-28 自查补口: 原先 r/max 只从 `bus.agents()` 卡快照取, 卡未建/未刷新
        (含 FakeBus 单测) 就只剩 `· Xs`。ROUND 事件本身带 rounds_done/max ——
        以事件为主源、卡快照为兜底, 活动线轮次不再依赖渲染时机。
        """
        if self._is_pseudo(sid):
            return
        e = self._entry(sid, ev)
        if e is None:
            return
        try:
            e["rounds"] = int(data.get("rounds_done", e.get("rounds", 0)) or 0)
            e["max_rounds"] = int(data.get("max", e.get("max_rounds", 0)) or 0)
            e["last_ts"] = self._now()
        except Exception:
            return

    def _note_result(self, sid: str, data: dict) -> None:
        """终态行 — 前台先落定活动线再打终态行 (时序红线: 终态 = 流内该代理最后一条)。"""
        if self._is_pseudo(sid):
            return  # 伪卡取消/超时: 静默 (真卡终态即将覆盖, 终态行只出一次)
        e = self._flow.get(sid)
        if e is None:
            e = self._register(
                sid, " ".join(str(data.get("label", "") or "").split()),
                " ".join(str(data.get("task", "") or "").split()),
                data.get("orch") if isinstance(data.get("orch"), dict) else None)
        e["state"] = str(data.get("state", "") or "") or e["state"]
        e["success"] = bool(data.get("success", False))
        e["summary"] = str(data.get("summary", "") or "")
        e["error"] = str(data.get("error", "") or "")
        e["files"] = [str(f) for f in (data.get("files") or [])][:10]
        e["done"] = True
        e["ended_ts"] = self._now()      # 终态时刻 — 块秒数钉死在这 (见 _block_rows)
        e["last_ts"] = self._now()
        line = self._compose_result(e, sid)
        self._settle_park()          # 前台遗留活动线先落成历史行 (终态排其下)
        self._emit_settled(line)     # spinner 忙时内部进延迟队列, 不重复入队

    def _note_throttle(self, data: dict) -> None:
        provider = _clip(data.get("provider", "模型"), 20)
        bk = str(data.get("backoff_s", "") or "").strip()
        self._infra_n += 1
        self._infra_last = f"{provider} 429 退避 {bk}s"

    # logging 侧入口 (由 cli/logging_system._InfraNoiseFilter 调)
    def note_infra(self, msg: str) -> None:
        if not self._active:
            return
        self._infra_n += 1
        self._infra_last = _clip(msg, 80)

    # ── 落定时机辅助 (spinner 活跃 = 推迟) ───────────────────────

    def _emit_settled(self, line: str) -> None:
        """落定行统一出口: spinner 忙 → 延迟队列; 否则活动线先落定, 再从行头打印。

        单一书写者纪律: 活动线是流内唯一非 `\\n` 行。任何落定行 (标题/终态/
        工具落定/`△` 摘要) 必须先把它落定成历史行再写 —— 否则会拼在活动线
        尾巴上 (2026-10-28 自查: `_flush_infra` 在 park 窗口内正好走这条路)。
        打完再把实时活动线放回底部 (tick 继续刷新), 观感不断档。
        """
        if self._spinner_busy():
            self._deferred.append(line + "\n")
            return
        self._settle_park()
        self._flush_deferred()
        self._print_now(line)
        if (self._main_tool_open > 0 and not self._spinner_busy()
                and self._running_real()):
            self._render_park()

    def print_block(self, lines: List[str]) -> None:
        """流内块输出（起跑块 / `/agent <id>` 查看器用）— 不接管屏幕，只插一段。

        顺序红线与 `_emit_settled` 一致: 活动线先落定 → 冲延迟队列 → 整块逐行
        打印 → 再把活动线放回底部（tick 继续刷新）。块内行必须是已落定文本，
        绝不带 `\\r`（否则会与活动线互相覆盖）。

        2026-10-30: spinner 活跃期整块进延迟队列 —— 块是**多行**, 不能像单行那样
        只靠 `_emit_settled` 的排队 (那边一次只排一行, 逐行排会被别的落定行插队
        撕散块面)。"spinner 忙时零写屏" 的终端纪律因此保持不变。
        """
        if not self._active:
            return
        if self._spinner_busy():
            self._deferred.extend(str(ln) + "\n" for ln in lines)
            return
        self._settle_park()
        self._flush_deferred(force=True)
        for ln in lines:
            self._print_now(str(ln))
        if (self._main_tool_open > 0 and not self._spinner_busy()
                and self._running_real()):
            self._render_park()

    def settle_for_print(self) -> None:
        """外部通道（日志 handler / SimpleLogger print）写 stdout 前调用 ——
        把挂在底部的活动线先落定成历史行，防止 `\\r` 行被日志接在尾巴上撕成一行。

        真机（2026-10-28 20:03 /task）：`MCP filesystem …只放行 /tmp` 那条
        WARNING 不走 `_INFRA_KEYS` 折叠、直接经 console handler print 到 stdout，
        撞在正挂着的活动线上 → `…· 40s2026-10-28 …WARNING…` 粘成一行。

        红线：只在活动线**正挂着**时落定一次（幂等，`_settle_park` 内部
        `if not self._parked: return`）；view 未激活 → 调用方 `active_stream_view()`
        拿到 None 根本不会调到这里。落定后不在此处放回 —— 由 `_tick` 在下一个
        1s 周期把活动线重绘回底部（前台窗口 + spinner 不忙时），避免"日志一出现
        活线就消失到下一个事件"的断档。
        """
        if not self._parked:
            return
        self._settle_park()
        self._flush_deferred()

    def _flush_deferred(self, force: bool = False) -> None:
        """延迟行冲出。force=True 仅 guard 收尾用 (spinner 判定可能过期, 不丢流)。"""
        if not self._deferred or (self._spinner_busy() and not force):
            return
        lines = list(self._deferred)
        self._deferred = []
        for line in lines:
            self._print_now(line)

    def _flush_infra(self) -> None:
        if self._infra_n <= 0:
            return
        line = self._compose_infra()
        self._infra_n = 0
        self._infra_last = ""
        if line:
            self._emit_settled(line)

    # ── 渲染组合 (纯函数, 单测直喂) ──────────────────────────────

    def _spinner_busy(self) -> bool:
        try:
            from core.ui.spinner import active_count
            return active_count() > 0
        except Exception:
            return False

    def _layout_cols(self) -> int:
        try:
            cols = int(shutil.get_terminal_size((100, 24)).columns)
        except Exception:
            cols = 100
        return max(20, cols - 2)

    def _running_real(self) -> List[Tuple[str, dict]]:
        """真实 running 子代理 (伪卡 orch: 不进 _flow, 不会误入此列表)。"""
        return [(sid, e) for sid, e in self._flow.items()
                if not e["done"] and e["state"] in ("", "running", "pending")]

    def _pending_orch(self, cards: Optional[dict] = None) -> List[dict]:
        """编排未起跑任务 (bus 伪卡) → ⧗ 段。"""
        pend: List[dict] = []
        try:
            for sid, c in (cards or self._agent_cards()).items():
                if sid.startswith("orch:") and \
                        str(c.get("state", "")) in ("pending", "running"):
                    orch = c.get("orch") or {}
                    pend.append({"sid": sid,
                                 "short": _clip(orch.get("task_id", sid.split(":")[-1]) or sid, 14),
                                 "desc": _clip(orch.get("description", c.get("task", "")), 24)})
        except Exception:
            pass
        return pend

    def _agent_cards(self) -> Dict[str, dict]:
        """bus 卡片快照 → {sid: card}; 失败/未订 bus → 空。"""
        try:
            return {str(c.get("sid", "")): c for c in (self._bus.agents() if self._bus else [])}
        except Exception:
            return {}

    def _compose_live(self) -> str:
        """活动线文面 (无 \r/无 ANSI 封装): 段式 `icon name 动作 · r/max · Xs`。"""
        now = self._now()
        cards = self._agent_cards()
        parts: List[str] = []
        for sid, e in self._running_real():
            short = self._short.get(sid, sid)
            card = cards.get(sid) or {}
            # 轮次: ROUND 事件为主源 (该代理自己的轮末), 卡快照兜底
            r = int(e.get("rounds", 0) or 0) or int(card.get("rounds", 0) or 0)
            mx = int(e.get("max_rounds", 0) or 0) or int(card.get("max_rounds", 0) or 0)
            el = max(0.0, now - float(e.get("first_ts", 0) or now))
            body = f"● {short}"
            what = _clip(e.get("action", ""), 40)
            if what:
                body += f" {what}"
            tail = f"· {r}/{mx} · {el:.0f}s" if mx else f"· {el:.0f}s"
            parts.append(f"{body} {tail}")
        for c in self._pending_orch(cards):
            parts.append(f"⧗ {c['short']} {c['desc']}")
        if not parts:
            return ""
        fr = _SPIN_FRAMES[int(now) % len(_SPIN_FRAMES)]
        body = " | ".join(parts[:3])
        # 2026-10-30: 第 4 个起不再静默消失 — 折成 `+N` 段交代 (块位只有 3 个)。
        if len(parts) > 3:
            body += f" | +{len(parts) - 3}"
        return f"{fr} {body}"

    def _compose_heading(self, e: dict, sid: str) -> str:
        short = self._short.get(sid, sid)
        return (f"[{_hk(self._now)}] {_CYAN}●{_DIM_END} [{short}] "
                f"{_clip(e['task'], 48)} — 已起跑")

    # ── 起跑块 (2026-10-30): 子代理在地标上, 不只是一行标题 ──────

    _BOX_SLOTS = 3          # 同时最多几个块 (与活动线上限同口径)

    def _box_slots_left(self) -> bool:
        used = sum(1 for v in self._flow.values()
                   if v.get("boxed") and not v.get("done"))
        return used < self._BOX_SLOTS

    def _block_lines(self, e: dict, sid: str) -> List[str]:
        """块 → 输出行。TUI 日志桥接管时输出哨兵行 (渲染时现算 = 活块)。

        非 TUI (真终端/管道/测试) 输出静态文本, 行为与块化前等价。
        """
        rows = self._block_rows(e, sid)
        try:
            from cli import tui_bridge as _tb
            if _tb.live_blocks_on():
                return [_tb.live_marker(sid, i) for i in range(len(rows))]
        except Exception:
            pass
        return rows

    def block_line(self, sid: str, row: int) -> str:
        """活块文本来源 — **渲染路径调用, 只读内存** (红线: 不碰盘/不跑子进程)。"""
        e = self._flow.get(sid)
        if e is None:
            return ""
        rows = self._block_rows(e, sid)
        return rows[row] if 0 <= row < len(rows) else ""

    def _block_rows(self, e: dict, sid: str) -> List[str]:
        """块面 4 行: 顶 (名字+入口提示) / 任务 / 实时进度 / 底。纯字符串运算。"""
        width = max(40, min(self._layout_cols() - 2, 96))
        name = _task_slice(e.get("task", ""), self._short.get(sid, sid))
        label = self._short.get(sid, "") or ""
        done = bool(e.get("done"))
        ok = bool(e.get("success", False))
        if done:
            icon, ic = ("✓", _GREEN) if ok else ("✗", _RED)
        else:
            icon, ic = ("●", _CYAN)

        # 顶行 `╭─ ● 名字 · 标签 ───── 点击/⏎ 查看 ─╮`
        # 2026-10-30: 用户现场「那个方块点不动」→ 鼠标点块已接线, 提示同步给"点击"。
        hint = " 点击/⏎ 查看 "
        head_plain = f"╭─ {icon} {name}"
        if label:
            head_plain += f" · {label}"
        head_plain += " "
        fill = width - _dw(head_plain) - _dw(hint) - 2
        if fill < 3:                      # 窄屏 / 长名字 → 丢掉入口提示
            hint = ""
            fill = max(0, width - _dw(head_plain) - 2)
        head = f"{_DIM}╭─ {_DIM_END}{ic}{icon}{_DIM_END} {name}"
        if label:
            head += f"{_DIM} · {label}{_DIM_END}"
        head += " "
        top = (head + f"{_DIM}{'─' * fill}{_DIM_END}"
               + (f"{_YELLOW}{hint}{_DIM_END}" if hint else "")
               + f"{_DIM}─╮{_DIM_END}")

        body_w = width - 4
        task_row = f"{_DIM}│ {_DIM_END}{_padw('任务: ' + str(e.get('task', '')), body_w)}{_DIM} │{_DIM_END}"

        if done:
            # 2026-10-30: 必须用 ended_ts —— 块是活块, 每次重绘都会重算这一行。
            # 旧实现 `now - first_ts` 让 300s 的失败块一路涨到 1038s (到会话收尾),
            # 同一次失败在块面和落定行 (_compose_result) 出现两个不同秒数。
            _end = e.get("ended_ts")
            el = max(0.0, float(_end or self._now()) - float(e.get("first_ts", 0) or self._now()))
            # 文案必须跟 icon 一致: error 块写「完成」是自相矛盾 (实跑 ✗ + 完成)
            # 2026-10-31: 交付物在盘上、只缺自检 → 「已交付·缺自检」(黄), 不写「终止」
            _delivery = str(e.get("delivery", "") or "")
            if ok:
                _word, _col = "完成", _GREEN
            elif _delivery == "delivered_unverified":
                _word, _col = "已交付·缺自检", _YELLOW
            else:
                _word, _col = "终止", _RED
            live_plain = f"{_word} · {int(e.get('tools_done', 0) or 0)} 工具 · {el:.0f}s"
            live = (f"{_DIM}│ {_DIM_END}{_col}{_padw(live_plain, body_w)}{_DIM_END}"
                    f"{_DIM} │{_DIM_END}")
        else:
            el = max(0.0, self._now() - float(e.get("first_ts", 0) or self._now()))
            r = int(e.get("rounds", 0) or 0)
            mx = int(e.get("max_rounds", 0) or 0)
            what = _dcol_trunc(str(e.get("action", "") or "已起跑"), max(12, body_w - 16))
            live_plain = f"{what} · {r}/{mx} · {el:.0f}s" if mx else f"{what} · {el:.0f}s"
            live = (f"{_DIM}│ {_DIM_END}{_padw(live_plain, body_w)}"
                    f"{_DIM} │{_DIM_END}")

        bottom = f"{_DIM}╰{'─' * (width - 2)}╯{_DIM_END}"
        return [top, task_row, live, bottom]

    def _compose_tool_end(self, e: dict, sid: str, data: dict, ok: bool) -> str:
        """子代理 TOOL_END → 后台模式的落定行 (人话: 意图/参数摘要 + 结果首行)。"""
        short = self._short.get(sid, sid)
        what = _clip(e.get("action", ""), 60)
        summ = _clip(data.get("result_summary", ""), 120)
        icon = f"{_GREEN}✓{_DIM_END}" if ok else f"{_RED}✗{_DIM_END}"
        suffix = f" · {summ}" if summ else ""
        return (f"[{_hk(self._now)}] ⇢ [{short}] {what} · {icon}{suffix}")

    def _compose_result(self, e: dict, sid: str) -> str:
        short = self._short.get(sid, sid)
        ok = bool(e.get("success", False))
        # 2026-10-31 (05e7ee0fe8df 现场): 交付物已落盘、只是自检/验证没做齐时不许写
        # `✗ 未完成` —— 文件明明在桌面, 用户看到 ✗ 会以为白干一场。改画
        # 「⚠ 已交付·缺自检」: 事实(交付了) + 缺什么(自检)一次说清。
        _delivery = str(e.get("delivery", "") or "")
        _partial_delivery = (not ok) and _delivery == "delivered_unverified"
        el = max(0.0, self._now() - float(e.get("first_ts", 0) or self._now()))
        tools_n = int(e.get("tools_done", 0) or 0)
        if ok:
            head = f"{_GREEN}✓{_DIM_END} [{short} ✓完成]"
        elif _partial_delivery:
            head = f"{_YELLOW}⚠{_DIM_END} [{short} ⚠已交付·缺自检]"
        else:
            head = f"{_RED}✗{_DIM_END} [{short} ✗终止]"
        seg = f"{head} {tools_n} 工具 · {el:.0f}s"
        files = e.get("files") or []
        if files:
            seg += f" · 交付: {', '.join(files[:3])}"
        else:
            summ = _clip(e.get("summary", ""), 96)
            if summ:
                seg += f" · {summ}"
        if not ok:
            err = _clip(e.get("error", ""), 100)
            if err:
                seg += f" · {err}"
        return f"[{_hk(self._now)}] {seg}"

    def _compose_infra(self) -> str:
        latest = self._infra_last or "模型限流/退避"
        return (f"[{_hk(self._now)}] {_YELLOW}△{_DIM_END} 基础设施事件 ×"
                f"{self._infra_n} — 最新: {latest} — {_INFRA_NOTE}")

    # ── 写出 / 活动线 ─────────────────────────────────────────────

    def _print_now(self, line: str) -> None:
        try:
            self._out.write(line + "\n")
            self._out.flush()
        except Exception:
            pass

    def _render_park(self) -> None:
        """前台窗口: \r + 活动线 + 清尾 (唯一非 \n 行, 单一书写者)。"""
        if not self._active:
            return
        text = self._compose_live()
        if not text:
            self._settle_park()
            return
        line = f"  {_DIM}{_dcol_trunc(text, self._layout_cols() - 2)}{_DIM_END}"
        self._write("\r" + line + "\x1b[K")
        self._parked = True
        self._parked_text = text

    def _settle_park(self, final: bool = False) -> bool:
        """活动线落定为流内历史行 (重写内容 + \n); 返回本次是否落过。"""
        if not self._parked:
            return False
        self._parked = False
        keep = self._parked_text
        self._parked_text = ""
        line = f"  {_DIM}{_dcol_trunc(keep, self._layout_cols() - 2)}{_DIM_END}"
        self._write("\r" + line + "\x1b[K\n")
        return True

    def _write(self, text: str) -> None:
        try:
            self._out.write(text)
            self._out.flush()
        except Exception:
            pass

    # ── 轮末 M3 状态行 (口径唯一: events.status_line 单一来源) ────

    def _print_round_status(self) -> None:
        try:
            text = _sub_events.status_line(self._bus, MAIN_AGENT_SID)
        except Exception:
            return
        if not text:
            return
        self._print_now(f"  {_DIM}[{_hk(self._now)}] · {text}{_DIM_END}")

    # ── tick (活动线 elapsed 刷新; spinner 忙时静默) ─────────────

    def _start_tick(self) -> None:
        if self._tick_on or self._loop is None or self._loop.is_closed():
            return
        self._tick_on = True
        try:
            self._loop.call_later(_TICK_S, self._tick)
        except RuntimeError:
            self._tick_on = False

    def _tick(self) -> None:
        if not self._active:
            self._tick_on = False
            return
        try:
            # 2026-10-28 通用落定补口: 活动线可能被**外部通道**（日志 handler 的
            # `settle_for_print`）落定成历史行；此前这里要求 `_parked` 才重绘，
            # 于是那条 `\r` 活线就再也不回来（`read_file` 100s 无事件时肉眼像卡死）。
            # 前台窗口内只要 spinner 不忙就重绘 —— 幂等重写同一行，零额外噪音。
            if self._main_tool_open > 0 and not self._spinner_busy():
                self._render_park()
            if self._loop is not None:
                self._loop.call_later(_TICK_S, self._tick)
        except RuntimeError:
            self._tick_on = False
        except Exception:
            try:
                self._loop.call_later(_TICK_S, self._tick)
            except Exception:
                self._tick_on = False

    def _stop_tick(self) -> None:
        self._tick_on = False


# 活跃实例 (logging 侧 note_infra 路由; 单档, 重入内层 passive)
_ACTIVE_VIEW: Optional[StreamView] = None


def active_stream_view() -> Optional[StreamView]:
    """当前活跃 StreamView (cli/logging_system._InfraNoiseFilter 消费); 空则 None。"""
    return _ACTIVE_VIEW


class _NoopView:
    """门控未命中 no-op — 完整 async CM 协议但零动作 (管道/CI/批处理零感知)。"""

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


def stream_view_guard() -> Any:
    """工厂 → async CM。门控 (posix + 双 TTY + bus 可导入) 不过 → no-op。
    XIAOLEI_STREAM_VIEW=0 的 legacy 回退在 chat_handler._fleet_live_guard 决定
    (本模块门控不过时 legacy 同样 no-op, 语义等价, 不重复兜底)。"""
    v = StreamView()
    if not v._gate_ok():
        return _NoopView()
    return v
