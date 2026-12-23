"""回归守卫：loop_manager.run_iteration 全 done 再驱动轮次不炸
（b4cfc2e0 在返回 dict 加 `waiting_source: result.get("waiting_source")`，
而 `result` 只在任务循环体内绑定 — 外层循环「继续」通道重驱时若任务
已全部 done（循环体一次都不执行）→ UnboundLocalError，整个再驱动轮次炸掉）。

两个用例：
1. 全 done 再驱动：第二轮 0 次 run_react_fn 调用，仍正常返回 dict 且
   waiting_source=None（修复前 UnboundLocalError）；
2. 有任务真跑了且带 waiting_source：透传不丢（钉住 b4cfc2e0 的原语义）。
"""

from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

from core.multi_agent_v2.agents.loop_manager import LoopManager


def _make_manager() -> LoopManager:
    m = LoopManager(user_id="u_test", session_id="s_test")
    m.start_loop(["任务 A"], ["条件 1"], max_iterations=5)
    return m


def test_all_done_reiteration_no_unboundlocalerror():
    """全任务 done 后的再驱动轮次必须正常返回 (修复前 UnboundLocalError)。"""
    m = _make_manager()
    fn = MagicMock(return_value={"success": True})
    out1 = asyncio.run(m.run_iteration(fn))
    assert out1["all_done"] is False  # 条件 1 还没满足
    # 把条件手动满足, 第二轮 run_iteration 时任务已 done → 循环体 0 执行
    for c in m.conditions:
        c["satisfied"] = True
    out2 = asyncio.run(m.run_iteration(fn))
    assert fn.call_count == 1  # 第二轮没再调任务
    assert out2["all_done"] is True
    assert out2["waiting"] is False
    assert out2["waiting_source"] is None  # ← 修复前炸在这里


def test_waiting_source_passthrough_when_task_ran():
    """有任务真执行且返回 waiting_source 时原样透传 (钉住 b4cfc2e0 语义)。"""
    m = _make_manager()
    fn = MagicMock(return_value={"success": False, "waiting_source": "user_clarification"})
    out = asyncio.run(m.run_iteration(fn))
    assert out["waiting_source"] == "user_clarification"
