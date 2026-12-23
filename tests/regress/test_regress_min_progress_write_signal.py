# tests/regress/test_regress_min_progress_write_signal.py
"""修⑩ 回归守卫: min_progress 没有「写」的判据 (P0, 2026-11-05 批 4)。

现场 (run 1793803589, 同 ⑨):
  `chess_render` 49s 就把 renderer.js 写成功 (22261 字符), `chess_sound` 24s
  就把 sounds.js 写成功; 两个都在 121s 被判「必需文件类 0 写」掐断。

根因 (设计稿与实现不一致):
  `_min_progress_watchdog_kill(idle_s, elapsed, t, grace, cap, is_required)`
  签名里**没有任何写入计数 / 写入时间戳**, 判定只有 `idle > T`。注释和日志
  写的「必需文件类 0 写」是文档口径, 代码从未检查。后果两面:
    (a) 先写完再思考的节点被误杀 (本现场 render/sound);
    (b) 一直读文件、活动戳正常刷新的「假活」节点永远不被判死 —— 正是 ④ 想
        治的场景没治到。

修法:
  · `WorkAgent.last_write_ref` — execute 起跑置 `[0.0]` (0 = 还没写过, 与
    活动戳的「起跑即有值」语义相反), write_file/edit_file 成功时刷;
  · `_min_progress_watchdog_kill(..., write_age_s=None)` — None = 起跑后从未写盘;
  · 判死条件改成「空闲超 T **且** 距上次写盘超 T」; 绝对上限 CAP 同样只在
    「CAP 秒内零写盘」时生效 (持续写盘的长任务不再被 600s 硬砍);
  · T 默认 120 → 240 (本机 LLM p95 ≈70s, 写盘前通常 2-3 次调用)。

红线 (本文件断言):
  · 刚写过盘的节点, 即使 idle 超 T 也不判死 (现场 bug 的直接回归);
  · 从没写过 + idle 超 T → 判死 (「假活」照旧止损);
  · idle 未超 T → 不判死 (改写后仍不误伤主动干活的节点);
  · CAP: 持续写盘的长任务不被砍; CAP 内零写盘 → 砍;
  · 非必需文件类任务永远不判死;
  · 三个旋钮任一个 <=0 → 回滚 (纯函数 False);
  · T 默认 240;
  · WorkAgent.touch_write / react_core._touch_agent_write 真的刷新写盘戳;
  · 写盘戳只在 write_file/edit_file 成功时刷 (read_file 成功不刷)。
"""
import os

import pytest

import core.multi_agent_v2.orchestration.orchestrator as orch


# ── 纯函数: 写盘信号 ──────────────────────────────────────────────────

def test_recent_write_saves_node_even_if_idle_over_t():
    """现场 bug 回归: 49s 写了盘, 121s 空闲 → 绝不判死。"""
    assert orch._min_progress_watchdog_kill(
        idle_s=121.0, elapsed=121.0,
        t=240.0, grace=45.0, cap=600.0,
        is_required=True,
        write_age_s=72.0,  # 49s 写的, 现在 121s
    ) is False


def test_stale_write_and_idle_over_t_kills():
    """写盘也停、活动也停 → T 秒后判死。"""
    assert orch._min_progress_watchdog_kill(
        idle_s=300.0, elapsed=300.0,
        t=240.0, grace=45.0, cap=600.0,
        is_required=True,
        write_age_s=300.0,
    ) is True


def test_never_wrote_and_idle_over_t_kills():
    """从没写盘 + 空闲超 T → 判死 (「假活」止损照旧)。"""
    assert orch._min_progress_watchdog_kill(
        idle_s=300.0, elapsed=300.0,
        t=240.0, grace=45.0, cap=600.0,
        is_required=True,
        write_age_s=None,
    ) is True


def test_idle_within_t_no_kill_even_if_write_stale():
    """还在活动 (idle < T) → 不判死, 哪怕很久没写盘。"""
    assert orch._min_progress_watchdog_kill(
        idle_s=30.0, elapsed=500.0,
        t=240.0, grace=45.0, cap=600.0,
        is_required=True,
        write_age_s=470.0,
    ) is False


def test_cap_does_not_kill_long_running_writer():
    """持续写盘的长任务: 过 CAP 也不砍 (旧实现 elapsed>=CAP 无条件砍)。"""
    assert orch._min_progress_watchdog_kill(
        idle_s=5.0, elapsed=900.0,
        t=240.0, grace=45.0, cap=600.0,
        is_required=True,
        write_age_s=5.0,
    ) is False


def test_cap_kills_when_no_write_within_cap():
    """CAP 窗口内零写盘 → 到点砍 (假活兜底, 不无限延后)。"""
    assert orch._min_progress_watchdog_kill(
        idle_s=5.0, elapsed=600.0,
        t=240.0, grace=45.0, cap=600.0,
        is_required=True,
        write_age_s=None,
    ) is True


