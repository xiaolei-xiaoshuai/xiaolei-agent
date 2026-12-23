"""确认门后续回归守卫 — 沙盒相对路径写入必须落在沙盒家里, 不许泄漏到父目录。

真实缺陷 (2026-10-23 观察): _execute_in_sandbox 的子进程 cwd=沙盒父目录
(/tmp/agent_sandbox), 相对路径写产物 (`echo leak > out.txt`) 落在父目录:
- 既不被导出扫描看到 (导出只扫 sandbox_home),
- 也不被 cleanup 清理 (tracked 文件只有 sandbox_home),
- 且父目录被多次执行共享 → 上次的泄漏文件本次还看得见 → 模型被骗。
"""

import pytest

from core.tools.sandbox_executor import SandboxExecutor


def _skip_cleanup(ex):
    """让沙盒执行后不删家目录, 供断言检查产物落点"""
    async def _noop(sandbox_id):
        pass
    ex._cleanup_sandbox = _noop
    return ex


@pytest.fixture
def hermetic_home(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("XIAOLEI_SANDBOX_EXPORT", raising=False)
    # 清扫红阶段/历史泄漏残留 (agent_sandbox 父目录是全局共享的)
    sandbox_parent = SandboxExecutor().sandbox_dir
    for stale in ("cwd_leak_probe.txt", "py_probe_write.txt", "export_probe_relative"):
        p = sandbox_parent / stale
        if p.exists():
            p.unlink()
    return tmp_path


@pytest.mark.asyncio
async def test_shell_relative_write_lands_in_sandbox_home(hermetic_home):
    """shell 相对路径写 → 产物在沙盒家内, 父目录零泄漏"""
    ex = _skip_cleanup(SandboxExecutor())
    sr = await ex.execute_shell("echo leak > cwd_leak_probe.txt")
    assert sr.status.value == "completed", sr.error_message
    home = ex.sandbox_dir / sr.sandbox_id
    assert (home / "cwd_leak_probe.txt").exists(), "相对写入必须落在沙盒家"
    assert not (ex.sandbox_dir / "cwd_leak_probe.txt").exists(), \
        "父目录不许出现泄漏产物 (旧行为 cwd=父目录受害者)"


@pytest.mark.asyncio
async def test_python_relative_write_lands_in_sandbox_home(hermetic_home):
    """execute_python 相对路径写 → 同样落沙盒家"""
    ex = _skip_cleanup(SandboxExecutor())
    sr = await ex.execute_python(
        "open('py_probe_write.txt','w').write('leaked?no;')  # 相对路径写")
    assert sr.status.value == "completed", sr.error_message
    home = ex.sandbox_dir / sr.sandbox_id
    assert (home / "py_probe_write.txt").exists()
    assert not (ex.sandbox_dir / "py_probe_write.txt").exists()


@pytest.mark.asyncio
async def test_relative_product_now_visible_to_export_scan(hermetic_home):
    """相对路径产物此前导出扫描看不见 → 现在必须能被扫到并导出 (无人值守照常导出)"""
    ex = SandboxExecutor()
    sr = await ex.execute_shell("echo visible > export_probe_relative.txt")
    assert sr.status.value == "completed"
    desktop = hermetic_home / "Desktop"
    assert (desktop / "export_probe_relative.txt").exists(), \
        f"相对路径产物必须进入导出扫描; desktop={list(desktop.iterdir()) if desktop.exists() else '无'}"
