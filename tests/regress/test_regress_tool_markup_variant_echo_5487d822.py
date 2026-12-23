"""回归守卫: 工具协议「回声」变体不许泄进「完整答复」(2026-12-15 现场 5487d822)。

现场: agnes 系模型第三次把工具协议记号写成文本 (前两次 b96676a9 是
<function_calls>/<invoke> 形态, 这次换了新形态) —— 它把计划脚手架
(「目标: …」+ [计划执行]/[计划修订·硬流程]/[收尾契约]) 包进一段**伪造的
update_goal 成功结果**里, 作为整轮唯一输出:

    <tool_result>
    <output name="update_goal">
    <output>
    <status>ok</status>
    <goal>目标: …[计划修订 v1: …]</goal>
    </output>
    </output>
    </tool_result>

0 个工具调用 → 轮末被当「完整答复」收下 (completed_with_answer)。
Fix A 的 blocklist (<function_calls/<invoke/<output><name>) 全不命中 → 门没催改。

治本两层 (都在 tool_parser.py, 门控 react_core._tool_markup_gate 已调用
has_tool_call_markup, 无需再动门控):
  ① blocklist 补 <tool_result> / <output name= 属性形态;
  ② 通用结构判定: 答复以机器标签开头 + 含 ≥2 个不同工具协议族标签
     → 判为疑似工具协议回声 (抓住 blocklist 枚举不完的变体)。
保守红线: 只拦「以机器标签开头」的答复, 合法 HTML/Markdown 不误杀。
"""
import os

from core.multi_agent_v2.agents import react_core
from core.multi_agent_v2.agents.tool_parser import (
    has_tool_call_markup,
    parse_tool_calls,
)
from core.multi_agent_v2.agents.react_core import (
    _TOOL_MARKUP_MAX_NUDGES,
    _tool_markup_gate,
)

# ── 5487d822 现场原文 (thinking 表 id=4055 / messages 末行, 缩略但同形) ──
# 闭标签在传输层可能被截断, 运行期拼接 (与 Fix A 守卫同一套防截断手法)。
_C_TR = "</" + "tool_result>"
_C_GOAL = "</" + "goal>"
_C_STATUS = "</" + "status>"

_SAMPLE_5487D822 = (
    "<tool_result>\n"
    '<output name="update_goal">\n'
    "<output>\n"
    "<status>ok" + _C_STATUS + "\n"
    "<goal>\n"
    "目标: 那你打算怎么把它完全打开呢？当前是因为什么原因打不开呢？\n\n"
    "[计划执行] 上述任务已完成规划并经用户批准, 照下面已批准的计划执行, "
    "不要从头重新规划。\n"
    "[计划修订·硬流程] 执行中一旦发现计划与现场事实不符, 禁止静默重建 todo / "
    "偷偷换清单。\n"
    "[收尾契约] 收尾声明必须满足完成契约。\n"
    "[计划修订 v1: 原计划第 2 步假设 Colima 正在运行, 现场事实是 Colima "
    "未启动]</" + "goal>\n"
    "</output>\n"
    "</output>\n"
    + _C_TR
)

# 旧 b96676a9 形态 (回归: blocklist 改动后老记号仍要命中)
_SAMPLE_B966 = (
    "<function_calls>\n"
    "<invoke>/Users/Admin/Desktop/oil-pipe"
    "</invoke>\n"
    "</function_calls>"
)


# ── 层① blocklist 补新变体 ─────────────────────────────────────────────

def test_variant_tool_result_blocklisted():
    assert has_tool_call_markup(_SAMPLE_5487D822)


def test_variant_output_attr_form_blocklisted():
    assert has_tool_call_markup('<output name="update_goal">')


def test_legacy_blocklist_still_hits():
    assert has_tool_call_markup(_SAMPLE_B966)
    assert has_tool_call_markup('<output><name>read_file</name></output>')


# ── 层② 通用结构判定 (治本: 抓枚举不完的变体) ─────────────────────────

def test_generic_echo_new_variant():
    # <tool> 开头 + 多个不同协议族标签 → 回声嫌疑 (无任何一项在 blocklist)
    text = "<tool>\n<result>ok</result>\n<status>done</status>\n</tool>"
    assert has_tool_call_markup(text)


