"""真实场景守卫: 沙盒 shell 后台模式端到端（2026-12-20 P2）

钉死的是真跑出来的事实，不用 fake / monkeypatch 执行器：

1. ``execute_shell(command=..., mode='sandbox', background=True)`` **立即返回**
   带 ``task_id / spill / sandbox_id / pid`` 的 background 回执（不等命令跑完）；
2. 命令在沙盒 cwd 里真跑，相对路径产物落在
   ``<tmp>/agent_sandbox/<sandbox_id>/`` 内，宿主 cwd 零污染；
3. ``wait_shell(task_id=...)`` 真拉到终态 + 真实输出；
4. spill 文件有完整输出。

这是给 3 个未提交改动（background_shell 的 cwd / tool_registry 的沙盒放行 /
sandbox_executor 的 _execute_shell_background）补的最小行为守卫。
"""
import asyncio
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

MARKER = "sandbox_bg_e2e_marker.txt"
SENTINEL = "REAL_SANDBOX_OK"


@pytest.fixture
def sandbox_root():
    root = Path(tempfile.gettempdir()) / "agent_sandbox"
    yield root


def test_sandbox_background_real_scene(tmp_path, monkeypatch, sandbox_root):
    from core.multi_agent_v2.tools import tool_registry as tr

    # 宿主 cwd = tmp_path；命令里用相对路径，若回落宿主执行就会污染这里。
    monkeypatch.chdir(tmp_path)
    cmd = f"sleep 2; printf '{SENTINEL}' > {MARKER}; cat {MARKER}"

    async def flow():
        t0 = time.monotonic()
        started = await tr._handle_execute_shell({
            "command": cmd, "mode": "sandbox", "background": True, "timeout": 30,
        })
        elapsed = time.monotonic() - t0
        waited = await tr._handle_wait_shell({"task_id": started["metadata"]["task_id"],
                                              "timeout": 15})
        return started, waited, elapsed

    started, waited, elapsed = asyncio.run(flow())
    md = started["metadata"]

    # ① 立即返回：真命令 sleep 2，启动回执必须远早于 2 秒
    assert elapsed < 1.5, f"background 应异步返回，实际耗时 {elapsed:.2f}s"
    assert md["status"] == "background"
    assert md["background"] is True
    assert md["mode"] == "sandbox"
    for key in ("task_id", "spill", "sandbox_id", "pid"):
        assert md.get(key), f"回执缺 {key}: {md}"
    assert "wait_shell" in started["result"]["content"][0]["text"]

    # ② wait_shell 真拉到终态 + 真实输出
    wm = waited["metadata"]
    assert wm["background_task"] == md["task_id"]
    assert wm["state"] not in ("running", "unknown"), f"应已终态，实得 {wm}"
    assert SENTINEL in waited["result"]["content"][0]["text"]

    # ③ 产物在沙盒内，宿主 cwd 零污染
    sandbox_home = sandbox_root / md["sandbox_id"]
    marker = sandbox_home / MARKER
    assert marker.is_file(), f"相对路径产物应落在沙盒 cwd: {marker}"
    assert marker.read_text(encoding="utf-8") == SENTINEL
    assert not (tmp_path / MARKER).exists(), "沙盒命令污染了宿主 cwd"

    # ④ spill 文件有完整输出
    spill = Path(md["spill"])
    assert spill.is_file() and SENTINEL in spill.read_text(encoding="utf-8", errors="replace")

    # 清理：终态任务 cancel 无害；沙盒目录由本次测试独占，直接删
    try:
        asyncio.run(tr._handle_wait_shell({"task_id": md["task_id"], "cancel": True}))
    except Exception:
        pass
    shutil.rmtree(sandbox_home, ignore_errors=True)


def test_sandbox_background_exit_code_real(tmp_path, monkeypatch, sandbox_root):
    """真实非零退出码也要如实透传（不是一律 exit=None 的假后台回执）。"""
    from core.multi_agent_v2.tools import tool_registry as tr

    monkeypatch.chdir(tmp_path)

    async def flow():
        started = await tr._handle_execute_shell({
            "command": "sleep 1; printf 'before_exit\\n'; exit 7",
            "mode": "sandbox", "background": True, "timeout": 30,
        })
        waited = await tr._handle_wait_shell({"task_id": started["metadata"]["task_id"],
                                              "timeout": 15})
        return started, waited

    started, waited = asyncio.run(flow())
    assert started["metadata"]["status"] == "background"
    assert waited["metadata"]["state"] not in ("running", "unknown")
    assert "before_exit" in waited["result"]["content"][0]["text"]
    # 真实文案: "后台命令退出码 7（非 0 = 命令本身失败，不是被超时杀的）"
    assert "退出码 7" in waited["result"]["content"][0]["text"]

    try:
        asyncio.run(tr._handle_wait_shell({"task_id": started["metadata"]["task_id"],
                                           "cancel": True}))
    except Exception:
        pass
