# tests/regress/test_regress_llm_round_ledger.py
"""回归守卫: LLM 轮起讫落 conversation_ledger (role="llm_round", 2026-11-09)。

动机 (cdd6e9ae 128.5min 会话): 主循环两个 LLM 轮之间出现长空档（排队/限流/
思考），但账本里完全没有 LLM 轮的痕迹 → 无法归因到底哪一轮慢、用的哪个模型、
花了多少 token。

修法: `react_core` 在 `chain.on_llm_invoke(ctx)` **前**落一条
`{"phase":"invoking"}`、**后**落一条 `{"phase":"done", elapsed_s, model,
prompt_tokens, completion_tokens}`，role 统一 `llm_round`。
只写 conversation_ledger（不进 SQLite messages 表，UI 会话流不受影响）。

守卫目标:
  1) 模块级 _llm_round_ledger 直接调用 → 落 role="llm_round"，JSON 可解析
  2) 真 run_react（假链 mock on_llm_invoke）→ 起/讫两条各落一次
  3) 讫行的 model / tokens 取自 ctx.last_usage
  4) 源码接线顺序: 起行在 on_llm_invoke 调用之前, 讫行在之后
"""
from __future__ import annotations

import asyncio
import json
import types

import pytest

import core.memory.conversation_ledger as ledger_mod
import core.multi_agent_v2.agents.react_core as rc


def _entries(root, user=None):
    out = []
    dirs = [root / user] if user else [d for d in root.iterdir() if d.is_dir()]
    for d in dirs:
        for fp in sorted(d.glob("*.jsonl")):
            for line in fp.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line:
                    out.append(json.loads(line))
    return [e for e in out if e.get("role") == "llm_round"]


def _fake_ctx(**kw):
    base = dict(
        task_description="llm_round 账本用例",
        user_id="u",
        _session_id="s1",
        session_id="s1",
        last_usage={"prompt_tokens": 11, "completion_tokens": 22,
                    "model": "fake-model"},
    )
    base.update(kw)
    return types.SimpleNamespace(**base)


# ── 1) 直接调用 helper ───────────────────────────────────────────

def test_helper_writes_llm_round_entry(tmp_path, monkeypatch):
    monkeypatch.setattr(ledger_mod, "HISTORY_ROOT", tmp_path / "h")
    ctx = _fake_ctx()

    rc._llm_round_ledger(ctx, "done", elapsed_s=1.25, model="fake-model",
                         prompt_tokens=11, completion_tokens=22)

    rows = _entries(tmp_path / "h")
    assert len(rows) == 1, rows
    payload = json.loads(rows[0]["content"])
    assert payload["phase"] == "done"
    assert payload["model"] == "fake-model"
    assert payload["prompt_tokens"] == 11
    assert payload["completion_tokens"] == 22
    assert rows[0]["session_id"] == "s1"


# ── 2) 真 run_react + 假链 ───────────────────────────────────────

class _FakeChain:
    def __init__(self, on_start, on_llm_invoke):
        self._on_start = on_start
        self._on_llm_invoke = on_llm_invoke

    async def on_start(self, ctx):
        return await self._on_start(ctx)

    async def on_llm_invoke(self, ctx, **kw):
        return await self._on_llm_invoke(ctx, **kw)

    async def on_plan_check(self, ctx, **kw):
        return None

    async def on_tool_invoke(self, ctx, **kw):
        return None

    async def on_tool_end(self, ctx):
        return None

    async def on_finish(self, ctx):
        pass

    def bind_agent(self, agent):
        pass


def test_run_react_logs_start_and_done_round(tmp_path, monkeypatch):
    monkeypatch.setattr(ledger_mod, "HISTORY_ROOT", tmp_path / "h")

    # 子代理落盘链路隔离 (不触真实会话目录)
    import core.multi_agent_v2.agents.subagent.spawn as spawn_mod
    from core.memory import session_db_standard as _sds
    monkeypatch.setattr(spawn_mod, "get_session_manager", lambda: None)
    monkeypatch.setattr(_sds, "safe_record_message", lambda *a, **k: False)

    async def _on_start(ctx):
        pass

    async def _on_llm_invoke(ctx, **kw):
        # 记录本轮的 usage (真实链路在 llm_backend 里写 ctx.last_usage)
        ctx.last_usage = {"prompt_tokens": 11, "completion_tokens": 22,
                          "model": "fake-model"}
        ctx.interrupted = True
        ctx.exit_reason = "completed_with_answer"
        return None

    monkeypatch.setattr(rc, "build_default_chain",
                        lambda: _FakeChain(_on_start, _on_llm_invoke))

    result = asyncio.run(rc.run_react_guarded(
        task_description="ledger 接线用例",
        max_rounds=1,
        is_subagent=True,
        session_id="",
    ))
    assert isinstance(result, dict)

    rows = _entries(tmp_path / "h")
    phases = [json.loads(r["content"]).get("phase") for r in rows]
    assert phases.count("invoking") == 1, phases
    assert phases.count("done") == 1, phases
    # 起行必在讫行之前
    assert phases.index("invoking") < phases.index("done")

    done = json.loads(next(r["content"] for r in rows
                           if json.loads(r["content"]).get("phase") == "done"))
    assert done["model"] == "fake-model"
    assert done["prompt_tokens"] == 11
    assert done["completion_tokens"] == 22


# ── 3) 源码接线顺序 ─────────────────────────────────────────────

def test_source_wires_round_ledger_around_on_llm_invoke():
    import inspect
    src = inspect.getsource(rc.run_react)
    invoke = src.index("await chain.on_llm_invoke(ctx)")
    before = src.rindex("_llm_round_ledger(", 0, invoke)
    after = src.index("_llm_round_ledger(", invoke)
    assert before < invoke < after, "起/讫行必须分列 on_llm_invoke 前后"
    assert '"invoking"' in src[before:invoke]
    assert '"done"' in src[after:after + 400]
