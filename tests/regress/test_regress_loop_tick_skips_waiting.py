"""2026-11-29 外层循环 tick「等待态跳过」回归守卫（现场 0d47ab51 §6 遗留项）。

根因：waiting_for_user（done 仍 False）的 pending 循环被无人值守 tick
（启动续接 / 事件触发，都走 run_loop_once）再驱动 → 撞同一堵墙、再暂停一遍，
白烧一轮 LLM。修法：run_loop_once 见到 pending + exit_reason=waiting_for_user
→ 直接返回 {"ran": False, "reason": "waiting_for_user"}，不打 LLM；用户完成
操作后走 D 组「继续」回复通道或 /goal add 重驱（那两条路不经 run_loop_once，
不受本闸影响）。

门控 XIAOLEI_LOOP_TICK_SKIP_WAITING=0/off → 旧行为（tick 照驱动）。

红线：
  - waiting 态 + 默认 → 跳过且驱动桩未被调用（不烧 LLM）；
  - env=0 → 照驱动（回滚）；
  - 非 waiting 的 pending 循环 → 照驱动（不误跳）；
  - done=True 的循环 → 不跳（没有可驱动的轮）。
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

import cli.handlers.loop_handler as lh


def _lm(*, done=False, exit_reason=None, loop_id="L1"):
    return SimpleNamespace(
        loop_id=loop_id,
        done=done,
        exit_reason=exit_reason,
        iteration=1,
        max_iterations=10,
    )


class TestTickSkipWaiting:
    def test_waiting_loop_skipped_no_driver_call(self, monkeypatch):
        monkeypatch.delenv("XIAOLEI_LOOP_TICK_SKIP_WAITING", raising=False)
        driven = []
        async def fake_driver(cli, lm, run_react_fn, *, single_iteration=False):
            driven.append(lm)
        monkeypatch.setattr(lh, "_run_loop_iterations", fake_driver)

        lm = _lm(exit_reason="waiting_for_user")
        out = asyncio.run(
            lh.run_loop_once(SimpleNamespace(), lm=lm, run_react_fn=lambda d: {})
        )
        assert out == {"ran": False, "reason": "waiting_for_user", "loop_id": "L1"}
        assert driven == []  # 没烧 LLM

    def test_gate_off_drives_anyway(self, monkeypatch):
        monkeypatch.setenv("XIAOLEI_LOOP_TICK_SKIP_WAITING", "0")
        driven = []
        async def fake_driver(cli, lm, run_react_fn, *, single_iteration=False):
            driven.append(lm)
            lm.exit_reason = None
        monkeypatch.setattr(lh, "_run_loop_iterations", fake_driver)

        lm = _lm(exit_reason="waiting_for_user")
        out = asyncio.run(
            lh.run_loop_once(SimpleNamespace(), lm=lm, run_react_fn=lambda d: {})
        )
        assert out["ran"] is True
        assert driven == [lm]  # 回滚：照驱动

    def test_gate_off_variants(self, monkeypatch):
        for v in ("off", "false", "no"):
            monkeypatch.setenv("XIAOLEI_LOOP_TICK_SKIP_WAITING", v)
            assert lh._tick_skip_waiting() is False
        monkeypatch.delenv("XIAOLEI_LOOP_TICK_SKIP_WAITING", raising=False)
        assert lh._tick_skip_waiting() is True
        monkeypatch.setenv("XIAOLEI_LOOP_TICK_SKIP_WAITING", "garbage")
        assert lh._tick_skip_waiting() is True

    def test_non_waiting_pending_drives(self, monkeypatch):
        monkeypatch.delenv("XIAOLEI_LOOP_TICK_SKIP_WAITING", raising=False)
        driven = []
        async def fake_driver(cli, lm, run_react_fn, *, single_iteration=False):
            driven.append(lm)
        monkeypatch.setattr(lh, "_run_loop_iterations", fake_driver)

        for reason in (None, "task_stuck"):
            lm = _lm(exit_reason=reason)
            lm.done = reason == "task_stuck"
            out = asyncio.run(
                lh.run_loop_once(SimpleNamespace(), lm=lm, run_react_fn=lambda d: {})
            )
            assert out["ran"] is True, reason
        assert len(driven) == 2

    def test_waiting_reason_read_tolerates_none(self, monkeypatch):
        # exit_reason=None + done=False（新起循环）→ 不跳，照驱动
        monkeypatch.delenv("XIAOLEI_LOOP_TICK_SKIP_WAITING", raising=False)
        driven = []
        async def fake_driver(cli, lm, run_react_fn, *, single_iteration=False):
            driven.append(lm)
        monkeypatch.setattr(lh, "_run_loop_iterations", fake_driver)
        lm = _lm()
        out = asyncio.run(
            lh.run_loop_once(SimpleNamespace(), lm=lm, run_react_fn=lambda d: {})
        )
        assert out["ran"] is True
        assert driven == [lm]
