"""回归守卫: 工具可用性预检接活 FallbackHandler (2026-11-07 C)

根因: FallbackHandler.handle_all_unavailable 是 V1 遗留, 全仓无生产调用方
(2026-10-07 调研 §2.4 死路径)。V2 架构里"工具全挂"场景 LLM 闷头跑 10 轮
全失败才收尾, 用户体验 = 无"给几个方案挑"的弹窗。

修法 (core 零 UI, 单挂点 run_react 入口):
  - core/multi_agent_v2/agents/react_core.py 新增 _preflight_tool_availability:
    在 chain.on_start 之后、主循环之前, 检查工具注册表 _tools 是否全空。
    全空 → 调 FallbackHandler.handle_all_unavailable → 其 ASK_USER 策略触发
    CLI 注入的 _fallback_ask_cb (select_option radiolist) → 用户挑方案 → 早退
    (exit_reason=all_tools_unavailable_user_chose)。
  - 非全空 / 子代理 / 开关关闭 (XIAOLEI_TOOL_PREFLIGHT=0) / 异常 → 不拦,
    继续主循环 (宁漏勿误杀, 与 _collect_output_evidence 同口径)。
  - run_react 入口接线: 预检返回 dict 时直接 return, 不进主循环。

mock 边界说明 (避免 patch 目标对不上):
  - 预检体内 `from ...tool_registry import get_tool_registry` 是函数内惰性 import,
    patch 到 react_core 模块属性无效 (from-import 运行时重解析, 不查模块 globals)。
    → 守卫改走 `core.multi_agent_v2.tools.tool_registry` 模块属性 patch
      (from-import 解析目标模块的当前属性, 命中)。
  - `from core.services.fallback_handler import get_fallback_handler` 同理 →
    patch `core.services.fallback_handler` 模块属性。
  - `_TOOL_PREFLIGHT_DISABLED` 是模块加载时读 env 的常量 → 直接 patch 模块属性
    (不 patch.dict os.environ, 常量已冻结读不到)。

守卫:
  1. 预检在「注册表全空 + 主代理」时触发 FallbackHandler, 早退 dict 含 exit_reason
  2. 注册表非空时预检返回 None (不拦主循环)
  3. 子代理跳过 (is_subagent=True → None, 不弹)
  4. 开关关闭 (XIAOLEI_TOOL_PREFLIGHT=0 → _TOOL_PREFLIGHT_DISABLED=True → 不弹)
  5. FallbackHandler 异常时不拦 (return None, 主循环继续)
  6. 非 TTY / 用户取消 (user_answer=None) 时不拦 (return None, LLM 文字回复兜底)
  7. run_react 入口接线: 预检 dict 非 None → 直接 return, 不进主循环
"""
import pytest
from unittest.mock import patch, MagicMock, AsyncMock

import core.multi_agent_v2.agents.react_core as rc
from core.multi_agent_v2.agents.react_core import _preflight_tool_availability


class _FakeCtx:
    def __init__(self):
        self.task_description = "测试任务"
        self._chain = None


def _make_reg(with_tools: bool):
    """造一个带 _tools dict 的 fake registry (预检只读 reg._tools)。"""
    reg = MagicMock()
    reg._tools = {"web_search": MagicMock(), "read_file": MagicMock()} if with_tools else {}
    return reg


def _fake_fallback_result(user_answer):
    """造一个 FallbackResult 替身。"""
    from core.services.fallback_handler import FallbackResult, FallbackStrategy
    if user_answer is None:
        return FallbackResult(
            success=False, strategy=FallbackStrategy.ASK_USER,
            message="工具全挂, 用户取消了", user_answer=None)
    return FallbackResult(
        success=False, strategy=FallbackStrategy.ASK_USER,
        message="工具全挂", user_answer=user_answer,
        questions=[{"question": "您希望:", "options": [
            {"label": "跳过本步骤", "description": ""},
            {"label": "降级处理", "description": ""},
        ], "question_type": "single_select"}])


@pytest.mark.asyncio
async def test_preflight_triggers_on_empty_registry():
    """注册表全空 + 主代理 → 调 FallbackHandler → 早退 dict。"""
    ctx = _FakeCtx()
    fake_reg = _make_reg(with_tools=False)
    fake_fh = MagicMock()
    fake_fh.handle_all_unavailable = AsyncMock(
        return_value=_fake_fallback_result(user_answer="跳过本步骤"))
    fake_fh.ask_user_callback = None
    with patch("core.multi_agent_v2.tools.tool_registry.get_tool_registry",
               return_value=fake_reg), \
         patch("core.services.fallback_handler.get_fallback_handler",
               return_value=fake_fh):
        result = await _preflight_tool_availability(ctx, "测试任务", False)
    assert result is not None, "注册表全空 + 主代理必须早退"
    assert result["exit_reason"] == "all_tools_unavailable_user_chose"
    assert "跳过本步骤" in result["answer"]
    assert fake_fh.handle_all_unavailable.called, "FallbackHandler 必须被调用"


