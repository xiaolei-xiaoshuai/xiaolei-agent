"""回归守卫: CC 式会话大面板 provider (cli/session_panel_view.py, 2026-11-19 Phase 2)。

修/建语义: provider 是纯逻辑状态机 (数据全从 state 进, 渲染/按键零 IO),
本守卫固化它的行为契约 — 主 agent 接线 (pt_app 通道 + session_handler 动词) 时
靠这套断言确认 provider 没被改歪:

  - 六 tab 条字面 + 活动 tab 反色框 (class:cc_tab_active)
  - 各 tab 过滤正确 (进行中/已完成/失败/子代理), 含**完成类 exit_reason 负向对照**:
    普通 error / 非完成类 exit_reason 一律不算完成
  - 搜索过滤 (在 tab 过滤空间内)、↓ more below 分页、详情视图字段
  - 统计计数 + 最近 N 天分布 (compute_stats 纯算)
  - 行全为 (style, text) 二元组 (tab 条为片段列表, 同插件面板 CC 行形状),
    _panel_formatted_text 同款归一化后 fragment_list_to_text 不炸
  - 源码切片断言零 IO (无 open(/subprocess/DB/ledger/pt_app/prompt_toolkit import)
  - 完成类集合与 task_continuation._COMPLETED_EXIT_REASONS 相等 (防漂移)

hermetic: 纯内存 fixture + 只读源码切片, 不写 ~/.xiaolei、不外网。
"""
from datetime import date, timedelta
from pathlib import Path

from prompt_toolkit.formatted_text import fragment_list_to_text

