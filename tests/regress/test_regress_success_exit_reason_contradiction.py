"""回归: run_react 返回 dict 的 success 与 exit_reason 矛盾 (决策点 A1)。

根因: react_core.py 返回块 `"success": bool(ctx.final_answer)` 只看答案文本不看
收尾裁决 — idle_round_limit / data_reference_missing 等失败类收尾常带总结性
final_answer, 被判 success=True, 下游 (spawn/api/cli) 把中断当成功。
修复位置: core/multi_agent_v2/agents/react_core.py — 模块级
_FAILURE_EXIT_REASONS + _result_success(final_answer, exit_reason), 返回块
exit_reason 只算一次, "success" 走该 helper。

守卫目标:
  1) helper 对 8 组 (答案, 收尾) 组合给出正确布尔 (失败类收尾 → False,
     完成类 → True, 无答案 → False, middleware_kill* 前缀 → False)
  2) AST: run_react 返回 dict 的 "success" 值是对 _result_success 的调用
     (不是裸 bool(ctx.final_answer)) — 防"只定义 helper 不接线"
"""
import ast
from pathlib import Path

from core.multi_agent_v2.agents import react_core as rc

_SRC_PATH = Path("core/multi_agent_v2/agents/react_core.py")

_CASES = [
    # (final_answer, exit_reason, expected)
    ("answer", "idle_round_limit", False),
    ("answer", "completed_with_answer", True),
    ("", "completed_with_answer", False),
    ("answer", "data_reference_missing", False),
    ("answer", "middleware_kill_llm_timeout", False),
    ("answer", "round_limit", False),
    ("answer", "subagent_deliverable_complete", True),
    ("answer", "deliverable_complete", True),
]


def test_result_success_failure_exit_reasons():
    """失败类 exit_reason 即使 final_answer 非空也必须 success=False。"""
    fn = rc._result_success  # 修复前 AttributeError → 红
    for final_answer, exit_reason, expected in _CASES:
        got = fn(final_answer, exit_reason)
        assert got is expected, (
            f"_result_success({final_answer!r}, {exit_reason!r}) "
            f"应为 {expected}, 实际 {got}"
        )


def test_return_dict_success_calls_helper():
    """AST: 返回块 "success" 必须是对 _result_success(...) 的调用。

    修复前该值是 bool(ctx.final_answer) → 与收尾裁决脱钩 → 红。
    """
    tree = ast.parse(_SRC_PATH.read_text(encoding="utf-8"))
    run_react = next(
        n for n in ast.walk(tree)
        if isinstance(n, (ast.AsyncFunctionDef, ast.FunctionDef)) and n.name == "run_react"
    )
    dict_returns = [
        ret.value for ret in ast.walk(run_react)
        if isinstance(ret, ast.Return) and isinstance(ret.value, ast.Dict)
        and any(isinstance(k, ast.Constant) and k.value == "success" for k in ret.value.keys)
    ]
    assert len(dict_returns) == 1, (
        f"run_react 应恰有 1 个带 success 键的 return dict, 实际 {len(dict_returns)}"
    )
    d = dict_returns[0]
    idx = next(
        i for i, k in enumerate(d.keys)
        if isinstance(k, ast.Constant) and k.value == "success"
    )
    val = d.values[idx]
    assert isinstance(val, ast.Call), f"success 值应为函数调用, 实际 {ast.dump(val)}"
    callee = val.func
    name = callee.id if isinstance(callee, ast.Name) else getattr(callee, "attr", "")
    assert name == "_result_success", (
        f"success 必须经 _result_success(exit_reason) 裁决, 实际调用 {name!r}"
    )
