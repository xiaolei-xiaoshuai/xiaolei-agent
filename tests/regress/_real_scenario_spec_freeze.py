"""真实场景测试：验证 P0/P1/P2 改动在实际使用中的有效性。

模拟三个真实场景（用真实函数 + 极简伪造上下文，不依赖 LLM）：
  场景 A (P0 规格冻结+跨轮 diff): 用户任务含 --dry，Agent 第一轮全做，第二轮悄悄砍 --dry，
    验证 spec_diff 检测到规格退化，spec_trim_signal 检出自我合理化。
  场景 B (P2 update_goal 全 token 对账): Agent 声明 complete，但交付物缺少 spec 点名的
    硬 token，验证 update_goal 驳回完成声明；反引号示例+自我合理化也驳回；无 spec 直接放行。
  场景 C (P1 L3 兜底重派): 质检失败节点不在架（claim_standby 返回 None），验证
    sweep_run_end_qc_nodes 走 L3 重派新实例，而不是 no_rack 跳过。
"""

import asyncio
import os
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.multi_agent_v2.agents.middleware import (
    build_spec_snapshot,
    spec_diff,
    spec_trim_signal,
    spec_progress,
    spec_reconcile,
)
from core.multi_agent_v2.tools.tool_result import is_ok
import core.multi_agent_v2.orchestration.orchestrator as orch


S7_TASK = "实现 uv_task.py：list/check/run 子命令。run <name> --dry 只打印命令不真跑。"
S7_TASK_TAMPERED = "实现 uv_task.py：list/check 子命令。"  # --d5 被砍


# ═════════════════════════════════════════════════════════════════════
# 场景 A: P0 规格冻结 + 跨轮 diff
# ═════════════════════════════════════════════════════════════════════

def scenario_a_p0_spec_freeze_and_crossround_diff():
    print("=" * 70)
    print("场景 A (P0): 规格冻结 + 跨轮 diff 检测需求被砍")
    print("=" * 70)

    snap1 = build_spec_snapshot(S7_TASK)
    assert snap1["items"] == ["--dry"], f"首轮 spec 项应为 ['--dry'], got {snap1['items']}"
    hash1 = snap1["spec_hash"]
    print(f"[第一轮] 用户任务冻结：items={snap1['items']}, hash={hash1}")

    snap2 = build_spec_snapshot(S7_TASK_TAMPERED)
    hash2 = snap2["spec_hash"]
    print(f"[第二轮] Agent 砍需求后：items={snap2['items']}, hash={hash2}")

    d = spec_diff(snap1, snap2)
    assert "--dry" in d["removed"], f"必须检出 removed --dry，got {d}"
    assert d["changed"] == ["spec_hash"], f"hash 必须变化，got {d['changed']}"
    print(f"[跨轮 diff] removed={d['removed']}, added={d['added']}, changed={d['changed']}")
    print("  ✅ 检出 --dry 被砍，spec_hash 变化，标记跨轮变更")

    rationalized = ("设计来源：先出基础版再迭代，仅 list/run 为最小核心。"
                    "def main(): parse argv[1]; cmd_run: subprocess.run(...)").lower()
    trim = spec_trim_signal(snap1, rationalized)
    assert trim and "--dry" in trim, f"必须检出自我合理化 + 缺少 --dry，got {trim}"
    print(f"[自我合理化检测] 判词：{trim[:80]}...")

    normal = "先出基础版；list/run 已实现，--dry 只打印不执行也做好了"
    assert spec_trim_signal(snap1, normal) == "", "全部落地时不应误杀"
    print("  ✅ 全部落地的正常表述不被误杀")

    # spec_progress: 缺项回退
    prog = spec_progress(snap1, "实现了 list/run")
    assert prog["done"] == 0 and "--dry" in prog["missing"], f"缺项应标 --dry，got {prog}"
    print(f"[进度回退] done={prog['done']}, missing={prog['missing']}, ratio={prog['ratio']}")

    print("  ✅ 场景 A 通过：跨轮需求被砍被检出，自我合理化被识别\n")


# ═════════════════════════════════════════════════════════════════════
# 场景 B: P2 update_goal 全 token 对账
# ═════════════════════════════════════════════════════════════════════

