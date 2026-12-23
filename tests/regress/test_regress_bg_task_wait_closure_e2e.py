"""e2e 回归: 后台委派收口 — mock LLM 强制后台 task, run_react 执行层真的注入强制 wait。

根因: 主代理 task(background=True) 派出后台子代理后没有 wait/汇总闭环, 继续自己串行
read_file/execute_shell 重复子代理已覆盖的探查 → 38 分钟超轮被杀, 产物没接住。
修复 (2026-10-11): (1) react_core._force_wait_if_bg_pending 挂 stall guard 的
_prod_guard 分支、idle_round_limit 兜底之前, 执行层注入 forced_instructions 逼主代理
调 wait_agent; (2) spawn.task(background=True) 返回 XML 内嵌 <closure_instructions>。

本守卫与 tests/regress/test_regress_bg_task_wait_closure.py (纯函数判定 + 接线 source 断言)
互补 — 这里是 mock LLM **真跑 run_react** 的端到端, 证明注入在 run_react 执行流里
真的被触发 (纯函数绿不等于挂接点活)。

修复位置:
  core/multi_agent_v2/agents/react_core.py:956   _force_wait_if_bg_pending(ctx)
  core/multi_agent_v2/agents/react_core.py:3066  stall guard `_prod_guard` 分支调用点
                                                 (在 exit_reason="idle_round_limit" break 之前)
  core/multi_agent_v2/agents/subagent/spawn.py:1382  task(background=True) → <closure_instructions>

守卫目标 (hermetic: 不碰 ~/.xiaolei/, 不打外网; mock 框架**复用**
tests/v2/test_react_core_mock.py 的 _make_router/_make_reg + 同一套 patch 列表, 不重造):
  1) e2e: mock 序列 = 派 task(background=True) → 探查串 execute_shell×8 (不 wait) → 文字收尾,
     跑完 run_react 后 ctx._bg_wait_injections >= 1 (执行层强制注入真被触发)
  2) e2e 对照: 派后台 task 后调了 wait_agent → _force_wait_if_bg_pending(ctx) 返回 False
     (收口正常路径不逼; 计数保持 0)
  3) e2e: 经 run_react 真实工具执行路径拿到的 task 结果 XML 含 <closure_instructions>
"""
import os
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.multi_agent_v2.agents import react_core as rc
from core.multi_agent_v2.agents.middleware import RunContext
from core.multi_agent_v2.agents.subagent import spawn as spawn_mod

# 复用 mock 框架 (不重造): _make_router / _make_reg 与 tests/v2/test_react_core_mock.py 同源
from tests.v2.test_react_core_mock import _make_reg, _make_router


# ═══════════════════════════════════════════════════════════════════
# ctx 捕获 — mock 框架不提供 ctx 出口 (run_react 返回块只有 tool_results),
# 用 RunContext 子类在 run_react 内部构造 ctx 时记一笔 (附加观测 patch,
# 不改 _make_router/_make_reg/原有 patch 列表本体)。
# ═══════════════════════════════════════════════════════════════════
class _RecordingRunContext(RunContext):
    last = None

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        _RecordingRunContext.last = self


# ═══════════════════════════════════════════════════════════════════
# LLM 回复剧本 (mock chat_stream_compat 逐条吐, 耗尽回 "done")
# ═══════════════════════════════════════════════════════════════════
_TASK_CALL = (
    '{"type":"function","function":{"name":"task","arguments":{'
    '"description":"后台子代理探查代码库","agent":"general","background":true,"timeout":300}}}'
)

_SHELL_BATCH = "[" + ",".join(
    '{"type":"function","function":{"name":"execute_shell","arguments":'
    '{"command":"echo probe-' + str(i) + '"}}}'
    for i in range(1, 9)
) + "]"

_WAIT_CALL = (
    '{"type":"function","function":{"name":"wait_agent","arguments":'
    '{"timeout_min":60,"timeout_max":600,"timeout":300}}}'
)

