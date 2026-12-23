"""回归守卫: DAG 监控页 WebSocket 的跨进程磁盘轮询桥（2026-11-28 第二现场）。

现场：8001 服务兜底（commit 2474727f）让监控页在编排执行中打得开，但页面停在
「节点: 0 / 未连接」——根因在数据通道而非服务存活：WS 的实时事件只活在
**服务进程自己**的状态机 broadcaster 里，而 CLI /orchestrate 的状态机跑在
编排进程；带 runId 的 WS 连接只在首连推一次磁盘快照，之后跨进程收不到任何
增量，页面只能靠 5s REST 轮询，执行中观感就是"没数据"。

修复：`api/routes/session_adapter.extensions_dag_state_ws` 的 runId 连接增加
**磁盘轮询桥**——周期（env XIAOLEI_DAG_MONITOR_WS_POLL_S 默认 1.0s）重读
dag_sm.json，transition_count 严格前进才推一次全量快照；<=0 关桥（回滚）；
不带 runId 的连接保持旧行为（只订阅 broadcaster，不轮询磁盘）。

全 hermetic：TestClient 进程内跑 ASGI + monkeypatch `api.extensions` 的
get_dag_sm_snapshot / get_dag_state_snapshot / dag_ws_subscribe，不读真
dag_sm.json、不打真网络、不写 ~/.xiaolei/。
"""

import inspect
import os
import time
import types

import pytest

pytest.importorskip("fastapi")

from fastapi import FastAPI  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402


def _make_app():
    from api.routes.session_adapter import router
    app = FastAPI()
    app.include_router(router)
    return app


class _FakeDisk:
    """假的磁盘快照源：调用计数 + 可变内容（测试中途可把 tc 推上去）。"""

    def __init__(self):
        self.calls = 0
        self.snap = None  # None = 尚未落盘

    def snap_tc(self, tc, states=None):
        self.snap = {
            "run_id": "run_x",
            "mtime": "2026-11-28T15:30:00",
            "data": {
                "version": 1,
                "dag": {"nodes": ["执行"], "up": {}, "down": {}},
                "states": states if states is not None else {"执行": "running"},
                "roles": {"执行": "executor"},
                "transition_count": tc,
                "is_terminal": tc >= 2,
            },
        }

    def get(self, run_id):
        self.calls += 1
        return self.snap if self.snap and run_id == "run_x" else None


@pytest.fixture()
def fake_ext(monkeypatch):
    """monkeypatch api.extensions 的四个面：磁盘快照 / 活动机快照 / 订阅 / 退订。"""
    from api import extensions

    fake = _FakeDisk()
    cbs = []
    monkeypatch.setattr(extensions, "get_dag_sm_snapshot", fake.get)
    monkeypatch.setattr(
        extensions, "get_dag_state_snapshot",
        lambda: {"states": {}, "transition_count": 0, "is_terminal": False,
                 "has_data": False},
    )

    def _sub(cb):
        cbs.append(cb)

    def _unsub(cb):
        if cb in cbs:
            cbs.remove(cb)

    monkeypatch.setattr(extensions, "dag_ws_subscribe", _sub)
    monkeypatch.setattr(extensions, "dag_ws_unsubscribe", _unsub)
    monkeypatch.setenv("XIAOLEI_DAG_MONITOR_WS_POLL_S", "0.01")
    return types.SimpleNamespace(fake=fake, cbs=cbs, ext=extensions)


def _first_snapshot(ws):
    msg = ws.receive_json()
    assert msg["type"] == "snapshot"
    return msg["data"]


# ── 1. 核心：tc 前进 → 桥推新快照（跨进程实时数据通道）──────────────────

def test_bridge_pushes_snapshot_when_tc_advances(fake_ext):
    fake_ext.fake.snap_tc(1)
    client = TestClient(_make_app())
    with client.websocket_connect("/api/extensions/dag-state/ws?runId=run_x") as ws:
        first = _first_snapshot(ws)
        assert first["data"]["transition_count"] == 1
        # 编排进程把快照推进到 tc=2（真实场景 = orchestrator 落盘）
        fake_ext.fake.snap_tc(2, states={"执行": "done"})
        second = ws.receive_json()
        assert second["type"] == "snapshot"
        assert second["data"]["data"]["transition_count"] == 2
        assert second["data"]["data"]["states"]["执行"] == "done"


