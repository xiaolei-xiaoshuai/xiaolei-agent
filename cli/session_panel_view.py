"""CC 式会话大面板 provider — 六 tab + 横向 tab 条 + 搜索 + 两行条目 + 统计 tab (2026-11-19 Phase 2)。

对标 cli/plugin_panel_view.py (CCStylePluginPanel): 同一套 custom_panel_blocking
通道 (应用壳的 _open_custom/_custom_key/_close_custom), 行形状同一口径 —
provider 只产**裸 (style, text) 二元组** (tab 条例外: 一行多片段, 同插件面板的
CC 行形状), 绝不包 FormattedText (应用壳 _panel_formatted_text 负责归一化);
配色串必须带 fg: 前缀 (裸 #rrggbb 会被当 class 名静默不上色)。

零 IO 红线: 模块顶层不引入任何 DB / 账本 / 应用壳 / TUI 库 / core 层模块 —
只许 stdlib + typing + KEPT 哨兵 (纯 typing 模块); 渲染与按键路径不读盘、
不跑子进程。数据全从 state (会话侧在命令时灌好的 session_overview 快照) 进。

接口 (鸭子类型, 由应用壳的自定义面板通道消费):
    p = CCStyleSessionPanel(state)
    p.render()                 # 纯渲染当前内部状态 (无参形式, spec API)
    p.render(cursor, search)   # 通道形式 (通道持有 _custom_cursor + 输入行文本)
    p.on_key(key, cursor, search) -> (new_cursor|None, close_value|KEPT, clear_search)
key ∈ up/down/left/right/tab/enter/esc (j/k 同 ↑↓)。

on_key 返回值语义 (与插件面板一致):
  - new_cursor: 面板光标新位置 (None = 不动)
  - close_value: KEPT = 面板保持打开; sid 字符串 = 详情视图 ENTER 切进该会话
    (调用方接 /switch 流程); None = 列表 tab ESC 取消 (不切换)
  - clear_search: True = 清空输入框搜索词 (切 tab / 详情返回列表)

close 值判等用的是 cli/plugin_panel_view 的 KEPT **同一对象** (通道
_custom_key 里是 `close_val is not KEPT` 的标识比较), 本模块顶层直接 import 它,
不另造哨兵。

state dict 形状 (字段全可缺, 安全降级为空面板):
    items        list[dict] — session_overview items 快照, 字段:
                 id/status/label/stale/title/task/turns/rows/last_activity/is_child
                 (+ 可选 exit_reason / parent_id / 账本标记键, 缺键视为无)
    current_sid  str — 当前所在会话 id (列表行画 ● 标记, 与侧栏同口径)
    stats        dict | None — 预计算统计 (main 接线可用 compute_stats 产),
                 键: total/running/completed/failed/children/status_counts/daily;
                 缺省或空 → provider 现场用 items 纯算 (compute_stats)
    search       str — 初始搜索词
    tab          int — 初始 tab 下标 (0-5, 见 TABS)
    cursor       int — 初始光标
    page         int — 每屏条目数 ("↓ more below" 分页粒度, 默认 5)
    stats_days   int — 统计 tab「最近 N 天」窗口 (默认 7)

六 tab (显示名 / 过滤规则):
    全部    — state["items"] 全量
    进行中  — status.lower() == "running" (疑似已断的 stale running 照列, 行尾带标记)
    已完成  — exit_reason ∈ 完成类集合 (镜像 task_continuation._COMPLETED_EXIT_REASONS);
              无 exit_reason 时回落 status ∈ {complete, completed}
    失败    — exit_reason 非空且不属于完成类 (task_continuation 的"未完成"口径);
              无 exit_reason 时回落 status ∈ {error, interrupted}
    子代理  — 只列 is_child 为真的条目
    统计    — 按状态计数 + 最近 N 天分布 (纯算, 数据全从 state 进)
"""
from datetime import date, timedelta
from typing import Any, Dict, List, Optional, Tuple

