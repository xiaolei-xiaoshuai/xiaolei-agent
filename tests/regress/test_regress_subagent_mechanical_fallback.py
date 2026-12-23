# tests/regress/test_regress_subagent_mechanical_fallback.py
"""回归: 子代理 LLM 超时时机械汇总兜底 + KeyError 根治 (2026-10-27 69229af4 现场)。

根因 1 (KeyError: slice(None, 500, None)):
    run_react 入参 task_description 在调用方类型未钉死时可能是 int/dict/None,
    下方 task_description[:500] / [:200] 切片炸, 栈被截断无 traceback 无法定位
    (旧现场 51e023dc33f1, 2026-09-10 报至今没修)。
    修复: run_react 入口 _task_safe = str(task_description or ""), 本函数内所有
    task_description[:N] 切片走 _task_safe, 永不炸; ctx.task_description (RunContext
    构造时已存原文) 不受影响。

根因 2 (子代理 LLM 超时 → 主代理从头重做):
    69229af4 现场: 7 个子代理 6 个 error (LLM 超时/硬超时 900s), 主代理拿到的
    partial 只有"已读文件列表", 没有任何分析结论 → 主代理自己从头读 7 个文件,
    整场 1492s。
    修复: spawn_subagent 硬超时/异常路径在 output 为空时, 基于 files_touched
    机械抓取各文件前 15 行摘要, 填进 output, 主代理据此下结论, 不必重做。
    session.metadata["mechanical_fallback"] = True 标记进 partial,
    主代理知道这是 harness 机械抓取而非子代理 LLM 结论。

守卫目标 (hermetic: 无 LLM / 无网络 / 不触真实家目录):
  1) run_react 传 int task_description → 不抛 KeyError, 正常完成
  2) run_react 传 dict task_description → 不抛 KeyError, 正常完成
  3) 硬超时 + files_touched 非空 + output 空 → 机械兜底 output 非空, 含"机械汇总"标记
  4) 硬超时 + files_touched 全空 → output 仍为空 (无素材, 退原行为), 无 mechanical_fallback 标记
  5) 异常路径同硬超时 (KeyError 现场正是异常路径炸的)
  6) partial 带 mechanical_fallback 标记 (有兜底时) / 不带 (无素材时)
"""
import asyncio
import json
import os
from unittest.mock import MagicMock

import pytest

import core.multi_agent_v2.agents.react_core as react_mod
import core.multi_agent_v2.agents.subagent.spawn as spawn_mod
from core.multi_agent_v2.agents.subagent.types import AgentProfile


# ── helpers ───────────────────────────────────────────────────────

class _FakeSession:
    def __init__(self, sid):
        self.session_id = sid
        self.state = "pending"
        self.phase = "exploring"
        self.result = ""
        self.error = ""
        self.start_time = 0.0
        self.end_time = 0.0
        self.metadata = {}


class _FakeSessionManager:
    artifacts_dir = ""

    def __init__(self):
        self._n = 0

    def create(self, **kwargs):
        self._n += 1
        return _FakeSession(f"fake_{self._n}")

    def get(self, sid):
        return None

    def _save_session(self, session):
        pass


@pytest.fixture()
def hermetic(monkeypatch, tmp_path):
    # 隔离会话管理器 (不触 ~/.xiaolei)
    monkeypatch.setattr(spawn_mod, "get_session_manager", lambda: _FakeSessionManager())
    # 拦 safe_record_message (子代理路径落库, 不写生产目录)
    from core.memory import session_db_standard as _sds
    monkeypatch.setattr(_sds, "safe_record_message", lambda *a, **k: False)
    return monkeypatch


def _run(coro):
    return asyncio.run(coro)


# ── Fix 1: KeyError 根治 ─────────────────────────────────────────

def test_react_task_description_int_does_not_keyerror(hermetic, monkeypatch):
    """task_description 传 int → 真 run_react 入口不 KeyError (旧现场 slice(None, 500, None))。

    mock 掉 LLM 主循环 (chain.on_start 里让 LLM 立即返回无工具调用 → 走收尾),
    只钉死"入口切片点 + 主循环收口切片点"这两个 KeyError 爆炸点。
    修复前: task_description[:500] / task_description[:200] 在 int 上炸 KeyError。
    修复后: _task_safe = str(task_description or "") 统一转 str, 全函数切片走它。
    """
    import core.multi_agent_v2.agents.react_core as rc

    async def _fake_on_start(ctx):
        # 立即标完成, 不走主循环 (跳过 LLM 真调用)
        ctx.final_answer = "done"
        ctx.interrupted = True
        ctx.exit_reason = "completed_with_answer"

    async def _fake_on_llm_invoke(ctx, **kw):
        return []  # 无工具调用 → 主循环退化成"直接收尾"

    monkeypatch.setattr(rc, "build_default_chain", lambda: _FakeChain(_fake_on_start, _fake_on_llm_invoke))

    import asyncio
    out = rc.run_react_guarded(
        task_description=42,  # int — 修复前炸 KeyError
        max_rounds=1,
        is_subagent=True,
        session_id="",
    )
    result = asyncio.run(out)
    assert isinstance(result, dict)