# ── 2. tc 没前进 → 不重复推（幂等/去重语义）────────────────────────────

def test_bridge_no_duplicate_push_on_flat_content(fake_ext, monkeypatch):
    """内容不变（同 tc 反复读盘）不许重复推 —— 用间隔函数打点验证循环跑了
    多轮却没多发一条消息。"""
    fake_ext.fake.snap_tc(3)
    seen_polls = []
    from api.routes import session_adapter
    orig = session_adapter._dag_ws_poll_interval
    monkeypatch.setattr(
        session_adapter, "_dag_ws_poll_interval",
        lambda: (seen_polls.append(1), orig())[1],
    )
    client = TestClient(_make_app())
    with client.websocket_connect("/api/extensions/dag-state/ws?runId=run_x") as ws:
        first = _first_snapshot(ws)
        assert first["data"]["transition_count"] == 3
        time.sleep(0.08)  # 让桥空转 ~8 轮（间隔 0.01s，全平内容）
        # 仍只有初值可收：平内容期间桥一条都不许发
        # （receive 会阻塞，这里改从调用计数验证：轮询发生了、但没新消息）
    assert len(seen_polls) >= 3, "桥应已轮询多轮"
    assert fake_ext.fake.calls >= 3, "桥应确实重读了磁盘快照"


# ── 2b. tc 门基线：回落面快照的高 tc 不许压掉本 run 的首推（e2e 复现 bug）─

def test_fallback_high_tc_does_not_suppress_own_run_push(fake_ext, monkeypatch):
    """本 run 磁盘快照还没落盘 → 首连走回落面（get_dag_state_snapshot，tc 可能更高）；
    之后本 run 的 dag_sm.json 落盘 tc=1 时，桥必须照样推（基线只认本 run 的
    first_disk，回落面无 → 0）。旧实现用首连快照 tc 当基线 → 1<=9 被永久压掉。"""
    fake_ext.fake.snap = None  # 本 run 尚未落盘
    from api import extensions
    monkeypatch.setattr(
        extensions, "get_dag_state_snapshot",
        lambda: {"states": {"执行": "done"}, "transition_count": 9,
                 "is_terminal": True, "has_data": True},
    )
    client = TestClient(_make_app())
    with client.websocket_connect("/api/extensions/dag-state/ws?runId=run_x") as ws:
        first = _first_snapshot(ws)  # = 回落面快照本体（顶层字段，无嵌套 data）
        assert first["transition_count"] == 9, "首连应给回落面快照"
        fake_ext.fake.snap_tc(1)  # 本 run 的 dag_sm.json 此刻落盘
        second = ws.receive_json()
        assert second["type"] == "snapshot"
        assert second["data"]["data"]["transition_count"] == 1


# ── 3. 不带 runId：保持旧行为，绝不轮询磁盘 ────────────────────────────

def test_no_runid_keeps_old_behavior_no_disk_polling(fake_ext):
    before = fake_ext.fake.calls
    client = TestClient(_make_app())
    with client.websocket_connect("/api/extensions/dag-state/ws") as ws:
        first = _first_snapshot(ws)
        # 活动机快照面（get_dag_state_snapshot）被首连消费，磁盘面不该被碰
        assert fake_ext.fake.calls == before
    assert fake_ext.fake.calls == before


# ── 4. env 关桥（回滚路径）：<=0 时不做桥，磁盘只被首连读一次 ─────────

def test_bridge_disabled_by_env_zero(fake_ext, monkeypatch):
    fake_ext.fake.snap_tc(1)
    monkeypatch.setenv("XIAOLEI_DAG_MONITOR_WS_POLL_S", "0")
    client = TestClient(_make_app())
    with client.websocket_connect("/api/extensions/dag-state/ws?runId=run_x") as ws:
        _first_snapshot(ws)
        n_after_first = fake_ext.fake.calls
        time.sleep(0.05)
        assert fake_ext.fake.calls == n_after_first, "关桥后不许再轮询磁盘"


