# tests/regress/test_regress_subagent_tool_rows_in_ledger.py
"""C7 / JSONL 单一真相源 — 子代理工具行也实时进账本 回归守卫

旧实现（M8 注释「子代理 tool 消息只进 SQLite，账本仍不写」）：子代理跑动中每次
工具执行，只写 SQLite `messages`（热路径流式，供 `/agent watch`），**刻意不写
JSONL 账本**。这是「JSONL 为唯一真相源」对子代理会话唯一的破口 —— 子代理跑完，
账本里只有 user / 最终回答，缺实时工具流水，任何把读口翻到 JSONL 的地方（/agent
watch / agent_peek / 后续 SQLite 硬退役）对子代理会话都会缺数据。

C7 把工具行落账收成单一入口 `react_core._emit_tool_row`：**账本永远写**（主/子
代理都写，full 路径），SQLite 按角色分写（主代理普通写 / 子代理 require_subagent
热路径）。主代理行为零改动，子代理多一条账本写（与 C1 起的双写口径一致）。

本守卫（零生产 IO：账本 HISTORY_ROOT 指 tmp，`_sqlite_log_message` monkeypatch 成
记录器不碰真库）：
  ① 子代理工具行进账本（role=tool / tool 名 / full=True / tool_args 带参），
     且 SQLite 走 require_subagent=True；
  ② 主代理工具行进账本 + SQLite 普通写（require_subagent=False），行为不变；
  ③ 调用点已统一走 `_emit_tool_row`（旧的「子代理只进 SQLite」内联分叉消失）。
"""
import core.memory.conversation_ledger as cl
import core.multi_agent_v2.agents.react_core as rc


class _FakeCtx:
    def __init__(self, is_subagent, session_id, user_id="u", task="任务"):
        self._is_subagent = is_subagent
        self._session_id = session_id
        self.user_id = user_id
        self.task_description = task


def _patch_sqlite(monkeypatch):
    calls = []
    def _rec(ctx, role, content, td, require_subagent=False):
        calls.append(require_subagent)
        return True
    monkeypatch.setattr(rc, "_sqlite_log_message", _rec)
    return calls


def test_subagent_tool_row_reaches_ledger(tmp_path, monkeypatch):
    monkeypatch.setattr(cl, "HISTORY_ROOT", tmp_path / "history")
    calls = _patch_sqlite(monkeypatch)
    ctx = _FakeCtx(True, "sub1")
    rc._emit_tool_row(ctx, "write_file", True, "res", "a.py", "dbcontent",
                      {"tool_name": "write_file", "success": True})
    rows = cl.session_entries("sub1", "u")
    assert len(rows) == 1, "子代理工具行必须实时进账本"
    tool = rows[0]
    assert tool.get("role") == "tool"
    assert tool.get("tool") == "write_file"
    assert tool.get("full") is True
    assert "a.py" in str(tool.get("tool_args", ""))
    assert calls == [True], "子代理 SQLite 走 require_subagent=True"


def test_main_tool_row_reaches_ledger_and_sqlite(tmp_path, monkeypatch):
    monkeypatch.setattr(cl, "HISTORY_ROOT", tmp_path / "history")
    calls = _patch_sqlite(monkeypatch)
    ctx = _FakeCtx(False, "main1")
    rc._emit_tool_row(ctx, "execute_shell", True, "ok", "ls", "dbcontent",
                      {"tool_name": "execute_shell", "success": True})
    rows = cl.session_entries("main1", "u")
    assert len(rows) == 1
    assert rows[0].get("tool") == "execute_shell"
    assert rows[0].get("full") is True
    assert calls == [False], "主代理 SQLite 普通写（require_subagent=False）不变"


def test_call_site_unified_on_emit_tool_row():
    src = open(rc.__file__, encoding="utf-8").read()
    # 工具循环调用点已统一走单一入口
    assert "_emit_tool_row(ctx, tool_name, ok, _ledger_result, _ledger_args" in src
    # 旧的「子代理只进 SQLite（账本仍不写）」内联分叉标记行已移除
    # （helper docstring 里以「M8 注释」转述历史，不含此原样冒号串）
    assert "M8: 子代理 tool 消息只进 SQLite" not in src
