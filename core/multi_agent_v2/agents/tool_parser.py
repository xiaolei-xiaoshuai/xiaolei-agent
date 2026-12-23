"""工具调用解析 — 从 LLM 文本回复中提取 JSON 工具调用

react_core.py 通过 router.chat() 获取纯文本回复，再用此模块解析出 tool_calls。
如果 LLM 返回了原生 tool_calls（chat_structured），则不需要此解析。
"""

import json
import re
import logging
from typing import List, Dict

from core.multi_agent_v2.tools.json_util import safe_parse_json

logger = logging.getLogger(__name__)

# 2026-12-14 现场 b96676a9: Agnes 网关模型把工具调用写成 XML 记号塞进 content。
# 实见两种成形形态 + 一种退化形态 (守卫 tests/regress/test_regress_tool_call_markup_not_final_answer.py):
#   成形 <output><name>read_file</name><args>{...JSON...}</args></output>
#   退化 <function_calls><invoke>/path/裸body</invoke> — 无工具名, 解析器保持
#     沉默返回空, 由 react_core._tool_markup_gate 轮末拒收兜底。
# 闭标签 (</invoke> 等) 在传输层会被原样吞掉, 源码里用拼接构造; 运行期正则
# 与字面量等价。开标签不受影响。
_INVOKE_CLOSE = "</" + "invoke>"
_PARAM_CLOSE = "</" + "parameter>"

# blocklist: 已知记号 + 2026-12-15 现场 5487d822 新变体
# (<tool_result> 外壳 / <output name=> 属性形态 —— 模型伪造的「工具成功结果」)。
# 变体会一直换形态, blocklist 只堵已知项, 通用结构判定在下面 _is_tool_protocol_echo。
_MARKUP_RE = re.compile(
    r"<function_calls\b|<invoke\b|<output>\s*<name>|<tool_result\b|<output\s+name=",
    re.I,
)
_XML_OUTPUT_RE = re.compile(
    r"""<output>\s*<name>\s*([A-Za-z0-9_\-]+)\s*</name>\s*(?:<args>\s*(.*?)\s*</args>)?\s*</output>""",
    re.S | re.I,
)
_XML_INVOKE_RE = re.compile(
    r"""<invoke\s+name=["']?([A-Za-z0-9_\-]+)["']?\s*>(.*?)"""
    + _INVOKE_CLOSE,
    re.S | re.I,
)
_XML_PARAM_RE = re.compile(
    r"""<parameter\s+name=["']?([A-Za-z0-9_\-]+)["']?\s*>(.*?)"""
    + _PARAM_CLOSE,
    re.S | re.I,
)


# 通用结构判定 (2026-12-15 5487d822 治本): 工具协议标签族。
# 模型伪造「工具调用/结果回声」用的标签名都在这里 —— blocklist 堵不完的
# 变体 (新外壳 <tool>/<result>、<response> 等) 靠结构特征抓:
# ① 答复第一个非空白 token 就是机器标签 (人类答复以自然语言开头);
# ② 全文含 ≥2 个不同的协议族标签 (单标签提及不算回声)。
# 保守红线: <html>/<div> 等合法 HTML、CJK 标签、散文中的单个标签提及都不命中。
_PROTOCOL_TAG_RE = re.compile(r"<([a-z][a-z0-9_]{1,31})(?=[\s>])", re.I)
_PROTOCOL_FAMILY = frozenset((
    "tool", "tool_call", "tool_calls", "tool_result",
    "function", "function_calls", "invoke",
    "output", "name", "args", "parameter", "parameters",
    "status", "goal", "result", "results", "response",
    "error", "errors", "success",
))


def _is_tool_protocol_echo(text: str) -> bool:
    """答复疑似「工具协议回声」: 以协议族机器标签开头 + 含 ≥2 个不同协议族标签。"""
    t = text.lstrip()
    m = _PROTOCOL_TAG_RE.match(t)
    if not m:
        return False
    if m.group(1).lower() not in _PROTOCOL_FAMILY:
        return False
    distinct = {g.lower() for g in _PROTOCOL_TAG_RE.findall(text)} & _PROTOCOL_FAMILY
    return len(distinct) >= 2


def has_tool_call_markup(text: str) -> bool:
    """检测文本里的工具调用 XML 记号 (不管能否解析成调用)。

    react_core 轮末拒收用: parse_tool_calls 返回空但这里命中 →
    退化记号 (无工具名 / 结构残缺), 不许被当「完整答复」收下。

    2026-12-15 治本: blocklist (已知记号, 含 5487d822 新变体) + 通用结构判定
    (_is_tool_protocol_echo, 抓枚举不完的变体)。门控 react_core._tool_markup_gate
    只调本函数, 两层扩展都不需要再动门控。
    """
    if not text:
        return False
    if _MARKUP_RE.search(text):
        return True
    return _is_tool_protocol_echo(text)


