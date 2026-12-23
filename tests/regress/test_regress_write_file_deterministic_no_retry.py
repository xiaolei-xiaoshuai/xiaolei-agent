"""守卫: 确定性失败的 write_file **不再自动重试 4 次**（2026-10-30 CLI 实跑根因）。

## 怎么发现的

`cli.py` 真实 PTY 跑骨架重放，日志写「已连续 4 次」「已连续 8 次」，而 agent 只写了 2 次。
根因是 `tool_executor.py` 里这条：

```python
# write_file 任何错误都自动重试，绕过 RecoveryManager 的 UNKNOWN 分类
if tool_name == "write_file" and attempt < max_attempts - 1:
    is_retryable = True
```

它把**校验类失败**（section 骨架没填 / 需要 force / 内容重复 / 缺参数）也当成可重试。
可是这些失败**同样的参数再跑一遍结果一模一样** —— 重试 3 次只是白等
`get_retry_delay()` 的 1s+2s+4s 指数退避，顺带把"连续 N 次"计数放大 4 倍。

## 修法（协议，不是字符串匹配）

`err(error, retryable=False)` → 结果里带 `"retryable": False`，
声明"同样参数重跑不会有别的结果"。`tool_executor` 见到该标记就**不重试**。
不带该键 = 保持既有语义（落盘/IO 类仍然重试，行为零回归）。

分层口径:
  - **不重试**: 参数不改就不会变结果的校验类失败（section 门 / 需 force / 内容重复 /
    含省略占位符 / 缺参数 / 写过同一内容 / 外部已改动 / 写后路径不存在）
  - **仍重试**: 真正的 IO 异常（磁盘抖动、临时锁）—— `except` 兜底分支不带该标记
"""

import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))


SKELETON = (
    "<html><body><h1>报告</h1>"
    "<!-- SECTION: 榜单 --><!-- SECTION: 分析 -->"
    "</body></html>"
)
FILLED = (
    "<html><body><h1>报告</h1>"
    "<!-- SECTION: 榜单 --><p>真实榜单数据，来自 ls -la 输出</p>"
    "<!-- SECTION: 分析 --><p>真实分析段落，不是占位符</p>"
    "</body></html>"
)


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def _clean_registry():
    """`_written_file_registry` 是模块级全局 —— 必须清，否则用例串场。"""
    from core.multi_agent_v2.tools import tool_registry as tr
    tr._written_file_registry.clear()
    yield
    tr._written_file_registry.clear()


# ══════════════════════════════════════════════════════════════
# 协议层
# ══════════════════════════════════════════════════════════════

class TestErrProtocol:
    def test_err_retryable_false_included(self):
        """`err(..., retryable=False)` 必须把标记写进结果。"""
        from core.multi_agent_v2.tools.tool_result import err

        r = err("boom", retryable=False)
        assert r["ok"] is False
        assert r["error"] == "boom"
        assert r.get("retryable") is False

    def test_err_default_has_no_retryable_key(self):
        """不带参数时**不能**凭空多出 retryable 键 —— 老调用方零回归。"""
        from core.multi_agent_v2.tools.tool_result import err

        r = err("boom")
        assert "retryable" not in r, (
            f"默认 err() 不该带 retryable（会改变重试语义）: {r!r}"
        )

    def test_err_retryable_true_also_supported(self):
        """显式 retryable=True 也要能表达（留给将来需要"务必重试"的出口）。"""
        from core.multi_agent_v2.tools.tool_result import err

        assert err("boom", retryable=True).get("retryable") is True


# ══════════════════════════════════════════════════════════════
# write_file 各确定性出口都带标记
# ══════════════════════════════════════════════════════════════

