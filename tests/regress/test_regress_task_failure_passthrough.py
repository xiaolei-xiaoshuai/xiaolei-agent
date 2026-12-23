"""任务失败透传 + 中断收尾诚实性 回归守卫 (2026-10-08)

根因一句话: 子代理失败被 `is_ok()` 伪装成成功(只认 ok 键不认 success 键), 导致主代理
拿到"假成功"后无断点信息、从头重做; 被强制中断后的收尾总结又被硬编码成"完整详细",
把半截数据包装成完整分析。本守卫锁死 4 处修复, 永不删除。

修复位置:
- 改动 1 (Bug A): core/multi_agent_v2/tools/tool_result.py:135-155 is_ok() 认 success 键
- 改动 2 (Bug B): core/multi_agent_v2/agents/subagent/spawn.py:763-772, 1321-1360
    超时 partial 读真实 checkpoint + task() 空 output 落 error + XML 末尾"别重做"指令
- 改动 3 (Bug C): core/multi_agent_v2/agents/react_core.py:3128-3160
    中断类 exit_reason 时兜底总结 system prompt 改为"不完整/别伪装"
- 改动 4 (Bug D): prompts/agents/analyze.txt + core/multi_agent_v2/agents/react_core.py:1068-1084
    project_analysis 任务时主代理 system prompt 注入探索纪律
"""
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


# ──────────────────────────────────────────────────────────────────────
# 改动 1: is_ok() 认 success 键
# ──────────────────────────────────────────────────────────────────────
class TestIsOkSuccessKey:
    def test_is_ok_success_false(self):
        from core.multi_agent_v2.tools.tool_result import is_ok
        # 子代理 handler 返回 {"success": False, ...} → 必须判为失败
        assert is_ok({"success": False, "output": "..."}) is False

    def test_is_ok_success_true(self):
        from core.multi_agent_v2.tools.tool_result import is_ok
        assert is_ok({"success": True, "output": "..."}) is True

    def test_is_ok_old_format_ok_true_no_regression(self):
        from core.multi_agent_v2.tools.tool_result import is_ok
        # 旧格式 ok 键优先, 不回归
        assert is_ok({"ok": True, "data": "x"}) is True

    def test_is_ok_old_format_ok_false(self):
        from core.multi_agent_v2.tools.tool_result import is_ok
        assert is_ok({"ok": False, "error": "boom"}) is False

    def test_is_ok_non_dict(self):
        from core.multi_agent_v2.tools.tool_result import is_ok
        assert is_ok("plain string") is True


# ──────────────────────────────────────────────────────────────────────
# 改动 2: 失败路径透传断点 + 别重做指令
# ──────────────────────────────────────────────────────────────────────
class TestSpawnFailurePassthrough:
    def test_task_xml_includes_no_redo_instruction(self):
        """task() 返回 XML 末尾含 session_id + read_agent_history + 别重做 指令"""
        import inspect
        import core.multi_agent_v2.agents.subagent.spawn as spawn_mod
        src = inspect.getsource(spawn_mod)
        # 指令行必须出现在 task() 的 XML 组装里
        assert "read_agent_history" in src, (
            "task() 失败路径必须告知主代理用 read_agent_history 接续, 别从头重做"
        )
        assert "不要用同样的探查从头重做" in src or "不要用同样的探查从头" in src, (
            "task() 失败路径必须含'别重做'指令"
        )

    def test_task_output_falls_back_to_error_when_empty(self):
        """output 空字符串时落 error 文案 (or 而非 get 默认值)"""
        import inspect
        import core.multi_agent_v2.agents.subagent.spawn as spawn_mod
        src = inspect.getsource(spawn_mod)
        # 必须用 `or` 链而非 `result.get("output", result.get("error"))` 双 get
        # 匹配 `result.get("output") or result.get("error"` 的 or 写法
        assert re.search(
            r'result\.get\("output"\)\s*or\s*result\.get\("error"', src
        ), (
            "task() 必须用 or 让空 output 落到 error 文案 (双 get 不会触发兜底)"
        )

    def test_partial_rounds_done_reads_checkpoint(self):
        """超时/异常 partial.rounds_done 先读 session.metadata checkpoint"""
        import inspect
        import core.multi_agent_v2.agents.subagent.spawn as spawn_mod
        src = inspect.getsource(spawn_mod)
        assert 'session.metadata.get("rounds_done"' in src or \
               'session.metadata.get("rounds_done", 0)' in src, (
            "超时/异常 partial 必须读真实 checkpoint session.metadata['rounds_done'], 不能恒 0"
        )


# ──────────────────────────────────────────────────────────────────────
# 改动 3: 中断收尾诚实性
# ──────────────────────────────────────────────────────────────────────
class TestInterruptedSummaryHonesty:
    def test_interrupted_exit_reason_gets_incomplete_prompt(self):
        """middleware_kill_* / idle / timeout 类 exit_reason → 兜底总结 prompt 含'不完整/别伪装'"""
        import core.multi_agent_v2.agents.react_core as rc
        src = Path(rc.__file__).read_text(encoding="utf-8")
        # 必须存在中断判断分支
        assert "被中途终止" in src or "任务被中途终止" in src, (
            "兜底总结必须区分'被中断'类 exit_reason, 用'不完整/别伪装'文案"
        )
        assert "不要伪装" in src or "不要伪装成已完成" in src, (
            "中断类总结 prompt 必须显式要求'不要伪装成已完成的完整分析'"
        )

    def test_interrupt_exit_reasons_covered(self):
        """关键中断 exit_reason 字符串在判断集中"""
        import core.multi_agent_v2.agents.react_core as rc
        src = Path(rc.__file__).read_text(encoding="utf-8")
        for reason in ("middleware_kill", "idle_round_limit", "llm_timeout",
                        "subagent_idle_timeout", "data_reference_missing"):
            assert reason in src, f"中断判断集合缺少 exit_reason: {reason}"


# ──────────────────────────────────────────────────────────────────────
# 改动 4: 主代理探索纪律注入
# ──────────────────────────────────────────────────────────────────────
class TestExploreDisciplineInjection:
    def test_project_analysis_injects_explore_discipline(self):
        """project_analysis=True 时主代理 system prompt 含探索纪律模块"""
        import core.multi_agent_v2.agents.react_core as rc
        src = Path(rc.__file__).read_text(encoding="utf-8")
        # modules 选择处: project_analysis flag 为真时 append 探索纪律模块
        assert 'modules.append("explore_discipline")' in src, (
            "project_analysis 任务必须把探索纪律模块加入主代理 system modules"
        )

    def test_explore_discipline_module_exists(self):
        """prompts/system/explore_discipline.txt 存在且含'别在同一目录反复 find/ls'类纪律"""
        p = ROOT / "prompts" / "system" / "explore_discipline.txt"
        assert p.exists(), "缺少 prompts/system/explore_discipline.txt 探索纪律模块"
        text = p.read_text(encoding="utf-8")
        assert "find/ls" in text or "反复执行" in text, (
            "explore_discipline.txt 必须含'别在同一目录反复 find/ls'纪律"
        )
        # 不得残留模板占位符 (对齐 hygiene 守卫)
        assert "{{" not in text, "explore_discipline.txt 残留未解析 {{...}} 标记"
