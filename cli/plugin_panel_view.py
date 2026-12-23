"""CC 式 /plugin 面板 provider — 横向 tab 条 + 搜索 + 两行条目 + 斜体脚注 (2026-11-08)。

对标 Claude Code /plugin (逆向源 collection-claude-code-source-code .../commands/plugin/):
  - 顶部横向 tab 条 (Plugins / Discover / Installed / Marketplaces / Errors /
    Stats), 活动 tab 反色框
  - "N mod active · names" 副行
  - 区块标题 + "○ Search..." 搜索行 + 过滤行 "ALL N · 类别 n …"
  - 两行条目: "○/★ name · 类别 · 官方" / 缩进灰描述
  - "↓ more below" + 斜体脚注 "Type to search · Enter to view · Esc to go back"

我们没有远端 marketplace, 数据全落本地: st 快照来自
`cli.plugin_picker._panel_state()` (纯内存 + 只读 json, 渲染路径绝不跑
subprocess)。

接口 (鸭子类型, 由 `cli/pt_app.py` 的自定义面板通道消费):
    p = CCStylePluginPanel(st, save_fn)
    p.render(cursor, search) -> List[行]          # 行 = str / (style, text) / [(style, text), ...]
    p.on_key(key, cursor, search) -> (new_cursor|None, close_value|KEPT, clear_search)
渲染与按键都在事件循环线程执行; 阻塞侧 (worker 线程) 只等 close value
(见 pt_app.custom_panel_blocking, 有界等待口径同 pick_blocking)。
key ∈ up/down/left/right/tab/space/enter/esc/j/k。

on_key 返回值语义:
  - new_cursor: 面板光标新位置 (None = 不动)
  - close_value: KEPT = 面板保持打开; 其它值 = 关闭并把值交给调用方
    (installed tab 保存成功 → True, ESC 原样 → False)
  - clear_search: True = 清空输入框搜索词 (tab 切换 / 详情返回)
"""
from typing import Any, Callable, Dict, List, Optional, Set, Tuple


class _KEPT:
    __slots__ = ()

    def __repr__(self) -> str:
        return "KEPT"


#: on_key 返回哨兵: "面板保持打开"。任何其它 close 值都会交给阻塞侧调用方。
KEPT = _KEPT()

#: (tab key, 显示名) — 与 CC 六 tab 同序; "Marketplaces" 本地映射 = 插件来源目录
TABS: Tuple[Tuple[str, str], ...] = (
    ("plugins", "Plugins"),
    ("discover", "Discover"),
    ("installed", "Installed"),
    ("sources", "Marketplaces"),
    ("errors", "Errors"),
    ("stats", "Stats"),
)
_TAB_KEYS = [k for k, _ in TABS]
_DEFAULT_TAB = 1  # discover — 与 CC 截图默认态一致

_PAGE = 5        # 两行条目, 每页 5 条 (≈ CC 可视密度)
_TAB_FOOTERS: Dict[str, str] = {
    "plugins":   "←→ to switch tabs · Esc to close",
    "discover":  "Type to search · Enter to view · Esc to close",
    "installed": "Space to toggle · Enter to save · Esc to keep",
    "sources":   "←→ to switch tabs · Esc to close",
    "errors":    "←→ to switch tabs · Esc to close",
    "stats":     "←→ to switch tabs · Esc to close",
}


def _names_short(enabled: Set[str], cap: int = 40) -> str:
    """副行的启用名清单: 按**词边界**截断 + `+N` 余量 (与 plugin_picker._enabled_names_short 同口径)。"""
    names = sorted(enabled)
    shown: List[str] = []
    width = 0
    for n in names:
        extra = len(n) if not shown else len(n) + 2
        if shown and width + extra > cap:
            break
        shown.append(n)
        width += extra
    more = len(names) - len(shown)
    base = ", ".join(shown) or "no plugins active"
    return f"{base} +{more}" if more > 0 else base