_CLOSING = (
    "## 子代理结果汇总\n\n"
    "后台子代理已派出, 主代理收到 wait 命中后汇总其探查结论, 并补齐缺口。\n"
    "结论: 本任务的三项要点均已核对完毕, 交付物路径与引用数据一致, 可以收尾。"
)

_FILLERS = [f"第 {i} 步: 暂无新增结论, 继续观察子代理动静。" for i in range(1, 45)]


def _task_handler(args):
    """task 工具 handler — 走真实 spawn_mod.task (spawn_background 被 patch),
    因此 <closure_instructions> XML 是经 run_react 工具执行路径真拿到的。"""
    async def _run():
        res = await spawn_mod.task(
            description=str(args.get("description", "")),
            agent=str(args.get("agent", "general")),
            background=bool(args.get("background")),
            parent_id=str(args.get("parent_id") or ""),
            model=str(args.get("model") or ""),
        )
        return {
            "success": bool(res.get("success")),
            "result": res.get("output", ""),
            "output": res.get("output", ""),
        }
    return _run()


def _reg_with(extra=None):
    """ToolRegistry: task/execute_shell/wait_agent (+ 框架默认 read_file/write_file)。"""
    tools = [
        ("task", _task_handler,
         {"type": "object", "properties": {
             "description": {"type": "string"}, "agent": {"type": "string"},
             "background": {"type": "boolean"}},
          "required": ["description"]}),
        ("execute_shell", AsyncMock(return_value={"success": True, "result": "probe ok"}),
         {"type": "object", "properties": {"command": {"type": "string"}},
          "required": ["command"]}),
        ("wait_agent", AsyncMock(return_value={"success": True,
                                               "result": "<wait_agent>hit</wait_agent>"}),
         {"type": "object", "properties": {}}),
    ]
    return _make_reg(tools + list(extra or []))


def _start(replies, reg):
    """与 tests/v2/test_react_core_mock.py::_mock_all 同一套 patch 列表
    (+ RunContext 观测 + spawn_background 替身, 二者是 e2e 必需的附加点)。"""
    patches = [
        patch("core.engine.llm_backend.get_llm_router"),
        patch("core.multi_agent_v2.tools.tool_registry.get_tool_registry", return_value=reg),
        patch("core.multi_agent_v2.agents.react_core.ReActCoreMiddleware.on_start", new=AsyncMock()),
        patch("core.multi_agent_v2.agents.react_core.RunContext", _RecordingRunContext),
        patch.object(spawn_mod, "spawn_background", AsyncMock(return_value="bg_e2e_fixed_sid_0001")),
        patch.dict(os.environ, {"XIAOLEI_SPEC_CRITERIA_LLM": "off"}),
    ]
    for p in patches:
        p.start()

    import core.engine.llm_backend as _lb
    import core.multi_agent_v2.agents.react_core as _rc
    _lb.get_llm_router.return_value = _make_router(replies)
    _rc.ReActCoreMiddleware.on_start.side_effect = lambda ctx: setattr(
        ctx, "_tool_cache", list(reg._tools.values())
    ) or None
    _RecordingRunContext.last = None
    return patches


def _stop(patches):
    for p in patches:
        p.stop()


def _tool_names(ctx):
    return [((r or {}).get("tool_call", {}) or {}).get("name", "") for r in (ctx.tool_results or [])]


