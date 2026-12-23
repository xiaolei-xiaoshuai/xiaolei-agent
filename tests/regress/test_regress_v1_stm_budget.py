# tests/regress/test_regress_v1_stm_budget.py
"""V1-F1 回归守卫 — STM 注入 token 预算制, 废除"最后 5 条 + 200 字"硬截断

诊断报告 1.1: coordinator 读路径 `short_term[-5:]` 硬编码 + 每条 `[:200]`,
长任务 (30 次工具调用) LLM 只看到最后 5 条残影 → "截断式遗忘"。
修复:
  1. STM 层 get_context 按 max_tokens 预算注入 (倒序保留最新, meta/摘要保留);
     预算淘汰旧 raw 时追加 [记忆边界] 提示 — 变"可查询式遗忘" (search_history)。
  2. coordinator.get_context_for_llm 去掉 [-5:] 硬帽: user/assistant 行放宽到
     500 字 (不再 200), 工具行走 V1-F2 压缩单行, 整段注入受 1500 token 预算约束。

hermetic: MEMORY_ROOT 重定向 tmp_path + VectorMemoryStore stub, 不碰生产目录。
"""
import asyncio

import pytest

import core.memory.short_term_memory as stm_mod
import core.memory.vector_memory as vm_mod
from core.memory.short_term_memory import ShortTermMemoryManager


class _StubVectorMemoryStore:
    """测试用 stub: 不碰真实向量库, 立即返回 False 跳过 vector 段"""

    def wait_for_collection(self, timeout=None):
        return False


@pytest.fixture()
def stm(tmp_path, monkeypatch):
    monkeypatch.setattr(stm_mod, "MEMORY_ROOT", tmp_path)
    monkeypatch.setattr(vm_mod, "VectorMemoryStore", _StubVectorMemoryStore)
    # tool_result_keep 拉高, 避免 micro-compact 删测试写入的工具流水
    return ShortTermMemoryManager(tool_result_keep=500)


class TestStmTokenBudget:
    def test_injection_count_budget_driven_not_hard_5(self, stm):
        """30 条 raw → 注入行数由 keep_raw+预算决定 (>5), 旧实现恒为 5"""
        uid = "v1_budget_user"
        for i in range(30):
            stm.add(uid, "user" if i % 2 == 0 else "assistant", f"第{i:02d}条: 观察项目结构记录")
        ctx = stm.get_context(uid, max_tokens=600, include_tool=True)
        normal = [m for m in ctx if m["role"] in ("user", "assistant")]
        assert len(normal) > 5, f"应注入 >5 条 (keep_raw 内全部), 实际 {len(normal)}"
        assert len(normal) < 30, "超过 keep_raw 的旧 raw 不应原样全注入"

    def test_eviction_appends_memory_boundary_hint(self, stm):
        """预算挤掉旧 raw → 必须追加 [记忆边界] 提示, 指向 search_history"""
        uid = "v1_hint_user"
        # 每条约 150 token × 最近 10 条 = 1500 > 600 预算 → 必然淘汰
        for i in range(30):
            stm.add(uid, "user" if i % 2 == 0 else "assistant", f"第{i:02d}条 " + "上下文填充" * 25)
        ctx = stm.get_context(uid, max_tokens=600, include_tool=True)
        hints = [m for m in ctx if "[记忆边界]" in str(m.get("content", ""))]
        assert hints, "预算淘汰 raw 条目时必须追加 [记忆边界] 提示"
        assert any("search_history" in m["content"] for m in hints), \
            "提示应指向 search_history (可查询式遗忘)"


class TestCoordinatorStmInjection:
    """coordinator 读路径: 预算 + 行长放宽 (不再 [-5:] / [:200])"""

    def test_injection_not_capped_at_5_lines(self, stm, monkeypatch):
        uid = "v1_coord_user"
        for i in range(30):
            stm.add(uid, "user" if i % 2 == 0 else "assistant", f"第{i:02d}条 " + "内容填充" * 12)
        # 300 字长文 — 旧 [:200] 会截掉后 100 字, 新 500 上限内完整保留
        long_text = "关键结论" * 75
        stm.add(uid, "assistant", long_text)

        from core.memory.coordinator import MemoryCoordinator
        out = asyncio.run(MemoryCoordinator().get_context_for_llm(uid, "继续"))
        assert "<memory type=short_term>" in out
        injected = [l for l in out.splitlines()
                    if l.startswith("  [user]") or l.startswith("  [assistant]")]
        assert len(injected) > 5, f"coordinator 注入行数 {len(injected)} ≤ 5, 硬帽还在"
        assert long_text[:300] in out, "500 字上限内不应截断 (旧 [:200] 会截)"

    def test_truncation_hint_reachable(self, stm, monkeypatch):
        """coordinator 1500 预算下 30 条长文 → [记忆边界] 提示进入注入块"""
        uid = "v1_coord_hint_user"
        for i in range(30):
            stm.add(uid, "user" if i % 2 == 0 else "assistant", f"第{i:02d}条 " + "长文填充" * 30)
        from core.memory.coordinator import MemoryCoordinator
        out = asyncio.run(MemoryCoordinator().get_context_for_llm(uid, "x"))
        assert "[记忆边界]" in out, "预算淘汰时应把 [记忆边界] 提示喂给 LLM"
