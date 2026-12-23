"""回归守卫: per-provider 在飞闸 + orchestrate 并发降档 (C, 2026-10-20)

## 修的是什么

deerflow 事故 (2026-10-20 16:13) 的第二层原因: 4 个子代理**同一瞬间**各发一条
7.2k 字符 prompt → 请求全堆在 provider 侧排队 → TTFT 从 10s 膨胀到 68-69s →
撞穿首调看门狗, 4 个子代理全灭。

- `rate_limit_rpm` 只限"每分钟多少发", **不限"同时几个在飞"**;
- A 项 (首调预算自适应) 只是"容忍慢", C 项才是"不制造慢"。

## 修法

1. `llm_backend.provider_inflight(provider)` — per-provider 计数闸 (默认 2 个在飞,
   env `XIAOLEI_PROVIDER_INFLIGHT`, 0=关闭)。超出上限的请求在**本进程内**排队,
   拿到槽位再发; 排队超过耐心值 (min(单次调用超时, 90s)) **fail-open 放行** ——
   闸门是削峰, 不是限流, 死等会把"慢"升级成"卡死"。
   实现用 threading.Lock + 计数 + asyncio.sleep 轮询, **不用模块级 asyncio.Semaphore**
   (它绑事件循环, 第二次 asyncio.run 会 RuntimeError)。
2. 5 个真实网络调用点全部接闸: `_chat_impl` / 429 故障转移 / 不可恢复故障转移 /
   `chat_stream` / `chat_structured_stream` (流式占槽到流结束)。
3. `orchestrate` 默认并发 5 → 2 (env `XIAOLEI_ORCH_CONCURRENCY`); LLM 显式传
   `max_concurrent` 可以**调低**, 但**不能越过上限** (2026-10-20 复测: 模型传 4/5
   把默认 2 架空 → 4 个子代理同时起跑 → 38 分钟 76 次 429)。

守卫点: 闸门真实限流 / 异常也归还槽位 / fail-open / 跨事件循环安全 / 接线 /
orchestrate 默认值与真实并发上限。
"""
import asyncio
import inspect

import pytest

import core.engine.llm_backend as lb
import core.multi_agent_v2.agents.subagent.spawn as spawn_mod
from core.multi_agent_v2.agents.subagent import tool_handler as th_mod


@pytest.fixture(autouse=True)
def _reset_gate(monkeypatch):
    """闸门是模块级状态 (跨测试共享) → 每测试清零, 顺序无关。"""
    monkeypatch.delenv("XIAOLEI_PROVIDER_INFLIGHT", raising=False)
    monkeypatch.delenv("XIAOLEI_ORCH_CONCURRENCY", raising=False)
    lb._PROVIDER_INFLIGHT.reset()
    yield
    lb._PROVIDER_INFLIGHT.reset()


async def _hammer(n: int, hold: float) -> dict:
    """n 个协程抢闸, 每个占槽 hold 秒; 返回观测到的最大同时占用数。"""
    state = {"active": 0, "max": 0}

    async def worker():
        async with lb.provider_inflight("testprov", timeout=10):
            state["active"] += 1
            state["max"] = max(state["max"], state["active"])
            try:
                await asyncio.sleep(hold)
            finally:
                state["active"] -= 1

    await asyncio.gather(*[worker() for _ in range(n)])
    return state