class TestWriteFileMarksDeterministic:
    def test_section_gate_rejection_is_not_retryable(self, tmp_path):
        """section 骨架被拒 → `retryable=False`（这是原始事故的那条路）。"""
        from core.multi_agent_v2.tools.tool_registry import _handle_write_file

        p = tmp_path / "report.html"
        r = _run(_handle_write_file({"path": str(p), "content": SKELETON}))
        assert r["ok"] is False
        assert r.get("retryable") is False, (
            f"section 门拒绝必须声明不可重试（同样参数重跑结果不变）: {r!r}"
        )

    def test_omission_placeholder_is_not_retryable(self, tmp_path):
        """内容含 `rest of methods ...` → 必须让模型**改内容**，重试原样无用。"""
        from core.multi_agent_v2.tools.tool_registry import _handle_write_file

        r = _run(_handle_write_file({
            "path": str(tmp_path / "a.py"),
            "content": "def f():\n    rest of methods ...\n",
        }))
        assert r["ok"] is False
        assert "省略占位符" in r["error"]
        assert r.get("retryable") is False

    def test_missing_content_is_not_retryable(self, tmp_path):
        from core.multi_agent_v2.tools.tool_registry import _handle_write_file

        r = _run(_handle_write_file({"path": str(tmp_path / "a.txt")}))
        assert r["ok"] is False
        assert r.get("retryable") is False

    def test_directory_target_is_retryable_not_marked(self, tmp_path):
        """写到目录 → IsADirectoryError 属 **IO 类**，不带 retryable 标记（仍可重试）。

        这条是负向对照：证明我们只给"校验类"失败打标记，没有把 IO 异常一并冻结。
        """
        from core.multi_agent_v2.tools.tool_registry import _handle_write_file

        r = _run(_handle_write_file({"path": str(tmp_path), "content": "hello"}))
        assert r["ok"] is False
        assert "retryable" not in r, f"IO 类失败不该被标记不可重试: {r!r}"

    def test_io_exception_stays_retryable(self, tmp_path, monkeypatch):
        """IO 异常（磁盘抖动/临时锁）**不能**被标记成不可重试 —— 那才是真该重试的。"""
        from core.multi_agent_v2.tools import tool_registry as tr

        def _boom(*a, **k):
            raise OSError(28, "No space left on device")

        monkeypatch.setattr(tr.Path, "write_text", _boom, raising=False)
        r = _run(tr._handle_write_file(
            {"path": str(tmp_path / "io.txt"), "content": "hello"}
        ))
        assert r["ok"] is False
        assert "retryable" not in r, (
            f"IO 异常必须保持可重试（不带 retryable 键）: {r!r}"
        )


# ══════════════════════════════════════════════════════════════
# executor 真的按标记跳过重试
# ══════════════════════════════════════════════════════════════

class _StubChain:
    """最简 chain: 直接返回预设响应，并记录被调用次数。"""

    def __init__(self, response):
        self.response = response
        self.calls = 0

    async def on_wrap_tool_call(self, ctx, args):
        self.calls += 1
        return dict(self.response)


def _stub_recovery(monkeypatch):
    """把 RecoveryManager 换成零延迟桩，避免测试真的睡 1s+2s+4s。"""
    class _Cfg:
        max_retries = 3

    class _Mgr:
        retry_config = _Cfg()

        def get_retry_delay(self, attempt):
            return 0.0

        def create_recovery_plan(self, tool_name, exc, attempt):
            class _P:
                strategy = "unknown"
            return _P()

    import core.multi_agent_v2.tools.recovery as rec
    monkeypatch.setattr(rec, "get_recovery_manager", lambda: _Mgr(), raising=True)


def _tc(name, args="{}"):
    import json as _json
    try:
        d = _json.loads(args)
    except Exception:
        d = {}
    if isinstance(d, dict) and "timeout" not in d:
        d["timeout"] = 30
    return {"id": "t1", "function": {"name": name, "arguments": _json.dumps(d) if isinstance(d, dict) else args}}


def _ctx():
    """最小 RunContext 替身 —— `_execute_tool_call_impl` 的 `_do_execute()` 要求
    `if chain and ctx:`，ctx 为 None 时会直接返回 "no chain"（不算执行）。"""
    from types import SimpleNamespace
    return SimpleNamespace(session_id="t-sid", _session_id="t-sid")


