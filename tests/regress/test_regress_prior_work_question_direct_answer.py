"""回归守卫: 切回旧会话追问"你完成的是什么任务"必须直答历史 (2026-10-26)

真机现场 (session 4bd0b5de):
    /switch 4bd0b5de
    你完成的是什么任务
  → 模型又去 ls / read_file / write_file，把 merged.md 又改了一遍，
    终答是一段英文推理 ("The existing merged.md has the wrong content…"),
    用户的问题一个字没答。

根因: 提示词里虽然写了"提问不要调工具"，但那只是建议；这类追问被当成
新任务进了 ReAct，模型看到"交付物/验证"语境就去补做。

修复: `_looks_like_prior_work_question` 识别"追问上次做了什么/结果在哪"，
走 `_answer_prior_question` —— 只读历史 + 工具流水，用一次**无工具**的
LLM 调用直接回答；两个 handler 都在创建 WorkAgent 之前短路。
"""
import inspect
import types

import pytest

import cli.handlers.chat_handler as ch


PRIOR = (
    "<之前的对话>\n"
    "你: 继续上次未完成任务\n"
    "助手: 合并完成。三个笔记已按文件名顺序 note1.md → note2.md → note3.md "
    "写入 /tmp/real_cont/merged.md\n"
    "</之前的对话>\n"
    "<上次已经做过的探查>\n"
    "- write_file /tmp/real_cont/merged.md\n"
    "</上次已经做过的探查>"
)


@pytest.mark.parametrize("text", [
    "你完成的是什么任务",
    "你刚刚完成的是什么任务",          # 2026-10-26 第二次真机原句
    "刚才你完成的是什么任务",
    "你现在完成的是什么任务",
    "你上次做了什么",
    "你刚刚执行的是什么",
    "你上次的结果是什么",
    "你交付了什么",
    "文件在哪",
    "写到哪了",
    "what did you just do?",
])
def test_detects_prior_work_question(text):
    assert ch._looks_like_prior_work_question(text) is True


@pytest.mark.parametrize("text", [
    "继续把剩下的做完",
    "帮我改一下 merged.md",
    "写一个报告总结 merged.md",
    "接着上次的继续",
    "你交付一下这个文件",
    "你把这个完成一下好吗",              # 动作请求，不是追问
    "这个任务是什么",              # 问新任务定义，不是追问历史
    "结果是什么",                  # 泛指，无法确定是在问上次
    "现在 merged.md 里是什么内容",   # 问当前状态，需要读文件 → 仍走 ReAct
    "你刚才读的文件是什么内容",       # 问当前内容，不是问做了什么
    "你刚才说的方案现在是什么状态",   # 问当前状态 → 需要现场核对
    "",
])
def test_action_and_current_state_requests_not_short_circuited(text):
    assert ch._looks_like_prior_work_question(text) is False


@pytest.mark.asyncio
async def test_answer_prior_question_uses_no_tools(monkeypatch):
    calls = {}

    class _Router:
        def is_available(self):
            return True

        async def chat(self, messages, **kwargs):
            calls["messages"] = messages
            calls["kwargs"] = kwargs
            return "上次你把三份笔记按文件名顺序合并成了 merged.md。"

    import core.engine.llm_backend as lb
    monkeypatch.setattr(lb, "get_llm_router", lambda: _Router())

    out = await ch._answer_prior_question(PRIOR, "你完成的是什么任务")
    assert "merged.md" in out
    assert "tools" not in calls["kwargs"], "纯问答不能挂工具"
    user_msg = calls["messages"][-1]["content"]
    assert "不要调用任何工具" in user_msg
    assert "你完成的是什么任务" in user_msg


@pytest.mark.asyncio
async def test_short_circuit_replies_without_agent(monkeypatch):
    cli = types.SimpleNamespace(
        session_id="4bd0b5de",
        chat_history=[
            {"role": "user", "content": "继续上次未完成任务"},
            {"role": "assistant", "content": "合并完成。三个笔记已写入 /tmp/real_cont/merged.md"},
        ],
    )
    printed = []

    async def _fake_answer(prior, request):
        assert "merged.md" in prior
        return "上次完成的是：把三份笔记合并成 merged.md。"

    monkeypatch.setattr(ch, "_answer_prior_question", _fake_answer)
    monkeypatch.setattr(ch, "print_chat_bubble", lambda text, **kw: printed.append(text))
    monkeypatch.setattr(ch, "_prior_tool_actions_block", lambda cli: "")

    handled = await ch._try_answer_prior_work_question(cli, "你完成的是什么任务")
    assert handled is True
    assert printed and "merged.md" in printed[0]
    assert cli.chat_history[-2] == {"role": "user", "content": "你完成的是什么任务"}
    assert cli.chat_history[-1] == {
        "role": "assistant", "content": "上次完成的是：把三份笔记合并成 merged.md。",
    }


@pytest.mark.asyncio
async def test_short_circuit_does_not_duplicate_current_user_message(monkeypatch):
    """`_with_history` 路径调用前已把当前这句 append 进历史，不能出现两遍。"""
    cli = types.SimpleNamespace(
        session_id="4bd0b5de",
        chat_history=[
            {"role": "assistant", "content": "合并完成。写入 /tmp/real_cont/merged.md"},
            {"role": "user", "content": "你完成的是什么任务"},
        ],
    )

    async def _fake_answer(prior, request):
        return "上次完成的是合并笔记。"

    monkeypatch.setattr(ch, "_answer_prior_question", _fake_answer)
    monkeypatch.setattr(ch, "print_chat_bubble", lambda text, **kw: None)
    monkeypatch.setattr(ch, "_prior_tool_actions_block", lambda cli: "")

    assert await ch._try_answer_prior_work_question(cli, "你完成的是什么任务") is True
    user_rows = [m for m in cli.chat_history if m["role"] == "user"]
    assert len(user_rows) == 1
    assert cli.chat_history[-1]["role"] == "assistant"


@pytest.mark.asyncio
async def test_short_circuit_skipped_without_prior(monkeypatch):
    cli = types.SimpleNamespace(session_id="", chat_history=[])
    monkeypatch.setattr(ch, "_prior_tool_actions_block", lambda cli: "")
    handled = await ch._try_answer_prior_work_question(cli, "你完成的是什么任务")
    assert handled is False


def test_both_handlers_short_circuit_before_workagent():
    """静态锚: 两个入口都必须先尝试直答，再创建 WorkAgent。"""
    for fn in (ch.ChatHandler.handle_smart_request_with_history,
               ch.ChatHandler.handle_smart_request):
        src = inspect.getsource(fn)
        assert "_try_answer_prior_work_question" in src
        assert src.index("_try_answer_prior_work_question") < src.index("WorkAgent(")
