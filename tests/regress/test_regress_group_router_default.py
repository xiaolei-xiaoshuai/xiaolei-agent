# tests/regress/test_regress_group_router_default.py
"""回归守卫: 群 LLM 自动路由 T5 —— decider 默认开启 + 回落语义（2026-11-01）。

背景: api/routes/group.py::_effective_auto_router 旧行为是
XIAOLEI_GROUP_LLM_ROUTING=1 才接 decider，默认关 → 无 @ 消息一律 lead 单点
（用户现场缺口「不 @ 时路由不智能」）。T5 起默认开：

  env 三态:  未设 → 开（decider）;  =0 → 显式关（lead）;  =1 → 与未设同路径

硬红线: decider 超时/异常/低置信/mock 占位/模块 import 失败 → 一律静默回落
lead，群消息永不因路由失败而丢（POST /groups/{gid}/messages 仍 200）。
decider 拿 LLM 失败打 INFO 日志（含回落原因），便于 8001 排查，不刷终端。

守卫点（任务 T5 规格 ①–⑥）:
  ① 未设 env → _effective_auto_router(None) 非 None（decider 路径）
  ② =0 → None
  ③ =1 → 非 None
  ④ fake LLM 超时 → route() 回落 lead 且消息正常路由不抛
  ⑤ 低置信 → 同 ④
  ⑥ decider import 失败（模拟群模块残缺）→ 静默回落 lead，POST 端点仍 200

风格: fake LLM 注入，load_recent 打桩，TestClient 建群走
XIAOLEI_STATE_DIR 临时目录（_hermetic_environment 自动 hermetic）。
"""
import asyncio

from fastapi import FastAPI
import fastapi.testclient as fastapi_testclient

from api.routes import group as group_routes
from api.routes.group import router as group_router
from core.group import decider
from core.group.decider import make_auto_router
from core.group.routing import Group, route


class _Resp:
    def __init__(self, content: str, is_mock: bool = False):
        self.content = content
        self.is_mock = is_mock


def _group() -> Group:
    return Group(
        gid="g_rt",
        name="研发大群",
        member_sids=["s_a", "s_b", "s_c"],
        lead_sid="s_a",
        members=[
            {"id": "s_a", "name": "A"},
            {"id": "s_b", "name": "B"},
            {"id": "s_c", "name": "C"},
        ],
    )


def _no_history(group, limit):
    return []


def _llm(coroutine_factory):
    """fake LLM：chat_structured 返回 coroutine_factory()（挂起协程/抛异常）。"""

    class _L:
        @staticmethod
        def chat_structured(messages, temperature=0.7, **kw):
            return coroutine_factory()

    return _L()


# ── ①②③ env 三态（T5 语义；① 是实现前必须先红的守卫点）────────────


def test_env_unset_defaults_to_decider(monkeypatch):
    monkeypatch.delenv("XIAOLEI_GROUP_LLM_ROUTING", raising=False)
    out = group_routes._effective_auto_router(None)
    assert callable(out), "未设 env 必须默认接 decider（T5 起默认开）"


def test_env_zero_disables_router(monkeypatch):
    monkeypatch.setenv("XIAOLEI_GROUP_LLM_ROUTING", "0")
    assert group_routes._effective_auto_router(None) is None, "=0 显式关 → lead 兜底"


def test_env_one_keeps_decider(monkeypatch):
    monkeypatch.setenv("XIAOLEI_GROUP_LLM_ROUTING", "1")
    out = group_routes._effective_auto_router(None)
    assert callable(out), "=1 与未设同路径"


def test_injected_router_wins(monkeypatch):
    """请求注入（测试/fake）> env 开关，任何 env 态都保持（解析优先级不变）。"""
    sentinel = lambda *a, **kw: None  # noqa: E731
    for v in (None, "0", "1"):
        if v is None:
            monkeypatch.delenv("XIAOLEI_GROUP_LLM_ROUTING", raising=False)
        else:
            monkeypatch.setenv("XIAOLEI_GROUP_LLM_ROUTING", v)
        assert group_routes._effective_auto_router(sentinel) is sentinel


def test_default_env_no_state_leak(monkeypatch):
    """默认开路径调用 _effective_auto_router 不得在 CWD 落群状态文件。

    2026-11-01 现场：make_auto_router() 构造时 load_recent/_load_recent 读
    群消息流，store 的 state_dir() 懒解析；若环境缺 XIAOLEI_STATE_DIR 会在
    CWD 堆 `state_group_test` 目录。hermetic 夹具已设该变量 → 指向 tmp，
    本测锁死「解析走 XIAOLEI_STATE_DIR，不落 CWD」的行为。
    """
    import os

    state_dir = os.environ.get("XIAOLEI_STATE_DIR")
    assert state_dir and state_dir.startswith("/"), \
        "hermetic 夹具必须把 XIAOLEI_STATE_DIR 指到临时目录"
    os.environ.pop("XIAOLEI_GROUP_LLM_ROUTING", None)
    out = group_routes._effective_auto_router(None)
    assert callable(out)
    # 调用后 CWD 不得多出群状态目录
    assert not os.path.exists("state_group_test"), "状态泄漏到 CWD"


# ── ④ 超时 → route() 回落 lead，消息正常路由不抛 ────────────────────


def test_timeout_falls_back_to_lead():
    def _slow():
        async def _run():
            await asyncio.sleep(3.0)  # 远超钉死的 1.5s 门槛（⑦ 起默认 6s，不跟默认走）
            return _Resp('{"target": "s_b", "confidence": 0.9}')
        return _run()

    r = make_auto_router(llm=_llm(_slow), load_recent=_no_history, timeout_s=1.5)
    g = _group()
    decision = route(g, "查下部署", auto_router=r)
    assert decision.mode == "lead", "超时必须回退 lead"
    assert decision.targets == [g.lead_sid]


