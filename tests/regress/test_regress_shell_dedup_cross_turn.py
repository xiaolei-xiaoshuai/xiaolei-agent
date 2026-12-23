"""回归守卫: 探查/读取去重计数跨轮失效 (2026-10-17 缺陷2, baidu 热搜事故)

根因 (08:54-08:58 真实日志 + "你好"日志):
  - run_react 入口每轮全清 _cmd_count / _read_count (react_core.py 旧 2757-2764)
    → 用户换个说法再问 → 新 run_react → 计数清零 → agent 又从头循环同一批探查
    (ls ~/.xiaolei/truncated/ 反复 5 次无人拦)
  - 旧清块还有隐藏 bug: _handle_execute_shell 未 import, NameError 被 except 吞掉,
    shell 计数从未真正被清过 — 行为不一致且无人知晓。

修复 (会话分桶, 对齐 _written_file_registry P2② 会话分桶精神):
  - tool_executor 向 execute_shell / read_file 的 arguments 注入 _session_id
    (ctx._session_id 优先 — 修复(B) 跨回合稳定会话 id)
  - handler 侧计数按 <sid>|<key> 分桶, 无 _session_id 的调用方落 "_global" 桶
  - run_react 入口不再全清 (会话内累计正是治跨轮重查循环); 4096 上界整桶淘汰最旧

守卫断言 (monkeypatch SandboxExecutor.execute_shell, 不起真沙盒子进程, hermetic):
  A. 同会话同一精确命令第 3 次被拒 (10-16 blocking 语义保持)
  B. 模拟"新轮次" — 无重置动作, 同会话同命令仍被拒 (跨轮累计, 治本)
  C. 不同会话同命令互不影响 (桶隔离, 子代理与主代理天然不串)
  D. 无 _session_id 参数 → "_global" 桶独立生效
  E. read_file "已读" 拦截同样跨轮累计 (同会话第 2 次不再读盘), 异会话不受影响
"""

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from core.multi_agent_v2.tools.tool_registry import _handle_execute_shell, _handle_read_file
from core.multi_agent_v2.tools.tool_result import from_handler
from core.tools.sandbox_executor import ExecutionStatus, SandboxExecutor, SandboxResult

pytestmark = pytest.mark.asyncio


@pytest.fixture
def fake_sandbox(monkeypatch):
    """execute_shell 走 sandbox 模式但不起真子进程 — fake execute_shell 直接返回成功"""
    async def _fake_execute_shell(self, command, limits=None, session_id="", background=False):
        return SandboxResult(status=ExecutionStatus.COMPLETED, stdout="fake-ok", exit_code=0)
    monkeypatch.setattr(SandboxExecutor, "execute_shell", _fake_execute_shell)

    # 模块级计数桶隔离 (对齐 tests/conftest.py:150 的每测试清理)
    _handle_execute_shell._cmd_count = {}
    _handle_read_file._read_count = {}
    _handle_read_file._unique_files = set()
    yield
    _handle_execute_shell._cmd_count = {}
    _handle_read_file._read_count = {}
    _handle_read_file._unique_files = set()


_CMD = "ls -la ~/.xiaolei/truncated/"


async def test_same_session_third_exact_call_refused(fake_sandbox):
    """A: 同会话同一精确命令第 3 次 → success=False (blocking 语义保持)"""
    for i in range(2):
        r = await _handle_execute_shell({"command": _CMD, "mode": "sandbox", "_session_id": "sessA"})
        assert r.get("success") is not False, f"第 {i+1} 次不得拒: {r}"
    r = await _handle_execute_shell({"command": _CMD, "mode": "sandbox", "_session_id": "sessA"})
    assert r.get("success") is False, "第 3 次同命令必须 success=False"


async def test_cross_turn_same_session_still_blocked(fake_sandbox):
    """B (治本): 模拟"新轮次" — 旧代码 run_react 入口会全清计数, 现在无重置动作,
    同会话同命令必须仍被拒 (用户换个说法再问, agent 不会重查循环)"""
    for _ in range(3):
        r = await _handle_execute_shell({"command": _CMD, "mode": "sandbox", "_session_id": "sessA"})
    assert r.get("success") is False
    # 轮次 2: 旧语义 = 这里发生 _cmd_count = {} 全清; 新语义 = 无清桶动作
    r2 = await _handle_execute_shell({"command": _CMD, "mode": "sandbox", "_session_id": "sessA"})
    assert r2.get("success") is False, "跨轮后同会话同命令不得放行 (跨轮累计)"


async def test_different_session_isolated(fake_sandbox):
    """C: sessB 第一次执行同一命令必须放行 — 会话桶天然隔离 (子代理/主代理不串)"""
    for _ in range(3):
        await _handle_execute_shell({"command": _CMD, "mode": "sandbox", "_session_id": "sessA"})
    r = await _handle_execute_shell({"command": _CMD, "mode": "sandbox", "_session_id": "sessB"})
    assert r.get("success") is not False, "不同会话不得携带他会话计数"


async def test_no_session_uses_global_bucket(fake_sandbox):
    """D: 无 _session_id 的老调用方落 "_global" 桶, 独立计数 3 次后同样被拒"""
    for _ in range(2):
        r = await _handle_execute_shell({"command": "echo global_probe_xyz", "mode": "sandbox"})
        assert r.get("success") is not False
    r = await _handle_execute_shell({"command": "echo global_probe_xyz", "mode": "sandbox"})
    assert r.get("success") is False, "_global 桶 3 次同命令必须拒"
    # _global 桶不得误伤命名会话
    r2 = await _handle_execute_shell({"command": "echo global_probe_xyz", "mode": "sandbox", "_session_id": "sessX"})
    assert r2.get("success") is not False


async def test_read_file_repeat_block_survives_new_turn(fake_sandbox, tmp_path):
    """E: read_file 同会话第 2 次读同文件 → "已读"拦截 (不再读盘), 且跨轮不重置; 异会话第 1 次正常读"""
    f = tmp_path / "probe_data.md"
    f.write_text("line1\nline2\n", encoding="utf-8")
    a = str(f)

    r1 = await _handle_read_file({"path": a, "_session_id": "sessA"})
    assert r1.get("ok") is True
    # 注: 正常读取尾行有 "📊 已读取 N 个不同文件" 统计, 重复拦截标记是 "[已读]" — 判据须用带括号的全marker
    assert "[已读]" not in from_handler(r1), "第 1 次必须是正常读取"

    # 轮次 2 (旧代码在 run_react 入口全清 _read_count, 这里会放行重读)
    r2 = await _handle_read_file({"path": a, "_session_id": "sessA"})
    assert "[已读]" in from_handler(r2), "同会话跨轮第 2 次必须命中『[已读]』拦截"

    r3 = await _handle_read_file({"path": a, "_session_id": "sessB"})
    assert r3.get("ok") is True
    assert "[已读]" not in from_handler(r3), "异会话第 1 次不得误拦"
