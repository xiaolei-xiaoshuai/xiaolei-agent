"""回归守卫: 会话侧栏实时刷新收集器 (2026-11-19, Phase 2 接 4830b416 Phase 1)。

背景: Phase 1 的持久会话左栏 (cli/pt_app.py `_session_rows`) 是**开栏那一刻**
的快照, 期间新开会话 / 新轮次要等下次 `/switch panel` 才刷新。修法 = 新建
cli/session_sidebar_refresh.py 的 `SessionSidebarCollector` (3s 轮询, 对标
ChromeCollector 的「后台采集 + 内容变化才回调」模式), 本守卫钉死语义:

红线:
① 指纹去重 — 内容不变不刷 / 变了才刷 / active_sid 变化也刷 / **行文本变化也刷**
   (「新轮次」= 轮数变化, sid 不变; 指纹必须是 sids+active 键的超集, 否则 gap 没闭环);
② poll_fn / on_update 抛异常**不许杀线程** (log warning + 继续下轮);
③ stop() 有界返回 — 线程卡在慢 poll / 不理 stop 的 sleep 里也不挂死
   (对齐 tui_bridge 0.5s 有界等待惯例, 到上界返回 False);
④ interval 内轮询次数有上界 (可测计数, 默认 3s 不真睡 — 短 interval 计时);
⑤ 模块零重依赖 — 顶层 import 只有 threading/logging/time/typing,
   绝不 import cli.pt_app / prompt_toolkit / DB (渲染红线: DB 读只发生在这条线程)。
"""

import ast
import inspect
import re
import sys
import threading
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from cli.session_sidebar_refresh import SessionSidebarCollector

MOD_PATH = REPO_ROOT / "cli" / "session_sidebar_refresh.py"


# ── 测试工具 ────────────────────────────────────────────────────────────────

class Cell:
    """可变格: poll_fn 闭包读它, 测试中途改它模拟「新会话出现 / 行文本变化」。"""

    def __init__(self, value):
        self.value = value


def mk(sid, line, active=False):
    return {"sid": sid, "line": line, "active": active}


