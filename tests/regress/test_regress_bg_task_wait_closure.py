"""回归: 后台委派收口 — 主代理派了后台 task 却不 wait_agent 收结果。

根因: 主代理调 task(background=True) 派出后台子代理后, 没有 wait/汇总闭环,
继续自己串行 read_file/execute_shell 重复子代理已覆盖的探查 → 38 分钟超轮被杀,
产物没接住。修复: (1) react_core._force_wait_if_bg_pending — 在 stall guard 的
_prod_guard 分支、idle_round_limit 兜底之前注入 forced_instructions 逼主代理停手
等 wait_agent (注入有界 ≤_BG_WAIT_MAX_INJECTIONS); (2) spawn.task 的 background
分支返回值内嵌 <closure_instructions> XML, 让 LLM 直接看到收口步骤。

修复位置:
  core/multi_agent_v2/agents/react_core.py:
    _force_wait_if_bg_pending(ctx) — 纯函数判定 + 注入 (约 956 行)
    _BG_WAIT_MAX_INJECTIONS = 2 — 注入上限 (约 953 行)
    run_react stall guard 块: _prod_guard 分支、idle_round_limit break 之前调用
  core/multi_agent_v2/agents/subagent/spawn.py:
    task() background 分支 — 返回 dict["output"] 含 <closure_instructions> (约 1382-1407 行)

守卫目标 (RunContext 真实例, 纯函数断言 + spawn mock, hermetic):
  1) 主代理 + 后台 task 未 wait + final_answer 空 → 注入, 文案含 wait_agent/停手
  2) wait_agent 次数 ≥ 后台 task 次数 → 收口正常, 不注入
  3) 子代理 (_is_subagent=True) 即便有后台 task 也豁免
  4) final_answer 非空 (已收尾) → 不注入
  5) 注入有界: 连续 3 次调用 → 前 2 次 True, 第 3 次 False, 计数封顶 _BG_WAIT_MAX_INJECTIONS
  6) 函数本体与 _prod_guard 无关: 非产出型任务 (task_description 无产出关键词) 仍注入
     (_prod_guard 只在挂接点判断, 不在函数内)
  7) spawn.task(background=True) 返回的 output XML 含 <closure_instructions> 且带
     wait_agent/list_agents 指令 (mock spawn_background, 不真起子代理)
  8) 接线断言: stall guard 内 _prod_guard 分支在 idle_round_limit break 之前调用
"""
import asyncio
from pathlib import Path

from core.multi_agent_v2.agents import react_core as rc
from core.multi_agent_v2.agents.middleware import RunContext
from core.multi_agent_v2.agents.subagent import spawn as spawn_mod


def _ctx(bg_tasks=1, waits=0, final_answer="", is_subagent=False,
         task_description="生成一份报告", **over):
    """构造带 task(background=True)/wait_agent 工具流水的 RunContext。

    tool_results 条目结构模仿真实: {"tool_call": {"name", "arguments"}, "success": True}
    """
    tools = [
        {"tool_call": {"name": "task", "arguments": {"background": True}},
         "success": True, "result": ""}
        for _ in range(bg_tasks)
    ]
    tools += [
        {"tool_call": {"name": "wait_agent", "arguments": {}},
         "success": True, "result": ""}
        for _ in range(waits)
    ]
    ctx = RunContext(task_description=task_description)
    ctx.tool_results = tools
    ctx.final_answer = final_answer
    ctx._is_subagent = is_subagent
    ctx.forced_instructions = ""
    for k, v in over.items():
        setattr(ctx, k, v)
    return ctx


# ── (a) 主代理有后台 task 未 wait → 注入强制 wait 指令 ──
def test_injected_when_main_agent_bg_task_pending_no_wait():
    """主代理 + 后台 task×1 + wait_agent×0 + final_answer 空 → 注入。"""
    ctx = _ctx(bg_tasks=1, waits=0)
    assert rc._force_wait_if_bg_pending(ctx) is True
    assert ctx.forced_instructions, "命中时 forced_instructions 必须非空"
    assert "wait_agent" in ctx.forced_instructions, "文案必须指明 wait_agent"
    assert "停手" in ctx.forced_instructions, "文案必须点名'停手'约束"
    assert ctx._bg_wait_injections == 1


# ── (b) wait_agent 已调 ≥ 后台 task 次数 → 收口正常, 不逼 ──
def test_not_injected_when_wait_agent_already_called():
    """wait_agent×1 ≥ bg_task×1 → 已收口, 不注入, 计数保持 0。"""
    ctx = _ctx(bg_tasks=1, waits=1)
    assert rc._force_wait_if_bg_pending(ctx) is False
    assert ctx.forced_instructions == ""
    assert getattr(ctx, "_bg_wait_injections", 0) == 0


# ── (c) 子代理豁免 ──
def test_subagent_exempt_even_with_bg_task_no_wait():
    """_is_subagent=True 即便有后台 task 未 wait → 返回 False (子代理无收口语义)。"""
    ctx = _ctx(bg_tasks=1, waits=0, is_subagent=True)
    assert rc._force_wait_if_bg_pending(ctx) is False
    assert ctx.forced_instructions == ""


