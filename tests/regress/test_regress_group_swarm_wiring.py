"""回归守卫: 群 swarm 编排「接线 + 协作标记」（BOT 大圈 T6-W）。

来源: 2026-11-01 计划「T6-W swarm 接线小任务」（T6 合入后协调方派；
任务书 = 端点注册 + env 门控 + no_relay 协作标记 + 命题收尾自动触发）。
T6 本体（core/group/swarm.py 拓扑/黑板/verifier 门）以 T6 守卫
``test_regress_group_swarm_gate.py`` 为准，本文件只守「接线面」：

  1. 端点 env 两态：XIAOLEI_GROUP_SWARM 未开 → 403（入口不可达，同 T6 模块内
     开关同源）；=1 → 放行（fake run_swarm 打点，不跑真子代理）；
  2. 缺 topic → 400（SwarmNoTopicError 语义，T4/T6 口径一致）；
  3. no_relay 协作标记：swarm worker/synthesizer 写回群流的行
     （meta.no_relay / mode=swarm_blocked|swarm_synth / from_sid=
     GROUP_SYNTHESIZER 哨兵）不参与 T4 relay 接力（解析器根本不会被调）；
     普通 bot 行照旧进接力（对照不回归）；
  4. 命题收尾自动触发：群带 topic 且 lead 回复收尾（wake 写回路径 +
     results 端点路径）→ 自动 run_swarm（workers=群成员、verifier=lead）；
     非 lead 收尾 / 无 topic / env 未开 一律不触发；
  5. 触发失败不阻断：run_swarm 抛异常只打 INFO，主写回流程不受影响，
     且 gid 在飞去重锁被释放（可再触发）。

红线（不许回退）:
  - 不改 core/group/swarm.py 内部拓扑（语义以 T6 守卫为准）；
  - 自动 swarm 永不挡群写回/接力主流程（后台线程 + INFO-on-failure）。

风格: fake run_swarm / fake relay analyzer 注入（同 T6 守卫 fake runner 口径），
_hermetic_environment 自动 hermetic（群 store 落临时目录）。
"""
import asyncio
import threading
import time

import pytest
from fastapi import HTTPException

from core.group import delivery as group_delivery
from core.group import store as group_store
from core.group import swarm as group_swarm
from api.routes import group as group_api
from api.routes import swarm as swarm_api


# ═══════════════════════════════════════════════════════════════════
# 夹具
# ═══════════════════════════════════════════════════════════════════

@pytest.fixture
def gid():
    row = group_store.create_group(
        "swarm 接线群", ["s-lead", "s-b"], lead_sid="s-lead", topic="排查登录 500",
    )
    return row["gid"]


@pytest.fixture
def gid_no_topic():
    row = group_store.create_group("无命题群", ["s-a", "s-b"], lead_sid="s-a")
    return row["gid"]


class _SwarmSpy:
    """fake run_swarm：记录实参 + 信号，不跑真子代理。"""

    def __init__(self, monkeypatch, raise_exc=None):
        self.calls = []
        self.done = threading.Event()
        self.raise_exc = raise_exc
        monkeypatch.setattr(group_swarm, "run_swarm", self)

    def __call__(self, gid, topic, workers, verifier_sid, *,
                 idempotency_key=None, runner=None, timeout_s=None):
        self.calls.append((gid, topic, list(workers), verifier_sid, idempotency_key))
        try:
            if self.raise_exc:
                raise self.raise_exc
        finally:
            self.done.set()
        return {"ok": True, "gate": "pass", "missing": []}


# ═══════════════════════════════════════════════════════════════════
# 1/2. 端点 env 两态 + 缺 topic 400
# ═══════════════════════════════════════════════════════════════════

def test_swarm_endpoint_403_when_env_disabled(monkeypatch, gid):
    monkeypatch.delenv(group_swarm.ENV_GROUP_SWARM, raising=False)
    with pytest.raises(HTTPException) as e:
        swarm_api.post_swarm(
            gid, swarm_api.SwarmReq(workers=["s-lead"], verifier_sid="s-lead"))
    assert e.value.status_code == 403


