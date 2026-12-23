"""TUI 底部信息区 (chrome) — 分隔线 + 会话标题 + 两行状态栏 (2026-10-29)。

对标 Claude Code / Codex 的底栏:

    ───────────────────────────────── 会话标题 ─
    > 输入行
    Model: agnes/agnes-3.0-flash │ Ctx: 12.3k │ ⎇ main │ ±3      PgUp/PgDn 滚屏 · ctrl+k 命令
    ▶▶ 模式 默认 · 思考2.1s·工具7次·成功7/0·子代理0/0·轮次1/10            sid

两条红线:
  1. 渲染在事件循环里高频调用 (每次按键 / 每个输出块) → **慢数据全部预取**:
     git 分支/改动、token 统计、模型名、标题文件由后台线程按 TTL 刷进快照,
     渲染只读快照 (加锁 + 拷贝), 绝不在这里跑 subprocess / 读磁盘。
  2. 纯函数渲染 (宽 + 快照 → FormattedText 行), 不依赖 prompt_toolkit 的 App,
     便于单测 (宽度对齐、截断、颜色段)。
"""
from __future__ import annotations

import dataclasses
import os
import re
import subprocess
import threading
from dataclasses import dataclass
from typing import List, Optional, Tuple

# ── 配色 (与 cli/colors.py 的 Claude Code 主题同源) ──────────────────────────
# 注: 这些串直接进 FormattedText 的 style 位, 必须是 prompt_toolkit 内联样式
# (裸 "#rrggbb" 会被当成 class 名而静默不上色), 所以一律带 fg: 前缀。
C_RULE = "fg:#3a3a3a"
C_TITLE = "fg:#d97757"      # 品牌橙
C_LABEL = "fg:#7a7a7a"      # "Model:" / "Ctx:" 标签
C_VALUE = "fg:#e6e6e6"
C_MODEL = "fg:#8fd6c8"
C_CTX = "fg:#e5c07b"
C_BRANCH = "fg:#b1b9f9"
C_DIFF = "fg:#98c379"
C_ACCENT = "fg:#d97757"     # ▶▶
C_DIM = "fg:#5a5a5a"        # 右侧提示
C_MODE = "fg:#e6e6e6"
C_RUNTIME = "fg:#8a8a8a"
C_ACTIVE = "fg:#e5c07b"     # ⏳ 思考中 (短黄, 与"就绪"的灰区分)
C_ASK = "fg:#8fd6c8"
C_FOCUS = "fg:#c9a0ff"      # ⛨ 子代理视角标识 (紫, 与主代理蓝区分)
C_VIEW = "fg:#6fb3d9"       # ⛨ 看 子代理窗口 (青蓝 — 显示层, 非切会话)
C_TOAST = "fg:#98c379"      # 分隔线上的短暂提示 (✓ 已复制 N 行) — 绿
C_TIER = "fg:#e5c07b"       # ⚡ 确认档位 (2026-11-10) — 黄, 与 C_ACTIVE 同色系

Seg = Tuple[str, str]      # (style, text)


