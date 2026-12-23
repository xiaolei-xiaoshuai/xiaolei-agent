"""回归: cli/cli.py 非交互路径 sys.path 误插 cli/ 目录自身 → 'cli' is not a package.

根因: cli/cli.py 曾 `sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))`
— `__file__` 是 cli/cli.py, dirname 拿到的是 cli/ 目录本身。插入后顶层
`from cli.enhanced_cli import EnhancedCLI` 把 `cli` 解析成 cli/cli.py 普通模块
(而非 cli/ 包), 非交互模式直接 ModuleNotFoundError。
修复: 改取上一级 (项目根目录)。

守卫判据: 在"项目根不在 sys.path"的干净解释器里跑
`python cli/cli.py --single-terminal /fun fact`, 必须正常打印冷知识且退出码 0
(修复前: 非交互分支 ModuleNotFoundError, EXIT=1)。
"""
import os
import subprocess
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]


def _run_cli(*argv: str) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    # 关键: 确保 cwd 与 PYTHONPATH 都不提供项目根 — 只有 cli.py 自己插的路径能救场。
    # 不加 -S/-E: 二者都会绕开 venv site-packages (rich 等依赖), 且与本回归根因 (包解析) 无关。
    env["PYTHONPATH"] = ""
    env["PYTHONNOUSERSITE"] = "1"
    py = _REPO_ROOT / ".venv" / "bin" / "python"
    if not py.exists():
        py = Path(sys.executable)
    return subprocess.run(
        [str(py), str(_REPO_ROOT / "cli" / "cli.py"), *argv],
        cwd=str(_REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )


def test_noninteractive_path_fixes_cli_package_resolution():
    """`--single-terminal /fun fact`: 修复前非交互分支直接 ModuleNotFoundError。"""
    proc = _run_cli("--single-terminal", "/fun fact")
    assert "'cli' is not a package" not in proc.stderr, (
        f"非交互路径仍把 cli/ 目录自身插进 sys.path 导致包解析失败:\n"
        f"stderr: {proc.stderr[-2000:]}"
    )
    assert proc.returncode == 0, (
        f"非交互 /fun fact 应正常退出 0 (实际 {proc.returncode}):\n"
        f"stdout: {proc.stdout[-2000:]}\nstderr: {proc.stderr[-2000:]}"
    )
    assert "冷知识" in proc.stdout, (
        f"/fun fact 应打印冷知识内容:\n{proc.stdout[-2000:]}"
    )


def test_cli_py_does_not_insert_its_own_dir():
    """静态门禁: sys.path 插入必须是项目根 (cli/ 的上一级), 而非 cli/ 自身。"""
    src = (_REPO_ROOT / "cli" / "cli.py").read_text(encoding="utf-8")
    assert "os.path.dirname(os.path.dirname(os.path.abspath(__file__)))" in src, (
        "cli.py 必须把项目根目录 (cli/ 的上一级) 加入 sys.path"
    )
