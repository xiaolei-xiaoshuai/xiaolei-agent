"""回归守卫: 事实回执层 — 把"跑过没有 / 跑成什么样"变成结构化事实 (2026-11-09)

## 现场根因

完成门判定时读的都是**文本**: 正则从工具输出里抠「退出码 N」, 或者只看
「命令串里有没有出现这个文件名」。于是出现两个已知事故:

1. 沙盒失败文案是 `[沙盒] ❌ 执行失败: ...` —— **根本没有退出码**, 门只能靠
   关键词猜 (grep 无匹配的退出码 1 和真错长得一样);
2. `react_core._check_deliverable_verified` 只判 `basename in cmd`,
   `python pipeline.py` 崩了也算"验证过" (现场: 仍打印"已生成并验证")。

## 本守卫锁住

- `build_receipt` 优先级: handler 结构化 `metadata.exit` > 文本兜底 > 未知 (None);
  **未知不许当成失败** (只读探查/grep 无匹配不能误判成红);
- `attach_receipt` 的挂载位置: 必须同时写 `result["_fact"]` 与
  `result["result"]["_fact"]` —— 后者是 `ctx.tool_results` 里那一份, 门读的是它;
- `XIAOLEI_FACT_RECEIPT=0` 能整体回滚 (零回归开关);
- `did_pass`: 退出码非 0 = 红 (即使工具层 success=True); 退出码 0 但工具层
  success=False 也算红 (安全侧收紧);
- handler 真的带上结构化退出码: 沙盒成功/失败、本地 shell 真实 returncode、
  进程内 exec 的成功/异常;
- 归一化链路 `execute_tool_call` 是唯一挂载点, 超时/失败分支也要有回执;
- `bound_result` 截断输出时不许把 `metadata` 丢掉 (middleware 在挂回执之前
  就会跑一遍截断)。
"""
import asyncio
from types import SimpleNamespace

import pytest

from core.multi_agent_v2.tools import fact_receipt as fr
from core.multi_agent_v2.tools.tool_result import bound_result
from core.tools.sandbox_executor import ExecutionStatus, SandboxResult


# ── 1. 回执抽取: 结构化优先 / 文本兜底 / 未知不瞎猜 ─────────────────────────

def test_metadata_exit_beats_text():
    raw = {
        "result": {"content": [{"text": "输出里写着 退出码 9 (旧文案), 但结构化是 0"}]},
        "metadata": {"exit": 0, "mode": "sandbox"},
    }
    r = fr.build_receipt("execute_shell", {"command": "python3 a.py"}, raw, True)
    assert r["exit"] == 0, "结构化 metadata.exit 必须压过文本里的旧数字"
    assert r["mode"] == "sandbox"
    assert r["kind"] == "exec"


def test_text_fallback_when_handler_has_no_metadata():
    """老 handler 一个字都不用改 —— 文本兜底照样能拿到退出码 (零回归路径)。"""
    raw = {"result": {"content": [{"text": "[本地] 返回码 2\nboom"}]}}
    r = fr.build_receipt("execute_shell", {"command": "python3 a.py"}, raw, True)
    assert r["exit"] == 2


def test_unknown_exit_is_none_not_failure():
    """两处都没有退出码 → None (不知道), 不能当 0 也不能当失败。"""
    raw = {"result": {"content": [{"text": "[沙盒] ❌ 执行失败: 未知错误"}]}}
    r = fr.build_receipt("execute_shell", {"command": "grep -q x f"}, raw, True)
    assert r["exit"] is None


def test_non_exec_tool_has_no_receipt():
    raw = {"result": {"content": [{"text": "文件内容……"}]}}
    assert fr.build_receipt("read_file", {"path": "/tmp/a"}, raw, True) is None


def test_env_switch_rolls_back(monkeypatch):
    monkeypatch.setenv("XIAOLEI_FACT_RECEIPT", "0")
    raw = {"result": {"content": [{"text": "退出码 0"}]}, "metadata": {"exit": 0}}
    assert fr.build_receipt("execute_shell", {"command": "x"}, raw, True) is None


# ── 2. 挂载位置: ctx.tool_results 里那一份必须也有 ──────────────────────────

def test_attach_mounts_both_locations():
    result = {
        "success": True,
        "result": {"content": [{"text": "[本地] 返回码 0\nok"}]},
        "tool_call": {"name": "execute_shell", "arguments": {"command": "python3 a.py"}},
    }
    receipt = fr.attach_receipt(
        result, "execute_shell", {"command": "python3 a.py"},
        SimpleNamespace(_session_id="sid1", agent_id="n1"),
    )
    assert receipt is not None
    assert result["_fact"] is receipt
    assert result["result"]["_fact"] is receipt, (
        "react_core 只存 result['result'], 门读的必须是这一份"
    )
    assert receipt["session_id"] == "sid1" and receipt["agent_id"] == "n1"
    assert receipt["target"] == "python3 a.py"


