# 回归守卫: 澄清中断携带结构化选项 → CLI 弹选择框 (2026-10-07 P1+P2)
#
# 根因: ClarificationMiddleware 中断后只回纯文本 "需要您的确认:...", CLI 只能
# 自由文本回显, 用户得在文本里手挑编号再打一遍; 结构化选项 (≥2 条编号行) 没有
# 任何通道传到 CLI 层。修复接线:
#   - core/multi_agent_v2/agents/clarification_options.py: parse_numbered_options
#     解析编号选项 (core 零 UI, 禁止 import curses/cli.*)
#   - core/.../middlewares.py ClarificationMiddleware 两个中断点:
#     ctx.clarification_options / ctx.clarification_question
#   - core/.../react_core.py 返回 dict + base/work_agent.py metadata 透传
#   - cli/popups.py select_option (TTY curses radiolist / 非 TTY 编号兜底)
#   - cli/handlers/chat_handler.py 两个 smart 路径消费 + 单轮弹窗守卫
#     (chat_handler.py: handle_smart_request / handle_smart_request_with_history)
#
# 守卫: ① 解析器 ≥2/0/1 条编号行 ② 中断点带出 2 个选项 ③ CLI 消费弹一次、
# 重跑串 "补充信息：<label>"、二次结果带选项也不再弹 ④ 取消不重跑 ⑤ 文本兜底
# ⑥ select_option 非 TTY 编号输入 / EOF → None

import io
import sys
import unittest.mock as mock

import pytest


# ── ① 解析器 ────────────────────────────────────────────────────────────────

def test_parser_two_numbered_lines_yields_question_and_options():
    """富文本含 2 条编号行 → (question, 2 options); label 为原始编号行文本。"""
    from core.multi_agent_v2.agents.clarification_options import parse_numbered_options

    text = (
        "需要您的确认：\n\n请确认要执行哪种方式，我再继续：\n"
        "1. 只读分析，不改任何文件\n"
        "2. 直接修改代码并提交"
    )
    question, options = parse_numbered_options(text)

    # question = 首条编号行之前的文本, 去掉 "需要您的确认：" 前缀
    assert "需要您的确认" not in question
    assert "请确认要执行哪种方式" in question
    # 2 条编号行 → 2 个选项, 保序, label 带原始编号 (弹窗/兜底列表靠它编号)
    assert len(options) == 2
    assert options[0]["label"] == "1. 只读分析，不改任何文件"
    assert options[1]["label"] == "2. 直接修改代码并提交"
    assert options[0]["description"] == ""


def test_parser_fewer_than_two_numbered_lines_yields_empty_options():
    """0 条 / 1 条编号行 → options=[] (不足 2 项不值得弹窗), 且不丢原文。"""
    from core.multi_agent_v2.agents.clarification_options import parse_numbered_options

    # 0 条
    q0, opts0 = parse_numbered_options("没有编号行的纯文本回复，只有问号吗？真的吗？")
    assert opts0 == []
    assert q0  # 原文作为 question 返回, 消费方自行截断

    # 1 条 (单条不弹窗, 避免打断)
    q1, opts1 = parse_numbered_options("请选择:\n1. 只有孤零零的一条")
    assert opts1 == []
    assert "请选择" in q1


def test_parser_alias_reexported_by_cli_popups():
    """cli/popups.py 再导出 parse_clarified_options, 结果与 core 解析器一致 (cli→core 单向)。"""
    from cli.popups import parse_clarified_options
    from core.multi_agent_v2.agents.clarification_options import parse_numbered_options

    text = "选哪个?\n1. 方案 A\n2. 方案 B"
    assert parse_clarified_options(text) == parse_numbered_options(text)


# ── ② 中断点带出结构化选项 ──────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_clarification_middleware_attaches_structured_options():
    """ClarificationMiddleware 中断时把 ≥2 条编号行解析进 ctx.clarification_*。"""
    from core.multi_agent_v2.agents.middleware import RunContext
    from core.multi_agent_v2.agents.middlewares import ClarificationMiddleware

    reply = (
        "[CLARIFICATION] 这段回复故意超过 50 字以通过快速路径阈值，"
        "并且包含结构化编号选项，中断前必须解析出来交给 CLI 弹窗：\n"
        "1. 分析当前项目架构\n"
        "2. 只看最近一次提交的改动"
    )
    assert len(reply) >= 50

    ctx = RunContext(task_description="test", max_iterations=10)
    ctx.final_answer = reply
    mw = ClarificationMiddleware()
    hook = await mw.on_plan_check(ctx)

    assert ctx.interrupted is True, "[CLARIFICATION] 命中必须中断"
    assert hook is not None and hook.jump_to == "end"
    # final_answer 前缀保持 react_core.py 依赖的 "需要您的确认："
    assert ctx.final_answer.startswith("需要您的确认：")
    # 结构化选项已挂上 ctx (核心红线: 只挂数据, 不 import 任何 UI)
    opts = getattr(ctx, "clarification_options", None)
    question = getattr(ctx, "clarification_question", None)
    assert opts is not None and len(opts) == 2, f"应带出 2 个选项, got {opts!r}"
    assert opts[0]["label"] == "1. 分析当前项目架构"
    assert opts[1]["label"] == "2. 只看最近一次提交的改动"
    assert isinstance(question, str) and "CLARIFICATION" in question