def _normalize_tool_calls(calls: list) -> list:
    """统一 arguments 字段为 dict（内部格式）"""
    for tc in calls:
        fn = tc.get("function", {})
        args = fn.get("arguments", "{}")
        if isinstance(args, str):
            fn["arguments"] = safe_parse_json(args)
        elif not isinstance(args, dict):
            fn["arguments"] = {}
    return calls


def parse_tool_calls(text: str) -> List[Dict]:
    """从文本中解析工具调用，返回 tool_calls 列表"""
    if not text:
        return []

    text = text.strip()
    calls = []

    # 尝试1: 整段是 JSON — 处理 chat() 返回的 choices 格式
    if text.startswith("{") or text.startswith("["):
        obj = safe_parse_json(text)
        if obj:
            # chat() 格式: {"choices": [{"message": {"tool_calls": [...]}}]}
            if isinstance(obj, dict) and "choices" in obj:
                for choice in obj["choices"]:
                    msg = choice.get("message", {})
                    tc = msg.get("tool_calls", [])
                    if tc:
                        calls.extend(tc)
                if calls:
                    return _normalize_tool_calls(calls)
            # 直接包含 tool_calls
            if isinstance(obj, dict) and "tool_calls" in obj:
                return _normalize_tool_calls(obj["tool_calls"])
            # 单个工具调用
            if isinstance(obj, dict) and "function" in obj:
                return _normalize_tool_calls([obj])
            # 列表
            if isinstance(obj, list):
                return _normalize_tool_calls(obj)

    # 尝试2: 从 ```json ... ``` 代码块提取
    code_blocks = re.findall(r'```(?:json)?\s*(\{.*?\}|\[.*?])\s*```', text, re.DOTALL)
    for block in code_blocks:
        obj = safe_parse_json(block)
        if isinstance(obj, dict) and "choices" in obj:
            for choice in obj["choices"]:
                msg = choice.get("message", {})
                calls.extend(msg.get("tool_calls", []))
        elif isinstance(obj, dict) and "tool_calls" in obj:
            calls.extend(obj["tool_calls"])
        elif isinstance(obj, dict) and "function" in obj:
            calls.append(obj)
        elif isinstance(obj, list):
            calls.extend(obj)

    if calls:
        return _normalize_tool_calls(calls)

    # 尝试3: 找所有 {"type": "function", "function": {"name": ..., "arguments": ...}} 模式
    pattern = r'\{"type"\s*:\s*"function"\s*,\s*"function"\s*:\s*\{[^{}]*"name"\s*:\s*"[^"]*"[^{}]*\}\s*\}'
    matches = re.finditer(pattern, text, re.DOTALL)
    for m in matches:
        obj = safe_parse_json(m.group())
        if isinstance(obj, dict) and "function" in obj:
            calls.append(obj)

    # 尝试4: 找 "name": "xxx", "arguments": "xxx" 的简单模式
    if not calls:
        name_match = re.search(r'"name"\s*:\s*"(\w+)"', text)
        args_match = re.search(r'"arguments"\s*:\s*(\{[^}]+\}|"[^"]*")', text)
        if name_match:
            fn_name = name_match.group(1)
            args_str = args_match.group(1) if args_match else "{}"
            args = safe_parse_json(args_str)
            calls.append({
                "type": "function",
                "function": {
                    "name": fn_name,
                    "arguments": args,
                }
            })

    # 尝试5 (2026-12-14 现场 b96676a9): XML 记号工具调用。Agnes 网关模型把
    # 调用写成 XML 塞进 content; 成形形态解析成调用, 再过 react_core 的
    # valid-names 过滤 (名字不在工具表 → 丢弃 + nudge), 所以正文里引用的
    # 示例记号不带有效工具名时不会被误执行。
    if not calls:
        for m in _XML_OUTPUT_RE.finditer(text):
            args = safe_parse_json(m.group(2)) if m.group(2) else {}
            if not isinstance(args, dict):
                args = {}
            calls.append(
                {"type": "function", "function": {"name": m.group(1), "arguments": args}}
            )
        for m in _XML_INVOKE_RE.finditer(text):
            args = {}
            for pm in _XML_PARAM_RE.finditer(m.group(2)):
                val = pm.group(2).strip()
                try:
                    val = json.loads(val)
                except (ValueError, TypeError):
                    pass
                args[pm.group(1)] = val
            calls.append(
                {"type": "function", "function": {"name": m.group(1), "arguments": args}}
            )

    if calls:
        logger.debug(f"从文本解析出 {len(calls)} 个工具调用")

    return _normalize_tool_calls(calls)