@pytest.mark.asyncio
async def test_preflight_noop_when_tools_present():
    """注册表非空 → 返回 None (不拦主循环)。"""
    ctx = _FakeCtx()
    with patch("core.multi_agent_v2.tools.tool_registry.get_tool_registry",
               return_value=_make_reg(with_tools=True)):
        result = await _preflight_tool_availability(ctx, "测试任务", False)
    assert result is None, "注册表非空不拦"


@pytest.mark.asyncio
async def test_preflight_subagent_skipped():
    """子代理跳过 (工具面收窄 by design, 不弹)。"""
    ctx = _FakeCtx()
    fake_fh = MagicMock()
    fake_fh.handle_all_unavailable = AsyncMock()
    with patch("core.multi_agent_v2.tools.tool_registry.get_tool_registry",
               return_value=_make_reg(with_tools=False)), \
         patch("core.services.fallback_handler.get_fallback_handler",
               return_value=fake_fh):
        result = await _preflight_tool_availability(ctx, "测试任务", True)
    assert result is None, "子代理不弹"
    assert not fake_fh.handle_all_unavailable.called, "子代理不调 FallbackHandler"


@pytest.mark.asyncio
async def test_preflight_disabled_via_flag():
    """开关关闭 (XIAOLEI_TOOL_PREFLIGHT=0 → _TOOL_PREFLIGHT_DISABLED=True) → 不弹。"""
    ctx = _FakeCtx()
    fake_fh = MagicMock()
    fake_fh.handle_all_unavailable = AsyncMock()
    with patch.object(rc, "_TOOL_PREFLIGHT_DISABLED", True), \
         patch("core.multi_agent_v2.tools.tool_registry.get_tool_registry",
               return_value=_make_reg(with_tools=False)), \
         patch("core.services.fallback_handler.get_fallback_handler",
               return_value=fake_fh):
        result = await _preflight_tool_availability(ctx, "测试任务", False)
    assert result is None, "开关关闭不弹"
    assert not fake_fh.handle_all_unavailable.called


@pytest.mark.asyncio
async def test_preflight_exception_does_not_block():
    """FallbackHandler 异常 → 不拦 (return None, 主循环继续, 宁漏勿误杀)。"""
    ctx = _FakeCtx()
    with patch("core.multi_agent_v2.tools.tool_registry.get_tool_registry",
               return_value=_make_reg(with_tools=False)), \
         patch("core.services.fallback_handler.get_fallback_handler",
               side_effect=Exception("fallback 挂了")):
        result = await _preflight_tool_availability(ctx, "测试任务", False)
    assert result is None, "FallbackHandler 异常不拦"


@pytest.mark.asyncio
async def test_preflight_user_cancel_no_block():
    """非 TTY / 用户取消 (user_answer=None) → 不拦 (LLM 文字回复兜底)。"""
    ctx = _FakeCtx()
    fake_fh = MagicMock()
    fake_fh.handle_all_unavailable = AsyncMock(
        return_value=_fake_fallback_result(user_answer=None))
    fake_fh.ask_user_callback = None
    with patch("core.multi_agent_v2.tools.tool_registry.get_tool_registry",
               return_value=_make_reg(with_tools=False)), \
         patch("core.services.fallback_handler.get_fallback_handler",
               return_value=fake_fh):
        result = await _preflight_tool_availability(ctx, "测试任务", False)
    assert result is None, "用户取消不拦 (继续主循环, LLM 文字兜底)"


@pytest.mark.asyncio
async def test_run_react_wires_preflight():
    """run_react 入口接线: 预检返回 dict → 直接 return, 不进主循环。

    验证: run_react 源码里 _preflight_tool_availability 调用在主循环之前。
    """
    import inspect
    src = inspect.getsource(rc.run_react)
    assert "_preflight_tool_availability" in src, \
        "run_react 必须调用 _preflight_tool_availability"
    _pre_idx = src.index("_preflight_tool_availability")
    # 2026-11-11 语义迁移（测试未删）: 主循环条件从单行 `while not ctx.interrupted
    # and ctx.react_depth < ...` 扩成多行（新增 `not _verification_blocked` 停循环
    # 守卫）→ 用与换行无关的锚点 `ctx.react_depth < ctx.max_iterations` 定位循环体。
    _loop_idx = src.find("ctx.react_depth < ctx.max_iterations")
    assert _loop_idx > 0, "主循环行没找到 — 断言基准失效, 查 react_core 主循环写法"
    assert _pre_idx < _loop_idx, "预检必须在主循环之前 (早退语义)"
