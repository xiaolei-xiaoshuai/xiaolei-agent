"""回归守卫: 工具调用 XML 记号不许泄进「完整答复」(2026-12-14 现场 b96676a9)。

现场: Agnes 网关模型把工具调用写成 XML 文本塞进 content
(<function_calls>/<invoke> 与 <output><name>…</name><args>…</args>),
旧 parse_tool_calls 只认 4 种 JSON 形态 → 0 个调用解析出来 → 原始记号被当
「纯文本回复」在轮末收下 (completed_with_answer), 用户看到「完整答复」是一整段
<function_calls> 记号、零动作 —— 就是「中间回你一段话然后不执行任务」。

两层修:
  ① tool_parser.parse_tool_calls 新增 XML 形态解析 (尝试5): 成形 XML 调用真执行;
  ② react_core 轮末拒收: 退化记号 (无工具名) 不许当最终答案, 有界催改 2 次,
     用尽放行并打 _tool_markup_accepted_unparsed 标记 (宁缺勿误杀)。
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

# ── 现场记号原文 (b96676a9 TUI 实录) ──
_XML_OUTPUT_SAMPLE = (
    "我先读一下任务文件。\n"
    '<output><name>read_file</name>'
    '<args>{"path": "/Users/Admin/.xiaolei/runs/b96676a9/task.md"}</args>'
    "</output>"
)

# 闭标签在传输层会被截断/吞 (2026-12-15 实测), 改用运行期拼接构造,
# 拼接结果与字面量完全一致, parse_tool_calls 看到的就是真 XML。
_C_INVOKE = "</" + "invoke>"
_C_PARAM = "</" + "parameter>"
_C_FN = "</" + "function_calls>"

_XML_INVOKE_SAMPLE = (
    "<function_calls>\n"
    '<invoke name="execute_shell">'
    '<parameter name="command">echo done'
    + _C_PARAM + _C_INVOKE + "\n"
    '<invoke name="read_file"><parameter name="path">/tmp/a.txt'
    + _C_PARAM + _C_INVOKE + "\n"
    + _C_FN
)
_XML_DEGRADED_SAMPLE = (
    "<function_calls>\n"
    "<invoke>/Users/Admin/.xiaolei/runs/b96676a9/task.md"
    + _C_INVOKE + "\n"
    + _C_FN
)


# ── 层① tool_parser: XML 形态解析 (尝试5) ──────────────────────────────

def test_parse_xml_output_form():
    calls = parse_tool_calls(_XML_OUTPUT_SAMPLE)
    assert len(calls) == 1
    fn = calls[0]["function"]
    assert fn["name"] == "read_file"
    assert fn["arguments"] == {"path": "/Users/Admin/.xiaolei/runs/b96676a9/task.md"}


def test_parse_xml_output_form_no_args():
    calls = parse_tool_calls("<output><name>update_goal</name></output>")
    assert len(calls) == 1
    assert calls[0]["function"]["name"] == "update_goal"
    assert calls[0]["function"]["arguments"] == {}


def test_parse_xml_invoke_form_multiple():
    calls = parse_tool_calls(_XML_INVOKE_SAMPLE)
    assert [c["function"]["name"] for c in calls] == ["execute_shell", "read_file"]
    assert calls[0]["function"]["arguments"] == {"command": "echo done"}
    assert calls[1]["function"]["arguments"] == {"path": "/tmp/a.txt"}


def test_parse_xml_invoke_param_json_coercion():
    text = (
        "<function_calls>"
        '<invoke name="execute_shell"><parameter name="command">echo done'
        + _C_PARAM
        + '<parameter name="timeout">60'
        + _C_PARAM
        + _C_INVOKE
        + _C_FN
    )
    calls = parse_tool_calls(text)
    assert len(calls) == 1
    args = calls[0]["function"]["arguments"]
    assert args["timeout"] == 60
    assert args["command"] == "echo done"


def test_parse_degraded_xml_yields_no_calls():
    # <invoke> 无 name 属性 (退化记号) → 解析器保持沉默,
    # 交给 react_core._tool_markup_gate 轮末拒收处理。
    assert parse_tool_calls(_XML_DEGRADED_SAMPLE) == []


def test_parse_plain_prose_unaffected():
    assert parse_tool_calls("这就是普通的文字回复，没有任何记号。") == []


def test_parse_json_forms_unaffected():
    text = (
        '{"choices":[{"message":{"tool_calls":['
        '{"type":"function","function":{"name":"read_file",'
        '"arguments":"{\\"path\\":\\"/tmp/x\\"}"}}]}}]'
    )
    calls = parse_tool_calls(text)
    assert len(calls) == 1
    assert calls[0]["function"]["name"] == "read_file"


# ── 检测器: has_tool_call_markup ───────────────────────────────────────

def test_markup_detector_positive_forms():
    assert has_tool_call_markup(_XML_OUTPUT_SAMPLE)
    assert has_tool_call_markup(_XML_INVOKE_SAMPLE)
    assert has_tool_call_markup(_XML_DEGRADED_SAMPLE)


def test_markup_detector_negative_prose():
    assert not has_tool_call_markup("普通文字，调用 read_file 工具读文件。")
    assert not has_tool_call_markup('JSON 形态 {"type":"function","name":"read_file"}')
    assert not has_tool_call_markup("")


# ── 层② react_core._tool_markup_gate: 有界催改 ─────────────────────────

class _FakeCtx:
    def __init__(self):
        self._tool_markup_nudges = 0
        self._tool_markup_accepted_unparsed = False


def test_gate_plain_text_none():
    ctx = _FakeCtx()
    assert _tool_markup_gate(ctx, "正常文字答案") == "none"
    assert ctx._tool_markup_nudges == 0
    assert not ctx._tool_markup_accepted_unparsed


def test_gate_markup_retries_until_budget_then_accepts():
    ctx = _FakeCtx()
    assert _tool_markup_gate(ctx, _XML_DEGRADED_SAMPLE) == "retry"
    assert ctx._tool_markup_nudges == 1
    assert _tool_markup_gate(ctx, _XML_DEGRADED_SAMPLE) == "retry"
    assert ctx._tool_markup_nudges == _TOOL_MARKUP_MAX_NUDGES
    assert _tool_markup_gate(ctx, _XML_DEGRADED_SAMPLE) == "accept"
    assert ctx._tool_markup_accepted_unparsed is True
    assert ctx._tool_markup_nudges == _TOOL_MARKUP_MAX_NUDGES


def test_gate_no_retry_flag_accepts_immediately():
    ctx = _FakeCtx()
    assert _tool_markup_gate(ctx, _XML_DEGRADED_SAMPLE, can_retry=False) == "accept"
    assert ctx._tool_markup_accepted_unparsed is True


def test_budget_is_two():
    assert _TOOL_MARKUP_MAX_NUDGES == 2


# ── 接线源码守卫: 门必须真挂在纯文本路径上 ─────────────────────────────

def _react_core_source() -> str:
    with open(os.path.join(os.path.dirname(react_core.__file__), "react_core.py"), encoding="utf-8") as f:
        return f.read()


def test_wiring_gate_after_parse_in_pure_text_path():
    src = _react_core_source()
    parse_site = src.index("tool_calls = parse_tool_calls(reply)")
    gate_site = src.index("_tool_markup_gate(ctx, reply")
    assert parse_site < gate_site
    # 催改分支必须真的重发 LLM (continue 回 attempt 循环头)
    assert "continue" in src[gate_site : gate_site + 1200]


def test_wiring_subagent_deliverable_exit_excludes_tagged():
    src = _react_core_source()
    exit_site = src.index('ctx.exit_reason = "subagent_deliverable_complete"')
    seg = src[max(0, exit_site - 3000) : exit_site]
    assert "_tool_markup_accepted_unparsed" in seg


def test_wiring_imports_detector():
    src = _react_core_source()
    assert any(
        "has_tool_call_markup" in line and "tool_parser" in line for line in src.splitlines()
    )