class TestExecutorHonorsFlag:
    def test_explicit_not_retryable_runs_once(self, monkeypatch):
        """带 `retryable: False` → **只执行 1 次**（原始 bug 是 4 次）。"""
        _stub_recovery(monkeypatch)
        from core.multi_agent_v2.agents.tool_executor import _execute_tool_call_impl

        chain = _StubChain({
            "success": False,
            "error": "❌ 报告 section 未填充",
            "result": {"ok": False, "error": "❌ 报告 section 未填充", "retryable": False},
            "tool_call": {"name": "write_file"},
        })
        r = _run(_execute_tool_call_impl(_tc("write_file"), chain=chain, ctx=_ctx()))
        assert chain.calls == 1, f"确定性失败只该跑 1 次, 实际 {chain.calls} 次"
        assert r.get("quality") == "fail"

    def test_write_file_without_flag_still_retries(self, monkeypatch):
        """没有标记时保持老语义：write_file 的任何错误仍然自动重试（零回归）。"""
        _stub_recovery(monkeypatch)
        from core.multi_agent_v2.agents.tool_executor import _execute_tool_call_impl

        chain = _StubChain({
            "success": False,
            "error": "磁盘错误",
            "result": {"ok": False, "error": "磁盘错误"},
            "tool_call": {"name": "write_file"},
        })
        _run(_execute_tool_call_impl(_tc("write_file"), chain=chain, ctx=_ctx()))
        assert chain.calls > 1, (
            f"不带 retryable 标记的 write_file 失败仍应重试, 实际只跑了 {chain.calls} 次"
        )

    def test_non_retryable_tool_unaffected(self, monkeypatch):
        """其它工具（不在 RETRYABLE_TOOLS）仍按老逻辑不重试 —— 标记不改变它们的判定。"""
        _stub_recovery(monkeypatch)
        from core.multi_agent_v2.agents.tool_executor import _execute_tool_call_impl

        chain = _StubChain({
            "success": False,
            "error": "文件不存在",
            "result": {"ok": False, "error": "文件不存在"},
            "tool_call": {"name": "read_file"},
        })
        _run(_execute_tool_call_impl(_tc("read_file"), chain=chain, ctx=_ctx()))
        assert chain.calls == 1

    def test_retryable_true_is_read_as_retry_material(self, monkeypatch):
        """`retryable=True` 不能被误读成"跳过重试"（只认 False）。"""
        _stub_recovery(monkeypatch)
        from core.multi_agent_v2.agents.tool_executor import _execute_tool_call_impl

        chain = _StubChain({
            "success": False,
            "error": "临时错误",
            "result": {"ok": False, "error": "临时错误", "retryable": True},
            "tool_call": {"name": "write_file"},
        })
        _run(_execute_tool_call_impl(_tc("write_file"), chain=chain, ctx=_ctx()))
        assert chain.calls > 1, "retryable=True 应继续走 write_file 的重试兜底"


# ══════════════════════════════════════════════════════════════
# 端到端: 真实 handler + 真实 executor，确认只剩 1 次
# ══════════════════════════════════════════════════════════════

class TestEndToEndOneAttempt:
    def test_deterministic_failure_is_fast(self, tmp_path):
        """**真实 RecoveryManager**（不打桩）: 确定性失败不再等 1s+2s+4s 指数退避。

        修复前：write_file 任何错误都重试 → section 门失败要睡 ~7s 才返回。
        修复后：只跑 1 次，几乎瞬时。
        """
        import time as _t
        from core.multi_agent_v2.agents import tool_executor as te
        from core.multi_agent_v2.tools.tool_registry import _handle_write_file

        class _Chain:
            async def on_wrap_tool_call(self, ctx, args):
                raw = await _handle_write_file({"path": str(tmp_path / "fast.html"),
                                                "content": SKELETON})
                return {"success": False, "error": raw.get("error", ""),
                        "result": raw, "tool_call": args}

        t0 = _t.monotonic()
        _run(te._execute_tool_call_impl(_tc("write_file"), chain=_Chain(), ctx=_ctx()))
        elapsed = _t.monotonic() - t0
        assert elapsed < 2.0, (
            f"确定性失败不该走重试退避（实测 {elapsed:.1f}s，修复前约 7s）"
        )

    def test_skeleton_write_real_handler_counted_once(self, tmp_path, monkeypatch):
        """真实 `_handle_write_file` 产出的 section 失败, 经 executor 只跑一次。"""
        _stub_recovery(monkeypatch)
        from core.multi_agent_v2.agents import tool_executor as te
        from core.multi_agent_v2.tools.tool_registry import _handle_write_file

        calls = {"n": 0}

        class _Chain:
            async def on_wrap_tool_call(self, ctx, args):
                calls["n"] += 1
                raw = await _handle_write_file({"path": str(tmp_path / "r.html"),
                                                "content": SKELETON})
                return {"success": False, "error": raw.get("error", ""),
                        "result": raw, "tool_call": args}

        _run(te._execute_tool_call_impl(_tc("write_file"), chain=_Chain(), ctx=_ctx()))
        assert calls["n"] == 1, (
            f"骨架重放被 executor 自动重试了 {calls['n']} 次 —— 计次还会被放大"
        )
