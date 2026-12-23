"""回归守卫 — 聚焦窗口 `[`/`]` 切子代理 (2026-11-04, 用户拍板「轻档」)。

背景 (用户现场「多 agent 弹窗排队」):
    多子代理并行时, 聚焦窗口 (L2) 单实例独占日志区, 用户只能"看"一个;
    想看下一个必须 esc 退主线 → 找下一块 → 再进。主观就是"排队"。

轻档修法 (`cli/pt_app.py`):
    聚焦窗口开着 + 输入行空白时, `[`/`]` = 上一个/下一个子代理,
    纯内存换 `_view_focus_sid` (走 `_enter_view_focus`, 不退回主线、不排队),
    轮播浏览所有子代理。顺序 = `_fleet_sub_sids()` (面板选卡同款, 循环环绕)。

本守卫锁 8 件事:
  1. `]` 切到下一个 sid, 且日志区仍锁在聚焦 buffer (不退回主线);
  2. 切换后底栏 `cli.view_focus` 跟随更新 (sid 换成新卡);
  3. `[` 切到上一个, 且首尾循环环绕;
  4. 聚焦窗口关闭时 step 是 no-op (不动任何状态);
  5. 子代理卡表为空时 step 是 no-op;
  6. 只剩一张卡时 step 不切 (nxt == cur);
  7. 当前 sid 已不在卡表 (卡被摘掉) 时, `]`→首卡 / `[`→末卡 (边界入列);
  8. `[`/`]` 两个键位确实注册进 bindings; 底栏 hint 写明 `[ ] 切换子代理`。
"""
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from tests.regress.test_regress_subagent_view_focus import FakeBus, _session


def _three_subs():
    bus = FakeBus()
    bus.card("s1", task="任务A")
    bus.card("s2", task="任务B")
    bus.card("s3", task="任务C")
    return bus


# ── 1/2. `]` 切下一个 + 底栏跟随 ─────────────────────────────────────────────

def test_next_step_switches_sid_and_keeps_focus_buffer():
    bus = _three_subs()
    s = _session(bus)
    s._enter_view_focus("s1")

    s._view_focus_step(+1)

    assert s._view_focus_sid == "s2", "应切到下一个子代理"
    assert s._log_control.buffer is s._view_focus_buf, "日志区必须仍锁在聚焦 buffer"
    assert s.cli.view_focus and s.cli.view_focus["sid"] == "s2", "底栏视角标识跟随更新"


# ── 3. `[` 切上一个 + 首尾环绕 ───────────────────────────────────────────────

def test_prev_step_switches_and_wraps():
    bus = _three_subs()
    s = _session(bus)
    s._enter_view_focus("s2")

    s._view_focus_step(-1)
    assert s._view_focus_sid == "s1", "`[` 切到上一个"
    s._view_focus_step(-1)
    assert s._view_focus_sid == "s3", "首卡再 `[` 环绕到末卡"
    s._view_focus_step(+1)
    assert s._view_focus_sid == "s1", "末卡 `]` 环绕回首卡"


# ── 4/5/6. no-op 分支 ────────────────────────────────────────────────────────

def test_step_noop_when_window_closed():
    bus = _three_subs()
    s = _session(bus)
    s._view_focus_sid = ""          # 窗口没开
    before = s.cli.view_focus
    s._view_focus_step(+1)
    assert s._view_focus_sid == "", "窗口关闭不得凭空开窗"
    assert s.cli.view_focus is before, "不得动底栏视角"


def test_step_noop_when_no_sub_cards():
    bus = FakeBus()                 # 零张子代理卡
    s = _session(bus)
    s._enter_view_focus("orphan")
    assert s._view_focus_sid == "orphan"
    s._view_focus_step(+1)
    assert s._view_focus_sid == "orphan", "无卡表时保持现状, 不乱切"


def test_step_noop_when_single_card():
    bus = FakeBus()
    bus.card("s1")
    s = _session(bus)
    s._enter_view_focus("s1")
    s._view_focus_step(+1)
    assert s._view_focus_sid == "s1", "只剩一张卡切来切去还是它, 不动"


# ── 7. 当前 sid 已被摘出卡表 → 边界入列 ─────────────────────────────────────

def test_step_with_stale_sid_enters_from_edge():
    bus = _three_subs()
    s = _session(bus)
    s._enter_view_focus("gone")     # 看的是一个已无卡的 sid
    s._view_focus_step(+1)
    assert s._view_focus_sid == "s1", "`]` 从首卡入列"
    s._enter_view_focus("gone")
    s._view_focus_step(-1)
    assert s._view_focus_sid == "s3", "`[` 从末卡入列"


# ── 8. 键位注册 + hint 文案 ──────────────────────────────────────────────────

def test_bracket_keys_registered_in_bindings():
    s = _session(FakeBus())
    flat = set()
    for b in s._bindings.bindings:
        flat.update(str(k) for k in b.keys)
    assert "[" in flat and "]" in flat, "`[`/`]` 两个键位必须注册进全屏键位表"


def test_status_hint_mentions_switch_keys():
    bus = _three_subs()
    s = _session(bus)
    s._enter_view_focus("s2")
    flat = " ".join(t for ln in s._status_lines(400) for _, t in ln if isinstance(t, str))
    assert "[ ] 切换子代理" in flat, "底栏必须提示 `[ ] 切换子代理` 键位"