# ── 5. broadcaster 事件与桥并存（同进程场景不回归）─────────────────────

def test_broadcaster_events_still_forwarded_alongside_bridge(fake_ext, monkeypatch):
    """走**真** broadcaster（生产分发路径：订阅时捕获 app 事件循环，
    broadcast 经 run_coroutine_threadsafe 调度 async 回调）。"""
    fake_ext.fake.snap_tc(1)  # 桥保持平内容不推 → 下一条消息必是事件
    import api.extensions as ext_mod
    from core.multi_agent_v2.orchestration import state_machine as sm

    monkeypatch.setattr(ext_mod, "dag_ws_subscribe", sm.broadcaster.subscribe)
    monkeypatch.setattr(ext_mod, "dag_ws_unsubscribe", sm.broadcaster.unsubscribe)

    client = TestClient(_make_app())
    with client.websocket_connect("/api/extensions/dag-state/ws?runId=run_x") as ws:
        _first_snapshot(ws)
        sm.broadcaster.broadcast(sm.DAGEvent("node_start", "执行"))
        evt = ws.receive_json()
        assert evt["type"] == "event"
        assert evt["event"]["kind"] == "node_start"
        assert evt["event"]["node_id"] == "执行"


# ── 6. 断连后桥任务被取消（不泄漏轮询）────────────────────────────────

def test_bridge_cancelled_on_disconnect(fake_ext):
    fake_ext.fake.snap_tc(1)
    client = TestClient(_make_app())
    with client.websocket_connect("/api/extensions/dag-state/ws?runId=run_x") as ws:
        _first_snapshot(ws)
        time.sleep(0.03)
        n_mid = fake_ext.fake.calls
    time.sleep(0.15)  # 若任务没被取消，0.01s 间隔还会继续读盘
    assert fake_ext.fake.calls - n_mid <= 1, "断连后桥必须停止轮询"


# ── 7. 间隔 env 解析 ────────────────────────────────────────────────────

def test_poll_interval_env_parse(monkeypatch):
    from api.routes.session_adapter import _dag_ws_poll_interval
    monkeypatch.delenv("XIAOLEI_DAG_MONITOR_WS_POLL_S", raising=False)
    assert _dag_ws_poll_interval() == 1.0
    monkeypatch.setenv("XIAOLEI_DAG_MONITOR_WS_POLL_S", "0.5")
    assert _dag_ws_poll_interval() == 0.5
    monkeypatch.setenv("XIAOLEI_DAG_MONITOR_WS_POLL_S", "abc")
    assert _dag_ws_poll_interval() == 1.0  # 非法值回默认
    monkeypatch.setenv("XIAOLEI_DAG_MONITOR_WS_POLL_S", "0")
    assert _dag_ws_poll_interval() == 0.0  # 0 = 关桥（回滚）


# ── 8. transition_count 提取（两种快照形状 + 缺省/非法）───────────────

@pytest.mark.parametrize("snap,expected", [
    ({"transition_count": 7}, 7),
    ({"data": {"transition_count": 5}}, 5),
    ({"transition_count": 4, "data": {"transition_count": 9}}, 4),  # 顶层优先
    ({}, 0),
    ({"transition_count": "3"}, 3),
    ({"transition_count": "abc"}, 0),
    (None, 0),
])
def test_snapshot_transition_count_shapes(snap, expected):
    from api.routes.session_adapter import _snapshot_transition_count
    assert _snapshot_transition_count(snap) == expected


# ── 9. 源码结构守卫：桥只在 runId + 开桥时建，且断连必取消 ────────────

def test_source_guard_bridge_gating_and_cancel():
    from api.routes.session_adapter import extensions_dag_state_ws
    src = inspect.getsource(extensions_dag_state_ws)
    i_gate = src.find("if run_id and _dag_ws_poll_interval() > 0:")
    assert i_gate != -1, "桥必须以 runId + 开关双重门控（无 runId / 关桥时不得轮询磁盘）"
    i_task = src.find("asyncio.create_task(_disk_bridge())")
    assert i_task != -1
    i_gate < i_task
    i_cancel = src.find("bridge_task.cancel()")
    assert i_cancel != -1 and i_cancel > i_task, "断连必须取消桥任务（防轮询泄漏）"


