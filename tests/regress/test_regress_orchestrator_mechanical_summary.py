# tests/regress/test_regress_orchestrator_mechanical_summary.py
"""回归: JS 编排路径 (`/orchestrate` → `_execute_agent`) 节点失败要有机械交代。

## 现场 (2026-10-27 真机受控超时探针, session ex_191cd1df)

```
./.venv/bin/python cli.py "/orchestrate <js: agent(..., {timeout:45})>"
```

子代理读到 `cli.py` / `core/ui_session_bridge.py` 后被 45s 硬超时掐断。
`_execute_agent` 返回 `AgentResult(success=False, error="超时", output=None)` ——
**output 为空**，主代理没有任何"它读过什么"的线索，只能自己从头再读一遍。

关键区别（本文件存在的原因）：
  - `task` / `orchestrate` **工具** → `spawn.py::spawn_subagent`（已有机械兜底）
  - `/orchestrate` **CLI 命令** → `js_workflow` → `orchestrator._execute_agent`
    → WorkAgent → run_react（**完全不经 spawn.py**）

## 修法

`_mechanical_failure_summary(session_id, error)`：从 StandardSessionDB 里该
agent 会话（WorkAgent 用 agent_id 当 session_id）的 role=tool 行还原
"读过/写过哪些文件、跑过哪些命令"，拼成一段明确标注"机械汇总，不是模型结论"
的交代；`_attach_mechanical_summary` 在**失败且无 output**时挂上去，
`success` 恒为 False（机械交代 ≠ 任务成功）。
"""
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from core.multi_agent_v2.orchestration import orchestrator as orch  # noqa: E402
from core.multi_agent_v2.orchestration.orchestrator import AgentResult  # noqa: E402


@pytest.fixture(autouse=True)
def _empty_ledger_root(monkeypatch, tmp_path):
    """C8 迁移（未删用例）：_mechanical_failure_summary 已翻 JSONL-first（零账本
    条目才落 SQLite 兜底）。账本 root 指到不存在的 tmp 子目录 → 账本恒空 →
    本文件的假 SQLite 账本（fake_db / 各用例 monkeypatch get_messages）恒被
    走到（hermetic，不读生产 ~/.xiaolei/history）。"""
    import core.memory.conversation_ledger as cl
    monkeypatch.setattr(cl, "HISTORY_ROOT", tmp_path / "no_ledger")


def _tool_row(name, args, success=True, content="ok"):
    return {
        "seq": 1,
        "role": "tool",
        "content": content,
        "tool_data": {"tool_name": name, "success": success, "args": args},
        "created_at": "2026-10-27T20:00:00",
    }


_TOOL_ROWS = [
    _tool_row("execute_shell", "command=head -n 40 /proj/cli.py 2>&1",
              content="[execute_shell] OK #!/usr/bin/env python3 ..."),
    _tool_row("execute_shell", "command=head -n 40 /proj/core/ui_session_bridge.py 2>&1",
              content="[execute_shell] OK ui_session_bridge.py — 桥 ..."),
    _tool_row("read_file", "path=/proj/README.md", success=False,
              content="[read_file] FAIL 路径不存在"),
]


@pytest.fixture
def fake_db(monkeypatch):
    """把 StandardSessionDB.get_messages 换成假账本。"""
    import core.memory.session_db_standard as sds

    def _get_messages(self, session_id, **kw):
        return list(_TOOL_ROWS)

    monkeypatch.setattr(sds.StandardSessionDB, "get_messages", _get_messages)
    return _TOOL_ROWS


def test_summary_mentions_files_and_failure(fake_db):
    txt = orch._mechanical_failure_summary("ex_deadbeef", "超时")
    assert txt, "有工具行时必须产出交代"
    assert "超时" in txt
    assert "/proj/cli.py" in txt
    assert "/proj/core/ui_session_bridge.py" in txt
    assert "机械汇总，不是模型结论" in txt
    assert "不要从头重读" in txt


def test_summary_empty_without_tool_rows(monkeypatch):
    import core.memory.session_db_standard as sds

    monkeypatch.setattr(sds.StandardSessionDB, "get_messages",
                        lambda self, sid, **kw: [{"role": "user", "content": "hi"}])
    assert orch._mechanical_failure_summary("ex_none", "超时") == ""


def test_summary_never_raises(monkeypatch):
    import core.memory.session_db_standard as sds

    def _boom(self, sid, **kw):
        raise RuntimeError("db down")

    monkeypatch.setattr(sds.StandardSessionDB, "get_messages", _boom)
    assert orch._mechanical_failure_summary("ex_x", "超时") == ""


def test_attach_only_on_failure_without_output(fake_db):
    ar = AgentResult(success=False, error="超时", label="探查", agent_id="ex_deadbeef")
    out = orch._attach_mechanical_summary(ar, "ex_deadbeef")
    assert out.output and "/proj/cli.py" in str(out.output)
    assert out.metadata.get("mechanical_fallback") is True
    assert out.success is False, "机械交代不等于成功"


def test_attach_leaves_success_untouched(fake_db):
    ar = AgentResult(success=True, output="真正的结论", label="探查", agent_id="ex_1")
    out = orch._attach_mechanical_summary(ar, "ex_1")
    assert out.output == "真正的结论"
    assert not out.metadata.get("mechanical_fallback")


def test_attach_leaves_failure_with_output_untouched(fake_db):
    ar = AgentResult(success=False, output="已有部分结论", error="超时", agent_id="ex_1")
    out = orch._attach_mechanical_summary(ar, "ex_1")
    assert out.output == "已有部分结论"
    assert not out.metadata.get("mechanical_fallback")


def test_attach_noop_without_ledger(monkeypatch):
    import core.memory.session_db_standard as sds

    monkeypatch.setattr(sds.StandardSessionDB, "get_messages",
                        lambda self, sid, **kw: [])
    ar = AgentResult(success=False, error="超时", agent_id="ex_empty")
    out = orch._attach_mechanical_summary(ar, "ex_empty")
    assert out.output is None, "没有素材不许脑补"
    assert not out.metadata.get("mechanical_fallback")
