"""回归守卫: 子代理 LLM 全后端不可用 → 先退避重试, 再"挂起"而非判死 (2026-10-20)。

## 修的是什么

真实会话 (REA 分析, 3 个子代理并行) 的失败序列:
Agnes 流式 429 限流 → 故障转移切 DeepSeek → 402 欠费 → `is_unrecoverable_error`
fail-fast → 全候选失败 → `llm_backend` 返回 `[LLM_MOCK]` 占位 → `react_core`
`exit_reason="llm_error"` + `interrupted=True` **立即 return** → spawn.py 无对应
partial 分支 → `state=error`, 主代理拿到 3 个 success=False, 无自动恢复路径。

用户对比 OpenCode: 后者对可重试错误**指数退避后自动重发** (model-retry.ts) +
会话保持 running, 不是"一次不可用 = 任务死"。

## 修法 (本次)

1. `react_core._await_llm_recovery` — mock 响应后**有界退避重试**
   (`XIAOLEI_LLM_RECOVERY_RETRIES`/`XIAOLEI_LLM_RECOVERY_WAIT`, 默认 2 次 5s/10s),
   拿到真实回复就继续本轮; 等待期间刷新子代理活动戳 (防 idle 看门狗误杀)。
2. 重试耗尽仍不可用: 子代理收尾 `exit_reason="llm_unavailable_suspended"`
   (+`ctx._llm_suspended` partial), **主代理保持 llm_error** (旧语义不变)。
3. `spawn.py` 新增 `llm_unavailable_suspended` 分支 → `state="interrupted"` +
   `metadata["_llm_suspended"]` (rounds_done/files_read/resumable), 主代理可续接/重派。
4. `phase_machine` 把该 reason 映射 PHASE_BLOCKED; `task_continuation` 天然视为
   未完成 → `-c` 可续接。

守卫: 全部 hermetic (stub router 网络调用, 不真 sleep — WAIT=0)。
"""
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.engine import llm_backend  # noqa: E402
from core.engine.llm_backend import _StreamReply  # noqa: E402
from core.memory import task_continuation  # noqa: E402
from core.multi_agent_v2.agents.middleware import RunContext  # noqa: E402
from core.multi_agent_v2.agents.react_core import (  # noqa: E402
    ReActCoreMiddleware,
    _FAILURE_EXIT_REASONS,
    _await_llm_recovery,
    _is_mock_reply,
)
from core.multi_agent_v2.agents.subagent import phase_machine  # noqa: E402


MOCK_TEXT = "[LLM_MOCK] 系统正在处理您的请求..."
REAL_TEXT = "这是真实回复。"


def _reply(text, is_mock):
    r = _StreamReply(text)
    r.is_mock = is_mock
    r.truncated = False
    return r


class _FakeRouter:
    """按预设序列返回回复; 序列耗尽后重复最后一个。"""

    model = "mock"

    def __init__(self, replies):
        self._replies = list(replies)
        self.calls = 0

    def is_available(self):
        return True

    async def chat_stream_compat(self, messages, **kwargs):
        self.calls += 1
        idx = min(self.calls - 1, len(self._replies) - 1)
        return self._replies[idx]


def _ctx(task="测试任务", subagent=False):
    ctx = RunContext(task)
    ctx._pending_messages = [{"role": "system", "content": "系统提示"}]
    ctx.tool_results = []
    ctx._pending_tool_calls = []
    ctx._tool_cache = []
    ctx._is_subagent = subagent
    return ctx


# ── 1) 占位识别: 属性/prefixed str 双通道 ────────────────────────────────
def test_is_mock_reply_detects_attr_and_prefix():
    assert _is_mock_reply(_reply(MOCK_TEXT, True)) is True
    assert _is_mock_reply(MOCK_TEXT) is True, "str 化后前缀判定必须保留"
    assert _is_mock_reply("  " + MOCK_TEXT) is True
    assert _is_mock_reply(REAL_TEXT) is False
    assert _is_mock_reply("") is False


# ── 2) `_await_llm_recovery`: 等到真回复就返回它 ──────────────────────────
@pytest.mark.asyncio
async def test_recovery_returns_real_reply_after_mock(monkeypatch):
    monkeypatch.setenv("XIAOLEI_LLM_RECOVERY_RETRIES", "2")
    monkeypatch.setenv("XIAOLEI_LLM_RECOVERY_WAIT", "0")
    router = _FakeRouter([_reply(REAL_TEXT, False)])
    ctx = _ctx(subagent=True)

    out = await _await_llm_recovery(router, [{"role": "user", "content": "hi"}], ctx)

    assert out is not None and out.startswith(REAL_TEXT), f"未取到真实回复: {out!r}"
    assert router.calls == 1


