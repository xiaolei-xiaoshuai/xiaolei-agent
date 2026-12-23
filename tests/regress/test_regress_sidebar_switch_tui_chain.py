"""回归守卫: C11 切换渲染链路 — 左栏点行 → /switch <sid> → TUI 全量历史渲染。

核验 (2026-11-19 C11 链路核验轮): 三条入口最终落同一渲染入口 ——
  ① 左栏点行 (4830b416 Phase 1): 点行只排一条文本命令 "/switch <sid>" 进
     _line_queue (pt_app._wire_session_sidebar_mouse), 与手敲走**同一个**
     CommandParser + handle_switch, 不新造切换/渲染逻辑;
  ② 直接敲 /switch <sid>;
  ③ 裸 /switch picker 选中 / /switch panel 窄终端回落选中 (均落「直接切换」)。
渲染 = handle_switch 里的 C11 块 (e198d222/954c6f23): JSONL 账本全量历史,
渲染前清洗机器记录 (llm_round / execute_shell / system 等), 只铺
user / assistant / tool; TUI 走 _tui_log_buffer().append_line (日志区),
非 TUI 走 print_info (普通终端)。

本文件只钉「应当成立且现在成立」的绿行为:
  A 输出路由: rich print_* 的 sys.stdout 动态解析 → TuiStream → LogBuffer
    (TUI 下不打穿 alt screen); _tui_log_buffer 只在活跃会话下给缓冲;
  B 入口对账 + 解析口径: 点击排的就是文本命令 (源码字面钉死);
    C11 渲染站点唯一 (全文件只 import 一次 session_entries);
    picker / panel 回落都落「直接切换」(target_id 汇流字面);
  C TUI 侧状态: 切换路径**不**碰活块冻结 (freeze_refs 唯一触发点是
    set_live_block_provider(None) 注销, 与 /switch 无关 — 切会话不会
    把旧会话活块误冻进新视图); 切换成功后左栏高亮跟随;
  D 清洗: 机器记录经解析器路径也被剥掉; 账本全是机器记录 (含
    质检门 system 记录) 时回落 session_transcript 压缩显示, 不铺
    「完整历史日志」。

发现的 gap (追加而非替换 / 滚动位置不跳转 / 侧栏快照不实时 /
一次切换多次全量扫账本) 记在执行报告, 由主 agent 接线阶段修 —
本文件不写红灯断言。
"""
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from cli.command_parser import CommandParser
from cli.handlers.session_handler import (
    SessionHandler,
    _joined_command_args,
)

_REPO = Path(__file__).resolve().parents[2]

# ── 源码字面 (钉子) ────────────────────────────────────────────────────────────

_PTAPP = _REPO / "cli" / "pt_app.py"
_HANDLER = _REPO / "cli" / "handlers" / "session_handler.py"
_BRIDGE = _REPO / "cli" / "tui_bridge.py"
_COLORS = _REPO / "cli" / "colors.py"
_ENHANCED = _REPO / "cli" / "enhanced_cli.py"


def _src(path: Path) -> str:
    return path.read_text(encoding="utf-8")


# ── handle_switch 桩 (与 test_regress_switch_full_history_render 同款 hermetic) ─

def _make_thread(thread_id="s1"):
    return SimpleNamespace(
        thread_id=thread_id,
        status="completed",
        last_active_at="2026-11-18 14:00:00",
        model_override=None,
        turn_count=2,
        message_count=3,
        parent_id="",
        display_name="测试会话",
        task_summary="",
    )


class _FakeBuffer:
    """C11 TUI 分支用到的 LogBuffer 面 (append_line/clear) 最小桩."""

    def __init__(self):
        self.lines = []

    def clear(self):
        self.lines.clear()

    def append_line(self, text):
        self.lines.append(text)


