# tests/regress/test_regress_p0_conv_summary_structured_fields.py
"""P0 — 会话摘要 "原文复读机" 修复 回归守卫

问题 (V2 诊断报告 P0): coordinator.finalize 过去只把 final_answer 截 500 字
当摘要写进 session, 不含任何结构化提取 → 长期记忆 key_points 恒空, 跨会话
续做拿不到"上轮到底改了什么文件 / 跑了什么命令"。

修复: 新增 core/memory/conversation_summary.py
  - 数据源 conversation_ledger (role=tool 行带 tool/args 元数据)
  - 确定性锚点: 用户诉求 / 已完成动作 / 涉及文件 / 报错 / 最后 8 轮
  - LLM 精炼叙述 + 确定性 floor (LLM 不可用/超时/异常 → 纯确定性, 永不阻塞)
  - coordinator.finalize 接线, 任何异常降级回 final_answer[:500]

守卫目标 (纯函数断言, hermetic 不碰 ~/.xiaolei / 外网 / 真 LLM):
  1) 成功 tool 条目 tool_args 路径 → "涉及文件"
  2) 失败 tool 条目 → "阻塞/报错"
  3) user 条目 → "用户诉求"
  4) 成功 tool → "已完成动作"
  5) 最后 8 轮 截断 (超 8 条只留最近 8)
  6) interrupted / pending_tool_calls → "任务在途" 标记
  7) final_answer 尾部保留 (信息不丢)
  8) 无 LLM 环境下 async builder 仍产出结构化摘要 (确定性兜底)
"""

import asyncio

from core.memory import conversation_summary as cs


def _entries():
    """一组贴近真实形态的账本条目 (tool 内容是结果摘要, 不是 ❌ 前缀)。"""
    return [
        {"ts": "1", "session_id": "s1", "role": "user",
         "content": "分析 /Users/x/deepseek-harness 并在桌面生成报告",
         "task": "分析项目"},
        {"ts": "2", "session_id": "s1", "role": "assistant",
         "content": "我先读取关键文件", "task": ""},
        {"ts": "3", "session_id": "s1", "role": "tool",
         "content": "total 12\ndrwxr  x  deepseek-harness", "task": "",
         "tool": "execute_shell", "tool_success": True,
         "tool_args": "command=ls /Users/x/deepseek-harness"},
        {"ts": "4", "session_id": "s1", "role": "tool",
         "content": "错误: 文件不存在", "task": "",
         "tool": "read_file", "tool_success": False,
         "tool_args": "path=/Users/x/deepseek-harness/missing.py"},
    ]


class TestStructuredExtraction:
    def test_tool_args_paths_to_files(self):
        a = cs._summarize_entries(_entries(), "分析项目", "已生成报告")
        assert "/Users/x/deepseek-harness" in a["relevant_files"], \
            "成功 tool 的 tool_args 路径应进 涉及文件"
        assert "/Users/x/deepseek-harness/missing.py" in a["relevant_files"], \
            "失败 tool 的 tool_args 路径也应进 涉及文件"

    def test_failed_tool_to_blockers(self):
        a = cs._summarize_entries(_entries(), "分析项目", "")
        assert any("read_file" in b and "不存在" in b for b in a["blockers"]), \
            "失败工具必须进 阻塞/报错"

    def test_user_asks(self):
        a = cs._summarize_entries(_entries(), "分析项目", "")
        assert any("分析 /Users/x/deepseek-harness" in u for u in a["user_asks"]), \
            "user 原话必须进 用户诉求"

    def test_successful_tool_to_completed(self):
        a = cs._summarize_entries(_entries(), "分析项目", "")
        assert any("execute_shell" in c for c in a["completed"]), \
            "成功工具动作应进 已完成动作"

    def test_last_turns_capped_at_8(self):
        many = [{"ts": str(i), "session_id": "s", "role": "user",
                 "content": f"q{i}", "task": ""} for i in range(20)]
        a = cs._summarize_entries(many, "", "")
        assert len(a["last_dropped_turns"]) == 8, "只保留最近 8 轮"
        assert "q19" in a["last_dropped_turns"][-1], "应保留最新一条"
        assert "q12" in a["last_dropped_turns"][0], "第 9 旧应被裁掉"


class TestInFlight:
    def test_interrupted_flags(self):
        a = cs._summarize_entries([], "分析项目", "", exit_reason="interrupted")
        assert a["in_flight"] is True

    def test_pending_tool_calls_flags(self):
        a = cs._summarize_entries([], "分析项目", "", pending_tool_calls=2)
        assert a["in_flight"] is True

    def test_normal_completion_not_inflight(self):
        a = cs._summarize_entries([], "分析项目", "")
        assert a["in_flight"] is False


class TestRender:
    def test_final_answer_tail_kept(self):
        a = cs._summarize_entries([], "任务", "这是最终回答的正文")
        out = cs.render_summary(a, "任务", "这是最终回答的正文")
        assert "这是最终回答的正文" in out, "final_answer 尾部不能丢"

    def test_inflight_banner(self):
        a = cs._summarize_entries([], "生成报告.html", "", interrupted=True)
        out = cs.render_summary(a, "生成报告.html", "")
        assert "在途" in out and "生成报告.html" in out

    def test_all_sections_present(self):
        a = cs._summarize_entries(_entries(), "分析项目", "已生成报告")
        out = cs.render_summary(a, "分析项目", "已生成报告")
        for sec in ("用户诉求", "已完成动作", "涉及文件", "阻塞 / 报错", "最终回答"):
            assert sec in out, f"缺结构节 {sec}"


