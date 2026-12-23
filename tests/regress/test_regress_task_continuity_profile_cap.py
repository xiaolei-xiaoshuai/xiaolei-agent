# tests/regress/test_regress_task_continuity_profile_cap.py
"""task_continuity 上轮任务无界堆积 的回归守卫

根因 (2026-10-07 用户画像体检): coordinator._record_task_continuation 只写不删,
每次中断会话 +1 条 "上轮任务: xxx (未完成, 待续)" — 单用户画像堆了 20 条
(全类别都是它) ≈700 字常驻注入, 占 🧠 记忆注入 1/3 全是过期烂尾任务垃圾。

修复位置:
  - core/memory/user_profile.py: UserProfile.prune_category(category, keep)
    按 updated_at 保留最新 keep 条, 删条走单源账本级联 (向量副本登记删)
  - core/memory/coordinator.py: _record_task_continuation 末尾
    profile.prune_category("task_continuity", keep=1)

本守卫锁死: "上轮任务只留最新 1 条, 老的随写随清"。
"""
import asyncio
import tempfile
from unittest.mock import patch, AsyncMock

from core.memory.user_profile import get_user_profile
from core.memory import user_profile as _up_mod


def _isolate(tmpdir):
    _up_mod._profiles = {}
    return _up_mod


def _finalize_pending(c, user_id, task):
    """跑一次 finalize, 末条是"请允许执行"在途表述 → 判定 pending 写账本"""
    with patch("core.memory.coordinator.MemoryCoordinator._get_session",
               return_value=None), \
         patch("core.memory.memory_middleware.get_memory_middleware") as mw:
        mw.return_value.process_turn = AsyncMock()
        asyncio.run(c.finalize(
            user_id, task=task,
            final_answer="好的, 请允许执行 write_file 完成报告生成",
            is_subagent=False,
        ))


def test_task_continuity_capped_at_one():
    """连续 3 次中断 finalize → 账本只留最新 1 条上轮任务 (防无界堆积)"""
    with tempfile.TemporaryDirectory() as tmp:
        _isolate(tmp)
        from core.memory.coordinator import MemoryCoordinator
        c = MemoryCoordinator()
        for t in ("任务A: 分析项目甲并生成报告", "任务B: 搜索百度热搜",
                  "任务C: 部署本地模型并压测"):
            _finalize_pending(c, "cap_user", t)

        p = get_user_profile("cap_user")
        tc = [f for f in p.facts if f.get("category") == "task_continuity"]
        assert len(tc) == 1, f"task_continuity 应只留 1 条, 实际 {len(tc)}"
        assert "任务C" in tc[0]["content"], "应保留最新一条 (任务C)"


def test_prune_category_keeps_newest():
    """prune_category(keep=1): 按 updated_at 保最新, 删最旧"""
    with tempfile.TemporaryDirectory() as tmp:
        _isolate(tmp)
        p = get_user_profile("prune_user")
        p.add_fact("上轮任务: 老任务一 (未完成, 待续)", category="task_continuity")
        p.add_fact("上轮任务: 老任务二 (未完成, 待续)", category="task_continuity")
        p.add_fact("上轮任务: 老任务三 (未完成, 待续)", category="task_continuity")
        assert len([f for f in p.facts
                    if f.get("category") == "task_continuity"]) == 3

        removed = p.prune_category("task_continuity", keep=1)
        assert removed == 2, "应删 2 条最旧"
        tc = [f for f in p.facts if f.get("category") == "task_continuity"]
        assert len(tc) == 1
        assert "老任务三" in tc[0]["content"]


def test_prune_other_categories_untouched():
    """prune 只动目标类别 — 真实用户事实/偏好不被误伤"""
    with tempfile.TemporaryDirectory() as tmp:
        _isolate(tmp)
        p = get_user_profile("mixed_user")
        p.add_fact("上轮任务: 甲 (未完成, 待续)", category="task_continuity")
        p.add_fact("上轮任务: 乙 (未完成, 待续)", category="task_continuity")
        p.add_fact("用户喜欢中文回复", category="fact")
        p.add_preference("偏好 Markdown 输出")

        p.prune_category("task_continuity", keep=1)
        cats = sorted(f.get("category") for f in p.facts)
        assert cats == ["fact", "task_continuity"], f"非目标类别被误伤: {p.facts}"
        assert len(p.preferences) == 1, "偏好不应被动"


def test_prune_registers_vector_cascade():
    """删条登记向量级联删 (单源账本 — 被删 fact_id 进 pending 清单治幽灵)"""
    with tempfile.TemporaryDirectory() as tmp:
        _isolate(tmp)
        p = get_user_profile("cascade_user")
        p.add_fact("上轮任务: 旧任务 (未完成, 待续)", category="task_continuity")
        old_fid = [f for f in p.facts
                   if f.get("category") == "task_continuity"][0]["fact_id"]
        p.add_fact("上轮任务: 新任务 (未完成, 待续)", category="task_continuity")

        p.prune_category("task_continuity", keep=1)
        assert old_fid in p.pending_vector_deletes, "被删 fact_id 应进级联删清单"
        assert p.is_ghost_fact(old_fid), "删后账本反查应判幽灵"