def wait_until(pred, timeout=3.0):
    """有界等待条件成立 (本模块测试一律不许无界 join)。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.02)
    return False


def run_collect(c, stop=True):
    """起线程 → 有界等到 poll_count 到 2 (证明真的在轮询) → 可选停掉。"""
    c.start()
    assert wait_until(lambda: c.poll_count >= 2), "轮询未启动"
    if stop:
        assert c.stop(), "stop() 未在界内确认线程退出"
    return c


# ── ① 指纹去重 ─────────────────────────────────────────────────────────────

def test_first_poll_seeds_unchanged_content_never_refreshes():
    rows = [mk("a1", "a1 [完成] 12 轮"), mk("a2", "a2 [在跑] 3 轮")]
    updates = []
    c = SessionSidebarCollector(lambda: [dict(r) for r in rows],
                                lambda r, s: updates.append((list(r), s)),
                                interval=0.03)
    run_collect(c)
    assert len(updates) == 1, f"内容不变只许首轮种一次, 实际 {len(updates)} 次"
    assert updates[0][1] == ""            # 无 active 行 → active_sid 空
    assert [r["sid"] for r in updates[0][0]] == ["a1", "a2"]


def test_content_change_triggers_update():
    cell = Cell([mk("a1", "a1 [完成] 12 轮")])
    updates = []
    c = SessionSidebarCollector(lambda: list(cell.value),
                                lambda r, s: updates.append(list(r)),
                                interval=0.03)
    c.start()
    assert wait_until(lambda: len(updates) == 1)
    cell.value.append(mk("b9", "b9 [在跑] 1 轮"))      # 新会话出现
    assert wait_until(lambda: len(updates) == 2), "新增 sid 未触发刷新"
    assert [r["sid"] for r in updates[-1]] == ["a1", "b9"]
    assert c.stop()


def test_active_sid_change_triggers_update():
    cell = Cell([mk("a1", "同一行", active=True), mk("a2", "另一行")])
    active_seen = []
    c = SessionSidebarCollector(lambda: list(cell.value),
                                lambda r, s: active_seen.append(s),
                                interval=0.03)
    c.start()
    assert wait_until(lambda: active_seen == ["a1"]), f"首轮 active_sid 未推导出: {active_seen}"
    cell.value[0]["active"] = False
    cell.value[1]["active"] = True
    assert wait_until(lambda: active_seen == ["a1", "a2"]), "active_sid 变化未触发刷新"
    assert c.stop()


def test_line_text_change_triggers_update():
    """「新轮次」= 轮数变化 (line 文本变, sid 不变) — 必须刷, 否则 gap 没闭环。"""
    cell = Cell([mk("a1", "12 轮/204 行 完成")])
    updates = []
    c = SessionSidebarCollector(lambda: list(cell.value),
                                lambda r, s: updates.append(list(r)),
                                interval=0.03)
    c.start()
    assert wait_until(lambda: len(updates) == 1)
    cell.value[0]["line"] = "13 轮/231 行 完成"        # 同 sid, 行文本变
    assert wait_until(lambda: len(updates) == 2), "行文本变化未触发刷新 (sids 键不够)"
    assert c.stop()


# ── ② 异常不杀线程 ──────────────────────────────────────────────────────────

def test_poll_exception_thread_survives_and_recovers():
    calls = {"n": 0}

    def flaky_poll():
        calls["n"] += 1
        if calls["n"] <= 2:
            raise RuntimeError("模拟 DB 抖动")
        return [mk("a1", "行")]

    c = SessionSidebarCollector(flaky_poll, lambda r, s: None, interval=0.03)
    c.start()
    assert wait_until(lambda: c.poll_count >= 4), "poll 抛异常后线程死了 (未继续轮询)"
    assert c.update_count >= 1, "异常轮之后未恢复通知"
    assert c.stop()


def test_on_update_exception_thread_survives():
    def boom(rows, active_sid):
        raise RuntimeError("模拟 UI 线程崩")

    c = SessionSidebarCollector(lambda: [mk("a1", "行")], boom, interval=0.03)
    c.start()
    assert wait_until(lambda: c.poll_count >= 3), "on_update 抛异常后线程死了"
    assert c.update_count == 0, "on_update 失败不许计成功通知"
    # 指纹已提交: 内容不变 → 后续轮次不重触发 (update_count 恒 0)
    assert c.stop()
    assert c.update_count == 0


# ── ③ stop 有界 ───────────────────────────────────────────────────────────

def test_stop_is_bounded_and_thread_dies():
    c = SessionSidebarCollector(lambda: [], lambda r, s: None, interval=0.03)
    c.start()
    assert wait_until(lambda: c.poll_count >= 2)
    t0 = time.monotonic()
    assert c.stop() is True
    assert (time.monotonic() - t0) < 1.0, "stop() 挂死 (界内没返回)"
    assert not c.is_alive()


def test_stop_on_unstarted_returns_true():
    c = SessionSidebarCollector(lambda: [], lambda r, s: None)
    assert c.stop() is True            # 从未 start → 没有活线程, 直接 True
    assert c.stop() is True            # 幂等


def test_stop_bounded_when_sleep_ignores_stop():
    """注入不理 stop 的 sleep: 线程被焊在里面 — stop() 仍到上界返回 False, 不挂死。"""
    def stuck_sleep(x):
        time.sleep(0.4)               # 无视参数, 也不感知 stop 事件

    c = SessionSidebarCollector(lambda: [], lambda r, s: None,
                                interval=0.05, sleep=stuck_sleep)
    c.start()
    assert wait_until(lambda: c.poll_count >= 2)
    t0 = time.monotonic()
    assert c.stop(join_timeout=0.2) is False, "上界内没返回 — 违反有界红线"
    assert (time.monotonic() - t0) < 1.5, "stop() 超出上界挂死"
    assert wait_until(lambda: not c.is_alive(), timeout=3.0), "sleep 结束后线程应自退"


def test_external_stop_event_wired():
    ev = threading.Event()
    c = SessionSidebarCollector(lambda: [], lambda r, s: None,
                                interval=0.03, stop_event=ev)
    c.start()
    assert wait_until(lambda: c.poll_count >= 2)
    assert c.stop() is True
    assert ev.is_set(), "stop() 必须置位外部 stop 事件 (归外部所有, 内部不 clear)"


def test_thread_is_one_shot_no_reuse_assumed():
    """CPython Thread 一次性: stop 后再 start() 抛 RuntimeError — 钉死语义,
    接线侧别假设可复用 (要再刷就新建实例, 与 TUI 会话同生命周期)。"""
    import pytest

    c = SessionSidebarCollector(lambda: [mk("a1", "行")], lambda r, s: None,
                                interval=0.03)
    c.start()
    assert c.stop()
    with pytest.raises(RuntimeError):
        c.start()


# ── ④ 轮询次数上界 ─────────────────────────────────────────────────────────

def test_poll_count_upper_bound_within_interval():
    """短 interval 真计时: interval 内轮询次数有上界 (不许空转加速刷)。"""
    interval = 0.05
    c = SessionSidebarCollector(lambda: [], lambda r, s: None, interval=interval)
    c.start()
    time.sleep(0.25)
    n = c.poll_count
    assert c.stop()
    assert n >= 4, f"0.25s / 0.05s 内至少 4 次轮询, 实际 {n}"
    assert n <= int(0.25 / interval) + 2, f"轮询次数 {n} 超上界 — 空转刷"


def test_default_interval_is_3s():
    sig = inspect.signature(SessionSidebarCollector.__init__)
    assert sig.parameters["interval"].default == 3.0, \
        "默认 interval 必须是 3.0s (ChromeCollector 3s 慢档口径)"


# ── ⑤ 模块零重依赖 ─────────────────────────────────────────────────────────

def test_module_top_level_imports_are_light():
    """顶层 import 只许 threading/logging/time/typing (AST 切片)。"""
    tree = ast.parse(MOD_PATH.read_text())
    mods = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            mods.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            mods.add((node.module or "").split(".")[0])
    allowed = {"__future__", "logging", "threading", "time", "typing"}
    assert mods <= allowed, f"重依赖混入顶层 import: {mods - allowed}"


def test_module_has_no_ui_or_db_imports_anywhere():
    """源码全切片: 任何一行的 import **语句**都不许碰 pt_app / prompt_toolkit / DB。

    只认真 import 语句 (剥空白后以 import/from 开头**且能 ast.parse**),
    docstring/注释里提这些名字的散文行不算。
    """
    for l in MOD_PATH.read_text().splitlines():
        s = l.strip()
        if not re.match(r"^(import|from)\s", s):
            continue
        try:
            ast.parse(s)
        except SyntaxError:
            continue                              # 散文行不是真 import
        assert "pt_app" not in s, f"渲染红线: 收集器 import 了 pt_app → {l}"
        assert "prompt_toolkit" not in s, f"顶层不许碰 UI 框架 → {l}"
        assert "sqlite" not in s and "conversation_threads" not in s, \
            f"DB 读必须走 poll_fn 闭包 → {l}"
        assert not re.match(r"^from\s+core\b", s), f"core 层依赖不许进本模块 → {l}"


def test_module_imports_anywhere_are_light():
    """AST 全量: 文件里任何深度 (含函数级) 的 import 都不许碰 UI/DB 层。"""
    tree = ast.parse(MOD_PATH.read_text())
    forbidden = {"pt_app", "prompt_toolkit", "sqlite3", "conversation_threads"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                assert a.name.split(".")[0] not in forbidden, f"重依赖 import: {a.name}"
                assert not a.name.split(".")[0].startswith("core"), f"core 依赖: {a.name}"
        elif isinstance(node, ast.ImportFrom):
            mod = (node.module or "").split(".")[0]
            assert mod not in forbidden, f"重依赖 from import: {node.module}"
            assert mod != "core", f"core 依赖: {node.module}"


# ── 线程属性 ───────────────────────────────────────────────────────────────

def test_daemon_thread_flag():
    c = SessionSidebarCollector(lambda: [], lambda r, s: None)
    assert isinstance(c, threading.Thread)
    assert c.daemon is True, "daemon 必须开 — 不许进程退出时拖住 TUI 主循环"


def test_active_sid_derivation_rules():
    """首个 active 行的 sid; 无 active 行 → '' (on_update 的第二参)。"""
    seen = []
    cell = Cell([mk("a1", "x")])
    c = SessionSidebarCollector(lambda: list(cell.value),
                                lambda r, s: seen.append(s), interval=0.03)
    c.start()
    assert wait_until(lambda: len(seen) == 1 and seen[0] == ""), "无 active 行须传空串"
    cell.value[0]["active"] = True
    assert wait_until(lambda: len(seen) == 2 and seen[1] == "a1"), "active 行 sid 未传出"
    assert c.stop()
