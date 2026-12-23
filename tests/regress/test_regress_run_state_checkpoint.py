"""回归守卫: 运行痕迹 runs/<sid>/ 的写侧纪律（环境即记忆·第一步）。

守四件事:

1. `task.md` 是"原任务锚" —— 只写一次, 重跑/续接不能改写它
2. `notes.md` 每轮覆盖, 内容可被读（轮次/工具数/已写文件/最近几步）
3. `evidence.md` 只追加并截断到末 100 行（不无界膨胀）
4. 子代理 / 空会话: 一个字节都不写（防 runs/ 目录爆炸）

外加: 任何写失败都不能影响主流程（痕迹是兜底设施, 不是主流程的一部分）。
"""

import json

from core.memory import run_state
from core.memory.session_db_standard import StandardSessionDB
from core.multi_agent_v2.agents.middleware import RunContext

SID = "trace001"


def _ctx(task: str = "搜索百度热搜并写报告", sid: str = SID) -> RunContext:
    ctx = RunContext(task)
    ctx._session_id = sid
    ctx.max_iterations = 10
    ctx.react_depth = 2
    ctx.tool_results = [
        {"tool_call": {"name": "web_search", "arguments": {"query": "热搜"}},
         "success": True, "result": {"ok": True}},
        {"tool_call": {"name": "write_file", "arguments": {"path": "/tmp/报告.md"}},
         "success": True, "result": {"ok": True}},
        {"tool_call": {"name": "read_file", "arguments": {"path": "/tmp/无.md"}},
         "success": False, "result": {"error": "not found"}},
    ]
    return ctx


def _register(sid: str = SID) -> None:
    StandardSessionDB().upsert(sid, status="running", meta={"task": "搜索百度热搜并写报告"})


class TestTaskAnchor:
    def test_task_md_written_once(self):
        assert run_state.init_run("原始任务", SID) is True
        p = run_state.run_dir(SID) / "task.md"
        first = p.read_text(encoding="utf-8")
        assert "原始任务" in first

        run_state.init_run("被改写的新任务", SID)  # 幂等: 不覆盖
        assert p.read_text(encoding="utf-8") == first

    def test_empty_sid_noop(self):
        assert run_state.init_run("任务", "") is False
        assert run_state.is_run_dir("") is False


class TestInitialNotes:
    """2026-10-27 真机: 第 0 轮就被 Ctrl-C 时, 续接只有 task.md、没有任何进度线索。

    修法: 开工时顺手落一份"第 0 轮还没动手"的 notes.md（已存在则不覆盖）。
    """

    def test_init_writes_zero_round_notes(self):
        assert run_state.init_run("搜索百度热搜", SID) is True
        notes = run_state.run_dir(SID) / "notes.md"
        assert notes.exists(), "开工就要有进度快照, 否则第 0 轮被打断就只剩 task.md"
        text = notes.read_text(encoding="utf-8")
        assert "轮次: 0" in text
        assert "还没有任何工具调用" in text
        assert "不要据此假设任务已完成" in text

    def test_init_does_not_overwrite_existing_notes(self):
        run_state.init_run("搜索百度热搜", SID)
        notes = run_state.run_dir(SID) / "notes.md"
        notes.write_text("# 进度快照\n- 轮次: 3\n- 已有真实进度\n", encoding="utf-8")
        run_state.init_run("搜索百度热搜", SID)  # 再跑一次(续接/重试)
        assert "已有真实进度" in notes.read_text(encoding="utf-8")


class TestCheckpoint:
    def test_notes_contains_progress(self):
        _register()
        run_state.checkpoint(_ctx())
        notes = (run_state.run_dir(SID) / "notes.md").read_text(encoding="utf-8")
        assert "- 轮次: 2/10" in notes
        assert "成功 2 / 失败 1" in notes
        assert "web_search" in notes and "write_file" in notes
        assert "不要据此假设任务已完成" in notes

    def test_meta_patched_not_wiped(self):
        _register()
        run_state.checkpoint(_ctx())
        row = StandardSessionDB().get_session_row(SID)
        meta = json.loads(row["meta_json"])
        assert meta["task"] == "搜索百度热搜并写报告", "task 不能被 checkpoint 冲掉"
        assert meta["rounds_done"] == 2

    def test_subagent_skips(self):
        _register()
        ctx = _ctx()
        ctx._is_subagent = True
        run_state.checkpoint(ctx)
        assert not run_state.is_run_dir(SID)

    def test_write_failure_does_not_raise(self, monkeypatch):
        _register()
        def _boom(*a, **k):
            raise OSError("disk full")
        monkeypatch.setattr(run_state, "_write_text", _boom)
        assert run_state.checkpoint(_ctx()) is True, "写失败只能记日志, 不能抛给主流程"


class TestEvidence:
    def test_appends_one_line_per_tool(self):
        run_state.append_evidence(_ctx(), "web_search", True, {"query": "热搜"}, {"ok": True})
        run_state.append_evidence(_ctx(), "read_file", False, {"path": "/tmp/x.md"}, {"error": "no"})
        text = (run_state.run_dir(SID) / "evidence.md").read_text(encoding="utf-8")
        assert "web_search ✅" in text
        assert "read_file ❌" in text
        assert "热搜" in text

    def test_trims_to_last_100(self):
        for i in range(120):
            run_state.append_evidence(_ctx(), f"tool_{i}", True, {"path": f"/tmp/{i}"}, {})
        lines = (run_state.run_dir(SID) / "evidence.md").read_text(encoding="utf-8").splitlines()
        body = [ln for ln in lines if ln.startswith("- [")]
        assert len(body) == 100, f"必须截到 100 行, 实际 {len(body)}"
        assert "tool_119" in body[-1]

    def test_subagent_skips(self):
        ctx = _ctx()
        ctx._is_subagent = True
        run_state.append_evidence(ctx, "web_search", True, {"query": "x"}, {})
        assert not run_state.is_run_dir(SID)


class TestDoneMarker:
    def test_mark_and_check(self):
        assert run_state.is_done(SID) is False
        run_state.mark_done(SID, "completed_with_answer")
        assert run_state.is_done(SID) is True
        text = (run_state.run_dir(SID) / "done").read_text(encoding="utf-8")
        assert "completed_with_answer" in text
