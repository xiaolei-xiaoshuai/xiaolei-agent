# tests/regress/test_regress_group_decider_autorouting.py
"""回归守卫: 群 LLM 自动路由 decider（BOT 大圈 P0 T3, 2026-10-31）。

core/group/decider.py `make_auto_router()` 四路 fake LLM 行为：
  1. 正常 → {"sid": ...}（成员 id 命中 + 置信度 ≥0.6）
  2. 全员 → {"all": True}
  3. 低置信（<0.6）→ None（宁可不路由，不误派）
  4. 超时 → None（显式钉 timeout_s=1.5，mock LLM 睡 3s > 门槛，断言真实生效而非纸面；
     2026-11-01 ⑦ 起默认门槛 6s，超时类测试一律显式钉死不跟默认走）

硬红线：LLM 通道缺失 / mock 占位 / 任意异常 → None，绝不抛异常。
风格: fake LLM 注入（llm 参数），_hermetic_environment 自动 hermetic；
load_recent 注入 fake 历史，不碰群消息流文件。
"""
import asyncio
import time

import pytest

from core.group import decider
from core.group.decider import _first_json_object, _run_async, make_auto_router
from core.group.routing import Group


class _Resp:
    def __init__(self, content: str, is_mock: bool = False):
        self.content = content
        self.is_mock = is_mock


def _group() -> Group:
    return Group(
        gid="g1",
        name="研发大群",
        member_sids=["s_alpha", "s_beta", "s_gamma"],
        lead_sid="s_alpha",
        members=[
            {"id": "s_alpha", "name": "Alpha"},
            {"id": "s_beta", "name": "Beta"},
            {"id": "s_gamma", "name": "Gamma"},
        ],
    )


def _recent(rows=None):
    def _load(group, limit):
        assert group is _group() or group.gid == "g1"
        assert 0 < limit <= 5, f"HISTORY_TAIL 默认 5, got limit={limit}"
        return list(rows or [])

    return _load


# ── 1. 正常：指定成员 + 高置信 ────────────────────────────────────────
def test_normal_single_member_returns_sid():
    async def _fake_chat_structured(messages, temperature=0.7, **kw):
        assert "研发大群" in messages[0]["content"], "群名进上下文"
        assert "s_beta" in messages[0]["content"], "成员 id 进上下文"
        return _Resp('{"target": "s_beta", "confidence": 0.9}')

    class _Llm:
        chat_structured = staticmethod(_fake_chat_structured)

    r = make_auto_router(llm=_Llm(), load_recent=_recent())
    out = r(_group(), "帮我查下 Beta 的部署", [
        {"id": "s_alpha", "name": "Alpha"},
        {"id": "s_beta", "name": "Beta"},
        {"id": "s_gamma", "name": "Gamma"},
    ])
    assert out == {"sid": "s_beta"}


def test_target_not_in_members_returns_none():
    async def _fake(messages, **kw):
        return _Resp('{"target": "s_hacker", "confidence": 0.95}')

    r = make_auto_router(llm=type("_L", (), {"chat_structured": staticmethod(_fake)}),
                         load_recent=_recent())
    assert r(_group(), "x", _group().members) is None, "非群成员 id 不可派"


# ── 2. 全员：{"all": True} ────────────────────────────────────────────
def test_all_members_returns_all_true():
    async def _fake(messages, **kw):
        return _Resp('{"target": "all", "confidence": 0.8}')

    r = make_auto_router(llm=type("_L", (), {"chat_structured": staticmethod(_fake)}),
                         load_recent=_recent())
    assert r(_group(), "都看下", _group().members) == {"all": True}


# ── 3. 低置信：<0.6 → None ────────────────────────────────────────────
@pytest.mark.parametrize("conf", ["0.59", "0.3", "0", "abc", None])
def test_low_confidence_returns_none(conf):
    async def _fake(messages, **kw):
        obj = {"target": "s_beta"}
        if conf is not None:
            obj["confidence"] = conf
        import json
        return _Resp(json.dumps(obj))

    r = make_auto_router(llm=type("_L", (), {"chat_structured": staticmethod(_fake)}),
                         load_recent=_recent())
    assert r(_group(), "x", _group().members) is None, f"conf={conf!r} 低于门槛必须 None"


def test_confidence_above_gate_passes():
    async def _fake(messages, **kw):
        return _Resp('{"target": "s_gamma", "confidence": 0.61}')

    r = make_auto_router(llm=type("_L", (), {"chat_structured": staticmethod(_fake)}),
                         load_recent=_recent())
    assert r(_group(), "x", _group().members) == {"sid": "s_gamma"}, "conf 恰过 0.6 门槛放行"


# ── 4. 超时：显式钉 1.5s 门槛（2026-11-01 ⑦ 起默认 6s，超时语义测试不跟默认走）──
def test_timeout_returns_none_and_gates_at_pinned_1_5s():
    called = {"n": 0}

    async def _slow(messages, **kw):
        called["n"] += 1
        await asyncio.sleep(3.0)  # 远超钉死的 1.5s 门槛
        return _Resp('{"target": "s_beta", "confidence": 0.9}')

    r = make_auto_router(
        llm=type("_L", (), {"chat_structured": staticmethod(_slow)}),
        load_recent=_recent(),
        timeout_s=1.5,
    )
    t0 = time.monotonic()
    out = r(_group(), "x", _group().members)
    elapsed = time.monotonic() - t0
    assert out is None, "超时必须 None（回退 lead）"
    assert elapsed < 2.5, f"超时真实生效: 应在 ~1.5s 内返回, 实际 {elapsed:.2f}s"
    assert called["n"] == 1, "LLM 恰好调一次"