class TestInflightGate:
    def test_default_limit_is_2(self):
        assert lb.provider_inflight_limit() == 2

    def test_env_override(self, monkeypatch):
        monkeypatch.setenv("XIAOLEI_PROVIDER_INFLIGHT", "3")
        assert lb.provider_inflight_limit() == 3

    def test_env_zero_disables_gate(self, monkeypatch):
        monkeypatch.setenv("XIAOLEI_PROVIDER_INFLIGHT", "0")
        assert lb.provider_inflight_limit() == 0

    def test_invalid_env_falls_back(self, monkeypatch):
        monkeypatch.setenv("XIAOLEI_PROVIDER_INFLIGHT", "many")
        assert lb.provider_inflight_limit() == 2

    @pytest.mark.asyncio
    async def test_gate_really_caps_concurrency(self):
        # 4 个抢 2 个槽 → 峰值必须恰好是 2 (既不能超, 也不能退化成串行)
        state = await _hammer(4, 0.05)
        assert state["max"] == 2, f"在飞峰值应被限制为 2, 实际 {state['max']}"

    @pytest.mark.asyncio
    async def test_slots_returned_after_completion(self):
        await _hammer(4, 0.01)
        snap = lb._PROVIDER_INFLIGHT.snapshot()
        assert snap["active"] == {}, f"槽位泄漏: {snap}"
        assert snap["peak"].get("testprov") == 2

    @pytest.mark.asyncio
    async def test_exception_still_releases_slot(self):
        with pytest.raises(RuntimeError):
            async with lb.provider_inflight("p"):
                raise RuntimeError("boom")
        assert lb._PROVIDER_INFLIGHT.snapshot()["active"] == {}

    @pytest.mark.asyncio
    async def test_fail_open_after_queue_timeout(self, monkeypatch):
        """provider 真卡死时, 排队者不能无限等 → 超时后放行并计数。"""
        monkeypatch.setenv("XIAOLEI_PROVIDER_INFLIGHT", "1")

        async def holder():
            async with lb.provider_inflight("p", timeout=10):
                await asyncio.sleep(0.6)

        async def queued():
            _t0 = asyncio.get_running_loop().time()
            async with lb.provider_inflight("p", timeout=0.05):
                return asyncio.get_running_loop().time() - _t0

        _, waited = await asyncio.gather(holder(), queued())
        assert waited < 0.4, f"fail-open 应在 ~0.05s 放行, 实际等了 {waited:.2f}s"
        assert lb._PROVIDER_INFLIGHT.snapshot()["overflow"] >= 1

    def test_gate_survives_new_event_loops(self):
        """模块级 asyncio.Semaphore 会绑 loop, 第二次 asyncio.run 就炸 — 这里必须不炸。"""
        asyncio.run(_hammer(2, 0.01))
        asyncio.run(_hammer(2, 0.01))       # 第二个全新 loop
        assert lb._PROVIDER_INFLIGHT.snapshot()["active"] == {}

    @pytest.mark.asyncio
    async def test_disabled_gate_allows_full_parallel(self, monkeypatch):
        monkeypatch.setenv("XIAOLEI_PROVIDER_INFLIGHT", "0")
        state = await _hammer(4, 0.05)
        assert state["max"] == 4, "关闭闸门时应完全并行"


class TestInflightWiring:
    """函数存在不够 — 5 个真实网络调用点都必须真接闸。"""

    def test_all_create_calls_are_gated(self):
        """每个真实 create() 调用前 8 行内必须有闸 — 新增调用忘接闸会红。"""
        src = inspect.getsource(lb)
        lines = src.splitlines()
        create_idx = [i for i, l in enumerate(lines) if "chat.completions.create(" in l]
        assert len(create_idx) == 5, (
            f"create() 调用点数变了 ({len(create_idx)}), 请同步确认是否都接闸")
        for ci in create_idx:
            window = "\n".join(lines[max(0, ci - 8):ci + 1])
            assert "provider_inflight(" in window, (
                f"第 {ci + 1} 行的 create() 没接在飞闸:\n{window}")

    def test_chat_impl_wrapped(self):
        src = inspect.getsource(lb.GLMBackend._chat_impl)
        assert "async with provider_inflight(" in src
        assert "_provider_queue_timeout()" in src

    def test_failover_paths_wrapped(self):
        for fn in (lb.GLMBackend._try_failover_429,
                   lb.GLMBackend._try_failover_unrecoverable):
            assert "async with provider_inflight(" in inspect.getsource(fn), fn.__name__

    def test_stream_paths_wrapped(self):
        for fn in (lb.GLMBackend.chat_stream,
                   lb.GLMBackend.chat_structured_stream):
            assert "async with provider_inflight(" in inspect.getsource(fn), fn.__name__

    def test_stream_holds_slot_through_accumulation(self):
        """流式的 provider 压力在产出期间 — 必须把 _accumulate_stream 包在闸内。"""
        src = inspect.getsource(lb.GLMBackend.chat_structured_stream)
        i_gate = src.find("async with provider_inflight(")
        i_acc = src.find("_accumulate_stream(")
        assert i_gate != -1 and i_acc != -1 and i_gate < i_acc


