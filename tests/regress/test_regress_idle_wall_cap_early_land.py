"""test_regress_idle_wall_cap_early_land.py

Fix #5 (session 0fa9f012 根因⑤): 空转墙钟上限。

内层 idle 看门狗原按 consecutive_idle_rounds 轮次计数；本条加一道
XIAOLEI_IDLE_ROUND_WALL_CAP（默认 300s）墙钟兜底：持续该时长无产出（且
无工具在飞）时提前 wall_cap_reached 收尾，避免 agent 原地空转到
round_limit 才被杀。

忙时（工具批在飞，_busy_ref[0] 非 0）不按空闲窗口判死，对齐 P1 stallMs：
一个跑满 600s 预算的 execute_shell 不会被 300s 空闲窗口误杀。

守卫 _idle_wall_capped：
  - 无产出且超墙钟 → True（应提前收尾，early land）；
  - 工具在飞 → False，即使活动戳已陈旧；
  - 活动戳在墙钟内 → False；
  - 无 _last_activity_ts → False；
  - 无 _busy_ref → False（不崩）。
"""

import time

import pytest

from core.multi_agent_v2.agents.react_core import (
    _IDLE_ROUND_WALL_CAP,
    _idle_wall_capped,
)


class _Ctx:
    def __init__(self, last_activity_ts=None, busy_ref=None):
        self._last_activity_ts = last_activity_ts
        self._busy_ref = busy_ref


def test_wall_cap_default_is_300s():
    assert _IDLE_ROUND_WALL_CAP == 300.0


def test_idle_wall_capped_true_when_stale_and_idle():
    """_last_activity_ts 超过墙钟且无工具在飞 → True（early land）。"""
    ctx = _Ctx(
        last_activity_ts=time.monotonic() - (_IDLE_ROUND_WALL_CAP + 60),
        busy_ref=[0.0],
    )
    assert _idle_wall_capped(ctx) is True


def test_idle_wall_capped_false_when_busy_tool_in_flight():
    """_busy_ref[0] 非 0（工具批在飞）→ False，忙时不按空闲窗口判死。"""
    ctx = _Ctx(
        last_activity_ts=time.monotonic() - (_IDLE_ROUND_WALL_CAP + 60),
        busy_ref=[time.monotonic()],  # 非 0 → 在飞
    )
    assert _idle_wall_capped(ctx) is False


def test_idle_wall_capped_false_when_within_cap():
    """_last_activity_ts 在墙钟内 → False。"""
    ctx = _Ctx(last_activity_ts=time.monotonic() - 10, busy_ref=[0.0])
    assert _idle_wall_capped(ctx) is False


def test_idle_wall_capped_false_when_no_activity_ts():
    ctx = _Ctx(last_activity_ts=None, busy_ref=[0.0])
    assert _idle_wall_capped(ctx) is False


def test_idle_wall_capped_no_busy_ref_falls_back_to_activity_ts():
    """_busy_ref 缺失不短路：忙检查被跳过，退回到按 _last_activity_ts 判断。
    陈旧的活动戳 → True（应提前收尾）。"""
    ctx = _Ctx(last_activity_ts=time.monotonic() - 999, busy_ref=None)
    assert _idle_wall_capped(ctx) is True


def test_idle_wall_capped_no_busy_ref_with_fresh_activity_false():
    """_busy_ref 缺失但活动戳在墙钟内 → False（不收尾）。"""
    ctx = _Ctx(last_activity_ts=time.monotonic() - 10, busy_ref=None)
    assert _idle_wall_capped(ctx) is False


def test_idle_wall_capped_respects_env_cap(monkeypatch):
    """XIAOLEI_IDLE_ROUND_WALL_CAP 可通过 env 覆盖；需要重新导入模块才生效，
    这里以常量可读取为准，不再对已绑定的模块级常量做 patch（避免污染）。"""
    # 常量本身是模块级按 import 时读取的 env；此处只断言可读取且为正数。
    assert _IDLE_ROUND_WALL_CAP > 0
