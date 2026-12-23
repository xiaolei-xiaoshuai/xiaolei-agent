# tests/regress/test_regress_ui_slash_commands.py
"""回归守卫: UI 快捷命令 —— `/` 弹菜单单源 + headless 分派不进 LLM 引擎（2026-10-25）。

根因/理由: 聊天输入框敲 `/` 没有任何提示, 用户不知道可以敲 /help /wf 等
（现场截图: 输入 `/` 后无弹菜单）。设计（单源）:

- 后端 `session_adapter.UI_COMMANDS` 是唯一权威（8 条: help/status/tools/mcp/
  model/plugin/wf/clear）, handler 全部复用 `api/extensions.py` 数据源函数,
  不造第二来源;
- `GET /api/extensions/ui-commands` 读它, 前端 XlbShell 输入框 `/` 弹菜单渲染它;
- `POST /chat` 带 `slash=True` 且消息为 /cmd 形式 → `_run_command` headless 分派
  （token + done 走同一 SSE 契约, 不进轻引擎/真核 LLM 回合）;
- 路由注意: 菜单端点必须走 /extensions 段 —— /sessions/commands 会被
  /sessions/{sid} 吞掉（"commands" 当 sid, 实测 404 会话不存在）;
- 旧 `/api/commands` 恒返 []（前端零消费者, 2026-10-25 grep 确认）→ 已改为
  委托 list_ui_commands() 单源, 不留死端点。

风格: 直接调模块函数 + asyncio.run; _sessions_file 重定向 tmp_path 防写生产。
"""

import asyncio

import pytest

from api import extensions
from api.routes import session_adapter
from api.routes.session_adapter import ChatReq

EXPECTED_NAMES = [
    "help", "status", "tools", "mcp", "model", "plugin", "wf", "clear",
    # 批 C: LLM 引擎任务
    "run", "task", "smart", "explore", "build", "analyze", "review",
    "scrape", "automate", "chat", "workflows",
    # 批 D: 多 Agent JS 编排
    "orchestrate", "agents",
    # 批 E: CLI 全量斜杠命令（headless 透传）
    "cmds", "history", "debug", "think", "mode", "agent", "game", "fun",
    "art", "sessions", "switch", "memory", "limits", "ledger", "continue",
    "recall", "profile", "undo", "reset", "title", "quit", "save",
    "compress", "skill", "show", "config",
]
# 单源表随批 E 扩到 45 条: 菜单端点仍只给 name/desc, 顺序稳定（前端弹菜单排序依赖）


@pytest.fixture(autouse=True)
def _redirect_persist(monkeypatch, tmp_path):
    """_run_command/_run_agent 收尾都会 _persist_sessions() → 指到 tmp, 绝不落 ~/.xiaolei。"""
    monkeypatch.setattr(session_adapter, "_sessions_file", lambda: tmp_path / "ui_sessions.json")


# ── A. _parse_slash 纯解析 ──

def test_parse_slash_basics():
    p = session_adapter._parse_slash
    assert p("/tools") == ("tools", "")
    assert p("/mcp github") == ("mcp", "github")
    assert p("  /WF ") == ("wf", "")          # 前后空格容忍 + 小写归一
    assert p("/") is None                      # 光杆斜杠不是命令
    assert p("/ ") is None                     # 斜杠+空白 = 空命令名
    assert p("hello") is None
    assert p("") is None
    assert p(None) is None


# ── B. 菜单单源（前端弹菜单 / headless 分派同一张表）──

def test_ui_commands_menu_single_source():
    d = session_adapter.list_ui_commands()
    names = [c["name"] for c in d["commands"]]
    assert len(names) == len(EXPECTED_NAMES), f"UI_COMMANDS 单源表条数漂移: {names}"
    for c in d["commands"]:
        # 批 C/D 起菜单端点多两个可选字段: engine (⚡标识), example (示例文案)
        assert {"name", "desc"} <= set(c.keys()) <= {"name", "desc", "engine", "example"}, \
            "菜单端点只给前端看 name/desc(可选 engine/example), 不许漏 fn"
        assert c["desc"]

    # 路由守卫: 菜单端点在 /extensions 段, 不在 /sessions 段（会被 {sid} 吞掉）
    paths = {r.path for r in session_adapter.router.routes}
    assert "/api/extensions/ui-commands" in paths
    assert "/api/sessions/commands" not in paths, "/sessions/commands 会被 /sessions/{sid} 吞 → 必须走 /extensions 段"

    # 旧 /api/commands 不许复活成"恒返 []"的第二来源
    assert session_adapter.commands() == d, "旧 /commands 入口必须委托同一份 UI_COMMANDS 单源"


# ── C. _run_command headless 分派 ──

def _drive_command(message: str, s: dict | None = None) -> tuple[list, dict]:
    """跑一次 _run_command, 返回 (全部事件, 事件流里的 done 事件); s 原样被改。"""
    s = s if s is not None else {"messages": [], "updated": 0.0}
    session_adapter._sessions["regress-slash"] = s
    q: asyncio.Queue = asyncio.Queue()
    asyncio.run(session_adapter._run_command("regress-slash", s, message, q))
    events = []
    while not q.empty():
        events.append(q.get_nowait())
    done = next(e for e in events if e.get("type") == "done")
    return events, done


