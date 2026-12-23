# tests/regress/test_regress_v1_subagent_ledger_summary.py
"""V1-F7 回归守卫 — 子代理完成时写 1 条台账摘要 (主代理可"翻子代理干了啥")

诊断复核"待议项": 子代理逐工具流水按设计 (N1-写侧) 不进台账防膨胀,
但子代理完成后的 ground truth 摘要没入账 — 主代理/s后续会话用
search_history 翻"刚才子代理干了什么/产出了哪些文件/为什么失败"翻不到。
修复: spawn_subagent 完成点写 1 条 role=tool 台账摘要
(tool=spawn_subagent, 任务+profile+成败+工具调用计数+产出文件+结论前120字),
user_id/session_id 由工具执行器从主代理 ctx 注入 (_user_id/_session_id),
task/orchestrate handler 透传到 spawn。

hermetic: HISTORY_ROOT 重定向 tmp_path, session manager / run_react 全 mock。
"""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

import core.memory.conversation_ledger as ledger_mod
import core.multi_agent_v2.agents.react_core as react_mod
import core.multi_agent_v2.agents.subagent.spawn as spawn_mod


class _FakeSession:
    """SubagentSession 契约最小替身 — metadata/phase 是真实 dataclass 必备字段
    (types.py:112,117), spawn_subagent 收尾段无条件读 session.metadata (M3/M4 partial 断点)。"""

    def __init__(self, sid):
        self.session_id = sid
        self.state = "pending"
        self.phase = "exploring"
        self.start_time = 0.0
        self.end_time = 0.0
        self.result = ""
        self.error = ""
        self.metadata = {}


class _FakeSessionManager:
    def __init__(self):
        self._n = 0
        self.artifacts_dir = ""

    def create(self, **kwargs):
        self._n += 1
        return _FakeSession(f"fake_sess_{self._n}")


def _read_ledger(root, user_id):
    files = list(Path(root, user_id).glob("*.jsonl"))
    entries = []
    for f in files:
        entries += [json.loads(l) for l in f.read_text(encoding="utf-8").splitlines() if l.strip()]
    return entries


@pytest.fixture()
def hermetic(tmp_path, monkeypatch):
    root = tmp_path / "history"
    root.mkdir()
    monkeypatch.setattr(ledger_mod, "HISTORY_ROOT", root)
    monkeypatch.setattr(spawn_mod, "get_session_manager", lambda: _FakeSessionManager())
    return root


def _mock_run_react(monkeypatch, answer, tool_results, success=True, error=""):
    async def fake_run_react(**kwargs):
        return {"success": success, "answer": answer, "error": error,
                "tool_results": tool_results}
    monkeypatch.setattr(react_mod, "run_react", fake_run_react)


def _tool_result(name, path="", ok=True):
    import json as _json
    args = {}
    if path:
        args["path"] = path
    args["timeout"] = 30
    return {"success": ok, "tool_call": {"name": name, "arguments": _json.dumps(args)}}


class TestSpawnLedgerSummary:
    def test_completion_writes_one_summary_entry(self, hermetic, monkeypatch):
        _mock_run_react(
            monkeypatch,
            answer="报告完成: 3 大模块, 详见 /tmp/report.md",
            tool_results=[
                _tool_result("read_file", "/p/a.py"),
                _tool_result("read_file", "/p/b.py"),
                _tool_result("write_file", "/tmp/report.md"),
                _tool_result("execute_shell", "", ok=False),
            ],
        )
        out = pytest.importorskip("asyncio").run(spawn_mod.task(
            "分析项目 A 写报告", agent="build",
            user_id="u_main", ledger_session="sess_main",
        ))
        assert out.get("success") is True
        entries = [e for e in _read_ledger(hermetic, "u_main") if e.get("role") == "tool"]
        assert len(entries) == 1, f"完成时恰好写 1 条摘要 (实际 {len(entries)})"
        e = entries[0]
        assert e.get("tool") == "spawn_subagent"
        assert e.get("tool_success") is True
        assert e.get("session_id") == "sess_main", "摘要应记在主代理会话下"
        content = e["content"]
        assert "分析项目 A 写报告" in content
        assert "profile=build" in content
        assert "/tmp/report.md" in content, "产出文件 (ground truth write_file) 必须入账"
        assert "报告完成" in content, "结论摘要必须入账"

    def test_failure_writes_error_summary(self, hermetic, monkeypatch):
        _mock_run_react(monkeypatch, answer="", success=False, error="子代理执行超时 (300s)",
                        tool_results=[_tool_result("read_file", "/p/a.py")])
        pytest.importorskip("asyncio").run(spawn_mod.task(
            "构建 demo", agent="general", user_id="u_main",
        ))
        entries = [e for e in _read_ledger(hermetic, "u_main") if e.get("role") == "tool"]
        assert len(entries) == 1
        assert entries[0].get("tool_success") is False
        assert "超时" in entries[0]["content"], "失败原因必须入账"

    def test_no_user_id_falls_back_default(self, hermetic, monkeypatch):
        """没传 user_id 不得崩, 落 default_user (现有调用方兼容)"""
        _mock_run_react(monkeypatch, answer="ok", tool_results=[])
        pytest.importorskip("asyncio").run(spawn_mod.task("小任务", agent="explore"))
        entries = _read_ledger(hermetic, "default_user")
        assert [e for e in entries if e.get("tool") == "spawn_subagent"], \
            "无 user_id 时摘要落 default_user"


