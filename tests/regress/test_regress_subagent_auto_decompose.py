# tests/regress/test_regress_subagent_auto_decompose.py
"""P5 回归守卫: 子代理自动任务分解 (auto task decomposition)

根因: task()/orchestrate() 目前全是手动分解, 模型需自写 {id,description,prompt,agent,depends_on}。
复杂任务容易被全部派给一个子代理, 导致串行死磕、进度慢。

修复: task() 新增 auto_decompose 参数。True 时用 LLM 将任务拆成多个独立子任务,
并发派给 orchestrate_subagents, 聚合结果后返回 task() 兼容格式。

验收:
  - task() 暴露 auto_decompose 参数
  - _is_complex_task 能正确识别复杂/简单任务
  - _decompose_task_llm 无 LLM router 时返回 None (优雅降级, 不抛异常)
  - task 工具 schema 暴露 auto_decompose 属性
"""
import inspect

import pytest

from core.multi_agent_v2.agents.subagent import spawn
from core.multi_agent_v2.agents.subagent.tool_handler import get_task_tool_def


class TestAutoDecompose:
    def test_task_exposes_auto_decompose(self):
        """task() 签名含 auto_decompose 参数"""
        sig = inspect.signature(spawn.task)
        assert "auto_decompose" in sig.parameters, "task() 应暴露 auto_decompose 参数"
        assert sig.parameters["auto_decompose"].default is False, \
            "auto_decompose 默认应为 False (保持现有单子代理行为)"

    def test_is_complex_task_identifies_complex(self):
        """_is_complex_task: 复杂任务应返回 True"""
        # 多关键词信号
        assert spawn._is_complex_task("分析多个模块并批量生成测试") is True
        assert spawn._is_complex_task("将全部文件并行读取并梳理依赖") is True
        # 长度 + 多文件信号
        assert spawn._is_complex_task("调研多个文件中的所有依赖关系" * 20) is True
        # 简单任务
        assert spawn._is_complex_task("读取一个文件") is False
        assert spawn._is_complex_task("") is False
        assert spawn._is_complex_task("hello") is False

    @pytest.mark.asyncio
    async def test_decompose_llm_returns_none_without_router(self):
        """_decompose_task_llm: 无 LLM router 时返回 None, 不抛异常"""
        result = await spawn._decompose_task_llm("复杂任务描述", profile="general")
        # 无 router 或 router 不可用 → None (优雅降级)
        assert result is None, "无 router 时应返回 None"

    def test_tool_schema_has_auto_decompose(self):
        """task 工具 schema 应暴露 auto_decompose 属性"""
        defn = get_task_tool_def()
        props = defn.parameters.get("properties", {})
        assert "auto_decompose" in props, "task 工具 schema 应含 auto_decompose 属性"
        assert props["auto_decompose"]["type"] == "boolean", \
            "auto_decompose 应为 boolean 类型"