def _install_stubs(monkeypatch, mgr, cli, entries, transcript=None):
    """把 handle_switch 内部的 from-import 全部拦住, 不碰真 DB / 真 TUI / 真账本."""
    import core.conversation_threads as ct
    import core.memory.conversation_ledger as cl
    import cli.handlers.session_handler as sh

    monkeypatch.setattr(ct, "load_session_view", lambda *a, **k: [])
    monkeypatch.setattr(ct, "load_thread_messages", lambda *a, **k: [])
    monkeypatch.setattr(
        ct, "session_transcript",
        lambda *a, **k: (transcript if transcript is not None else []))
    monkeypatch.setattr(
        ct, "describe_session_status", lambda *a, **k: ("已完成", False))
    monkeypatch.setattr(
        cl, "session_entries", lambda sid, uid, newest_first=False: entries)
    # 裸 MagicMock 的"假管理器"会被 _resolve_thread_manager 挡掉 → 直接返回注入 mgr
    monkeypatch.setattr(sh, "_resolve_thread_manager", lambda cli_: mgr)

    mgr.resolve_session_id.return_value = ("s1", [])
    mgr.switch_to.return_value = _make_thread("s1")
    mgr.session_title.return_value = "测试会话"
    mgr.session_overview.return_value = {"items": [{"id": "s1", "is_child": False}]}

    cli.session_id = ""
    cli.chat_history = []
    cli.user_id = "u"
    cli.subagent_focus = None
    return cli


@pytest.fixture
def entries():
    """全量账本条目 (旧→新): 4 条对话 + llm_round / execute_shell / system 机器记录."""
    return [
        {"role": "user", "ts": "2026-11-18T14:00:00",
         "content": "写个快排", "session_id": "s1"},
        {"role": "llm_round", "ts": "2026-11-18T14:00:01",
         "content": '{"phase": "invoking", "round": 1}', "session_id": "s1"},
        {"role": "system", "ts": "2026-11-18T14:00:04",
         "content": "质检门: 交付验收通过", "session_id": "s1"},
        {"role": "assistant", "ts": "2026-11-18T14:00:05",
         "content": "好的，这是快排", "session_id": "s1"},
        {"role": "tool", "ts": "2026-11-18T14:00:06",
         "content": "write_file → /tmp/qsort.py", "session_id": "s1",
         "tool": "write_file", "tool_success": True},
        {"role": "execute_shell", "ts": "2026-11-18T14:00:07",
         "content": "[cmd=ls → exit 0]", "session_id": "s1"},
        {"role": "assistant", "ts": "2026-11-18T14:00:10",
         "content": "已交付 qsort.py", "session_id": "s1"},
    ]


def _run_switch(monkeypatch, entries, buf, transcript=None, cli_extra=None):
    """走**真解析器** (左栏点击排的就是这条文本命令) → handle_switch."""
    import cli.tui_bridge as tb

    mgr = MagicMock()
    cli = MagicMock()
    _install_stubs(monkeypatch, mgr, cli, entries, transcript=transcript)
    if buf is not None:
        monkeypatch.setattr(tb, "_tui_log_buffer", lambda: buf)
    else:
        monkeypatch.setattr(tb, "_tui_log_buffer", lambda: None)
    if cli_extra is not None:
        cli_extra(cli)
    parsed = CommandParser().parse("/switch s1")      # 点击排队的文本, 真解析
    SessionHandler(cli).handle_switch(parsed)
    return cli, buf


# ── A. 输出路由 (TUI 落 LogBuffer, 不打穿 alt screen) ──────────────────────

class TestOutputRouting:
    def test_rich_print_captured_by_tui_stream(self, monkeypatch):
        """print_info 经 rich Console → **动态** sys.stdout → TuiStream → LogBuffer.

        钉死「TUI 下 print_* 不打穿 alt screen」的前提: 桥接管 sys.stdout 之后,
        写进 stdout 的每一字节都落进日志区 (LogBuffer), 不再落终端。
        """
        import sys
        from cli import colors
        from cli.tui_bridge import LogBuffer, TuiStream

        buf = LogBuffer()
        stream = TuiStream(buf)
        monkeypatch.setattr(sys, "stdout", stream)
        assert stream.isatty() is True      # rich 据此出彩色 ANSI (SGR 可解析)
        colors.print_info("C11 路由探针 189d")
        assert "C11 路由探针 189d" in buf.text()

    def test_colors_console_has_no_pinned_file(self):
        """cli/colors.py 的 Console() 不带 file= 实参 — rich 每次 print 现取
        sys.stdout (TUI 激活后取到的是 TuiStream, 未被构造期固化的老流打穿).
        谁把 Console(file=...) 写死, 这条就红."""
        assert "_console = Console()" in _src(_COLORS)
        assert "Console(file=" not in _src(_COLORS)

    def test_tui_log_buffer_only_for_active_session(self, monkeypatch):
        """_tui_log_buffer: 有活跃 TUI 会话 → 该会话的 log_buffer; 无 → None
        (handle_switch C11 块据此分流 TUI / 非 TUI 渲染)."""
        import cli.tui_bridge as tb

        fake_buf = _FakeBuffer()
        monkeypatch.setattr(
            tb, "_session",
            SimpleNamespace(log_buffer=fake_buf,
                            refresh_session_sidebar_active=lambda s: None))
        assert tb._tui_log_buffer() is fake_buf
        monkeypatch.setattr(tb, "_session", None)
        assert tb._tui_log_buffer() is None


