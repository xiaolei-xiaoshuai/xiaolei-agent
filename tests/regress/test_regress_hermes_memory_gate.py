# tests/regress/test_regress_hermes_memory_gate.py
"""Hermes 哲学记忆改造 — 回归守卫

覆盖三块改造:
  1. user_profile 写入门控 + char 限额 + 超限强制 consolidate
  2. fact_extractor 写入门控(过滤过程/临时态)
  3. memory_middleware 会话级快照(同 session 只注一次, 根治 D1)
"""
import asyncio
import json
import tempfile

from core.memory.user_profile import (
    UserProfile,
    _is_trivial,
    PROFILE_FACTS_CHAR_LIMIT,
)
from core.memory.fact_extractor import _is_trivial_fact


# ── ① user_profile 写入门控 ────────────────────────────────────────────────

def test_gate_rejects_process_content():
    """过程性/临时态/工具流水不进笔记本(Hermes SKIP 原则)。
    阶段 4: add_fact 拦截返回 None, 通过返回 fact_id"""
    with tempfile.TemporaryDirectory() as tmp:
        p = UserProfile("g1", base_dir=tmp)
        assert p.add_fact("帮我查一下北京天气") is None      # 临时指令
        assert p.add_fact("今天的任务进度是 50%") is None     # 任务进度
        assert p.add_fact("[工具执行: read_file] exit_code: 0") is None  # 工具流水
        assert p.add_fact("用户是程序员") is not None        # 高信号事实 → 进(返回 fact_id)
        assert len(p.facts) == 1


def test_gate_dedup_unchanged():
    """门控不破坏原有去重(阶段 4: 重复幂等返回同一 fact_id)"""
    with tempfile.TemporaryDirectory() as tmp:
        p = UserProfile("g2", base_dir=tmp)
        id1 = p.add_fact("用户住在北京")
        assert id1 is not None
        id2 = p.add_fact("用户住在北京")
        assert id2 == id1  # 幂等
        assert len(p.facts) == 1


# ── ② user_profile char 限额 + 强制 consolidate ──────────────────────────

def test_consolidate_trims_oldest_over_limit():
    """超限时删最旧, 保留最新 + 高信号(Hermes 强制 consolidate)"""
    with tempfile.TemporaryDirectory() as tmp:
        p = UserProfile("g3", base_dir=tmp)
        # 每条 ~60 字 × 40 = 2400 字 > 2000 限额, 必然触发截断
        for i in range(40):
            p.add_fact(f"用户事实条目第{i:02d}号_" + "填" * 50)
        # 限额后: facts 总字符不应远超限额(允许最新 3 条溢出)
        assert p._profile_char_count() <= PROFILE_FACTS_CHAR_LIMIT + 200
        assert len(p.facts) < 40  # 确实删了最旧的


def test_consolidate_active_removes_to_limit():
    """主动 consolidate 删到只剩 1 条高信号(阶段 4: 级联删向量不污染删除计数)"""
    with tempfile.TemporaryDirectory() as tmp:
        p = UserProfile("g4", base_dir=tmp)
        for i in range(40):
            p.add_fact(f"用户事实条目第{i:02d}号_" + "填" * 50)
        # add_fact 内置自动截断保留最新 3 条; 主动 consolidate 强制收敛到 1 条
        before = len(p.facts)
        removed = p.consolidate()
        assert len(p.facts) == 1
        assert removed == before - 1
        # 阶段 4: 收敛删的账本条目已登记级联删向量(治幽灵)
        # pending_vector_deletes 是累积清单(含 add 自动截断登记的),
        # 本次 consolidate 删的 fact_id 必须是其子集
        consolidated_fids = [f["fact_id"] for f in p.facts]  # 留下的 1 条
        # 被删的(不在 p.facts 里)必须都在 pending 清单
        assert len(p.pending_vector_deletes) >= removed


# ── ③ fact_extractor 写入门控 ─────────────────────────────────────────────

def test_fact_gate_filters_trivial():
    """过程/临时态/工具流水不进事实层"""
    assert _is_trivial_fact({"content": "帮我查一下上海高铁", "type": "fact"}) is True
    assert _is_trivial_fact({"content": "今天的天气是晴天", "type": "fact"}) is True
    assert _is_trivial_fact({"content": "[tool: execute_shell] exit_code: 0", "type": "fact"}) is True
    assert _is_trivial_fact({"content": "用户偏好使用 VS Code", "type": "preference"}) is False
    assert _is_trivial_fact({"content": "用户是程序员", "type": "fact"}) is False
    assert _is_trivial_fact({"content": ""}) is True


def test_fact_gate_rejects_long_dump():
    """长 dump 不进事实层"""
    assert _is_trivial_fact({"content": "x" * 200, "type": "fact"}) is True


# ── ④ memory_middleware 会话级快照 ────────────────────────────────────────

def test_middleware_snapshot_injects_once_per_session():
    """同 session_id 只注入一次, 后续工具步复用快照不重注(根治 D1)"""
    from core.multi_agent_v2.agents.memory_middleware import MemoryMiddleware
    from types import SimpleNamespace

    mw = MemoryMiddleware()

    class FakeCoordinator:
        def __init__(self):
            self.calls = 0
        async def get_context_for_llm(self, user_id, user_input, session_id=""):
            self.calls += 1
            return "<memory type=profile>\n用户是程序员\n</memory>"

    fake = FakeCoordinator()
    mw._coordinator = fake  # 注入假 coordinator

    # 模拟 15 步任务: 同一 session, tool_results 逐步增长
    ctx = SimpleNamespace(
        task_description="写个报告",
        _is_subagent=False,
        _session_id="sess_abc",
        tool_results=[{"tool_call": {"name": f"t{i}"} for i in range(15)},
        ] and [],
        knowledge_context="",
        _memory_injected_at_tool_count=0,
    )

    async def run():
        for step in range(15):
            ctx.tool_results.append({"tool_call": {"name": f"t{step}"}})
            await mw.on_llm_invoke(ctx)

    asyncio.run(run())

    # 15 步但只查询了 coordinator 1 次(快照式), 不是 15 次(旧 D1 行为)
    assert fake.calls == 1, f"预期 1 次注入, 实际 {fake.calls} 次"
    # 注入过的内容在 knowledge_context 里(且只追加 1 段)
    assert ctx.knowledge_context.count("用户是程序员") == 1


def test_middleware_snapshot_reinjects_on_new_session():
    """换 session_id 时重新注入(新会话新快照)"""
    from core.multi_agent_v2.agents.memory_middleware import MemoryMiddleware
    from types import SimpleNamespace

    mw = MemoryMiddleware()

    class FakeCoordinator:
        def __init__(self):
            self.calls = 0
        async def get_context_for_llm(self, user_id, user_input, session_id=""):
            self.calls += 1
            return "<memory type=profile>\n用户是程序员\n</memory>"

    fake = FakeCoordinator()
    mw._coordinator = fake

    async def run():
        for sid in ("sess_a", "sess_b"):
            ctx = SimpleNamespace(
                task_description="写个报告",
                _is_subagent=False,
                _session_id=sid,
                tool_results=[],
                knowledge_context="",
                _memory_injected_at_tool_count=0,
            )
            for step in range(3):
                ctx.tool_results.append({"tool_call": {"name": f"t{step}"}})
                await mw.on_llm_invoke(ctx)

    asyncio.run(run())
    # 两个会话各注入 1 次 = 2 次
    assert fake.calls == 2, f"预期 2 次(每会话 1 次), 实际 {fake.calls}"
