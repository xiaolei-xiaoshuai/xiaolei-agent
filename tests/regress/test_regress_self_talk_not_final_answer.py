"""回归守卫: 模型的"内心戏"不能被原样当成最终答复 (2026-10-26)

根因: `final_answer` 直接取 LLM 正文 (react_core 收尾), 系统只有"拒收层"
没有"成形层"——`_is_interim_statement` 只认 "Let me/接下来" 开头, 现场
`用户说的是…我需要确认…` 从缝里漏过, 用户看到的是内部推理旁白。

修复: core/multi_agent_v2/agents/answer_card.py — classify_answer() 识别
self_talk / process_log, render_card() 出"结论/产物/验证/没做"卡, 原文折叠保留。

真实现场: session e289eb858aa5, `/switch` 后追问"你看看你刚刚执行的是什么任务？"
"""
import types

import pytest

from core.multi_agent_v2.agents.answer_card import (
    AnswerShape,
    build_facts,
    classify_answer,
    render_card,
)

# 现场原文（缩写，保留特征：第三人称复述用户 + 内部术语 + 编号罗列内部步骤）
SELF_TALK = (
    '用户说的是"继续上次未完成任务"，我需要确认上次任务的进度。从历史记录看：\n'
    "1. 源文件已读取：/tmp/e2e_orch_long_src.txt\n"
    "2. 摘要文件已写入：/tmp/e2e_orch_long_summary.md\n"
    '但是现在的 forced_instruction 要求我不能仅凭口头结论说"验证通过"。'
)

PROCESS_LOG = (
    "我先读了 a.py，确认入口在 main。"
    "然后我运行了 pytest，看到两个失败用例。"
    "接着我检查了 b.py 的调用链，发现参数顺序反了。"
    "之后我改了 c.py，把参数顺序调整回来。"
    "最后我又读了一遍 diff，确认没有多余改动。"
)


def _ctx(tmp_path, task="读长文本并写摘要", files=None):
    f = tmp_path / "summary.md"
    f.write_text("# 摘要\n内容", encoding="utf-8")
    tool_results = [
        {
            "success": True,
            "tool_call": {"name": "write_file", "arguments": {"path": str(f)}},
            "result": "ok",
        }
    ]
    return types.SimpleNamespace(
        task_description=task,
        _goal_anchor="",
        _written_files=list(files or [str(f)]),
        tool_results=tool_results,
        plan=[],
        task_progress=None,
    )


class TestSelfTalkDetection:
    def test_real_session_text_is_self_talk(self):
        assert classify_answer(SELF_TALK) is AnswerShape.SELF_TALK

    def test_normal_user_facing_answer_not_flagged(self):
        text = (
            "已完成：把 e2e 长文本读完了，源文件是 lorem 占位文本，"
            "摘要写在 /tmp/summary.md（197 字符）。没有别的可做。"
        )
        assert classify_answer(text) is AnswerShape.USER_FACING

    def test_short_greeting_not_flagged(self):
        assert classify_answer("你好！有什么可以帮你的吗？") is AnswerShape.USER_FACING

    def test_process_log_detected(self):
        assert classify_answer(PROCESS_LOG) is AnswerShape.PROCESS_LOG

    def test_process_log_with_conclusion_not_flagged(self):
        text = "我先读了 a.py，然后运行了 pytest。结论：5 passed，改动无需修复。"
        assert classify_answer(text) is AnswerShape.USER_FACING

    def test_english_reasoning_dump_is_self_talk(self):
        """2026-10-26 真机: 终答是一段英文推理（I need to rewrite it…）。"""
        text = (
            "The existing merged.md has the wrong content — it contains note2 and note3 "
            "instead of note1 and note2, which doesn't match the source files I'm working "
            "with. The current merged file is incomplete. I need to rewrite it with all "
            "three notes in filename order, each under its respective heading."
        )
        assert classify_answer(text) is AnswerShape.SELF_TALK

    def test_normal_english_answer_not_flagged(self):
        text = (
            "The merged file is at /tmp/merged.md and contains all three notes in "
            "filename order. No further action was needed."
        )
        assert classify_answer(text) is AnswerShape.USER_FACING


class TestCardRendering:
    def test_self_talk_card_has_sections_and_keeps_raw(self, tmp_path):
        ctx = _ctx(tmp_path)
        facts = build_facts(ctx, exit_reason="idle_round_limit")
        out = render_card(facts, SELF_TALK, AnswerShape.SELF_TALK)

        assert "【结论】" in out
        assert "【产物】" in out
        assert "【验证】" in out
        assert "【没做】" in out
        # 产物来自账本（真实写入的文件），不是模型自述
        assert str(tmp_path / "summary.md") in out
        # 原文必须保留（绝不吞回答）
        assert "用户说的是" in out
        assert "模型原始说明" in out

    def test_self_talk_card_is_not_raw_first(self, tmp_path):
        ctx = _ctx(tmp_path)
        facts = build_facts(ctx, exit_reason="completed_with_answer")
        out = render_card(facts, SELF_TALK, AnswerShape.SELF_TALK)
        assert out.splitlines()[0].startswith("【结论】")

    def test_user_facing_without_artifacts_passthrough(self):
        facts = build_facts(types.SimpleNamespace(), exit_reason="")
        out = render_card(facts, "你好！有什么可以帮你的吗？", AnswerShape.USER_FACING)
        assert out == "你好！有什么可以帮你的吗？"

    def test_user_facing_with_artifact_gets_footer_only(self, tmp_path):
        ctx = _ctx(tmp_path)
        facts = build_facts(ctx, exit_reason="completed_with_answer")
        raw = "已完成：摘要写在 /tmp/summary.md。"
        out = render_card(facts, raw, AnswerShape.USER_FACING)
        assert out.startswith(raw), "正常答复的正文不能被改写/前置"
        assert "【产物】" in out

    def test_no_answer_no_card(self):
        ctx = types.SimpleNamespace(final_answer="")
        from core.multi_agent_v2.agents.answer_card import finalize_answer
        assert finalize_answer(ctx) is None
