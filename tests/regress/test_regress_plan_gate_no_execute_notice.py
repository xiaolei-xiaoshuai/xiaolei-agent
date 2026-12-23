"""守卫: plan_gate._notice_no_execute 打印的落盘路径等于当前会话 sid。

根因 (2026-11-21 用户现场):
cli/plan_gate._notice_no_execute() 调用 plan_file_path('') 生成 default.md，
导致「不执行」分支打印的落盘路径始终是 ~/.xiaolei/plans/default.md，
而不是当前会话真实写入的 ~/.xiaolei/plans/<sid>.md。

守卫点:
  1. _notice_no_execute(sid) 包含 <sid>.md，不含 default.md。
  2. _notice_no_execute("") 仍安全 fallback 到 default.md（不崩溃）。
  3. run_plan_gate 内两处调用必须传入 session_id（源码结构守卫）。
"""
import re
import pytest

from cli import plan_gate


def test_notice_includes_session_path(monkeypatch):
    from core.multi_agent_v2.agents import plan_mode_gate
    monkeypatch.setattr(
        plan_mode_gate, "plan_file_path",
        lambda sid: f"/mock/plans/{sid or 'default'}.md",
    )
    msg = plan_gate._notice_no_execute("mysid")
    assert "mysid.md" in msg, "应包含当前会话 sid 的路径"
    assert "default.md" not in msg, "不应出现 default.md 兜底路径"


def test_notice_empty_sid_uses_default_fallback(monkeypatch):
    from core.multi_agent_v2.agents import plan_mode_gate
    monkeypatch.setattr(
        plan_mode_gate, "plan_file_path",
        lambda sid: f"/mock/plans/{sid or 'default'}.md",
    )
    msg = plan_gate._notice_no_execute("")
    assert "default.md" in msg, "空 sid 应 fallback 到 default.md，不崩溃"


def test_run_plan_gate_passes_session_id_to_notice():
    """源码结构守卫: run_plan_gate 里 _notice_no_execute 的两处调用
    必须传入 session_id（不能写裸调用 _notice_no_execute()）。"""
    src = open(plan_gate.__file__, encoding="utf-8").read()
    # 找出所有 _notice_no_execute( 调用
    calls = re.findall(r"_notice_no_execute\(([^)]*)\)", src)
    # 函数定义本身有一处 (def _notice_no_execute(...))，调用点应为 2 处传参
    call_points = [c for c in calls if c.strip() and c.strip() != "session_id: str = \"\""]
    assert len(call_points) >= 2, (
        f"run_plan_gate 应至少 2 处调用 _notice_no_execute 并传 session_id，"
        f"实际调用点: {call_points}"
    )
    for cp in call_points:
        assert "session_id" in cp, (
            f"调用点 {cp!r} 未传入 session_id，会打印 default.md 兜底路径"
        )