# 通道 close 值判等用同一 KEPT 对象 (通道 _custom_key 是标识比较 `is not KEPT`),
# 必须复用插件面板的哨兵而不是另造一个 (插件面板是纯 typing 模块, import 零副作用)。
from cli.plugin_panel_view import KEPT

#: 完成类 exit_reason — 镜像 task_continuation 里的同名完成类集合
#: (零 IO 红线不许引入 core 层, 故本地镜像; 守卫测试断言两边集合相等防漂移)。
COMPLETED_EXIT_REASONS = frozenset({
    "plan_completed", "completed_with_answer",
    "deliverable_complete", "agent_declared_complete",
})

#: status 原值口径 (core/conversation_threads._SESSION_STATUS_LABELS 的键)
RUNNING_STATUSES = ("running",)
_COMPLETED_STATUSES = ("complete", "completed")
_FAILED_STATUSES = ("error", "interrupted")

#: (tab key, 显示名) — 六 tab; "Marketplaces" 式本地映射无, 全部语义落地
TABS: Tuple[Tuple[str, str], ...] = (
    ("all", "全部"),
    ("running", "进行中"),
    ("completed", "已完成"),
    ("failed", "失败"),
    ("child", "子代理"),
    ("stats", "统计"),
)
_TAB_KEYS = [k for k, _ in TABS]
_PAGE_DEFAULT = 5
_STATS_DAYS_DEFAULT = 7

_FOOTER_LIST = "↑↓ 选 · Enter 看 · ←→ 切 tab · Esc 关"
_FOOTER_STATS = "←→ to switch tabs · Esc to close"
_FOOTER_DETAIL = "Enter 切入该会话 · Esc 返回列表"


def _status(it: Dict[str, Any]) -> str:
    return str(it.get("status") or "").strip().lower()


def _exit_reason(it: Dict[str, Any]) -> str:
    return str(it.get("exit_reason") or "").strip()


def is_completed(it: Dict[str, Any]) -> bool:
    """已完成: exit_reason 属完成类集合 (优先判据, 与 task_continuation 同口径);
    没记 exit_reason 时回落 status ∈ {complete, completed}。
    普通 error / 任何非完成类 exit_reason 一律不算完成。"""
    er = _exit_reason(it)
    if er:
        return er in COMPLETED_EXIT_REASONS
    return _status(it) in _COMPLETED_STATUSES


def is_failed(it: Dict[str, Any]) -> bool:
    """失败/未完成: exit_reason 非空且不属于完成类 (task_continuation 的
    _is_unfinished_exit_reason 口径); 没记 exit_reason 时回落 status ∈
    {error, interrupted}。"""
    er = _exit_reason(it)
    if er:
        return er not in COMPLETED_EXIT_REASONS
    return _status(it) in _FAILED_STATUSES


def compute_stats(items: List[Dict[str, Any]],
                  days: int = _STATS_DAYS_DEFAULT) -> Dict[str, Any]:
    """纯算统计 (数据全从 items 进, 不读盘不查库) — main 接线构造 state["stats"]
    与本 provider 缺省回落共用这一份实现。

    返回键:
      total / running / completed / failed / children — 各计数
      status_counts — {status 原值 lower: n}
      daily — [("MM-DD", n), ...] 最近 days 天分布 (今天排最后), 只数
              last_activity 落在窗口内的条目
    """
    status_counts: Dict[str, int] = {}
    today = date.today()
    window = max(1, days)
    daily: List[Tuple[str, int]] = []
    iso_index: Dict[str, int] = {}
    for d in range(window - 1, -1, -1):
        day = today - timedelta(days=d)
        daily.append((day.strftime("%m-%d"), 0))
        iso_index[day.isoformat()] = len(daily) - 1
    n_run = n_done = n_fail = n_child = 0
    for it in items:
        s = _status(it) or "?"
        status_counts[s] = status_counts.get(s, 0) + 1
        if s in RUNNING_STATUSES:
            n_run += 1
        if is_completed(it):
            n_done += 1
        if is_failed(it):
            n_fail += 1
        if it.get("is_child"):
            n_child += 1
        m = iso_index.get(str(it.get("last_activity") or "")[:10])
        if m is not None:
            label, cur = daily[m]
            daily[m] = (label, cur + 1)
    return {
        "total": len(items),
        "running": n_run,
        "completed": n_done,
        "failed": n_fail,
        "children": n_child,
        "status_counts": status_counts,
        "daily": daily,
    }


