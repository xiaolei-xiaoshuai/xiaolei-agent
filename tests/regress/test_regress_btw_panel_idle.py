"""回归守卫: /btw 会话中插话侧栏 P0 (2026-11-17).

对标 Claude Code / OpenCode /btw: 会话进行中 (或空闲) 弹小对话框快速问答,
不打断主任务。P0 = 空闲态 /btw 入口 + 单轮 LLM 直答 + 旁路不落账。

守卫锁定:
  1. 命令注册: COMMAND_MAP/CommandType/COMMAND_HELP 三处 + 自然语言解析 (action 全文)。
  2. handler 接线: enhanced_cli 本地白名单 + handler_map (模块函数, 非类实例)。
  3. TUI 走右侧小窗 (切换式: 敲 /btw 出 / 再敲消失), 不切 session/不入 _line_queue/不阻塞主任务。
  4. 非 TUI 回退 input() 两行问答。
  5. 答案单轮 LLM 直答 (get_llm_router.chat), max_tokens 有界; 不落 conversation_ledger 主账。
"""
import re
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
_PARSER = _REPO / "cli" / "command_parser.py"
_HANDLER = _REPO / "cli" / "handlers" / "btw_handler.py"
_ENHANCED = _REPO / "cli" / "enhanced_cli.py"


def _panel_body():
    """_tui_btw_sidebar 函数体 (不含模块 docstring, 避免红线说明误判)。"""
    src = _HANDLER.read_text(encoding="utf-8")
    body = src[src.index("def _tui_btw_sidebar"):]
    return body[:body.index("def _non_tui_btw")]


class TestCommandRegistration:
    def test_enum_has_btw(self):
        src = _PARSER.read_text(encoding="utf-8")
        assert re.search(r"BTW\s*=\s*\"btw\"", src), "CommandType 应有 BTW 枚举"

    def test_command_map_has_btw(self):
        src = _PARSER.read_text(encoding="utf-8")
        assert re.search(r'"/btw"\s*:\s*CommandType\.BTW', src), "COMMAND_MAP 应注册 /btw"

    def test_command_help_has_btw(self):
        src = _PARSER.read_text(encoding="utf-8")
        assert '"/btw"' in src and "插话" in src, "COMMAND_HELP 应有 /btw 文案"

    def test_btw_is_natural_language_command(self):
        """问题含空格/标点 → 全文作 action (不截断成第一个词)。"""
        from cli.command_parser import CommandParser, CommandType
        p = CommandParser()
        c = p.parse("/btw 刚才改了什么文件")
        assert c.command_type is CommandType.BTW
        assert c.action == "刚才改了什么文件", "btw 问题全文应在 action"

    def test_bare_btw_empty_action(self):
        from cli.command_parser import CommandParser, CommandType
        p = CommandParser()
        c = p.parse("/btw")
        assert c.command_type is CommandType.BTW
        assert c.action == "", "裸 /btw 无参 → action 空, 弹面板输入"


class TestHandlerWiring:
    def test_handler_module_exists(self):
        assert _HANDLER.exists(), "cli/handlers/btw_handler.py 应存在"

    def test_handler_has_entry(self):
        src = _HANDLER.read_text(encoding="utf-8")
        for fn in ("def handle_btw", "def _tui_btw_sidebar", "def _non_tui_btw", "def _answer_btw"):
            assert fn in src, f"应有 {fn}"

    def test_enhanced_cli_local_whitelist(self):
        src = _ENHANCED.read_text(encoding="utf-8")
        assert re.search(r"CommandType\.BTW", src), "本地命令白名单应含 BTW (否则掉 smart_request 兜底)"

    def test_enhanced_cli_handler_map(self):
        src = _ENHANCED.read_text(encoding="utf-8")
        assert "_btw_handle_btw" in src, "BTW 走无状态模块函数 (非类实例)"


class TestTuiPanelSemantics:
    def test_uses_btw_sidebar_toggle(self):
        """TUI 走右侧小窗 (toggle_btw_sidebar), 不再是中央 pick 块。"""
        src = _HANDLER.read_text(encoding="utf-8")
        assert "toggle_btw_sidebar" in src, "TUI 应走右侧小窗 toggle_btw_sidebar (切换式显隐)"
        assert "set_btw_answer" in src, "答案应回填侧栏 (set_btw_answer 只读快照)"
        assert "_tui_btw_sidebar" in src, "入口函数应为 _tui_btw_sidebar (非旧 _tui_btw_panel)"

    def test_does_not_touch_line_queue_or_dispatch(self):
        body = _panel_body()
        assert "_line_queue" not in body, "btw 面板函数体不入 _line_queue (执行期'没反应'老问题)"
        assert "set_dispatch_task" not in body, "btw 面板函数体不 set_dispatch_task (纯显示层)"

    def test_bare_btw_toggles_visibility(self):
        """裸 /btw 切换侧栏显隐 (开着的关, 关着的开) — 不再是中央块 ESC 取消。"""
        body = _panel_body()
        assert 'toggle("")' in body, "裸 /btw 应调 toggle("") 切换显隐"
        assert 'not now_open' in body, "收起时应给回执 (再敲 /btw 重新打开)"


class TestBypassNoLedgerWrite:
    def test_ledger_append_gated_default_off(self):
        """P0 默认不落账 (append_entry 被 XIAOLEI_BTW_LEDGER 门控, 默认关);
        P1 开了也打 meta.btw 标供 task_continuation 过滤。"""
        src = _HANDLER.read_text(encoding="utf-8")
        assert 'os.environ.get("XIAOLEI_BTW_LEDGER")' in src, "append_entry 应以 env 门控 (默认关不落账)"
        assert 'if not os.environ.get("XIAOLEI_BTW_LEDGER"):' in src, "默认路径应直接 return 不写账"

    def test_single_turn_llm_with_bounded_tokens(self):
        src = _HANDLER.read_text(encoding="utf-8")
        assert "get_llm_router" in src, "单轮 LLM 直答应走 get_llm_router"
        assert "max_tokens=300" in src, "插话要快, max_tokens 应有界 (300)"
        assert "ledger.recent" in src or "conversation_ledger" in src, "上下文取 recent() 最近 N 条"


class TestAnswerEmit:
    def test_emit_branches_on_tui(self):
        src = _HANDLER.read_text(encoding="utf-8")
        assert "note(" in src, "TUI 下答案走 sess.note() 落日志窗口"
        assert "active_session" in src, "应惰性取 tui_bridge.active_session()"
