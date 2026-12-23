# tests/regress/test_regress_no_progress_not_passed.py
"""修② 回归守卫: 零产出禁放行 (P0-2) —「必需文件类」编排节点不许纯文本放行 (2026-11-04)。

根因 (弱模型现场, Hermes 2026-11-04 P0-2): 节点任务明确要写文件 (写意图 + 路径),
弱模型 end-of-text 给纯文本答复并申报完成, 全程 0 次 write_file → 节点
success=True 但必需文件从未落盘 → 假成功, 下游节点/DAG 在「文件不存在」上全灭。
react_core 完成门保留 soft 语义 (主代理纯文本答复是合法的), 所以「硬判」放在
编排层 (orchestrator = 子代理侧): 编排节点零产出 + 必需文件未覆盖 + 无验证器
通过记录 → 不许 success, 翻判 required_file_missing / no_progress
(均属修①契约白名单 → 定向重派 1 次, 独立预算)。

证据链 (react_core 结果 dict 出口两键, 单一来源 _collect_output_evidence):
  - did_write_paths = completion_contract._written_paths(ctx.tool_results)
    (本次 run 成功过的 write_file/edit_file 路径);
  - verification_pass = verify_claim.latest_verification 的 verdict == "pass"。
  - 数据源异常 → 两键缺失 → gate 判「无证据」跳过 (宁漏勿误杀)。

红线 (本文件断言):
  - 零产出 + 必需文件缺失 + 无验证通过 → success 翻 False, exit_reason 进①白名单;
  - 写过文件但必需文件仍缺 → no_progress (区别于 0 写的 required_file_missing);
  - 有验证器通过记录 → 豁免放行;
  - 非必需文件类任务 (分析/纯文本答复) → gate 不触发;
  - metadata 无证据键 (旧路径/fake) → gate 跳过;
  - XIAOLEI_AGENT_NO_PROGRESS_GATE=0 → 回滚老行为 (放行);
  - 端到端: gate 翻判后真走①重派 (重派指令注入), 重派补齐文件 → 放行;
    重派仍零产出 → 同失败早停不烧满预算。
"""
import asyncio
import os

import pytest

import core.multi_agent_v2.orchestration.orchestrator as orch
import core.multi_agent_v2.agents.react_core as react_core
from core.multi_agent_v2.agents.base.models import ActionResult

AgentResult = orch.AgentResult


# ── 纯函数级: gate 本身 ──────────────────────────────────────────────

def _ar_success(meta):
    return AgentResult(
        success=True, output="纯文本答复", exit_reason="completed_with_answer",
        label="lbl", metadata=meta,
    )


def test_gate_flips_zero_write_to_required_file_missing(tmp_path, monkeypatch):
    """零产出 + 必需文件缺失 + 无验证通过 → success 翻 False, reason=required_file_missing。"""
    p = tmp_path / "out" / "a.py"
    meta = {"did_write_paths": [], "verification_pass": False}
    ar = _ar_success(meta)
    out = orch._no_progress_gate(ar, f"请把脚本写到 {p} , 包含 __main__ 自测入口")
    assert out.success is False
    assert out.exit_reason == "required_file_missing"
    assert out.exit_reason in orch._CONTRACT_FAILOVER_REASONS, (
        "gate 的判死 reason 必须进①契约白名单, 否则翻判了也不重派")


def test_gate_some_writes_but_still_missing_is_no_progress(tmp_path, monkeypatch):
    """写过别的文件、必需文件仍缺 → no_progress (有进展但不完整)。"""
    p = tmp_path / "out" / "a.py"
    other = tmp_path / "other.txt"
    other.write_text("x")  # 真存在, 证明「写过但不是它」
    meta = {"did_write_paths": [str(other)], "verification_pass": False}
    out = orch._no_progress_gate(_ar_success(meta), f"请把脚本写到 {p}")
    assert out.success is False
    assert out.exit_reason == "no_progress"
    assert out.exit_reason in orch._CONTRACT_FAILOVER_REASONS


def test_gate_written_file_present_passes(tmp_path, monkeypatch):
    """必需文件已落盘 → 放行 (success 不变)。"""
    p = tmp_path / "a.py"
    p.write_text("print(1)")
    meta = {"did_write_paths": [str(p)], "verification_pass": False}
    out = orch._no_progress_gate(_ar_success(meta), f"请把脚本写到 {p}")
    assert out.success is True


def test_gate_exempt_when_verification_passed(tmp_path, monkeypatch):
    """有验证器通过记录 → 豁免放行 (改动之后有通过的验证器记录)。"""
    p = tmp_path / "a.py"
    meta = {"did_write_paths": [], "verification_pass": True}
    out = orch._no_progress_gate(_ar_success(meta), f"请把脚本写到 {p}")
    assert out.success is True


