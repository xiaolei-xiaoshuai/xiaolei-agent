"""回归守卫: build_default_chain 内部调用 build_configured_chain (2026-10-05 T3.4)

根因: 双构建器 build_default_chain / build_configured_chain 维护两份中间件顺序，
极易造成不一致（如 CompactionMiddleware 仅在 default 里，configured 缺参数）。

修复: build_default_chain 简化为 build_configured_chain() 的别名，
单一可配置构建器为权威来源。
"""

import core.multi_agent_v2.agents.react_core as rc


class TestSingleBuilder:
    """确保只有一个权威构建器"""

    def test_build_default_chain_is_wrapper(self):
        """build_default_chain 内部调用 build_configured_chain"""
        src = open(rc.__file__, encoding="utf-8").read()
        # 验证 build_default_chain 只有一行：return build_configured_chain()
        lines = [l.strip() for l in src.split("\n") if l.strip().startswith("def build_default_chain")]
        assert len(lines) == 1, "应只有一个 build_default_chain 定义"

        # 检查实现是否为简单包装
        idx = src.find("def build_default_chain")
        impl = src[idx:idx+200]
        assert "return build_configured_chain()" in impl, \
            "build_default_chain 应直接调用 build_configured_chain()"

    def test_both_chains_have_same_middleware_count(self):
        """两个构建器产出的链中间件数量一致"""
        c1 = rc.build_default_chain()
        c2 = rc.build_configured_chain()
        assert len(c1._middlewares) == len(c2._middlewares), \
            f"default={len(c1._middlewares)} vs configured={len(c2._middlewares)}"
        # 2026-10-20: 11 → 12，新增 ParallelBatchingMiddleware（探查合批引导）。
        # 2026-11-06: 12 → 13，新增 DecisionPointMiddleware（决策点方案选择指令注入,
        # 工具连续失败 ≥2 → 要求 LLM 给编号方案让用户挑; 见
        # tests/regress/test_regress_decision_point_option_popup.py）。
        # 2026-11-30: 13 → 12，移除 TruncationMiddleware（按条数机械压缩、丢坐标结构，
        # ARC-14 根因；压缩统一走 CompactionMiddleware/ContextBudgetManager V2）。
        # 计数仍保留（防"两边各加一个但顺序/数量漂移"），语义变更处已注明。
        assert len(c1._middlewares) == 12, f"应有 12 个中间件（移除老截断后），实际 {len(c1._middlewares)}"

    def test_compaction_middleware_in_configured_chain(self):
        """build_configured_chain 包含 CompactionMiddleware (参数 compaction=True 默认)"""
        c = rc.build_configured_chain()
        names = [type(m).__name__ for m in c._middlewares]
        assert "CompactionMiddleware" in names, \
            f"configured chain 应含 CompactionMiddleware，实际: {names}"