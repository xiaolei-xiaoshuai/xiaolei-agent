# tests/regress/test_regress_inflight_replay.py
"""P1 方案2+3 — 压缩边界 in-flight 重放 + todo 快照正交注入 回归守卫

对标 Hermes H9(_find_inflight_user_task/_reappend_inflight_user_task)
和 H11(todo 快照只在压缩后重注入未完成项):

场景: 用户请求"分析 deepseek-harness 并在桌面生成报告", agent 干到中间态
(末尾是 tool result / 带未决 tool_calls 的 assistant, 没有 completed
assistant reply), 触发压缩。压缩后 LLM 不知道上轮任务还在途, 可能反问
"你指哪个"。

修复:
- _find_inflight_user_task: 末尾无 completed assistant reply 即判"任务在途",
  返回最近的原始 user 请求
- L4 build: 若任务在途, 把原 user 请求带 [STILL IN PROGRESS] 前缀重放回
  压缩产物末尾(H9)
- L4 build: active_todos 参数 — 只重注入 pending/in_progress 项(H11,
  completed 不注入防重做), 加 [active todos] 前缀

测试先红后绿(功能尚未实现时 _find_inflight_user_task 不存在)。
"""
import pytest


class TestFindInflightUserTask:
    def test_last_msg_is_tool_result_returns_last_user(self):
        """末尾是 tool result(任务在途) → 返回最近 user 请求"""
        from core.memory.l4_post_compact_rebuild import _find_inflight_user_task
        msgs = [
            {"role": "user", "content": "分析 deepseek-harness 并在桌面生成报告"},
            {"role": "assistant", "content": "正在分析...",
             "tool_calls": [{"function": {"name": "read_file", "arguments": "{}"}}]},
            {"role": "tool", "content": "No such file", "tool_call_id": "1"},
        ]
        got = _find_inflight_user_task(msgs)
        assert got == "分析 deepseek-harness 并在桌面生成报告"

    def test_completed_assistant_reply_returns_none(self):
        """末尾是已完成的 assistant reply(EndTurn 无 tool_calls) → 任务已完成, 不重放"""
        from core.memory.l4_post_compact_rebuild import _find_inflight_user_task
        msgs = [
            {"role": "user", "content": "分析 deepseek"},
            {"role": "assistant", "content": "报告已生成在桌面 deepseek_report.md",
             "finish_reason": "stop"},
        ]
        assert _find_inflight_user_task(msgs) is None

    def test_assistant_with_pending_tool_calls_is_inflight(self):
        """末尾 assistant 带未决 tool_calls(还没拿到 tool result) → 任务在途"""
        from core.memory.l4_post_compact_rebuild import _find_inflight_user_task
        msgs = [
            {"role": "user", "content": "写一份报告"},
            {"role": "assistant", "content": "",
             "tool_calls": [{"function": {"name": "write_file", "arguments": "{}"}}]},
        ]
        assert _find_inflight_user_task(msgs) == "写一份报告"

    def test_empty_returns_none(self):
        from core.memory.l4_post_compact_rebuild import _find_inflight_user_task
        assert _find_inflight_user_task([]) is None


class TestL4InflightReplay:
    def test_inflight_user_task_reappended_with_prefix(self):
        """L4 build: 任务在途时(末尾 tool result), 原 user 请求带 STILL IN PROGRESS 前缀重放回产物末尾"""
        from core.memory.l4_post_compact_rebuild import L4PostCompactRebuild
        l4 = L4PostCompactRebuild()
        compaction_result = {
            "boundary_marker": {"role": "system", "content": "[compressed]"},
            "summary_messages": [{"role": "user", "content": "summary", "is_compact_summary": True}],
            "messages_to_keep": [
                {"role": "user", "content": "分析 deepseek-harness 并在桌面生成报告"},
                {"role": "assistant", "content": "正在分析...",
                 "tool_calls": [{"function": {"name": "read_file", "arguments": "{}", "id": "call_1"}}]},
                {"role": "tool", "content": "No such file", "tool_call_id": "call_1"},
            ],
        }
        out = l4.build(compaction_result)
        replayed = [m for m in out if m.get("_attachment_type") == "inflight_replay"]
        assert replayed, "任务在途(末尾 tool result)时应重放原 user 请求"
        assert "[STILL IN PROGRESS" in replayed[0]["content"]
        assert "分析 deepseek-harness" in replayed[0]["content"], "重放内容应是最近 user 原话"

    def test_completed_task_not_replayed(self):
        """L4 build: 任务已完成(末尾 completed assistant) → 不重放"""
        from core.memory.l4_post_compact_rebuild import L4PostCompactRebuild
        l4 = L4PostCompactRebuild()
        compaction_result = {
            "boundary_marker": {"role": "system", "content": "[compressed]"},
            "summary_messages": [{"role": "user", "content": "summary"}],
            "messages_to_keep": [
                {"role": "user", "content": "分析 X"},
                {"role": "assistant", "content": "已完成", "finish_reason": "stop"},
            ],
        }
        out = l4.build(compaction_result)
        replayed = [m for m in out if m.get("_attachment_type") == "inflight_replay"]
        assert not replayed, "任务完成时不应重放"


class TestL4TodoSnapshot:
    def test_only_incomplete_todos_injected(self):
        """L4 build: active_todos 只注入 pending/in_progress, completed 不注入(防重做)"""
        from core.memory.l4_post_compact_rebuild import L4PostCompactRebuild
        l4 = L4PostCompactRebuild()
        todos = [
            {"content": "读 README", "status": "completed"},
            {"content": "读 package.json", "status": "in_progress"},
            {"content": "写报告", "status": "pending"},
        ]
        compaction_result = {
            "boundary_marker": {"role": "system", "content": "[compressed]"},
            "summary_messages": [{"role": "user", "content": "summary"}],
            "messages_to_keep": [
                {"role": "user", "content": "分析项目"},
                {"role": "assistant", "content": "正在做", "tool_calls": []},
            ],
        }
        out = l4.build(compaction_result, active_todos=todos)
        todo_msgs = [m for m in out if m.get("_attachment_type") == "todo_snapshot"]
        assert todo_msgs, "应注入 todo 快照"
        text = todo_msgs[0]["content"]
        assert "读 package.json" in text, "in_progress 项应注入"
        assert "写报告" in text, "pending 项应注入"
        assert "读 README" not in text, "completed 项不应注入(防重做)"
        assert "[active todos" in text.lower() or "active todos" in text