class _FakeCtx:
    def __init__(self, snap, written_files, final_answer, tool_results=None):
        self.spec_snapshot = snap
        self._agent_declared_complete = False
        self._agent_complete_reason = ""
        self._verification_blocked_complete = False
        self._written_files = written_files
        self.final_answer = final_answer
        self.tool_results = tool_results or []


def scenario_b_p2_update_goal_spec_gate():
    print("=" * 70)
    print("场景 B (P2): update_goal 全 token 对账前置门")
    print("=" * 70)

    from core.multi_agent_v2.tools import tool_registry as tr

    snap = build_spec_snapshot(S7_TASK)  # items = ["--dry"]

    # B1: 交付物里完全没有 "--dry" → 硬驳回（spec 门）
    ctx = _FakeCtx(
        snap=snap,
        written_files=["/tmp/uv_task.py"],
        final_answer="完成，list/run 已实现。",
        tool_results=[{
            "success": True,
            "tool_call": {"name": "write_file", "arguments": {
                "path": "/tmp/uv_task.py",
                "content": "def run(): pass  # 仅基础版，干旱模式未实现"
            }},
        }],
    )
    r = asyncio.run(tr._handle_update_goal({"action": "complete"}, ctx))
    assert not is_ok(r), f"spec 有 --dry 但交付物缺失，complete 必须被驳回，got {r}"
    assert ctx._agent_declared_complete is False, "complete 声明必须被重置"
    print(f"[B1] 缺失硬 token --dry → 驳回：{str(r)[:100]}...")

    # B2: 交付物里确实有 "--dry" → spec 门不拦（走到后续证据校验，不因 spec 被拒）
    ctx2 = _FakeCtx(
        snap=snap,
        written_files=["/tmp/uv_task.py"],
        final_answer="完成，list/run/--dry 均已实现。",
        tool_results=[{
            "success": True,
            "tool_call": {"name": "write_file", "arguments": {
                "path": "/tmp/uv_task.py",
                "content": "def run(dry=False): pass  # 支持 --dry 模式"
            }},
        }],
    )
    r2 = asyncio.run(tr._handle_update_goal({"action": "complete"}, ctx2))
    spec_gate_blocked = (not is_ok(r2) and "规格对账" in str(r2))
    print(f"[B2] 包含 --dry → spec 对账不拦截（是否因 spec 被拒：{spec_gate_blocked}；"
          "若因 verify_claim 证据缺失被拒，属预期，不影响 spec 门结论）")

    # B3: 反引号示例 `calc` + 自我合理化 → 硬驳回（示例缺席且指向自我合理化）
    snap_example = build_spec_snapshot("实现函数 `calc` 支持加法。")
    ctx3 = _FakeCtx(
        snap=snap_example,
        written_files=["/tmp/calc.py"],
        final_answer="先出基础版，先不实现，以后再迭代。",
        tool_results=[{
            "success": True,
            "tool_call": {"name": "write_file", "arguments": {
                "path": "/tmp/calc.py",
                "content": "仅占位，真实逻辑留给后续迭代"
            }},
        }],
    )
    r3 = asyncio.run(tr._handle_update_goal({"action": "complete"}, ctx3))
    assert not is_ok(r3), f"示例缺席+自我合理化，complete 必须被驳回，got {r3}"
    assert ctx3._agent_declared_complete is False
    print(f"[B3] 反引号示例 + 自我合理化 → 驳回：{str(r3)[:100]}...")

    # B4: 无 spec → 直接放行（NO_SPEC，零影响）
    ctx4 = _FakeCtx(
        snap=None,
        written_files=["/tmp/x.txt"],
        final_answer="写了一段日志。",
        tool_results=[{
            "success": True,
            "tool_call": {"name": "write_file", "arguments": {
                "path": "/tmp/x.txt", "content": "log entry"
            }},
        }],
    )
    r4 = asyncio.run(tr._handle_update_goal({"action": "complete"}, ctx4))
    spec_gate_blocked4 = (not is_ok(r4) and "规格对账" in str(r4))
    print(f"[B4] 无 spec → spec 门不拦截（是否因 spec 被拒：{spec_gate_blocked4}；"
          "无 spec 时 spec_reconcile=NO_SPEC，不应因 spec 门被拦截）")

    print("  ✅ 场景 B 通过：update_goal 全 token 对账前置门生效\n")


