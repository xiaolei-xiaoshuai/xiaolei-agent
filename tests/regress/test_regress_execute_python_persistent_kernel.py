"""回归守卫: execute_python 本地模式持久内核 (P0-1, 2026-11-29).

根因 (ARC bench 14/15 报告 §3.1 无变量态): 每次 execute_python 调用都是全新
命名空间 — 中间分析结果 (连通块/patch/source-match 坐标) 每换一个探针脚本
都要从头重算, 36 次迭代 = 重推 36 轮。bench_15 日志 38/40/44 行实锤:
连续 `[本地] ❌ NameError: name 'w' is not defined` (模型以为上一调用的 w 还在)。

修法 (core/multi_agent_v2/agents/scratch_kernel.py + tool_registry 本地路径):
- 进程级会话键命名空间 (类比 REPL: 同一 dict 跨多次 exec), 变量跨调用存活;
  首调用把 puzzle grid 与中间量存成变量, 后续探针直接引用。
- 无 _session_id → 内核上走一次性无状态 ns（2026-12-20 起，仍带 join(timeout) 硬顶；
  旧「进程内 exec 无超时」洞只留在 XIAOLEI_PYTHON_KERNEL=0 回滚路径）。
- reset=True → 清空该会话命名空间。
- 32MB 浅估预算: 超限强制重置并告知。
- 超时: worker 线程 + join(timeout); 到点弃线程 (daemon) + 丢弃该会话命名空间
  (防毒丸) + timed_out 回执 (对齐 shell「⏱️ 预算到点 ≠ 代码失败」语义, exit=124)。
- 回滚 XIAOLEI_PYTHON_KERNEL=0 → 一次性 exec 旧行为。

另: TOOL_TIMEOUTS["execute_python"] 45→120 (与 handler 默认预算同源) —
旧 45s 外层绳先于 handler 自己的 120s 超时墙到点, bench 表现为「45s 上限」。

守卫 (报告 §P0-1): 跨调用变量 / reset 语义 / 内存守卫 / 超时仍生效 / 会话间不串 /
无会话=无状态 / env 回滚 / handler 接线。
"""
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
os.chdir(ROOT)


def _kernel():
    from core.multi_agent_v2.agents import scratch_kernel
    scratch_kernel.get_kernel().clear_all()
    return scratch_kernel


@pytest.fixture(autouse=True)
def _kernel_env_on(monkeypatch):
    monkeypatch.setenv("XIAOLEI_PYTHON_KERNEL", "1")
    yield
    _kernel().get_kernel().clear_all()


class TestKernelCrossCall:
    def test_variables_survive_across_calls(self):
        k = _kernel()
        assert k.get_kernel().run("grid = [[1, 2], [3, 4]]", "s1").ok
        r2 = k.get_kernel().run("print(len(grid))", "s1")
        assert r2.ok and "2" in r2.stdout, "第二次调用必须看到第一次的 grid"

    def test_sessions_do_not_cross(self):
        m = _kernel()
        m.get_kernel().run("secret = 42", "sA")
        r = m.get_kernel().run("print(secret)", "sB")
        assert not r.ok and "NameError" in r.error_name, "会话间变量不得串"

    def test_reset_clears_namespace(self):
        m = _kernel()
        m.get_kernel().run("a = 1", "s1")
        r = m.get_kernel().run("print(a)", "s1", reset=True)
        assert not r.ok and "NameError" in r.error_name, "reset=True 必须清空命名空间"

    def test_no_session_id_is_stateless(self):
        m = _kernel()
        m.get_kernel().run("x = 9", "")
        r = m.get_kernel().run("print(x)", "")
        assert not r.ok and "NameError" in r.error_name, "无会话 = 一次性 exec, 不破默认语义"


class TestKernelMemoryGuard:
    def test_oversized_namespace_reset_with_note(self):
        m = _kernel()
        k = m.get_kernel()
        r1 = k.run("big = [0] * 20_000_000", "s1")
        # 浅估 20M 指针 ≈ 160MB > 32MB 预算 → 成功但执行后强制重置 + 告知
        assert r1.ok and r1.reset_note, "超限必须有 reset_note 告知"
        r2 = k.run("print(len(big))", "s1")
        # big 已被 r1 的 post-run 守卫清掉 → NameError (告知已在 r1 的 reset_note)
        assert not r2.ok and "NameError" in r2.error_name


