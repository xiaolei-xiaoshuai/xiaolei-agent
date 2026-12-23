"""回归守卫: sweep_run_end_qc_nodes L3 兜底重派 (2026-12-04 P1)。

来源: 做/质检失衡与规格逃逸 — 节点质检失败进 standby 架后，repair_peer
唤醒原实例自修。但若实例已过期/溢出/门控关 → claim_standby 返回 None，
旧代码直接放弃 (no_rack)，节点瑕疵被丢弃。

修法 (orchestrator.py sweep_run_end_qc_nodes):
  - repair_peer 返回 None 时不直接放弃，而是从池新购一个 WorkAgent 实例，
    跑「原任务 + 【质检回炉指令（L3 重派）】+ 判词」，结果记入返回列表
    (outcome: repaired / still_failed / error, 带 l3: True);
  - 每个节点最多重派 1 次 (上限 XIAOLEI_REPAIR_MAX_ROUNDS 已在函数顶部截流)。
"""
import asyncio
import uuid

import pytest

import core.multi_agent_v2.orchestration.orchestrator as orch


class _AR:
    def __init__(self, success, output="", error="", diagnostic="",
                 exit_reason="", metadata=None):
        self.success = success
        self.output = output
        self.error = error
        self.diagnostic = diagnostic
        self.exit_reason = exit_reason
        self.execution_time = 0.1
        self.metadata = metadata or {}


class _L3Fake:
    """L3 重派的新实例 execute 替身：按 outcome 定成败。"""
    def __init__(self, agent_id, outcome="success", sleep_s=0.0):
        self.agent_id = agent_id
        self.agent_name = "l3_worker"
        self._pool_original_id = agent_id
        self._pool_original_name = "l3_worker"
        self.reset_called = 0
        self.calls = []
        self.outcome = outcome
        self.sleep_s = sleep_s

    async def execute(self, task):
        self.calls.append(task.description)
        if self.sleep_s:
            await asyncio.sleep(self.sleep_s)
            raise RuntimeError("拖到超时")
        if self.outcome == "success":
            return _AR(True, output="已按判词修好")
        if self.outcome == "fail":
            return _AR(False, error="仍未通过", diagnostic="仍未通过",
                       exit_reason="quality_check_failed")
        raise RuntimeError("execute 抛异常")

    def reset(self):
        self.reset_called += 1


def _sid(prefix="ex_l3"):
    return f"{prefix}_{uuid.uuid4().hex[:8]}"


@pytest.fixture
def fresh_pool(monkeypatch):
    monkeypatch.setattr(orch, "_agent_pool", orch.AgentPool(size=1))
    monkeypatch.setenv("XIAOLEI_AGENT_STANDBY", "on")
    monkeypatch.setenv("XIAOLEI_MIN_AGENT_TIMEOUT", "0")
    monkeypatch.setenv("XIAOLEI_REPAIR_MAX_ROUNDS", "6")
    return orch._agent_pool


def _install_l3_agent(monkeypatch, fake):
    """把 _agent_pool.acquire 换成返回 fake，release 为无操作（被 await，需 async）。"""
    async def _acquire(label=""):
        return fake

    async def _release(*a, **k):
        return None

    monkeypatch.setattr(orch._agent_pool, "acquire", _acquire)
    monkeypatch.setattr(orch._agent_pool, "release", _release)


class TestL3Redispatch:
    """repair_peer 为 None (不在架) → L3 重派新实例。"""

    def test_l3_success_marks_repaired(self, fresh_pool, monkeypatch):
        pool = fresh_pool
        sid = _sid()
        # 不进架 → repair_peer 返回 None → 走 L3
        fake = _L3Fake(_sid(), outcome="success")
        _install_l3_agent(monkeypatch, fake)

        nodes = [{"sid": sid, "label": "lbl0", "prompt": "原任务：写部署说明",
                  "diagnostic": "质检未通过: 正文没有实质内容"}]
        out = asyncio.run(orch.sweep_run_end_qc_nodes(nodes))

        assert len(out) == 1
        assert out[0]["outcome"] == "repaired", out
        assert out[0].get("l3") is True, "必须标记 l3 重派"
        assert len(fake.calls) == 1, "新实例必须执行一次"
        p = fake.calls[0]
        assert "【质检回炉指令（L3 重派）】" in p
        assert "正文没有实质内容" in p, "判词必须随 L3 一起送给新实例"
        assert "不要从头重做" in p, "L3 指令必须含不从头重做约束"

    def test_l3_fail_marks_still_failed(self, fresh_pool, monkeypatch):
        pool = fresh_pool
        sid = _sid()
        fake = _L3Fake(_sid(), outcome="fail")
        _install_l3_agent(monkeypatch, fake)

        nodes = [{"sid": sid, "label": "lbl0", "prompt": "原任务",
                  "diagnostic": "质检未通过: x"}]
        out = asyncio.run(orch.sweep_run_end_qc_nodes(nodes))

        assert out[0]["outcome"] == "still_failed", out
        assert out[0].get("l3") is True

    def test_l3_exception_marks_error(self, fresh_pool, monkeypatch):
        pool = fresh_pool
        sid = _sid()
        fake = _L3Fake(_sid(), outcome="exc")
        _install_l3_agent(monkeypatch, fake)

        nodes = [{"sid": sid, "label": "lbl0", "prompt": "原任务",
                  "diagnostic": "质检未通过: x"}]
        out = asyncio.run(orch.sweep_run_end_qc_nodes(nodes))

        assert out[0]["outcome"] == "error", out
        assert out[0].get("l3") is True

    def test_l3_acquire_exception_marks_error(self, fresh_pool, monkeypatch):
        """pool.acquire 抛异常 → error，不外抛。"""
        pool = fresh_pool
        sid = _sid()

        async def _boom(label=""):
            raise RuntimeError("池耗尽")
        monkeypatch.setattr(orch._agent_pool, "acquire", _boom)
        monkeypatch.setattr(orch._agent_pool, "release", lambda *a, **k: None)

        nodes = [{"sid": sid, "label": "lbl0", "prompt": "原任务",
                  "diagnostic": "质检未通过: x"}]
        out = asyncio.run(orch.sweep_run_end_qc_nodes(nodes))

        assert out[0]["outcome"] == "error", out
        assert out[0].get("l3") is True

    def test_still_in_rack_does_not_l3(self, fresh_pool, monkeypatch):
        """实例还在架 → repair_peer 走 L1 唤醒，不落 L3 (l3 字段缺失/False)。"""
        pool = fresh_pool
        sid = _sid()
        from tests.regress.test_regress_rack_wake_repair_peer import _RackFake  # noqa: E402
        fake = _RackFake(sid, verdict="判词")
        pool.release(fake, standby=True, label="rack_lbl")

        nodes = [{"sid": sid, "label": "lbl0", "prompt": "原任务",
                  "diagnostic": "质检未通过: 判词"}]
        out = asyncio.run(orch.sweep_run_end_qc_nodes(nodes))

        assert out[0]["outcome"] == "repaired", out
        assert out[0].get("l3") is not True, "在架唤醒不应走 L3"