# ── B. 入口对账 + 解析口径 (三条路落同一渲染) ──────────────────────────────

class TestEntryConvergence:
    def test_sidebar_click_submits_plain_switch_command(self):
        """左栏点行 → _submit_line 排一条**文本命令** "/switch <sid>" (pt_app).

        钉死点击路径「不新造切换逻辑」: 它跟手敲走同一个
        CommandParser + handle_switch, 解析口径天然一致."""
        assert 'self._submit_line(f"/switch {sids[idx]}")' in _src(_PTAPP)

    def test_click_text_parses_to_bare_sid(self):
        """点击排的 "/switch <sid>" 经真解析器拼回参数字串 = 裸 sid
        (sid 是 hex/btw_ 前缀, 不与 --new/--delete 等动词冲突)."""
        for sid in ("aaaa01", "b1f2c3d4", "btw_1a2b3c4d"):
            parsed = CommandParser().parse(f"/switch {sid}")
            assert parsed.is_command
            assert _joined_command_args(parsed) == sid

    def test_single_render_site_and_converging_targets(self):
        """C11 渲染站点**唯一**: handle_switch 全文件只 import 一次
        session_entries (无第二条渲染路); picker 选中 / panel 窄终端回落
        选中都汇流到「直接切换」(target_id = ...) — 三条入口同一渲染块."""
        hsrc = _src(_HANDLER)
        # 迁移注明 (2026-11-19 gap 6 收敛): import 行从
        # `... import session_entries` 扩为 `... import DIALOG_ROLES, session_entries`
        # (角色白名单改走账本单一来源, 本文件 test_regress_dialog_roles_single_source
        # 双向固化)。断言语义不变 = 该 import 仍全文件只出现一次 (唯一渲染站点)。
        assert hsrc.count("from core.memory.conversation_ledger import DIALOG_ROLES, session_entries") == 1
        assert hsrc.count("from cli.tui_bridge import _tui_log_buffer") == 1
        assert "target_id = picked" in hsrc, "裸 /switch picker 选中必须汇流直接切换"
        assert "target_id = _panel_picked" in hsrc, "panel 窄终端回落选中必须汇流直接切换"
        # 命令入口单一: enhanced_cli 里 switch 只路由到 session_handler.handle_switch
        assert "self.session_handler.handle_switch(parsed_cmd)" in _src(_ENHANCED)


# ── C. TUI 侧状态 (活块不冻结 + 左栏高亮跟随) ─────────────────────────────

class TestTuiSideState:
    def test_switch_path_never_freezes_live_blocks(self):
        """/switch 渲染路径**不**触碰活块冻结 — 切会话不会把旧会话
        的 LiveRef/活块哨兵误冻进新会话视图 (旧会话子代理还在跑时块
        照旧原地刷新, 块随 provider 注销才冻结在终值).

        冻结的唯一触发点 = set_live_block_provider(None) 注销 (stream_view
        收尾), 全 tui_bridge 里 buf.freeze_refs() 只该出现这一次."""
        assert "freeze_refs" not in _src(_HANDLER)
        bsrc = _src(_BRIDGE)
        assert bsrc.count("buf.freeze_refs()") == 1
        # 冻结必须发生在 set_live_block_provider (None 注销分支) 内:
        # 唯一一处 buf.freeze_refs() 夹在 def 与下一个顶层 def 之间
        i_fn = bsrc.index("def set_live_block_provider")
        i_fr = bsrc.index("buf.freeze_refs()")
        i_next_def = bsrc.index("\ndef ", i_fn)
        assert i_fn < i_fr < i_next_def, "冻结必须发生在 provider 注销分支内"
        assert "if fn is None:" in bsrc[i_fn:i_fr], "注销 (None) 分支才冻结"

    def test_switch_refreshes_sidebar_active_highlight(self, monkeypatch, entries):
        """切换成功后 handler 收尾刷左栏高亮行 (refresh_session_sidebar_active,
        纯内存; 栏没开时 active_session() 为 None 静默跳过)."""
        import cli.tui_bridge as tb

        buf = _FakeBuffer()
        calls = []

        def _cli_extra(cli):
            fake = SimpleNamespace(
                log_buffer=buf,
                refresh_session_sidebar_active=lambda sid: calls.append(sid),
            )
            monkeypatch.setattr(tb, "_session", fake)

        _run_switch(monkeypatch, entries, buf, cli_extra=_cli_extra)
        assert calls == ["s1"]