@pytest.mark.asyncio
async def test_clarification_middleware_no_options_leaves_attrs_unset():
    """无 ≥2 条编号行的澄清中断不设置 clarification_* 属性 (消费方 getattr 安全)。"""
    from core.multi_agent_v2.agents.middleware import RunContext
    from core.multi_agent_v2.agents.middlewares import ClarificationMiddleware

    reply = "[CLARIFICATION] 请问您是要分析项目 A 还是项目 B？请告诉我方向吧，这个决定很重要。"
    assert len(reply) >= 50
    ctx = RunContext(task_description="test", max_iterations=10)
    ctx.final_answer = reply
    await ClarificationMiddleware().on_plan_check(ctx)

    assert ctx.interrupted is True
    assert getattr(ctx, "clarification_options", None) is None


# ── ③ CLI 消费: 弹一次 → 补充信息重跑 → 单轮守卫 ─────────────────────────────

class _FakeResult:
    """带澄清选项的 ActionResult 替身 (只用 CLI 消费面: success/output/metadata)。"""

    def __init__(self, output, metadata=None, success=True):
        self.success = success
        self.output = output
        self.error = None
        self.metadata = metadata if metadata is not None else {}


class _RecordingAgent:
    """WorkAgent 替身: 记录每次 execute 的 description, 不打真 LLM。"""

    executed: list = []

    def __init__(self, *args, **kwargs):
        self.user_id = ""

    async def execute(self, task):
        _RecordingAgent.executed.append(task.description)
        return _FakeResult(
            output="需要您的确认：\n\n请选择执行方式：\n1. 只读分析\n2. 直接修改代码",
            metadata={
                "clarification_options": [
                    {"label": "1. 只读分析", "description": ""},
                    {"label": "2. 直接修改代码", "description": ""},
                ],
                "clarification_question": "请选择执行方式",
            },
        )


async def test_smart_request_pops_once_and_reruns_with_selection(monkeypatch):
    """metadata 携带选项 → 弹一次, 选中项拼 "补充信息：<label>" 重跑; 二次结果带选项不再弹。"""
    import cli.handlers.chat_handler as ch
    from cli.handlers.chat_handler import ChatHandler

    cli = mock.Mock()
    cli.chat_history = []
    cli.session_id = "regress01"
    h = ChatHandler(cli)

    _RecordingAgent.executed = []
    monkeypatch.setattr(
        "core.multi_agent_v2.agents.base.work_agent.WorkAgent", _RecordingAgent)

    pop_calls = []

    async def fake_select(question, options, *, header="", **_kw):
        pop_calls.append((question, options))
        return options[1]["label"]  # 选第 2 项

    monkeypatch.setattr(ch, "select_option", fake_select)

    await h.handle_smart_request("帮我优化这个模块")

    # 重跑一次, 串上 "补充信息：<选中label>"
    assert _RecordingAgent.executed == [
        "帮我优化这个模块",
        "帮我优化这个模块。补充信息：2. 直接修改代码",
    ], _RecordingAgent.executed
    # 弹窗只发生 1 次 — 第二次 fake-result 仍带选项, 单轮守卫拦下
    assert len(pop_calls) == 1, f"单轮守卫失效, 弹了 {len(pop_calls)} 次"
    question, options = pop_calls[0]
    assert question == "请选择执行方式"
    assert len(options) == 2


async def test_smart_request_cancel_falls_back_to_plain_text(monkeypatch):
    """取消 (sel=None) → 不重跑, 走原有纯文本显示路径 (行为不回退)。"""
    import cli.handlers.chat_handler as ch
    from cli.handlers.chat_handler import ChatHandler

    cli = mock.Mock()
    cli.chat_history = []
    cli.session_id = "regress02"
    h = ChatHandler(cli)

    _RecordingAgent.executed = []
    monkeypatch.setattr(
        "core.multi_agent_v2.agents.base.work_agent.WorkAgent", _RecordingAgent)

    pop_calls = []

    async def fake_select_cancel(question, options, *, header="", **_kw):
        pop_calls.append(options)
        return None  # 取消

    monkeypatch.setattr(ch, "select_option", fake_select_cancel)

    await h.handle_smart_request("帮我优化这个模块")

    assert len(pop_calls) == 1
    # 取消 → 只执行一次, 不重跑
    assert _RecordingAgent.executed == ["帮我优化这个模块"]


