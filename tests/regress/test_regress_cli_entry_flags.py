"""回归: CLI 入口的两个遗留坑 (2026-10-30 深度检查发现)。

1. `python3 cli.py -h` / `--help` 会被当成**任务**交给模型。
   入口的判定是"有 extra_args 就跑非交互", 而 argparse 只在自己那几个参数
   (`--log-file/--dual-terminal/...`) 出现时才构造 —— 于是 `-h` 落到
   `handle_smart_request("-h")`: 用户想查用法, 模型去分析字符串 "-h"。
2. 单命令模式跑到一半 ctrl+c → asyncio 的
   `KeyboardInterrupt` + `RuntimeError: Event loop is closed` 糊满屏。
   用户要的只是一句"已中断" + 非零退出码。

断言面:
  * `--help/-h` → 打印用法, 返回 0, **绝不**进非交互执行路径
  * 用法里必须写出回退开关 (`XIAOLEI_TUI=0` 等) —— 否则用户没法自查
  * KeyboardInterrupt → 返回 130 + 一句人话, 不打 traceback
"""
import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _load_root_cli():
    spec = importlib.util.spec_from_file_location(
        "_xiaolei_cli_entry_flags_test", ROOT / "cli.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_xiaolei_cli_entry_flags_test"] = mod
    spec.loader.exec_module(mod)
    return mod


def test_help_flag_prints_usage_and_never_runs_a_task(monkeypatch, capsys):
    cli = _load_root_cli()
    monkeypatch.setattr(sys, "argv", ["cli.py", "--help"])

    def _boom(*_a, **_k):
        raise AssertionError("--help 不许被当成任务/short-circuit 到非交互执行")

    monkeypatch.setattr(cli, "_should_run_noninteractive", _boom)
    assert cli.main() == 0, "查用法是成功路径"
    out = capsys.readouterr().out
    assert "用法" in out, f"要打印用法, 实际: {out!r}"
    assert "XIAOLEI_TUI=0" in out, "回退开关必须写出来 (用户自查用)"
    assert "-h" not in out.split("环境开关")[0] or "参数必须能被识别" in out


def test_short_h_flag_same_as_long(monkeypatch, capsys):
    cli = _load_root_cli()
    monkeypatch.setattr(sys, "argv", ["cli.py", "-h"])
    monkeypatch.setattr(cli, "_should_run_noninteractive",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("不许当任务")))
    assert cli.main() == 0
    assert "用法" in capsys.readouterr().out


def test_ctrl_c_in_single_command_mode_returns_130(monkeypatch, capsys):
    cli = _load_root_cli()
    monkeypatch.setattr(sys, "argv", ["cli.py", "分析一下这个项目"])

    async def _interrupted(*_a, **_k):
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "_run_noninteractive_async", _interrupted)
    assert cli.main() == 130, "ctrl+c 应给 130 (shell 约定)"
    err = capsys.readouterr().err
    assert "已中断" in err, f"要一句人话, 实际: {err!r}"
    assert "Traceback" not in err, "不许把 asyncio 的堆栈糊给用户"


def test_usage_mentions_spinner_switch():
    """spinner 开关必须在用法里 —— 用户「不想看思考动画」时有路可走。"""
    src = (ROOT / "cli.py").read_text(encoding="utf-8")
    assert "XIAOLEI_SPINNER=0" in src