def test_react_task_description_dict_does_not_keyerror(hermetic, monkeypatch):
    """task_description 传 dict → 真 run_react 入口不 KeyError。"""
    import core.multi_agent_v2.agents.react_core as rc

    async def _fake_on_start(ctx):
        ctx.final_answer = "done"
        ctx.interrupted = True
        ctx.exit_reason = "completed_with_answer"

    async def _fake_on_llm_invoke(ctx, **kw):
        return []

    monkeypatch.setattr(rc, "build_default_chain", lambda: _FakeChain(_fake_on_start, _fake_on_llm_invoke))

    import asyncio
    out = rc.run_react_guarded(
        task_description={"a": 1},
        max_rounds=1,
        is_subagent=True,
        session_id="",
    )
    result = asyncio.run(out)
    assert isinstance(result, dict)


class _FakeChain:
    """最小中间件链替身 — on_start 直接设 final_answer, 跳过真 LLM 调用。"""
    def __init__(self, on_start, on_llm_invoke):
        self._on_start = on_start
        self._on_llm_invoke = on_llm_invoke

    async def on_start(self, ctx):
        return await self._on_start(ctx)

    async def on_llm_invoke(self, ctx, **kw):
        return await self._on_llm_invoke(ctx, **kw)

    async def on_tool_end(self, ctx):
        return None

    async def on_finish(self, ctx):
        pass

    def bind_agent(self, agent):
        pass


# ── Fix 2: 机械汇总兜底 ──────────────────────────────────────────

def test_hard_timeout_mechanical_fallback(tmp_path, hermetic):
    """硬超时 + files_touched 非空 + output 空 → 机械兜底 output 非空。"""
    _f = tmp_path / "core_engine.py"
    _f.write_text("# core engine\nimport os\nimport sys\n\n\ndef run():\n    return 42\n", encoding="utf-8")
    _files = [str(_f)]

    async def fake_run_react_hard_timeout(**kw):
        import asyncio as _a
        raise _a.TimeoutError()

    hermetic.setattr(react_mod, "run_react_guarded", fake_run_react_hard_timeout)

    class _MgrWithFiles(_FakeSessionManager):
        def create(self, **kw):
            s = super().create(**kw)
            s.metadata["files_touched"] = _files
            return s

    hermetic.setattr(spawn_mod, "get_session_manager", lambda: _MgrWithFiles())

    out = _run(spawn_mod.spawn_subagent(
        "分析 /tmp/core_engine.py",
        profile=AgentProfile.GENERAL, timeout=1))

    assert out["success"] is False
    assert out["state"] == "error"
    # 机械兜底: output 非空 (基于已读文件)
    assert out["output"], f"硬超时 + files_touched 非空时 output 应有机械汇总, 实际: {out['output']!r}"
    assert "机械汇总" in out["output"], f"output 应带机械汇总标记: {out['output'][:200]}"
    # partial 带标记
    partial = out.get("partial") or {}
    assert partial.get("mechanical_fallback") is True, f"partial 缺 mechanical_fallback: {partial}"


def test_hard_timeout_no_files_no_fallback(hermetic):
    """硬超时 + files_touched 全空 → 退原行为 (output 空, 无 mechanical_fallback 标记)。"""

    async def fake_run_react_hard_timeout(**kw):
        import asyncio as _a
        raise _a.TimeoutError()

    hermetic.setattr(react_mod, "run_react_guarded", fake_run_react_hard_timeout)

    out = _run(spawn_mod.spawn_subagent(
        "分析任务",
        profile=AgentProfile.GENERAL, timeout=1))

    assert out["success"] is False
    assert out["state"] == "error"
    # 无 files_touched → 无素材 → 退原行为
    assert out["output"] in ("", None), f"无素材时 output 应空: {out['output']!r}"
    partial = out.get("partial") or {}
    assert not partial.get("mechanical_fallback"), f"无素材时不应带 mechanical_fallback: {partial}"


