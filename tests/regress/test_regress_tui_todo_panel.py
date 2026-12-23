"""守卫: CLI TUI 任务清单面板 (Ctrl/Cmd+T, 2026-12-04)。

## 为什么要有这个

agent 用 write_todos 写计划，底栏只显示 `X/Y 已完成`，用户看不到**具体哪几条
没完成**。对标 CodeBuddy: Ctrl/Cmd+T 开合一个 ☑/□ 清单面板，未完成项高亮，
再按一下收起。

## 守卫什么

1. `cli.tui_chrome.load_todos()` 读执行期 ctx / 会话注册表，归一化 content/status
2. `todo_is_done()` 完成口径与底栏 X/Y 一致
3. `pt_app.PTInputSession` 有 `_show_todo_view` 与 `_render_todo_panel`
4. `c-t` 绑定到任务清单开关；`c-y` 接管原思考面板
5. `_render_todo_panel()` 展示未完成项并带进度标题
"""
from types import SimpleNamespace

from cli.tui_chrome import load_todos, todo_is_done


def test_todo_is_done_status口径():
    assert todo_is_done("completed") is True
    assert todo_is_done("done") is True
    assert todo_is_done("completed ") is True
    assert todo_is_done("pending") is False
    assert todo_is_done("in_progress") is False
    assert todo_is_done("running") is False
    assert todo_is_done("failed") is False
    assert todo_is_done("") is False


def test_load_todos_from_registry(monkeypatch):
    """无执行期 ctx 时从会话注册表读，并归一化字段。"""
    from core.multi_agent_v2.tools import tool_registry as reg

    monkeypatch.setattr(
        reg,
        "_ACTIVE_TODOS_BY_SID",
        {"s1": [
            {"content": "复核基线", "status": "completed"},
            {"content": "实现面板", "status": "pending"},
            {"content": "", "status": "in_progress"},
        ]},
    )
    items = load_todos("s1")
    assert items == [
        {"content": "复核基线", "status": "completed"},
        {"content": "实现面板", "status": "pending"},
        {"content": "", "status": "in_progress"},
    ]


def test_load_todos_empty(monkeypatch):
    from core.multi_agent_v2.tools import tool_registry as reg

    monkeypatch.setattr(reg, "_ACTIVE_TODOS_BY_SID", {})
    assert load_todos("missing-sid") == []


def test_load_todos_prefers_active_ctx(monkeypatch):
    """执行期 ctx.active_todos 优先于注册表。"""
    from core.multi_agent_v2.agents import react_core
    from core.multi_agent_v2.tools import tool_registry as reg

    monkeypatch.setattr(
        reg,
        "_ACTIVE_TODOS_BY_SID",
        {"s1": [{"content": "注册表旧值", "status": "pending"}]},
    )
    fake_ctx = SimpleNamespace(
        active_todos=[
            {"content": "执行期实时项", "status": "in_progress"},
        ]
    )
    token = react_core._ACTIVE_RUN_CTX.set(fake_ctx)
    try:
        assert load_todos("s1") == [
            {"content": "执行期实时项", "status": "in_progress"}
        ]
    finally:
        react_core._ACTIVE_RUN_CTX.reset(token)


def test_pt_app_has_todo_view_flag_and_render():
    from cli.pt_app import PTInputSession
    import inspect

    assert "_show_todo_view" in inspect.getsource(PTInputSession.__init__)
    assert hasattr(PTInputSession, "_render_todo_panel")


def test_pt_app_binds_ctrl_t_and_ctrl_y():
    from cli.pt_app import PTInputSession
    import inspect

    src = inspect.getsource(PTInputSession.__init__)
    assert 'bindings.add("c-t"' in src
    assert "_todo_toggle" in src
    # 原思考面板迁到 c-y，不再占 c-t
    assert 'bindings.add("c-y"' in src


def test_ctrl_t_handler_toggles_panel_and_is_exclusive():
    """真绑定: ctrl+t 开→再按关; 开时收起其它面板。"""
    from cli.pt_app import PTInputSession
    from prompt_toolkit.keys import Keys

    class _FakeCli:
        class _Parser:
            COMMAND_MAP = {"/help": None}
            COMMAND_HELP = {"/help": "help"}

        command_parser = _Parser()
        session_id = "s1"
        chat_mode = False

    s = PTInputSession(_FakeCli())

    handler = None
    for b in s._bindings.bindings:
        if b.keys == (Keys.ControlT,):
            handler = b.handler
            break
    assert handler is not None, "c-t 绑定缺失"

    class _Ev:
        class app:
            @staticmethod
            def invalidate():
                pass

    # 先制造其它面板开态
    s._show_thinking_view = True
    s._show_fleet_view = True
    handler(_Ev())
    assert s._show_todo_view is True
    assert s._any_panel() is True
    assert s._show_thinking_view is False
    assert s._show_fleet_view is False
    # 再按一下收起
    handler(_Ev())
    assert s._show_todo_view is False
    assert s._any_panel() is False


def test_render_todo_panel_shows_incomplete_and_progress(monkeypatch):
    """渲染: 标题带 X/Y，未完成项高亮排列，完成项置灰。"""
    from core.multi_agent_v2.tools import tool_registry as reg
    from cli.pt_app import PTInputSession

    monkeypatch.setattr(
        reg,
        "_ACTIVE_TODOS_BY_SID",
        {"s1": [
            {"content": "复核基线", "status": "completed"},
            {"content": "实现面板", "status": "pending"},
            {"content": "跑测试", "status": "in_progress"},
        ]},
    )
    # 直接调未绑定方法，fake self 只需提供 cli.session_id
    fake = SimpleNamespace(cli=SimpleNamespace(session_id="s1"))
    lines = PTInputSession._render_todo_panel(fake)
    text = "".join(seg for line in lines for _, seg in line)
    assert "1/3 完成" in text
    assert "☑ 复核基线" in text
    assert "□ 实现面板" in text
    assert "⏳ 跑测试" in text
    assert "ctrl+t 收起" in text