class TestKernelTimeout:
    def test_timeout_marks_and_poisons_session(self):
        m = _kernel()
        k = m.get_kernel()
        k.run("before = 1", "s1")
        r = k.run("import time\ntime.sleep(30)", "s1", timeout=0.5)
        assert r.timed_out, "join(timeout) 到点必须判 timed_out"
        assert not r.ok
        # 毒丸防护: 超时后丢弃命名空间 — 后续调用是全新的 (before 不可见)
        r2 = k.run("print(before)", "s1")
        assert not r2.ok and "NameError" in r2.error_name, "超时后旧变量不得残留"

    def test_env_off_gate(self, monkeypatch):
        """env 门控在 handler 层消费 (kernel off → 不走内核, 走旧一次性 exec):
        内核层只验证门控判定本身; handler 级回滚语义见 test_handler_env_off_stateless。"""
        monkeypatch.setenv("XIAOLEI_PYTHON_KERNEL", "0")
        m = _kernel()
        assert not m.kernel_enabled()
        monkeypatch.delenv("XIAOLEI_PYTHON_KERNEL")
        assert m.kernel_enabled(), "缺省必须 on"


class TestExecutorTimeoutAlignment:
    def test_execute_python_outer_roop_not_45s(self):
        """TOOL_TIMEOUTS['execute_python'] 必须 ≥ handler 默认预算 (120), 旧 45s 外层绳
        先于 handler 自己的超时墙到点 = bench 里观察到的「45s 上限」死因。"""
        from core.multi_agent_v2.agents.tool_executor import TOOL_TIMEOUTS
        from core.multi_agent_v2.tools.timeout_policy import command_timeout_default
        assert TOOL_TIMEOUTS["execute_python"] >= command_timeout_default()
        assert TOOL_TIMEOUTS["execute_shell"] >= command_timeout_default()


class TestHandlerWiring:
    def test_local_mode_with_session_uses_kernel(self, monkeypatch):
        """handler 级: local + _session_id + kernel on → 变量跨调用存活。"""
        import asyncio
        from core.multi_agent_v2.tools import tool_registry as tr

        async def _call(code, sid):
            return await tr._handle_execute_python({
                "code": code, "mode": "local", "confirmed": True,
                "timeout": 30, "_session_id": sid,
            })

        r1 = asyncio.run(_call("acc = 10", "kt1"))
        assert "✅" in r1["result"]["content"][0]["text"]
        r2 = asyncio.run(_call("print(acc * 2)", "kt1"))
        txt = r2["result"]["content"][0]["text"]
        assert "20" in txt and "✅" in txt, f"第二次调用应看到 acc (持久内核), 实际: {txt[:200]}"
        # 内核回執标记 (模型需要知道变量会存活)
        assert "内核" in txt or "reset" in txt

    def test_handler_env_off_stateless(self, monkeypatch):
        """handler 级: kernel off → 旧一次性 exec (变量不跨调用, 语义不变)。"""
        monkeypatch.setenv("XIAOLEI_PYTHON_KERNEL", "0")
        import asyncio
        from core.multi_agent_v2.tools import tool_registry as tr

        async def _call(code, sid):
            return await tr._handle_execute_python({
                "code": code, "mode": "local", "confirmed": True,
                "timeout": 30, "_session_id": sid,
            })

        asyncio.run(_call("z = 5", "kt2"))
        r2 = asyncio.run(_call("print(z)", "kt2"))
        txt = r2["result"]["content"][0]["text"]
        assert "NameError" in txt, f"env off 必须回旧行为 (无跨调用变量): {txt[:200]}"

    def test_local_no_session_id_timeout_returns_124(self):
        """2026-12-20: 无 _session_id 也走内核（一次性无状态 ns + join(timeout) 硬顶）。

        根因: 旧路径「内核开但无会话」退回进程内 exec —— 无超时，真死循环拦不住。
        现在无会话也走内核 → 到点 exit=124 + timed_out 回执（对齐 shell 预算语义）。
        一次性语义不破：无会话的命名空间本来就不跨调用。"""
        import asyncio
        from core.multi_agent_v2.tools import tool_registry as tr

        r = asyncio.run(tr._handle_execute_python({
            "code": "import time\ntime.sleep(30)", "mode": "local",
            "confirmed": True, "timeout": 1,
        }))
        md = r.get("metadata", {})
        assert md.get("timed_out") is True and md.get("exit") == 124, \
            f"无会话也必须拿到 124 超时回执（旧进程内 exec 无超时）: {md}"
        assert md.get("kernel") is True, f"内核开时，无会话也必须走内核路由: {md}"

    def test_local_timeout_returns_124_not_failure(self, monkeypatch):
        """本地内核超时: exit=124 + timed_out=True (对齐 shell 超时语义, 不是失败)。"""
        import asyncio
        from core.multi_agent_v2.tools import tool_registry as tr

        r = asyncio.run(tr._handle_execute_python({
            "code": "import time\ntime.sleep(30)", "mode": "local",
            "confirmed": True, "timeout": 1, "_session_id": "kt3",
        }))
        md = r.get("metadata", {})
        assert md.get("timed_out") is True and md.get("exit") == 124, f"超时回执必须是 124 语义: {md}"
        assert "不是" in r["result"]["content"][0]["text"], "文案必须说清「预算到点 ≠ 代码失败」"


if __name__ == "__main__":
    _pt = pytest
    _pt.main([__file__, "-v"])
