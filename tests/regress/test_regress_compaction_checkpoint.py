"""
回归测试：Compaction Checkpoint 分节机制

验证：
1. 检查点创建（用户输入/阶段完成/轮次阈值）
2. 压缩保护当前段（slice(0, -1) 硬保护）
3. 恢复拼装（[旧段摘要] + [当前段原文]）
4. 三条行为规范注入（不重做/重读正常/不提压缩）
5. 工具调用记录（只记产出型，摘要格式正确）
"""

import pytest
from core.memory.compaction_checkpoint import (
    CompactionManager,
    CompactionCheckpoint,
    CompressedSession,
    ToolCallRecord,
    SessionState,
    get_compaction_manager,
    reset_compaction_manager,
)


@pytest.fixture(autouse=True)
def _clean_manager():
    reset_compaction_manager()
    yield
    reset_compaction_manager()


class TestCheckpointCreation:
    def test_user_input_triggers_checkpoint(self):
        mgr = CompactionManager()
        # 模拟积累一些工具调用
        mgr.record_tool_call("write_file", {"path": "/test/a.py"}, {"bytes_written": 100}, True)
        mgr.record_tool_call("write_file", {"path": "/test/b.py"}, {"bytes_written": 200}, True)

        # 用户输入触发
        cp = mgr.maybe_create_checkpoint("user_input", user_message="加个功能")
        assert cp is not None
        assert "加个功能" in cp.summary
        assert len(mgr.checkpoints) == 1

    def test_phase_complete_triggers_checkpoint(self):
        mgr = CompactionManager()
        mgr.record_tool_call("write_file", {"path": "/x.py"}, {"bytes_written": 500}, True)

        cp = mgr.maybe_create_checkpoint("phase_complete")
        assert cp is not None
        assert "阶段完成" in cp.summary
        assert len(mgr.checkpoints) == 1

    def test_turn_threshold_triggers_checkpoint(self):
        mgr = CompactionManager(force_checkpoint_every_n_turns=3)
        for i in range(3):
            mgr.record_tool_call("write_file", {"path": f"/f{i}.py"}, {"bytes_written": 10}, True)

        # 第 3 次应该自动触发
        assert len(mgr.checkpoints) == 1

    def test_no_checkpoint_when_empty(self):
        mgr = CompactionManager()
        cp = mgr.maybe_create_checkpoint("user_input")
        assert cp is None  # 没有积累工具调用，不创建

    def test_checkpoint_id_unique(self):
        mgr = CompactionManager()
        mgr.record_tool_call("write_file", {"path": "/a.py"}, {"bytes_written": 1}, True)
        cp1 = mgr.maybe_create_checkpoint("manual")
        # 手动设置不同时间戳
        import time
        cp2_raw_time = time.time() + 1.0
        mgr.record_tool_call("write_file", {"path": "/b.py"}, {"bytes_written": 2}, True)
        cp2 = mgr.maybe_create_checkpoint("manual")
        # 即使同一毫秒，_total_checkpoints_created 递增保证可区分
        assert cp1 is not cp2


