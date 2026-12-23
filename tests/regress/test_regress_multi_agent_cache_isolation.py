"""守卫: 多Agent循环检测 — 缓存按session分桶 (移交卡 P1)。

根因: 原 _cached_project_files 是全局 set，所有 Agent 共享。
当 Agent B 归还池子调用 reset() → clear_project_file_cache() 清空全局缓存，
导致正在执行的 Agent A 的缓存失效，被迫重新真读文件，循环计数器虚高被误杀。

修复: 改为按 session_id 分桶，各 Agent 缓存独立，reset() 只清自己的桶。
"""
import pytest
import os
import sys

# 确保能导入 cache 模块
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..', '..'))
from core.multi_agent_v2.tools.cache import (
    cache_files,
    is_file_cached,
    clear_project_file_cache,
    _cached_project_files,
)


class TestCacheSessionBucketing:
    """缓存按 session_id 分桶隔离测试。"""

    def setup_method(self):
        """每个测试前清空缓存。"""
        _cached_project_files.clear()

    def test_global_bucket_when_no_session(self) -> None:
        """无 session_id 时归入 '_global' 桶。"""
        cache_files({"/tmp/test.txt"}, session_id="")
        assert "_global" in _cached_project_files
        assert is_file_cached("/tmp/test.txt") is True

    def test_different_sessions_are_isolated(self) -> None:
        """不同 session 的缓存互不影响。"""
        # Agent A 注册自己的缓存
        cache_files({"/tmp/agent_a.txt"}, session_id="session_a")
        assert is_file_cached("/tmp/agent_a.txt", session_id="session_a") is True
        assert is_file_cached("/tmp/agent_a.txt", session_id="session_b") is False

        # Agent B 注册自己的缓存
        cache_files({"/tmp/agent_b.txt"}, session_id="session_b")
        assert is_file_cached("/tmp/agent_b.txt", session_id="session_b") is True
        assert is_file_cached("/tmp/agent_b.txt", session_id="session_a") is False

        # 两者互不可见
        assert is_file_cached("/tmp/agent_a.txt", session_id="session_b") is False
        assert is_file_cached("/tmp/agent_b.txt", session_id="session_a") is False

    def test_clear_only_affects_own_bucket(self) -> None:
        """clear_project_file_cache(session_id=X) 只清 X 的桶，不影响其他。"""
        # 注册两个 session 的缓存
        cache_files({"/tmp/file_a.txt"}, session_id="session_a")
        cache_files({"/tmp/file_b.txt"}, session_id="session_b")

        # 清 session_a
        clear_project_file_cache(session_id="session_a")

        # session_a 的缓存被清
        assert is_file_cached("/tmp/file_a.txt", session_id="session_a") is False
        # session_b 的缓存不受影响
        assert is_file_cached("/tmp/file_b.txt", session_id="session_b") is True

    def test_clear_all_when_no_session(self) -> None:
        """clear_project_file_cache() 无参数时清所有桶（兼容旧行为）。"""
        cache_files({"/tmp/file_a.txt"}, session_id="session_a")
        cache_files({"/tmp/file_b.txt"}, session_id="session_b")

        clear_project_file_cache()  # 无参数

        assert is_file_cached("/tmp/file_a.txt", session_id="session_a") is False
        assert is_file_cached("/tmp/file_b.txt", session_id="session_b") is False

    def test_backward_compatibility_no_session_param(self) -> None:
        """旧调用方式（无 session_id 参数）仍能工作。"""
        # 旧调用：cache_files(paths)
        cache_files({"/tmp/legacy.txt"})
        assert is_file_cached("/tmp/legacy.txt") is True

        # 旧调用：is_file_cached(path)
        assert is_file_cached("/tmp/legacy.txt") is True

        # 旧调用：clear_project_file_cache()
        clear_project_file_cache()
        assert is_file_cached("/tmp/legacy.txt") is False


class TestMultiAgentConcurrentScenario:
    """模拟多 Agent 并发场景 — 验证缓存隔离防止误杀。"""

    def setup_method(self):
        _cached_project_files.clear()

    def test_agent_b_reset_does_not_affect_agent_a_cache(self) -> None:
        """Agent B reset() 只清自己的桶，不影响 Agent A 的缓存。"""
        # Agent A 注册缓存
        cache_files({"/tmp/guidance.md"}, session_id="agent_a")
        assert is_file_cached("/tmp/guidance.md", session_id="agent_a") is True

        # Agent B reset（模拟 pool.release → agent.reset()）
        clear_project_file_cache(session_id="agent_b")

        # Agent A 的缓存不受影响
        assert is_file_cached("/tmp/guidance.md", session_id="agent_a") is True

    def test_agent_a_can_still_use_cache_after_agent_b_reset(self) -> None:
        """Agent B 归还池子后，Agent A 仍能命中缓存（不需重新真读）。"""
        # Agent A 读了指导文档，注册缓存
        cache_files({"/tmp/guidance.md"}, session_id="agent_a")

        # Agent B 完成，reset
        clear_project_file_cache(session_id="agent_b")

        # Agent A 再读同一文件 → 应命中缓存，不计数
        assert is_file_cached("/tmp/guidance.md", session_id="agent_a") is True

    def test_each_agent_has_independent_read_count(self) -> None:
        """每个 Agent 的缓存状态独立，不会因为其他 Agent 的操作而失效。"""
        # Agent A 注册缓存
        cache_files({"/tmp/shared.md"}, session_id="agent_a")
        # Agent B 注册缓存
        cache_files({"/tmp/shared.md"}, session_id="agent_b")

        # 两者都能看到自己的缓存
        assert is_file_cached("/tmp/shared.md", session_id="agent_a") is True
        assert is_file_cached("/tmp/shared.md", session_id="agent_b") is True

        # Agent B reset
        clear_project_file_cache(session_id="agent_b")

        # Agent A 的缓存仍在
        assert is_file_cached("/tmp/shared.md", session_id="agent_a") is True
        # Agent B 的缓存已清
        assert is_file_cached("/tmp/shared.md", session_id="agent_b") is False


class TestLoopDetectionCountingAccuracy:
    """循环检测计数准确性 — 缓存有效时不应重复真读。"""

    def setup_method(self):
        _cached_project_files.clear()

    def test_cached_file_not_counted_as_real_read(self) -> None:
        """缓存命中的 read_file 不应计入循环检测计数。

        注：实际计数在 middleware._read_file_paths，这里验证缓存机制正确性。
        如果缓存有效，tool_registry 会返回 [CACHED] 而不执行真读，
        middleware 不会收到 tool_result，计数不增加。
        """
        # 注册缓存
        cache_files({"/tmp/test.py"}, session_id="agent_1")

        # 缓存命中 → is_file_cached 返回 True
        assert is_file_cached("/tmp/test.py", session_id="agent_1") is True

        # 缓存未命中 → is_file_cached 返回 False
        assert is_file_cached("/tmp/other.py", session_id="agent_1") is False
