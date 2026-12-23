# tests/regress/test_regress_fact_layer_schema.py
"""阶段 2 事实层 schema — 回归守卫

覆盖:
  1. agent_notes: 门控 + 去重 + char 限额 + consolidate + 注入块渲染
  2. fact_extractor: scope 分流(user/agent) + agent 侧放行 + user 侧门控
  3. vector: pitfall 入 VALID_CATEGORIES
  4. coordinator: 注入 agent_notes + 5 类 vector 过滤 + finalize 收敛
"""
import asyncio
import json
import tempfile

from core.memory.agent_notes import (
    AgentNotes, get_agent_notes, AGENT_NOTES_CHAR_LIMIT, _is_agent_trivial,
)
from core.memory.fact_extractor import _is_trivial_fact
from core.memory.vector_memory import VALID_CATEGORIES


# ── 1. agent_notes 笔记本 ───────────────────────────────────────────────────

def test_agent_notes_gate_blocks_tool_stream():
    """工具流水原文不进 agent 笔记本; 提炼后认知放行(含 'read_file' 等词不误杀)
    阶段 4: add 返回 fact_id(拦截 None, 通过 str)"""
    with tempfile.TemporaryDirectory() as tmp:
        n = AgentNotes("a1", base_dir=tmp)
        # 流水原文(带明确前缀) → 拦(None)
        assert n.add("[工具执行: read_file] exit_code: 0", "experience") is None
        assert n.add("exit_code: 1", "insight") is None
        # 提炼后的认知(即使含 read_file/成功 等词) → 放行(返回 fact_id)
        assert n.add("read_file 前应先 ls 确认路径", "pitfall") is not None
        assert n.add("成功的关键是加延迟", "experience") is not None
        assert len(n.pitfalls) == 1


def test_agent_notes_dedup_and_limit():
    """去重 + 超限强制 consolidate(保留最新 3 条)。阶段 4: 重复幂等返回同一 fact_id"""
    with tempfile.TemporaryDirectory() as tmp:
        n = AgentNotes("a2", base_dir=tmp)
        id1 = n.add("经验条目一", "experience")
        assert id1 is not None
        id2 = n.add("经验条目一", "experience")
        assert id2 == id1  # 去重(幂等)
        # 塞超限(每条 150 字 × 30 > 3000 限额)
        for i in range(30):
            n.add(f"经验条目第{i:02d}号_" + "知" * 140, "experience")
        assert n._agent_char_count() <= AGENT_NOTES_CHAR_LIMIT + 150
        assert len(n.experiences) < 30  # 确实删了最旧


def test_agent_notes_consolidate_to_one():
    """跨会话收敛到每类 1 条"""
    with tempfile.TemporaryDirectory() as tmp:
        n = AgentNotes("a3", base_dir=tmp)
        for i in range(10):
            n.add(f"教训条目第{i:02d}号_" + "避" * 140, "pitfall")
        n.add("洞察条目核心", "insight")
        removed = n.consolidate()
        assert len(n.pitfalls) == 1
        assert len(n.insights) == 1
        assert removed > 0


def test_agent_notes_prompt_block_render():
    """注入块渲染: 有内容时带【Agent 笔记】标记, 空时返回 ''"""
    with tempfile.TemporaryDirectory() as tmp:
        n = AgentNotes("a4", base_dir=tmp)
        assert n.to_system_prompt_block() == ""
        n.add("VS Code 调试器需 --inspect", "experience")
        block = n.to_system_prompt_block()
        assert "Agent 笔记" in block
        assert "VS Code 调试器需 --inspect" in block
        assert "经验:" in block


# ── 2. fact_extractor scope 分流 ────────────────────────────────────────────

def test_fact_scope_user_gate_unchanged():
    """user 侧门控不破坏(阶段 1 行为保留)"""
    assert _is_trivial_fact({"scope": "user", "type": "fact", "content": "帮我查北京天气"}) is True
    assert _is_trivial_fact({"scope": "user", "type": "preference", "content": "用户偏好 VS Code"}) is False


def test_fact_scope_agent_passes_cognition():
    """agent 侧: 提炼后的经验/洞察/教训放行"""
    assert _is_trivial_fact({"scope": "agent", "type": "pitfall", "content": "该 API 限流, 需加延迟"}) is False
    assert _is_trivial_fact({"scope": "agent", "type": "experience", "content": "先 git log 再 commit 有效"}) is False
    assert _is_trivial_fact({"scope": "agent", "type": "insight", "content": "并发要降低防 429"}) is False


def test_fact_scope_agent_blocks_raw_stream():
    """agent 侧: 未提炼的工具流水原文仍拦"""
    assert _is_trivial_fact({"scope": "agent", "type": "pitfall",
                            "content": "[工具执行: shell] exit_code: 1"}) is True
    assert _is_trivial_fact({"scope": "agent", "type": "experience",
                            "content": "exit_code: 0"}) is True


# ── 3. vector 加 pitfall ────────────────────────────────────────────────────

def test_vector_categories_include_pitfall():
    """pitfall 入有效类别(注入侧 5 类都能命中)"""
    assert "pitfall" in VALID_CATEGORIES
    assert "insight" in VALID_CATEGORIES


# ── 4. coordinator 注入 + 收敛 ─────────────────────────────────────────────

def test_coordinator_injects_agent_notes():
    """coordinator.get_context_for_llm 注入 agent_notes 块"""
    from core.memory.coordinator import MemoryCoordinator
    import core.memory.coordinator as _c

    # 用一个隔离的 user_id + 临时 base_dir 避免污染
    with tempfile.TemporaryDirectory() as tmp:
        from core.memory import agent_notes as _an
        orig = _an._notes
        _an._notes = {}  # 清单例
        try:
            n = _an.get_agent_notes("coord_test_user")
            # 把该 user 的笔记写到临时目录(重写 _path)
            n._path = _an.Path(tmp) / "coord_test_user.json"
            n._data["experiences"] = []
            n._data["insights"] = []
            n._data["pitfalls"] = []
            n.add("测试经验条目", "experience")
            _an._notes["coord_test_user"] = n

            # coordinator 缓存需清
            c = MemoryCoordinator()
            ctx = asyncio.run(c.get_context_for_llm("coord_test_user", "test"))
            assert "agent_notes" in ctx, f"注入块缺 agent_notes: {ctx[:200]}"
        finally:
            _an._notes = orig
