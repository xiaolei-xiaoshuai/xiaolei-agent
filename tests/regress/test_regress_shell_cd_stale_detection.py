"""回归守卫: execute_shell 对 cd 命令的陈旧检测与软提示 (Pit 2+4+5)。

背景 (2026-11-26):
  - LLM 反复 `cd /some/path` 且不跟后续命令 → `cd` 本身不产出信息，只是改进程 CWD
  - 同一目录的反复 cd 被事实锚定判定为无新信息（连续 ≥3 次硬拒）
  - 用户往往误以为 cd 能"看目录"，其实要用 `ls` 或 `pwd`
  - 修复三件事：
    1. `cd` 加入只读白名单（`_SHELL_READ_ONLY_HEADS` / `_RO_SHELL_ALLOWED_HEADS`）
    2. `_shell_intent_key` 归一化：`cd /path`、`cd /path/`、`cd /path && ...` → `cd:/abs/path:`
    3. 执行前预检：裸 `cd <目录>`（无管道/串联）给**软提示**不拦截，引导用 `ls`/`pwd`/`cd && ...`

守卫断言 (monkeypatch SandboxExecutor.execute_shell, 不起真子进程, hermetic):
  A. cd 加入只读白名单：不触发只读 shell 拒绝
  B. 意图键归一化：同目录不同写法的 cd 归一为同一 intent_key
  C. 反复 cd 同目录 → 第 3 次硬拒（事实锚定生效）
  D. 裸 cd 单次执行 → 结果前附软提示（不改变 success）
  D2. `cd /path && ls` → 无软提示（非裸 cd）
  E. 不同会话隔离
"""

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from core.multi_agent_v2.tools.tool_registry import (
    _handle_execute_shell,
    _shell_intent_key,
    _is_read_only_shell,
)
from core.tools.sandbox_executor import ExecutionStatus, SandboxExecutor, SandboxResult

pytestmark = pytest.mark.asyncio


def _install(monkeypatch, outputs):
    """把 SandboxExecutor.execute_shell 换成"按序吐输出"的替身。"""
    seq = outputs if isinstance(outputs, list) else [outputs]
    cursor = {"i": 0}

    async def _fake(self, command, limits=None, session_id: str = "", background: bool = False):
        idx = min(cursor["i"], len(seq) - 1)
        cursor["i"] += 1
        return SandboxResult(
            status=ExecutionStatus.COMPLETED,
            stdout=seq[idx],
            exit_code=0,
        )

    monkeypatch.setattr(SandboxExecutor, "execute_shell", _fake)


async def _call(command, sid):
    return await _handle_execute_shell(
        {"command": command, "mode": "sandbox", "_session_id": sid}
    )


@pytest.fixture(autouse=True)
def _fresh_state():
    """模块级事实账本每测试隔离。"""
    _handle_execute_shell._cmd_count = {}
    yield
    _handle_execute_shell._cmd_count = {}


# ── A: cd 在只读白名单，不触发只读 shell 拒绝 ─────────────────────────────────────
def test_cd_in_readonly_whitelist():
    assert _is_read_only_shell("cd /tmp") is True
    assert _is_read_only_shell("cd /tmp/") is True
    # cd && ls 含 && 不视为只读（回放策略保守：串联命令有组合语义，不参与回放）
    assert _is_read_only_shell("cd /tmp && ls") is False


def test_cd_in_ro_shell_allowed_heads():
    from core.multi_agent_v2.tools.tool_registry import _RO_SHELL_ALLOWED_HEADS
    assert "cd" in _RO_SHELL_ALLOWED_HEADS


# ── B: 意图键归一化 ───────────────────────────────────────────────────────────────
def test_cd_intent_key_normalization():
    # 同目录不同写法 → 同一 intent_key
    k1 = _shell_intent_key("cd /tmp")
    k2 = _shell_intent_key("cd /tmp/")
    k3 = _shell_intent_key("cd /tmp && ls")
    k4 = _shell_intent_key("cd /tmp && pwd")
    assert k1 == k2 == k3 == k4, f"同目录 cd 变体应归一: {k1} vs {k2} vs {k3} vs {k4}"
    assert k1.startswith("cd:/tmp:"), f"应为 cd:/abs/path: 形式: {k1}"

    # ~ 展开
    k5 = _shell_intent_key("cd ~")
    import os
    home = os.path.expanduser("~").rstrip("/").lower()
    assert k5 == f"cd:{home}:", f"~ 应展开为真实 home: {k5}"

    # 不同目录 → 不同 intent_key
    k6 = _shell_intent_key("cd /var")
    assert k6 != k1, f"不同目录应归一为不同 key: {k6} vs {k1}"


# ── C: 反复 cd 同目录 → 第 3 次硬拒（事实锚定生效） ─────────────────────────────
async def test_repeated_cd_same_dir_third_refused(monkeypatch):
    _install(monkeypatch, "")  # cd 通常无 stdout
    for i in range(2):
        r = await _call("cd /tmp", "sC")
        assert r.get("success") is not False, f"前 {i + 1} 次不得拒: {r}"
    r3 = await _call("cd /tmp", "sC")
    assert r3.get("success") is False, "同一目录连续 3 次 cd 必须硬拒"
    text = str(r3.get("result", ""))
    assert "无新信息" in text or "同样结果" in text, f"拒因须点明无新信息: {text[:160]}"


# ── D: 裸 cd 单次执行 → 结果前附软提示（不改变 success） ─────────────────────────
async def test_bare_cd_soft_warning(monkeypatch):
    _install(monkeypatch, "")
    r = await _call("cd /tmp", "sD")
    assert r.get("success") is not False, "裸 cd 不得被拒，只给软提示"
    text = r["result"]["content"][0]["text"]
    assert "⚠️ 提示" in text, f"裸 cd 必须附软提示: {text[:160]}"
    assert "pwd" in text, "软提示须引导用 pwd"
    assert "ls" in text, "软提示须引导用 ls"
    assert "cd <目录> && <后续命令>" in text, "软提示须引导合并为 cd <目录> && <后续命令>"


# ── D2: 非裸 cd（带后续命令） → 无软提示 ─────────────────────────────────────────
async def test_cd_with_followup_no_warning(monkeypatch):
    _install(monkeypatch, "file1\nfile2")
    r = await _call("cd /tmp && ls", "sD2")
    assert r.get("success") is not False
    text = r["result"]["content"][0]["text"]
    # 非裸 cd 不应有软提示
    assert "⚠️ 提示" not in text, f"cd && ls 非裸 cd 不应有软提示: {text[:160]}"


# ── E: 不同会话隔离 ──────────────────────────────────────────────────────────────
async def test_different_sessions_isolated(monkeypatch):
    _install(monkeypatch, "")
    for _ in range(3):
        await _call("cd /tmp", "sE1")
    r = await _call("cd /tmp", "sE2")
    assert r.get("success") is not False, "异会话不得携带他会话的事实账本"