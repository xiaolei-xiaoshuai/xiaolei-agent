"""回归守卫: ActionResult 必须带 exit_reason 字段, 且 WorkAgent 把 ReAct 的
exit_reason 透传进 ActionResult (打通 $dag 下游诊断链)。

根因 (2026-10-18 第2次实跑坐实):
  react_core.run_react 返回 dict 已含 exit_reason (loop_check_force_stop /
  data_reference_missing 等), 但 ActionResult (models.py) 无此字段,
  WorkAgent._execute_fast 构造 ActionResult 时没读它 → js_workflow._handle_ipc
  的 `result.exit_reason if hasattr(...)` 永远落 "" → $dag 下游只能靠 success
  bool, 无法区分"循环检测误杀"vs"真失败"。

修法:
  1. ActionResult 加 exit_reason: str = "" 字段
  2. work_agent._execute_fast 构造 ActionResult 时透传
     exit_reason=result.get("exit_reason", "")
     (低意图短路路径 exit_reason 留空, 默认值)

守卫: 直接构造 ActionResult + mock run_unified 返回带 exit_reason 的 dict,
断言 ActionResult.exit_reason 被正确赋值 (非红: 旧代码无该字段)。
"""
import sys
from pathlib import Path
import os

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
os.chdir(ROOT)


class TestActionResultField:
    def test_exit_reason_field_exists_default_empty(self):
        """ActionResult 必须有 exit_reason 字段, 默认 ""。"""
        from core.multi_agent_v2.agents.base.models import ActionResult
        ar = ActionResult(success=True)
        assert hasattr(ar, "exit_reason"), "ActionResult 缺 exit_reason 字段 (P0#2 根因)"
        assert ar.exit_reason == "", "exit_reason 默认应为空串, 非 None"

    def test_exit_reason_accepts_value(self):
        """ActionResult 可显式传 exit_reason。"""
        from core.multi_agent_v2.agents.base.models import ActionResult
        ar = ActionResult(success=False, exit_reason="loop_check_force_stop")
        assert ar.exit_reason == "loop_check_force_stop"


class TestWorkAgentPassthrough:
    def test_work_agent_passthrough_exit_reason(self, monkeypatch):
        """mock run_unified 返回带 exit_reason 的 dict, WorkAgent.execute 透传。

        模拟 LLM 可用时循环检测强停: run_react 返回
        {success: False, answer: '', exit_reason: 'loop_check_force_stop'},
        WorkAgent 必须把它带进 ActionResult, 让 $dag 下游能看到精确原因。
        """
        import core.multi_agent_v2.agents.unified_agent as ua

        captured = {}

        async def _fake_run_unified(*args, **kwargs):
            # 透传 kwargs 供断言
            captured.update(kwargs)
            return {
                "success": False,
                "answer": "",
                "iterations": 8,
                "error": "",
                "exit_reason": "loop_check_force_stop",
                "phase": "verifying",
                "diagnostic": "same-file-read-5-no-write",
            }

        monkeypatch.setattr(ua, "run_unified", _fake_run_unified)

        # work_agent._execute_fast 内部 from ... import run_unified,
        # 故 patch unified_agent 模块属性 (import 时取到当前模块对象)。
        from core.multi_agent_v2.agents.base.work_agent import WorkAgent
        from core.multi_agent_v2.agents.base.models import Task

        agent = WorkAgent(agent_id="test_ar", name="test_ar")
        task = Task(task_id="t1", type="code", description="写个文件")
        # max_rounds 走 task.context (见 work_agent._execute_fast: task.context.get("max_rounds"))
        task.context = {"max_rounds": 10}

        import asyncio
        ar = asyncio.run(agent.execute(task))
        assert ar.success is False
        assert ar.exit_reason == "loop_check_force_stop", (
            f"WorkAgent 没把 exit_reason 透传进 ActionResult "
            f"(got {ar.exit_reason!r}), $dag 下游诊断链断"
        )

    def test_work_agent_low_intent_default_empty_exit_reason(self, monkeypatch):
        """低意图短路路径 (不调 run_unified): exit_reason 应默认 "" (不崩)。"""
        from core.multi_agent_v2.agents.base.work_agent import WorkAgent
        from core.multi_agent_v2.agents.base.models import Task
        import asyncio

        agent = WorkAgent(agent_id="test_low", name="test_low")
        task = Task(task_id="t2", type="chat", description="你好")
        task.context = {"max_rounds": 10}
        ar = asyncio.run(agent.execute(task))
        # 低意图 ACK: success=True, exit_reason 默认空 (旧路径没传, 新字段默认 "")
        assert ar.success is True
        assert ar.exit_reason == "", "低意图路径 exit_reason 应为默认空串"


if __name__ == "__main__":
    import pytest
    sys.exit(pytest.main([__file__, "-v"]))
