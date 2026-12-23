"""回归: 非交互 CLI 的 `--log-file` 必须真的写日志, 且不能漏进任务串。

2026-10-22 排查 (dive 复跑要求 `--log-file`):
  · `cli/cli.py` 旧实现 `_extra_args = [a for a in argv if ...]` 只过滤 flag
    本身, `--log-file /tmp/x.log` 的**值** `/tmp/x.log` 留在命令里 →
    任务变成 "分析 … /tmp/x.log";
  · 随后裸调 `init_logger()` 不带 log_file → 文件根本没建, 事后无日志可查;
  · 根 `cli.py` 的 `_parse_extra_args` 早已处理值, 两个入口行为不一致。

修法: `_parse_script_argv` 同时拆出 extra / log_file / no_console,
`init_logger(log_file=..., log_to_console=...)` 按参数初始化。
"""
import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]


def _run_no_tty(args, timeout=120):
    env = dict(os.environ)  # conftest 已注入 XIAOLEI_STATE_DIR 沙盒
    return subprocess.run(
        [sys.executable, *args],
        cwd=str(REPO),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        timeout=timeout,
    )


def test_noninteractive_log_file_space_form(tmp_path):
    log = tmp_path / "argtest.log"
    r = _run_no_tty(["-m", "cli.cli", "/help", "--log-file", str(log)])
    out = r.stdout or ""
    assert r.returncode == 0, f"exit={r.returncode}, out={out[-800:]}"
    assert log.exists(), f"--log-file 没生效, 文件未创建: {out[-800:]}"
    assert "未知命令" not in out, f"log 路径漏进命令串了: {out[-800:]}"


def test_noninteractive_log_file_equals_form(tmp_path):
    log = tmp_path / "argtest2.log"
    r = _run_no_tty(["-m", "cli.cli", "/help", f"--log-file={log}"])
    out = r.stdout or ""
    assert r.returncode == 0, f"exit={r.returncode}, out={out[-800:]}"
    assert log.exists(), f"--log-file= 形式没生效: {out[-800:]}"