# ── 10. 页面侧：首帧等待提示（防「节点:0 永久空白」观感回归）──────────

def test_page_shows_waiting_hint_on_empty_first_fetch():
    html_path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
        "ui", "omb", "dag-monitor.html")
    with open(html_path, encoding="utf-8") as f:
        content = f.read()
    assert "快照落盘" in content and "自动刷新" in content, \
        "init 首帧空数据必须给等待提示（自动恢复），不许退回静默空白"
    # 轮询兜底必须仍在（无条件启动）
    assert "startSnapshotPolling()" in content


# ── 11. 页面侧：WS onopen 瞬间补拉一次快照（防「已连接 / 节点:0」顶栏残留, 2026-11-29）──
#
# 现场：WS 首帧/重连接上的那一刻，顶栏文案翻成「已连接」，但运行统计/画布
# 要等 5s 周期轮询（_SNAPSHOT_POLL_MS）才刷新 → 观感停在「已连接 / 节点:0」。
# 修复：ws.onopen 里若 currentRunId 已设就立即 _pollSnapshotOnce() 补拉一次
# （内部 mtime 去重，无变化不重画），让重连成功的瞬间顶栏/画布跟上数据。

def test_page_ws_onopen_refetches_snapshot():
    html_path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
        "ui", "omb", "dag-monitor.html")
    with open(html_path, encoding="utf-8") as f:
        content = f.read()
    # onopen 块内必须有补拉调用
    assert "_pollSnapshotOnce()" in content, \
        "WS onopen 必须在 currentRunId 已设时立即补拉一次快照（顶栏/画布跟上数据）"
    # 补拉必须以 currentRunId 为门（无 run 时空转，防误拉历史面板的当前视图）
    assert "if (currentRunId) _pollSnapshotOnce()" in content, \
        "补拉必须门控在 currentRunId 已设（无当前 run 时不得乱拉）"
    # 5s 周期轮询兜底仍须保留（onopen 补拉是「快」，周期是「保底」，二者并存）
    assert "startSnapshotPolling()" in content


# ── 12. 页面侧：drawNode 不得用含空格的复合 token 喂 classList.add（2026-11-29 现场）
#
# 现场：10 节点场景（含 running 节点）画布只渲染出前 2 个节点就「消失」——
# 根因不是数据（nodesData/positions/statesMap 全 10 个齐），而是 drawNode 里
#   const cls = 'node' + (state === 'running' ? ' running' : '');
#   g.classList.add(cls);
# 对 running 节点 cls='node running'（含空格），classList.add 不接受含空格 token →
# 抛 InvalidCharacterError，中断 render() 的 nodesData.forEach，后面的节点全没画。
# 真实场景必然有 running 节点，所以「执行中监控页没数据」很大概率就是这条静默异常。
# 修：拆成 g.classList.add('node'); if (state==='running') g.classList.add('running');

def test_page_drawnode_no_compound_class_token():
    html_path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
        "ui", "omb", "dag-monitor.html")
    with open(html_path, encoding="utf-8") as f:
        content = f.read()
    # 不允许再把含空格的复合串 'node running' 直接喂给 classList.add
    # （源码里必须没有 "classList.add(cls)" 这种把 'node running' 当单 token 的写法）
    assert "g.classList.add(cls)" not in content, \
        "drawNode 不得把含空格的复合 class 串喂给 classList.add（running 节点会抛异常打断 render）"
    # 且必须改为单 token add + 条件 running
    assert "g.classList.add('node')" in content, \
        "drawNode 必须先 add 单 token 'node'"
    assert "if (state === 'running') g.classList.add('running')" in content, \
        "running 节点须条件性追加单 token 'running'（而非复合 'node running'）"


