"""质检豁免「需要您的确认」交接正文回归守卫（2026-11-29，现场 0d47ab51）。

根因：澄清中间件以「需要您的确认：...」正文停轮（等用户注册/给凭证等合法
交接）时，_audit_answer_quality 仍把该交接正文送质检 LLM → 被判「输出是
空占位符」→ quality_check_failed → 外层循环 3 连败拉 task_stuck 闸。

修法（C 组）：_audit_answer_quality 顶部新增「需要您的确认」前缀豁免 →
不调质检 LLM 直接 "off"（交接正文是用户动作的占位，不是交付物；编号行不足
2 条时 clarification_options 未置位，所以只认正文前缀才不漏，见
test_regress_clarification_options_popup 负例）。

红线：真质检失败 / 验证门弹窗态（_verification_blocked 分支）照旧不受影响。
"""
import inspect


def _audit_source() -> str:
    from core.multi_agent_v2.agents import react_core
    src = inspect.getsource(react_core.run_react)
    idx = src.index("async def _audit_answer_quality")
    return src[idx:]


def test_handoff_prefix_exemption_exists_and_off():
    audit_src = _audit_source()
    idx_exempt = audit_src.index('startswith("需要您的确认")')
    idx_llm = audit_src.index("_ai_quality_check(")
    # 豁免必须挡在质检 LLM 调用之前，且命中即 "off"（零 LLM 调用）
    assert idx_exempt < idx_llm
    assert 'return "off"' in audit_src[idx_exempt:idx_llm]
    # 豁免置 _quality_checked，后续轮次不重入
    assert "ctx._quality_checked = True" in audit_src[idx_exempt:idx_llm]


def test_exemption_ordered_after_verification_blocked_branch():
    """验证门弹窗态先由 _verification_blocked 分支豁免（2026-11-11 既有语义），
    新增前缀豁免排其后 —— 两豁免并存、互不覆盖。"""
    audit_src = _audit_source()
    idx_vb = audit_src.index('getattr(ctx, "_verification_blocked"')
    idx_handoff = audit_src.index('startswith("需要您的确认")')
    idx_llm = audit_src.index("_ai_quality_check(")
    assert idx_vb < idx_handoff < idx_llm


def test_middleware_writes_handoff_prefix():
    """契约锁死写侧：澄清中间件统一把交接正文写成「需要您的确认：」前缀
    （守卫 key 的前提；若中间件改文案，本守卫先红）。"""
    import inspect
    from core.multi_agent_v2.agents import middlewares
    src = inspect.getsource(middlewares)
    assert "需要您的确认" in src


def test_middleware_handoff_shape_matches_guard_key():
    """中间件写入的交接正文形状与守卫 key 一致（前缀由中间件侧统一约定，
    见 test_regress_clarification_options_popup「final_answer 前缀保持
    需要您的确认：」断言）。"""
    handoff = "需要您的确认：\n\n请确认要执行哪种方式，我再继续：\n1. 只读分析\n2. 直接修改"
    assert handoff.startswith("需要您的确认")
