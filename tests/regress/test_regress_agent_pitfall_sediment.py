# tests/regress/test_regress_agent_pitfall_sediment.py
"""阶段 2 方案 B — 工具失败自动沉淀 pitfall 进 agent_notes 的回归守卫

真实 CLI 验证发现: fact_extractor 只吃"用户说的话", 不接工具执行结果,
导致 AGENT 本空转(notes/ 目录从未创建)。方案 B: 工具失败时代码直接
结构化记一条 pitfall, 不靠 LLM 猜。
"""
import asyncio
import tempfile

from core.memory.coordinator import MemoryCoordinator
from core.memory import agent_notes as _an


def _isolate_notes(tmpdir):
    """隔离 agent_notes 单例到临时目录, 避免污染真实数据"""
    _an._notes = {}
    notes = _an.AgentNotes("pit_test", base_dir=tmpdir)
    _an._notes["pit_test"] = notes
    return notes


def _run(c, tool, success, raw):
    return asyncio.run(c.record_tool(tool, success, raw, 1, False, "pit_test"))


def test_nontrivial_tool_failure_sediments_pitfall():
    """非琐碎工具失败 → 沉淀 pitfall"""
    with tempfile.TemporaryDirectory() as tmp:
        notes = _isolate_notes(tmp)
        c = MemoryCoordinator()
        _run(c, "write_file", False, {"error": "permission denied: /root/x.txt"})
        assert len(notes.pitfalls) == 1
        assert "write_file 失败" in notes.pitfalls[0]["content"]


def test_trivial_tool_failure_blocked():
    """琐碎工具(search_files 等)失败 → 不沉淀, 避免淹没笔记本"""
    with tempfile.TemporaryDirectory() as tmp:
        notes = _isolate_notes(tmp)
        c = MemoryCoordinator()
        _run(c, "search_files", False, {"error": "no match found"})
        _run(c, "grep", False, {"error": "not found"})
        assert len(notes.pitfalls) == 0


def test_read_file_missing_sediments():
    """read_file 文件不存在(最常见 pitfall) → 放行沉淀"""
    with tempfile.TemporaryDirectory() as tmp:
        notes = _isolate_notes(tmp)
        c = MemoryCoordinator()
        _run(c, "read_file", False, {"error": "No such file: /tmp/none.txt"})
        assert len(notes.pitfalls) == 1
        assert "read_file 失败" in notes.pitfalls[0]["content"]


def test_success_tool_no_pitfall():
    """成功工具 → 不记 pitfall"""
    with tempfile.TemporaryDirectory() as tmp:
        notes = _isolate_notes(tmp)
        c = MemoryCoordinator()
        _run(c, "write_file", True, {"result": "ok"})
        _run(c, "execute_shell", True, {"exit_code": 0})
        assert len(notes.pitfalls) == 0


def test_short_error_not_sedimented():
    """无实质错误信息(太短) → 不记"""
    with tempfile.TemporaryDirectory() as tmp:
        notes = _isolate_notes(tmp)
        c = MemoryCoordinator()
        _run(c, "edit_file", False, {"error": "x"})  # 短于 8 字符
        assert len(notes.pitfalls) == 0


def test_subagent_failure_not_sedimented():
    """子代理工具失败 → 不进笔记本(子代理不记)"""
    with tempfile.TemporaryDirectory() as tmp:
        notes = _isolate_notes(tmp)
        c = MemoryCoordinator()
        # is_subagent=True → record_tool 直接返回, 不沉淀
        asyncio.run(c.record_tool("write_file", False,
                                   {"error": "perm denied"}, 1, True, "pit_test"))
        assert len(notes.pitfalls) == 0


def test_pitfall_rendered_in_injection_block():
    """pitfall 进注入块的'教训'段"""
    with tempfile.TemporaryDirectory() as tmp:
        notes = _isolate_notes(tmp)
        c = MemoryCoordinator()
        _run(c, "write_file", False, {"error": "disk full"})
        block = notes.to_system_prompt_block()
        assert "教训:" in block
        assert "disk full" in block