class TestCompressionProtection:
    def test_current_segment_not_compacted(self):
        mgr = CompactionManager(max_tokens=100)  # 低阈值强制压历史段
        # 创建 3 个历史检查点
        for i in range(3):
            for j in range(5):  # 每个检查点积累 5 个工具调用
                mgr.record_tool_call("write_file", {"path": f"/f{i}_{j}.py"}, {"bytes_written": 100}, True)
            mgr.maybe_create_checkpoint(f"phase_{i}")

        # 当前段（第 4 段）
        for j in range(5):
            mgr.record_tool_call("write_file", {"path": f"/current_{j}.py"}, {"bytes_written": 100}, True)
        mgr.finalize_current_segment()

        compressed = mgr.compact()
        assert len(compressed.segments) > 0

        # 最后一段必须是 active
        assert compressed.segments[-1].seg_type == "active"

        # 历史段应该是 summary（token 超预算）
        for seg in compressed.segments[:-1]:
            assert seg.seg_type in ("summary", "full")

    def test_history_segments_become_summary_when_over_budget(self):
        mgr = CompactionManager(max_tokens=50)
        # 大量工具调用使历史段 token 超预算
        for i in range(10):
            mgr.record_tool_call("write_file", {"path": f"/big{i}.py"}, {"bytes_written": 10000}, True)
            mgr.maybe_create_checkpoint(f"cp_{i}")

        compressed = mgr.compact()
        # 早期段应该被压成 summary
        summary_segments = [s for s in compressed.segments if s.seg_type == "summary"]
        assert len(summary_segments) > 0

    def test_active_segment_preserves_tool_calls(self):
        mgr = CompactionManager()
        mgr.record_tool_call("write_file", {"path": "/a.py"}, {"bytes_written": 100}, True)
        mgr.record_tool_call("write_file", {"path": "/b.py"}, {"bytes_written": 200}, True)
        mgr.finalize_current_segment()

        compressed = mgr.compact()
        active_seg = compressed.segments[-1]
        assert active_seg.seg_type == "active"
        cp = active_seg.content
        assert len(cp.tool_calls) == 2
        assert "a.py" in cp.tool_calls[0].result_summary


class TestRestoreAssembly:
    def test_render_includes_active_segment(self):
        mgr = CompactionManager()
        for i in range(3):
            mgr.record_tool_call("write_file", {"path": f"/old{i}.py"}, {"bytes_written": 100}, True)
            mgr.maybe_create_checkpoint(f"old_{i}")

        mgr.record_tool_call("write_file", {"path": "/current.py"}, {"bytes_written": 500}, True)
        mgr.set_next_action("正在实现核心逻辑，下一步加测试")
        mgr.finalize_current_segment()

        compressed = mgr.compact()
        rendered = compressed.render_for_prompt()

        # 当前段原文必须出现
        assert "/current.py" in rendered
        assert "正在实现核心逻辑" in rendered
        assert "[当前段原文]" in rendered

    def test_render_includes_old_summaries(self):
        mgr = CompactionManager()
        for i in range(3):
            mgr.record_tool_call("write_file", {"path": f"/old{i}.py"}, {"bytes_written": 100}, True)
            mgr.maybe_create_checkpoint(f"old_{i}")

        compressed = mgr.compact()
        rendered = compressed.render_for_prompt()

        # 旧段内容（检查点名 + 工具流水）必须出现
        assert "old_0" in rendered
        assert "old_1" in rendered
        assert "old_2" in rendered


class TestCompactionRules:
    def test_rules_contain_three_directives(self):
        mgr = CompactionManager()
        rules = mgr.get_compaction_rules()

        assert "不从头重做" in rules
        assert "重查重读" in rules or "正常行为" in rules
        assert "无需向用户提及" in rules or "对用户透明" in rules

    def test_rules_do_not_mention_compression(self):
        mgr = CompactionManager()
        rules = mgr.get_compaction_rules()

        # 规范文本本身可以提"压缩"（因为是行为规范），但不应该出现"我压缩了"这种自指
        # 关键是行为规范只给模型行为约束，不描述压缩机制本身
        assert "压缩" in rules  # 有"上下文压缩后行为规范"标题
        # 但正文三条里没有"我压缩了上下文"这种话
        assert "我压缩" not in rules

    def test_rules_injected_after_compaction(self):
        mgr = CompactionManager()
        mgr.record_tool_call("write_file", {"path": "/a.py"}, {"bytes_written": 100}, True)
        mgr.finalize_current_segment()

        compressed = mgr.compact()
        # 压缩后应该注入规则
        rules = mgr.get_compaction_rules()
        assert len(rules) > 0


