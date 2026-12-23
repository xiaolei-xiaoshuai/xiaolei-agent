"""回归: CLI 双入口收敛为单实现 + `-c` 单独出现也走非交互 (2026-10-23)。

根因:
  - 根 `cli.py` 与 `cli/cli.py` 各有一份 `_parse_*` / `-c` / 日志初始化 /
    `boot_plugin_layer`；`-c` 只在 `cli/cli.py` 里接线，根入口静默忽略。
  - `cli/cli.py` 旧实现在 `if __name__` 之前就执行非交互分支（import 即跑）。
  - `-c` 不带任务时，旧逻辑因 `if _extra_args:` 直接掉进交互 REPL。

修法:
  - 根 `cli.py` 成为唯一实现（`_parse_script_argv` / `_run_noninteractive_async`
    / `_exec_argv` / `boot_plugin_layer` / `resolve_cli_continuation`）；
  - `cli/cli.py` 只按路径加载根入口并调用 `main()`；
  - `_should_run_noninteractive(extra_args, want_continue)` 让 `-c` 单独出现
    也能进入非交互续接路径。
"""
import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _load_root_cli():
    spec = importlib.util.spec_from_file_location(
        "_xiaolei_cli_single_entry_test", ROOT / "cli.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_xiaolei_cli_single_entry_test"] = mod
    spec.loader.exec_module(mod)
    return mod


class TestParserSingleSource:
    def test_continue_flag_is_stripped_but_detected(self):
        cli = _load_root_cli()
        extra, log_file, no_console = cli._parse_script_argv([
            "-c", "分析 dive 的 11 章", "--log-file", "/tmp/x.log",
            "--no-console-log",
        ])
        assert extra == ["分析 dive 的 11 章"]
        assert log_file == "/tmp/x.log"
        assert no_console is True
        assert cli._has_continue_flag(["-c", "分析"]) is True
        assert cli._has_continue_flag(["分析"]) is False

    def test_log_value_never_leaks_into_task(self):
        cli = _load_root_cli()
        assert cli._parse_extra_args(
            ["--log-file", "/tmp/a.log", "/run", "foo"]) == ["/run", "foo"]
        assert cli._parse_extra_args(
            ["-l", "/tmp/a.log", "/run", "foo"]) == ["/run", "foo"]
        assert cli._parse_extra_args(
            ["--log-file=/tmp/a.log", "/run", "foo"]) == ["/run", "foo"]


class TestModeSelection:
    def test_continue_alone_runs_noninteractive(self):
        cli = _load_root_cli()
        assert cli._should_run_noninteractive([], True) is True, (
            "`xiaolei -c` 不带任务时仍应走非交互续接，而不是掉进 REPL")
        assert cli._should_run_noninteractive([], False) is False
        assert cli._should_run_noninteractive(["任务"], False) is True


class TestSingleImplementation:
    def test_root_has_all_wiring(self):
        src = (ROOT / "cli.py").read_text(encoding="utf-8")
        for needle in (
            "boot_plugin_layer",
            # 2026-10-26: 接线加了 chooser(多任务让用户选), 仍是同一接缝
            "resolve_cli_continuation(_extra_args,",
            "def _parse_script_argv",
            "def _run_noninteractive_async",
            "def _exec_argv",
        ):
            assert needle in src, f"根 cli.py 缺少 {needle}"

    def test_wrapper_is_thin_and_import_safe(self):
        src = (ROOT / "cli" / "cli.py").read_text(encoding="utf-8")
        assert "_entry.main()" in src
        assert "def _parse_script_argv" not in src, (
            "cli/cli.py 又长出了第二份参数解析")
        assert "resolve_cli_continuation" not in src, (
            "cli/cli.py 又长出了第二份续接裁决")
        # 旧实现的模块级副作用代码不能复活
        assert "asyncio.run(_exec_argv())" not in src