def test_swarm_endpoint_env_on_passes_with_topic(monkeypatch, gid):
    monkeypatch.setenv(group_swarm.ENV_GROUP_SWARM, "1")
    spy = _SwarmSpy(monkeypatch)
    res = swarm_api.post_swarm(
        gid, swarm_api.SwarmReq(workers=["s-lead", "s-b"],
                                verifier_sid="s-lead",
                                idempotency_key="k1"))
    assert spy.calls == [(gid, None, ["s-lead", "s-b"], "s-lead", "k1")]
    assert res["gate"] == "pass"


def test_swarm_endpoint_400_when_group_has_no_topic(monkeypatch, gid_no_topic):
    monkeypatch.setenv(group_swarm.ENV_GROUP_SWARM, "1")
    # 真 run_swarm：env 放行后 _require_topic 先炸（不跑子代理）
    with pytest.raises(HTTPException) as e:
        swarm_api.post_swarm(
            gid_no_topic,
            swarm_api.SwarmReq(workers=["s-a"], verifier_sid="s-a"))
    assert e.value.status_code == 400


def test_swarm_endpoint_404_when_group_missing(monkeypatch):
    monkeypatch.setenv(group_swarm.ENV_GROUP_SWARM, "1")
    with pytest.raises(HTTPException) as e:
        swarm_api.post_swarm(
            "gid-nope",
            swarm_api.SwarmReq(workers=["s-a"], verifier_sid="s-a"))
    assert e.value.status_code == 404


# ═══════════════════════════════════════════════════════════════════
# 3. no_relay 协作标记：swarm 写回行不進 T4 接力
# ═══════════════════════════════════════════════════════════════════

def test_no_relay_meta_row_not_relayed(monkeypatch, gid):
    called = []
    monkeypatch.setattr(
        group_delivery, "_relay_analyzer",
        lambda g, s, row, *a, **k: called.append(row))
    row = group_store.add_message(
        gid, role="bot", text="@s-b 请接力", from_sid="s-lead",
        meta={"no_relay": True})
    group_delivery._try_relay(gid, "s-lead", row)
    assert called == []


@pytest.mark.parametrize("mode", ["swarm_blocked", "swarm_synth"])
def test_swarm_mode_rows_not_relayed(monkeypatch, gid, mode):
    called = []
    monkeypatch.setattr(
        group_delivery, "_relay_analyzer",
        lambda g, s, row, *a, **k: called.append(row))
    row = group_store.add_message(
        gid, role="bot", text="@s-b 综合结论（正文带 @）",
        from_sid=group_store.GROUP_SYNTHESIZER, mode=mode)
    group_delivery._try_relay(gid, group_store.GROUP_SYNTHESIZER, row)
    assert called == []


def test_synth_sentinel_sender_not_relayed_even_without_mode(monkeypatch, gid):
    """from_sid = GROUP_SYNTHESIZER 哨兵本身即 no_relay（双保险一条路）。"""
    called = []
    monkeypatch.setattr(
        group_delivery, "_relay_analyzer",
        lambda g, s, row, *a, **k: called.append(row))
    row = group_store.add_message(
        gid, role="bot", text="@s-b 结论", from_sid=group_store.GROUP_SYNTHESIZER)
    group_delivery._try_relay(gid, group_store.GROUP_SYNTHESIZER, row)
    assert called == []


def test_plain_bot_row_still_relayed(monkeypatch, gid):
    """对照：普通 bot 行（无任何标记）照常进接力解析 —— 不误伤 T4。"""
    seen = []
    monkeypatch.setattr(
        group_delivery, "_relay_analyzer",
        lambda g, s, row, *a, **k: seen.append(row) or [])
    row = group_store.add_message(
        gid, role="bot", text="@s-b 补一句", from_sid="s-lead")
    group_delivery._try_relay(gid, "s-lead", row)
    assert seen and seen[0] is row


# ═══════════════════════════════════════════════════════════════════
# 4. 命题收尾自动触发（fake run_swarm 打点）
# ═══════════════════════════════════════════════════════════════════

def test_lead_wrapup_triggers_auto_swarm(monkeypatch, gid):
    monkeypatch.setenv(group_swarm.ENV_GROUP_SWARM, "1")
    spy = _SwarmSpy(monkeypatch)
    group_delivery._maybe_auto_swarm(gid, "s-lead")
    assert spy.done.wait(5)
    assert spy.calls == [(gid, None, ["s-lead", "s-b"], "s-lead", None)]