class TestNoLLMStillStructured:
    def test_build_async_no_llm(self, monkeypatch, tmp_path):
        """LLM 强制关闭 + 账本指向空 tmp_path → 纯确定性路径, 仍产出结构化摘要"""
        import core.engine.llm_backend as lb
        import core.memory.conversation_ledger as cl
        monkeypatch.setattr(lb, "get_llm_router", lambda: None)
        monkeypatch.setattr(cl, "HISTORY_ROOT", tmp_path / "history")
        out = asyncio.run(cs.build_conversation_summary(
            "u_test", "s1", "分析项目", "已生成报告", interrupted=True))
        assert "用户诉求" in out and "最终回答" in out, "结构化节必须在"
        assert "确定性摘要" in out, "无 LLM 时不得脑补叙述, 应标注确定性摘要"
        assert "在途" in out, "interrupted 必须标任务在途"


class TestPathFragmentNoise:
    """路径提取不得从中间 / 处切出碎片 (regress 旧 _PATH_RE 的 bug)"""

    def test_no_middle_slash_fragments(self):
        a = cs._summarize_entries(
            [{"ts": "1", "session_id": "s", "role": "assistant",
              "content": "已分析 ponytail/benchmarks 并写 docs/report.md 完成。",
              "task": ""}],
            "", "已分析 ponytail/benchmarks 并写 docs/report.md 完成。")
        rf = a["relevant_files"]
        assert "docs/report.md" in rf, "相对文件路径(带扩展名)应保留"
        assert "/benchmarks" not in rf, "不得从 ponytail/benchmarks 切出 /benchmarks 碎片"
        assert "/report.md" not in rf, "不得从 docs/report.md 切出 /report.md 碎片"
        assert "ponytail/benchmarks" not in rf, "无扩展名的相对目录不该进 涉及文件"

    def test_absolute_paths_kept(self):
        a = cs._summarize_entries(
            [{"ts": "1", "session_id": "s", "role": "tool",
              "content": "ok", "task": "", "tool": "read_file",
              "tool_success": True,
              "tool_args": "path=/Users/x/a/b/c.py"}],
            "", "")
        assert "/Users/x/a/b/c.py" in a["relevant_files"]

    def test_url_not_treated_as_path(self):
        a = cs._summarize_entries(
            [{"ts": "1", "session_id": "s", "role": "user",
              "content": "看 https://example.com/a/b.html 说明", "task": ""}],
            "", "")
        assert not any("http" in p for p in a["relevant_files"]), "URL 不当文件路径"


class TestInFlightCompletionOverride:
    """完成型 exit_reason 优先于 pending_tool_calls 残留 (echo hello 会话实现在途误标)"""

    def test_completed_with_answer_not_inflight_despite_residual(self):
        """exit_reason=completed_with_answer + pending_tool_calls 残留 → 不得标在途"""
        for ptc in (0, 1, 3):
            a = cs._summarize_entries(
                [], "echo hello", "执行完成 ✅",
                exit_reason="completed_with_answer",
                interrupted=False, pending_tool_calls=ptc)
            assert a["in_flight"] is False, \
                f"completed_with_answer 下 pending_tool_calls={ptc} 仍误标在途"

    def test_genuine_interruption_still_inflight(self):
        """真中断 (exit_reason=interrupted) 仍必须标在途"""
        a = cs._summarize_entries([], "任务", "", exit_reason="interrupted")
        assert a["in_flight"] is True


class TestConsecutiveDedup:
    """账本把同一最终回答重复落账 → 摘要不得复读 (react_core 4 处 assistant 落账)"""

    def _dup_entries(self):
        final = "执行完成 ✅ 命令 echo hello 成功"
        return [
            {"ts": "1", "session_id": "s", "role": "tool", "content": "ok",
             "task": "", "tool": "execute_shell", "tool_success": True,
             "tool_args": "command=echo hello"},
            {"ts": "2", "session_id": "s", "role": "assistant", "content": final, "task": ""},
            {"ts": "3", "session_id": "s", "role": "assistant", "content": final, "task": ""},
            {"ts": "4", "session_id": "s", "role": "assistant", "content": final, "task": ""},
        ]

    def test_completed_collapses_consecutive_dup(self):
        a = cs._summarize_entries(self._dup_entries(), "echo hello", "")
        finals = [c for c in a["completed"] if c.startswith("执行完成")]
        assert len(finals) == 1, "4 条相同最终回答应收敛为 1 条, 实际 %d" % len(finals)

    def test_last_turns_collapses_consecutive_dup(self):
        a = cs._summarize_entries(self._dup_entries(), "echo hello", "")
        asst = [t for t in a["last_dropped_turns"] if t.startswith("ASSISTANT: 执行完成")]
        assert len(asst) <= 1, "相邻相同 ASSISTANT 轮次应收敛"