def test_generic_single_family_tag_not_fired():
    # 只有 1 个协议族标签 → 保守不拦 (宁缺勿误杀)
    assert not has_tool_call_markup("<status>ok</status>")


def test_generic_html_answer_not_killed():
    html = ("<html><head><title>x</title></head>"
            "<body><div>hi</div></body></html>")
    assert not has_tool_call_markup(html)


def test_generic_markdown_answer_with_tag_not_killed():
    text = "计划如下:\n\n```xml\n<output><name>x</name></output>\n```\n"
    # 注意: 正文中段出现的 <output><name> 会被 blocklist 命中 —— 这是
    # 「答复里出现了记号」本意该拦, 所以此例改验「以非标签开头」的通用层
    # 不误杀由 test_generic_markdown_prose_head 覆盖。
    assert has_tool_call_markup(text)  # blocklist 命中, 符合预期


def test_generic_markdown_prose_head_not_killed():
    # 自然语言开头 + 协议族标签 ≤1 → 通用层不拦
    text = "结论: 端口 8080 已被 java 进程占用, 建议先停掉旧进程。"
    assert not has_tool_call_markup(text)


def test_generic_cjk_tag_not_killed():
    assert not has_tool_call_markup("<目标>打开前后端</目标>")


def test_plain_prose_unaffected():
    assert not has_tool_call_markup("普通文字答案, 无任何记号。")
    assert not has_tool_call_markup("")


# ── 解析器对变体保持沉默 (不臆造调用, 交给轮末门) ────────────────────

def test_parser_silent_on_variant_echo():
    assert parse_tool_calls(_SAMPLE_5487D822) == []


# ── 门控语义: 新变体进 retry→accept 序列 ─────────────────────────────

class _FakeCtx:
    def __init__(self):
        self._tool_markup_nudges = 0
        self._tool_markup_accepted_unparsed = False


def test_gate_variant_retries_until_budget_then_accepts():
    ctx = _FakeCtx()
    assert _tool_markup_gate(ctx, _SAMPLE_5487D822) == "retry"
    assert ctx._tool_markup_nudges == 1
    assert _tool_markup_gate(ctx, _SAMPLE_5487D822) == "retry"
    assert ctx._tool_markup_nudges == _TOOL_MARKUP_MAX_NUDGES
    assert _tool_markup_gate(ctx, _SAMPLE_5487D822) == "accept"
    assert ctx._tool_markup_accepted_unparsed is True


def test_gate_generic_variant_retried():
    ctx = _FakeCtx()
    text = "<tool>\n<result>ok</result>\n<status>done</status>\n</tool>"
    assert _tool_markup_gate(ctx, text) == "retry"
    assert ctx._tool_markup_nudges == 1


def test_gate_plain_text_none():
    ctx = _FakeCtx()
    assert _tool_markup_gate(ctx, "正常文字答案") == "none"
    assert ctx._tool_markup_nudges == 0
    assert not ctx._tool_markup_accepted_unparsed


# ── 源码结构守卫: 通用判定必须在检测器单一来源里, 门控照旧只调它 ─────

def _tool_parser_source() -> str:
    from core.multi_agent_v2.agents import tool_parser
    with open(os.path.join(os.path.dirname(tool_parser.__file__), "tool_parser.py"),
              encoding="utf-8") as f:
        return f.read()


def test_source_generic_predicate_single_source():
    src = _tool_parser_source()
    # 通用判定在 tool_parser (门控不改), 且 has_tool_call_markup 必须并入它
    assert "_is_tool_protocol_echo" in src
    fn = src.index("def has_tool_call_markup")
    fn_end = src.index("\n\ndef ", fn) if "\n\ndef " in src[fn + 1:] else len(src)
    assert "_is_tool_protocol_echo(text)" in src[fn:fn_end]


def test_source_gate_still_calls_detector():
    with open(os.path.join(os.path.dirname(react_core.__file__), "react_core.py"),
              encoding="utf-8") as f:
        src = f.read()
    assert "_tool_markup_gate(ctx, reply" in src
    assert "has_tool_call_markup" in src