# ═══════════════════════════════════════════════════════════════════
# (1) e2e: 派后台 task → 探查串不 wait → 执行层强制注入真的发生
# ═══════════════════════════════════════════════════════════════════
async def test_e2e_bg_task_without_wait_triggers_force_wait_injection():
    """mock 剧本 task(background=True) → execute_shell×8 (不 wait) → 文字收尾 →
    run_react 跑完后 ctx._bg_wait_injections >= 1 (挂接点真被触发, 不是纯函数绿)。"""
    reg = _reg_with()
    patches = _start([_TASK_CALL, _SHELL_BATCH, _CLOSING] + _FILLERS, reg)
    try:
        result = await rc.run_react("生成一份项目分析报告并保存为 html 文件")
        ctx = _RecordingRunContext.last
        assert ctx is not None, "run_react 内部 ctx 未被记录 (RunContext patch 失效?)"
        names = _tool_names(ctx)
        assert "task" in names, f"剧本第一步应派出 task, 实际工具流水: {names}"
        assert names.count("execute_shell") >= 8, f"探查串 execute_shell×8 应执行: {names}"
        assert "wait_agent" not in names, f"对照前提: 本剧本没有 wait_agent: {names}"
        assert int(getattr(ctx, "_bg_wait_injections", 0) or 0) >= 1, (
            "执行层强制注入未触发: run_react 跑完 ctx._bg_wait_injections 应 >= 1, "
            f"实际 {getattr(ctx, '_bg_wait_injections', None)!r} "
            f"(exit_reason={result.get('exit_reason')!r})"
        )
        assert ctx.forced_instructions and "wait_agent" in ctx.forced_instructions, (
            f"注入文案应点名 wait_agent: {ctx.forced_instructions!r}"
        )
    finally:
        _stop(patches)


# ═══════════════════════════════════════════════════════════════════
# (2) e2e 对照: 已经 wait_agent 收口 → 不逼
# ═══════════════════════════════════════════════════════════════════
async def test_e2e_control_wait_agent_called_then_not_forced():
    """对照组: 同样派后台 task, 但随后调了 wait_agent → 收口正常,
    _force_wait_if_bg_pending(ctx) 返回 False, 注入计数保持 0。"""
    reg = _reg_with()
    patches = _start([_TASK_CALL, _WAIT_CALL, _CLOSING] + _FILLERS, reg)
    try:
        await rc.run_react("生成一份项目分析报告并保存为 html 文件")
        ctx = _RecordingRunContext.last
        assert ctx is not None, "run_react 内部 ctx 未被记录"
        names = _tool_names(ctx)
        assert "task" in names and "wait_agent" in names, f"剧本流水应含 task+wait_agent: {names}"
        assert rc._force_wait_if_bg_pending(ctx) is False, (
            "wait_agent 次数 >= 后台 task 次数 → 收口正常, 不应再逼"
        )
        assert int(getattr(ctx, "_bg_wait_injections", 0) or 0) == 0, (
            f"收口正常时注入计数应为 0: {getattr(ctx, '_bg_wait_injections', None)!r}"
        )
        assert not ctx.forced_instructions or "wait_agent" not in ctx.forced_instructions, (
            "收口正常时不应留下强制 wait 文案"
        )
    finally:
        _stop(patches)


# ═══════════════════════════════════════════════════════════════════
# (3) e2e: task(background=True) 返回 XML 含 <closure_instructions> (经真工具执行路径)
# ═══════════════════════════════════════════════════════════════════
async def test_e2e_task_result_carries_closure_instructions():
    """经 run_react 的工具执行链 (on_tool_invoke → execute_tool_call → 真 spawn_mod.task)
    拿到的 task 结果 XML 必须含 <closure_instructions> + wait_agent/list_agents 指令。"""
    reg = _reg_with()
    patches = _start([_TASK_CALL, _CLOSING] + _FILLERS, reg)
    try:
        await rc.run_react("生成一份项目分析报告并保存为 html 文件")
        ctx = _RecordingRunContext.last
        assert ctx is not None, "run_react 内部 ctx 未被记录"
        task_entries = [
            r for r in (ctx.tool_results or [])
            if ((r or {}).get("tool_call", {}) or {}).get("name") == "task"
        ]
        assert task_entries, f"应有 task 工具结果: {_tool_names(ctx)}"
        output = str(task_entries[-1].get("result") or "")
        assert "<closure_instructions>" in output, f"task 结果缺 <closure_instructions>: {output[:300]!r}"
        assert "</closure_instructions>" in output, "closure_instructions 必须闭合"
        assert "wait_agent" in output and "list_agents" in output, (
            f"收口指令必须含 wait_agent/list_agents: {output[:300]!r}"
        )
        assert "bg_e2e_fixed_sid_0001" in output, "session_id 必须回传给调用方"
    finally:
        _stop(patches)
