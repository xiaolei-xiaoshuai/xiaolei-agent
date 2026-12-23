"""Fleet State — pt_app 空闲面板与 fleet_live 覆盖层**共享**的 fleet 视图状态机
(2026-10-18 P2 双状态机统一; 此前 fleet_live._dispatch_key 手工镜像 pt_app 的
_step_area/_jump_area/_move/_enter 语义 — 两份手抄改一失一, 1/2/3 跳区语义曾在
两口径间漂移)。

职责边界:
  这里放**纯状态转移** (area/cursor/expanded 的 duck-typed 操作, 输入是任何带
  area/cursor/expanded 属性的对象 — 渲染/高度同步/alt-screen 归各入口自己):
    - pt_app 空闲面板: _fleet_* 方法 → 转移后自己调 _render_fleet_panel/_sync_panel_height
    - fleet_live 覆盖层: _dispatch_key → 转移后 _redraw (view/scroll/expand_all 语义
      与覆盖层三视图纠缠, 留在 fleet_live; area/cursor/expanded 转移统一走本件)

红线: 纯函数面, 不 import 渲染层 / 不碰 bus / 所有属性用 getattr 容错 (覆盖层
测试用 SimpleNamespace 构造 guard, 属性不全也能安全转移)。
"""
from __future__ import annotations

# 区循环序 (pt_app 面板 ←→/tab 与 fleet_live 1/2/3 共用同一命名口径)
AREAS = ("main", "sub", "orch")

# 渲染模式 (2026-10-29): chat = 对话时间线 (默认, 用户拍板), cards = 旧仪表盘卡片。
# v 键切换; cards 是回退通道 — 改对话视图时不许把旧渲染吃掉。
MODE_CHAT = "chat"
MODE_CARDS = "cards"
MODES = (MODE_CHAT, MODE_CARDS)


class FleetState:
    """pt_app 侧视图态持体 — with 上面 4 个纯函数 (duck-typed 操作) 同一实现:
    覆盖层把 guard 自己当 state 传进来 (属性本就在), 面板侧持本对象 + property 桥
    保旧引用名不变 (pt_app._fleet_area/_fleet_cursor/_fleet_expanded)。"""

    __slots__ = ("area", "cursor", "expanded", "mode")

    def __init__(self, area: str = "main", cursor: int = 0, expanded: str = "",
                 mode: str = MODE_CHAT) -> None:
        self.area = area if area in AREAS else "main"
        self.cursor = int(cursor)
        self.expanded = str(expanded or "")
        self.mode = mode if mode in MODES else MODE_CHAT


def toggle_mode(state) -> bool:
    """v 键 — 对话视图 ↔ 卡片视图。缺 mode 属性的对象 (覆盖层 SimpleNamespace)
    按默认 chat 起步, 只设属性不报错 (与其它纯函数同款 getattr 容错)。"""
    cur = str(getattr(state, "mode", MODE_CHAT) or MODE_CHAT)
    if cur not in MODES:
        cur = MODE_CHAT
    try:
        state.mode = MODE_CARDS if cur == MODE_CHAT else MODE_CHAT
    except AttributeError:
        return False
    return True


def reset_details(state) -> None:
    """清视图细节: expanded / expand_all / scroll (对象缺属性时只清有的)。"""
    try:
        state.expanded = ""
    except AttributeError:
        pass
    try:
        state.expand_all = False
    except AttributeError:
        pass
    try:
        state.scroll = 0
    except AttributeError:
        pass


def jump_area(state, area: str, scroll_reset: bool = True) -> bool:
    """1/2/3 跳区 — 设 area, 清展开 (双入口同语义)。area 非法拒绝 False。"""
    if area not in AREAS:
        return False
    state.area = area
    reset_details(state)
    try:
        if scroll_reset:
            state.scroll = 0
    except AttributeError:
        pass
    return True


def cycle_area(state, delta: int) -> bool:
    """pt_app 面板 ←→/tab 循环切区: main→sub→orch→main (清展开)。"""
    try:
        i = AREAS.index(state.area)
    except (AttributeError, ValueError):
        i = 0
    state.area = AREAS[(i + delta) % len(AREAS)]
    reset_details(state)
    return True


def move_cursor(state, delta: int, n_cards: int) -> bool:
    """↑↓/j/k 选卡 — 仅 sub 区有效 (双入口同语义: 主区/编排区无光标 no-op)。

    n_cards <= 0 (子区没卡) 同 no-op。取模回绕 (_fleet_move 历史行为)。"""
    if getattr(state, "area", "main") != "sub" or n_cards <= 0:
        return False
    state.cursor = (state.cursor + delta) % n_cards
    return True


def expand_toggle(state, sids) -> bool:
    """ENTER — 非 sub 区先切 sub (不清已有展开, 历史行为); sub 区切换
    光标卡展开 (sids[光标] clamp)。双入口同语义; 视图细节清理由调用方
    (fleet_live 关心 scroll, pt_app 不关心) — 这里统一清 expand_all。"""
    if getattr(state, "area", "main") != "sub":
        state.area = "sub"
        return True
    sids = list(sids or [])
    if not sids:
        return False
    cur = int(getattr(state, "cursor", 0) or 0)
    cur = max(0, min(cur, len(sids) - 1))
    try:
        state.cursor = cur
    except AttributeError:
        pass
    sid = sids[cur]
    try:
        state.expanded = "" if state.expanded == sid else sid
    except AttributeError:
        pass
    try:
        state.expand_all = False
    except AttributeError:
        pass
    try:
        state.scroll = 0
    except AttributeError:
        pass
    return True