async def test_smart_request_text_fallback_parses_options_from_output(monkeypatch):
    """metadata 缺失但 output 以 "需要您的确认" 开头 → 文本兜底解析出选项并弹窗。"""
    import cli.handlers.chat_handler as ch
    from cli.handlers.chat_handler import ChatHandler

    cli = mock.Mock()
    cli.chat_history = []
    cli.session_id = "regress03"
    h = ChatHandler(cli)

    executed = []

    class _TextOnlyAgent:
        def __init__(self, *args, **kwargs):
            self.user_id = ""

        async def execute(self, task):
            executed.append(task.description)
            if len(executed) == 1:
                # 老路径: 没有 metadata 选项, 只有纯文本澄清回复
                return _FakeResult(
                    output="需要您的确认：\n\n请选择：\n1. 方案 A\n2. 方案 B",
                    metadata={},
                )
            return _FakeResult(output="已按补充信息执行完毕", metadata={})

    monkeypatch.setattr(
        "core.multi_agent_v2.agents.base.work_agent.WorkAgent", _TextOnlyAgent)

    pop_calls = []

    async def fake_select(question, options, *, header="", **_kw):
        pop_calls.append((question, options))
        return options[0]["label"]

    monkeypatch.setattr(ch, "select_option", fake_select)

    await h.handle_smart_request("做个对比实验")

    assert len(pop_calls) == 1
    question, options = pop_calls[0]
    assert "请选择" in question
    assert len(options) == 2
    assert executed[-1] == "做个对比实验。补充信息：1. 方案 A"


async def test_smart_request_with_history_pops_once_and_reruns(monkeypatch):
    """with_history 路径同样弹一次并自递归重跑 (与 handle_smart_request 同一守卫契约)。"""
    import cli.handlers.chat_handler as ch
    from cli.handlers.chat_handler import ChatHandler

    cli = mock.Mock()
    cli.chat_history = []
    cli.session_id = "regress04"
    h = ChatHandler(cli)

    _RecordingAgent.executed = []
    monkeypatch.setattr(
        "core.multi_agent_v2.agents.base.work_agent.WorkAgent", _RecordingAgent)

    # 中间件记忆/反馈提取是旁路副作用, 与弹窗契约无关 — 打桩让外层 except 吞掉
    import core.memory.memory_middleware as mm
    monkeypatch.setattr(
        mm, "get_memory_middleware",
        lambda: (_ for _ in ()).throw(RuntimeError("stubbed out")))

    pop_calls = []

    async def fake_select(question, options, *, header="", **_kw):
        pop_calls.append(options)
        return options[1]["label"]

    monkeypatch.setattr(ch, "select_option", fake_select)

    await h.handle_smart_request_with_history("分析最近的改动")

    assert _RecordingAgent.executed == [
        "分析最近的改动",
        "分析最近的改动。补充信息：2. 直接修改代码",
    ], _RecordingAgent.executed
    assert len(pop_calls) == 1


# ── ④ select_option 非 TTY 编号兜底 ─────────────────────────────────────────

def test_select_option_non_tty_reads_number(monkeypatch):
    """非 TTY: 打印编号列表, 输入 "2" → 第 2 项 label; 越界输入 → None。"""
    import cli.colors as colors
    import cli.popups as popups

    monkeypatch.setattr(sys, "stdin", io.StringIO(""))   # isatty() -> False
    monkeypatch.setattr(sys, "stdout", io.StringIO())    # isatty() -> False, 可写

    class _StubConsole:
        def __init__(self, reply):
            self._reply = reply
            self.prompts = []

        def print(self, *args, **kwargs):
            pass

        def input(self, prompt=""):
            self.prompts.append(prompt)
            if isinstance(self._reply, Exception):
                raise self._reply
            return self._reply

    options = ["1. 只读分析", "2. 直接修改代码"]

    stub = _StubConsole("2")
    monkeypatch.setattr(colors, "_console", stub)
    sel = popups.select_option  # 契约: async
    import asyncio
    result = asyncio.run(sel("请选择执行方式", options))
    # P0-3: 返回值升级为 PickedOption — str(result) == 老 label 字符串 (红线③),
    # 直接 == 老 label 的断言迁移为 str(result) (老调用 f"补充信息：{sel}" 零改)
    assert str(result) == "2. 直接修改代码"
    assert stub.prompts, "非 TTY 路径必须通过 _console.input 读编号"

    # 越界 → None
    monkeypatch.setattr(colors, "_console", _StubConsole("9"))
    assert asyncio.run(sel("请选择执行方式", options)) is None

    # 非数字 → None
    monkeypatch.setattr(colors, "_console", _StubConsole("甲"))
    assert asyncio.run(sel("请选择执行方式", options)) is None


def test_select_option_eof_returns_none(monkeypatch):
    """EOF/KeyboardInterrupt → None (管道/无交互场景不挂死)。"""
    import asyncio

    import cli.colors as colors
    import cli.popups as popups

    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    monkeypatch.setattr(sys, "stdout", io.StringIO())

    class _EOFC:
        def print(self, *args, **kwargs):
            pass

        def input(self, prompt=""):
            raise EOFError

    monkeypatch.setattr(colors, "_console", _EOFC())
    assert asyncio.run(popups.select_option("请选择", ["1. A", "2. B"])) is None
