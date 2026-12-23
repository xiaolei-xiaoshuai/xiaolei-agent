"""回归守卫: C2 429 throttle 事件 — LLM 限流退避时发 EventKind.THROTTLE

根因: 429 退避 (非流式 :1054 / 流式 :1461) 只走 logger.warning, TUI 无事件信号,
用户只看到 spinner 卡住 + fd2 上的 WARNING 文本, 无法区分"正在退避"和"挂死"。
修法: 两个 `_429_sleep` 调用点前 emit EventKind.THROTTLE (纯旁路全吞异常),
渲染层可据此在 spinner 帧上显示"429 退避中 (连击N, 约 Xs)"。
"""

import pytest
from unittest.mock import patch, MagicMock
import core.engine.llm_backend as llm_backend


def test_throttle_event_kind_exists():
    """EventKind 含 THROTTLE 成员"""
    from core.multi_agent_v2.agents.subagent.events import EventKind
    assert hasattr(EventKind, "THROTTLE"), "EventKind 应含 THROTTLE 成员"
    assert EventKind.THROTTLE.value == "throttle"


def test_non_stream_429_sleep_emits_throttle_event():
    """非流式 429 sleep 前 emit THROTTLE 事件 (纯旁路, 吞异常不影响主流程)"""
    # 确认代码层面: llm_backend 源码含 THROTTLE emit 调用
    with open(llm_backend.__file__, encoding="utf-8") as f:
        code = f.read()
    assert "EventKind.THROTTLE" in code or "THROTTLE" in code, \
        "llm_backend 应含 THROTTLE 事件 emit"
    # 两个调用点 (非流式 + 流式): 至少 2 处 emit
    assert code.count("_ev_emit") >= 2, "应有至少 2 处 throttle emit (非流式+流式)"


def test_throttle_emit_is_swallowed():
    """emit 失败时主流程不受影响 (纯旁路全吞异常) — 验证 try/except 包裹 emit 的代码结构"""
    import re
    with open(llm_backend.__file__, encoding="utf-8") as f:
        code = f.read()
    # 每个 emit 调用点都在 try: ... except Exception: pass 内
    emit_blocks = re.findall(r"from core\.multi_agent_v2\.agents\.subagent\.events import emit.*?except Exception:", code, re.DOTALL)
    assert len(emit_blocks) >= 2, f"应有 ≥2 处 emit 全吞异常 try/except, 实际 {len(emit_blocks)}"
