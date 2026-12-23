# tests/regress/test_regress_contract_failover_redispatch.py
"""修① 回归守卫: 契约/验证类失败进重派白名单 + 定向指令 + 独立预算 + 早停 (2026-11-04)。

根因 (P0-1, 11-03 chess_architext 现场): 重派白名单只认 llm_*/agent_timeout 四条,
「可修复类」exit (completion_contract_unmet / verification_* / data_reference_missing /
required_file_missing / no_progress …) 全不在 → 单节点「没落盘/验证没过/零产出」
不重派, 直接拖垮整条 DAG。

修法 (对照 Claude Code stall 自动重启 + 三分诊断, 但契约类重派是自定语义):
  - _CONTRACT_FAILOVER_REASONS 8 条进白名单;
  - 独立预算 XIAOLEI_AGENT_CONTRACT_FAILOVER_MAX (默认 1, 0=关), 不与 LLM 3 次共享;
  - 契约类重派注入 _with_retry_directive 定向指令 (不从头重做, 只补缺失/失败),
    走新 Task, 不污染共享 task;
  - 同失败早停: 本轮失败签名 (reason|diagnostic 的 md5 前 8) == 上次触发重派的失败
    签名 → 重派也没新进展, 提前停不烧满预算;
  - user_aborted / interrupted_by_agent / loop_detected / production_gate_no_deliverable
    / verification_stale 永不重派 (不进白名单, 天然排除)。
"""
import asyncio
import os

import pytest

import core.multi_agent_v2.orchestration.orchestrator as orch


class _ContractFailAgent:
    """execute 永远返回指定契约/验证类 exit_reason, 记录每次的 task.description。"""

    def __init__(self, reason="completion_contract_unmet"):
        self.agent_id = "fake"
        self.agent_name = "fake"
        self._agent_label = "fake"
        self.reason = reason
        self.call_count = 0
        self.descriptions = []

    def execute(self, task):
        from core.multi_agent_v2.agents.base.models import ActionResult
        self.call_count += 1
        self.descriptions.append(task.description)
        r = ActionResult(success=False, error=f"契约未满足 ({self.reason})",
                         exit_reason=self.reason)
        return asyncio.ensure_future(self._ret(r))

    async def _ret(self, r):
        await asyncio.sleep(0)
        return r

    def reset(self):
        pass


def _patch_pool(monkeypatch, agent):
    async def _acquire(label=""):
        return agent

    def _release(a):
        pass

    monkeypatch.setattr(orch._agent_pool, "acquire", _acquire)
    monkeypatch.setattr(orch._agent_pool, "release", _release)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv("XIAOLEI_AGENT_FAILOVER_MAX", raising=False)
    monkeypatch.delenv("XIAOLEI_AGENT_CONTRACT_FAILOVER_MAX", raising=False)
    monkeypatch.setenv("XIAOLEI_MIN_AGENT_TIMEOUT", "0")
    # 旧 fake agent 没挂 last_activity_ref, stall 看门狗会让耗时断言超 → 关掉走固定墙
    monkeypatch.setenv("XIAOLEI_AGENT_STALL_MS", "0")
    # 关 429 暂停 (LLM 类重派不 sleep, 测试快速且确定性)
    monkeypatch.setenv("XIAOLEI_AGENT_429_PAUSE_CAP", "0")
    yield


def _run(reason, prompt="BASE_PROMPT", timeout=30):
    fake = _ContractFailAgent(reason=reason)
    async def main():
        return await orch._execute_agent(prompt, "lbl", timeout, {"timeout": timeout})
    return fake, asyncio.run(main())


# ── 白名单 / 指令 / 永不重派 (纯函数级) ─────────────────────────────