class TestOrchestrateConcurrencyDowngrade:
    def test_default_is_2(self):
        assert spawn_mod._MAX_ORCH_CONCURRENCY == 2
        assert spawn_mod._orch_concurrency_default() == 2

    def test_env_override(self, monkeypatch):
        monkeypatch.setenv("XIAOLEI_ORCH_CONCURRENCY", "4")
        assert spawn_mod._orch_concurrency_default() == 4

    def test_invalid_env_falls_back(self, monkeypatch):
        monkeypatch.setenv("XIAOLEI_ORCH_CONCURRENCY", "abc")
        assert spawn_mod._orch_concurrency_default() == 2

    def test_both_entry_points_use_single_source(self):
        for fn in (spawn_mod.orchestrate, spawn_mod.orchestrate_subagents):
            default = inspect.signature(fn).parameters["max_concurrent"].default
            assert default == spawn_mod._MAX_ORCH_CONCURRENCY, fn.__name__

    def test_tool_handler_default_follows_constant(self):
        src = inspect.getsource(th_mod._handle_orchestrate)
        assert 'args.get("max_concurrent", _MAX_ORCH_CONCURRENCY)' in src, (
            "tool_handler 又写死默认值 → 与 spawn 常量脱钩")

    def test_tool_registry_default_follows_constant(self):
        import core.multi_agent_v2.tools.tool_registry as tr
        src = inspect.getsource(tr._handle_orchestrate)
        assert 'args.get("max_concurrent", _MAX_ORCH_CONCURRENCY)' in src

    @pytest.mark.asyncio
    async def test_orchestrate_really_caps_subagents(self, monkeypatch):
        """真跑编排 (stub 掉 spawn_subagent): 5 个任务, 同时在跑的不超过 2。"""
        state = {"active": 0, "max": 0}

        async def fake_spawn(**kw):
            state["active"] += 1
            state["max"] = max(state["max"], state["active"])
            try:
                await asyncio.sleep(0.05)
            finally:
                state["active"] -= 1
            return {
                "success": True, "output": "ok", "error": "",
                "session_id": "s-fake", "state": "completed", "partial": None,
            }

        monkeypatch.setattr(spawn_mod, "spawn_subagent", fake_spawn)
        res = await spawn_mod.orchestrate_subagents(
            tasks=[{"id": f"t{i}", "description": f"d{i}", "prompt": f"p{i}"}
                   for i in range(5)],
        )

        assert res["total"] == 5 and res["completed"] == 5
        assert state["max"] <= 2, f"编排并发超限: {state['max']}"
        assert state["max"] == 2, (
            f"并发没有用满 2 (={state['max']}) — 可能退回串行, 白白拖长总时长")

    @pytest.mark.asyncio
    async def test_explicit_override_still_works(self, monkeypatch):
        """内部 API 显式传 max_concurrent 仍是逃生门 (JS DAG / 程序化调用)。

        注意: 这是 `orchestrate_subagents` 的**内部**语义; LLM 工具入口
        (`_handle_orchestrate`) 会先过 `clamp_orch_concurrency` (见下个类)。
        """
        state = {"active": 0, "max": 0}

        async def fake_spawn(**kw):
            state["active"] += 1
            state["max"] = max(state["max"], state["active"])
            try:
                await asyncio.sleep(0.05)
            finally:
                state["active"] -= 1
            return {"success": True, "output": "ok", "error": "",
                    "session_id": "s-fake", "state": "completed", "partial": None}

        monkeypatch.setattr(spawn_mod, "spawn_subagent", fake_spawn)
        await spawn_mod.orchestrate_subagents(
            tasks=[{"id": f"t{i}", "prompt": f"p{i}"} for i in range(4)],
            max_concurrent=4,
        )
        assert state["max"] == 4


class TestModelCannotBypassConcurrencyCap:
    """2026-10-20 复测: 模型会显式传 max_concurrent=4/5 把默认 2 架空。

    现场 (xl_deerflow3.log):
      19:21 `orchestrate({tasks: [...]})`            → 编排分 2 波, 每波 600s ✅
      19:43 `orchestrate({max_concurrent: 5, ...})`  → 4 个子代理同时起跑 ❌
    38 分钟 76 次 429。上限的旋钮只能是 env, 不能是模型心情。
    """

    def test_clamp_helper_basic(self):
        from core.multi_agent_v2.agents.subagent.spawn import clamp_orch_concurrency
        cap = spawn_mod._MAX_ORCH_CONCURRENCY
        assert clamp_orch_concurrency(5) == cap, "模型传 5 必须夹到上限"
        assert clamp_orch_concurrency(99) == cap
        assert clamp_orch_concurrency(1) == 1, "调低必须允许 (串行调试)"
        assert clamp_orch_concurrency(None) == cap
        assert clamp_orch_concurrency("abc") == cap
        assert clamp_orch_concurrency(0) == cap
        assert clamp_orch_concurrency(-3) == cap

    def test_clamp_respects_explicit_cap(self):
        from core.multi_agent_v2.agents.subagent.spawn import clamp_orch_concurrency
        assert clamp_orch_concurrency(5, cap=4) == 4
        assert clamp_orch_concurrency(1, cap=4) == 1

    def test_tool_handler_clamps(self):
        src = inspect.getsource(th_mod._handle_orchestrate)
        assert "clamp_orch_concurrency(" in src, (
            "LLM 入口必须夹并发 — 否则模型传 5 就把默认 2 架空")

    def test_tool_registry_clamps(self):
        import core.multi_agent_v2.tools.tool_registry as tr
        src = inspect.getsource(tr._handle_orchestrate)
        assert "clamp_orch_concurrency(" in src

    def test_handlers_no_longer_pass_raw_args(self):
        """接线守卫: 不许再 `max_concurrent = args.get(...)` 直接透传。"""
        import core.multi_agent_v2.tools.tool_registry as tr
        for fn in (th_mod._handle_orchestrate, tr._handle_orchestrate):
            src = inspect.getsource(fn)
            assert "max_concurrent = args.get(" not in src, (
                f"{fn.__module__} 仍在透传模型的 max_concurrent")
