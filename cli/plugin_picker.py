"""插件管理弹窗 — curses 交互 (上下键 + / 打字过滤 + 空格勾选), 非 TTY 降级为编号文本

对标 hermes: 进弹框后 ↑↓ 移动光标, 按 / 开启过滤 (输关键字即时缩列表),
空格 切换选中, 回车 确认, ESC 取消。curses 引擎在 cli/curses_ui.py (curses_checklist)。
"""
import json
import os
import sys
from pathlib import Path
from typing import Dict, List, Optional

from cli.colors import print_success, print_info, print_error, print_warning

PLUGIN_DIR = Path(__file__).parent.parent / "plugin"
PLUGIN_STATE_PATH = Path(__file__).parent.parent / "data" / "plugin_state.json"
KNOWN_MCP_CATALOG_PATH = Path(__file__).parent.parent / "data" / "known_mcp_servers.json"


def _load_config() -> dict:
    try:
        if PLUGIN_STATE_PATH.exists():
            with open(PLUGIN_STATE_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
    except Exception:
        pass
    return {"enabled_plugins": [], "enabled_skills": []}


def _save_config(cfg: dict) -> None:
    try:
        PLUGIN_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        with open(PLUGIN_STATE_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2, ensure_ascii=False)
    except Exception as e:
        print_error(f"保存失败: {e}")


_get_enabled_set = lambda: set(_load_config().get("enabled_plugins", []))


def _save_enabled(enabled: set) -> None:
    cfg = _load_config()
    cfg["enabled_plugins"] = sorted(enabled)
    _save_config(cfg)


def _discover_all_plugins() -> list:
    seen: dict = {}
    # 旧系统: 枚举 plugin/*/plugin.json
    if PLUGIN_DIR.exists():
        for sub_dir in sorted(PLUGIN_DIR.iterdir()):
            if not sub_dir.is_dir() or sub_dir.name.startswith("_"):
                continue
            plugin_json = sub_dir / "plugin.json"
            if not plugin_json.exists():
                continue
            try:
                with open(plugin_json, "r", encoding="utf-8") as f:
                    cfg = json.load(f)
                name = cfg.get("name", sub_dir.name)
                version = cfg.get("version", "1.0.0")
                description = cfg.get("description", "")
                seen[name] = (name, version, description)
            except Exception:
                pass
    # P1-4: 枚举新系统插件 (plugins/ bundled + ~/.xiaolei/plugins user), 同名旧系统优先
    try:
        from core.plugin_registry import get_plugin_manager
        for _n, _m in get_plugin_manager().discover().items():
            if _n in seen:
                continue
            seen[_n] = (_n, getattr(_m, "version", "0.0.0") or "0.0.0",
                        getattr(_m, "description", "") or "")
    except Exception:
        pass
    return list(seen.values())


def _capability_map() -> Dict[str, List[str]]:
    """插件 → 它提供的能力片段 (2026-11-07 用户现场「Plugin 里没看到 MCP 很怪」)。

    只读 PluginManager 活单例的六个注册面 (mcp / tool / llm / skill / memory / cli),
    纯内存: 不查盘、不起子进程 (面板随时开关都要秒开), **绝不调 activate_all**
    (会把用户关掉的插件重新点亮 = 凭空造副作用)。任何一面异常 → 该面无能力,
    面板照开 (能力只是增强)。cli 命令面经 handler 模块名 `xiaolei_plugin_<插件名>`
    归属 (plugin_registry L416 的 spec_from_file_location 命名, 与加载侧同口径)。

    返回 {插件名: [片段...]}: MCP 带 server 名 (一眼看出挂了哪个 mcp),
    其余按计数; 片段顺序固定 MCP → 工具 → 模型 → 技能目录 → 记忆 → 命令。
    """
    try:
        import core.plugin_registry as pr
        pm = pr.get_plugin_manager()
    except Exception:
        return {}
    if pm is None:
        return {}

    acc: Dict[str, dict] = {}

    def _b(plug: str) -> dict:
        return acc.setdefault(plug, {"mcp": [], "工具": 0, "模型": 0,
                                     "技能目录": 0, "记忆": 0, "命令": 0})

    # MCP 面: {server_name: reg(source_plugin)} — 按插件聚 server 名
    try:
        for _server, reg in (pm.get_mcp_servers() or {}).items():
            plug = getattr(reg, "source_plugin", None)
            if plug:
                _b(plug)["mcp"].append(str(_server))
    except Exception:
        pass
    # 工具 / 模型面: {name: reg(source_plugin)} — 计数
    for _getter, _key in (("get_tools", "工具"), ("get_llm_profiles", "模型")):
        try:
            for _n, reg in (getattr(pm, _getter, lambda: {})() or {}).items():
                plug = getattr(reg, "source_plugin", None)
                if plug:
                    _b(plug)[_key] += 1
        except Exception:
            pass
    # 技能面: [reg(name=插件名)]
    try:
        for reg in (pm.get_skill_providers() or []):
            plug = getattr(reg, "name", None) or getattr(reg, "source_plugin", None)
            if plug:
                _b(plug)["技能目录"] += 1
    except Exception:
        pass
    # 记忆面: [reg(source_plugin)]
    try:
        for reg in (pm.get_memory_providers() or []):
            plug = getattr(reg, "source_plugin", None)
            if plug:
                _b(plug)["记忆"] += 1
    except Exception:
        pass
    # cli 命令面: {命令名: handler} — handler 来自插件模块 (xiaolei_plugin_<名>)
    try:
        for _cmd, handler in (pm.get_cli_commands() or {}).items():
            mod = getattr(handler, "__module__", "") or ""
            plug = mod[len("xiaolei_plugin_"):] if mod.startswith("xiaolei_plugin_") else None
            if plug:
                _b(plug)["命令"] += 1
    except Exception:
        pass

    out: Dict[str, List[str]] = {}
    for plug, b in acc.items():
        frags: List[str] = []
        if b["mcp"]:
            frags.append(f"MCP×{len(b['mcp'])} ({', '.join(b['mcp'])})")
        for _key in ("工具", "模型", "技能目录", "记忆", "命令"):
            if b[_key]:
                frags.append(f"{_key}×{b[_key]}")
        if frags:
            out[plug] = frags
    return out


def _build_rows(entries: list, caps: Optional[Dict[str, List[str]]] = None) -> list:
    """每个插件一行: 'name vX.Y.Z [能力片段 · ] desc…' — 同时作显示和过滤源
    (可按名字/版本/能力/描述过滤, 打 "mcp" 能筛出挂 MCP 的插件)。

    caps (_capability_map 的产物) 放**描述之前**: 面板按宽度截断, 挂尾必被切掉,
    而用户要看的正是能力这一截。caps 缺省 = 老行为 (纯 name+version+desc), 老签名兼容。
    """
    rows = []
    for name, version, desc in entries:
        label = f"{name} v{version}"
        cap_str = " · ".join((caps or {}).get(name) or ())
        if cap_str:
            text = f"{label}  {cap_str}"
        else:
            text = label
        if desc:
            text = f"{text} · {desc[:40]}" if cap_str else f"{text}  {desc[:40]}"
        rows.append(text)
    return rows


def _curses_picker(entries: list, plugin_keys: list, selected: set) -> None:
    """TTY 交互: curses 多选, 上下移动 + / 过滤 + 空格勾选 + 回车确认"""
    from cli.curses_ui import curses_checklist

    items = _build_rows(entries, _capability_map())
    # 名字集合 → 索引集合 (curses_checklist 要 Set[int], 不是名字)
    sel_idx = {i for i, k in enumerate(plugin_keys) if k in selected}
    old_chosen = curses_checklist(
        "🔌 插件管理",
        items,
        sel_idx,
        searchable=True,             # ← 开启 / 打字过滤
        search_labels=items,         # 按 名字/版本/描述 过滤
        status_fn=lambda chosen: f"已选 {len(chosen)} / {len(items)}",
    )
    if old_chosen != sel_idx:
        # 索引 → 名字 落盘
        _save_enabled({plugin_keys[i] for i in old_chosen if i < len(plugin_keys)})
        print_success(f"插件已更新: 启用 {len(old_chosen)} 个")


def _text_picker(entries: list, plugin_keys: list, selected: set) -> None:
    """非 TTY 降级: 编号文本勾选 (保留原交互; 能力片段同样显示 — 管道里也看得见)"""
    items = _build_rows(entries, _capability_map())
    # 名字集合 → 索引集合
    chosen = {i for i, k in enumerate(plugin_keys) if k in selected}
    while True:
        print()
        print("🔌 插件管理 (文本模式)")
        print("=" * 50)
        for i, line in enumerate(items):
            marker = "✓" if i in chosen else " "
            print(f"  [{marker}] {i + 1}. {line}")
        print("=" * 50)
        print(f"  已选 {len(chosen)} 个 | 编号切换 / l全部启用 / u全部禁用 / q退出")
        try:
            choice = input("  输入: ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            break
        if choice in ("q", "quit", "exit", ""):
            break
        elif choice == "l":
            chosen = set(range(len(items)))
        elif choice == "u":
            chosen = set()
        elif choice.isdigit():
            idx = int(choice) - 1
            if 0 <= idx < len(items):
                chosen.symmetric_difference_update({idx})
        else:
            break
    new_names = {plugin_keys[i] for i in chosen if i < len(plugin_keys)}
    if new_names != selected:
        _save_enabled(new_names)
        print_success(f"插件已更新: 启用 {len(new_names)} 个")


# ── /plugin 面板 (2026-11-08, 仿 Claude Code: 分区 → tab → CC 式一体化) ──
#
# 三层结构, 数据面全部只读 (纯内存 + 只读 json, 渲染路径绝不跑 subprocess):
#   `_panel_state()`  — 一张快照喂满所有 tab (entries/enabled/caps/errors/stats/
#                       discover/sources)
#   `_plugin_panel_tui()` — 有 TUI 会话 → `cli.plugin_panel_view.CCStylePluginPanel`
#                       走 `session.custom_panel_blocking` (横向 tab 条 + 搜索 + 两行条目)
#   其余               — 无 TUI 会话回落 curses 逐屏 (`_panel_curses`) / 非 TTY 文本
#                        (`_panel_text`); `XIAOLEI_PLUGIN_PANEL=flat` 回滚老扁平 picker

#: curses 逐屏面板的五个 tab (顺序即编号; 统计放最后 = 只读兜底)
_TAB_ROWS = (
    ("📦 已装", "installed"),
    ("🔍 Discover", "discover"),
    ("📡 来源", "sources"),
    ("⚠️ 错误", "errors"),
    ("📊 统计", "stats"),
)

#: 插件来源目录 → 展示名 (对标 CC Marketplaces tab 的本地映射)
_SOURCE_LABELS = {
    "bundled": "bundled plugins/ (仓库)",
    "user": "user ~/.xiaolei/plugins/",
    "entrypoint": "entrypoint (pip 包)",
}

_SOURCES_PLACEHOLDER = "(未发现插件来源目录 — bundled plugins/ 已迁出, 用户目录为空)"

#: 能力分区 (顺序即段序; 一个插件只落它的**主能力**段, 其余能力仍内联在行标签里)
_SECTION_ORDER = ("模型", "MCP", "技能", "工具", "记忆", "命令", "其他")
_SECTION_LABELS = {
    "模型": "🧠 模型提供商",
    "MCP": "📡 MCP",
    "技能": "🧑‍💻 技能",
    "工具": "🔧 工具",
    "记忆": "🗄 记忆",
    "命令": "⌨️ 命令",
    "其他": "⚪ 其他/未分类",
}


def _load_known_mcp_catalog() -> List[dict]:
    """Discover tab 数据源: data/known_mcp_servers.json 精选 MCP 目录。

    文件形状 `{"version":…, "servers": {name: {package/command/args/env/…}}}`,
    归一成 `[{…, "name": name}]` (缺文件/坏 json → [] 面板照开)。
    """
    try:
        if not KNOWN_MCP_CATALOG_PATH.exists():
            return []
        with open(KNOWN_MCP_CATALOG_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return []
    raw = data.get("servers") if isinstance(data, dict) else data
    out: List[dict] = []
    if isinstance(raw, dict):
        for name, item in raw.items():
            if isinstance(item, dict):
                out.append({**item, "name": str(name)})
    elif isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict) and item.get("name"):
                out.append(dict(item))
    return out


def _panel_state() -> dict:
    """面板数据快照 — 所有 tab 共用一张 dict, 渲染路径零 IO/零 subprocess。

    PluginManager 没起来 (或任何一面炸) → errors/stats 空、面板照开;
    entries 仍可来自旧 `plugin/` 目录扫描, 绝不因为插件系统挂了就打不开面板。
    """
    entries = _discover_all_plugins()
    enabled = _get_enabled_set()
    caps = _capability_map()
    errors: Dict[str, str] = {}
    stats: dict = {}
    manifests: Dict[str, str] = {}
    try:
        from core.plugin_registry import get_plugin_manager
        pm = get_plugin_manager()
        state = pm.get_state() or {}
        errors = dict(state.get("errors") or {})
        stats = {k: state.get(k) for k in (
            "total", "bundled", "user", "tools", "mcp_servers",
            "skill_providers", "llm_profiles", "enabled") if k in state}
        for name, manifest in (pm.discover() or {}).items():
            manifests[str(name)] = str(getattr(manifest, "source", "") or "")
    except Exception:
        errors, stats, manifests = {}, {}, {}
    st = {
        "entries": entries,
        "enabled": set(enabled) & {n for n, _, _ in entries},
        "caps": caps,
        "errors": errors,
        "stats": stats,
        "discover": _load_known_mcp_catalog(),
        "manifests": manifests,
        "sources": [],
    }
    st["sources"] = _source_groups(st)
    return st


def _source_groups(st: dict) -> List[str]:
    """来源 tab: 按 manifest.source 分组 (bundled / user / entrypoint)。"""
    manifests = (st or {}).get("manifests") or {}
    buckets: Dict[str, List[str]] = {}
    for name, _ver, _desc in ((st or {}).get("entries") or []):
        src = str(manifests.get(name) or "")
        label = _SOURCE_LABELS.get(src, src or "未知来源")
        buckets.setdefault(label, []).append(str(name))
    rows = [f"{label} — {len(names)}: {', '.join(names)}"
            for label, names in buckets.items()]
    return rows or [_SOURCES_PLACEHOLDER]


def _discover_row(m: dict) -> str:
    """Discover 条目单行: `★ name · 类别 · 描述` (★ = 官方)。"""
    star = "★" if m.get("official") else "○"
    parts = [f"{star} {m.get('name', '')}"]
    if m.get("category"):
        parts.append(str(m["category"]))
    if m.get("description"):
        parts.append(str(m["description"])[:40])
    return " · ".join(parts)


def _discover_filter_line(catalog: list) -> str:
    """目录过滤行 (对标 CC `ALL N · 类别 n …`)。"""
    counts: Dict[str, int] = {}
    for m in catalog or []:
        cat = str(m.get("category") or "其他")
        counts[cat] = counts.get(cat, 0) + 1
    parts = [f"ALL {len(catalog or [])}"]
    parts += [f"{cat} {n}" for cat, n in counts.items()]
    return " · ".join(parts)


def _error_rows(st: dict) -> List[str]:
    errors = (st or {}).get("errors") or {}
    if not errors:
        return ["✅ 无插件加载错误"]
    return [f"{name}: {msg}" for name, msg in errors.items()]


def _stats_rows(st: dict) -> List[str]:
    s = (st or {}).get("stats") or {}
    if not s:
        return ["(插件系统未启动, 无统计)"]
    llm = s.get("llm_profiles") or []
    llm_n = len(llm) if isinstance(llm, (list, tuple, set)) else llm
    rows = [
        f"total {s.get('total', 0)} · bundled {s.get('bundled', 0)}"
        f" · user {s.get('user', 0)}",
        f"工具 {s.get('tools', 0)} · MCP {s.get('mcp_servers', 0)}"
        f" · 技能 {s.get('skill_providers', 0)} · 模型 {llm_n}",
    ]
    enabled = s.get("enabled") or sorted((st or {}).get("enabled") or ())
    rows.append(f"启用: {', '.join(map(str, enabled))}" if enabled else "启用: (无)")
    return rows


def _tab_count(tab: str, st: dict) -> str:
    """tab 条上的计数 (统计 tab 读 total, 缺 pm 时 `0` — 不再是 `…` 占位)。"""
    st = st or {}
    if tab == "stats":
        total = (st.get("stats") or {}).get("total")
        return str(total if total is not None else 0)
    if tab == "installed":
        return str(len(st.get("entries") or []))
    if tab == "discover":
        return str(len(st.get("discover") or []))
    if tab == "sources":
        return str(len(st.get("sources") or []))
    if tab == "errors":
        return str(len(st.get("errors") or {}))
    return "0"


def _enabled_names_short(names, cap: int = 40) -> str:
    """启用插件名按**词边界**截断 + `+N` 余量 (旧 `[:50]` 硬截会把名字砍半)。"""
    ordered = sorted(str(n) for n in (names or ()))
    shown: List[str] = []
    used = 0
    for i, name in enumerate(ordered):
        extra = len(name) + (1 if shown else 0)
        if shown and used + extra > cap:
            return f"{', '.join(shown)} +{len(ordered) - i}"
        shown.append(name)
        used += extra
    return ", ".join(shown)


def _section_of(caps: List[str]) -> str:
    """插件主能力段 (优先级 = 段序)。"""
    text = " ".join(caps or ())
    for key in ("模型", "MCP", "技能", "工具", "记忆", "命令"):
        if key in text:
            return key
    return "其他"


def _grouped_layout(entries: list, caps: Optional[Dict[str, List[str]]] = None):
    """按能力分区布局 → (items, name_by_idx)。

    段头行 `◆ 段标题 (N)` 混在 items 里做视觉分隔; `name_by_idx` 只映射**插件行**,
    误勾段头在保存时被过滤 (`chosen & set(name_by_idx)`)。
    """
    caps = caps or {}
    groups: Dict[str, list] = {}
    for entry in entries or []:
        name = entry[0]
        groups.setdefault(_section_of(caps.get(name) or []), []).append(entry)
    items: List[str] = []
    name_by_idx: Dict[int, str] = {}
    for key in _SECTION_ORDER:
        bucket = groups.get(key) or []
        if not bucket:
            continue
        items.append(f"◆ {_SECTION_LABELS.get(key, key)} ({len(bucket)})")
        for entry in bucket:
            name_by_idx[len(items)] = entry[0]
            items.append(_build_rows([entry], caps)[0])
    return items, name_by_idx


def _tab_installed(st: dict) -> bool:
    """已装 tab: 能力分区多选, ENTER 保存 (有差异才落盘), ESC 原样。"""
    from cli.curses_ui import curses_checklist

    entries = list((st or {}).get("entries") or [])
    caps = (st or {}).get("caps") or {}
    items, name_by_idx = _grouped_layout(entries, caps)
    enabled = set((st or {}).get("enabled") or ())
    selected = {i for i, name in name_by_idx.items() if name in enabled}
    chosen = curses_checklist(
        f"📦 已装插件 ({len(entries)})",
        items,
        selected,
        cancel_returns=set(selected),
        searchable=True,
        search_labels=items,
        status_fn=lambda c: f"已选 {len([i for i in c if i in name_by_idx])}"
                            f" / {len(name_by_idx)}",
    )
    new_names = {name_by_idx[i] for i in (chosen or set()) if i in name_by_idx}
    if new_names == enabled:
        return False
    _save_enabled(new_names)
    st["enabled"] = new_names
    return True


def _tab_discover(st: dict) -> bool:
    """Discover tab: 浏览精选 MCP, ENTER 看安装命令 + 注册提示 (不改启用集)。"""
    from cli.curses_ui import curses_single_select

    catalog = list((st or {}).get("discover") or [])
    if not catalog:
        print_info("无已知 MCP 精选库 (data/known_mcp_servers.json 缺失或为空)")
        return False
    idx = curses_single_select(
        f"🔍 Discover · {_discover_filter_line(catalog)}",
        [_discover_row(m) for m in catalog],
        0,
    )
    if idx is None or not (0 <= idx < len(catalog)):
        return False
    m = catalog[idx]
    cmd = " ".join([str(m.get("command") or "")] + [str(a) for a in (m.get("args") or [])])
    print_info(f"安装: {cmd.strip()}")
    env = m.get("env") or {}
    if env:
        print_info(f"env: {', '.join(str(k) for k in env)}")
    print_info(f"注册: /mcp register {m.get('name', '')}")
    return False


def _pick_tab(st: dict, current: int = 0) -> Optional[int]:
    """tab 条单选: 标题 `🔌 Plugins · N active · names`, 每行带 · 计数。"""
    from cli.curses_ui import curses_single_select

    enabled = set((st or {}).get("enabled") or ())
    title = (f"🔌 Plugins · {len(enabled)} active · "
             f"{_enabled_names_short(enabled) or '(无)'}")
    items = [f"{label} · {_tab_count(tab, st)}" for label, tab in _TAB_ROWS]
    return curses_single_select(title, items, current)


def _panel_curses(st: dict) -> bool:
    """curses 逐屏面板: tab 条 → 内容屏 → ESC 回 tab 条 → tab 条 ESC 关面板。"""
    from cli.curses_ui import curses_single_select

    while True:
        idx = _pick_tab(st, 0)
        if idx is None or not (0 <= idx < len(_TAB_ROWS)):
            return False
        tab = _TAB_ROWS[idx][1]
        if tab == "installed":
            return _tab_installed(st)
        if tab == "discover":
            _tab_discover(st)
        elif tab == "sources":
            curses_single_select("📡 插件来源",
                                 list(st.get("sources") or [_SOURCES_PLACEHOLDER]), 0)
        elif tab == "errors":
            curses_single_select(
                f"⚠️ 插件加载错误 ({len(st.get('errors') or {})})",
                _error_rows(st), 0)
        elif tab == "stats":
            curses_single_select("📊 插件统计", _stats_rows(st), 0)


def _panel_text(st: dict) -> bool:
    """非 TTY 降级: 编号进 tab, 只读 tab 直接打印。"""
    while True:
        print()
        print("🔌 插件管理 (文本模式)")
        print("=" * 50)
        for i, (label, tab) in enumerate(_TAB_ROWS, 1):
            print(f"  {i}. {label} · {_tab_count(tab, st)}")
        print("=" * 50)
        print("  编号进 tab | q 退出")
        try:
            choice = input("  输入: ").strip().lower()
        except (EOFError, KeyboardInterrupt, StopIteration):
            return False
        if choice in ("q", "quit", "exit"):
            return False
        if not choice.isdigit():
            continue
        idx = int(choice) - 1
        if not (0 <= idx < len(_TAB_ROWS)):
            continue
        tab = _TAB_ROWS[idx][1]
        if tab == "installed":
            return _tab_installed(st)
        if tab == "discover":
            _tab_discover(st)
        elif tab == "sources":
            for row in st.get("sources") or [_SOURCES_PLACEHOLDER]:
                print(f"  {row}")
        elif tab == "errors":
            for row in _error_rows(st):
                print(f"  {row}")
        elif tab == "stats":
            for row in _stats_rows(st):
                print(f"  {row}")


def _plugin_panel_tui(st: dict):
    """TUI 通道: 有活会话 → CC 式 provider; 无会话/无通道 → None (调用方回落)。

    返回 provider 的 close 值 (True = 已保存 / False = 原样), 无 TUI 会话返回 None。
    """
    try:
        from cli import tui_bridge
        sess = tui_bridge.active_session()
    except Exception:
        sess = None
    if sess is None or not hasattr(sess, "custom_panel_blocking"):
        return None
    from cli.plugin_panel_view import CCStylePluginPanel
    panel = CCStylePluginPanel(st, save_fn=lambda names: _save_enabled(set(names)))
    return sess.custom_panel_blocking(panel, default=False)


def _plugin_panel() -> bool:
    """默认面板入口: TUI → CC 式; 否则 curses 逐屏; 都没戏落文本。返回是否改动。"""
    st = _panel_state()
    res = _plugin_panel_tui(st)
    if res is None:
        if sys.stdin.isatty() and sys.stdout.isatty():
            res = _panel_curses(st)
        else:
            res = _panel_text(st)
    if res:
        print_success(f"插件已更新: 启用 {len(_get_enabled_set())} 个")
    return bool(res)


def cmd_toggle() -> None:
    """交互式插件管理 — TTY 走 curses (上下+/过滤), 非 TTY 降级文本"""
    entries = _discover_all_plugins()
    selected = _get_enabled_set()
    plugin_keys = [name for name, _, _ in entries]
    plugin_selected = set(selected & set(plugin_keys))

    if not entries:
        print_warning("未找到插件 (plugin/ 目录下无 plugin.json)")
        return

    if sys.stdin.isatty() and sys.stdout.isatty():
        try:
            _curses_picker(entries, plugin_keys, plugin_selected)
            return
        except Exception as e:
            print_warning(f"curses 弹框不可用 ({e}), 降级为文本模式")
    _text_picker(entries, plugin_keys, plugin_selected)


def show_plugin_picker() -> bool:
    """打开插件管理, 返回是否有变更。

    默认走 CC 式 /plugin 面板 (TUI) / 逐屏 curses / 文本降级;
    `XIAOLEI_PLUGIN_PANEL=flat` 回滚老扁平多选 picker。
    """
    old_enabled = _get_enabled_set().copy()
    if (os.environ.get("XIAOLEI_PLUGIN_PANEL") or "").strip().lower() == "flat":
        cmd_toggle()
        return _get_enabled_set() != old_enabled
    _plugin_panel()
    return _get_enabled_set() != old_enabled


async def apply_plugin_live(old: set, new: set) -> dict:
    """把 enabled_plugins 从 old 变到 new, **当场**加载/卸载到活单例, 当前会话立即生效。

    Step 2 开关面合一: 改调新系统 PluginManager.set_enabled (增量 diff, 不重跑全量),
    撤出/加入 V2 ToolRegistry, MCP 断/连; 状态持久化进新系统 get_state['enabled']
    (迁移旧 data/plugin_state.json 的 enabled_plugins 值, 旧文件保留不动)。
    在 async 上下文 (CLI handler) 里 await 调用。
    返回 {"loaded":[...],"unloaded":[...],"mcp_failed":[...]} (保留旧键名, task_handler 兼容)。
    """
    from core.plugin_registry import get_plugin_manager
    pm = get_plugin_manager()
    # 落盘: 新系统 get_state['enabled'] 持久化 (迁移旧 enabled_plugins 值)
    pm.save_state()
    # 增量 diff 进活单例 (tools 撤出/加入 V2 ToolRegistry, MCP 断/连)
    from core.multi_agent_v2.tools.tool_registry import get_tool_registry
    _res = pm.set_enabled(sorted(new), v2reg=get_tool_registry())
    return {
        "loaded": list(_res.get("activated", [])),
        "unloaded": list(_res.get("deactivated", [])),
        "mcp_failed": list(_res.get("mcp_failed", [])),
    }