class CCStyleSessionPanel:
    """CC 式会话面板状态机 — 全部状态在 provider, 会话侧只存 cursor 与 future。

    构造参数:
      state — 形状见模块 docstring (items/current_sid/stats/search/tab/cursor/
              page/stats_days, 缺键全降级)。
    渲染与按键都在事件循环线程执行; 阻塞侧 (worker 线程) 只等 close value
    (应用壳 custom_panel_blocking, 有界等待口径同 pick_blocking)。
    """

    def __init__(self, state: dict):
        st = state or {}
        self._state = st
        self._items = [it for it in (st.get("items") or []) if isinstance(it, dict)]
        self._current_sid = str(st.get("current_sid") or "")
        self._page = max(1, int(st.get("page") or _PAGE_DEFAULT))
        self._stats_days = max(1, int(st.get("stats_days") or _STATS_DAYS_DEFAULT))
        self._search = str(st.get("search") or "")
        self._cursor = int(st.get("cursor") or 0)
        try:
            tab = int(st.get("tab") or 0)
        except (TypeError, ValueError):
            tab = 0
        self.tab = min(max(tab, 0), len(_TAB_KEYS) - 1)
        self.detail = False           # 详情视图 (Enter to view)
        self._detail_idx = 0

    # ── 数据面 (纯函数, 全读 state) ──────────────────────────────────────

    def _tab_items(self, t: str, search: str) -> List[Dict[str, Any]]:
        """当前 tab 过滤 + 搜索词过滤后的条目列表 (搜索在 tab 过滤空间内做,
        与插件面板 discover 同口径 — 详情下标不会指到被滤掉的条目)。"""
        items = self._items
        if t == "all":
            sel = items
        elif t == "running":
            sel = [it for it in items if _status(it) in RUNNING_STATUSES]
        elif t == "completed":
            sel = [it for it in items if is_completed(it)]
        elif t == "failed":
            sel = [it for it in items if is_failed(it)]
        elif t == "child":
            sel = [it for it in items if it.get("is_child")]
        else:                       # stats — 无列表语义
            return []
        q = (search or "").strip().lower()
        if not q:
            return sel
        out: List[Dict[str, Any]] = []
        for it in sel:
            hay = " ".join(
                str(it.get(k) or "")
                for k in ("id", "title", "task", "label", "status", "exit_reason")
            ).lower()
            if q in hay:
                out.append(it)
        return out

    def _stats_data(self) -> Dict[str, Any]:
        s = self._state.get("stats")
        if isinstance(s, dict) and s:
            return s
        return compute_stats(self._items, self._stats_days)

    def _subtitle(self) -> str:
        items = self._items
        n_run = sum(1 for it in items if _status(it) in RUNNING_STATUSES)
        n_done = sum(1 for it in items if is_completed(it))
        return f"{len(items)} 会话 · {n_run} 进行中 · {n_done} 已完成"

    # ── 渲染 (事件循环线程; 行 = 裸 (style, text) 二元组, tab 条为片段列表) ─

    def _tab_strip(self) -> List[Tuple[str, str]]:
        out: List[Tuple[str, str]] = []
        for i, (_key, label) in enumerate(TABS):
            style = "class:cc_tab_active" if i == self.tab else "class:cc_tab"
            out.append((style, f" {label} "))
        return out

    def _section_title(self, t: str, n: int) -> str:
        titles = {
            "all":       f"全部会话 ({n})",
            "running":   f"进行中 ({n})",
            "completed": f"已完成 ({n})",
            "failed":    f"失败/未完成 ({n})",
            "child":     f"子代理会话 ({n})",
            "stats":     "会话统计",
        }
        return titles.get(t, "")

    def _search_row(self, search: str):
        text = (search or "").strip()
        if text:
            return ("class:cc_search", f"○ Search… {text}")
        return ("class:cc_sub", "○ Search...")

    @staticmethod
    def _when(it: Dict[str, Any]) -> str:
        return str(it.get("last_activity") or "")[:16].replace("T", " ")

    def _entry_head(self, it: Dict[str, Any]) -> str:
        sid = str(it.get("id") or "")[:8]
        is_cur = bool(self._current_sid) and str(it.get("id") or "") == self._current_sid
        mark = "● " if is_cur else "○ "
        title = str(it.get("title") or "(无标题)").replace("\n", " ")[:28]
        tail = " (疑似已断)" if it.get("stale") else ""
        sub = " · 子" if it.get("is_child") else ""
        return f"{mark}{sid} · [{it.get('label') or '?'}] {title}{tail}{sub}"

    def _entry_desc(self, it: Dict[str, Any]) -> str:
        er = _exit_reason(it) or "—"
        return (f"  {int(it.get('turns') or 0)} 轮/{int(it.get('rows') or 0)} 行 · "
                f"活跃 {self._when(it)} · exit {er}")

    def _entry_lines(self, items: List[Dict[str, Any]], cursor: int
                    ) -> List[Tuple[str, str]]:
        """两行条目: 第 1 行标记 + 会话信息, 第 2 行缩进灰详情; 超页打 '↓ more below'。"""
        n = len(items)
        out: List[Tuple[str, str]] = []
        if not n:
            out.append(("class:cc_sub", "(没有匹配的会话)"))
            return out
        page = self._page
        cur = min(cursor or 0, n - 1)
        start = 0 if cur < page else min(cur - page + 1, n - page)
        for j, it in enumerate(items[start:start + page]):
            i = start + j
            head = self._entry_head(it)
            out.append(("class:cc_cur", head) if i == cur else ("", head))
            out.append(("class:cc_desc", self._entry_desc(it)))
        if start + page < n:
            out.append(("class:cc_sub", f"↓ more below ({n - start - page} left)"))
        return out

    def _detail_lines(self, items: List[Dict[str, Any]]
                     ) -> List[Tuple[str, str]]:
        """详情视图 (Enter to view): 该条目的 turns/rows/last_activity/exit_reason。
        条目跟随搜索过滤 (与列表同一过滤空间)。脚注永远在最后一行。"""
        if not items:
            return [("class:cc_sub", "(没有匹配的会话)"),
                    ("class:cc_footer", _FOOTER_DETAIL)]
        i = min(self._detail_idx, len(items) - 1)
        it = items[i]
        sid = str(it.get("id") or "")
        er = _exit_reason(it)
        lines: List[Tuple[str, str]] = [
            ("class:cc_title", f"会话 · {sid}"),
            ("", f"  [{it.get('label') or '?'}] "
                 f"{str(it.get('title') or '(无标题)').replace(chr(10), ' ')[:40]}"),
            ("class:cc_sub",
             f"  {int(it.get('turns') or 0)} 轮 · {int(it.get('rows') or 0)} 行 · "
             f"最后活跃 {self._when(it)}"),
        ]
        if er:
            lines.append(("class:cc_sub", f"  exit_reason: {er}"))
        else:
            lines.append(("class:cc_sub", f"  exit_reason: (未记录 · status {it.get('status') or '?'})"))
        task = str(it.get("task") or "").replace("\n", " ")
        if task:
            lines.append(("class:cc_desc", "  任务: " + task[:80]))
        lines.append(("class:cc_search", f"  切入: /switch {sid[:8]}"))
        lines.append(("class:cc_footer", _FOOTER_DETAIL))
        return lines

    def _stats_rows(self) -> List[Tuple[str, str]]:
        st = self._stats_data()
        counts = st.get("status_counts") or {}
        rows: List[Tuple[str, str]] = [
            ("", f"共 {int(st.get('total') or 0)} 条 · 进行中 {int(st.get('running') or 0)}"
                 f" · 已完成 {int(st.get('completed') or 0)}"
                 f" · 失败 {int(st.get('failed') or 0)}"
                 f" · 子代理 {int(st.get('children') or 0)}"),
            ("", "status: " + (" · ".join(
                f"{k} {v}" for k, v in sorted(counts.items())) or "(无)")),
        ]
        daily = st.get("daily") or []
        if daily:
            rows.append(("", "最近 " + " · ".join(
                f"{d} {n}" for d, n in daily)))
        else:
            rows.append(("class:cc_sub", f"最近 {self._stats_days} 天: (无活跃记录)"))
        return rows

    def _footer(self, t: str):
        return ("class:cc_footer", _FOOTER_STATS if t == "stats" else _FOOTER_LIST)

    def render(self, cursor: Optional[int] = None,
               search: Optional[str] = None) -> List[Tuple[str, str]]:
        """当前面板全量行 (会话侧缓存进 _custom_lines 供渲染 + 高度同步)。

        无参 `render()` = 纯渲染内部状态 (spec API); 通道形式
        `render(cursor, search)` 由应用壳的 _render_custom_panel 调。
        行形状: 裸 (style, text) 二元组; 仅 tab 条一行是片段列表 (CC 行形状,
        _panel_formatted_text 同一归一化路径)。
        """
        if cursor is None:
            cursor, search = self._cursor, self._search
        search = str(search or "")
        t = _TAB_KEYS[self.tab]
        lines: List[Any] = [self._tab_strip()]
        lines.append(("class:cc_sub", self._subtitle()))
        if t == "stats":
            lines.append(("class:cc_title", self._section_title(t, 0)))
            lines.extend(self._stats_rows())
            lines.append(self._footer(t))
            return lines
        items = self._tab_items(t, search)
        if self.detail:
            lines.extend(self._detail_lines(items))
            return lines
        lines.append(("class:cc_title", self._section_title(t, len(items))))
        lines.append(self._search_row(search))
        lines.extend(self._entry_lines(items, cursor))
        lines.append(self._footer(t))
        return lines

    # ── 按键状态机 (事件循环线程; 契约见模块 docstring) ──────────────────

    def on_key(self, key: str, cursor: int,
               search: str) -> Tuple[Optional[int], Any, bool]:
        key = str(key or "").lower()
        # 内部镜像同步 (无参 render() 口径); 通道持有的 _custom_cursor 仍是权威
        self._cursor = int(cursor or 0)
        self._search = str(search or "")
        if self.detail:
            # Enter = 切入该会话 (close 值 = sid, 调用方接 /switch);
            # Esc 返回列表 (清搜索回顶); 其它键不动
            items = self._tab_items(_TAB_KEYS[self.tab], self._search)
            if key == "enter" and items:
                sid = str(items[min(self._detail_idx, len(items) - 1)].get("id") or "")
                self.detail = False
                return (None, sid, False)
            if key in ("esc", "escape"):
                self.detail = False
                return (0, KEPT, True)
            return (None, KEPT, False)
        t = _TAB_KEYS[self.tab]
        # tab 切换 (CC: ←→ / tab 循环), 换 tab 清搜索词 + 退详情
        if key in ("left", "right", "tab"):
            d = -1 if key == "left" else +1
            self.tab = (self.tab + d) % len(_TAB_KEYS)
            self.detail = False
            self._detail_idx = 0
            return (0, KEPT, True)
        n = 0 if t == "stats" else len(self._tab_items(t, self._search))
        cur = min(cursor or 0, n - 1) if n else 0
        if key in ("up", "down", "j", "k"):
            if n:
                cur = (cur + (1 if key in ("down", "j") else -1)) % n
            return (cur, KEPT, False)
        if key == "enter":
            if t == "stats" or not n:
                return (None, KEPT, False)   # 统计/空列表: ENTER 无动作
            self._detail_idx = cur
            self.detail = True
            return (0, KEPT, False)
        if key in ("esc", "escape"):
            return (None, None, False)        # 取消关面板 (close 值 None = 不切换)
        return (None, KEPT, False)