@pytest.mark.asyncio
async def test_recovery_gives_up_after_bounded_retries(monkeypatch):
    monkeypatch.setenv("XIAOLEI_LLM_RECOVERY_RETRIES", "2")
    monkeypatch.setenv("XIAOLEI_LLM_RECOVERY_WAIT", "0")
    router = _FakeRouter([_reply(MOCK_TEXT, True)])

    out = await _await_llm_recovery(router, [{"role": "user", "content": "hi"}], _ctx(subagent=True))

    assert out is None, "重试耗尽仍不可用必须返回 None (交给调用方收尾)"
    assert router.calls == 2, f"应有界重试 2 次, 实际 {router.calls}"


@pytest.mark.asyncio
async def test_recovery_disabled_by_zero_retries(monkeypatch):
    monkeypatch.setenv("XIAOLEI_LLM_RECOVERY_RETRIES", "0")
    router = _FakeRouter([_reply(REAL_TEXT, False)])

    out = await _await_llm_recovery(router, [{"role": "user", "content": "hi"}], _ctx())

    assert out is None
    assert router.calls == 0, "RETRIES=0 时不得发起重试"


# ── 3) react_core 收尾语义: 子代理挂起 / 主代理仍 llm_error ────────────────
@pytest.mark.asyncio
async def test_subagent_mock_exhausted_marks_suspended(monkeypatch, tmp_path):
    monkeypatch.setenv("XIAOLEI_LLM_RECOVERY_RETRIES", "0")
    monkeypatch.setattr(llm_backend, "get_llm_router",
                        lambda: _FakeRouter([_reply(MOCK_TEXT, True)]))
    monkeypatch.chdir(tmp_path)

    ctx = _ctx(subagent=True)
    await ReActCoreMiddleware().on_llm_invoke(ctx)

    assert ctx.interrupted is True
    assert ctx.exit_reason == "llm_unavailable_suspended", (
        f"子代理 LLM 全挂应挂起而非 llm_error, 实际 {ctx.exit_reason!r}")
    _susp = getattr(ctx, "_llm_suspended", None)
    assert isinstance(_susp, dict) and _susp.get("resumable") is True
    assert "挂起" in (ctx.last_error or "") and "续接" in (ctx.last_error or "")
    assert not ctx._pending_tool_calls
    assert MOCK_TEXT not in ctx.knowledge_context


@pytest.mark.asyncio
async def test_main_agent_mock_keeps_llm_error(monkeypatch, tmp_path):
    """对照: 主代理语义不变 (仍 llm_error), 不引入主循环挂起。"""
    monkeypatch.setenv("XIAOLEI_LLM_RECOVERY_RETRIES", "0")
    monkeypatch.setattr(llm_backend, "get_llm_router",
                        lambda: _FakeRouter([_reply(MOCK_TEXT, True)]))
    monkeypatch.chdir(tmp_path)

    ctx = _ctx(subagent=False)
    await ReActCoreMiddleware().on_llm_invoke(ctx)

    assert ctx.interrupted is True
    assert ctx.exit_reason == "llm_error", f"主代理语义被改坏: {ctx.exit_reason!r}"
    assert getattr(ctx, "_llm_suspended", None) is None


@pytest.mark.asyncio
async def test_subagent_recovers_within_round(monkeypatch, tmp_path):
    """退避重试成功 → 本轮继续, 不判死。"""
    monkeypatch.setenv("XIAOLEI_LLM_RECOVERY_RETRIES", "1")
    monkeypatch.setenv("XIAOLEI_LLM_RECOVERY_WAIT", "0")
    router = _FakeRouter([_reply(MOCK_TEXT, True), _reply(REAL_TEXT, False)])
    monkeypatch.setattr(llm_backend, "get_llm_router", lambda: router)
    monkeypatch.chdir(tmp_path)

    ctx = _ctx(subagent=True)
    await ReActCoreMiddleware().on_llm_invoke(ctx)

    assert ctx.exit_reason != "llm_unavailable_suspended", (
        f"重试已成功却仍判挂起: {ctx.exit_reason!r} / {ctx.last_error!r}")
    assert ctx.interrupted is False


# ── 4) 下游契约: success 判失败 / 阶段 blocked / -c 可续接 ─────────────────
def test_suspended_reason_is_failure_but_resumable():
    assert "llm_unavailable_suspended" in _FAILURE_EXIT_REASONS, (
        "挂起必须算失败类收尾 (success=False), 否则会当成功报给主代理")
    assert task_continuation._is_unfinished_exit_reason("llm_unavailable_suspended") is True, (
        "挂起必须被 task_continuation 视为未完成, 否则 -c 续接找不到它")
    assert phase_machine.next_phase(
        phase_machine.PHASE_EXPLORING, "llm_unavailable_suspended"
    ) == phase_machine.PHASE_BLOCKED