def test_timeout_does_not_raise():
    """红线：route(auto_router=超时 decider) 绝不抛（群消息不丢）。"""

    def _slow():
        async def _run():
            await asyncio.sleep(3.0)  # 远超钉死的 1.5s 门槛
            return _Resp("{}")
        return _run()

    r = make_auto_router(llm=_llm(_slow), load_recent=_no_history, timeout_s=1.5)
    decision = route(_group(), "x", auto_router=r)
    assert decision.targets, "回落 lead 后 targets 非空"


# ── ⑤ 低置信 → 同 ④ ────────────────────────────────────────────────


def test_low_confidence_falls_back_to_lead():
    r = make_auto_router(
        llm=_llm(lambda: _Resp('{"target": "s_b", "confidence": 0.59}')),
        load_recent=_no_history,
    )
    g = _group()
    decision = route(g, "模糊任务", auto_router=r)
    assert decision.mode == "lead" and decision.targets == [g.lead_sid]


# ── ⑥ decider import 失败（模拟群模块残缺）→ 静默回落 lead，POST 仍 200 ─


def test_decider_import_failure_falls_back_to_lead(monkeypatch, caplog, capsys):
    """decider 模块 import 失败（群模块残缺/部署不完整）：
    _effective_auto_router 不抛、不刷终端，回落 lead；消息端点行为不变。"""
    monkeypatch.delenv("XIAOLEI_GROUP_LLM_ROUTING", raising=False)

    import sys

    real_decider = sys.modules["core.group.decider"]
    monkeypatch.setitem(sys.modules, "core.group.decider", None)

    out = group_routes._effective_auto_router(None)
    assert out is None, "decider import 失败必须静默回落 lead（返回 None）"
    err = capsys.readouterr().err
    assert "Traceback" not in err, f"import 失败只打日志，不炸终端: {err}"
    # 回落后的路由行为：无 @ → lead 不抛
    g = _group()
    decision = route(g, "无 @ 消息", auto_router=out)
    assert decision.mode == "lead" and decision.targets == [g.lead_sid]

    monkeypatch.setitem(sys.modules, "core.group.decider", real_decider)


def test_post_message_200_when_decider_broken(monkeypatch, caplog):
    """POST /groups/{gid}/messages 在 decider 残缺下仍 200，无 @ 走 lead。"""
    import sys

    monkeypatch.delenv("XIAOLEI_GROUP_LLM_ROUTING", raising=False)
    real_decider = sys.modules["core.group.decider"]
    monkeypatch.setitem(sys.modules, "core.group.decider", None)
    try:
        app = FastAPI()
        app.include_router(group_router)
        client = fastapi_testclient.TestClient(app)
        resp = client.post(
            "/api/groups",
            json={
                "name": "T5 路由群",
                "member_sids": ["s_a", "s_b", "s_c"],
                "lead_sid": "s_a",
            },
        )
        assert resp.status_code == 200, resp.text
        gid = resp.json()["gid"]
        resp = client.post(
            f"/api/groups/{gid}/messages", json={"text": "无 @ 消息"}
        )
        assert resp.status_code == 200, f"decider 残缺不得炸消息端点: {resp.text}"
        assert resp.json()["mode"] == "lead", "import 失败 → 无 @ 走 lead"
    finally:
        monkeypatch.setitem(sys.modules, "core.group.decider", real_decider)


# ── 回落日志：拿 LLM 失败打 INFO（8001 排查线索，不刷终端）──────────


def test_decider_llm_failure_logs_info(caplog):
    """LLM 调用失败（非超时）→ INFO 级日志含回落原因，级别恰为 INFO。"""

    def _boom():
        async def _run():
            raise RuntimeError("provider 401 no credentials")
        return _run()

    r = make_auto_router(llm=_llm(_boom), load_recent=_no_history)
    with caplog.at_level("INFO", logger="core.group.decider"):
        assert r(_group(), "x", _group().members) is None
    infos = [r for r in caplog.records if r.levelno == 20]
    assert infos, "LLM 失败必须打日志（INFO 级）"
    assert any("回落" in r.getMessage() for r in infos)


def test_decider_mock_response_logs_info(caplog):
    """[LLM_MOCK] 占位（API 全挂）也是「拿 LLM 失败」→ INFO。"""
    r = make_auto_router(
        llm=_llm(lambda: _Resp("[LLM_MOCK] 系统正在处理您的请求...", is_mock=True)),
        load_recent=_no_history,
    )
    with caplog.at_level("INFO", logger="core.group.decider"):
        assert r(_group(), "x", _group().members) is None
    assert any(
        r.levelno == 20 for r in caplog.records
    ), "mock 占位回落必须 INFO 级留痕"


def test_decider_no_terminal_spam(caplog, capsys):
    """对照 AGENTS.md「MCP 启动噪音不刷终端」口径：回落只写日志记录，
    不往 stdout/stderr 直刷（终端动画/spinner 不属于本模块）。"""

    def _boom():
        async def _run():
            raise RuntimeError("x")
        return _run()

    r = make_auto_router(llm=_llm(_boom), load_recent=_no_history)
    with caplog.at_level("INFO", logger="core.group.decider"):
        r(_group(), "x", _group().members)
    out = capsys.readouterr()
    assert "decider" not in out.out and "decider" not in out.err
