"""P1-3 回归: L3 LLM 失败日志可见性 + 单后端 fail-fast。

根因 (l3_llm_compaction.py + llm_backend.py):
  - "L3: LLM call failed:" 冒号后空 — httpx.TimeoutException 的 str() 为空，
    旧日志 `logger.warning("L3: LLM call failed: %s", e)` 打出空串。
  - 单 Agnes 后端超时后反复退避 ~150s，任务空转 5 分钟+，无可观测提示。

修复位置:
  l3_llm_compaction.py:214   L3 失败日志补异常类型 + 后端名 + 请求摘要
  llm_backend.py             GLMBackend.backend_name 属性 + 连续失败 ≥2 用户提示
  react_core.py              总结调用自适应超时（后端不可用时 15s fail-fast）

守卫目标: 空 message 的超时异常，日志仍能看到异常类型名与后端名。
"""
import logging
import types

import pytest


class _FakeReadTimeout(Exception):
    """模拟 httpx.ReadTimeout — str() 为空（与真实 httpx 行为一致）"""
    def __init__(self):
        # 关键: str(exc) 为空，复现冒号后空日志
        super().__init__("")


class _FakeBackend:
    backend_name = "Agnes"


def test_l3_fail_log_not_empty(monkeypatch, caplog):
    """P1-3A: L3 LLM 失败日志带异常类型 + 后端名（空异常也可见 ReadTimeout）"""
    import asyncio
    from core.memory import l3_llm_compaction
    # L3 用 asyncio.get_event_loop() 跑同步调用 —— 测试无运行中的循环时
    # 会抛 "no current event loop" 遮住 mock 的异常。建一个循环让它走 run_until_complete。
    _loop = asyncio.new_event_loop()
    asyncio.set_event_loop(_loop)
    comp = l3_llm_compaction.L3LLMCompaction()

    # 造一个最小消息集，使 should_compact 通过（force=True 绕过阈值）
    messages = [{"role": "user", "content": "x" * 2000}]

    # mock 掉 LLM 路由 + 调用，抛空 message 的 ReadTimeout
    fake_router = types.SimpleNamespace(backend=_FakeBackend())

    async def _raise(**kw):
        raise _FakeReadTimeout()

    fake_router.chat = _raise

    import unittest.mock as um
    with um.patch("core.engine.llm_backend.get_llm_router", return_value=fake_router):
        with caplog.at_level(logging.WARNING, logger="core.memory.l3_llm_compaction"):
            comp._call_llm_for_summary(messages, "compact prompt")

    # 找到那条 L3 失败日志，断言异常类型名 + 后端名都在（不再冒号后空）
    l3 = [r.getMessage() for r in caplog.records if "L3: LLM call failed" in r.getMessage()]
    assert l3, "未捕获到 L3 失败日志"
    msg = l3[0]
    assert "FakeReadTimeout" in msg, f"异常类型名缺失: {msg}"
    assert "backend=Agnes" in msg, f"后端名缺失: {msg}"


def test_backend_name_property():
    """P1-3A: GLMBackend.backend_name 反映当前活跃后端"""
    import core.engine.llm_backend as lb
    b = lb.GLMBackend.__new__(lb.GLMBackend)  # 跳过 __init__（避免真实客户端初始化）
    b.openrouter_client = object()
    b.openrouter_real_client = None
    b.deepseek_client = None
    b.client = None
    assert b.backend_name == "Agnes"

    b.openrouter_client = None
    b.client = object()
    assert b.backend_name == "GLM"


def test_summarize_fail_fast_timeout_param():
    """P1-3C: react_core 总结兜底支持自适应超时（后端连续失败时缩短到 15s）

    2026-09-17: 判断逻辑抽成模块级 _summary_timeout_for(router)，
    这里改为断言函数存在 + run_react 实际调用 + 核心参数仍在。
    行为断言见 test_regress_p13c_adaptive_timeout.py（假 router 直接调函数）。
    """
    import inspect
    from core.multi_agent_v2.agents import react_core
    src = inspect.getsource(react_core)
    assert "def _summary_timeout_for(router)" in src, "缺少 P1-3C 自适应超时函数"
    assert "_sum_timeout = _summary_timeout_for(router)" in src, \
        "run_react 总结兜底未接入 _summary_timeout_for"
    assert "_consecutive_failures" in src, "未读取后端连续失败计数"
    assert "timeout = 15" in src, "缺少 15s fail-fast 短超时分支"
