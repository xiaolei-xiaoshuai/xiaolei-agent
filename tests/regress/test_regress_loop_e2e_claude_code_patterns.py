"""回归守卫：外层循环/Goal 的端到端 Claude Code 风格真实场景。

对标 Claude Code 真实使用模式（cc10x「engineer the loop」、workflow-orchestration
plan/verify/fix、claude-loop-template review gate），用 /goal / /loop 驱动真实
的「写文件 → 验收条件 → 有问题就修 → 完成」闭环，不依赖真 LLM、不联网、
不写 ~/.xiaolei/。

覆盖模式：
  P1 迭代构建直到测试通过（build-until-tests-pass）：先只写模块，条件要求的
      测试文件不存在 → 修复机制重置任务 → 次轮补测试文件 → all_done。
  P2 调研报告含引用链接（research-with-citations）：「链接」条件按写入文件里的
      http/https 判定；首轮无链接→不满足→补链接→满足→all_done。
  P3 /goal add 多任务续跑：all_done 后追加新任务+新条件 → 重驱动 → 新任务跑完 →
      all_done。
  P4 卡死检测提前停：同一任务连续失败 N 轮 → task_stuck，不烧满 max_iterations。
  P5 墙钟上限：XIAOLEI_LOOP_WALL_CAP_S 到点 → wall_cap_reached。
  P6 跨会话续接：会话 A 持久化 → 会话 B resume_loop 还原 _stuck/tasks/conditions →
      继续驱动至 all_done。
  P7 验证器证据门：verification_issue 返回非 None（有验证问题）→ 条件不判满足，
      走修复机制，不假 all_done。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from core.memory import conversation_ledger as cl
from core.memory import loop_continuation
from core.multi_agent_v2.agents.loop_manager import LoopManager
from cli.handlers import loop_handler


# ---------------------------------------------------------------------------
# fixtures & helpers
# ---------------------------------------------------------------------------

@pytest.fixture()
def ledger_env(tmp_path, monkeypatch):
    root = tmp_path / "history"
    monkeypatch.setattr(cl, "HISTORY_ROOT", root)
    return root


@pytest.fixture()
def quiet_gate(ledger_env, monkeypatch):
    """关验收审查 LLM 关，验证器问题不拦；只测编排与条件证据。"""
    monkeypatch.setenv("XIAOLEI_QUALITY_GATE", "0")
    monkeypatch.setattr(loop_handler, "verification_issue", lambda ctx, ans: None)


def _cli(user_id: str, session_id: str, lm: LoopManager) -> SimpleNamespace:
    return SimpleNamespace(user_id=user_id, session_id=session_id, loop_manager=lm)


def _write_result(path: str, answer: str = "已写") -> dict:
    """模拟 run_react 返回：write_file 成功 + 答案。"""
    return {
        "success": True,
        "answer": answer,
        "tool_results": [
            {
                "success": True,
                "result": {"data": f"✅ 已写入文件: {path} ({len(path)} 字符)"},
            }
        ],
    }


def _install_run_react(monkeypatch, results):
    """按序返回 results；用完循环用最后一个。"""
    idx = [0]

    async def fake(task_description=None, user_id=None, session_id=None, **kw):
        r = results[min(idx[0], len(results) - 1)]
        idx[0] += 1
        return r

    monkeypatch.setattr(loop_handler, "run_react", fake)
    return idx


async def _run_loop(cli, lm, run_react_fn=None):
    if run_react_fn is None:
        run_react_fn = loop_handler._build_run_react_fn(cli)
    await loop_handler._run_loop_iterations(cli, lm, run_react_fn)


# ---------------------------------------------------------------------------
# P1: 迭代构建直到测试通过（build-until-tests-pass）
# ---------------------------------------------------------------------------

def test_build_until_tests_pass_repair_then_all_done(quiet_gate, monkeypatch):
    """P1 (2026-11-27 迁移·工具面瘦身批): build-until-tests-pass，钉 2 轮修复闭环。

    旧语义（F3b 文件探盘）：条件「测试文件已写入 test_sort.py」按任务文本提取具体
    文件 token 逐个探盘，round1 只写 sort.py（test_sort.py 未命中）→ 不满足 → round2
    补 test_sort.py → 满足。

    **工具面瘦身批把 F3b 文件探盘整体回滚删除** → 「文件已写入」条件回到
    「写证据池非空即满足」（`_condition_evidence_met` 不再探具体文件，见
    test_regress_goal_filesystem_evidence 同批迁移）。故「只写 sort.py 不写
    test_sort.py」不再能区分条件是否满足（写了 sort.py 也算池非空 → 满足）；要驱动
    2 轮修复闭环，round1 必须「不产生写证据」（池空）→ 触发修复机制 → round2 写
    test_sort.py（池非空）→ 满足。本例按回滚后语义把 round1 重构为空产出。

    对标 Claude Code「写完代码跑测试，失败了改代码再跑，直到绿」。

    > 若日后恢复 F3b 文件探盘，可把 round1 改回「只写 sort.py」。
    """
    lm = LoopManager("u-p1", "s-p1")
    lm.start_loop(
        ["写排序模块 sort.py + 单元测试 test_sort.py"],
        ["测试文件已写入 test_sort.py"],
        max_iterations=5,
    )
    cli = _cli("u-p1", "s-p1", lm)

    results = [
        # round1: 不产生写证据（池空 → 条件「文件已写入」不满足 → 触发修复机制）
        {"success": True, "answer": "首轮未产出写文件", "tool_results": []},
        # round2: 写 test_sort.py（池非空 → 条件满足）
        _write_result("/tmp/xiaolei_p1/test_sort.py", "补了 test_sort.py，测试通过"),
    ]
    _install_run_react(monkeypatch, results)

    asyncio.run(_run_loop(cli, lm))

    assert lm.done is True
    assert lm.exit_reason == "all_done", f"实得 {lm.exit_reason!r}"
    assert lm.conditions[0]["satisfied"] is True
    # 至少跑了 2 轮：首轮池空→修复→次轮写入→满足
    assert lm.iteration >= 2, f"期望 ≥2 轮修复闭环，实跑 {lm.iteration} 轮"


# ---------------------------------------------------------------------------
# P2: 调研报告含引用链接（research-with-citations）：「链接」条件
# ---------------------------------------------------------------------------

def test_research_report_with_citations_link_condition(quiet_gate, monkeypatch, tmp_path):
    """P2: 条件「报告包含网页链接」→ 首轮无链接→不满足→补链接→满足→all_done。

    对标 Claude Code「调研并写报告，要求包含引用链接」。
    「链接」走 _condition_evidence_met 的确定性判定：任一已写入文件含 http/https。
    需把文件真写进 tmp_path，否则 _has_urls_in_files 无法从盘上读 URL。
    """
    report = tmp_path / "report.md"
    report_v1 = "# 调研报告\n本文介绍 React Server Components，暂无外部引用。"
    report_v2 = (
        "# 调研报告\n参考：https://react.dev/blog/2023/03/22/react-labs-"
        "what-we-have-been-working-on-march-2023，以及 "
        "https://nextjs.org/docs/app/building-your-application/data-fetching/server-components"
    )
    report.write_text(report_v1, encoding="utf-8")

    lm = LoopManager("u-p2", "s-p2")
    lm.start_loop(
        ["写调研报告 report.md"],
        ["报告包含网页链接"],
        max_iterations=5,
    )
    cli = _cli("u-p2", "s-p2", lm)

    call_count = [0]

    async def fake(task_description=None, user_id=None, session_id=None, **kw):
        call_count[0] += 1
        if call_count[0] == 2:
            # 次轮：把含链接的版本真写进磁盘，供 _has_urls_in_files 读取
            report.write_text(report_v2, encoding="utf-8")
        return {
            "success": True,
            "answer": f"第{call_count[0]}轮",
            "tool_results": [
                {
                    "success": True,
                    "result": {
                        "data": f"✅ 已写入文件: {report} ({len(report_v2)} 字符)"
                    },
                }
            ],
        }

    monkeypatch.setattr(loop_handler, "run_react", fake)

    asyncio.run(_run_loop(cli, lm))

    assert lm.done is True
    assert lm.exit_reason == "all_done", f"实得 {lm.exit_reason!r}"
    assert lm.conditions[0]["satisfied"] is True
    assert lm.iteration >= 2


# ---------------------------------------------------------------------------
# P3: /goal add 多任务续跑
# ---------------------------------------------------------------------------

def test_goal_add_multitask_redrive(quiet_gate, monkeypatch):
    """P3: all_done 循环上 /goal add 新任务+新条件 → 重驱动 → 新任务跑完 → all_done。

    对标 Claude Code 多任务追加：「先做 A，做完再追加 B」。
    """
    lm = LoopManager("u-p3", "s-p3")
    lm.start_loop(["写主报告 main.md"], ["主报告文件 main.md 已写入"], max_iterations=5)
    cli = _cli("u-p3", "s-p3", lm)

    _install_run_react(monkeypatch, [_write_result("/tmp/xiaolei_p3/main.md")])
    asyncio.run(_run_loop(cli, lm))
    assert lm.done is True and lm.exit_reason == "all_done"

    # /goal add 新任务 + 新条件
    calls = []

    def maker():
        calls.append(1)
        return _write_result("/tmp/xiaolei_p3/appendix.md")

    _install_run_react(monkeypatch, [maker()])
    parsed = SimpleNamespace(action="「补写附录 appendix.md」 / 「附录文件 appendix.md 已写入」")
    asyncio.run(loop_handler.handle_add(parsed, cli))

    assert calls, "/goal add 后必须重跑内层 ReAct"
    assert lm.done is True
    assert lm.exit_reason == "all_done"
    assert len(lm.tasks) == 2 and all(t["done"] for t in lm.tasks)
    assert all(c["satisfied"] for c in lm.conditions)


# ---------------------------------------------------------------------------
# P4: 卡死检测提前停（task_stuck）
# ---------------------------------------------------------------------------

def test_task_stuck_early_stop(quiet_gate, monkeypatch):
    """P4: XIAOLEI_LOOP_STUCK_MAX=2 → 同一任务连续 2 轮失败 → task_stuck 提前停。

    对标 Claude Code「卡住了不要无限试，停下来问用户」。
    """
    monkeypatch.setenv("XIAOLEI_LOOP_STUCK_MAX", "2")
    lm = LoopManager("u-p4", "s-p4")
    lm.start_loop(["写报告"], [], max_iterations=10)
    cli = _cli("u-p4", "s-p4", lm)

    async def fake(task_desc):
        return {"success": False, "answer": "", "tool_results": []}

    asyncio.run(_run_loop(cli, lm, fake))

    assert lm.done is True
    assert lm.exit_reason == "task_stuck", f"实得 {lm.exit_reason!r}"
    assert lm.iteration == 2  # 2 轮就停，没烧到 max_iterations=10


# ---------------------------------------------------------------------------
# P5: 墙钟上限（wall_cap_reached）
# ---------------------------------------------------------------------------

def test_wall_cap_reached(quiet_gate, monkeypatch):
    """P5: XIAOLEI_LOOP_WALL_CAP_S 极小 → 还没完成就到点 → wall_cap_reached。"""
    monkeypatch.setenv("XIAOLEI_LOOP_WALL_CAP_S", "0.05")
    lm = LoopManager("u-p5", "s-p5")
    lm.start_loop(["写报告"], [], max_iterations=100)
    cli = _cli("u-p5", "s-p5", lm)

    async def slow(task_desc):
        import time as _t

        _t.sleep(0.2)
        return {"success": False, "answer": "", "tool_results": []}

    asyncio.run(_run_loop(cli, lm, slow))

    assert lm.done is True
    assert lm.exit_reason == "wall_cap_reached", f"实得 {lm.exit_reason!r}"


# ---------------------------------------------------------------------------
# P6: 跨会话续接（resume_loop 还原 _stuck / tasks / conditions）
# ---------------------------------------------------------------------------

def test_resume_loop_restores_state_and_drives_to_all_done(ledger_env, monkeypatch, quiet_gate):
    """P6: 会话 A 持久化 → 会话 B resume_loop 还原 _stuck/tasks/conditions →
    继续驱动至 all_done。

    对标 Claude Code「跨会话续接，不从头重做」。
    """
    user_id, session_a = "u-p6", "sess-a"
    lm_a = LoopManager(user_id, session_a)
    lm_a.start_loop(["写报告"], ["文件 report.md 已写入"], max_iterations=5)
    cli_a = _cli(user_id, session_a, lm_a)

    _install_run_react(monkeypatch, [_write_result("/tmp/xiaolei_p6/report.md")])
    asyncio.run(_run_loop(cli_a, lm_a))
    # lm_a 应已 all_done（文件已写入 → 条件满足）
    assert lm_a.done is True and lm_a.exit_reason == "all_done"

    loop_id = lm_a.loop_id

    # 会话 B：resume_loop 还原
    restored = loop_continuation.resume_loop(loop_id, user_id, "sess-b")
    assert restored is not None
    assert restored["loop_id"] == loop_id
    assert restored["session_id"] == "sess-b"
    assert restored["resumed"] is True
    assert restored["watch"] is False

    lm_b = LoopManager(user_id, "sess-b")
    lm_b.restore_from_state(restored)
    assert lm_b.loop_id == loop_id
    assert lm_b.tasks == lm_a.tasks
    assert lm_b.conditions == lm_a.conditions
    assert lm_b._stuck == lm_a._stuck

    # 会话 B 继续驱动（任务已 done、条件已 satisfied → 立即 all_done）
    cli_b = _cli(user_id, "sess-b", lm_b)
    asyncio.run(_run_loop(cli_b, lm_b))
    assert lm_b.done is True
    assert lm_b.exit_reason == "all_done"


# ---------------------------------------------------------------------------
# P7: 验证器证据门阻断假完成
# ---------------------------------------------------------------------------

def test_verification_issue_blocks_all_done(ledger_env, monkeypatch):
    """P7: verification_issue 返回非 None（有验证问题）→ 条件不判满足，
    走修复机制，不假 all_done，直到 max_iterations_reached。

    对标 Claude Code「验证器失败时不判完成，必须修复后重跑」。
    """
    monkeypatch.setenv("XIAOLEI_QUALITY_GATE", "0")

    def verifier_issue(ctx, ans):
        return {"kind": "verify_failed", "message": "验证器未通过"}

    monkeypatch.setattr(loop_handler, "verification_issue", verifier_issue)

    lm = LoopManager("u-p7", "s-p7")
    lm.start_loop(["写报告"], ["文件 report.md 已写入"], max_iterations=3)
    cli = _cli("u-p7", "s-p7", lm)

    _install_run_react(monkeypatch, [_write_result("/tmp/xiaolei_p7/report.md")])
    asyncio.run(_run_loop(cli, lm))

    assert lm.done is True
    assert lm.exit_reason == "max_iterations_reached", f"实得 {lm.exit_reason!r}"
    assert lm.conditions[0]["satisfied"] is False  # 验证器有问题 → 不判满足