from cli.plugin_panel_view import KEPT
from cli.session_panel_view import (
    CCStyleSessionPanel,
    COMPLETED_EXIT_REASONS,
    TABS,
    compute_stats,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


# ── fixture: 11 条会话, 覆盖六种归属口径 ────────────────────────────────

def _iso(days_ago: int) -> str:
    return (date.today() - timedelta(days=days_ago)).isoformat()


def _items() -> list:
    return [
        # 进行中 (顶层)
        {"id": "run01abc", "status": "running", "label": "进行中", "stale": False,
         "title": "棋局推演 chess solver", "task": "chess best move", "turns": 3,
         "rows": 41, "last_activity": _iso(0), "is_child": False},
        # 进行中 · 疑似已断 (stale)
        {"id": "run02abc", "status": "running", "label": "进行中", "stale": True,
         "title": "僵尸任务", "task": "", "turns": 1, "rows": 8,
         "last_activity": _iso(0), "is_child": False},
        # 已完成 — exit_reason 完成类
        {"id": "done01abc", "status": "complete", "label": "已完成", "stale": False,
         "title": "修好了", "task": "", "turns": 9, "rows": 120,
         "last_activity": _iso(1), "is_child": False,
         "exit_reason": "plan_completed"},
        # 已完成 — 无 exit_reason, 靠 status=completed 回落
        {"id": "done02abc", "status": "completed", "label": "已完成", "stale": False,
         "title": "状态回落", "task": "", "turns": 2, "rows": 12,
         "last_activity": _iso(3), "is_child": False},
        # 已完成 — completed_with_answer
        {"id": "ans03abc", "status": "complete", "label": "已完成", "stale": False,
         "title": "答完了", "task": "", "turns": 4, "rows": 30,
         "last_activity": _iso(2), "is_child": False,
         "exit_reason": "completed_with_answer"},
        # 失败 — 无 exit_reason, status=error
        {"id": "err04abc", "status": "error", "label": "出错", "stale": False,
         "title": "崩了", "task": "", "turns": 1, "rows": 5,
         "last_activity": _iso(3), "is_child": False},
        # 失败 — 非完成类 exit_reason (未完成口径)
        {"id": "int05abc", "status": "interrupted", "label": "未完成", "stale": False,
         "title": "被掐了", "task": "", "turns": 6, "rows": 55,
         "last_activity": _iso(5), "is_child": False,
         "exit_reason": "idle_round_limit"},
        # 失败 — 负向对照: user_aborted 非完成类
        {"id": "err06abc", "status": "error", "label": "出错", "stale": False,
         "title": "用户取消", "task": "", "turns": 0, "rows": 0,
         "last_activity": _iso(3), "is_child": False,
         "exit_reason": "user_aborted"},
        # 子代理 × 3 (各占一个归属 tab)
        {"id": "chrun01a", "status": "running", "label": "进行中", "stale": False,
         "title": "子代理跑批", "task": "batch", "turns": 2, "rows": 20,
         "last_activity": _iso(0), "is_child": True, "parent_id": "run01abc"},
        {"id": "chdone1a", "status": "complete", "label": "已完成", "stale": False,
         "title": "子代理交付", "task": "", "turns": 5, "rows": 60,
         "last_activity": _iso(1), "is_child": True, "parent_id": "done01abc",
         "exit_reason": "deliverable_complete"},
        {"id": "chfail1a", "status": "error", "label": "出错", "stale": False,
         "title": "子代理失败", "task": "", "turns": 3, "rows": 18,
         "last_activity": _iso(30), "is_child": True, "parent_id": "int05abc",
         "exit_reason": "llm_error"},
    ]


def _panel(tab: int = 0, **kw) -> CCStyleSessionPanel:
    state = {"items": _items(), "current_sid": "run01abc", "tab": tab}
    state.update(kw)
    return CCStyleSessionPanel(state)


def _tab(key: str) -> list:
    return CCStyleSessionPanel({"items": _items()})._tab_items(key, "")


def _line_texts(lines) -> list:
    """把行摊平成纯文本 (二元组取 text; 片段列表全拼)。"""
    out = []
    for l in lines:
        if isinstance(l, tuple):
            out.append(l[1])
        else:
            out.append("".join(f[1] for f in l))
    return out


# ── 1. 六 tab 条字面 + 反色框 ────────────────────────────────────────────

def test_tab_strip_literals_and_active_box():
    assert [label for _k, label in TABS] == ["全部", "进行中", "已完成", "失败", "子代理", "统计"]
    p = _panel(tab=0)
    lines = p.render()
    strip = lines[0]
    assert isinstance(strip, list), "tab 条是 CC 片段列表行 (同插件面板)"
    assert [f[1] for f in strip] == [" 全部 ", " 进行中 ", " 已完成 ", " 失败 ", " 子代理 ", " 统计 "]
    assert [f[0] for f in strip] == (
        ["class:cc_tab_active"] + ["class:cc_tab"] * 5), "活动 tab 反色框"
    # 换 tab 反色框跟着走
    p2 = _panel(tab=3)
    styles2 = [f[0] for f in p2.render()[0]]
    assert styles2 == ["class:cc_tab"] * 3 + ["class:cc_tab_active"] + ["class:cc_tab"] * 2


def test_subtitle_counts():
    p = _panel()
    lines = _line_texts(p.render())
    assert "11 会话 · 3 进行中 · 4 已完成" in lines, lines


# ── 2. 各 tab 过滤正确 (含完成类负向对照) ──────────────────────────────

def test_running_tab_only_running_status():
    got = {it["id"] for it in _tab("running")}
    assert got == {"run01abc", "run02abc", "chrun01a"}


def test_completed_tab_exit_reason_and_status_fallback():
    got = {it["id"] for it in _tab("completed")}
    # 完成类 exit_reason (3) + status 回落 (done02abc)
    assert got == {"done01abc", "done02abc", "ans03abc", "chdone1a"}
    # 负向对照: 普通 error / 非完成类 exit_reason 一律不算完成
    for bad in ("err04abc", "err06abc", "int05abc", "chfail1a", "run01abc"):
        assert bad not in got


def test_failed_tab_unfinished_semantics():
    got = {it["id"] for it in _tab("failed")}
    # status=error / 非完成类 exit_reason (含子代理失败)
    assert got == {"err04abc", "int05abc", "err06abc", "chfail1a"}
    # 已完成的不算失败
    assert not ({it["id"] for it in _tab("completed")} & got)


def test_child_tab_only_is_child():
    got = _tab("child")
    assert {it["id"] for it in got} == {"chrun01a", "chdone1a", "chfail1a"}
    assert all(it["is_child"] for it in got)


def test_all_tab_is_full_items():
    assert len(_tab("all")) == 11


# ── 3. 搜索过滤 (在 tab 过滤空间内) ─────────────────────────────────────

def test_search_filters_within_tab():
    p = _panel(tab=0)
    assert len(p._tab_items("all", "chess")) == 1          # 只有 run01abc 的 title/task 带 chess
    assert len(p._tab_items("all", "CHESS")) == 1          # 大小写不敏感
    # 搜索空间 = tab 过滤空间: 失败 tab 里搜 chess → 0
    assert len(p._tab_items("failed", "chess")) == 0
    # exit_reason 也进搜索堆 (搜 user_aborted 能捞出 err06abc)
    assert [it["id"] for it in p._tab_items("all", "user_aborted")] == ["err06abc"]
    # 渲染面: 搜索行回显 + 条目数跟着过滤
    lines = _line_texts(p.render(0, "chess"))
    assert "○ Search… chess" in lines
    assert "全部会话 (1)" in lines


# ── 4. 分页 ↓ more below ───────────────────────────────────────────────

def test_paging_more_below_and_page_config():
    p = _panel(tab=1, page=2)          # 进行中 3 条, 每屏 2
    lines = _line_texts(p.render(0, ""))
    assert "↓ more below (1 left)" in lines
    # cursor 翻到第二页: 剩余 0 → 不再打 more below
    assert not any("more below" in t for t in _line_texts(p.render(2, "")))
    # page 可配: 每屏 5 (默认) 时 3 条进行中不翻页
    p5 = _panel(tab=1)
    assert not any("more below" in t for t in _line_texts(p5.render(0, "")))


# ── 5. 详情视图 (turns/rows/last_activity/exit_reason) ─────────────────

def test_detail_view_fields():
    p = _panel(tab=2)                       # 已完成 tab
    new_cursor, close, _clear = p.on_key("enter", 0, "")
    assert close is KEPT and new_cursor == 0    # 进详情, 面板保持
    assert p.detail is True
    lines = _line_texts(p.render(0, ""))
    it = _tab("completed")[0]            # done01abc
    assert f"会话 · {it['id']}" in lines
    assert any("9 轮 · 120 行" in t for t in lines)      # turns/rows
    assert any("exit_reason: plan_completed" in t for t in lines)
    assert any(t.startswith("  最后活跃") or "最后活跃" in t for t in lines)
    assert any("/switch" in t for t in lines)
    # 详情 ENTER → close 值 = sid (主 agent 接 /switch), ESC → 回列表清搜索
    _nc, close2, _c2 = p.on_key("enter", 0, "")
    assert close2 == it["id"] and p.detail is False
    p.on_key("enter", 0, "")                 # 再进一次详情 (cursor 0 = done01abc)
    assert p.detail is True
    _nc, close3, cleared = p.on_key("esc", 0, "chess")
    assert close3 is KEPT and cleared is True


# ── 6. 统计 tab + compute_stats 纯算 ───────────────────────────────────

def test_compute_stats_counts_and_daily_window():
    stats = compute_stats(_items(), days=7)
    assert stats["total"] == 11
    assert stats["running"] == 3
    assert stats["completed"] == 4
    assert stats["failed"] == 4
    assert stats["children"] == 3
    assert stats["status_counts"] == {
        "running": 3, "complete": 3, "completed": 1,
        "error": 3, "interrupted": 1,
    }
    # 最近 7 天分布: 窗口内 10 条 (chfail1a 在 30 天前, 出窗)
    daily = stats["daily"]
    assert len(daily) == 7
    assert sum(n for _d, n in daily) == 10
    # 今天 (最后一格) = run01abc/run02abc/chrun01a 三条
    assert daily[-1][1] == 3
    # 窗口可配: days=31 时 30 天前的 chfail1a 也入窗 → 全 11 条
    assert sum(n for _d, n in compute_stats(_items(), days=31)["daily"]) == 11


def test_stats_tab_uses_state_stats_when_given():
    p = _panel(tab=5, stats={"total": 99, "running": 1, "completed": 2,
                              "failed": 3, "children": 4,
                              "status_counts": {"running": 1},
                              "daily": [("01-01", 99)]})
    lines = _line_texts(p.render(0, ""))
    assert any("共 99 条" in t for t in lines)
    assert any("01-01 99" in t for t in lines)


def test_stats_tab_fallback_compute_from_items():
    lines = _line_texts(_panel(tab=5).render(0, ""))
    assert any("共 11 条 · 进行中 3 · 已完成 4" in t for t in lines)


# ── 7. 行全为二元组 (tab 条为片段列表) + 归一化后 fragment_list_to_text 不炸 ──

def test_all_lines_are_tuples_and_normalize_without_crash():
    ok_styles = {"class:cc_tab", "class:cc_tab_active", "class:cc_sub",
                 "class:cc_title", "class:cc_search", "class:cc_cur",
                 "class:cc_desc", "class:cc_footer", ""}
    for tab in range(6):
        p = _panel(tab=tab)
        lines = p.render(0, "")
        for l in lines:
            if isinstance(l, tuple):
                assert len(l) == 2 and isinstance(l[0], str) and isinstance(l[1], str), l
                assert l[0] in ok_styles or l[0].startswith("fg:"), f"style 越界: {l}"
            else:
                assert isinstance(l, list) and l, l
                for f in l:
                    assert len(f) == 2 and isinstance(f[0], str) and isinstance(f[1], str), f
                    assert f[0] in ok_styles or f[0].startswith("fg:"), f
            # _panel_formatted_text 同款归一化: 二元组行 → [二元组], 再走
            # fragment_list_to_text (prompt_toolkit 官方摊平, 炸不炸在这验)
            norm = [l] if isinstance(l, tuple) else l
            fragment_list_to_text(norm)
        # 详情视图同验
        if tab != 5:
            p.on_key("enter", 0, "")
            for l in p.render(0, ""):
                norm = [l] if isinstance(l, tuple) else l
                fragment_list_to_text(norm)
            p.on_key("esc", 0, "")


# ── 8. 按键状态机 (tab 循环 / 光标 wrap / close 值) ────────────────────

def test_on_key_tab_cycle_and_cursor_wrap():
    p = _panel(tab=0)
    _nc, close, cleared = p.on_key("right", 0, "")
    assert p.tab == 1 and close is KEPT and cleared is True
    p = _panel(tab=0)
    _nc, close, _c = p.on_key("left", 0, "")          # 循环到 5 (统计)
    assert p.tab == 5 and close is KEPT
    p = _panel(tab=5)
    _nc, close, _c = p.on_key("right", 0, "")          # 循环回 0
    assert p.tab == 0 and close is KEPT
    # 光标 wrap (全部 tab 11 条): down from 0 → 1; up from 0 → 10
    p = _panel(tab=0)
    nc, close, _c = p.on_key("down", 0, "")
    assert nc == 1 and close is KEPT
    nc, close, _c = p.on_key("up", 0, "")
    assert nc == 10 and close is KEPT
    # j/k 同义
    nc, _cl, _c = p.on_key("k", 10, "")
    assert nc == 9
    # 列表 ESC → close 值 None (取消, 不切换); 统计 tab ENTER 无动作
    _nc, close, _c = p.on_key("esc", 0, "")
    assert close is None
    p = _panel(tab=5)
    _nc, close, _c = p.on_key("enter", 0, "")
    assert close is KEPT
    # 空列表 ENTER 无动作 (不炸)
    p_empty = CCStyleSessionPanel({"items": [], "tab": 1})
    _nc, close, _c = p_empty.on_key("enter", 0, "")
    assert close is KEPT


def test_empty_state_renders_without_crash():
    p = CCStyleSessionPanel({})
    lines = _line_texts(p.render(0, ""))
    assert "(没有匹配的会话)" in lines
    for tab in range(6):
        p.tab = tab
        _line_texts(p.render(0, ""))        # 每个 tab 都不炸


# ── 9. 完成类集合防漂移 (镜像 task_continuation, 不许两边各改) ─────────

def test_completed_exit_reasons_mirrors_task_continuation():
    from core.memory.task_continuation import _COMPLETED_EXIT_REASONS
    assert set(COMPLETED_EXIT_REASONS) == set(_COMPLETED_EXIT_REASONS)


# ── 10. 源码切片零 IO (不 open / 不 subprocess / 不 DB/ledger import) ───

def test_provider_source_is_zero_io():
    src = (REPO_ROOT / "cli" / "session_panel_view.py").read_text(encoding="utf-8")
    for bad in ("open(", "subprocess", "prompt_toolkit", "pt_app",
                "ledger", "sqlite", "from core", "import core",
                "expanduser", "Path.home", ".venv"):
        assert bad not in src, f"零 IO 红线被踩: {bad!r}"
    # 顶层只许 stdlib + 纯 typing 模块 + 插件面板 KEPT 哨兵 (纯 typing 模块)
    top_imports = [l for l in src.splitlines()
                   if l.startswith("import ") or l.startswith("from ")]
    allowed_prefixes = ("from datetime", "from typing", "import typing",
                       "from cli.plugin_panel_view import KEPT")
    for line in top_imports:
        assert any(line.startswith(p) for p in allowed_prefixes), f"顶层 import 越界: {line!r}"
