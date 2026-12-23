"""回归守卫: 外层循环验收审查员输出归一化分类（口语化 PASS 不再误判 FAIL）。

根因（2026-11-22）：`_acceptance_review` 旧分类是「startswith PASS → True；
其余任何非空前缀 → 一律 False」。LLM 验收员只要回「应该是 PASS」「基本满足，
PASS」这类带前缀/口语化的通过，就被判 False(FAIL)，触发外层循环全量重做。
修法：对 LLM 输出做关键字归一三态分类（先 lower，FAIL 优先，无明确关键字
→ None 放行，宁缺勿误杀），函数签名与 True/False/None 三态语义不变。

守卫覆盖（monkeypatch router 控制回复，不真调 LLM；hermetic 走 tmp_path 账本）：
  - 仅 PASS 语义 → True：`PASS` / `PASS: 链接齐全` / 前导空白+PASS /
    `应该是 PASS` / `基本满足，PASS` / 中文「通过」「已完成」
  - 仅 FAIL 语义（或 PASS/FAIL 同现，FAIL 优先）→ False：
    `FAIL: 缺预算表` / `未通过` / `不满足` / 同含 PASS 与 FAIL 的文本
  - 判不了放行 → None：空串 / 乱码无关键字 / router 抛超时
  - 日志区分：判 FAIL 记「未通过」，判不了放行记「放行」（独立日志）
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from core.memory import conversation_ledger as cl
from cli.handlers import loop_handler

_LOG = "cli.handlers.loop_handler"


@pytest.fixture()
def ledger_env(tmp_path, monkeypatch):
    root = tmp_path / "history"
    monkeypatch.setattr(cl, "HISTORY_ROOT", root)
    return root


class _FakeRouter:
    """最小 LLMRouter 替身：chat 按剧本回（支持 await，含 .content 属性）。"""

    def __init__(self, replies):
        self._replies = list(replies)
        self._avail = True

    def is_available(self) -> bool:
        return self._avail

    async def chat(self, messages, temperature=0.7, max_tokens=4096, **kw):
        r = self._replies.pop(0) if len(self._replies) > 1 else self._replies[0]
        return SimpleNamespace(content=r)


class _TimeoutRouter:
    """模拟 wait_for 超时路径：chat 协程直接抛 TimeoutError（不必真等 10s）。"""

    def is_available(self) -> bool:
        return True

    async def chat(self, messages, **kw):
        raise asyncio.TimeoutError()


def _router(monkeypatch, replies, available=True) -> _FakeRouter:
    router = _FakeRouter(replies)
    if not available:
        router._avail = False
    monkeypatch.setattr("core.engine.llm_backend.get_llm_router", lambda: router)
    return router


def _review(monkeypatch, reply, condition="页面包含预算明细表格", content="<html>交付物</html>"):
    monkeypatch.setenv("XIAOLEI_QUALITY_GATE", "1")
    _router(monkeypatch, [reply])
    return asyncio.run(loop_handler._acceptance_review(condition, content))


def test_review_pass_variants_true(ledger_env, monkeypatch):
    """仅 PASS 语义（含口语化/带前缀/中文同义）→ 一律 True。"""
    for reply in [
        "PASS",
        "PASS: 链接齐全",
        "   \nPASS",            # 前导空白 + PASS（strip 后归一）
        "应该是 PASS",
        "基本满足，PASS",
        "通过",
        "已完成，验收通过",
    ]:
        assert _review(monkeypatch, reply) is True, f"{reply!r} 应判 True"


def test_review_fail_variants_false(ledger_env, monkeypatch):
    """FAIL 语义（英文/中文）→ 一律 False。"""
    for reply in [
        "FAIL: 缺预算表",
        "FAIL",
        "未通过",
        "不满足",
        "没有满足要求",
        "未满足",
        "未通过，缺预算明细表",
    ]:
        assert _review(monkeypatch, reply) is False, f"{reply!r} 应判 False"


def test_review_mixed_keywords_fail_priority(ledger_env, monkeypatch):
    """PASS 与 FAIL 关键字同现 → FAIL 优先判 False（防误判为通过）。"""
    for reply in [
        "PASS 但 FAIL: 缺预算表",
        "未通过，但链接满足",
    ]:
        assert _review(monkeypatch, reply) is False, f"{reply!r} 应按 FAIL 优先判 False"


def test_review_undecidable_none(ledger_env, monkeypatch):
    """无明确关键字 / 空串 → None（判不了放行，宁缺勿误杀）。"""
    for reply in ["", "   ", "我不确定，你自己看", "看起来还行"]:
        assert _review(monkeypatch, reply) is None, f"{reply!r} 应判 None 放行"


def test_review_router_timeout_none(ledger_env, monkeypatch):
    """router 超时（chat 抛 TimeoutError，被 wait_for/except 兜住）→ None 放行。"""
    monkeypatch.setenv("XIAOLEI_QUALITY_GATE", "1")
    router = _TimeoutRouter()
    monkeypatch.setattr("core.engine.llm_backend.get_llm_router", lambda: router)
    assert asyncio.run(
        loop_handler._acceptance_review("页面包含预算明细表格", "<html>交付物</html>")
    ) is None


def test_review_fail_logs_verdict_not_release(ledger_env, monkeypatch, caplog):
    """判 FAIL 的日志必须是「未通过」判词，不能是放行日志。"""
    with caplog.at_level("INFO", logger=_LOG):
        assert _review(monkeypatch, "FAIL: 缺预算表") is False
    messages = [r.getMessage() for r in caplog.records if r.name == _LOG]
    assert any("未通过" in m for m in messages), f"FAIL 判词日志缺失: {messages}"
    assert not any("放行" in m for m in messages), "FAIL 路径不许打放行日志"


def test_review_undecidable_logs_release(ledger_env, monkeypatch, caplog):
    """判不了放行（None）要有独立日志，与「判了 FAIL」区分开。"""
    with caplog.at_level("INFO", logger=_LOG):
        assert _review(monkeypatch, "我不确定，你自己看") is None
    messages = [r.getMessage() for r in caplog.records if r.name == _LOG]
    assert any("放行" in m for m in messages), f"判不了放行日志缺失: {messages}"
    assert not any("未通过" in m for m in messages), "放行路径不许打未通过日志"


def test_review_gate_off_none_without_llm(ledger_env, monkeypatch, caplog):
    """验收门关 → 直接 None 且不碰 router（旧口径，不回归）。"""
    monkeypatch.setenv("XIAOLEI_QUALITY_GATE", "0")
    boom = "core.engine.llm_backend.get_llm_router 不该被调用"

    def _boom():
        raise AssertionError(boom)

    monkeypatch.setattr("core.engine.llm_backend.get_llm_router", _boom)
    assert asyncio.run(
        loop_handler._acceptance_review("页面包含预算明细表格", "<html>交付物</html>")
    ) is None