def test_run_command_clear_wipes_history_but_keeps_receipt():
    s = {"messages": [{"role": "user", "content": "旧话"}, {"role": "assistant", "content": "旧答"}], "updated": 0.0}
    events, done = _drive_command("/clear", s)
    assert "已清空" in done["answer"]
    assert done["success"] is True
    # /clear 把历史整体抹掉, 只剩执行回执这条 assistant 账
    assert [m["role"] for m in s["messages"]] == ["assistant"]
    types = [e.get("type") for e in events]
    assert "token" in types and "done" in types, "token+done 必须走同一 SSE 契约"


def test_run_command_unknown_falls_back_to_help_and_fails():
    _, done = _drive_command("/nosuch")
    assert done["success"] is False
    assert "没有这个 UI 快捷命令 /nosuch" in done["answer"]
    assert "/help" in done["answer"], "未知命令必须带 /help 全表兜底, 用户才知道有哪些"


def test_run_command_handler_exception_contained(monkeypatch):
    """handler 数据源崩了 → 错误进 token 文本, 分派器不抛（SSE 不挂）。"""

    def boom(limit=3):
        raise RuntimeError("数据源炸了")

    monkeypatch.setattr(extensions, "list_workflow_runs", boom)
    _, done = _drive_command("/wf")
    assert "执行失败" in done["answer"] and "RuntimeError" in done["answer"]
    assert done["success"] is True, "命令本身存在且被分派 = success, 数据源故障如实写进文本"


def test_run_command_wf_reads_extensions_source(monkeypatch):
    """/wf 必须读 api.extensions.list_workflow_runs（单源, 与侧栏「JS 编排」面板同源）。"""

    def fake(limit=3):
        return {"has_data": True, "runs": [
            {"success": True, "label": "wf-x", "agent_count": 2, "elapsed": 10.24,
             "ts_iso": "2026-10-25T00:00:00"},
            {"success": False, "label": "wf-y", "agent_count": 0, "elapsed": 3.0,
             "ts_iso": "2026-10-24T00:00:00", "error": "missing_deliverable"},
        ]}

    seen: list = []
    monkeypatch.setattr(extensions, "list_workflow_runs", lambda limit=3: (seen.append(limit), fake(limit))[1])
    _, done = _drive_command("/wf")
    assert "最近 JS 编排运行" in done["answer"]
    assert "✓ wf-x" in done["answer"] and "10.2s" in done["answer"]
    assert "✗ wf-y" in done["answer"] and "missing_deliverable" in done["answer"]
    assert seen == [3], "/wf 口径 = 最近 3 次"


# ── D. _run_agent 的 slash 分支: headless 分派, 绝不进 LLM 引擎 ──

def _drive_run_agent(message: str, slash: bool, auto_approve: bool = False):
    sid = "regress-slash-agent"
    session_adapter._sessions[sid] = {
        "messages": [{"role": "user", "content": message}],
        "model": "default",
        "auto_approve": auto_approve,
        "status": "running",
        "created": 0.0,
    }
    q: asyncio.Queue = asyncio.Queue()
    calls = {"light": 0, "react": 0}

    async def _spy_light(*a, **kw):
        calls["light"] += 1

    async def _spy_react(*a, **kw):
        calls["react"] += 1

    import unittest.mock as m
    with m.patch.object(session_adapter, "_run_light", new=_spy_light), \
         m.patch.object(session_adapter, "_run_react_core", new=_spy_react):
        asyncio.run(session_adapter._run_agent(sid, message, q, slash=slash))
    events = []
    while not q.empty():
        events.append(q.get_nowait())
    return events, calls, session_adapter._sessions[sid]


def test_run_agent_slash_command_bypasses_engines():
    events, calls, s = _drive_run_agent("/clear", slash=True)
    assert calls == {"light": 0, "react": 0}, "slash 命令必须 headless, 两个引擎都不许进（不烧 LLM 回合）"
    done = next(e for e in events if e.get("type") == "done")
    assert done["success"] is True and "已清空" in done["answer"]
    assert s["status"] == "idle", "finally 必须把状态拉回 idle（前端 busy 灯灭）"


def test_slash_flag_false_slash_form_still_goes_to_engine():
    # 2026-10-27 合同变更: 已知 UI 命令（UI_COMMANDS 单源表内）即使命未带 slash 标记
    # 也自动分派 headless —— 这就是 Web 手敲 /orchestrate 能进 JS 编排引擎的原因。
    events, calls, _ = _drive_run_agent("/definitely_not_a_command", slash=False)
    assert calls == {"light": 1, "react": 0}, "未知 /xxx 形态仍当普通消息进引擎, 不误吞"


def test_known_command_autodispatch_without_slash_flag():
    # 2026-10-27: 已知命令无 slash 标记 → 自动分派 headless, 两引擎都不进
    events, calls, s = _drive_run_agent("/clear", slash=False)
    assert calls == {"light": 0, "react": 0}, "已知 /cmd 自动识别, 不许进 LLM 引擎"
    done = next(e for e in events if e.get("type") == "done")
    assert "已清空" in done["answer"] and s["status"] == "idle"


def test_slash_flag_with_plain_message_goes_to_engine():
    # 标了 slash 但消息不是 /cmd 形式（"你好"）→ 回落到引擎, 不误吞普通对话
    events, calls, _ = _drive_run_agent("你好", slash=True, auto_approve=True)
    assert calls == {"light": 0, "react": 1}, "auto_approve=True → 真核路径"


# ── E. ChatReq.slash 字段契约 ──

def test_chat_req_slash_defaults_false():
    assert ChatReq(message="x").slash is False, "旧客户端不带 slash 字段 → 默认 False（行为不变）"
    assert ChatReq(message="/wf", slash=True).slash is True
