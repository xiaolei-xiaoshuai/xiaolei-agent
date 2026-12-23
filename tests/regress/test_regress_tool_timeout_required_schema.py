"""回归守卫: 重活工具的 schema 必须把 timeout 列为必填 (2026-11-21)。

## 现场

日志里单 agent 调 execute_shell / task 时漏填 timeout，被运行时 _model_timeout 硬拒：
  "缺少 timeout 参数，execute_shell 必须由模型显式指定超时时间 (秒)"
根因是 schema 把 timeout 列成可选，prompts/tools/execute_shell.txt 甚至写
"optional / Default 120s"，与运行时硬契约直接矛盾，模型照着就不填。

## 修法（两层都修，运行时不动）

- schema: execute_shell / execute_python / web_search / task / orchestrate 的
  required 含 "timeout"（web_search/orchestrate 还补了 timeout 属性）。
- prompts/tools/*.txt: timeout 措辞从 optional 改为 REQUIRED。
- 运行时 _model_timeout 对重活工具仍硬拒缺 timeout —— 防回归守卫。
"""
from __future__ import annotations

import inspect

import core.multi_agent_v2.agents.tool_executor as te


def _required(name: str) -> set:
    from core.multi_agent_v2.tools.tool_registry import _SANDBOX_TOOL_DEFS

    matches = [t for t in _SANDBOX_TOOL_DEFS if t.name == name]
    assert matches, f"_SANDBOX_TOOL_DEFS 找不到 {name}"
    return set(matches[0].parameters.get("required", []))


class TestHeavyToolsRequireTimeout:
    def test_shell_schema_requires_timeout(self):
        assert "timeout" in _required("execute_shell")

    def test_python_schema_requires_timeout(self):
        assert "timeout" in _required("execute_python")

    def test_web_search_schema_requires_timeout(self):
        assert "timeout" in _required("web_search")

    def test_task_schema_requires_timeout(self):
        from core.multi_agent_v2.agents.subagent.tool_handler import get_task_tool_def

        req = set(get_task_tool_def().parameters.get("required", []))
        assert "timeout" in req

    def test_orchestrate_schema_requires_timeout(self):
        from core.multi_agent_v2.agents.subagent.tool_handler import get_orchestrate_tool_def

        req = set(get_orchestrate_tool_def().parameters.get("required", []))
        assert "timeout" in req

    def test_timeout_is_a_declared_property_for_all(self):
        """required 里的 timeout 必须同时在 properties 里声明（schema 合法性）。"""
        from core.multi_agent_v2.agents.subagent.tool_handler import (
            get_orchestrate_tool_def, get_task_tool_def,
        )
        from core.multi_agent_v2.tools.tool_registry import _SANDBOX_TOOL_DEFS

        defs = {t.name: t for t in _SANDBOX_TOOL_DEFS}
        defs["task"] = get_task_tool_def()
        defs["orchestrate"] = get_orchestrate_tool_def()
        for name in ("execute_shell", "execute_python", "web_search", "task", "orchestrate"):
            assert "timeout" in defs[name].parameters.get("properties", {}), \
                f"{name} 的 required 含 timeout 但 properties 没声明"


class TestPromptDescriptionsAligned:
    def _read(self, rel: str) -> str:
        import os
        import core.multi_agent_v2.agents.react_core as rc
        root = os.path.abspath(os.path.join(os.path.dirname(rc.__file__), "..", "..", ".."))
        return open(os.path.join(root, rel), encoding="utf-8").read()

    def test_execute_shell_txt_no_longer_says_optional(self):
        txt = self._read("prompts/tools/execute_shell.txt")
        timeout_lines = [ln for ln in txt.splitlines() if "timeout" in ln.lower()]
        assert not any("optional" in ln.lower() for ln in timeout_lines), \
            f"execute_shell.txt 的 timeout 行还说 optional: {timeout_lines}"
        assert not any("Default 120s" in ln for ln in timeout_lines), \
            f"execute_shell.txt 的 timeout 行还写着 Default 120s: {timeout_lines}"
        assert "REQUIRED" in txt

    def test_execute_python_and_task_mention_timeout_required(self):
        assert "REQUIRED" in self._read("prompts/tools/execute_python.txt")
        assert "REQUIRED" in self._read("prompts/tools/task.txt")


class TestRuntimeStillEnforced:
    def test_heavy_tool_missing_timeout_still_raises(self):
        """运行时对重活工具仍硬拒缺 timeout —— schema 改动不能把运行时兜底也改松。"""
        import pytest

        with pytest.raises(ValueError, match="缺少 timeout"):
            te._model_timeout({}, "execute_shell")

    def test_model_timeout_logic_unchanged(self):
        """_model_timeout 仍是唯一的运行时硬门禁（源码守卫）。"""
        src = inspect.getsource(te._model_timeout)
        assert "缺少 timeout 参数" in src
