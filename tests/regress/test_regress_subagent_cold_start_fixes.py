"""子代理冷启动 3 修 + W4c (2026-10-11) 回归守卫。

根因 (10-11 逼压缩/实跑日志暴露):
  子代理"一开始就失败"三段咬合:
  ① 第 0 轮内 idle 看门狗无效 — ctx._last_activity_ts 只在 run_react 入口 (L2347)
     初始化, 轮末兜底 getattr(ctx,'_last_activity_ts',time.monotonic()) 每次现取当前时刻
     → 第 0 轮 _idle_for 恒≈0, 看门狗全程不计时, 只有 W1 首调 60s stall 兜底。
  ② 429 退避被 stall 计时吃掉 — llm_backend._429_sleep 在 chat_stream_compat 内部阻塞,
     被 react_core.py:1436 wait_for(task, 60s) 包着一起倒计时, 退避+等待 >60s 就
     fail-fast 误杀 "在等 429"。
  ③ 子代理起步 LLM 原地打转 — 反复读第一个文件 (≥5 次) 不前进, 撞 middlewares.py
     Layer 6a "5/6 次无写入" 循环检测硬杀, 还没读到第二个文件就被断。
  W4c (10-08 工单漏做): 任务原文每轮复述进 system prompt — 清单类任务每轮吃 1600 字
  context + 强化错拼写。

修复 (本 commit):
  修 1 react_core.py:1452-1458 — create_task 前刷新 ctx._last_activity_ts
       (LLM 调用发出即算"在动", 轮末 idle 看门狗从第 0 轮起有效)。
  修 2 react_core.py:1469-1483 — 子代理首调 stall 时 _llm_timeout 加全局 429
       冷却剩余时间 (min(N, 60s)), 退避期不算无活动。
  修 3 spawn.py — full_task 追加"起步规则"硬指令 (先读第一个文件, 读完再读下一个,
       禁止反复读同一文件), 与 Layer 6a 降级形成双保险。
  W4c react_core.py:1210-1255 — task_goal 仅第 0 轮注入全文, 后续轮换
       "目标前 200 字 + TaskProgress 已完成进展", 不再每轮复述原文。

守卫点 (结构断言, 永不删):
  - react_core.py: LLM 调用前刷活动戳 (create_task 前 _last_activity_ts)
  - react_core.py: 首调 stall 时 _llm_timeout 引用 global_429_cooldown_until
  - spawn.py: full_task 含 "起步规则" 指令
  - react_core.py: task_goal 分支 — 第 0 轮注入全文 / 后续轮注入进展摘要
"""
import inspect

import core.multi_agent_v2.agents.react_core as react_core_mod
from core.multi_agent_v2.agents.subagent import spawn as spawn_mod


class TestColdStartActivityStamp:
    """修 1: LLM 调用发出即刷新子代理活动戳。"""

    def test_react_core_refreshes_activity_before_llm_call(self):
        src = inspect.getsource(react_core_mod)
        # 子代理路径在 create_task(chat_stream_compat) 前刷活动戳。
        # 2026-11-15 (P1) 语义迁移: 刷新动作统一走 `_touch_agent_activity(ctx)`
        # —— 它在 `ctx._last_activity_ts` 之外还刷 spawn 侧 `activity_ref`
        # （子代理 stall 看门狗的数据源）；旧的裸赋值只刷 ctx，看门狗看不到产出。
        # 断言保留原意（"LLM 调用前必须刷新"），两种写法都算通过。
        _blk = src[
            src.find("修 1 (2026-10-11)"):
            src.find("task = asyncio.create_task(router.chat_stream_compat")
        ]
        assert _blk, "修 1 段落缺失 — 无法定位 LLM 调用前的活动戳刷新点"
        assert (
            "_touch_agent_activity(ctx)" in _blk
            or "ctx._last_activity_ts = time.monotonic()" in _blk
        ), "create_task 前未刷新子代理活动戳 — 修 1 丢失"
        # 刷新是在日志打点之后、create_task 之前（源码顺序）
        assert _blk.find("_first_llm_logged") < _blk.find("_touch_agent_activity(ctx)") \
            or "_touch_agent_activity(ctx)" not in _blk

    def test_activity_stamp_is_subagent_gated(self):
        """刷新仅对子代理生效 (主代理不受影响)。"""
        src = inspect.getsource(react_core_mod)
        _block = src[src.find("修 1"):src.find("task = asyncio.create_task")]
        assert '_is_subagent' in _block, "修 1 未做子代理门控"


class Test429StallExempt:
    """修 2: 429 退避期豁免首调 stall 计时。"""

    def test_react_core_stall_timeout_includes_429_cooldown(self):
        src = inspect.getsource(react_core_mod)
        assert "global_429_cooldown_until" in src, "修 2 未引用 429 冷却剩余时间"
        # stall 超时 = 60s + min(429 剩余, 60s)
        assert "min(_429_remaining, 60.0)" in src or "min(_429_remaining, 60)" in src

    def test_429_exempt_is_subagent_first_call_only(self):
        """429 豁免只在子代理首调 stall 路径, 不误伤主代理。"""
        src = inspect.getsource(react_core_mod)
        _idx_stall = src.find("_subagent_first_call_stall")
        _idx_429 = src.find("global_429_cooldown_until")
        assert _idx_stall != -1 and _idx_429 != -1
        assert _idx_429 > _idx_stall, "429 豁免未在 _subagent_first_call_stall 分支内"


class TestStartupInstruction:
    """修 3: 子代理起步硬指令注入 full_task。"""

    def test_spawn_full_task_includes_startup_rule(self):
        src = inspect.getsource(spawn_mod)
        assert "起步规则" in src, "修 3 未在 spawn.py full_task 注入起步规则"
        assert "禁止反复读同一文件" in src

    def test_startup_rule_is_before_task_description(self):
        """起步规则在 task_description 拼接前注入 (LLM 先看到规则再看到任务)。"""
        src = inspect.getsource(spawn_mod)
        _idx_rule = src.find("起步规则")
        _idx_task = src.find("## Task from Main Agent")
        assert _idx_rule != -1 and _idx_task != -1
        assert _idx_rule < _idx_task, "起步规则必须在 task_description 之前注入"


class TestTaskGoalRoundZeroOnly:
    """W4c: task_goal 仅第 0 轮注入全文, 后续轮换进展摘要。"""

    def test_react_core_task_goal_has_round_zero_branch(self):
        src = inspect.getsource(react_core_mod)
        assert "react_depth == 0" in src, "W4c 未做第 0 轮分支"

    def test_react_core_task_goal_continued_block(self):
        """后续轮用 task_goal_continued 块 (目标 200 字 + 进展), 不复述原文。"""
        src = inspect.getsource(react_core_mod)
        assert "task_goal_continued" in src, "W4c 后续轮块缺失"
        assert "【已完成进展】" in src

    def test_react_core_round_zero_full_injection(self):
        """第 0 轮注入完整任务目标 (截 1600)。"""
        src = inspect.getsource(react_core_mod)
        assert "_goal_pin[:1600]" in src, "第 0 轮全文注入截断丢失"
