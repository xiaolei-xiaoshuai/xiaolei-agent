# tests/regress/test_regress_task_continuity_ledger.py
"""阶段 5 — 跨会话任务延续账本 的回归守卫

真实 CLI 验证发现: 用户说"OK 就这么执行吧"(跨会话), LLM 靠
search_history 捞历史 → 历史多触发 LLM 压缩超时 → 退回模板摘要
把"上轮任务=deepseek-harness 写报告"糊掉 → LLM 反问用户。

治本: 每轮 finalize 时把"上轮任务 + 是否完成 + 产物路径"作为一条
高信号事实写进 user_profile 账本(带 fact_id), 新会话开头注入时
账本直接兜底, 不依赖压缩摘要。
"""
import asyncio
import tempfile
import json
from unittest.mock import patch, AsyncMock

from core.memory.user_profile import UserProfile, get_user_profile
from core.memory import user_profile as _up_mod


def _isolate_profiles(tmpdir):
    """隔离 user_profile 单例到临时目录"""
    _up_mod._profiles = {}
    return _up_mod


# ── 1. finalize 写任务延续事实 ─────────────────────────────────────────────

def test_finalize_records_task_continuation():
    """finalize 时, 把上轮任务状态写进账本(带 fact_id)"""
    with tempfile.TemporaryDirectory() as tmp:
        _isolate_profiles(tmp)
        from core.memory.coordinator import MemoryCoordinator
        c = MemoryCoordinator()

        with patch("core.memory.coordinator.MemoryCoordinator._get_session",
                   return_value=None), \
             patch("core.memory.memory_middleware.get_memory_middleware") as mw_mock:
            mw_mock.return_value.process_turn = AsyncMock()
            asyncio.run(c.finalize(
                "cont_user",
                task="分析 /Users/x/deepseek-harness 并生成报告",
                final_answer="如需将本报告写入桌面，请允许执行 write_file",
                is_subagent=False,
            ))

        p = get_user_profile("cont_user")
        task_facts = [f for f in p.facts
                       if "deepseek-harness" in f["content"] or "生成报告" in f["content"]]
        assert len(task_facts) >= 1, "finalize 应把任务延续写进账本"
        assert task_facts[0].get("fact_id"), "任务延续事实应带 fact_id"


def test_finalize_not_recorded_for_subagent():
    """子代理 finalize 不写任务延续账本(子代理不算用户任务)"""
    with tempfile.TemporaryDirectory() as tmp:
        _isolate_profiles(tmp)
        from core.memory.coordinator import MemoryCoordinator
        c = MemoryCoordinator()
        with patch("core.memory.coordinator.MemoryCoordinator._get_session",
                   return_value=None):
            asyncio.run(c.finalize(
                "sub_user", task="子代理探索任务", final_answer="完成",
                is_subagent=True,
            ))
        p = get_user_profile("sub_user")
        assert len(p.facts) == 0, "子代理不写任务延续"


# ── 2. 注入侧: 账本任务延续被注入 ──────────────────────────────────────────

def test_task_continuation_injected_on_new_session():
    """新会话 get_context_for_llm 注入时, 账本里的任务延续事实可见"""
    with tempfile.TemporaryDirectory() as tmp:
        _isolate_profiles(tmp)
        # 模拟上轮 finalize 写了一条任务延续
        p = get_user_profile("inj_user")
        p.add_fact("上轮任务: 分析 deepseek-harness 并生成报告到桌面",
                   category="task_continuity")

        from core.memory.coordinator import MemoryCoordinator
        c = MemoryCoordinator()
        # 清缓存, 重新注
        c._cache_profile = ""
        ctx = asyncio.run(c.get_context_for_llm(
            "inj_user", "OK 就这么执行吧", session_id="new_sess"))
        assert "deepseek-harness" in ctx, "新会话注入应含上轮任务延续"


# ── 3. 去重: 同类任务不重复堆账本 ─────────────────────────────────────────

def test_task_continuation_dedup():
    """同类任务延续不重复堆(幂等去重)"""
    with tempfile.TemporaryDirectory() as tmp:
        _isolate_profiles(tmp)
        p = get_user_profile("dedup_user")
        # 模拟两轮写同类任务
        fid1 = p.add_fact("上轮任务: 分析 X 生成报告", category="task_continuity")
        fid2 = p.add_fact("上轮任务: 分析 X 生成报告", category="task_continuity")
        assert fid1 == fid2  # 幂等, 不新增
        assert len(p.facts) == 1


# ── 4. 结构信号: 中断/悬空工具 优先于正则判"在途" (对标 Hermes H9) ────────

def test_structural_inflight_exit_reason():
    """exit_reason=interrupted → 即使 final_answer 说'已生成'也判在途(结构优先)"""
    with tempfile.TemporaryDirectory() as tmp:
        _isolate_profiles(tmp)
        from core.memory.coordinator import MemoryCoordinator
        c = MemoryCoordinator()
        c._record_task_continuation(
            "struct1", "分析 deepseek 生成报告",
            "报告已生成在桌面 report.md",  # 文本看着像完成
            exit_reason="interrupted",  # 但实际被中断
        )
        p = get_user_profile("struct1")
        assert any("task_continuity" in str(f.get("category", "")) for f in p.facts), \
            "exit_reason=interrupted 应判在途并写账本(结构信号优先于文本)"


def test_structural_inflight_pending_tool_calls():
    """pending_tool_calls>0(悬空工具调用) → 任务在途, 写账本"""
    with tempfile.TemporaryDirectory() as tmp:
        _isolate_profiles(tmp)
        from core.memory.coordinator import MemoryCoordinator
        c = MemoryCoordinator()
        c._record_task_continuation(
            "struct2", "分析 deepseek 生成报告",
            "好的, 我这就去读文件",  # 没命中任何完成信号
            pending_tool_calls=2,
        )
        p = get_user_profile("struct2")
        assert any("task_continuity" in str(f.get("category", "")) for f in p.facts), \
            "悬空 tool_calls 应判在途"


def test_structural_not_inflight_when_clean():
    """正常完成(无结构信号 + 文本含'已完成') → 不写账本"""
    with tempfile.TemporaryDirectory() as tmp:
        _isolate_profiles(tmp)
        from core.memory.coordinator import MemoryCoordinator
        c = MemoryCoordinator()
        c._record_task_continuation(
            "clean1", "生成报告", "已完成所有步骤, 报告在桌面",
        )
        p = get_user_profile("clean1")
        assert not any("task_continuity" in str(f.get("category", "")) for f in p.facts), \
            "正常完成不应写账本"


def test_regex_fallback_inflight():
    """无结构信号时, 正则兜底接住'委托子代理'类在途结尾"""
    with tempfile.TemporaryDirectory() as tmp:
        _isolate_profiles(tmp)
        from core.memory.coordinator import MemoryCoordinator
        c = MemoryCoordinator()
        c._record_task_continuation(
            "regex1", "分析 deepseek 生成报告",
            "让我直接委托子代理来处理这个复杂的项目分析任务。",  # e2e 真实结尾
        )
        p = get_user_profile("regex1")
        assert any("task_continuity" in str(f.get("category", "")) for f in p.facts), \
            "'委托子代理'结尾应被正则兜底接住"