class TestExecutorContextInjection:
    """执行器给 task/orchestrate 注入主代理 _user_id/_session_id (handler 透传源头)"""

    def test_task_call_gets_context_args(self):
        import asyncio
        from core.multi_agent_v2.agents.tool_executor import execute_tool_call
        captured = {}

        async def fake_chain_wrap(ctx, tool_args):
            captured["args"] = tool_args["arguments"]
            return {"success": True, "result": {"ok": True}, "tool_call": tool_args}

        class FakeChain:
            async def on_wrap_tool_call(self, ctx, tool_args):
                return await fake_chain_wrap(ctx, tool_args)

        ctx = SimpleNamespace(user_id="u_main", _session_id="sess_main")
        tc = {"function": {"name": "task", "arguments": json.dumps(
            {"description": "x", "prompt": "y", "subagent_type": "general", "timeout": 5})}}
        asyncio.run(execute_tool_call(tc, chain=FakeChain(), ctx=ctx))
        assert captured["args"].get("_user_id") == "u_main"
        assert captured["args"].get("_session_id") == "sess_main"

    def test_non_task_call_not_injected(self):
        """注入仅限 task/orchestrate — 其他工具参数不得被污染"""
        import asyncio
        from core.multi_agent_v2.agents.tool_executor import execute_tool_call
        captured = {}

        class FakeChain:
            async def on_wrap_tool_call(self, ctx, tool_args):
                captured["args"] = tool_args["arguments"]
                return {"success": True, "result": {"ok": True}, "tool_call": tool_args}

        ctx = SimpleNamespace(user_id="u_main", _session_id="sess_main")
        tc = {"function": {"name": "read_file", "arguments": json.dumps({"path": "/a", "timeout": 15})}}
        asyncio.run(execute_tool_call(tc, chain=FakeChain(), ctx=ctx))
        assert "_user_id" not in captured["args"]


class TestHandlerForwarding:
    def test_registry_task_handler_forwards_user_id(self, monkeypatch):
        """主代理侧 task handler 必须把 _user_id/_session_id 透传 spawn_subagent"""
        import asyncio
        captured = {}

        async def fake_spawn_subagent(**kwargs):
            captured.update(kwargs)
            return {"success": True, "output": "done", "session_id": "s1"}

        monkeypatch.setattr(spawn_mod, "spawn_subagent", fake_spawn_subagent)
        from core.multi_agent_v2.tools.tool_registry import _handle_task
        out = asyncio.run(_handle_task({
            "description": "分析", "prompt": "分析项目", "subagent_type": "general",
            "_user_id": "u_main", "_session_id": "sess_main",
        }))
        # registry handler 成功路径返回 ok() = {"ok": True, "data": ...}
        assert out.get("ok") is True, f"handler 应返回 ok(): {out}"
        assert captured.get("user_id") == "u_main", "_user_id 必须透传"
        assert captured.get("ledger_session") == "sess_main", "_session_id 必须透传"

    def test_subagent_side_handler_forwards_user_id(self, monkeypatch):
        """子代理侧 task handler (嵌套场景) 同样透传"""
        import asyncio
        captured = {}

        async def fake_task(**kwargs):
            captured.update(kwargs)
            return {"success": True, "output": "done"}

        monkeypatch.setattr(spawn_mod, "task", fake_task)
        from core.multi_agent_v2.agents.subagent.tool_handler import _handle_task
        out = asyncio.run(_handle_task({
            "description": "嵌套任务", "prompt": "嵌套任务描述",
            "subagent_type": "read_write",
            "_user_id": "u_nested", "_session_id": "sess_nested",
        }))
        assert out.get("success") is True
        assert captured.get("user_id") == "u_nested"
        assert captured.get("ledger_session") == "sess_nested"
