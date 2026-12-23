"""回归守卫: 命令超时是「上限」，不是「预期耗时」，更不能当成任务失败
(2026-11-15, 用户现场「默认 120 秒，他写多少秒就按多少秒砍，砍了还判任务错误」)

根因一句话:
  旧实现把 timeout 当"预期耗时"：schema 写「默认30，最大60」+ 沙盒 `min(timeout,60)`
  + 本地模式 `communicate()` 到点抛异常 → **已读输出全丢**，只留一句
  「❌ 执行超时（进程已被杀死）」→ 模型据此判定"命令失败/任务失败"。
  真机例子：`npx skills find` 首次拉包慢，模型填 60 秒，到点被杀 → 会话结论
  "本地执行超时了"，而 npm 其实只差一点点。

修复位置:
  - core/multi_agent_v2/tools/timeout_policy.py（新）: 超时语义/上限单一来源
      · tool_timeout_cap()        env XIAOLEI_TOOL_TIMEOUT_MAX 默认 600，<=0 不封顶
      · clamp_command_timeout()   缺失/非法落默认预算（120），再按上限钳制
      · executor_guard_timeout()  自握超时的工具（execute_shell/python）外层 +15s 余量
  - core/multi_agent_v2/tools/tool_registry.py: 拆掉 `min(timeout,60)`；本地模式改
      流式收集（_run_local_shell），超时杀进程组但**保留已产出输出** + 退出码 124
      + metadata.timed_out；沙盒/本地超时文案统一为「预算到点，不是命令失败 + 下一步」
  - core/multi_agent_v2/agents/tool_executor.py: 外层兜底绳改用 executor_guard_timeout
      （旧实现内外同值 → 外层先到点，handler 攒的部分输出永远拿不到）

契约 (守卫断言):
  ① 缺省/非法 timeout 落 120；上限默认 600；env 可调；<=0 不封顶（回滚）
  ② execute_shell/execute_python 外层 guard = 预算 + 15s；其它工具不加
  ③ 工具 schema 不再写「最大60」，改成「上限，放心给大」
  ④ 沙盒 ResourceLimits 收到的是模型给的 timeout（不再被 60 硬钳）
  ⑤ 本地超时：已产出输出必须留在结果里（不是空串），退出码 124 + timed_out 标记
  ⑥ 超时文案必须说「预算到点，不是命令失败」并给出"加大 timeout 重发"的下一步
  ⑦ 超时不能拖住一轮太久（实测 = timeout + 收尾，不做无限等待）
  ⑧ 进程组真被杀（不留 sleep 孤儿）
"""
import asyncio
import os
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import pytest

from core.multi_agent_v2.tools import timeout_policy as tp


# ── ① 语义/上限 ────────────────────────────────────────────────────────────

class TestTimeoutPolicy:
    def test_defaults(self, monkeypatch):
        monkeypatch.delenv("XIAOLEI_TOOL_TIMEOUT_MAX", raising=False)
        assert tp.tool_timeout_cap() == 600
        assert tp.clamp_command_timeout(None) == 120
        assert tp.clamp_command_timeout(30) == 30

    def test_over_cap_is_clamped(self, monkeypatch):
        monkeypatch.setenv("XIAOLEI_TOOL_TIMEOUT_MAX", "600")
        assert tp.clamp_command_timeout(9999) == 600
        monkeypatch.setenv("XIAOLEI_TOOL_TIMEOUT_MAX", "2000")
        assert tp.clamp_command_timeout(9999) == 2000

    def test_zero_or_negative_cap_means_unbounded(self, monkeypatch):
        monkeypatch.setenv("XIAOLEI_TOOL_TIMEOUT_MAX", "0")
        assert tp.clamp_command_timeout(9999) == 9999
        monkeypatch.setenv("XIAOLEI_TOOL_TIMEOUT_MAX", "-5")
        assert tp.clamp_command_timeout(9999) == 9999

    @pytest.mark.parametrize("bad", ["abc", 0, -3, None])
    def test_bad_values_fall_back(self, monkeypatch, bad):
        monkeypatch.delenv("XIAOLEI_TOOL_TIMEOUT_MAX", raising=False)
        assert tp.clamp_command_timeout(bad) == 120

    def test_garbage_cap_falls_back_to_default(self, monkeypatch):
        monkeypatch.setenv("XIAOLEI_TOOL_TIMEOUT_MAX", "not-a-number")
        assert tp.tool_timeout_cap() == 600