@dataclass
class ChromeInfo:
    """底栏快照 — 全部字段都允许为空 (缺数据就少显示一段, 不占位)。"""

    model: str = ""
    ctx: str = ""
    branch: str = ""
    changes: str = ""
    title: str = ""
    mode: str = "默认"
    runtime: str = ""
    # 2026-10-30: 正在跑的 spinner (`⏳ Thinking 4.2s`) —— 全屏 TUI 里 spinner
    # 不写屏, 思考状态**只**在这里显示。空 = 没有在等的地方。
    activity: str = ""
    # 2026-10-29: 当前视角若在子代理会话里, 这里放 `⛨ sub 1b31047c`
    # (状态栏第一行最前段) —— 否则用户分不清敲的字进的是谁的会话。
    focus: str = ""
    # 2026-10-30: 「看」子代理窗口 (纯显示层) — `⛨ 看 分析models`。与 focus
    # (切会话) 分开: 看只是换个镜头, 敲的字仍进主会话。
    view: str = ""
    # 2026-11-04 中档: 聚焦窗口独占日志区时, 其它并行子代理不可见 ——
    # 这里放「还有 N 个在跑」计数 (排除正在看的那个), 0/None = 不显示。
    sub_running: int = 0
    # 2026-11-10: 确认档位 (T0 不显示; T1/T2 显示 ⚡ 段) — 纯内存读
    # 2026-11-11 模式式展示: 三档全非空 (计划/构建/自动模式), 底栏常显当前模式;
    # cli.confirm_tier, 与 C_TIER 配色。渲染只读快照, 空串裁掉的旧逻辑留作兜底。
    confirm_tier: str = ""
    # 2026-11-15: todo 进度 (X/Y 已完成) — 从 _ACTIVE_RUN_CTX / ctx.active_todos 统计，
    # 渲染侧只读快照，不查库不 subprocess。todos_total == 0 时不显示该段。
    todos_done: int = 0
    todos_total: int = 0
    # 2026-11-15 (P2): 思考模式状态 — /think 命令开关 + 思考中计时。
    # "ON" / "OFF" / "⏳ 思考中 3.2s"；空串 = 不显示该段。
    thinking_status: str = ""
    # 2026-12-06: 最近一次上下文压缩的快照（📦 压缩 N 条 → 释放 X 字符），
    # 由 core/multi_agent_v2/agents/context_budget.py 在每次压缩完成后写入，
    # 此处每 tick 拉取，TTL 超过即自动为空。空串 = 不显示该段。
    compression: str = ""


def _cw(text: str) -> int:
    """终端显示宽度 (CJK 计 2)。"""
    try:
        from prompt_toolkit.utils import get_cwidth

        return get_cwidth(text)
    except Exception:
        return len(text)