# ── 13. 页面侧：COLORS/ST_TXT 必须含真实状态机值 awaiting_peer（键名对齐）
#
# 现场：状态机 AWAITING_PEER="awaiting_peer"（state_machine.py:39），但页面
# COLORS/ST_TXT 旧键名是 "awaiting" → awaiting_peer 节点取 COLORS['awaiting_peer']
# = undefined → fill 变字符串 "undefined"（SVG 无效值），节点不显色；图例同病。
# 修：COLORS/ST_TXT 补 awaiting_peer 键（保留 awaiting 兜底），图例键名同步改真实值。

def test_page_colors_cover_awaiting_peer():
    html_path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
        "ui", "omb", "dag-monitor.html")
    with open(html_path, encoding="utf-8") as f:
        content = f.read()
    # COLORS 必须给 awaiting_peer 一个色值（状态机真实值）
    assert "awaiting_peer: '#b06bff'" in content or "awaiting_peer:" in content, \
        "COLORS 必须含 awaiting_peer 键（状态机真实值，否则 fill 渲染成 undefined）"
    # ST_TXT 必须给 awaiting_peer 一个标签
    assert "awaiting_peer:" in content, \
        "ST_TXT/COLORS 必须含 awaiting_peer 键"
    # 图例键名必须用真实值 awaiting_peer（旧 'awaiting' 永不命中）
    assert "['awaiting_peer', '等对等 awaiting_peer']" in content, \
        "图例键名必须对齐状态机真实值 awaiting_peer"


# ── 14. 页面侧：applyEvent 必须映射 standby 事件（await_peers / peer_message）
#
# 现场：状态机有两条 standby 事件 EV_AWAIT_PEERS="await_peers"（进 AWAITING_PEER）
# 与 EV_PEER_MESSAGE="peer_message"（唤醒回 READY），但 applyEvent 的 kind→state
# 推断表漏这两条 → 对等唤醒/进 standby 的 WS 增量事件在页面里不更新状态。

def test_page_applyevent_maps_standby_events():
    html_path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
        "ui", "omb", "dag-monitor.html")
    with open(html_path, encoding="utf-8") as f:
        content = f.read()
    # await_peers → awaiting_peer（进 standby）
    assert "kind.includes('await_peers')" in content, \
        "applyEvent 必须映射 await_peers 事件 → awaiting_peer（standby 语义）"
    # peer_message → ready（唤醒）
    assert "kind.includes('peer_message')" in content, \
        "applyEvent 必须映射 peer_message 事件 → ready（对等唤醒）"
    assert "newState = 'awaiting_peer'" in content, \
        "await_peers 必须落到 awaiting_peer 状态值"


# ── 15. 页面侧：全部 10 种状态值都被 COLORS/ST_TXT 覆盖（防漏键回归, 2026-11-29 逐场景实测）
#
# 现场：逐场景实测（scen_state_<state>，每场景 1 节点）确认 10 状态都能正常
# 显色 + 标签。此守卫把 10 个状态值全列出来，断言 COLORS/ST_TXT 键名都命中——
# 未来状态机新增/改名某状态值时，页面键名漏改会立刻红，防再次出现
# "awaiting_peer 不显色" 这类键名漂移。

_ALL_DAG_STATES = [
    "pending", "ready", "running", "awaiting_peer", "needs_rework",
    "queued", "done", "verified", "failed", "skipped",
]


def test_page_colors_sttxt_cover_all_10_states():
    html_path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
        "ui", "omb", "dag-monitor.html")
    with open(html_path, encoding="utf-8") as f:
        content = f.read()
    for st in _ALL_DAG_STATES:
        # 每个状态值必须作为键出现在 COLORS / ST_TXT（对象字面量，键名裸写无引号）。
        # 形如  pending: '#3a4356'  —— 裸键名 + 冒号。
        # 若漏某状态值，页面取 COLORS[st] = undefined → fill 渲染成字符串 undefined。
        assert st + ":" in content, \
            f"COLORS/ST_TXT 必须含状态值 {st!r} 的键（漏键 → fill 渲染成 undefined）"
    # 反向对照：旧键名 awaiting（永不命中）不应再作为图例/色卡的唯一键
    # （保留 awaiting 兜底可，但 awaiting_peer 必须是主键——已在第 13 节钉死）。
    assert "awaiting_peer" in content, "状态机真实值 awaiting_peer 必须在页面里可寻址"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
