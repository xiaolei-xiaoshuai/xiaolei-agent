"""回归: A/B 实验开关真的能关掉子代理工具与跨会话记忆 (2026-10-23)。

背景:
  复盘 dive-into-llms 只分析 3/11 章时，需要做 B 组对照：
  「关子代理 / 关跨会话记忆」后框架还能不能独立完成分析。
  之前只有提示词层面的建议，没有可复现的开关 —— 模型仍能看到 task /
  orchestrate / search_history，A/B 不成立。

开关:
  - `XIAOLEI_DISABLE_SUBAGENTS=1`  → 工具表裁掉 task/orchestrate/
    wait_agent/list_agents/interrupt_agent/read_agent_history/followup_task
  - `XIAOLEI_DISABLE_CROSS_SESSION=1` → `_prior_conversation_block` 直接返回空，
    并裁掉 `search_history`

守卫点:
  1) 工具裁剪是纯函数、按 env 生效；
  2) 裁掉后 `ALWAYS_KEEP_TOOLS` 的补位不会把子代理工具塞回来；
  3) `get_tools_for_task` 真的调了这个裁剪函数（不是死代码）。
"""
from pathlib import Path
from types import SimpleNamespace

from cli.handlers.chat_handler import _prior_conversation_block
from core.multi_agent_v2.tools.tool_registry import _apply_ablation_filters

ROOT = Path(__file__).resolve().parents[2]


def _tools(*names):
    return [SimpleNamespace(name=n) for n in names]


class TestSubagentToolAblation:
    def test_disabled_removes_all_subagent_entrypoints(self, monkeypatch):
        monkeypatch.setenv("XIAOLEI_DISABLE_SUBAGENTS", "1")
        kept = _apply_ablation_filters(_tools(
            "read_file", "write_file", "task", "orchestrate", "wait_agent",
            "list_agents", "interrupt_agent", "read_agent_history",
            "followup_task", "search_history",
        ))
        names = {t.name for t in kept}
        assert names == {"read_file", "write_file", "search_history"}

    def test_enabled_keeps_subagent_tools(self, monkeypatch):
        monkeypatch.delenv("XIAOLEI_DISABLE_SUBAGENTS", raising=False)
        names = {t.name for t in _apply_ablation_filters(_tools(
            "task", "orchestrate", "read_file"))}
        assert names == {"task", "orchestrate", "read_file"}

    def test_false_value_does_not_disable(self, monkeypatch):
        monkeypatch.setenv("XIAOLEI_DISABLE_SUBAGENTS", "0")
        names = {t.name for t in _apply_ablation_filters(_tools("task"))}
        assert names == {"task"}

    def test_get_tools_for_task_actually_applies_filter(self):
        src = (ROOT / "core/multi_agent_v2/tools/tool_registry.py").read_text(
            encoding="utf-8")
        assert "_apply_ablation_filters(all_tools)" in src, (
            "裁剪函数定义了但没接进 get_tools_for_task")


class TestCrossSessionAblation:
    def test_prior_block_empty_when_disabled(self, monkeypatch):
        monkeypatch.setenv("XIAOLEI_DISABLE_CROSS_SESSION", "1")
        cli = SimpleNamespace(chat_history=[
            {"role": "user", "content": "上次分析 deerflow"},
            {"role": "assistant", "content": "已完成"},
        ])
        assert _prior_conversation_block(cli, "分析新项目") == ""

    def test_prior_block_still_present_by_default(self, monkeypatch):
        monkeypatch.delenv("XIAOLEI_DISABLE_CROSS_SESSION", raising=False)
        cli = SimpleNamespace(chat_history=[
            {"role": "user", "content": "上次分析 deerflow"},
            {"role": "assistant", "content": "已完成"},
        ])
        block = _prior_conversation_block(cli, "继续上次的工作")
        assert "<之前的对话>" in block

    def test_disabled_also_hides_search_history_tool(self, monkeypatch):
        monkeypatch.setenv("XIAOLEI_DISABLE_CROSS_SESSION", "1")
        names = {t.name for t in _apply_ablation_filters(_tools(
            "search_history", "read_file"))}
        assert names == {"read_file"}