# ── (d) final_answer 非空 (已收尾) → 不注入 ──
def test_not_injected_when_final_answer_present():
    """已有 final_answer (实质文字收尾) → 不注入。"""
    ctx = _ctx(bg_tasks=1, waits=0, final_answer="结论: 子代理产物已汇总。")
    assert rc._force_wait_if_bg_pending(ctx) is False
    assert ctx.forced_instructions == ""


# ── (e) 有界性: 注入封顶 _BG_WAIT_MAX_INJECTIONS ──
def test_injection_bounded_to_max():
    """连续 3 次对同一 ctx 调用 → True/True/False, 计数封顶 _BG_WAIT_MAX_INJECTIONS。"""
    ctx = _ctx(bg_tasks=1, waits=0)
    assert rc._force_wait_if_bg_pending(ctx) is True
    assert rc._force_wait_if_bg_pending(ctx) is True
    assert rc._force_wait_if_bg_pending(ctx) is False, "第 3 次必须停止注入 (有界)"
    assert ctx._bg_wait_injections == rc._BG_WAIT_MAX_INJECTIONS
    assert ctx._bg_wait_injections == 2, "上限当前为 2, 改常量时同步本断言"


# ── (f) 函数本体与 _prod_guard 无关 ──
def test_independent_of_prod_guard_non_production_task():
    """非产出型任务 (task_description 不含 _PRODUCTION_KEYWORDS, 即挂接点 _prod_guard=False)
    下, 后台 task 未 wait → 函数仍返回 True: 它只读 tool_results/_is_subagent/final_answer,
    _prod_guard 只在 stall guard 挂接点判断, 不进函数体。"""
    task_desc = "你好，请介绍一下你自己"  # 无任何产出关键词
    assert not any(kw in task_desc for kw in rc._PRODUCTION_KEYWORDS), (
        "样例 task_description 必须是非产出型 (挂接点 _prod_guard 会是 False)"
    )
    ctx = _ctx(bg_tasks=1, waits=0, task_description=task_desc)
    assert rc._force_wait_if_bg_pending(ctx) is True, (
        "函数本体不读 _prod_guard, 非产出型任务也应注入"
    )


# ── (g) spawn.task background 分支: 收口指令写进 LLM 可见的返回 XML ──
def test_spawn_background_task_output_contains_closure_instructions(monkeypatch):
    """mock spawn_background 返回固定 session_id, spawn.task(background=True) 的
    output XML 必须含 <closure_instructions> 且带 wait_agent/list_agents 指令。"""
    _fixed_sid = "bg_closeout_test_sid"

    async def _fake_spawn_background(**kwargs):
        return _fixed_sid

    async def _fake_spawn_subagent(**kwargs):
        raise AssertionError("background 分支不应走到 spawn_subagent")

    monkeypatch.setattr(spawn_mod, "spawn_background", _fake_spawn_background)
    monkeypatch.setattr(spawn_mod, "spawn_subagent", _fake_spawn_subagent)

    result = asyncio.run(
        spawn_mod.task(description="x", agent="general", background=True)
    )
    assert result["success"] is True
    output = result["output"]
    assert "<closure_instructions>" in output, "后台 task 返回必须内嵌 <closure_instructions>"
    assert "</closure_instructions>" in output, "closure_instructions 必须闭合"
    assert "wait_agent" in output, "收口指令必须含 wait_agent (等后台子代理)"
    assert "list_agents" in output, "收口指令必须含 list_agents (查 state/产物)"
    assert _fixed_sid in output, "session_id 必须回传给调用方"


# ── (h) 接线断言: stall guard 内 _prod_guard 分支、idle_round_limit 之前调用 ──
def test_call_site_wired_in_prod_guard_before_idle_round_limit():
    """source 断言: _force_wait_if_bg_pending 的调用点在 stall guard 的
    _prod_guard 分支内, 且早于 idle_round_limit break。"""
    src = Path(rc.__file__).read_text(encoding="utf-8")
    guard_start = src.index("无进展硬保护")
    call_idx = src.index("_force_wait_if_bg_pending(ctx)", guard_start)
    break_idx = src.index('exit_reason = "idle_round_limit"', guard_start)
    assert call_idx < break_idx, (
        "后台委派收口必须在 idle_round_limit 兜底收尾之前调用"
    )
    # 调用必须在挂 _prod_guard 的 if 分支内 (if 语句在调用行的上一行)
    prev_line_start = src.rfind("\n", 0, line_start := src.rfind("\n", 0, call_idx)) + 1
    prev_line_end = line_start
    prev_line = src[prev_line_start:prev_line_end]
    assert "if _prod_guard" in prev_line, (
        f"调用必须在 _prod_guard 的 if 分支内, 实际上一行: {prev_line!r}"
    )