# ── ② 外层兜底绳必须比工具自己的墙宽一档 ──────────────────────────────────

class TestExecutorGuard:
    @pytest.mark.parametrize("tool", ["execute_shell", "execute_python"])
    def test_self_bounded_tools_get_margin(self, tool):
        assert tp.executor_guard_timeout(tool, 600) == 600 + tp.EXECUTOR_GUARD_MARGIN
        assert tp.executor_guard_timeout(tool, 1) == 1 + tp.EXECUTOR_GUARD_MARGIN

    @pytest.mark.parametrize("tool", ["read_file", "write_file", "web_search", "task"])
    def test_other_tools_unchanged(self, tool):
        assert tp.executor_guard_timeout(tool, 45) == 45

    def test_tool_executor_uses_policy(self):
        """接线守卫: tool_executor 的两堵墙必须是解耦的（外层 guard 单独算）。"""
        src = (PROJECT_ROOT / "core/multi_agent_v2/agents/tool_executor.py").read_text(encoding="utf-8")
        assert "executor_guard_timeout" in src, "tool_executor 未接 timeout_policy.executor_guard_timeout"
        assert "timeout=_guard_timeout" in src, "外层 await 未使用 _guard_timeout（内外墙又同值了）"


# ── ③ schema 语义 ─────────────────────────────────────────────────────────

class TestSchemaWording:
    def test_schema_no_longer_caps_at_60(self):
        src = (PROJECT_ROOT / "core/multi_agent_v2/tools/tool_registry.py").read_text(encoding="utf-8")
        assert "最大60" not in src, "schema 仍写「最大60」，模型会只敢填 30~60"
        assert "上限，非预期耗时" in src
        assert "放心给大" in src

    def test_registry_no_hidden_60s_cap(self):
        src = (PROJECT_ROOT / "core/multi_agent_v2/tools/tool_registry.py").read_text(encoding="utf-8")
        assert "min(timeout, 60)" not in src, "沙盒仍把命令硬钳在 60s"


# ── ④ 沙盒收到的是模型给的 timeout ────────────────────────────────────────

class TestSandboxHonoursBudget:
    def test_execute_shell_passes_budget_to_limits(self, monkeypatch):
        from core.tools.sandbox_executor import SandboxResult, ExecutionStatus
        import core.tools.sandbox_executor as se

        captured = {}

        async def fake_shell(self, command, limits=None, session_id="", background=False):
            captured["timeout"] = limits.timeout if limits else None
            captured["background"] = background
            return SandboxResult(status=ExecutionStatus.COMPLETED, stdout="ok", exit_code=0)

        monkeypatch.setattr(se.SandboxExecutor, "execute_shell", fake_shell)

        from core.multi_agent_v2.tools.tool_registry import _handle_execute_shell
        res = asyncio.run(_handle_execute_shell({"command": "echo ok", "mode": "sandbox", "timeout": 180}))
        assert captured["timeout"] == 180, "沙盒超时被硬钳了（应等于模型给的 180）"
        assert res["metadata"]["exit"] == 0

    def test_execute_python_timeout_keeps_partial(self, monkeypatch):
        from core.tools.sandbox_executor import SandboxResult, ExecutionStatus
        import core.tools.sandbox_executor as se

        async def fake_py(self, code, limits=None, context=None, session_id="",
                          skip_module_check=False, session_bot=""):
            return SandboxResult(
                status=ExecutionStatus.TIMEOUT, stdout="partial-out", stderr="",
                exit_code=-1, error_message="执行超时（120秒）")

        monkeypatch.setattr(se.SandboxExecutor, "execute_python", fake_py)

        from core.multi_agent_v2.tools.tool_registry import _handle_execute_python
        res = asyncio.run(_handle_execute_python({"code": "print(1)", "mode": "sandbox", "timeout": 120}))
        text = res["result"]["content"][0]["text"]
        assert "partial-out" in text, "超时把已产出输出丢了"
        assert "预算到点" in text
        assert res["metadata"]["exit"] == 124
        assert res["metadata"]["timed_out"] is True