def test_exception_mechanical_fallback(tmp_path, hermetic):
    """异常路径 (KeyError 现场正是异常路径) + files_touched 非空 → 机械兜底。"""
    _f = tmp_path / "cli_main.py"
    _f.write_text("import sys\nprint('hello')\n", encoding="utf-8")
    _files = [str(_f)]

    async def fake_run_react_keyerror(**kw):
        raise KeyError("slice(None, 500, None)")

    hermetic.setattr(react_mod, "run_react_guarded", fake_run_react_keyerror)

    _mgr = _FakeSessionManager()

    class _MgrWithFiles(_FakeSessionManager):
        def create(self, **kw):
            s = super().create(**kw)
            s.metadata["files_touched"] = _files
            return s

    hermetic.setattr(spawn_mod, "get_session_manager", lambda: _MgrWithFiles())

    out = _run(spawn_mod.spawn_subagent(
        "分析 /tmp/cli_main.py",
        profile=AgentProfile.GENERAL, timeout=5))

    assert out["success"] is False
    assert out["state"] == "error"
    # KeyError 不再让 partial 无 traceback 无法定位
    assert out["error"], f"error 非空: {out!r}"
    # 机械兜底
    assert out["output"], f"异常 + files_touched 非空时 output 应有机械汇总: {out['output']!r}"
    partial = out.get("partial") or {}
    assert partial.get("mechanical_fallback") is True


def test_mechanical_fallback_summary_empty_when_no_files(hermetic, tmp_path):
    """_mechanical_subagent_fallback_summary: files_touched 全空 → 返回空串。"""
    s = _FakeSession("x")
    s.metadata = {}
    out = spawn_mod._mechanical_subagent_fallback_summary(s, "任务", "超时")
    assert out == ""


def test_mechanical_fallback_summary_nonempty_when_files(hermetic, tmp_path):
    """_mechanical_subagent_fallback_summary: files_touched 有真文件 → 非空, 含文件名。"""
    _f = tmp_path / "engine.py"
    _f.write_text("import os\n\n\ndef run():\n    pass\n", encoding="utf-8")
    s = _FakeSession("x")
    s.metadata = {"files_touched": [str(_f)]}
    out = spawn_mod._mechanical_subagent_fallback_summary(s, "分析 engine", "LLM 超时")
    assert out, "有真文件时应非空"
    assert "engine.py" in out
    assert "机械汇总" in out


def test_mechanical_fallback_does_not_flip_success(hermetic, tmp_path):
    """机械兜底后 success 必须仍是 False — 子代理真失败了, 不能让 output 非空骗过 success 判定。"""
    _f = tmp_path / "mod.py"
    _f.write_text("x = 1\n", encoding="utf-8")

    async def fake_run_react_hard_timeout(**kw):
        import asyncio as _a
        raise _a.TimeoutError()

    hermetic.setattr(react_mod, "run_react_guarded", fake_run_react_hard_timeout)

    class _MgrWithFiles(_FakeSessionManager):
        def create(self, **kw):
            s = super().create(**kw)
            s.metadata["files_touched"] = [str(_f)]
            return s

    hermetic.setattr(spawn_mod, "get_session_manager", lambda: _MgrWithFiles())

    out = _run(spawn_mod.spawn_subagent(
        "分析", profile=AgentProfile.GENERAL, timeout=1))

    assert out["success"] is False, f"机械兜底不能翻 success: {out}"
    assert out["state"] == "error"


def test_llm_suspended_mechanical_fallback(hermetic, tmp_path):
    """LLM 全后端不可用 (llm_unavailable_suspended) + files_touched 非空 → 机械兜底。

    69229af4 现场: 7 个子代理里 5 个因 LLM 429/超时/全后端挂起而 state=error,
    主代理拿到 partial 只有"已读文件列表", 没有任何分析结论 → 主代理自己从头读 7 个文件。
    机械兜底: LLM 挂起时若子代理已读过文件, output 填机械摘要, 主代理不必重做。
    """
    _f = tmp_path / "main_module.py"
    _f.write_text("# main module\ndef main():\n    pass\n", encoding="utf-8")
    _files = [str(_f)]

    # 模拟 llm_unavailable_suspended 路径 (run_react 正常返回, exit_reason 标记挂起)
    async def fake_run_react_suspended(**kw):
        return {
            "success": False,
            "answer": "",
            "iterations": 2,
            "exit_reason": "llm_unavailable_suspended",
            "llm_suspended_cause": "backends_exhausted",
            "first_call_budget": 120.0,
            "tool_results": [],
            "error": "LLM 服务暂不可用（所有后端均失败：限流/欠费/超时）",
        }

    hermetic.setattr(react_mod, "run_react_guarded", fake_run_react_suspended)

    class _MgrWithFiles(_FakeSessionManager):
        def create(self, **kw):
            s = super().create(**kw)
            s.metadata["files_touched"] = _files
            return s

    hermetic.setattr(spawn_mod, "get_session_manager", lambda: _MgrWithFiles())

    out = _run(spawn_mod.spawn_subagent(
        "分析 /tmp/main_module.py",
        profile=AgentProfile.GENERAL, timeout=5))

    assert out["success"] is False
    assert out["state"] in ("interrupted", "error")
    # 机械兜底: LLM 挂起 + 已读文件 → output 非空
    assert out["output"], f"LLM 挂起 + files_touched 非空时 output 应有机械汇总: {out['output']!r}"
    assert "机械汇总" in out["output"]
    partial = out.get("partial") or {}
    assert partial.get("mechanical_fallback") is True


