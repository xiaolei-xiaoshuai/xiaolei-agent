# tests/regress/test_regress_single_source_ledger.py
"""阶段 4 — 单源账本: 治幽灵向量 + fire-and-forget 丢 的回归守卫

Hermes 哲学: 记忆做成"账本"而非"录像带"。事实层(user_profile/agent_notes
JSON 账本)是唯一事实来源, vector_memory 只是召回索引。
本守卫覆盖四个一致性点:
  1. 账本级联删向量 — 账本 consolidate 删了旧条目, 向量副本一并清
  2. 向量回查账本 — 检索到向量时验证 fact_id 在账本还在, 孤儿跳过(治幽灵)
  3. fact_id 稳定 — 同一条事实重复 add 不产生新 id(幂等)
  4. fire-and-forget 兜底 — 缓冲写入有 atexit 落盘, 进程退出不丢
"""
import tempfile
import threading
import time

from core.memory.user_profile import UserProfile
from core.memory.agent_notes import AgentNotes


# ── 1. 账本级联删向量 ─────────────────────────────────────────────────────

def test_consolidate_cascades_vector_delete():
    """账本 consolidate 删旧条目时, 对应向量 fact_id 登记级联删"""
    with tempfile.TemporaryDirectory() as tmp:
        p = UserProfile("ledger_user", base_dir=tmp)
        # 写 5 条短事实(每条 < 80 字, 不被"长 dump"拦)
        for i in range(5):
            r = p.add_fact(f"测试事实编号{i}")
            assert r is not None, f"第{i}条应成功入库"
        assert len(p.facts) == 5
        # consolidate 收敛到 1 条
        removed = p.consolidate()
        assert removed >= 4, f"应删 4 条, 实际删 {removed}"
        # 被删条目的 fact_id 应登记进"待删向量"
        assert len(p.pending_vector_deletes) >= 4
        # 账本只剩 1 条核心事实
        assert len(p.facts) == 1
        # 回查: 删掉的是幽灵, 留下的是活的
        alive_fid = p.facts[0]["fact_id"]
        assert p.is_ghost_fact(alive_fid) is False
        for gone in p.pending_vector_deletes:
            assert p.is_ghost_fact(gone) is True


def test_remove_fact_cascades_vector_delete():
    """remove_fact 删账本时, 向量级联删登记"""
    with tempfile.TemporaryDirectory() as tmp:
        p = UserProfile("ledger_rm", base_dir=tmp)
        p.add_fact("要删的事实内容")
        p.remove_fact("要删的事实")
        assert len(p.pending_vector_deletes) == 1


# ── 2. 向量回查账本(治幽灵) ───────────────────────────────────────────────

def test_vector_recall_validates_against_ledger():
    """vector_memory 检索时回查账本: 孤儿 fact_id 跳过"""
    with tempfile.TemporaryDirectory() as tmp:
        p = UserProfile("ghost_user", base_dir=tmp)
        fid = p.add_fact("用户是程序员")
        # 模拟账本删了这条但向量还在(幽灵场景)
        p.remove_fact("用户是程序员")
        # vector_memory 拿到 fact_id 回查账本 → 应判定为幽灵
        is_ghost = p.is_ghost_fact(fid)
        assert is_ghost is True
        # 账本还活着的 fact_id 不是幽灵
        fid2 = p.add_fact("用户用 Python 写 ML")
        assert p.is_ghost_fact(fid2) is False


# ── 3. fact_id 幂等 ────────────────────────────────────────────────────────

def test_add_fact_idempotent_same_id():
    """同一条事实重复 add 不产生新 fact_id(幂等去重)"""
    with tempfile.TemporaryDirectory() as tmp:
        p = UserProfile("idem_user", base_dir=tmp)
        id1 = p.add_fact("用户偏好深色主题")
        assert id1 is not None  # 首条成功
        # 重复 add 相同内容 → 返回既有 id 或 False, 但不能新增条目
        dup = p.add_fact("用户偏好深色主题")
        assert len(p.facts) == 1  # 仍 1 条
        # 新内容生成新 id
        id2 = p.add_fact("用户住在北京")
        assert id2 is not None and id2 != id1
        assert len(p.facts) == 2


def test_agent_notes_add_returns_fact_id():
    """agent_notes add 也返回稳定 fact_id(与 user_profile 对称)"""
    with tempfile.TemporaryDirectory() as tmp:
        n = AgentNotes("idem_agent", base_dir=tmp)
        fid = n.add("先 git log 确认再 commit 有效", category="experience")
        assert fid is not None
        n.add("先 git log 确认再 commit 有效", category="experience")  # 重复
        assert len(n.experiences) == 1


# ── 4. fire-and-forget 兜底(缓冲落盘) ─────────────────────────────────────

def test_vector_buffer_atexit_flush():
    """VectorMemoryStore 注册了 atexit 兜底(缓冲写不丢 + 级联删消费)"""
    from core.memory import vector_memory as vm_mod
    with tempfile.TemporaryDirectory() as tmp:
        # EMBEDDING_MODEL=local 避免拉 sentence-transformers(快, 离线)
        store = vm_mod.VectorMemoryStore(persist_dir=tmp)
        # 标志位: __init__ 里成功注册了 atexit flush 兜底
        assert store._atexit_registered, "VectorMemoryStore 必须注册 atexit 兜底"