# ── ⑤⑥⑦⑧ 本地超时：留输出 + 说清楚 + 有界 + 真杀树 ──────────────────────

class TestLocalTimeoutKeepsWork:
    def _run(self, command, timeout, monkeypatch):
        # 2026-12-20 语义换防（用例未删）: 本地默认行为已变成「超时自动转后台」
        # (P0, XIAOLEI_SHELL_BG_ON_TIMEOUT 默认 on) —— 新默认行为由
        # tests/regress/test_regress_shell_timeout_auto_background.py 钉死;
        # 本类钉的是**旧杀行为**（回滚路径），显式关 bg 开关。
        monkeypatch.setenv("XIAOLEI_SHELL_BG_ON_TIMEOUT", "0")
        from core.multi_agent_v2.tools.tool_registry import _handle_execute_shell
        return asyncio.run(_handle_execute_shell(
            {"command": command, "mode": "local", "timeout": timeout}))

    def test_partial_output_survives_timeout(self, monkeypatch):
        token = f"first-line-{os.getpid()}"
        res = self._run(f"echo {token}; sleep 5; echo second-line", 1, monkeypatch)
        text = res["result"]["content"][0]["text"]
        assert token in text, "超时前已产出的 stdout 必须留在结果里"
        # header 里有原始命令，只看「已产出输出」那一段
        produced = text.split("以下是超时前抓到的全部输出")[-1]
        assert "second-line" not in produced, "超时后没跑到的输出不该出现在产出段"
        assert res["metadata"]["exit"] == 124
        assert res["metadata"]["timed_out"] is True

    def test_timeout_text_is_not_a_failure_verdict(self, monkeypatch):
        res = self._run(f"echo tok-{os.getpid()}; sleep 5", 1, monkeypatch)
        text = res["result"]["content"][0]["text"]
        assert "预算到点" in text
        assert "不是命令本身失败" in text
        assert "❌ 执行失败" not in text, "超时不能渲染成命令失败"
        assert "加大" in text and "timeout" in text, "必须给出「加大 timeout 重发」的下一步"
        assert "600" in text, "下一步要告诉模型当前上限"

    def test_timeout_is_bounded(self, monkeypatch):
        import time
        t0 = time.monotonic()
        res = self._run(f"echo tok-{os.getpid()}-b; sleep 30", 1, monkeypatch)
        elapsed = time.monotonic() - t0
        assert res["metadata"]["timed_out"] is True
        assert elapsed < 10, f"超时收尾拖太久: {elapsed:.1f}s"

    def test_process_tree_is_killed(self):
        """⑦ w/ ⑧: 外面是 `sh -c`，里面是 sleep —— 只 kill 父进程会留孤儿。"""
        from core.multi_agent_v2.tools.tool_registry import _kill_shell_tree

        async def _spawn():
            return await asyncio.create_subprocess_shell(
                "sleep 30", stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL, start_new_session=True)

        async def _scenario():
            proc = await _spawn()
            pid = proc.pid
            _kill_shell_tree(proc)
            for _ in range(40):
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    return True
                await asyncio.sleep(0.05)
            return False

        assert asyncio.run(_scenario()), "进程组未被杀掉（孤儿 sleep 还在）"


# ── ⑨ 流式收集的两条防御（2026-11-15 实测：假进程把内存吃到 34GB）─────────
class TestDrainStreamDefenses:
    """`_drain_stream` 不能因为对端返回非二进制块就死循环/无限累积。

    现场：迁移到流式收集后，`tests/v2/test_tool_execution.py` 的旧假进程
    （AsyncMock，`stdout` 不是字节流）让 `read()` 每次都返回**真值非 bytes**：
    旧写法 `if not chunk: return` 判不掉，`bytearray.extend(MagicMock)` 又静默
    迭代出空序列不报错 → 死循环，内存一路涨到 34GB 才被杀。
    """

    @pytest.mark.asyncio
    async def test_non_bytes_chunk_terminates(self):
        from core.multi_agent_v2.tools.tool_registry import _drain_stream

        class _EndlessNonBytes:
            def __init__(self):
                self.calls = 0

            async def read(self, n: int = -1):
                self.calls += 1
                if self.calls > 500:
                    raise AssertionError("_drain_stream 在非字节块上死循环")
                return object()   # 真值，但不是 bytes

        sink = bytearray()
        src = _EndlessNonBytes()
        await asyncio.wait_for(_drain_stream(src, sink), timeout=5)
        assert sink == b""
        assert src.calls == 1, "非字节块必须立刻收手（只读一次）"

    @pytest.mark.asyncio
    async def test_accumulation_capped_but_stream_still_drained(self):
        from core.multi_agent_v2.tools import tool_registry as tr

        chunk = b"x" * (1024 * 1024)
        total = 12   # 12MB > 8MB 上限

        class _BigStream:
            def __init__(self):
                self.i = 0

            async def read(self, n: int = -1):
                if self.i >= total:
                    return b""
                self.i += 1
                return chunk

        sink = bytearray()
        src = _BigStream()
        await asyncio.wait_for(tr._drain_stream(src, sink), timeout=10)
        assert len(sink) == tr._MAX_LOCAL_OUTPUT_BYTES, "保留量必须封顶"
        assert src.i == total, "超上限后仍要继续读，别把子进程的管道堵死"