def test_receipt_of_reads_ctx_tool_results_shape():
    """模拟 react_core 存进 ctx.tool_results 的记录形状。"""
    entry = {
        "tool_call": {"name": "execute_shell", "arguments": {"command": "pytest -q"}},
        "success": True,
        "result": {"content": [{"text": "3 passed"}], "_fact": {"kind": "exec", "exit": 0}},
    }
    assert fr.receipt_of(entry)["exit"] == 0
    assert fr.exit_code_of(entry) == 0


def test_receipt_of_falls_back_to_text_for_old_snapshot():
    """旧快照 (没有 _fact) 也要能取到退出码, 不能让 -c 续接突然失灵。"""
    entry = {
        "tool_call": {"name": "execute_shell", "arguments": {"command": "pytest -q"}},
        "success": True,
        "result": {"content": [{"text": "[本地] 返回码 4\nx"}]},
    }
    assert fr.receipt_of(entry) is None
    assert fr.exit_code_of(entry) == 4


# ── 3. did_pass 语义 ───────────────────────────────────────────────────────

def _entry(exit_code=None, success=True):
    fact = {"kind": "exec", "exit": exit_code} if exit_code is not None else None
    res = {"content": [{"text": ""}]}
    if fact:
        res["_fact"] = fact
    return {"success": success, "result": res}


def test_did_pass_requires_zero_exit():
    assert fr.did_pass(_entry(0)) is True
    assert fr.did_pass(_entry(5)) is False, "退出码非 0 必须判红, 哪怕工具层 success=True"


def test_did_pass_false_when_tool_failed_even_if_exit_zero():
    assert fr.did_pass(_entry(0, success=False)) is False, "安全侧收紧: 工具层失败优先"


def test_did_pass_unknown_when_no_evidence():
    assert fr.did_pass(_entry(None)) is None, "无退出码 = 无法判定, 不是失败"


# ── 4. handler 真的带上结构化退出码 ────────────────────────────────────────

@pytest.fixture
def patch_sandbox(monkeypatch):
    import core.tools.sandbox_executor as sbx

    def _install(shell_result=None, python_result=None):
        class _FakeExecutor:
            def __init__(self, *a, **k):
                pass

            async def execute_shell(self, command, limits=None, session_id="", background=False):
                return shell_result

            async def execute_python(self, code, limits=None, skip_module_check=False,
                                     session_id="", session_bot=""):
                return python_result

        monkeypatch.setattr(sbx, "SandboxExecutor", _FakeExecutor)

    return _install


def test_shell_sandbox_success_carries_exit(patch_sandbox):
    from core.multi_agent_v2.tools.tool_registry import _handle_execute_shell
    patch_sandbox(shell_result=SandboxResult(
        status=ExecutionStatus.COMPLETED, stdout="ok", stderr="", exit_code=0))
    out = asyncio.run(_handle_execute_shell({"command": "echo ok"}))
    assert out["metadata"]["exit"] == 0
    assert out["metadata"]["mode"] == "sandbox"


def test_shell_sandbox_failure_carries_real_exit(patch_sandbox):
    """关键: 失败分支以前一点退出码都不给, 门只能靠文案猜。"""
    from core.multi_agent_v2.tools.tool_registry import _handle_execute_shell
    patch_sandbox(shell_result=SandboxResult(
        status=ExecutionStatus.FAILED, stdout="", stderr="boom", exit_code=2))
    out = asyncio.run(_handle_execute_shell({"command": "false"}))
    assert out["metadata"]["exit"] == 2


def test_shell_local_reports_real_returncode(monkeypatch):
    """本地 shell: 命令跑起来但返回非 0 —— 以前只有文本, 现在是结构化事实。

    2026-11-15 迁移: 本地执行从 `proc.communicate()` 改成**流式收集**
    （_run_local_shell: 超时也能保住已产出输出），假进程要按新接口提供
    `stdout/stderr` 可读流 + `wait()`；断言语义不变。
    """
    from core.multi_agent_v2.tools.tool_registry import _handle_execute_shell

    class _Stream:
        def __init__(self, data):
            self._data = data

        async def read(self, n=-1):
            data, self._data = self._data, b""
            return data

    class _Proc:
        returncode = 7

        def __init__(self):
            self.stdout = _Stream(b"partial")
            self.stderr = _Stream(b"err")

        async def wait(self):
            return 7

    async def _fake_create(*a, **k):
        return _Proc()

    monkeypatch.setattr(asyncio, "create_subprocess_shell", _fake_create)
    out = asyncio.run(_handle_execute_shell({"command": "exit 7", "mode": "local"}))
    assert out["metadata"]["exit"] == 7
    assert out["metadata"]["mode"] == "local"