def test_slow_but_under_gate_returns_sid():
    """LLM 在门槛内完成（睡 0.4s < 钉死 1.5s）→ 正常出 sid（与超时路对照，锁门槛边界）"""

    async def _slow_but_ok(messages, **kw):
        await asyncio.sleep(0.4)
        return _Resp('{"target": "s_gamma", "confidence": 0.85}')

    r = make_auto_router(
        llm=type("_L", (), {"chat_structured": staticmethod(_slow_but_ok)}),
        load_recent=_recent(),
        timeout_s=1.5,
    )
    assert r(_group(), "x", _group().members) == {"sid": "s_gamma"}


# ── 无 LLM 通道 / 报错 / mock 占位：一律 None 绝不抛 ─────────────────
def test_no_llm_channel_returns_none():
    r = make_auto_router(llm=object(), load_recent=_recent())
    assert r(_group(), "x", _group().members) is None, "llm 无 chat_structured/chat → None"


def test_llm_error_returns_none():
    async def _boom(messages, **kw):
        raise RuntimeError("provider 401 no credentials")

    r = make_auto_router(llm=type("_L", (), {"chat_structured": staticmethod(_boom)}),
                         load_recent=_recent())
    assert r(_group(), "x", _group().members) is None, "LLM 报错 → None 绝不抛"


def test_mock_response_returns_none():
    """LLM 全挂的 [LLM_MOCK] 占位（is_mock=True）不可当路由结论。"""

    async def _mock(messages, **kw):
        return _Resp("[LLM_MOCK] 系统正在处理您的请求...", is_mock=True)

    r = make_auto_router(llm=type("_L", (), {"chat_structured": staticmethod(_mock)}),
                         load_recent=_recent())
    assert r(_group(), "x", _group().members) is None


def test_garbage_llm_text_returns_none():
    async def _garbage(messages, **kw):
        return _Resp("嗯，我觉得应该派给 Beta 吧……")

    r = make_auto_router(llm=type("_L", (), {"chat_structured": staticmethod(_garbage)}),
                         load_recent=_recent())
    assert r(_group(), "x", _group().members) is None, "无 JSON 结构 → None"


def test_chat_only_backend_fallback():
    """只有 chat（str 返回）的老通道也能用。"""

    async def _chat(messages, temperature=0.7, **kw):
        assert messages[0]["role"] == "user"
        return '{"target": "s_alpha", "confidence": 0.7}'

    r = make_auto_router(llm=type("_L", (), {"chat": staticmethod(_chat)}),
                         load_recent=_recent())
    assert r(_group(), "x", _group().members) == {"sid": "s_alpha"}


# ── 历史注入点：读群流失败静默 [] ────────────────────────────────────
def test_load_recent_failure_is_silent():
    async def _fake(messages, **kw):
        return _Resp('{"target": "s_beta", "confidence": 0.9}')

    def _boom(group, limit):
        raise IOError("state_dir 不可读")

    r = make_auto_router(llm=type("_L", (), {"chat_structured": staticmethod(_fake)}),
                         load_recent=_boom)
    assert r(_group(), "x", _group().members) == {"sid": "s_beta"}, "历史读取失败不影响路由"


# ── _run_async 双路径：无 loop 走 asyncio.run / 有 loop 走子线程 ─────
def test_run_async_without_running_loop():
    async def _c():
        return 42

    assert _run_async(_c(), 1.5) == 42
    with pytest.raises(TimeoutError):
        async def _slow():
            await asyncio.sleep(3.0)
        _run_async(_slow(), 0.2)


def test_run_async_inside_running_loop():
    async def _main():
        async def _c():
            return "in-loop"
        return _run_async(_c(), 1.5)

    assert asyncio.run(_main()) == "in-loop", "事件循环内不炸（子线程跑新 loop）"


# ── _first_json_object 解析容差 ───────────────────────────────────────
def test_first_json_object_tolerates_fences_and_prose():
    assert _first_json_object('```json\n{"target": "s_beta", "confidence": 0.9}\n```') == \
        {"target": "s_beta", "confidence": 0.9}
    assert _first_json_object("结论: {\"target\": \"s_beta\", \"confidence\": 0.8} 以上") == \
        {"target": "s_beta", "confidence": 0.8}
    assert _first_json_object("没有 JSON") is None
    assert _first_json_object("") is None
    assert _first_json_object(None) is None


# ── ⑦ 默认门槛 1.5s → 6s（2026-11-01 真实 LLM E2E 现场：1.5s 内真 LLM
#    几乎必超时 → "默认开" ≡ "永远回落 lead"，智能路由形同虚设）──────
def test_default_decider_timeout_is_6s(monkeypatch):
    """env 未设 → 默认门槛 6s（真 LLM 有喘息空间，回落不再是恒态）。"""
    monkeypatch.delenv("XIAOLEI_GROUP_DECIDER_TIMEOUT", raising=False)
    assert decider.DEFAULT_TIMEOUT_S == 6.0, "默认门槛应为 6s"
    assert decider._env_timeout() == 6.0, "env 未设应落到 6s 默认"


def test_decider_timeout_env_override_and_invalid_fallback(monkeypatch):
    """env 可覆盖（显式收紧/放宽）；非法值回落默认 6s，绝不炸路由。"""
    monkeypatch.setenv("XIAOLEI_GROUP_DECIDER_TIMEOUT", "2.0")
    assert decider._env_timeout() == 2.0, "env 显式值优先"
    monkeypatch.setenv("XIAOLEI_GROUP_DECIDER_TIMEOUT", "abc")
    assert decider._env_timeout() == decider.DEFAULT_TIMEOUT_S, "非法值回落默认"
    monkeypatch.delenv("XIAOLEI_GROUP_DECIDER_TIMEOUT", raising=False)
    assert decider._env_timeout() == 6.0
