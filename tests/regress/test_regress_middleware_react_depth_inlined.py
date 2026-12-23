"""回归守卫: ReActDepthMiddleware 内联进 run_react 循环 (2026-10-05 T3.6)

根因: ReActDepthMiddleware 纯计数/检查，作为独立中间件增加一层洋葱，
逻辑可直接内联进主循环，减少中间件数量。

修复: 删除 ReActDepthMiddleware，在 run_react 每轮结束时直接：
  1. ctx.react_depth += 1
  2. 深度检查: if ctx.react_depth > max(30, ctx.max_iterations): interrupt
  3. 连续失败追踪: 更新 ctx.consecutive_failures
"""

import core.multi_agent_v2.agents.react_core as rc
import core.multi_agent_v2.agents.middlewares as mw_mod


class TestInlinedReActDepth:
    """确保 ReActDepth 逻辑已内联且中间件已删除"""

    def test_react_depth_middleware_not_in_chain(self):
        """ReActDepthMiddleware 不再出现在默认链"""
        c = rc.build_default_chain()
        names = [type(m).__name__ for m in c._middlewares]
        assert "ReActDepthMiddleware" not in names, \
            f"ReActDepthMiddleware 应已内联删除，不应在链中: {names}"

    def test_react_depth_middleware_class_still_exists_for_imports(self):
        """ReActDepthMiddleware 类保留（兼容现有 import），但不再上链"""
        # 类本身不删除，避免导入报错；但 build_default_chain 不再 add 它
        assert hasattr(mw_mod, "ReActDepthMiddleware"), "类保留供兼容"

    def test_run_react_has_inlined_depth_check(self):
        """run_react 源码包含内联的深度检查与失败追踪"""
        src = open(rc.__file__, encoding="utf-8").read()
        # 验证内联逻辑关键字
        # 2026-11-18 方案 A 语义迁移: 深度闸上限从 max(30, max_iterations) 抬到
        # max(30, max_iterations + _GOAL_ROUND_MAX_EXTENSION) —— goal-round 续轮
        # 有界续跑时不能在第 51 轮就被旧深度闸掐死。断言跟着语义迁移，不是删除。
        assert ("max_depth = max(30, ctx.max_iterations + _GOAL_ROUND_MAX_EXTENSION)"
                in src), "应内联深度检查 (MAX_DEPTH=30 + 有界续轮额度)"
        assert "if ctx.react_depth > max_depth:" in src, \
            "应内联中断判断"
        assert "ctx.consecutive_failures[name] = ctx.consecutive_failures.get(name, 0) + 1" in src, \
            "应内联连续失败追踪"
        assert "ctx.consecutive_failures[name] = 0" in src, \
            "应内联成功时重置失败计数"