def test_llm_suspended_no_files_no_fallback(hermetic):
    """LLM 挂起 + files_touched 全空 → 退原行为 (output 空)。"""
    async def fake_run_react_suspended(**kw):
        return {
            "success": False,
            "answer": "",
            "iterations": 0,
            "exit_reason": "llm_unavailable_suspended",
            "llm_suspended_cause": "first_call_timeout",
            "first_call_budget": 60.0,
            "tool_results": [],
            "error": "子代理首调 LLM 超时",
        }

    hermetic.setattr(react_mod, "run_react_guarded", fake_run_react_suspended)

    out = _run(spawn_mod.spawn_subagent(
        "分析任务", profile=AgentProfile.GENERAL, timeout=5))

    assert out["success"] is False
    # 无 files_touched → 无素材 → 退原行为
    assert out["output"] in ("", None), f"无素材时 output 应空: {out['output']!r}"
    partial = out.get("partial") or {}
    assert not partial.get("mechanical_fallback")


# ── 2026-10-28: 机械摘要从"前 15 行"升级为"结构骨架" ─────────────

def test_file_digest_code_file_yields_skeleton(tmp_path):
    """大代码文件 → 头部 + 顶层定义骨架 (带行号), 不是只给前 15 行。

    旧实现一律取前 15 行; 对代码文件那 15 行基本是 license/import/docstring,
    主代理拿不到任何结构信息 (2026-10-28 遗留项)。
    """
    p = tmp_path / "mod.py"
    body = ["import os", "import sys", "", "# 说明"]
    body += [f"x{i} = {i}" for i in range(60)]
    body += ["", "def alpha(a, b):", "    return a + b", "",
             "class Beta:", "    pass", "", "async def gamma():", "    pass"]
    p.write_text("\n".join(body), encoding="utf-8")

    text, n = spawn_mod._mechanical_file_digest(str(p))

    assert n == len(body)
    for name in ("def alpha", "class Beta", "async def gamma"):
        assert name in text, f"骨架缺 {name}: {text!r}"
    assert "结构骨架" in text
    assert "L" in text, "骨架应带行号, 便于主代理按行 read_file"


def test_file_digest_small_file_is_full_text(tmp_path):
    """小文件 (≤40 行) → 全文, 不做任何取舍。"""
    p = tmp_path / "small.txt"
    p.write_text("a\nb\nc", encoding="utf-8")
    text, n = spawn_mod._mechanical_file_digest(str(p))
    assert (text, n) == ("a\nb\nc", 3)


def test_file_digest_no_definitions_falls_back_to_head(tmp_path):
    """文档/数据文件 (无可识别定义) → 退回前 15 行。"""
    p = tmp_path / "data.txt"
    p.write_text("\n".join(f"line{i}" for i in range(100)), encoding="utf-8")
    text, n = spawn_mod._mechanical_file_digest(str(p))
    assert n == 100
    assert "line0" in text and "line14" in text
    assert "line15" not in text, "无定义时应只取前 15 行"
    assert "结构骨架" not in text


def test_summary_labels_skeleton(tmp_path):
    """汇总正文里应标出"头部 + 结构骨架", 让主代理知道看到的是什么。"""
    p = tmp_path / "mod.py"
    lines = [f"y{i} = {i}" for i in range(60)] + ["", "def zeta():", "    pass"]
    p.write_text("\n".join(lines), encoding="utf-8")

    session = MagicMock()
    session.metadata = {"files_touched": [str(p)]}
    out = spawn_mod._mechanical_subagent_fallback_summary(
        session, "分析这个模块", "subagent_timeout")

    assert "结构骨架" in out, out
    assert "def zeta" in out
    assert "机械汇总" in out  # 标注仍在: 不是模型结论
