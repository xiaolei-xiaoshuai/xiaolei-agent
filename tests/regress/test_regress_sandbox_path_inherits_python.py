"""回归守卫: 沙盒 PATH 必须继承宿主 + 当前解释器 (2026-11-12)

现场根因 (小雷考题 06 实测):
  `SandboxExecutor._execute` 把 PATH 写死成

      /usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin

  - 里面没有本机 conda / venv 的 bin → 沙盒里 `python3` 落到 CommandLineTools
    的解释器, `import pytest` 直接 `No module named pytest`。06 为此走了
    `python3 -m pip install pytest --user`, 白烧 324.8s (沙盒 HOME 重定向, 装了
    也不进本机 sys.path);
  - 也没有题目自带的 tools 目录 → 05 的 `sha256sum` 调用空转, 校验文件被写成 0 字节。

  这条链的终点是模型被迫改用 `mode='local'` → 撞无人值守危险地板被拒 → 卡死
  (01/02/03/04 全中)。所以"沙盒看不见工具"不是小毛病, 是整条失败链的起点。

修法: `sandbox_path()` —— `XIAOLEI_SANDBOX_PATH_PREPEND`(可选) → 当前解释器目录
→ 宿主 PATH → 最小兜底目录, 去重保序。隔离项 (HOME / PYTHONPATH) 不变, 不放开
文件系统边界。

守卫:
  A. 当前解释器目录在 PATH 里, 且 `python3` 解析到它;
  B. 宿主 PATH 条目被继承 (不再写死四个目录);
  C. `XIAOLEI_SANDBOX_PATH_PREPEND` 生效且排在最前;
  D. 端到端: 沙盒里 `python3 -c "import pytest"` 必须成功 (06 现场的直接回归)。
"""

import os
import shutil
import sys

import pytest

from core.tools.sandbox_executor import sandbox_path


def _dirs():
    return sandbox_path().split(os.pathsep)


def test_current_interpreter_dir_present():
    """A: 沙盒必须能看见当前解释器 (pytest 装在这里)。"""
    py_dir = os.path.dirname(os.path.abspath(sys.executable))
    assert py_dir in _dirs(), f"沙盒 PATH 缺当前解释器目录 {py_dir}"


def test_python3_resolves_to_current_interpreter():
    """A': which python3 必须命中当前解释器, 不是 CLT 的替身。"""
    which = shutil.which("python3", path=sandbox_path())
    assert which, "沙盒 PATH 里找不到 python3"
    assert os.path.realpath(which) == os.path.realpath(sys.executable), (
        f"沙盒 python3 指向 {which}, 期望 {sys.executable}")


def test_host_path_entries_inherited(monkeypatch):
    """B: 宿主 PATH 条目被继承 (旧实现写死 4 个目录, 这里不可能出现)。"""
    monkeypatch.setenv("PATH", "/custom/aaa/bin" + os.pathsep + "/custom/bbb/bin")
    dirs = _dirs()
    assert "/custom/aaa/bin" in dirs and "/custom/bbb/bin" in dirs


def test_prepend_env_first_and_dedup(monkeypatch):
    """C: XIAOLEI_SANDBOX_PATH_PREPEND 排最前, 且不与后续条目重复。"""
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setenv("XIAOLEI_SANDBOX_PATH_PREPEND", "/exam/tools:/usr/bin")
    dirs = _dirs()
    assert dirs[0] == "/exam/tools", f"prepend 必须排最前, 实得 {dirs[:3]}"
    assert dirs.count("/usr/bin") == 1, f"PATH 必须去重, 实得 {dirs}"


@pytest.mark.asyncio
async def test_sandbox_shell_can_import_pytest():
    """D: 端到端 —— 沙盒里 python3 能 import pytest (06 的 324s 弯路不许回来)。"""
    from core.tools.sandbox_executor import get_sandbox_executor
    ex = get_sandbox_executor()
    r = await ex.execute_shell(
        "python3 -c 'import pytest, sys; print(\"PYTEST_OK\", pytest.__version__, sys.executable)'"
    )
    out = (r.stdout or "") + (r.stderr or "")
    assert r.exit_code == 0 and "PYTEST_OK" in out, (
        f"沙盒 python3 必须能 import pytest, rc={r.exit_code} out={out[:400]!r}")