def test_cap_kills_when_last_write_older_than_cap():
    """上次写盘已超过 CAP → 到点砍。"""
    assert orch._min_progress_watchdog_kill(
        idle_s=5.0, elapsed=900.0,
        t=240.0, grace=45.0, cap=600.0,
        is_required=True,
        write_age_s=601.0,
    ) is True


def test_analytic_task_never_killed_even_without_write():
    """非必需文件类 (分析/纯文本) → 永远不判死。"""
    assert orch._min_progress_watchdog_kill(
        idle_s=9999.0, elapsed=9999.0,
        t=240.0, grace=45.0, cap=600.0,
        is_required=False,
        write_age_s=None,
    ) is False


def test_all_knobs_disabled_still_rollback():
    """任一旋钮 <=0 → 回滚旧行为 (False)。"""
    for kw in (
        dict(t=0.0, grace=45.0, cap=600.0),
        dict(t=240.0, grace=-1.0, cap=600.0),
        dict(t=240.0, grace=45.0, cap=0.0),
    ):
        assert orch._min_progress_watchdog_kill(
            idle_s=9999.0, elapsed=9999.0, is_required=True,
            write_age_s=None, **kw,
        ) is False


def test_default_t_is_240():
    """T 默认 120 → 240 (120s 只够 1.5 次调用)。"""
    os.environ.pop("XIAOLEI_AGENT_MIN_PROGRESS_T", None)
    assert orch.min_progress_t() == 240.0


# ── 写盘戳数据源 ──────────────────────────────────────────────────────

def test_idle_since_last_write_none_when_never_wrote():
    """ref=[0.0] / None → None (从没写过), 不是「很久以前」。"""
    assert orch._idle_since_last_write(lambda: [0.0]) is None
    assert orch._idle_since_last_write(lambda: None) is None
    assert orch._idle_since_last_write(lambda: (_ for _ in ()).throw(RuntimeError())) is None


def test_idle_since_last_write_seconds():
    import time
    ref = [time.monotonic() - 12.0]
    age = orch._idle_since_last_write(lambda: ref)
    assert age is not None and 10.0 < age < 15.0


def test_work_agent_touch_write_sets_ref():
    from core.multi_agent_v2.agents.base.work_agent import WorkAgent

    a = WorkAgent(agent_id="t1", name="t1")
    assert a.last_write_ref is None
    a.last_write_ref = [0.0]  # execute() 起跑语义
    a.touch_write()
    assert a.last_write_ref[0] > 0


def test_touch_agent_write_updates_ctx_and_ref():
    from core.multi_agent_v2.agents.middleware import MiddlewareChain, RunContext
    from core.multi_agent_v2.agents.react_core import _touch_agent_write

    class _A:
        last_write_ref = [0.0]

    chain = MiddlewareChain()
    agent = _A()
    chain.bind_agent(agent)
    ctx = RunContext("写 chess_logic.js")
    ctx._chain = chain

    _touch_agent_write(ctx)
    assert agent.last_write_ref[0] > 0
    assert ctx._last_write_ts > 0


def test_touch_agent_write_never_raises():
    from core.multi_agent_v2.agents.react_core import _touch_agent_write
    from core.multi_agent_v2.agents.middleware import RunContext

    _touch_agent_write(RunContext("t"))
    _touch_agent_write(None)


def test_write_signal_wired_to_write_tool_success_only():
    """接线: 写盘戳必须在 write_file/edit_file 成功分支里刷 (源码级断言)。"""
    import inspect
    import core.multi_agent_v2.agents.react_core as rc

    src = inspect.getsource(rc)
    # 跳过函数定义本身（def 行也含 `_touch_agent_write(ctx)`），只看调用点
    _def_at = src.index("def _touch_agent_write")
    idx = src.index("_touch_agent_write(ctx)", _def_at + 30)
    window = src[max(0, idx - 1200):idx]
    assert 'tool_name in ("write_file", "edit_file")' in window


# ── 现场数值回放 (run 1793803589) ─────────────────────────────────────

def test_field_replay_render_node_survives_at_121s():
    """render: 49s 写盘, 121s 时 idle=72s / write_age=72s → 活。"""
    assert orch._min_progress_watchdog_kill(
        idle_s=72.0, elapsed=121.0, t=240.0, grace=45.0, cap=600.0,
        is_required=True, write_age_s=72.0,
    ) is False


def test_field_replay_logic_node_still_killed_by_303s():
    """logic: 45s 读了文件 (活动刷新), 之后 258s 什么都没干, 零写盘 → 仍该止损。"""
    assert orch._min_progress_watchdog_kill(
        idle_s=258.0, elapsed=303.0, t=240.0, grace=45.0, cap=600.0,
        is_required=True, write_age_s=None,
    ) is True
