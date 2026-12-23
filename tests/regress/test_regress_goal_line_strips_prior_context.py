"""回归守卫: CLI 目标行/步骤标题不再显示"上下文包裹"或模型碎碎念 (2026-10-26)

真实现场 (session e289eb858aa5):
  ▸ 目标 · <之前的对话>                      ← task_description[:80] 直接截断
  ✓ 用户说的是"继续上次未完成任务"，我需要确认…  ← 步骤标题取了 reasoning

修复:
  - text_utils.extract_display_task() — 剥 <之前的对话>/<任务接续>/父上下文, 只留当前任务
  - text_utils.humanize_tool_intent() — 标题按工具名+参数生成人话
  - subagent/events.agent_from_ctx() — 目标行改用 extract_display_task
"""
import types

from core.multi_agent_v2.agents.text_utils import (
    display_request_text,
    extract_display_task,
    humanize_tool_intent,
)


class TestExtractDisplayTask:
    def test_prefers_current_task_block(self):
        desc = (
            "<之前的对话>\n你: 上次做的是 deerflow 分析\n助手: ……\n</之前的对话>\n\n"
            "<当前任务>\n读 e2e 长文本并写摘要\n</当前任务>\n"
            "（以上 <当前任务> 才是本次要执行的事；<之前的对话> 只用于理解指代。）"
        )
        assert extract_display_task(desc) == "读 e2e 长文本并写摘要"

    def test_strips_prior_block_without_current_task(self):
        desc = (
            "<之前的对话>\n你: 旧任务\n助手: 旧回答\n</之前的对话>\n\n"
            "新的任务：分析 x 目录"
        )
        out = extract_display_task(desc)
        assert out == "新的任务：分析 x 目录"
        assert "<" not in out

    def test_strips_continuation_block(self):
        desc = (
            "<任务接续>\n上次断点：写到第 3 章\n</任务接续>\n"
            "把剩下的章节补完"
        )
        assert extract_display_task(desc) == "把剩下的章节补完"

    def test_continuation_shows_original_task_not_shell_text(self):
        desc = (
            "继续上次未完成任务\n\n"
            "<任务接续> 上一次会话有一个任务被强制中断/未完成，请基于以下持久化状态继续执行：\n"
            "原任务: 整理笔记并合并成 merged.md\n"
            "中断前进度: 已读完 note1.md\n"
            "中断原因: middleware_kill (第 3/15 轮)\n</任务接续>"
        )
        assert extract_display_task(desc) == "整理笔记并合并成 merged.md"

    def test_inline_current_task_mention_does_not_hijack(self):
        """提示词里提到 `<当前任务>` 时，不能把说明文字当成任务起点（2026-10-26 真机）。"""
        desc = (
            "<之前的对话>\n你: 旧任务\n</之前的对话>\n"
            "（这是同一个会话里之前说过的话，当前任务以消息末尾的 <当前任务> 为准。"
            "请按**新消息本身的意图**处理: 如果它是在提问，就直接回答。）\n\n"
            "<当前任务>\n你完成的是什么任务\n</当前任务>\n"
            "（以上 <当前任务> 才是本次要执行的事。）"
        )
        assert extract_display_task(desc) == "你完成的是什么任务"

    def test_cuts_parent_context(self):
        desc = "分析 core 模块\n\n## Parent Agent Context (you do NOT need this)\n- 主任务: 别的"
        assert extract_display_task(desc) == "分析 core 模块"

    def test_truncates_at_sentence_boundary(self):
        out = extract_display_task("读" * 200)
        assert len(out) <= 81
        assert out.endswith("…")

    def test_empty_returns_empty(self):
        assert extract_display_task("") == ""
        assert extract_display_task("<之前的对话>\n你: 旧\n</之前的对话>") == ""


class TestHumanizeToolIntent:
    def test_write_file_uses_basename(self):
        calls = [{"function": {"name": "write_file",
                               "arguments": '{"path": "/tmp/hello.md", "content": "x"}'}}]
        assert humanize_tool_intent(calls) == "写 hello.md"

    def test_execute_shell_uses_command(self):
        calls = [{"function": {"name": "execute_shell",
                               "arguments": '{"command": "pytest -q tests/regress"}'}}]
        assert humanize_tool_intent(calls) == "执行 pytest -q tests/regress"

    def test_read_file(self):
        calls = [{"function": {"name": "read_file",
                               "arguments": {"path": "/repo/core/a.py"}}}]
        assert humanize_tool_intent(calls) == "读 a.py"

    def test_never_returns_reasoning_text(self):
        calls = [{"function": {"name": "read_file", "arguments": {}}}]
        out = humanize_tool_intent(calls)
        assert out == "读"
        assert "用户说的是" not in out

    def test_two_tools_joined(self):
        calls = [
            {"function": {"name": "read_file", "arguments": {"path": "/a/b.py"}}},
            {"function": {"name": "execute_shell", "arguments": {"command": "ls"}}},
        ]
        assert humanize_tool_intent(calls) == "读 b.py · 执行 ls"


class TestGoalLine:
    def test_agent_from_ctx_strips_prior_context(self):
        from core.multi_agent_v2.agents.subagent.events import (
            MAIN_AGENT_SID, agent_from_ctx,
        )
        ctx = types.SimpleNamespace(
            _is_subagent=False,
            task_description=(
                "<之前的对话>\n你: 旧任务\n</之前的对话>\n"
                "<当前任务>\n写一个 hello.md\n</当前任务>"
            ),
        )
        sid, label, task = agent_from_ctx(ctx)
        assert sid == MAIN_AGENT_SID
        assert label == "main"
        assert task == "写一个 hello.md"
        assert not task.startswith("<之前")


class TestRequestEcho:
    """屏幕回显 Request 不能把内部提示词/续接块喷给用户。"""

    def test_continuation_request_echoes_original_task(self):
        req = (
            "继续上次未完成任务\n\n"
            "<任务接续> 上一次会话有一个任务被强制中断/未完成：\n"
            "原任务: 整理笔记并合并成 merged.md\n"
            "中断原因: middleware_kill (第 2/15 轮)\n</任务接续>"
        )
        out = display_request_text(req)
        assert out == "整理笔记并合并成 merged.md"
        assert "<任务接续>" not in out

    def test_current_task_block_echoes_only_task(self):
        req = (
            "<之前的对话>\n你: 旧任务\n</之前的对话>\n"
            "<当前任务>\n修好 pipeline\n</当前任务>"
        )
        assert display_request_text(req) == "修好 pipeline"

    def test_normal_request_untouched(self):
        req = "帮我看下 <div> 这段 HTML，保留换行\n第二行"
        assert display_request_text(req) == req

    def test_normal_multiline_untouched(self):
        req = "第一行\n第二行"
        assert display_request_text(req) == req

    def test_truncated_block_does_not_crash(self):
        """80 字硬切过的续接文本（无闭合标签）→ 原样返回，不崩。"""
        req = ("继续上次未完成任务\n\n<任务接续> 上一次会话有一个任务被强制中断/未完成，请基于以下持久化状态继续执行，")[:80]
        out = display_request_text(req)
        assert isinstance(out, str) and out

    def test_chat_handler_passes_full_request_to_trace(self):
        """静态锚: 回显前不能先 [:80] 硬切（切在 原任务: 之前 → 喷内部提示词）。"""
        from pathlib import Path
        src = (Path(__file__).parent.parent.parent
               / "cli" / "handlers" / "chat_handler.py").read_text(encoding="utf-8")
        assert "trace.start(request[:80])" not in src
        assert "display_request_text" in src or "trace.start(request)" in src
