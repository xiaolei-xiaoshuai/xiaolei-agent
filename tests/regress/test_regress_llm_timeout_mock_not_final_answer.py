"""test_regress_llm_timeout_mock_not_final_answer.py

Fix #2 (session 0fa9f012 根因②): LLM 全后端不可用时，`[LLM_MOCK] 系统正在处理您的请求...`
兜底占位句不得溜进 final_answer / assistant 落账，否则外层循环会误判任务完成。

占位句是"没拿到真实回复"的信号，必须被拒收：
  - `_final_answer_guard`：拒收 → 返回空串；
  - `_text_answer_acceptable`：占位句不是实质答案 → False；
  - `_is_mock_reply`：前缀/属性双判命中。
"""

from core.multi_agent_v2.agents.react_core import (
    _final_answer_guard,
    _is_mock_reply,
    _text_answer_acceptable,
)


class _SimpleCtx:
    """最小 ctx：_text_answer_acceptable 在非占位路径才会读 ctx，占位路径直接返回 False。

    把 _agent_declared_complete 置 True，使"实质答案"路径能通过完成门，
    从而隔离测试"占位句被拒收"这一行为本身。
    """

    def __init__(self):
        self._agent_declared_complete = True


def test_is_mock_reply_prefix():
    assert _is_mock_reply("[LLM_MOCK] 系统正在处理您的请求，请稍候...") is True
    assert _is_mock_reply("  [LLM_MOCK] 系统正在处理您的请求") is True  # 前导空白不影响


def test_is_mock_reply_attribute():
    class _Reply:
        is_mock = True

    assert _is_mock_reply(_Reply()) is True


def test_is_mock_reply_normal_text_false():
    assert _is_mock_reply("这里是真实的最终答案，已完成所有步骤。") is False
    assert _is_mock_reply("") is False
    assert _is_mock_reply(None) is False


def test_final_answer_guard_rejects_mock():
    assert _final_answer_guard("[LLM_MOCK] 系统正在处理您的请求，请稍候...") == ""
    assert _final_answer_guard("  [LLM_MOCK] 占位句") == ""


def test_final_answer_guard_passes_real_answer():
    real = "这里是真实的最终答案，任务已按要求完成。"
    assert _final_answer_guard(real) == real


def test_text_answer_acceptable_rejects_mock():
    ctx = _SimpleCtx()
    # 占位句哪怕很长也不是实质答案，直接拒收，不碰 ctx
    assert _text_answer_acceptable(ctx, "[LLM_MOCK] 系统正在处理您的请求，请稍候……") is False


def test_text_answer_acceptable_accepts_real_answer():
    ctx = _SimpleCtx()
    real = (
        "这里是真实的最终答案，任务已按要求完整执行完毕。"
        "所有步骤均已完成，交付物已写入对应文件，"
        "供你查阅并验证。本回答不属于中间态声明，"
        "内容充足，可作为最终结果提交。"
        "补充说明：已覆盖全部要求的章节，各项检查均通过，"
        "无需进一步迭代，可直接作为最终结果交付给用户使用。"
        "再补充一段足够长度的内容，确保超过实质答案最小字数门槛，"
        "避免被长度不足误判，此处纯属凑字数用于单测。"
    )
    assert _text_answer_acceptable(ctx, real) is True