def test_python_local_success_and_exception_carry_exit(monkeypatch):
    from core.multi_agent_v2.tools.tool_registry import _handle_execute_python

    ok_out = asyncio.run(_handle_execute_python(
        {"code": "print(1)", "mode": "local", "confirmed": True}))
    assert ok_out["metadata"]["exit"] == 0

    bad_out = asyncio.run(_handle_execute_python(
        {"code": "raise ValueError('x')", "mode": "local", "confirmed": True}))
    assert bad_out["metadata"]["exit"] == 1, "抛异常 = 这次运行失败"


def test_python_sandbox_carries_exit(patch_sandbox):
    from core.multi_agent_v2.tools.tool_registry import _handle_execute_python
    patch_sandbox(python_result=SandboxResult(
        status=ExecutionStatus.FAILED, stdout="", stderr="AssertionError", exit_code=1))
    out = asyncio.run(_handle_execute_python({"code": "assert False"}))
    assert out["metadata"]["exit"] == 1
    assert out["metadata"]["mode"] == "sandbox"


# ── 5. 唯一挂载点: execute_tool_call (含超时/失败分支) ─────────────────────

def _ctx():
    return SimpleNamespace(
        _session_id="sid-fact", session_id="sid-fact", user_id="u",
        tool_results=[], consecutive_failures={}, _readonly_shell=False,
    )


def _tc(command):
    import json
    return {"type": "function",
            "function": {"name": "execute_shell",
                         "arguments": json.dumps({"command": command, "timeout": 60})}}


def test_execute_tool_call_attaches_receipt_on_success():
    from core.multi_agent_v2.agents.tool_executor import execute_tool_call

    class _Chain:
        async def on_wrap_tool_call(self, ctx, tool_args):
            return {
                "success": True,
                "result": {"ok": True, "data": "boom",
                           "metadata": {"exit": 3, "mode": "local"}},
                "tool_call": tool_args,
            }

    out = asyncio.run(execute_tool_call(_tc("python3 a.py"), chain=_Chain(), ctx=_ctx()))
    assert out["result"]["_fact"]["exit"] == 3
    assert fr.did_pass(out["result"]) is False
    assert out["_fact"]["exit"] == 3


def test_execute_tool_call_attaches_receipt_on_timeout_shape():
    """超时结果没有 tool_call 字段 —— 回执仍要挂上 (参数从 tc 解析)。"""
    from core.multi_agent_v2.agents.tool_executor import execute_tool_call

    class _Chain:
        async def on_wrap_tool_call(self, ctx, tool_args):
            return {"success": False, "result": {"error": "工具 execute_shell 执行超时(60s)"}}

    out = asyncio.run(execute_tool_call(_tc("sleep 999"), chain=_Chain(), ctx=_ctx()))
    assert out["result"]["_fact"]["exit"] is None
    assert fr.did_pass(out["result"]) is False
    assert out["result"]["_fact"]["target"] == "sleep 999"


def test_attach_is_skipped_for_non_fact_tools():
    from core.multi_agent_v2.agents.tool_executor import execute_tool_call

    class _Chain:
        async def on_wrap_tool_call(self, ctx, tool_args):
            return {"success": True,
                    "result": {"ok": True, "data": "content"},
                    "tool_call": tool_args}

    tc = {"type": "function",
          "function": {"name": "read_file", "arguments": '{\"path\": \"/tmp/x\", \"timeout\": 15}'}}
    out = asyncio.run(execute_tool_call(tc, chain=_Chain(), ctx=_ctx()))
    assert "_fact" not in out["result"]


# ── 6. 截断不许吃掉 metadata ───────────────────────────────────────────────

def test_bound_result_keeps_metadata():
    raw = {
        "result": {"content": [{"text": "x" * 9000}]},
        "metadata": {"exit": 0, "mode": "sandbox"},
    }
    bounded = bound_result("execute_shell", raw)
    assert bounded["metadata"]["exit"] == 0, (
        "middleware 先截断再挂回执 —— metadata 被吃掉会让回执退化成文本兜底"
    )
    r = fr.build_receipt("execute_shell", {"command": "x"}, bounded, True)
    assert r["exit"] == 0