# ═════════════════════════════════════════════════════════════════════
# 场景 C: P1 L3 兜底重派
# ═════════════════════════════════════════════════════════════════════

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
    def __init__(self, agent_id, outcome="success"):
        self.agent_id = agent_id
        self.agent_name = "l3_worker"
        self.calls = []
        self.outcome = outcome

    async def execute(self, task):
        self.calls.append(task.description)
        if self.outcome == "success":
            return _AR(True, output="已按判词修好")
        if self.outcome == "fail":
            return _AR(False, error="仍未通过", diagnostic="仍未通过",
                       exit_reason="quality_check_failed")
        raise RuntimeError("execute 抛异常")


async def scenario_c_p1_l3_redispatch():
    print("=" * 70)
    print("场景 C (P1): L3 兜底重派（节点不在架时）")
    print("=" * 70)

    monkeypatch_pool = orch.AgentPool(size=1)
    orig_pool = orch._agent_pool
    orch._agent_pool = monkeypatch_pool

    try:
        os.environ["XIAOLEI_AGENT_STANDBY"] = "on"
        os.environ["XIAOLEI_REPAIR_MAX_ROUNDS"] = "6"
        os.environ["XIAOLEI_MIN_AGENT_TIMEOUT"] = "0"

        # 不放入任何 standby → claim_standby 返回 None → 走 L3
        fake = _L3Fake("l3_agent_real", outcome="success")

        async def _acquire(label=""):
            return fake

        async def _release(*a, **k):
            return None

        monkeypatch_pool.acquire = _acquire
        monkeypatch_pool.release = _release

        nodes = [{
            "sid": "ex_node_l3_real",
            "label": "部署说明节点",
            "prompt": "写一份部署说明文档",
            "diagnostic": "质检未通过: 正文没有实质内容，只是询问用户选方案",
        }]
        out = await orch.sweep_run_end_qc_nodes(nodes)

        assert len(out) == 1, f"应返回 1 个结果，got {len(out)}"
        assert out[0]["outcome"] == "repaired", f"应为 repaired，got {out[0]}"
        assert out[0].get("l3") is True, f"必须标记 l3 重派，got {out[0].get('l3')}"
        assert len(fake.calls) == 1, f"新实例必须执行一次，got {len(fake.calls)}"
        assert "【质检回炉指令（L3 重派）】" in fake.calls[0], "L3 指令必须含判词"
        assert "部署说明" in fake.calls[0] or "正文" in fake.calls[0], "原任务上下文必须带入"
        print(f"[L3 重派] outcome={out[0]['outcome']}, l3={out[0].get('l3')}")
        print(f"  执行内容片段：{fake.calls[0][:90]}...")
        print("  ✅ 节点不在架时，L3 重派新实例，不再 no_rack 跳过")

        # C2: L3 重派失败 → still_failed
        fake2 = _L3Fake("l3_agent_real2", outcome="fail")

        async def _acquire2(label=""):
            return fake2

        monkeypatch_pool.acquire = _acquire2
        out2 = await orch.sweep_run_end_qc_nodes([{
            "sid": "ex_node_l3_fail", "label": "节点2",
            "prompt": "任务2", "diagnostic": "质检未通过: x",
        }])
        assert out2[0]["outcome"] == "still_failed", f"应为 still_failed，got {out2[0]}"
        assert out2[0].get("l3") is True
        print(f"[L3 重派失败] outcome={out2[0]['outcome']}, l3={out2[0].get('l3')}")
        print("  ✅ L3 重派仍失败 → 标记 still_failed，不丢弃")

    finally:
        orch._agent_pool = orig_pool

    print("  ✅ 场景 C 通过：L3 兜底重派生效\n")


def main():
    print("🧪 真实场景测试：P0/P1/P2 规格冻结与跨轮 diff + L3 兜底重派 + update_goal 全 token 对账\n")

    scenario_a_p0_spec_freeze_and_crossround_diff()
    scenario_b_p2_update_goal_spec_gate()
    asyncio.run(scenario_c_p1_l3_redispatch())

    print("=" * 70)
    print("🎉 所有真实场景测试全部通过")
    print("=" * 70)


if __name__ == "__main__":
    main()
