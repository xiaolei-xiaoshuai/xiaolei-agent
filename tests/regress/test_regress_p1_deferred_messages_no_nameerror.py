"""回归守卫: P1 丢弃反馈的延迟观察队列不得跨方法引用兄弟方法的局部变量。

## 现场 (2026-11-29 ARC-hard 重测, 16_arc-hard-af22c60d)

clean-state 基准重测中, 16 题 81.5s 被强停, 日志:
「任务未按预期收尾: LLM 调用失败: name '_deferred_tool_messages' is not defined」。

根因: react_core.py 的 P1 诊断块(工具被 _data_fetched 隐藏后 LLM 惯性再调)
在 `on_llm_invoke` 里 append 局部 `_deferred_tool_messages` — 但该局部只在
**兄弟方法** `on_tool_invoke` 里初始化(不在嵌套闭包里) → on_llm_invoke 内
引用必 NameError → 被外层捕获成 llm_error → 整轮强停, 任务永远到不了写答案。
触发条件: 本轮 LLM 调用的工具里混有已被隐藏的工具(长任务里很常见)
且 `ctx._fi_consumed` 为 False。

## 钉住的行为

1. `RunContext` 声明 `_deferred_tool_messages` 字段(跨方法通道的类型锚点)。
2. react_core.py 里**每一处**不带下划线路径的裸名引用
   (`_deferred_tool_messages =` / `.append`) 必须落在 `on_tool_invoke`
   方法体范围内(该局部唯一定义处); `on_llm_invoke` 一律走
   `ctx._deferred_tool_messages`(getattr 哨兵 + 赋值)。
3. on_tool_invoke 开头必须**排空合并** ctx 队列(本地 = ctx 队列快照 +
   清 ctx), 保证 P1 观察不会在下次调用时泄漏串轮。
4. 延迟消息入历史的 extend 块**只允许一段**(旧代码有合并疤痕:
   两段完全相同的 extend → 观察被注入历史两次)。

修复方式: P1 块入 ctx 队列(on_llm_invoke 侧), on_tool_invoke 开头排空
进本地队列, 与工具执行段追加一起, 在整批 tool 消息之后入历史。
"""

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
import sys

sys.path.insert(0, str(REPO_ROOT))

from core.multi_agent_v2.agents.middleware import RunContext  # noqa: E402

REACT_CORE = REPO_ROOT / "core" / "multi_agent_v2" / "agents" / "react_core.py"


def _src():
    return REACT_CORE.read_text(encoding="utf-8")


def _method_span(src_lines, method_name, start_after=()):
    """找 4 空格缩进的 `async def <method_name>(self` 行, 返回 (起, 止) 行号(1-based)。
    止 = 下一个 4 空格 def / class 行 - 1。"""
    def_re = re.compile(r"^    (async def|def) ")
    target = re.compile(rf"^    (async )?def {method_name}\(self")
    start = None
    for i, l in enumerate(src_lines, 1):
        if target.match(l):
            start = i
            break
    assert start, f"找不到方法 {method_name}"
    end = len(src_lines)
    for i in range(start + 1, len(src_lines) + 1):
        if def_re.match(src_lines[i - 1]):
            end = i - 1
            break
    return start, end


def test_runcontext_declares_deferred_queue_field():
    """跨方法通道必须有类型锚点(数据类字段), 否则 ctx 动态属性无声明。"""
    fields = RunContext.__dataclass_fields__
    assert "_deferred_tool_messages" in fields, (
        "RunContext 必须声明 _deferred_tool_messages 字段 "
        "(P1 观察跨方法通道的类型锚点, 默认 None)"
    )
    assert fields["_deferred_tool_messages"].default is None