def test_gate_analytic_task_noop(tmp_path, monkeypatch):
    """非必需文件类任务 (纯分析/文本答复) → gate 不触发, 零产出也合法。"""
    meta = {"did_write_paths": [], "verification_pass": False}
    out = orch._no_progress_gate(_ar_success(meta), "总结上游节点的结果并给出优化建议")
    assert out.success is True
    assert out.exit_reason == "completed_with_answer"


def test_gate_failure_result_noop(tmp_path, monkeypatch):
    """本身已是失败 → gate 不动 (失败路径归①白名单既有语义)。"""
    p = tmp_path / "a.py"
    ar = AgentResult(
        success=False, error="x", exit_reason="verification_failed",
        label="lbl", metadata={"did_write_paths": [], "verification_pass": False},
    )
    out = orch._no_progress_gate(ar, f"请把脚本写到 {p}")
    assert out.success is False
    assert out.exit_reason == "verification_failed"  # 原样, 没被 gate 改写


def test_gate_skip_without_evidence_keys(tmp_path, monkeypatch):
    """metadata 无证据键 (旧路径/fake agent) → 跳过, 不翻判 (宁漏勿误杀)。"""
    p = tmp_path / "a.py"
    out = orch._no_progress_gate(_ar_success({}), f"请把脚本写到 {p}")
    assert out.success is True
    out2 = orch._no_progress_gate(
        AgentResult(success=True, exit_reason="completed_with_answer",
                    label="lbl", metadata=None),
        f"请把脚本写到 {p}")
    assert out2.success is True


def test_gate_env_off_rolls_back(tmp_path, monkeypatch):
    """XIAOLEI_AGENT_NO_PROGRESS_GATE=0 → 回滚老行为: 零产出也放行。"""
    monkeypatch.setenv("XIAOLEI_AGENT_NO_PROGRESS_GATE", "0")
    p = tmp_path / "a.py"
    meta = {"did_write_paths": [], "verification_pass": False}
    out = orch._no_progress_gate(_ar_success(meta), f"请把脚本写到 {p}")
    assert out.success is True


# ── react_core 证据键单一来源 ───────────────────────────────────────

class _FakeCtx:
    def __init__(self, tool_results):
        self.tool_results = tool_results


def _write_entry(path, success=True):
    return {"success": success, "tool_call": {"name": "write_file", "arguments": {"path": path}}}


def _verify_pass_entry():
    """执行 verify.sh 且 10/10 checks passed → latest_verification verdict=pass。"""
    return {
        "success": True,
        "tool_call": {"name": "execute_shell", "arguments": {"command": "bash verify.sh"}},
        "output": "10/10 checks passed",
    }


def test_collect_output_evidence_writes_and_verdict():
    """有成功写 + 验证器通过 → 两键都在, 值正确。"""
    ctx = _FakeCtx([_write_entry("/tmp/x/a.py"), _verify_pass_entry()])
    ev = react_core._collect_output_evidence(ctx)
    assert ev["did_write_paths"] == ["/tmp/x/a.py"]
    assert ev["verification_pass"] is True


def test_collect_output_evidence_failed_write_not_counted():
    """write_file 失败条目不算产出; 无验证记录 → verification_pass=False。"""
    ctx = _FakeCtx([_write_entry("/tmp/x/a.py", success=False),
                    {"success": True, "tool_call": {"name": "read_file",
                                                    "arguments": {"path": "/tmp/x/a.py"}}}])
    ev = react_core._collect_output_evidence(ctx)
    assert ev["did_write_paths"] == []
    assert ev["verification_pass"] is False


def test_collect_output_evidence_verifier_fail_not_pass():
    """验证器跑过但 fail (2/10 checks passed) → verification_pass=False。"""
    fail_run = {
        "success": True,
        "tool_call": {"name": "execute_shell", "arguments": {"command": "bash verify.sh"}},
        "output": "2/10 checks passed",
    }
    ctx = _FakeCtx([_write_entry("/tmp/x/a.py"), fail_run])
    ev = react_core._collect_output_evidence(ctx)
    assert ev["verification_pass"] is False


def test_collect_output_evidence_degrades_to_no_keys():
    """数据源真异常 (tool_results 属性访问即炸) → 返回空 dict (出口不挂键 → gate 跳过)。

    注: 空账本 (无 tool_results 属性/空列表) 是**合法证据** (零产出), 不触发降级。
    """
    class _BrokenCtx:
        @property
        def tool_results(self):
            raise RuntimeError("ledger 坏了")

    assert react_core._collect_output_evidence(_BrokenCtx()) == {}


def test_collect_output_evidence_empty_ledger_is_honest_evidence():
    """空账本不是异常: 零写 + 无验证记录是**真的没产出**, 两键照挂且值为空/False。"""
    assert react_core._collect_output_evidence(_FakeCtx([])) == {
        "did_write_paths": [], "verification_pass": False,
    }


