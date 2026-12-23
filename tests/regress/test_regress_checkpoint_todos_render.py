"""
回归测试：Compaction Checkpoint todos 三段式渲染 (P0①)

验证：
1. sync_todos 接受 list[dict] (content/status)，同步到当前段状态
2. sync_todos 兼容旧 list[str] 形态 (裸串 = pending)
3. sync_todos 兼容 tuple 形态 (content, status)
4. _render_todos_block 三段式：✅ 已完成 / ⏳ 进行中 / 📋 待执行
5. render_for_prompt active 段包含 todos block
6. todo 带 reason 字段，渲染时显示「content（reason）」
7. 空 todos 渲染为空字符串 (不输出)
8. 混合 dict/str/tuple 形态统一归一化
"""

import pytest
from core.memory.compaction_checkpoint import (
    CompactionManager,
    CompressedSession,
    CompactionSegment,
    CompactionCheckpoint,
    SessionState,
    get_compaction_manager,
    reset_compaction_manager,
)


@pytest.fixture(autouse=True)
def _clean_manager():
    reset_compaction_manager()
    yield
    reset_compaction_manager()


class TestSyncTodos:
    def test_sync_todos_list_of_dict(self):
        mgr = CompactionManager()
        mgr.sync_todos([
            {"content": "写模块 A", "status": "completed"},
            {"content": "写模块 B", "status": "in_progress"},
            {"content": "写模块 C", "status": "pending"},
        ])
        todos = mgr._pending_state.active_todos
        assert len(todos) == 3
        assert todos[0] == {"content": "写模块 A", "status": "completed"}
        assert todos[1] == {"content": "写模块 B", "status": "in_progress"}
        assert todos[2] == {"content": "写模块 C", "status": "pending"}

    def test_sync_todos_list_of_str_legacy(self):
        mgr = CompactionManager()
        mgr.sync_todos(["写模块 A", "写模块 B"])
        todos = mgr._pending_state.active_todos
        assert len(todos) == 2
        assert todos[0] == {"content": "写模块 A", "status": "pending"}
        assert todos[1] == {"content": "写模块 B", "status": "pending"}

    def test_sync_todos_tuple_form(self):
        mgr = CompactionManager()
        mgr.sync_todos([("写模块 A", "completed"), ("写模块 B", "pending")])
        todos = mgr._pending_state.active_todos
        assert len(todos) == 2
        assert todos[0] == {"content": "写模块 A", "status": "completed"}
        assert todos[1] == {"content": "写模块 B", "status": "pending"}

    def test_sync_todos_empty(self):
        mgr = CompactionManager()
        mgr.sync_todos([])
        assert mgr._pending_state.active_todos == []

    def test_sync_todos_mixed_shapes(self):
        mgr = CompactionManager()
        mgr.sync_todos([
            "裸串待办",
            {"content": "dict 待办", "status": "completed"},
            ("tuple 待办", "in_progress"),
        ])
        todos = mgr._pending_state.active_todos
        assert len(todos) == 3
        assert todos[0] == {"content": "裸串待办", "status": "pending"}
        assert todos[1] == {"content": "dict 待办", "status": "completed"}
        assert todos[2] == {"content": "tuple 待办", "status": "in_progress"}


class TestRenderTodosBlock:
    def test_render_three_phase(self):
        sess = CompressedSession(segments=[])
        block = sess._render_todos_block([
            {"content": "已做完的", "status": "completed"},
            {"content": "正在做的", "status": "in_progress"},
            {"content": "待做的", "status": "pending"},
        ])
        assert "✅ 已完成" in block
        assert "⏳ 进行中" in block
        assert "📋 待执行" in block
        assert "已做完的" in block
        assert "正在做的" in block
        assert "待做的" in block

    def test_render_with_reason(self):
        sess = CompressedSession(segments=[])
        block = sess._render_todos_block([
            {"content": "写接口", "status": "completed", "reason": "已通过单测"},
        ])
        assert "写接口（已通过单测）" in block

    def test_render_empty_returns_empty(self):
        sess = CompressedSession(segments=[])
        assert sess._render_todos_block([]) == ""
        assert sess._render_todos_block(None) == ""

    def test_render_done_status_counts_as_completed(self):
        # "done" 应该也被识别为完成 (todo_is_done)
        sess = CompressedSession(segments=[])
        block = sess._render_todos_block([
            {"content": "done 项", "status": "done"},
        ])
        assert "✅ 已完成" in block
        assert "done 项" in block


class TestRenderForPromptActiveSegment:
    def test_active_segment_includes_todos(self):
        mgr = CompactionManager()
        mgr.sync_todos([
            {"content": "实现功能 X", "status": "in_progress"},
            {"content": "写单测", "status": "pending"},
        ])
        cp = CompactionCheckpoint(
            summary="active 段摘要",
            tool_calls=[],
            state=SessionState(phase="coding", next_action="继续", active_todos=[
                {"content": "实现功能 X", "status": "in_progress"},
                {"content": "写单测", "status": "pending"},
            ]),
            timestamp=1000.0,
            token_estimate=50,
        )
        session = CompressedSession(segments=[
            CompactionSegment(seg_type="active", content=cp, token_estimate=50),
        ])
        rendered = session.render_for_prompt()
        assert "[当前段原文]" in rendered
        assert "⏳ 进行中" in rendered
        assert "📋 待执行" in rendered
        assert "实现功能 X" in rendered
        assert "写单测" in rendered

    def test_active_segment_no_todos_omits_block(self):
        mgr = CompactionManager()
        cp = CompactionCheckpoint(
            summary="无待办",
            tool_calls=[],
            state=SessionState(phase="coding", next_action="继续"),
            timestamp=1000.0,
            token_estimate=50,
        )
        session = CompressedSession(segments=[
            CompactionSegment(seg_type="active", content=cp, token_estimate=50),
        ])
        rendered = session.render_for_prompt()
        assert "Todos:" not in rendered