def test_contract_failover_reasons_whitelist():
    expected = {
        "completion_contract_unmet", "verification_failed",
        "verification_selftest_failed", "verification_claim_unbacked",
        "subagent_verification_missing", "data_reference_missing",
        "required_file_missing", "no_progress",
        # 类 6 (2026-11-06): 可运行 HTML 入口/引用对不上 → 带定向指令重派
        "verification_html_not_runnable",
        # 2026-11-15 (P2): 工具预算到点（execute_shell/execute_python 被 timeout 砍）
        # → 定向重派一次，指令是「加大 timeout 重发同一条命令」，不是换个写法重做。
        "tool_timeout",
        # 2026-11-20: 会话内 3 次质检预算耗尽 (超级玛丽「游戏对象」现场, 判词全仓无
        # 消费者) → 定向重派一次, 判词随 ar.diagnostic 剥「质检未通过:」前缀带进
        # 新会话 prompt (_with_retry_directive 的 quality_check_failed 分支)。
        # 守卫迁移: 白名单 10 → 11 条, 语义不变 (仍须整集合精确匹配)。
        "quality_check_failed",
        # 2026-11-30 T2: 不变量自检违例 (交付网格违背 agent 自己声明的谓词,
        # 完成门逐格求值出反例坐标) → 同质检回炉链定向重派。白名单 11 → 12 条。
        "invariant_violation",
    }
    assert set(orch._CONTRACT_FAILOVER_REASONS) == expected, (
        f"契约类白名单必须是这 12 条, 实际 {sorted(orch._CONTRACT_FAILOVER_REASONS)}")


def test_never_redistribute_reasons_excluded():
    """用户意图/结构性死循环/主代理语义/软门 — 永不进重派白名单。"""
    never = {
        "user_aborted", "interrupted_by_agent", "loop_detected",
        "production_gate_no_deliverable", "verification_stale",
    }
    assert not (never & set(orch._CONTRACT_FAILOVER_REASONS)), (
        f"永不重派 reason 混进了契约类白名单: {never & set(orch._CONTRACT_FAILOVER_REASONS)}")


def test_with_retry_directive_injects_per_reason():
    """契约类 reason → 追加定向指令 (点名 reason + 约束), 且保留原 prompt。"""
    for reason in orch._CONTRACT_FAILOVER_REASONS:
        class _AR:
            success = False
            error = "x"
            diagnostic = None
        _AR.exit_reason = reason
        out = orch._with_retry_directive("BASE_PROMPT", _AR())
        assert "BASE_PROMPT" in out, f"{reason} 的指令必须保留原 prompt"
        assert "重派指令" in out, f"{reason} 必须注入重派指令块"
        assert reason in out, f"{reason} 的指令必须点名 reason"
        assert "不要从头重做" in out, f"{reason} 必须带「不从头重做」约束"


def test_with_retry_directive_identity_for_unknown_reason():
    """LLM 类 / 未知 reason → 原样返回 (无副作用, LLM 类走同 prompt 重派语义)。"""
    class _AR:
        success = False
        exit_reason = "llm_error"
        error = "x"
        diagnostic = None
    assert orch._with_retry_directive("BASE_PROMPT", _AR()) == "BASE_PROMPT"


# ── 行为级: 真的驱动 _execute_agent ────────────────────────────────

def test_contract_reason_triggers_one_retry_with_directive(monkeypatch):
    """契约类失败 (默认预算 1) → 首跑 + 1 次定向重派; 第 1 次是原 prompt,
    第 2 次注入重派指令。"""
    monkeypatch.delenv("XIAOLEI_AGENT_CONTRACT_FAILOVER_MAX", raising=False)
    fake = _ContractFailAgent(reason="completion_contract_unmet")
    _patch_pool(monkeypatch, fake)

    async def main():
        return await orch._execute_agent("BASE_PROMPT", "lbl", 30, {"timeout": 30})

    ar = asyncio.run(main())
    assert not ar.success
    assert fake.call_count == 2, (
        f"契约类失败默认重派 1 次 → 共 2 次调用, 实际 {fake.call_count}")
    assert "重派指令" not in fake.descriptions[0], "首跑必须用原 prompt (不注入指令)"
    assert "重派指令" in fake.descriptions[1], "重派必须注入定向指令"
    assert "completion_contract_unmet" in fake.descriptions[1]