# ── D. 渲染前清洗 (机器记录剥掉 / 全机器记录回落) ────────────────────────

class TestCleaning:
    def test_tui_full_history_rendered_and_cleaned_via_parser_path(self, monkeypatch, entries):
        """左栏点击同款文本命令经真解析器 → TUI 分支铺**全量**历史进 LogBuffer:
        头行 + 清洗后 4 条对话 (user/assistant/tool), 旧→新; 机器记录
        (llm_round/execute_shell/system) 与质检门记录一概不进屏."""
        buf = _FakeBuffer()
        _run_switch(monkeypatch, entries, buf)
        joined = "\n".join(buf.lines)
        assert "=== 会话 s1 完整历史日志" in joined
        assert "共 4 条对话" in joined
        assert "写个快排" in joined
        assert "好的，这是快排" in joined
        assert "write_file" in joined
        assert "已交付 qsort.py" in joined
        # 机器记录被清洗掉
        assert "llm_round" not in joined
        assert "execute_shell" not in joined
        assert "质检门" not in joined
        assert '{"phase": "invoking"' not in joined
        # 旧→新顺序: 首条 user 在前, 末条 assistant 在后
        user_idx = next(i for i, l in enumerate(buf.lines) if "写个快排" in l)
        last_idx = next(i for i, l in enumerate(buf.lines) if "已交付 qsort.py" in l)
        assert user_idx < last_idx

    def test_all_machine_ledger_no_full_history_header(self, monkeypatch, capsys):
        """账本里只有机器记录 (llm_round/execute_shell/system, 如纯质检会话) →
        不铺「完整历史日志」, 回落 session_transcript 压缩显示."""
        buf = _FakeBuffer()
        machine = [
            {"role": "llm_round", "ts": "2026-11-18T14:00:01",
             "content": '{"phase": "invoking"}', "session_id": "s1"},
            {"role": "system", "ts": "2026-11-18T14:00:02",
             "content": "质检门: 交付验收未通过", "session_id": "s1"},
            {"role": "execute_shell", "ts": "2026-11-18T14:00:03",
             "content": "[cmd=ls → exit 0]", "session_id": "s1"},
        ]
        _run_switch(monkeypatch, machine, buf,
                    transcript=[{"role": "user", "text": "旧会话残留"}])
        assert "完整历史日志" not in "\n".join(buf.lines), "全机器记录不许铺全量头行"
        out = capsys.readouterr().out
        assert "── 上次对话 ──" in out
        assert "旧会话残留" in out
        assert "质检门" not in out and "llm_round" not in out

    def test_system_only_ledger_falls_back_to_transcript(self, monkeypatch, capsys):
        """C10 后质检门只往账本写 role=system 判定记录 — 这种会话切回去
        走回落压缩显示 (有 transcript 窗口), 而不是空渲染."""
        buf = _FakeBuffer()
        _run_switch(monkeypatch, [
            {"role": "system", "ts": "2026-11-18T14:00:02",
             "content": "质检门: 交付验收通过", "session_id": "s1"},
        ], buf, transcript=[{"role": "assistant", "text": "收尾答复"}])
        assert "完整历史日志" not in "\n".join(buf.lines)
        out = capsys.readouterr().out
        assert "收尾答复" in out
        assert "质检门" not in out
