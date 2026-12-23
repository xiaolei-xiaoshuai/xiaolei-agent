"""回归守卫: 外层循环条件级验收审查（完成 → 审查 → 有问题就修复文件）。

用户现场（2026-11-21 cli.py 实跑 timer.html）：条件「页面包含预算明细表格」
在交付物根本没有表格时被旧逻辑橡皮图章判 satisfied → 假完成。根因：
`_condition_evidence_met` 关键词判不了的具体条件，旧实现 `evidence is None`
直接放行。修法：evidence=None 时走 `_acceptance_review`（LLM 验收员读交付物
内容判 PASS/FAIL），显式 FAIL 保持未满足 → 既有修复机制重置任务、追加
【验收条件尚未满足，请修复交付物】提示、重跑内层 ReAct 改文件 → 再审。

守卫覆盖：
  1. `_acceptance_review` 对 router 回复的 PASS/FAIL/异常 映射；门关/无内容 → None。
  2. 编排：首轮审查 FAIL → 修复提示进任务、任务重置 pending → 次轮审查 PASS → all_done。
  3. 编排：审查恒 FAIL → 不假 all_done，落到 max_iterations_reached，条件仍未满足。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from core.memory import conversation_ledger as cl
from core.multi_agent_v2.agents.loop_manager import LoopManager
from cli.handlers import loop_handler


@pytest.fixture()
def ledger_env(tmp_path, monkeypatch):
    root = tmp_path / "history"
    monkeypatch.setattr(cl, "HISTORY_ROOT", root)
    return root


class _FakeRouter:
    """最小 LLMRouter 替身：chat 按剧本回一行 PASS/FAIL。"""

    def __init__(self, replies):
        self._replies = list(replies)
        self._avail = True

    def is_available(self) -> bool:
        return self._avail

    def set_available(self, v: bool):
        self._avail = v

    async def chat(self, messages, temperature=0.7, max_tokens=4096, **kw):
        r = self._replies.pop(0) if len(self._replies) > 1 else self._replies[0]
        return SimpleNamespace(content=r)


def _router(monkeypatch, replies, available=True) -> _FakeRouter:
    router = _FakeRouter(replies)
    router.set_available(available)
    monkeypatch.setattr(
        "core.engine.llm_backend.get_llm_router", lambda: router
    )
    return router


def test_acceptance_review_pass_fail_mapping(ledger_env, monkeypatch):
    """PASS→True / FAIL→False / router 不可用→None / 门关→None / 空内容→None。"""
    monkeypatch.setenv("XIAOLEI_QUALITY_GATE", "1")
    router = _router(monkeypatch, ["PASS", "FAIL: 缺预算表", "PASS"])
    assert asyncio.run(loop_handler._acceptance_review("含预算表", "内容")) is True
    assert asyncio.run(loop_handler._acceptance_review("含预算表", "内容")) is False
    router.set_available(False)
    assert asyncio.run(loop_handler._acceptance_review("含预算表", "内容")) is None
    # 内容为空 → 判不了
    router.set_available(True)
    assert asyncio.run(loop_handler._acceptance_review("含预算表", "")) is None
    # 验收门关 → 不走 LLM，直接 None（回退旧橡皮图章口径）
    monkeypatch.setenv("XIAOLEI_QUALITY_GATE", "0")
    assert asyncio.run(loop_handler._acceptance_review("含预算表", "内容")) is None


def _write_tool_results():
    return [
        {"success": True,
         "result": {"data": "✅ 已写入文件: /tmp/xiaolei_regress_timer.html (40 字符)"}}
    ]


def test_review_fail_triggers_repair_then_pass(ledger_env, monkeypatch, tmp_path):
    """FAIL→修复提示进任务+任务重置→次轮 PASS→all_done。"""
    # 交付物内容要非空，验收审查才真跑
    f = tmp_path / "timer.html"
    f.write_text("<html><body>倒计时 60</body></html>", encoding="utf-8")
    monkeypatch.setattr(loop_handler, "verification_issue", lambda ctx, ans: None)
    # 测试模式默认关验收门，显式开门让 _acceptance_review 真走 router
    monkeypatch.setenv("XIAOLEI_QUALITY_GATE", "1")
    # 审查剧本：第 1 次 FAIL、第 2 次起 PASS
    _router(monkeypatch, ["FAIL: 缺预算表", "PASS"])

    async def fake_run_react(*, task_description, **kw):
        return {"success": True, "answer": "已写", "tool_results":
                [{"success": True, "result": {"data": f"✅ 已写入文件: {f} (40 字符)"}}]}

    monkeypatch.setattr(loop_handler, "run_react", fake_run_react)

    lm = LoopManager("user-rev1", "sess-rev1")
    lm.start_loop(["写倒计时器"], ["页面包含预算明细表格"])
    cli = SimpleNamespace(user_id="user-rev1", session_id="sess-rev1")
    fn = loop_handler._build_run_react_fn(cli)

    asyncio.run(loop_handler._run_loop_iterations(cli, lm, fn))

    assert lm.done is True
    assert lm.exit_reason == "all_done", "FAIL→修复→PASS 应走到 all_done"
    assert all(c["satisfied"] for c in lm.conditions)
    # 修复提示确实在第二轮任务描述里出现过（触发过改文件）
    assert any("【验收条件尚未满足，请修复交付物】" in t["desc"] for t in lm.tasks)


def test_review_fail_holds_no_fake_all_done(ledger_env, monkeypatch, tmp_path):
    """审查恒 FAIL：不许假 all_done，落到 max_iterations_reached 且条件仍未满足。"""
    f = tmp_path / "timer.html"
    f.write_text("<html>倒计时</html>", encoding="utf-8")
    monkeypatch.setattr(loop_handler, "verification_issue", lambda ctx, ans: None)
    monkeypatch.setenv("XIAOLEI_QUALITY_GATE", "1")
    _router(monkeypatch, ["FAIL: 一直没预算表"])

    async def fake_run_react(*, task_description, **kw):
        return {"success": True, "answer": "已写", "tool_results":
                [{"success": True, "result": {"data": f"✅ 已写入文件: {f} (20 字符)"}}]}

    monkeypatch.setattr(loop_handler, "run_react", fake_run_react)

    lm = LoopManager("user-rev2", "sess-rev2")
    lm.start_loop(["写倒计时器"], ["页面包含预算明细表格"], max_iterations=2)
    cli = SimpleNamespace(user_id="user-rev2", session_id="sess-rev2")
    fn = loop_handler._build_run_react_fn(cli)

    asyncio.run(loop_handler._run_loop_iterations(cli, lm, fn))

    assert lm.exit_reason == "max_iterations_reached", "恒 FAIL 不许假 all_done"
    assert not all(c["satisfied"] for c in lm.conditions), "条件应仍未满足"
    # 账本终态如实落 max_iterations_reached（persist-before-flag 守卫）
    from core.memory import loop_continuation as lc
    state = lc.load_loop_state(lm.loop_id, "user-rev2")
    assert state["exit_reason"] == "max_iterations_reached"
    assert state["done"] is True