@pytest.mark.parametrize("sid", ["s-b", "s-stranger"])
def test_non_lead_wrapup_does_not_trigger(monkeypatch, gid, sid):
    monkeypatch.setenv(group_swarm.ENV_GROUP_SWARM, "1")
    spy = _SwarmSpy(monkeypatch)
    group_delivery._maybe_auto_swarm(gid, sid)
    time.sleep(0.3)
    assert spy.calls == []


def test_no_topic_group_does_not_trigger(monkeypatch, gid_no_topic):
    monkeypatch.setenv(group_swarm.ENV_GROUP_SWARM, "1")
    spy = _SwarmSpy(monkeypatch)
    group_delivery._maybe_auto_swarm(gid_no_topic, "s-a")
    time.sleep(0.3)
    assert spy.calls == []


def test_env_disabled_does_not_trigger(monkeypatch, gid):
    monkeypatch.delenv(group_swarm.ENV_GROUP_SWARM, raising=False)
    spy = _SwarmSpy(monkeypatch)
    group_delivery._maybe_auto_swarm(gid, "s-lead")
    time.sleep(0.3)
    assert spy.calls == []


def test_wake_wrapup_path_wires_trigger(monkeypatch, gid):
    """wake 写回收尾路径（_wake_and_write_back）也触发（同一定点，一行判定）。"""
    monkeypatch.setenv(group_swarm.ENV_GROUP_SWARM, "1")
    spy = _SwarmSpy(monkeypatch)

    async def _w(sid, text, user_id):
        return {"success": True, "output": "收尾"}

    monkeypatch.setattr(group_delivery, "_default_wake", _w)
    monkeypatch.setattr(group_delivery, "_drain_queue", lambda sid: None)
    asyncio.run(group_delivery._wake_and_write_back(gid, "s-lead", "命题收尾"))
    assert spy.done.wait(5)
    assert spy.calls[0][0] == gid and spy.calls[0][3] == "s-lead"


def test_results_endpoint_wires_trigger(monkeypatch, gid):
    """results 端点（lead 收尾写回）也触发 —— 双触发点共用同一判定。"""
    monkeypatch.setenv(group_swarm.ENV_GROUP_SWARM, "1")
    spy = _SwarmSpy(monkeypatch)
    group_api.post_group_result(
        gid, group_api.GroupResultReq(sid="s-lead", text="收尾"))
    assert spy.done.wait(5)
    assert spy.calls == [(gid, None, ["s-lead", "s-b"], "s-lead", None)]


# ═══════════════════════════════════════════════════════════════════
# 5. 触发失败不阻断 + 在飞去重锁释放
# ═══════════════════════════════════════════════════════════════════

def test_trigger_failure_is_non_blocking_and_releases_lock(monkeypatch, gid):
    monkeypatch.setenv(group_swarm.ENV_GROUP_SWARM, "1")
    spy = _SwarmSpy(monkeypatch, raise_exc=RuntimeError("swarm 挂了"))
    group_delivery._maybe_auto_swarm(gid, "s-lead")  # 不许抛
    assert spy.done.wait(5)
    assert spy.calls  # 失败也被记录
    # 释放在失败线程的 finally 里，晚于 done 置位 —— 轮询等到真正出在飞集
    released = False
    deadline = time.time() + 5
    while time.time() < deadline:
        with group_delivery._lock:
            released = gid not in group_delivery._auto_swarm_running
        if released:
            break
        time.sleep(0.02)
    assert released
    # 锁已释放 → 可再触发
    spy2 = _SwarmSpy(monkeypatch)
    group_delivery._maybe_auto_swarm(gid, "s-lead")
    assert spy2.done.wait(5)


def test_inflight_gid_not_double_triggered(monkeypatch, gid):
    """同一 gid 在飞时第二个触发点不再起第二轮（wake + results 双路去重）。"""
    monkeypatch.setenv(group_swarm.ENV_GROUP_SWARM, "1")
    release = threading.Event()
    calls = []

    def _slow(*a, **k):
        calls.append(1)
        release.wait(5)
        return {"ok": True, "gate": "pass", "missing": []}

    monkeypatch.setattr(group_swarm, "run_swarm", _slow)
    group_delivery._maybe_auto_swarm(gid, "s-lead")
    time.sleep(0.3)  # 第一轮在飞（_slow 阻塞中）
    group_delivery._maybe_auto_swarm(gid, "s-lead")
    release.set()
    time.sleep(0.3)
    assert len(calls) == 1