def test_llm_reason_still_unchanged_prompt(monkeypatch):
    """LLM 类失败重派仍走同 prompt (对齐 Claude restart 语义, 不注入契约指令)。"""
    fake = _ContractFailAgent(reason="llm_error")  # 复用记录 descriptions
    _patch_pool(monkeypatch, fake)
    monkeypatch.delenv("XIAOLEI_AGENT_CONTRACT_FAILOVER_MAX", raising=False)

    async def main():
        return await orch._execute_agent("BASE_PROMPT", "lbl", 30, {"timeout": 30})

    ar = asyncio.run(main())
    assert not ar.success
    # LLM 类默认 3 次重派 → 共 4 次
    assert fake.call_count == 4, f"LLM 类默认 3 次重派 → 共 4 次, 实际 {fake.call_count}"
    for i, d in enumerate(fake.descriptions):
        assert d == "BASE_PROMPT", (
            f"LLM 类重派必须原 prompt (第 {i} 次被改: {d[:40]!r})")


def test_contract_env_zero_disables(monkeypatch):
    """XIAOLEI_AGENT_CONTRACT_FAILOVER_MAX=0 → 契约类失败不重派 (回滚老行为)。"""
    monkeypatch.setenv("XIAOLEI_AGENT_CONTRACT_FAILOVER_MAX", "0")
    fake = _ContractFailAgent(reason="verification_failed")
    _patch_pool(monkeypatch, fake)

    async def main():
        return await orch._execute_agent("BASE_PROMPT", "lbl", 30, {"timeout": 30})

    ar = asyncio.run(main())
    assert not ar.success
    assert fake.call_count == 1, (
        f"CONTRACT_FAILOVER_MAX=0 应只 1 次调用 (不重派), 实际 {fake.call_count}")


def test_contract_env_one_respected(monkeypatch):
    """XIAOLEI_AGENT_CONTRACT_FAILOVER_MAX=1 显式 → 首跑 + 1 重派 = 2 次。"""
    monkeypatch.setenv("XIAOLEI_AGENT_CONTRACT_FAILOVER_MAX", "1")
    fake = _ContractFailAgent(reason="no_progress")
    _patch_pool(monkeypatch, fake)

    async def main():
        return await orch._execute_agent("BASE_PROMPT", "lbl", 30, {"timeout": 30})

    ar = asyncio.run(main())
    assert not ar.success
    assert fake.call_count == 2, f"CONTRACT_FAILOVER_MAX=1 应共 2 次, 实际 {fake.call_count}"


def test_contract_same_failure_early_stop(monkeypatch):
    """同失败早停: 预算放大到 2, 但重派后仍撞同一失败签名 → 不烧满预算 (2 次而非 3)。

    若没有早停逻辑, 预算 2 会重派 2 次 (共 3 调用); 早停让它在第 1 次重派
    发现「死因不变」后停 → 共 2 调用。
    """
    monkeypatch.setenv("XIAOLEI_AGENT_CONTRACT_FAILOVER_MAX", "2")
    fake = _ContractFailAgent(reason="required_file_missing")  # 每次都同样失败
    _patch_pool(monkeypatch, fake)

    async def main():
        return await orch._execute_agent("BASE_PROMPT", "lbl", 30, {"timeout": 30})

    ar = asyncio.run(main())
    assert not ar.success
    assert fake.call_count == 2, (
        f"同失败早停: 预算 2 但无进展应停在 2 次, 实际 {fake.call_count}")


def test_contract_budget_independent_from_llm(monkeypatch):
    """契约类预算独立: LLM=0 (关) 时契约类仍可重派 1 次 → 验证两预算不共享。"""
    monkeypatch.setenv("XIAOLEI_AGENT_FAILOVER_MAX", "0")       # 关 LLM 重派
    monkeypatch.delenv("XIAOLEI_AGENT_CONTRACT_FAILOVER_MAX", raising=False)  # 契约=1
    fake = _ContractFailAgent(reason="data_reference_missing")
    _patch_pool(monkeypatch, fake)

    async def main():
        return await orch._execute_agent("BASE_PROMPT", "lbl", 30, {"timeout": 30})

    ar = asyncio.run(main())
    assert not ar.success
    assert fake.call_count == 2, (
        "契约类预算应与 LLM 预算独立: LLM=0 关时契约类仍重派 1 次 → 共 2 次, "
        f"实际 {fake.call_count}")
