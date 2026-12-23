"""2026-12-13 守卫: 让大模型从自然语言识别阶段，去掉 @N 特殊写法。

用户诉求：不要 @N 这种"特殊写法"，直接在任务文本里写"阶段1…阶段2…阶段3…"，
由 LLM 语义识别并拆成多阶段接力任务（串行、带依赖）。

守卫覆盖：
  1. _llm_split_stages: LLM 识别多阶段 → 返回按 stage 升序列表。
  2. 单阶段 / 解析失败 / router 不可用 / 开关关闭 → None（回退单任务）。
  3. handle_loop 接线：无 @N 且 LLM 识别多阶段 → start_loop + add_task(stage=N,
     depends_on=[N-1]) 建出多阶段；@N 显式时不触发 LLM（向后兼容）。
"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from cli.handlers import loop_handler
from core.multi_agent_v2.agents.loop_manager import LoopManager


class _FakeRouter:
    def __init__(self, reply):
        self._reply = reply
        self._avail = True

    def is_available(self):
        return self._avail

    def set_available(self, v):
        self._avail = v

    async def chat(self, messages, temperature=0.7, max_tokens=4096, **kw):
        return SimpleNamespace(content=self._reply)


def _router(monkeypatch, reply, available=True):
    r = _FakeRouter(reply)
    r.set_available(available)
    monkeypatch.setattr("core.engine.llm_backend.get_llm_router", lambda: r)
    return r


class TestLlmSplitStages:
    def test_multi_stage_recognized_sorted(self, monkeypatch):
        monkeypatch.setenv("XIAOLEI_LOOP_LLM_STAGES", "1")
        _router(monkeypatch, json.dumps([
            {"stage": 3, "task": "运行并写验证报告"},
            {"stage": 1, "task": "调研并写设计报告"},
            {"stage": 2, "task": "实现脚本"},
        ], ensure_ascii=False))
        out = asyncio.run(loop_handler._llm_split_stages(
            "阶段1调研；阶段2实现；阶段3验证"))
        assert out is not None
        assert [s["stage"] for s in out] == [1, 2, 3]
        assert out[0]["task"] == "调研并写设计报告"

    def test_single_stage_returns_none(self, monkeypatch):
        monkeypatch.setenv("XIAOLEI_LOOP_LLM_STAGES", "1")
        _router(monkeypatch, json.dumps([{"stage": 1, "task": "写一份报告"}], ensure_ascii=False))
        assert asyncio.run(loop_handler._llm_split_stages("写一份报告")) is None

    def test_bad_json_returns_none(self, monkeypatch):
        monkeypatch.setenv("XIAOLEI_LOOP_LLM_STAGES", "1")
        _router(monkeypatch, "抱歉我无法识别阶段")
        assert asyncio.run(loop_handler._llm_split_stages("阶段1做A；阶段2做B")) is None

    def test_router_unavailable_returns_none(self, monkeypatch):
        monkeypatch.setenv("XIAOLEI_LOOP_LLM_STAGES", "1")
        _router(monkeypatch, "[]", available=False)
        assert asyncio.run(loop_handler._llm_split_stages("阶段1做A；阶段2做B")) is None

    def test_switch_off_returns_none(self, monkeypatch):
        monkeypatch.setenv("XIAOLEI_LOOP_LLM_STAGES", "0")
        _router(monkeypatch, json.dumps([
            {"stage": 1, "task": "A"}, {"stage": 2, "task": "B"},
        ], ensure_ascii=False))
        assert asyncio.run(loop_handler._llm_split_stages("阶段1A；阶段2B")) is None


class _NoOpLoop:
    """捕获 start_loop 调用但不真正驱动内层 ReAct。"""

    def __init__(self):
        self.tasks = []
        self.conditions = []
        self.current_stage = 1
        self.completed_stages = []
        self.stage_results = {}
        self.loop_id = "test-loop"
        self.done = False
        self.exit_reason = None
        self.watch = False
        self.iteration = 0
        self.max_iterations = 10

    def start_loop(self, tasks, conditions, max_iterations=10):
        self.tasks = [
            {"desc": t, "done": False, "_original_desc": t,
             "stage": 1, "depends_on": [], "result": None}
            for t in tasks
        ]
        self.conditions = [{"desc": c, "satisfied": False} for c in conditions]
        self.current_stage = 1
        self.completed_stages = []
        self.stage_results = {}

    def add_task(self, task_desc, stage=None, depends_on=None):
        stage = stage if stage is not None else self.current_stage
        self.tasks.append({
            "desc": task_desc, "done": False, "_original_desc": task_desc,
            "stage": int(stage), "depends_on": list(depends_on or []), "result": None,
        })

    def get_status(self):
        return {"total_stages": max(1, max((t.get("stage", 1) for t in self.tasks), default=1))}

    def persist(self):
        pass


def _run_handle_loop(monkeypatch, action, llm_reply, stages_env="1"):
    monkeypatch.setenv("XIAOLEI_LOOP_LLM_STAGES", stages_env)
    _router(monkeypatch, llm_reply)
    fake_lm = _NoOpLoop()

    monkeypatch.setattr(loop_handler, "LoopManager", lambda *a, **k: fake_lm)
    monkeypatch.setattr(loop_handler, "_get_or_build_run_react_fn", lambda cli: (lambda d: {"success": True}))

    async def _no_run(cli, lm, fn):
        return None
    monkeypatch.setattr(loop_handler, "_run_loop_iterations", _no_run)

    cli = SimpleNamespace(user_id="u1", session_id="s1", loop_manager=None)
    parsed = SimpleNamespace(action=action, _is_loop_cmd=False)
    asyncio.run(loop_handler.handle_loop(parsed, cli))
    return fake_lm


class TestHandleLoopWiring:
    def test_llm_stages_build_multi_stage_tasks(self, monkeypatch):
        reply = json.dumps([
            {"stage": 1, "task": "调研写报告"},
            {"stage": 2, "task": "实现脚本"},
            {"stage": 3, "task": "运行写验证报告"},
        ], ensure_ascii=False)
        lm = _run_handle_loop(monkeypatch, "创建一个工具：阶段1调研；阶段2实现；阶段3验证", reply)
        assert len(lm.tasks) == 3
        assert [t["stage"] for t in lm.tasks] == [1, 2, 3]
        assert lm.tasks[1]["depends_on"] == [1]
        assert lm.tasks[2]["depends_on"] == [2]
        assert lm.get_status()["total_stages"] == 3

    def test_explicit_at_stage_skips_llm(self, monkeypatch):
        """@N 显式指定时不触发 LLM，向后兼容旧写法。"""
        # 如果触发了 LLM，reply 会拆成 3 阶段；显式 @1 应只建 1 个任务。
        reply = json.dumps([
            {"stage": 1, "task": "A"}, {"stage": 2, "task": "B"}, {"stage": 3, "task": "C"},
        ], ensure_ascii=False)
        lm = _run_handle_loop(monkeypatch, "「只做一件事 @1」", reply)
        assert len(lm.tasks) == 1

    def test_single_stage_falls_back_to_one_task(self, monkeypatch):
        reply = json.dumps([{"stage": 1, "task": "写报告"}], ensure_ascii=False)
        lm = _run_handle_loop(monkeypatch, "写一份报告", reply)
        assert len(lm.tasks) == 1
