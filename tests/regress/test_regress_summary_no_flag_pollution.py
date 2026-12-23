# tests/regress/test_regress_summary_no_flag_pollution.py
"""会话摘要不得把 LLM 任务类型判定占位串写进 摘要 段 (2026-10-18 体检 P1)

根因: mock/降级态下 router.simple_chat 对"任务类型 8 flag 判定"调用返回
"0,0,0,0,0,0,0,0"。该串若被误当 LLM 精炼叙述塞进 conversation_summary,
session.md 的 ## 摘要 段就变成 8 个 0 的占位 (实测 51% 会话中招)。

修复位置: core/memory/conversation_summary.py _llm_narrative —
新增 _FLAG_POLLUTION_RE, 命中 8-flag 占位串 (N,N,N,... 全 0/1 逗号分隔)
即判为"LLM 不可用", 走确定性兜底, 不把垃圾写进摘要 (对齐既有
[LLM_MOCK] 子串检测语义)。

守卫目标 (hermetic, 不碰 ~/.xiaolei / 外网 / 真 LLM):
  1) _llm_narrative 收到 8-flag 占位串 → 返回 None (走确定性兜底)
  2) 正常叙述文本 → 原样返回
  3) 既有 [LLM_MOCK] 检测不回退
  4) _FLAG_POLLUTION_RE 精确: 仅 8 个 0/1 逗号串命中
"""

import asyncio
import re

import pytest

from core.memory import conversation_summary as cs


@pytest.fixture(autouse=True)
def _ledger_to_tmp(tmp_path, monkeypatch):
    import core.memory.conversation_ledger as cl
    monkeypatch.setattr(cl, "HISTORY_ROOT", tmp_path / "history")
    yield


class _FakeRouter:
    def __init__(self, value):
        self._value = value

    async def simple_chat(self, **kw):
        return self._value

    def is_available(self):
        return True


def _patch_router(monkeypatch, value):
    import core.engine.llm_backend as lb
    monkeypatch.setattr(lb, "get_llm_router", lambda: _FakeRouter(value))


def test_flag_pollution_returns_none(monkeypatch):
    """8 个 0/1 逗号分隔的判定串不得当叙述写进摘要。"""
    for flags in ("0,0,0,0,0,0,0,0", "1,1,0,0,1,0,0,1", "0,1,0,1,0,0,1,1"):
        _patch_router(monkeypatch, flags)
        out = asyncio.run(cs._llm_narrative(
            {"user_asks": ["x"], "completed": ["y"]}, "任务", "最终回答"))
        assert out is None, f"flag 串 {flags!r} 被当成叙述写进了摘要"


def test_real_narrative_passthrough(monkeypatch):
    _patch_router(monkeypatch, "本次会话分析了项目结构并生成了报告。")
    out = asyncio.run(cs._llm_narrative(
        {"user_asks": ["x"]}, "任务", "最终回答"))
    assert out == "本次会话分析了项目结构并生成了报告。"


def test_llm_mock_sentinel_still_rejected(monkeypatch):
    _patch_router(monkeypatch, "[LLM_MOCK] fake")
    out = asyncio.run(cs._llm_narrative(
        {"user_asks": ["x"]}, "任务", "最终回答"))
    assert out is None, "既有 [LLM_MOCK] 哨兵检测不得回退"


def test_flag_pattern_exact(monkeypatch):
    """_FLAG_POLLUTION_RE 必须精确: 8 个 0/1 逗号串命中; 其它不命中。"""
    pat = getattr(cs, "_FLAG_POLLUTION_RE")
    assert isinstance(pat, re.Pattern), "修复必须新增 _FLAG_POLLUTION_RE 单一来源"
    assert pat.fullmatch("0,0,0,0,0,0,0,0")
    assert pat.fullmatch("1,1,1,0,0,1,0,0")
    assert not pat.fullmatch("本次会话分析了项目结构")
    assert not pat.fullmatch("1,2,3,4,5,6,7,8"), "数字 2-8 非 0/1 判定值, 不命中"
    assert not pat.fullmatch("0,0,0,0,0,0,0"), "7 个不命中 (flag 判定固定 8 项)"
    assert not pat.fullmatch("0,0,0,0,0,0,0,0,0"), "9 个不命中"
