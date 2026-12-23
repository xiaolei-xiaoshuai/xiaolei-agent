# tests/regress/test_regress_v1_task_enum_readwrite.py
"""V1-F5 回归守卫 — task 工具 subagent_type enum 补 read_write + 单源化

诊断复核: 引擎侧 AgentProfile.READ_WRITE 存在 (types.py:22),
spawn.py:719 按 __members__ 通用解析 — 引擎支持 read_write;
但 task 工具定义 (registry L2414 / tool_handler get_task_tool_def) 的
enum 手工写死 4 值, 不含 read_write → LLM 按 task.txt 文档想用
"唯一能派子代理的 profile" 却被 enum 拦下, 静默 fallback 到 general。
修复: enum 从 AgentProfile 派生 (SUBAGENT_TYPE_ENUM 单源), 两处定义共用;
orchestrator 是顶层角色, 不作为可派子代理类型排除在外。
"""
import asyncio
from pathlib import Path

import pytest


def _enum_of(params):
    return params["properties"]["subagent_type"]["enum"]


class TestEnumSingleSource:
    def test_enum_contains_documented_profiles(self):
        from core.multi_agent_v2.agents.subagent.types import SUBAGENT_TYPE_ENUM
        for name in ("explore", "build", "general", "analyze", "read_write"):
            assert name in SUBAGENT_TYPE_ENUM, f"enum 缺 {name}"
        assert "orchestrator" not in SUBAGENT_TYPE_ENUM, \
            "orchestrator 是顶层角色, 不可作为子代理类型"

    def test_main_side_uses_single_source(self):
        from core.multi_agent_v2.agents.subagent.types import SUBAGENT_TYPE_ENUM
        from core.multi_agent_v2.tools.tool_registry import _SANDBOX_TOOL_DEFS
        task_defs = [t for t in _SANDBOX_TOOL_DEFS if t.name == "task"]
        assert task_defs, "task 工具定义缺失"
        assert _enum_of(task_defs[0].parameters) == SUBAGENT_TYPE_ENUM, \
            "主代理侧 enum 必须来自 SUBAGENT_TYPE_ENUM 单源 (手工列表已漂移)"

    def test_sub_side_uses_single_source(self):
        from core.multi_agent_v2.agents.subagent.types import SUBAGENT_TYPE_ENUM
        from core.multi_agent_v2.agents.subagent.tool_handler import get_task_tool_def
        assert _enum_of(get_task_tool_def().parameters) == SUBAGENT_TYPE_ENUM, \
            "子代理侧 enum 必须来自 SUBAGENT_TYPE_ENUM 单源"

    def test_task_txt_documents_all_enum_values(self):
        """enum 与 task.txt 文档双向对账 — 文档写了 5 个 profile 时 enum 必须覆盖"""
        from core.multi_agent_v2.agents.subagent.types import SUBAGENT_TYPE_ENUM
        task_txt = (Path(__file__).resolve().parents[2]
                    / "prompts" / "tools" / "task.txt").read_text(encoding="utf-8")
        for name in SUBAGENT_TYPE_ENUM:
            assert name in task_txt, f"enum 有 {name} 但 task.txt 未文档化"


class TestReadWritePassThrough:
    def test_handle_task_passes_read_write_to_spawn(self, monkeypatch):
        """subagent_type='read_write' 必须原样透传 spawn, 不得静默 fallback general"""
        import core.multi_agent_v2.agents.subagent.spawn as spawn_mod
        captured = {}

        async def fake_task(**kwargs):
            captured.update(kwargs)
            return {"success": True, "answer": "ok"}

        monkeypatch.setattr(spawn_mod, "task", fake_task)
        from core.multi_agent_v2.agents.subagent.tool_handler import _handle_task
        out = asyncio.run(_handle_task({
            "description": "分析项目",
            "prompt": "分析项目架构",
            "subagent_type": "read_write",
        }))
        assert out.get("success") is True
        assert captured.get("agent") == "read_write", \
            f"read_write 必须透传 spawn (实际 {captured.get('agent')})"

    def test_unknown_type_falls_back_general(self, monkeypatch):
        """未声明的类型仍走引擎既有兜底 (spawn 侧 __members__ 判定), 行为不变"""
        import core.multi_agent_v2.agents.subagent.spawn as spawn_mod
        captured = {}

        async def fake_task(**kwargs):
            captured.update(kwargs)
            return {"success": True, "answer": "ok"}

        monkeypatch.setattr(spawn_mod, "task", fake_task)
        from core.multi_agent_v2.agents.subagent.tool_handler import _handle_task
        asyncio.run(_handle_task({
            "description": "x",
            "prompt": "x",
            "subagent_type": "不存在的类型",
        }))
        assert captured.get("agent") == "不存在的类型", \
            "handler 不做白名单校验, 类型判定在 spawn 引擎侧 (既有行为)"