def _fmt_tokens(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1000:
        return f"{n / 1000:.1f}k"
    return str(n)


# 全零段 (什么都没发生) — 只用于显示裁剪
_ZERO_SEG = re.compile(
    r"^(?:思考0(?:\.0)?s"
    r"|工具0次"
    r"|成功0/失败0"
    r"|子代理无"
    r"|轮次0/[-0])$"
)


def compact_runtime(text: str) -> str:
    """状态段里"全零"的部分去掉: `思考0s·工具0次·…` → `就绪`。

    空闲时那一长串 0 只会挤掉真正有信息的内容。只做**显示**裁剪:
    段数对不上 / 有空段就原样返回 (宁可不美化, 也不动数字口径)。
    """
    if not text:
        return ""
    segs = [s.strip() for s in text.split("·")]
    if not segs or any(not s for s in segs):
        return text
    kept = [s for s in segs if not _ZERO_SEG.match(s)]
    if len(kept) == len(segs):
        return text
    return " · ".join(kept) if kept else "就绪"


def running_sub_count(cards, exclude_sid: str = "") -> int:
    """数 running 态子代理卡 (排除正在看的 `exclude_sid`) — 纯函数, 单测/渲染共用。

    cards = `fleet_view.sub_cards(bus)` 的结果 (bus.agents() 快照, 纯内存);
    只认 `state == "running"` —— done/error/cancelled 不占「在跑」额度。
    排除当前聚焦窗口正看的那个 sid: 底栏文案是「还有 N 个在跑」, 自己不算。
    """
    n = 0
    for c in cards or []:
        try:
            if str(c.get("state", "")) != "running":
                continue
            if exclude_sid and str(c.get("sid", "")) == exclude_sid:
                continue
            n += 1
        except Exception:
            continue
    return n


# ── todo 数据面 (纯内存读, 底栏与面板共用) ────────────────────────────────────

def _todo_status(todo) -> str:
    """取单条 todo 的 status — 非 dict / 缺字段一律 pending。"""
    if isinstance(todo, dict):
        return str(todo.get("status") or "pending").strip()
    return "pending"


def _todo_content(todo) -> str:
    """取单条 todo 的 content — 非 dict 退化成字符串本身。"""
    if isinstance(todo, dict):
        return str(todo.get("content") or "").strip()
    return str(todo or "").strip()


def todo_is_done(status: str) -> bool:
    """完成口径: 单一来源 core.multi_agent_v2.tools.todo_store (P1 2026-12-05)。

    completed / done 算完成, 其余 (pending/in_progress/failed) 不算。
    与 write_todos 回执同一口径, 消除旧「底栏 2/6 vs 回执 3/6」现场。
    """
    from core.multi_agent_v2.tools import todo_store

    return todo_store.todo_is_done(status)


def load_todos(sid: str = "") -> List[dict]:
    """读当前会话的 write_todos 条目 (纯内存, 不查库不跑子进程)。

    优先执行期 ctx.active_todos (实时); 回退 _ACTIVE_TODOS_BY_SID 注册表
    (会话间可见, 由 _handle_write_todos 每次写入)。返回归一化后的
    [{"content", "status"}] 列表, 顺序不变; 无数据返回 []。
    §4.5 血缘: todo 带 origin=discovered 键时保留 (TUI 标注「执行中新增」用)。

    渲染路径只读: 面板/cmd+t 开关都调这里, 不持有可变引用。

    P1.2 2026-12-05: 注册表 miss (进程重启后进程内 dict 丢失) 时回退
    <state_dir>/todos/<sid>.json 持久化文件并回填注册表缓存 — 底栏跨会话
    读到最新真值而非 0/0 或冻结旧值。回退读的是采集线程/面板切换路径
    (非每按键重绘路径), 不违「渲染路径不读盘」红线。
    """

    def _norm(items) -> List[dict]:
        out: List[dict] = []
        for t in items or []:
            d = {"content": _todo_content(t), "status": _todo_status(t)}
            if isinstance(t, dict) and t.get("origin") == "discovered":
                d["origin"] = "discovered"
            out.append(d)
        return out

    # 优先: 执行期 ctx (write_todos 调用时 _ACTIVE_RUN_CTX 已置位)
    try:
        from core.multi_agent_v2.agents.react_core import _ACTIVE_RUN_CTX

        ctx = _ACTIVE_RUN_CTX.get()
        if ctx is not None:
            todos = getattr(ctx, "active_todos", None) or []
            if todos:
                return _norm(todos)
    except Exception:
        pass
    # 回退: 持久化注册表 (按 sid)
    try:
        from core.multi_agent_v2.tools.tool_registry import (
            _ACTIVE_TODOS_BY_SID as _REG,
        )
        todos = _REG.get(str(sid or ""), []) or []
        if todos:
            return _norm(todos)
        # P1.2: 注册表 miss → 读持久化文件 (重启后恢复), 命中即回填注册表
        from core.multi_agent_v2.tools import todo_store

        persisted = todo_store.load_persisted_todos(str(sid or ""))
        if persisted:
            _REG[str(sid)] = [dict(t) for t in persisted]
            return _norm(persisted)
    except Exception:
        pass
    return []


# ── 采集器 (后台线程, 只负责填快照) ─────────────────────────────────────────

class ChromeCollector:
    """底栏数据采集 — 慢数据按 TTL 刷新, 渲染侧永远只读快照。

    tick = 0.5s:
      * 每 tick   : 模式 / 运行状态行 (事件总线快照, 内存读)
      * 每 6 tick : git 分支 + 改动数 / 标题文件 / token 估算 / 模型名
    """

    TICK = 0.5
    SLOW_EVERY = 6

    def __init__(self, cli, session_id: str = "", repo_dir: str = "",
                 on_update=None):
        self._cli = cli
        self._sid = str(session_id or getattr(cli, "session_id", "") or "")
        self._repo = repo_dir or os.getcwd()
        self._on_update = on_update
        self._lock = threading.Lock()
        self._info = ChromeInfo()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._ticks = 0

    # 生命周期 ───────────────────────────────────────────────────────────────
    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="tui-chrome", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def snapshot(self) -> ChromeInfo:
        with self._lock:
            return dataclasses.replace(self._info)

    def _loop(self) -> None:
        """首次全量刷新放线程里做 (git 子进程不阻塞 app 首帧)。"""
        self._refresh_safe(slow=True)
        while not self._stop.wait(self.TICK):
            self._ticks += 1
            self._refresh_safe(slow=(self._ticks % self.SLOW_EVERY == 0))

    def _refresh_safe(self, slow: bool) -> None:
        try:
            self.refresh(slow=slow)
        except Exception:
            pass

    def refresh(self, slow: bool = False) -> None:
        with self._lock:
            old = self._info
        info = dataclasses.replace(old)
        info.mode = self._mode()
        info.runtime = self._runtime()
        info.activity = self._activity()
        # 2026-10-29: 视角标识 (子代理会话) 每 tick 只读 cli 上的内存属性 —
        # 渲染/采集路径绝不查库、绝不跑子进程。
        info.focus = self._focus()
        info.view = self._view()
        # 2026-11-04 中档: 聚焦窗口「还有 N 个在跑」— 每 tick 读 bus 快照
        # (与 _runtime 同一数据源, 纯内存), 排除正在看的 sid。
        info.sub_running = self._sub_running()
        # 2026-11-11: 确认档位 — 每 tick 读 cli.confirm_tier 纯内存状态
        # (模式式展示后三档全非空; 键位驱动 poke_chrome 也会立即刷这里)
        info.confirm_tier = self._confirm_tier()
        # 2026-11-15: todo 进度 — 从 ctx.active_todos 统计 (纯内存读, 每 tick)
        info.todos_done, info.todos_total = self._todos()
        # 2026-11-15 (P2): 思考模式状态 — /think 开关 + 思考中计时
        info.thinking_status = self._thinking_status()
        # 2026-12-06: 最近一次上下文压缩快照（TTL 内显示于底栏）
        info.compression = self._compression()
        if slow or not old.model:
            info.title = self._title()
            info.model = self._model()
            info.ctx = self._ctx()
            info.branch, info.changes = self._git()
        with self._lock:
            self._info = info
        if info != old and self._on_update is not None:
            try:
                self._on_update(info)
            except Exception:
                pass

    # 各数据源 (全部防御式: 失败就返回空串, 不抛) ─────────────────────────────
    def _mode(self) -> str:
        try:
            parser = getattr(self._cli, "command_parser", None)
            if getattr(self._cli, "chat_mode", False):
                return "chat"
            # 2026-11-22: 读属性 (合并 /plan 标记位 + confirm_tier T0 档位);
            # T0 规划模式即 /plan 效果, 底栏常显「规划模式」。
            if getattr(parser, "plan_mode_active", False):
                return "规划模式"
            # confirm_tier 作为主模式标签 (对应用户口中的"规划/调试/自动模式")
            # 思考状态由独立的 thinking_status (思考: ON) 段承载，不再模式位占位
            from cli import confirm_tier
            return confirm_tier.tier_label()
        except Exception:
            pass
        return "默认"

    def _runtime(self) -> str:
        try:
            from core.multi_agent_v2.agents.subagent import events as ev

            bus = ev.get_event_bus()
            return compact_runtime(ev.status_line(bus, ev.MAIN_AGENT_SID) or "")
        except Exception:
            return ""

    def _activity(self) -> str:
        """正在等的 spinner → `⏳ Thinking 4.2s` (空 = 空闲)。

        数据源是 `core.ui.spinner.activity()` (纯内存), 每 tick 读一次 —— 这是
        全屏 TUI 里思考状态的**唯一**显示处: spinner 自己不再往 stdout 画帧
        (以前那行 `Thinking… 35.5s · esc to interrupt` 会糊到输入行上)。
        """
        try:
            from core.ui.spinner import activity

            a = activity()
        except Exception:
            return ""
        if not a:
            return ""
        try:
            msg, secs = a
        except Exception:
            return ""
        msg = str(msg or "").strip().rstrip("…").strip()
        try:
            return f"⏳ {msg or '思考'} {float(secs):.1f}s"
        except (TypeError, ValueError):
            return f"⏳ {msg or '思考'}"

    def _thinking_status(self) -> str:
        """思考模式开关状态 — /think 命令控制, 纯内存读。

        返回 "思考: ON" / "思考: OFF" / ""。
        activity (⏳ 思考中 Xs) 由 _activity() 负责, 两者可并存。
        """
        try:
            from cli.thinking_engine import get_thinking_engine

            if get_thinking_engine().is_enabled():
                return "思考: ON"
        except Exception:
            pass
        return "思考: OFF"

    def _compression(self) -> str:
        """最近一次上下文压缩的快照（TTL 内有效），供底栏展示。

        从 core.multi_agent_v2.agents.context_budget.get_last_compression() 拉取，
        core 单向输出、cli 单向读取，不反向依赖。
        """
        try:
            from core.multi_agent_v2.agents.context_budget import get_last_compression

            return get_last_compression() or ""
        except Exception:
            return ""

    def _title(self) -> str:
        """会话标题: `/title` 写的文件优先, 其次取第一句用户输入 (Claude Code 同款)。"""
        _f = self._focus()
        if _f:
            # 子代理视角: 标题换成"它是谁在干什么", 别让人误以为是主会话
            _sess = getattr(self._cli, "subagent_focus", None) or {}
            _task = str((_sess or {}).get("task", "") or "").strip()
            return (f"{_f} · {_task[:36]}" if _task else _f)
        return self._title_file() or self._first_user_line()

    def _focus(self) -> str:
        """/agent enter 切进子代理会话后显示的视角标识 (空 = 主会话)。

        只读 `cli.subagent_focus` (内存属性), 不查库不读盘 —— 这条每 tick 都跑。
        归一化: 只要 sid 前 8 位 + state (有就带上)。
        """
        _sess = getattr(self._cli, "subagent_focus", None)
        if not isinstance(_sess, dict):
            return ""
        _sid = str(_sess.get("session_id", "") or "").strip()
        if not _sid:
            return ""
        _st = str(_sess.get("state", "") or "").strip()
        return f"⛨ sub {_sid[:8]}" + (f" · {_st}" if _st else "")

    def _view(self) -> str:
        """「看子代理」窗口标识 (空 = 主时间线)。

        与 `_focus` 分开: 那是切会话 (`/agent enter`, 敲的字进子代理), 这是
        纯显示层聚焦 (敲的字仍进主会话)。同样只读内存属性, 不查库不读盘。
        """
        _v = getattr(self._cli, "view_focus", None)
        if not isinstance(_v, dict):
            return ""
        _name = str(_v.get("name", "") or "").strip()
        if not _name:
            return ""
        return f"⛨ 看 {_name}"

    def _sub_running(self) -> int:
        """running 态子代理数 (排除正在看的) — 2026-11-04 中档「还有 N 个在跑」。

        数据源与 `_runtime` 同款: `ev.get_event_bus()` 的 bus.agents() 快照
        (纯内存, 不查库不 subprocess); 排除 sid 从 `cli.view_focus` 读 (内存属性)。
        窗口没开 / 无子代理卡 / 数据面异常 → 0 (渲染侧 0 = 不显示, 不占位)。
        """
        try:
            from core.multi_agent_v2.agents.subagent import events as ev
            from cli import fleet_view as _fv

            bus = ev.get_event_bus()
            cards = _fv.sub_cards(bus)
            exclude = ""
            _v = getattr(self._cli, "view_focus", None)
            if isinstance(_v, dict):
                exclude = str(_v.get("sid", "") or "")
            return running_sub_count(cards, exclude)
        except Exception:
            return 0

    def _confirm_tier(self) -> str:
        """确认档位段 — 纯内存读 cli.confirm_tier.tier_label()。

        2026-11-11 模式式展示: 三档全非空 (计划/构建/自动模式), 底栏常显当前
        模式 (旧口径 T0 空串裁掉已随 tier_label 迁移废止)。渲染/采集路径绝不
        查库、绝不 subprocess。
        """
        try:
            from cli import confirm_tier
            return confirm_tier.tier_label()
        except Exception:
            return ""

    def _count_todos(self, todos) -> Tuple[int, int]:
        """统计完成数/总数 — 口径单一来源 todo_store (P1 2026-12-05)。

        与 write_todos 回执共用 todo_store.count_progress, 底栏与回执永不再打架。
        """
        from core.multi_agent_v2.tools import todo_store

        return todo_store.count_progress(todos)

    def _todos(self) -> Tuple[int, int]:
        """统计当前会话 write_todos 的完成数/总数。

        数据源与 todo 面板同款 (load_todos): 执行期 ctx 优先, 会话注册表回退。
        """
        todos = load_todos(self._sid)
        return self._count_todos(todos) if todos else (0, 0)

    def _title_file(self) -> str:
        if not self._sid:
            return ""
        try:
            p = os.path.expanduser(f"~/.xiaolei/sessions/{self._sid}.title")
            with open(p, encoding="utf-8") as f:
                return f.read().strip().replace("\n", " ")[:60]
        except Exception:
            return ""

    def _first_user_line(self) -> str:
        try:
            msgs = getattr(self._cli, "chat_history", None) or []
            for m in msgs:
                if not isinstance(m, dict):
                    continue
                if str(m.get("role", "")).lower() != "user":
                    continue
                text = str(m.get("content") or "").strip()
                if not text:
                    continue
                line = text.splitlines()[0].strip()
                return line[:32] + ("…" if len(line) > 32 else "")
        except Exception:
            pass
        return ""

    def _model(self) -> str:
        try:
            from cli.model_picker import get_model_info

            return str(get_model_info().get("current") or "")
        except Exception:
            return ""

    def _ctx(self) -> str:
        try:
            from core.memory.token_counter import count_messages_tokens

            msgs = getattr(self._cli, "chat_history", None) or []
            msgs = [m for m in msgs if isinstance(m, dict)]
            return _fmt_tokens(count_messages_tokens(msgs))
        except Exception:
            return ""

    def _git(self) -> Tuple[str, str]:
        try:
            branch = subprocess.run(
                ["git", "rev-parse", "--abbrev-ref", "HEAD"],
                cwd=self._repo, capture_output=True, text=True, timeout=2,
            ).stdout.strip()
        except Exception:
            branch = ""
        changes = ""
        try:
            out = subprocess.run(
                ["git", "status", "--porcelain", "-uno"],
                cwd=self._repo, capture_output=True, text=True, timeout=2,
            ).stdout
            n = sum(1 for line in out.splitlines() if line.strip())
            if n:
                changes = str(n)
        except Exception:
            pass
        if branch in ("", "HEAD"):
            branch = ""
        return branch, changes


# ── 渲染 (纯函数) ───────────────────────────────────────────────────────────

def rule_line(width: int, title: str = "", ask: str = "",
              toast: str = "") -> List[Seg]:
    """输入框上方的分隔线; 有标题时右端嵌标题 (Claude Code 同款)。

        ───────────────────────────── 会话标题 ─

    优先级: `ask` (确认模态) > `toast` (一次性动作反馈, 如 ✓ 已复制 2 行) > `title`。
    toast 是 2026-11-08 用户要求「复制提示别写进日志区」的落点: 只在这一行闪 1.6s,
    日志区一个字节都不多。
    """
    width = max(1, int(width))
    label = (ask or toast or title or "").strip()
    style = C_ASK if ask else (C_TOAST if toast else C_TITLE)
    if not label:
        return [(C_RULE, "─" * width)]
    label = label[:60]
    tail = " " + label + " ─"
    left = width - _cw(tail)
    if left < 4:
        return [(C_RULE, "─" * width)]
    return [(C_RULE, "─" * left), (style, " " + label + " "), (C_RULE, "─")]


def status_lines(width: int, info: ChromeInfo, ask: str = "",
                 right1: str = "", right2: str = "",
                 scroll_note: str = "") -> List[List[Seg]]:
    """两行状态栏: 左数据 + 右提示 (右提示放不下就整段丢掉, 不挤数据)。"""
    width = max(1, int(width))

    # ── 第一行: Model │ Ctx │ ⎇ branch │ ±n ──────────────────────────────
    segs: List[Seg] = []

    def add(label: str, value: str, vstyle: str) -> None:
        if not value:
            return
        if segs:
            segs.append((C_RULE, " │ "))
        segs.append((C_LABEL, label))
        segs.append((vstyle, value))

    # 2026-10-29: 子代理视角标识放最前 — 一眼看出"现在敲的字进的是 1b31047c"
    if info.focus:
        segs.append((C_FOCUS, info.focus))
    # 2026-10-30: 「看」窗口标识 (纯显示层, 不切会话) — 排在视角标识之后
    if info.view:
        if segs:
            segs.append((C_RULE, " │ "))
        segs.append((C_VIEW, info.view))
        # 2026-11-04 中档: 窗口独占日志区, 其它子代理全不可见 ——
        # 计数段紧跟标识, 让用户知道「还有 N 个在跑, [ ] 能切过去」。
        if info.sub_running > 0:
            segs.append((C_RULE, " │ "))
            segs.append((C_VIEW, f"{info.sub_running} 个在跑"))
    add("Model: ", info.model, C_MODEL)
    add("Ctx: ", info.ctx, C_CTX)
    add("⎇ ", info.branch, C_BRANCH)
    add("±", info.changes, C_DIFF)
    # 2026-11-15: todo 进度段 (与 Model/Ctx/分支/改动数 同一层)
    # 无 todos 时不显示 (todos_total == 0), 避免底栏噪声。
    if info.todos_total > 0:
        if segs:
            segs.append((C_RULE, " │ "))
        segs.append((C_ACTIVE, f"{info.todos_done}/{info.todos_total} 已完成"))

    if ask:
        head: List[Seg] = [(C_CTX, "? "), (C_VALUE, ask)]
        line1 = head + ([seg for seg in [(C_RULE, "   ")] + segs] if segs else [])
    else:
        line1 = segs or [(C_LABEL, "就绪")]

    # ── 第二行: ▶▶ 模式 · 确认档位 · 运行状态 ─────────────────────────────
    line2: List[Seg] = [(C_ACCENT, "▶▶ "), (C_MODE, info.mode)]
    # 2026-11-22 模式展示修复: mode 已是 confirm_tier 当前档位名，避免重复渲染
    # confirm_tier 段。非 plan_mode (规划模式) 时：若 mode 与 confirm_tier 相同则不再
    # 单独 append 防止 ▶▶ 计划模式 · 计划模式 这种重复。
    # 若 mode 是 chat/debug/规划模式 这些非 tier 名，则保留原逻辑追加 confirm_tier。
    if info.confirm_tier and info.mode not in ("规划模式", info.confirm_tier):
        line2.append((C_RULE, " · "))
        line2.append((C_TIER, info.confirm_tier))
    # 思考中放最前: 这是"为什么没动静"的唯一答案 (spinner 本身不写屏了)。
    if info.activity:
        line2.append((C_RULE, " · "))
        line2.append((C_ACTIVE, info.activity))
    # 思考模式开关状态 — /think 命令控制, 与 activity 独立 (activity 只是计时)
    if info.thinking_status:
        line2.append((C_RULE, " · "))
        line2.append((C_ACTIVE, info.thinking_status))
    # 2026-12-06: 最近一次上下文压缩快照 (TTL 内显示于底栏)
    if info.compression:
        line2.append((C_RULE, " · "))
        line2.append((C_TOAST, info.compression))
    rest = (info.runtime or "").strip()
    if rest and not (info.activity and rest == "就绪"):
        # 空闲态的"就绪"在思考中显得矛盾 (⏳ 3.2s · 就绪), 此时省掉
        line2.append((C_RUNTIME, " · " + rest))
    elif not rest and not info.activity:
        line2.append((C_RUNTIME, " · 就绪"))

    # ── 右对齐提示 ────────────────────────────────────────────────────────
    def _right_align(left: List[Seg], right: str) -> List[Seg]:
        if not right:
            return left
        lw = sum(_cw(t) for _, t in left)
        rw = _cw(right)
        pad = width - lw - rw - 1
        if pad < 2:
            return left
        return left + [("", " " * pad), (C_DIM, right)]

    line1 = _right_align(line1, right1)
    line2 = _right_align(line2, scroll_note or right2)
    return [line1, line2]