def test_result_dict_exit_carries_evidence_keys():
    """run_react 出口必须消费 _collect_output_evidence (防止「函数写了没接线」)。"""
    src = open(react_core.__file__, encoding="utf-8").read()
    assert "def _collect_output_evidence(ctx)" in src, (
        "react_core 必须提供 _collect_output_evidence 单一来源")
    assert "_collect_output_evidence(ctx)" in src, (
        "run_react 出口必须调 _collect_output_evidence(ctx) 挂证据键")
    assert '"did_write_paths"' in src and '"verification_pass"' in src


# ── 行为级: 驱动 _execute_agent 走完整链路 (gate → ① 重派) ─────────

class _PureTextSuccessAgent:
    """永远 success=True 纯文本; 第 2 次调用可按需真写文件 (模拟重派补齐)。"""

    def __init__(self, fix_on_second=False, written_after=None, verified=False):
        self.agent_id = "fake"
        self.agent_name = "fake"
        self._agent_label = "fake"
        self.fix_on_second = fix_on_second
        self.written_after = written_after
        self.verified = verified
        self.call_count = 0
        self.descriptions = []

    def execute(self, task):
        from core.multi_agent_v2.agents.base.models import ActionResult
        self.call_count += 1
        self.descriptions.append(task.description)
        written = []
        if self.fix_on_second and self.call_count >= 2 and self.written_after:
            # 真写文件到全路径 (模拟重派后 agent 补齐交付物)
            try:
                os.makedirs(os.path.dirname(self.written_after), exist_ok=True)
                with open(self.written_after, "w", encoding="utf-8") as _f:
                    _f.write("print('ok')\n")
            except OSError:
                pass
            written = [self.written_after]
        r = ActionResult(
            success=True, output="完成 (纯文本)", exit_reason="completed_with_answer",
            metadata={"did_write_paths": written, "verification_pass": self.verified},
        )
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
    monkeypatch.delenv("XIAOLEI_AGENT_NO_PROGRESS_GATE", raising=False)
    monkeypatch.setenv("XIAOLEI_MIN_AGENT_TIMEOUT", "0")
    monkeypatch.setenv("XIAOLEI_AGENT_STALL_MS", "0")
    monkeypatch.setenv("XIAOLEI_AGENT_429_PAUSE_CAP", "0")
    yield


def test_end_to_end_gate_triggers_redispatch_and_fix(tmp_path, monkeypatch):
    """首跑零产出 → gate 翻判 → ①重派 (指令注入) → 重派补齐文件 → 最终放行。"""
    p = tmp_path / "out" / "a.py"
    fake = _PureTextSuccessAgent(fix_on_second=True, written_after=str(p))
    _patch_pool(monkeypatch, fake)
    prompt = f"请把 Python 脚本写到 {p} , 包含 __main__ 自测入口"

    async def main():
        return await orch._execute_agent(prompt, "lbl", 30, {"timeout": 30})

    ar = asyncio.run(main())
    assert ar.success is True, "重派补齐必需文件后必须放行"
    assert fake.call_count == 2, f"gate 翻判后应恰好重派 1 次, 实际 {fake.call_count}"
    assert "重派指令" not in fake.descriptions[0], "首跑必须原 prompt"
    assert "重派指令" in fake.descriptions[1], "重派必须注入定向指令"
    assert p.exists(), "重派侧应真把必需文件写到全路径"


def test_end_to_end_gate_still_no_progress_early_stops(tmp_path, monkeypatch):
    """重派仍零产出 → 同失败早停 (预算 2 只烧 1 次重派), 最终判死 required_file_missing。"""
    monkeypatch.setenv("XIAOLEI_AGENT_CONTRACT_FAILOVER_MAX", "2")
    p = tmp_path / "out" / "a.py"
    fake = _PureTextSuccessAgent()  # 永远零产出
    _patch_pool(monkeypatch, fake)

    async def main():
        return await orch._execute_agent(f"请把脚本写到 {p}", "lbl", 30, {"timeout": 30})

    ar = asyncio.run(main())
    assert ar.success is False
    assert ar.exit_reason == "required_file_missing"
    assert fake.call_count == 2, (
        "早停: 预算 2 但重派无进展 → 共 2 次调用, 实际 "
        f"{fake.call_count}")


def test_end_to_end_analytic_task_still_passes(tmp_path, monkeypatch):
    """分析类任务 (无必需文件) 零产出也放行 → gate 不误杀。"""
    fake = _PureTextSuccessAgent()
    _patch_pool(monkeypatch, fake)

    async def main():
        return await orch._execute_agent(
            "总结上游节点的结果并给出优化建议", "lbl", 30, {"timeout": 30})

    ar = asyncio.run(main())
    assert ar.success is True
    assert fake.call_count == 1