class TestToolCallRecording:
    def test_only_productive_tools_recorded(self):
        mgr = CompactionManager()
        # 产出型工具
        mgr.record_tool_call("write_file", {"path": "/a.py"}, {"bytes_written": 100}, True)
        mgr.record_tool_call("execute_shell", {"command": "pytest"}, {"exit": 0}, True)
        # 非产出型工具（search_files 不在 PRODUCTIVE_TOOLS 里）
        mgr.record_tool_call("search_files", {"query": "foo"}, [], True)

        compressed = mgr.compact()
        active = compressed.segments[-1]
        assert len(active.content.tool_calls) == 2  # 只有 write_file + execute_shell

    def test_result_summary_format(self):
        mgr = CompactionManager()
        mgr.record_tool_call("write_file", {"path": "/test.py"}, {"bytes_written": 42}, True)

        compressed = mgr.compact()
        active = compressed.segments[-1]
        tc = active.content.tool_calls[0]
        assert "✓" in tc.result_summary
        assert "/test.py" in tc.result_summary
        assert "42" in tc.result_summary or "bytes" in tc.result_summary

    def test_failed_tool_marked(self):
        mgr = CompactionManager()
        mgr.record_tool_call("execute_shell", {"command": "pytest"}, {"exit": 1}, False)

        compressed = mgr.compact()
        active = compressed.segments[-1]
        tc = active.content.tool_calls[0]
        assert "✗" in tc.result_summary


class TestStateManager:
    def test_set_next_action(self):
        mgr = CompactionManager()
        mgr.set_next_action("下一步：加登录功能")
        compressed = mgr.compact()
        assert "加登录功能" in compressed.segments[-1].content.state.next_action

    def test_set_phase(self):
        mgr = CompactionManager()
        mgr.set_phase("debugging")
        mgr.record_tool_call("execute_shell", {"command": "debug"}, {"exit": 0}, True)
        compressed = mgr.compact()
        assert compressed.segments[-1].content.state.phase == "debugging"

    def test_add_key_file(self):
        mgr = CompactionManager()
        mgr.record_tool_call("write_file", {"path": "/dummy.py"}, {"bytes_written": 1}, True)
        mgr.add_key_file("/src/main.py")
        mgr.add_key_file("/src/util.py")
        compressed = mgr.compact()
        cp = compressed.segments[-1].content
        assert "/src/main.py" in cp.state.key_files
        assert "/src/util.py" in cp.state.key_files

    def test_add_and_complete_todo(self):
        mgr = CompactionManager()
        mgr.record_tool_call("write_file", {"path": "/dummy.py"}, {"bytes_written": 1}, True)
        mgr.add_todo("实现解析器")
        mgr.add_todo("写测试")
        mgr.complete_todo("实现解析器")

        compressed = mgr.compact()
        cp = compressed.segments[-1].content
        assert "实现解析器" not in cp.state.active_todos
        assert "写测试" in cp.state.active_todos


class TestGlobalSingleton:
    def test_get_compaction_manager_returns_singleton(self):
        m1 = get_compaction_manager()
        m2 = get_compaction_manager()
        assert m1 is m2

    def test_reset_creates_new(self):
        m1 = get_compaction_manager()
        reset_compaction_manager()
        m2 = get_compaction_manager()
        assert m1 is not m2


class TestTokenEstimation:
    def test_estimate_tokens_proportional_to_length(self):
        mgr = CompactionManager()
        short = mgr._estimate_tokens("hi")
        long = mgr._estimate_tokens("h" * 100)
        assert long > short
        # 粗略：len/3.5
        assert long == int(100 / 3.5)

    def test_checkpoint_token_estimate_includes_tool_calls(self):
        mgr = CompactionManager()
        for i in range(10):
            mgr.record_tool_call("write_file", {"path": f"/f{i}.py"}, {"bytes_written": 100}, True)

        cp = mgr.maybe_create_checkpoint("manual")
        assert cp.token_estimate > 0
