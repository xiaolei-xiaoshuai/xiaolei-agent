"""回归: `-c list` 只列未完成任务, 不续接也不执行（2026-10-26 遗留项 4）。

现场:
    想先看看桌上有几件没干完的活儿, 只能 `-c 继续` 让模型进去 (可能直接开干),
    或者自己去翻 `~/.xiaolei/goals/`。缺一个纯只读入口。

修法:
    `task_continuation.is_list_request()` 认 `-c list` / `-c ls` / `-c 列表`
    (必须单独一个 token); `resolve_cli_continuation` 遇到它直接返回 not-found,
    CLI 的 `_print_unfinished_list()` 打印清单后 return 0 —— 不建会话、不跑模型。
"""
import importlib.util
import sys
from pathlib import Path

from core.memory import task_continuation as tc

ROOT = Path(__file__).resolve().parents[2]


def _load_root_cli():
    spec = importlib.util.spec_from_file_location(
        "_xiaolei_cli_list_test", ROOT / "cli.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_xiaolei_cli_list_test"] = mod
    spec.loader.exec_module(mod)
    return mod


class TestListRequestDetection:
    def test_accepts_single_token_forms(self):
        for tok in ("list", "LIST", "ls", "列表"):
            assert tc.is_list_request([tok]), f"{tok} 应识别为只列请求"

    def test_rejects_multi_token_hint(self):
        assert not tc.is_list_request(["list", "那个报告"]), (
            "多词是任务提示, 不能当 list 吞掉"
        )

    def test_rejects_empty_and_continuation_words(self):
        assert not tc.is_list_request([])
        assert not tc.is_list_request(["继续"])
        assert not tc.is_list_request(["1"]), "编号是选任务, 不是列清单"


class TestResolveNeverHijacks:
    def test_list_does_not_resume_even_with_goals(self, monkeypatch):
        monkeypatch.setattr(tc, "_all_unfinished", lambda: [
            {"task": "某件事", "session_id": "s1", "exit_reason": "round_limit"},
        ])
        cmd, found = tc.resolve_cli_continuation(["list"])
        assert found is False, "`-c list` 绝不能续接"
        assert "<任务接续>" not in cmd

    def test_numeric_still_selects(self, monkeypatch):
        monkeypatch.setattr(tc, "_all_unfinished", lambda: [
            {"task": "某件事", "session_id": "s1", "exit_reason": "round_limit"},
        ])
        monkeypatch.setattr(tc, "build_continuation_context",
                            lambda *a, **k: "<任务接续>x</任务接续>")
        cmd, found = tc.resolve_cli_continuation(["1"])
        assert found is True and "某件事" not in cmd  # 块由 build_* 提供


class TestCliPrintsOnly:
    def test_prints_menu_and_returns_true(self, monkeypatch, capsys):
        cli = _load_root_cli()
        monkeypatch.setattr(tc, "list_unfinished", lambda: [
            {"task": "把报告写完", "session_id": "s1", "exit_reason": "round_limit",
             "saved_at": "2026-10-26T10:00:00", "rounds_done": 3, "max_rounds": 15},
        ])
        monkeypatch.setattr(tc, "_all_unfinished", lambda: tc.list_unfinished())
        assert cli._print_unfinished_list(["list"]) is True
        out = capsys.readouterr().out
        assert "把报告写完" in out
        assert "-c N" in out or "-c 1" in out

    def test_empty_goals_says_so(self, monkeypatch, capsys):
        cli = _load_root_cli()
        monkeypatch.setattr(tc, "_all_unfinished", lambda: [])
        assert cli._print_unfinished_list(["list"]) is True
        assert "没有未完成" in capsys.readouterr().out

    def test_normal_hint_not_intercepted(self):
        cli = _load_root_cli()
        assert cli._print_unfinished_list(["继续"]) is False
        assert cli._print_unfinished_list([]) is False


class TestReplTextList:
    """REPL 里直接打 `-c list` 也要只列不接 (argv 之外的第二条入口)。"""

    def test_flag_forms(self):
        for text in ("-c list", "--continue list", "-c 列表", "-c ls", "-c LIST"):
            assert tc.list_request_from_text(text), f"{text!r} 应识别为只列"

    def test_chinese_continue_prefix(self):
        assert tc.list_request_from_text("继续上次 list")

    def test_task_text_is_not_swallowed(self):
        assert not tc.list_request_from_text("-c list 那个报告")
        assert not tc.list_request_from_text("帮我列一下文件")
        assert not tc.list_request_from_text("-c 继续")

    def test_render_is_single_source(self, monkeypatch):
        monkeypatch.setattr(tc, "_all_unfinished", lambda: [
            {"task": "修登录页", "session_id": "s9", "exit_reason": "round_limit",
             "saved_at": "2026-10-26T21:00:00", "rounds_done": 2, "max_rounds": 15},
        ])
        out = tc.render_unfinished_list()
        assert "修登录页" in out and "-c N" in out

    def test_argv_and_repl_share_wording(self, monkeypatch, capsys):
        """CLI 与 REPL 用同一渲染源 —— 不出现两套措辞。"""
        cli = _load_root_cli()
        monkeypatch.setattr(tc, "_all_unfinished", lambda: [])
        cli._print_unfinished_list(["list"])
        assert capsys.readouterr().out.strip() == tc.render_unfinished_list()

    def test_chat_handler_intercepts_both_entry_points(self):
        src = (ROOT / "cli/handlers/chat_handler.py").read_text(encoding="utf-8")
        assert src.count("list_request_from_text(request)") >= 2, (
            "两个 REPL 入口(带/不带历史)都要拦 `-c list`"
        )
        assert "print(render_unfinished_list())" in src