class CCStylePluginPanel:
    """CC 式面板状态机 — 全部状态在 provider, 会话侧只存 cursor 与 future。

    构造参数:
      st      — `plugin_picker._panel_state()` 快照:
                entries [(name, ver, desc)] / enabled set / caps {name:[片段]} /
                errors {name:msg} / stats dict / discover 目录 list[dict] /
                sources 行 list[str] (缺键全部安全降级为空)。
      save_fn — installed tab ENTER 保存时调用的落盘函数 (sorted 名字集合),
                不传 = 纯浏览 (保存被静默跳过, 返回值不变)。
    """

    def __init__(self, st: dict,
                 save_fn: Optional[Callable[[List[str]], None]] = None):
        self.st = st or {}
        self.save_fn = save_fn
        self.tab = _DEFAULT_TAB
        self.detail = False          # discover 详情视图 (Enter to view)
        self._detail_idx = 0
        enabled = set(self.st.get("enabled") or ())
        self._chosen: Set[str] = set(enabled)
        self._initial: Set[str] = set(enabled)
        self._saved = False

    # ── 数据面 (纯函数, 全读 st) ──────────────────────────────────────

    def _subtitle(self) -> str:
        n = len(self.st.get("enabled") or ())
        if not n:
            return "no plugins active"
        return f"{n} mod active · {_names_short(set(self.st.get('enabled') or set()))}"

    def _plugin_items(self, search: str, only_enabled: bool
                      ) -> List[Tuple[str, str, str, str]]:
        """plugins/installed tab 条目: (name, ver, desc, 能力片段) — 搜索按
        名字/版本/描述/能力全文过滤 (打 'mcp' 能筛出挂 MCP 的插件)。"""
        q = (search or "").strip().lower()
        enabled = self.st.get("enabled") or set()
        caps = self.st.get("caps") or {}
        out: List[Tuple[str, str, str, str]] = []
        for name, ver, desc in (self.st.get("entries") or []):
            if only_enabled and name not in enabled:
                continue
            cap_str = " · ".join(caps.get(name) or ())
            hay = f"{name} {ver} {desc} {cap_str}".lower()
            if not q or q in hay:
                out.append((str(name), str(ver), str(desc or ""), cap_str))
        return out

    def _discover_items(self, search: str) -> List[dict]:
        q = (search or "").strip().lower()
        out: List[dict] = []
        for m in (self.st.get("discover") or []):
            hay = " ".join(str(m.get(k, "") or "")
                           for k in ("name", "category", "description", "package")).lower()
            if not q or q in hay:
                out.append(m)
        return out

    def _readonly_rows(self) -> List[str]:
        st, t = self.st, _TAB_KEYS[self.tab]
        if t == "sources":
            rows = [str(r) for r in (st.get("sources") or [])]
            return rows or ["(未发现插件来源目录 — bundled plugins/ 已迁出, 用户目录为空)"]
        if t == "errors":
            errs = st.get("errors") or {}
            if not errs:
                return ["✅ 无插件加载错误"]
            return [f"{n}: {str(m)[:70]}" for n, m in sorted(errs.items())]
        s = st.get("stats") or {}
        if not s:
            return ["(插件系统未启动, 无统计)"]
        rows = [
            f"total {s.get('total', 0)} · bundled {s.get('bundled', 0)} · user {s.get('user', 0)}",
            f"工具 {s.get('tools', 0)} · MCP {s.get('mcp_servers', 0)} · "
            f"技能 {s.get('skill_providers', 0)} · 模型 {len(s.get('llm_profiles') or [])}",
            f"启用: {', '.join(s.get('enabled') or []) or '(无)'}",
        ]
        if s.get("sandboxed"):
            rows.append(f"沙盒: {', '.join(s['sandboxed'])}")
        return rows

    def _count(self, search: str) -> int:
        t = _TAB_KEYS[self.tab]
        if t == "plugins":
            return len(self._plugin_items(search, True))
        if t == "installed":
            return len(self._plugin_items(search, False))
        if t == "discover":
            return len(self._discover_items(search))
        return len(self._readonly_rows())

    def _name_at(self, idx: int, search: str) -> Optional[str]:
        t = _TAB_KEYS[self.tab]
        if t not in ("plugins", "installed"):
            return None
        items = self._plugin_items(search, only_enabled=(t == "plugins"))
        return items[idx][0] if 0 <= idx < len(items) else None

    # ── 渲染 (事件循环线程; 行 = str / (style, text) / [(style, text), ...]) ──

    def _tab_strip(self) -> List[Tuple[str, str]]:
        out: List[Tuple[str, str]] = []
        for i, (_key, label) in enumerate(TABS):
            style = "class:cc_tab_active" if i == self.tab else "class:cc_tab"
            out.append((style, f" {label} "))
        return out

    def _section_title(self, t: str, n: int, cursor: int) -> str:
        if t == "discover":
            pos = min(cursor, n - 1) + 1 if n else 0
            return f"Discover plugins ({pos}/{n})"
        titles = {
            "plugins":   f"Active plugins ({n})",
            "installed": f"Installed plugins ({n})",
            "sources":   f"Marketplaces ({n})",
            "errors":    f"Plugin load errors ({n})",
            "stats":     "Plugin stats",
        }
        return titles.get(t, "")

    def _search_row(self, search: str):
        text = (search or "").strip()
        if text:
            return ("class:cc_search", f"○ Search… {text}")
        return ("class:cc_sub", "○ Search...")

    def _discover_filter_line(self, items: List[dict]) -> str:
        """对标 CC 'ALL 3695 · Anthropic Directory 3602 …' 的类别过滤行。"""
        counts: Dict[str, int] = {}
        for m in items:
            c = m.get("category") or "未分类"
            counts[c] = counts.get(c, 0) + 1
        parts = [f"ALL {len(items)}"] + [f"{c} {n}" for c, n in sorted(counts.items())]
        return " · ".join(parts)

    def _two_row_items(self, items: list, cursor: int, discover: bool
                       ) -> List[Any]:
        """两行条目: 第 1 行标记 + 名称信息, 第 2 行缩进灰描述; 超页打 '↓ more below'。"""
        t = _TAB_KEYS[self.tab]
        n = len(items)
        out: List[Any] = []
        if not n:
            out.append(("class:cc_sub", "(no matches)"))
            return out
        cur = min(cursor or 0, n - 1)
        start = 0 if cur < _PAGE else min(cur - _PAGE + 1, n - _PAGE)
        for j, item in enumerate(items[start:start + _PAGE]):
            i = start + j
            is_cur = i == cur
            if discover:
                m = item
                cat = m.get("category") or "未分类"
                official = bool(m.get("official"))
                mark = "›" if is_cur else ("★" if official else "○")
                head = f"{mark} {m.get('name')} · {cat} · {'官方' if official else '社区'}"
                desc = str(m.get("description") or "")
            else:
                name, ver, desc, cap_str = item
                mark = "✓" if name in self._chosen else "○"
                head = f"{mark} {name} v{ver}" + (f" · {cap_str}" if cap_str else "")
            if is_cur:
                out.append(("class:cc_cur", head))
            else:
                out.append(head)
            out.append(("class:cc_desc", "  " + desc[:60]) if desc else "")
        if start + _PAGE < n:
            out.append(("class:cc_sub",
                        f"↓ more below ({n - start - _PAGE} left)"))
        return out

    def _detail_lines(self, search: str = "") -> List[Any]:
        """discover 详情 (Enter to view): 安装命令 + env + /mcp register 提示。

        条目跟随搜索过滤 (与列表同一过滤空间, 详情下标不会指到被滤掉的条目)。
        脚注永远在最后一行。
        """
        t = "discover"
        out: List[Any] = []
        items = self._discover_items(search)
        if not items:
            out.append(("class:cc_title", "Discover · (empty)"))
            out.append(self._footer(t))
            return out
        i = min(self._detail_idx, len(items) - 1)
        m = items[i]
        cat = m.get("category") or "未分类"
        official = bool(m.get("official"))
        out.append(("class:cc_title", f"Discover · {m.get('name')}"))
        out.append(f"  {cat} · {'官方' if official else '社区'}")
        desc = str(m.get("description") or "")
        if desc:
            out.append(("class:cc_desc", "  " + desc[:80]))
        cmd = " ".join([str(m.get("command") or "")]
                       + [str(a) for a in (m.get("args") or [])]).strip()
        cmd = cmd or str(m.get("package") or "")
        out.append(("class:cc_sub", f"  安装: {cmd}") if cmd
                   else ("class:cc_sub", "  安装: (未登记包)"))
        env = m.get("env") or {}
        required = sorted(k for k, v in env.items() if not v)
        defaults = {k: v for k, v in env.items() if v}
        parts: List[str] = []
        if required:
            parts.append(f"env: {', '.join(required)} (需环境变量)")
        if defaults:
            parts.append("默认 " + ", ".join(f"{k}={v}" for k, v in sorted(defaults.items())))
        if parts:
            out.append(("class:cc_sub", "  " + " · ".join(parts)))
        out.append(("class:cc_search", f"  注册: /mcp register {m.get('name')}"))
        out.append(self._footer(t))
        return out

    def _footer(self, t: str):
        return ("class:cc_footer", _TAB_FOOTERS.get(t, "Esc to close"))

    def render(self, cursor: int, search: str) -> List[Any]:
        """当前面板全量行 (会话侧缓存进 _custom_lines 供渲染 + 高度同步)。"""
        lines: List[Any] = [self._tab_strip()]
        lines.append(("class:cc_sub", self._subtitle()))
        t = _TAB_KEYS[self.tab]
        if t == "discover" and self.detail:
            lines.extend(self._detail_lines(search))
            return lines
        if t in ("plugins", "installed", "discover"):
            items = (self._discover_items(search) if t == "discover"
                     else self._plugin_items(search, only_enabled=(t == "plugins")))
            lines.append(("class:cc_title", self._section_title(t, len(items), cursor)))
            lines.append(self._search_row(search))
            if t == "discover":
                lines.append(("class:cc_sub", self._discover_filter_line(items)))
            lines.extend(self._two_row_items(items, cursor, discover=(t == "discover")))
            lines.append(self._footer(t))
        else:
            rows = self._readonly_rows()
            c = min(cursor or 0, len(rows) - 1) if rows else 0
            lines.append(("class:cc_title", self._section_title(t, len(rows), cursor)))
            for i, r in enumerate(rows):
                lines.append(("class:cc_cur", f"› {r}") if i == c else r)
            lines.append(self._footer(t))
        return lines

    # ── 按键状态机 (事件循环线程; 签名契约见模块 docstring) ───────────

    def on_key(self, key: str, cursor: int,
               search: str) -> Tuple[Optional[int], Any, bool]:
        key = str(key or "").lower()
        # 详情视图: Enter/ESC 返回列表 (清搜索回顶), 其它键不动
        if self.detail:
            if key in ("enter", "esc", "escape"):
                self.detail = False
                return (0, KEPT, True)
            return (None, KEPT, False)
        t = _TAB_KEYS[self.tab]
        # tab 切换 (CC: ←→ / tab 循环), 换 tab 清搜索词
        if key in ("left", "right", "tab"):
            d = -1 if key == "left" else +1
            self.tab = (self.tab + d) % len(_TAB_KEYS)
            return (0, KEPT, True)
        n = self._count(search)
        cur = min(cursor or 0, n - 1) if n else 0
        if key in ("up", "down", "j", "k"):
            if n:
                cur = (cur + (1 if key in ("down", "j") else -1)) % n
            return (cur, KEPT, False)
        if key == "space":
            # SPACE 仅 installed tab 有效 (CC 'Space to toggle')
            if t == "installed" and n:
                name = self._name_at(cur, search)
                if name:
                    if name in self._chosen:
                        self._chosen.discard(name)
                    else:
                        self._chosen.add(name)
            return (cur, KEPT, False)
        if key == "enter":
            if t == "discover" and n:
                self._detail_idx = cur
                self.detail = True
                return (0, KEPT, False)
            if t == "installed":
                # ENTER = 整体保存: 与初始启用集有差异才落盘 (避免无意义重写)
                if self._chosen != self._initial:
                    if self.save_fn is not None:
                        try:
                            self.save_fn(sorted(self._chosen))
                        except Exception:
                            pass
                    self._saved = True
                return (None, self._saved, False)
            return (None, KEPT, False)   # 只读 tab: ENTER 无动作
        if key in ("esc", "escape"):
            # ESC 关面板: 保存成功 → True, 原样 → False (调用方据此打提示)
            return (None, self._saved, False)
        return (None, KEPT, False)