# ── 5) spawn 全链: 挂起必须变成主代理可见的 partial (不是黑盒 error) ────────
# 2026-10-20 自查补测: 首版只测了 react_core 侧, spawn 里 _llm_suspended 没并进
# metadata["partial"] → tool_handler 不透传 → 主代理看不到断点。以下守卫锁住这条链。
import asyncio  # noqa: E402

import core.multi_agent_v2.agents.react_core as react_mod  # noqa: E402
import core.multi_agent_v2.agents.subagent.spawn as spawn_mod  # noqa: E402
from core.multi_agent_v2.agents.subagent.types import AgentProfile  # noqa: E402


class _FakeSession:
    def __init__(self, sid):
        self.session_id = sid
        self.state = "pending"
        self.phase = "exploring"
        self.result = ""
        self.error = ""
        self.start_time = 0.0
        self.end_time = 0.0
        self.metadata = {}


class _FakeSessionManager:
    artifacts_dir = ""

    def __init__(self):
        self._n = 0

    def create(self, **kwargs):
        self._n += 1
        return _FakeSession(f"fake_{self._n}")

    def get(self, sid):
        return None

    def _save_session(self, session):
        pass


@pytest.fixture()
def _hermetic_spawn(monkeypatch):
    monkeypatch.setattr(spawn_mod, "get_session_manager", lambda: _FakeSessionManager())
    return monkeypatch


def test_spawn_maps_suspended_to_visible_partial(_hermetic_spawn):
    """llm_unavailable_suspended → state=interrupted + partial(resumable) + 交接卡。

    这条链原来断了: 分支写了 metadata["_llm_suspended"], 但合并处只认
    _idle_partial/_fail_partial → 主代理拿不到 partial, "挂起"退化成黑盒 error。
    """
    async def _suspended(**kw):
        return {
            "success": False,
            "answer": "",
            "error": "LLM 服务暂不可用（所有后端均失败：限流/欠费/超时），子代理已挂起",
            "exit_reason": "llm_unavailable_suspended",
            "iterations": 4,
        }

    _hermetic_spawn.setattr(react_mod, "run_react", _suspended)
    out = asyncio.run(spawn_mod.spawn_subagent(
        "分析项目结构", profile=AgentProfile.ANALYZE, timeout=5))

    assert out["success"] is False, out
    assert out["state"] == "interrupted", (
        f"挂起应为 interrupted (可恢复中断), 实际 {out.get('state')!r}")
    partial = out.get("partial")
    assert partial, f"挂起必须带 partial 断点, 否则主代理只见黑盒 error: {out}"
    assert partial.get("resumable") is True
    assert partial.get("exit_reason") == "llm_unavailable_suspended"
    assert partial.get("rounds_done") == 4
    assert "partial" in out and "files_read" in partial

    # 主代理真正看到的交接卡: 必须带 state 和"为什么" (last_words)
    card = spawn_mod._render_handoff_card(
        dict(partial, session_id=out.get("session_id") or "s-x"),
        state=out.get("state", ""),
    )
    assert "interrupted" in card, card
    assert "LLM" in card, f"交接卡应说明 LLM 不可用: {card}"


def test_spawn_first_call_timeout_carries_cause_and_budget(_hermetic_spawn):
    """B (2026-10-20): 首调超时走挂起 — cause/budget 必须进 partial, 文案可操作。

    旧口径 → state=error (等于判死); 新口径 → interrupted + cause=first_call_timeout,
    主代理据此决定"重派"还是"自己批量读"。
    """
    async def _first_call_timeout(**kw):
        return {
            "success": False,
            "answer": "",
            "error": "",
            "exit_reason": "llm_unavailable_suspended",
            "llm_suspended_cause": "first_call_timeout",
            "first_call_budget": 165.0,
            "iterations": 0,
        }

    _hermetic_spawn.setattr(react_mod, "run_react", _first_call_timeout)
    out = asyncio.run(spawn_mod.spawn_subagent(
        "分析项目结构", profile=AgentProfile.ANALYZE, timeout=5))

    assert out["success"] is False
    assert out["state"] == "interrupted", (
        f"首调超时不该判死 (error), 实际 {out.get('state')!r}")
    partial = out["partial"]
    assert partial["cause"] == "first_call_timeout"
    assert partial["budget_s"] == 165.0
    assert "可重派" in partial["last_words"], partial["last_words"]
    assert partial["resumable"] is True