def test_bare_refs_only_in_on_tool_invoke():
    """裸名引用(赋值/append)只能在 on_tool_invoke 体内 — 唯一定义该局部的作用域。

    任何别处(尤其 on_llm_invoke)出现裸引用 = 复现 2026-11-29 的
    NameError → llm_error 强停。
    """
    lines = _src().splitlines()
    t_start, t_end = _method_span(lines, "on_tool_invoke")
    l_start, l_end = _method_span(lines, "on_llm_invoke")
    assert l_start < t_start, "方法顺序异常(on_llm_invoke 应在 on_tool_invoke 前)"

    bare = []
    for i, l in enumerate(lines, 1):
        s = l.strip()
        if s.startswith("#"):
            continue
        # 裸名: 行内有 _deferred_tool_messages 且不以 ctx./getattr(ctx 形式出现
        if "_deferred_tool_messages" not in s:
            continue
        if "ctx._deferred_tool_messages" in s or 'getattr(ctx, "_deferred_tool_messages"' in s:
            continue
        bare.append(i)
    assert bare, "on_tool_invoke 里应存在本地 _deferred_tool_messages 引用"
    for i in bare:
        assert t_start <= i <= t_end, (
            f"裸名引用在第 {i} 行, 不在 on_tool_invoke({t_start}-{t_end}) 体内 — "
            "该处运行时必 NameError(兄弟方法局部不可见), 复现 16 题强停"
        )


def test_on_llm_invoke_uses_ctx_channel_with_sentinel():
    """on_llm_invoke 侧 P1 块必须走 ctx 通道: getattr 哨兵判空再建列 + 按内容去重。"""
    lines = _src().splitlines()
    l_start, l_end = _method_span(lines, "on_llm_invoke")
    body = "\n".join(lines[l_start - 1 : l_end])
    assert 'getattr(ctx, "_deferred_tool_messages", None)' in body, (
        "on_llm_invoke P1 块缺失 getattr 哨兵 — 新 RunContext 实例字段默认 None, "
        "必须先判空建列, 否则 None.append 崩"
    )
    assert "ctx._deferred_tool_messages.append" in body, "on_llm_invoke P1 块必须入 ctx 队列"
    assert "m.get(\"content\") == _p1_obs" in body or "_p1_obs" in body, (
        "P1 观察缺少去重锚点(_p1_obs): 重试 attempt 会重复入队同一观察"
    )


def test_on_tool_invoke_drains_ctx_queue_at_start():
    """on_tool_invoke 开头必须排空 ctx 队列并清空, 否则 P1 观察泄漏串到后续轮次。"""
    lines = _src().splitlines()
    t_start, t_end = _method_span(lines, "on_tool_invoke")
    body = "\n".join(lines[t_start - 1 : t_end])
    m = re.search(
        r"_deferred_tool_messages\s*=\s*list\(\s*getattr\(ctx,\s*\"_deferred_tool_messages\",\s*None\)\s*or\s*\[\]\s*\)\s*\n\s*ctx\._deferred_tool_messages\s*=\s*\[\]",
        body,
    )
    assert m, (
        "on_tool_invoke 缺少「排空合并 ctx 队列 + 清空 ctx」的开头模式 — "
        "P1 观察将滞留 ctx, 串到下一轮工具批之后才注入(时序漂移)"
    )
    # 排空必须发生在工具执行段(「# 执行工具调用」注释)之前 — 注意 docstring
    # 「执行工具调用」在方法首行, 必须带 # 锚点才不撞车
    drain_pos = body.find("ctx._deferred_tool_messages = []")
    exec_pos = body.find("# 执行工具调用")
    assert drain_pos != -1 and exec_pos != -1 and drain_pos < exec_pos


def test_extend_block_not_duplicated():
    """延迟消息入历史的 extend 块只允许一段(旧合并疤痕: 两段同款 → 双注入)。"""
    src = _src()
    n = len(
        re.findall(
            r"if tool_calls and _deferred_tool_messages:\s*\n\s*ctx\._conversation_history\.extend\(_deferred_tool_messages\)",
            src,
        )
    )
    assert n == 1, f"extend 块出现 {n} 段(应为 1): 延迟观察被注入历史多次"


if __name__ == "__main__":
    test_runcontext_declares_deferred_queue_field()
    test_bare_refs_only_in_on_tool_invoke()
    test_on_llm_invoke_uses_ctx_channel_with_sentinel()
    test_on_tool_invoke_drains_ctx_queue_at_start()
    test_extend_block_not_duplicated()
    print("all guards passed")
