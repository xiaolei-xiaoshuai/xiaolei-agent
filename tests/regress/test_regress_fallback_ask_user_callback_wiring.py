"""回归守卫: FallbackHandler ask_user_callback 注入链 + 结构化 options (2026-10-07 P0)

根因: core/services/fallback_handler.py 的 ask_user_callback 参数零调用方
(且 handle_all_unavailable 本身无生产调用方) → 询问用户的回调链从未接通;
_ask_user_solution 的 4 个选项是纯文本行, 下游无法结构化消费。
修复位置:
  - core/services/fallback_handler.py  __init__ 支持实例级回调 (契约:
    async cb(prompt: str, options: List[str]) -> Optional[str]);
    FallbackResult 新增 questions / user_answer 可选字段;
    _ask_user_solution 构造 single_select 结构化问题并记录回答
  - cli/enhanced_cli.py::_import_core_services  注册 CLI 回调 (select_option 弹窗)
"""
from core.services.fallback_handler import (
    FallbackHandler,
    FallbackStrategy,
    get_fallback_handler,
)

OPTION_LABELS = [
    "让我尝试用代码解决",
    "我直接用AI能力回答",
    "您提供更多信息",
    "稍后再试",
]
PROMPT_TEXT = "当前工具都不可用，您希望："


def test_general_message_routes_to_ask_user():
    """先验证选路: '随便聊个天' → general → ASK_USER (无 LLM/网络)。"""
    h = FallbackHandler()
    assert h._analyze_problem_type("随便聊个天", []) == "general"
    assert h._determine_strategy("general", []) == FallbackStrategy.ASK_USER


async def test_no_callback_returns_ask_user_with_structured_questions():
    h = FallbackHandler()
    result = await h.handle_all_unavailable(
        user_message="随便聊个天", unavailable_tools=[]
    )
    assert result.strategy == FallbackStrategy.ASK_USER
    assert result.requires_confirmation is True
    assert result.message  # message 字段保持原语义
    # 结构化问题: 1 题 single_select, 4 个既有选项 label
    assert result.questions is not None, "ASK_USER 结果必须携带结构化 questions"
    assert len(result.questions) == 1
    q = result.questions[0]
    assert q["question"] == PROMPT_TEXT
    assert q["question_type"] == "single_select"
    assert [opt["label"] for opt in q["options"]] == OPTION_LABELS
    assert all(opt["description"] == "" for opt in q["options"])
    # 无回调 → 未询问 → 回答为空, 不崩溃
    assert result.user_answer is None


async def test_instance_callback_invoked_once_and_answer_recorded():
    calls = []

    async def cb(prompt, options):
        calls.append((prompt, list(options)))
        return OPTION_LABELS[2]

    h = FallbackHandler(ask_user_callback=cb)
    result = await h.handle_all_unavailable(
        user_message="随便聊个天", unavailable_tools=[]
    )
    assert len(calls) == 1, "回调必须恰好被调用一次"
    prompt, opts = calls[0]
    assert prompt == PROMPT_TEXT
    assert opts == OPTION_LABELS
    assert result.user_answer == "您提供更多信息"
    assert result.questions is not None  # 结构化问题仍随结果返回


async def test_param_callback_overrides_and_return_none_stays_none():
    """handle_all_unavailable 参数回调优先于实例回调; 返回 None 原样记录。"""

    async def param_cb(prompt, options):
        return None

    async def inst_cb(prompt, options):
        return OPTION_LABELS[0]

    h = FallbackHandler(ask_user_callback=inst_cb)
    result = await h.handle_all_unavailable(
        user_message="随便聊个天", unavailable_tools=[], ask_user_callback=param_cb
    )
    assert result.user_answer is None


def test_singleton_accepts_instance_level_callback():
    """CLI 注入点: get_fallback_handler().ask_user_callback = cb 属性可写。"""
    handler = get_fallback_handler()
    assert hasattr(handler, "ask_user_callback")
    handler.ask_user_callback = None  # 测试宇宙内不留残留
