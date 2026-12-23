"""回归守卫: execute_shell 探查去重 = 事实锚定 (OpenCode 哲学), 不再是纯次数。

背景 (2026-10-19 百度热搜事故复盘):
  旧实现 `_cmd_count[<sid>|<key>]` 按"同一命令 / 同一语义意图"累计**次数**, ≥3 次即
  `success=False` 硬拒 — 完全不看这 3 次是否拿到了**不同**的结果。这跟 OpenCode
  "防死循环的信号应该是『事实』(有没有变化/进展), 不是『次数』" 相反, 会误杀确实
  有新进展的重复探查。

新口径 (core/multi_agent_v2/tools/tool_registry.py `_shell_fact_track`):
  - 同一 key 记录**上一次实际输出指纹** (归一化: 去命令回显首行 + 压缩空白 + 截断 500 字);
  - 本次输出与上次**相同** → 无进展, 计数 +1;
  - 本次输出与上次**不同** → 有进展 → 计数清零并更新指纹;
  - 仅"连续 ≥3 次输出完全相同"才 `success=False` 硬拒。
  取舍: 输出只有命令执行后才拿得到 → 采用"先执行后判定", 命令照跑, 拿到输出再比对。

守卫断言 (monkeypatch SandboxExecutor.execute_shell, 不起真子进程, hermetic):
  A. 同一命令连续 3 次输出**相同** → 第 3 次 hard-reject (blocking 力度保持);
  B. 同一命令连续多次输出**不同** → 每次都放行 (有新信息不惩罚);
  C. 同一语义意图 (写法不同) 输出**相同** → 第 3 次 hard-reject;
  D. 同一语义意图输出**不同** → 每次都放行;
  E. 不同会话互相独立;
  F. 硬拒文案明确告诉 LLM "同样命令已返回同样结果, 别再换写法重查"。
"""

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from core.multi_agent_v2.tools.tool_registry import _handle_execute_shell
from core.tools.sandbox_executor import ExecutionStatus, SandboxExecutor, SandboxResult

pytestmark = pytest.mark.asyncio

# 所有命令都落到存在路径, 避免触发"路径不存在" hint 干扰输出指纹
_CMD = "ls /tmp"


@pytest.fixture(autouse=True)
def _fresh_state():
    """模块级事实账本每测试隔离 (对齐 tests/conftest.py 的 _cmd_count 清理)。"""
    _handle_execute_shell._cmd_count = {}
    yield
    _handle_execute_shell._cmd_count = {}


def _install(monkeypatch, outputs):
    """把 SandboxExecutor.execute_shell 换成"按序吐输出"的替身。

    outputs: 单个 str (每次同输出) 或 list[str] (依次返回, 越界后重复最后一个)。
    """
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
        {"command": command, "mode": "sandbox", "_session_id": sid})


# ── A: 同命令, 输出相同 → 第 3 次硬拒 ─────────────────────────────────────────
async def test_same_command_identical_output_third_refused(monkeypatch):
    _install(monkeypatch, "same-payload")
    for i in range(2):
        r = await _call(_CMD, "sA")
        assert r.get("success") is not False, f"前 {i + 1} 次不得拒: {r}"
    r3 = await _call(_CMD, "sA")
    assert r3.get("success") is False, "同一命令连续 3 次同输出必须硬拒"


# ── B: 同命令, 输出不同 → 永不因重复被拒 (有新信息) ───────────────────────────
async def test_same_command_varying_output_never_refused(monkeypatch):
    _install(monkeypatch, [f"payload-{i}" for i in range(8)])
    for i in range(6):
        r = await _call(_CMD, "sB")
        assert r.get("success") is not False, (
            f"第 {i + 1} 次拿到不同输出 (=有新信息), 不得拒: {r}")


# ── C: 同一意图 (写法不同), 输出相同 → 第 3 次硬拒 ────────────────────────────
async def test_same_intent_identical_output_third_refused(monkeypatch):
    _install(monkeypatch, "no-match")
    # 三条命令写法不同但 _shell_intent_key 归一为同一意图 (ls:/tmp:F)
    variants = [
        "ls /tmp | grep -i aaa",
        "ls /tmp | grep -i bbb",
        "ls /tmp | grep -i ccc",
    ]
    r1 = await _call(variants[0], "sC")
    assert r1.get("success") is not False, "第 1 次不得拒"
    r2 = await _call(variants[1], "sC")
    assert r2.get("success") is not False, "第 2 次不得拒"
    r3 = await _call(variants[2], "sC")
    assert r3.get("success") is False, "同一意图连续 3 次同输出必须硬拒"
    text = str(r3.get("result", ""))
    assert "同一目标" in text or "意图相同" in text, f"拒因须点明意图重复: {text[:160]}"


# ── D: 同一意图, 输出不同 → 永不因重复被拒 ────────────────────────────────────
async def test_same_intent_varying_output_never_refused(monkeypatch):
    _install(monkeypatch, [f"match-{i}" for i in range(8)])
    variants = [
        "ls /tmp | grep -i aaa",
        "ls /tmp | grep -i bbb",
        "ls /tmp | grep -i ccc",
        "ls /tmp | grep -i ddd",
    ]
    for i, cmd in enumerate(variants):
        r = await _call(cmd, "sD")
        assert r.get("success") is not False, (
            f"同一意图第 {i + 1} 次拿到不同输出, 不得拒: {r}")


# ── E: 不同会话互相独立 ──────────────────────────────────────────────────────
async def test_different_sessions_isolated(monkeypatch):
    _install(monkeypatch, "same-payload")
    for _ in range(3):
        await _call(_CMD, "sE1")
    r = await _call(_CMD, "sE2")
    assert r.get("success") is not False, "异会话不得携带他会话的事实账本"


# ── F: 硬拒文案必须引导 LLM 停止换写法重查 ───────────────────────────────────
async def test_reject_message_tells_llm_stop_rewriting(monkeypatch):
    _install(monkeypatch, "same-payload")
    r = None
    for _ in range(3):
        r = await _call(_CMD, "sF")
    assert r.get("success") is False
    text = r["result"]["content"][0]["text"]
    assert "执行" in text, "拒因须说明已执行过"
    assert "同样命令已返回同样结果" in text
    assert "换写法" in text, "须明确劝阻换写法重查"