# ── ⑩ 真沙盒超时也必须保住部分输出（2026-11-15 真机实测补的缺口）─────────
class TestRealSandboxTimeoutKeepsOutput:
    """`sandbox_executor` 旧实现用 `communicate()` 收齐 → 超时取消时已读字节全丢。

    真机验证：`echo 下载中 10%; echo 下载中 50%; sleep 30` + timeout=3，
    改前沙盒结果 stdout 为空（模型看不到进度），改后两行都在。
    """

    def _run(self, cmd: str, timeout: int):
        from core.multi_agent_v2.tools.tool_registry import _handle_execute_shell
        return asyncio.run(_handle_execute_shell(
            {"command": cmd, "mode": "sandbox", "timeout": timeout}))

    def test_sandbox_timeout_keeps_stdout(self):
        marker = f"sbx-no-{os.getpid()}"
        res = self._run(f"echo {marker}; sleep 5; echo never-reached", 1)
        text = res["result"]["content"][0]["text"]
        assert marker in text, "沙盒超时前产出的 stdout 必须留在结果里"
        produced = text.split("已产出输出")[-1]
        assert "never-reached" not in produced, "超时后没跑到的输出不该出现"
        assert res["metadata"]["exit"] == 124
        assert res["metadata"]["timed_out"] is True
        assert "预算到点" in text and "不是命令本身失败" in text

    def test_sandbox_timeout_keeps_stderr(self):
        marker = f"sbx-err-{os.getpid()}"
        res = self._run(f"echo {marker} 1>&2; sleep 5", 1)
        text = res["result"]["content"][0]["text"]
        assert marker in text, "沙盒超时前产出的 stderr 也必须留下"


# ── ⑪ 评估行不许把「超时」说成「命令执行成功」（真模型会话暴露）──────────
class TestToolEvaluatorTimeoutLabel:
    """`tool_evaluator` 旧逻辑只查 ❌/command not found → 超时结果被追加一句
    「[评估] ✅ 命令执行成功」，真模型会话里模型把两句一起抄进交付物。
    """

    def test_shell_timeout_not_labelled_success(self):
        from core.multi_agent_v2.agents.tool_evaluator import evaluate_tool_result
        text = ("[本地] ⏱️ 执行超时（3s 预算到点，进程树已终止）—— "
                "这是**你给的预算到点**，不是命令本身失败。")
        out = evaluate_tool_result("execute_shell", text, True, {"command": "x"})
        assert "命令执行成功" not in out, "超时不能追加「✅ 命令执行成功」"
        assert "预算到点" in out
        assert "加大 timeout" in out

    def test_python_timeout_not_labelled_success(self):
        from core.multi_agent_v2.agents.tool_evaluator import evaluate_tool_result
        text = "[沙盒] ⏱️ 执行超时（5s 预算到点，进程树已终止）—— 这是**你给的预算到点**"
        out = evaluate_tool_result("execute_python", text, True, {"code": "print(1)"})
        assert "代码执行成功" not in out, "超时不能追加「✅ 代码执行成功」"
        assert "预算到点" in out

    def test_normal_shell_still_labelled_success(self):
        from core.multi_agent_v2.agents.tool_evaluator import evaluate_tool_result
        out = evaluate_tool_result("execute_shell", "hello world", True, {})
        assert "命令执行成功" in out
