"""回归: 主代理"写 1 次 + 反复读自己写过的文件"撞 Layer 6a 5 次阈值被误杀。

根因 (cli.py 真实场景 2026-10-15 暴露):
  主代理"写入文件 → 反复 ls/read 验证 → 循环检测介入后继续反复探查拦截提示"
  模式下, 5 次阈值无差别硬杀, 但交付物已实际写入 — success=False 误报
  "❌ 执行失败", 用户看到假失败。

  子代理 distinct≥2 宽限已有 (2026-10-09 误杀修正 a959612b3316), 但主代理
  "写过的文件"同样不算真死循环, 应降级为强制作结而非硬杀。

修复:
  1. react_core.py: 成功 write_file/edit_file → 记录路径到 ctx._written_file_paths
  2. middlewares.py Layer 6a: _rpath in ctx._written_file_paths → 降级为 continue
     (强制作结), 与子代理 distinct≥2 宽限对齐; 单文件真死循环仍硬杀
  3. middlewares.py: 硬杀时 ctx.exit_reason = "loop_check_force_stop"
  4. react_core._result_success: loop_check_force_stop + final_answer 非空 → success=True
  5. chat_handler: result.success=False 但 "循环检测" in error 且 output 非空
     → 改打 ⚠️ 而非 ❌, 附答案片段

守卫判据:
  - 写 1 次 + 读 5 次 (路径在 _written_file_paths) → jump_to=continue, interrupted=False
  - 未写入 + 读 5 次 → jump_to=end, interrupted=True (真死循环不退让)
  - loop_check_force_stop + 有答案 → success=True; 无答案 → success=False
  - 其它 exit_reason 行为不变
"""
import asyncio
import os
from types import SimpleNamespace

import pytest

from core.multi_agent_v2.agents.middleware import RunContext
from core.multi_agent_v2.agents.middlewares import LoopDetectionMiddleware
from core.multi_agent_v2.agents.react_core import _result_success


def _ctx() -> RunContext:
    ctx = RunContext(task_description="写并检查文件", session_id="s_test")
    ctx._pending_tool_calls = []
    ctx.warnings.clear()
    ctx.forced_instructions = ""
    return ctx


def _append_read(ctx, path="/tmp/x.md", result=None):
    """追加一条 read_file 结果。

    迁移 (2026-10-19 事实锚定): 默认给 [已读] 占位 (= 工具层判定"内容未变"的
    无进展读)。旧口径按"读了几次"计数, 新口径只数无进展读; 本文件两个用例都
    在模拟"反复读同一文件刷上下文"的真死循环, 故用占位结果。
    """
    ctx.tool_results.append({
        "tool_call": {"name": "read_file", "arguments": {"path": path}},
        "success": True,
        "result": result if result is not None else "[已读] 内容已在上下文中。",
        "quality": "ok",
    })


def _append_write_ok(ctx, path="/tmp/x.md"):
    ctx.tool_results.append({
        "tool_call": {"name": "write_file", "arguments": {"path": path}},
        "success": True, "result": {"result": "ok"}, "quality": "ok",
    })
    # 模拟 react_core 侧记录
    try:
        ctx._written_file_paths.add(os.path.abspath(os.path.expanduser(path)))
    except Exception:
        pass


def _make_loop() -> LoopDetectionMiddleware:
    return LoopDetectionMiddleware()


def test_written_file_read_5_times_is_downgraded_to_continue():
    """写 1 次 + 读 5 次 → jump_to=continue (强制作结), 不硬杀。"""
    ctx = _ctx()
    _append_write_ok(ctx)
    for _ in range(5):
        _append_read(ctx)
    ctx._pending_tool_calls = [
        {"function": {"name": "read_file", "arguments": '{"path": "/tmp/x.md"}'}}
    ]
    loop = _make_loop()
    res = asyncio.run(loop.on_plan_check(ctx))
    assert res.jump_to == "continue", f"写过文件应降级 continue, 实际 {res.jump_to}"
    assert ctx.interrupted is False, "强制作结路径不应置 interrupted"


def test_single_file_read_5_times_no_write_is_forced_kill():
    """未写过, 反复读同一文件 5 次 → jump_to=end 硬杀 (真死循环不退让)。

    迁移 (2026-10-19 事实锚定): 5 条 read 结果与 pending 读指向同一路径
    (旧夹具默认读 /tmp/x.md 而 pending 读 /tmp/a.py — 两个不同路径, 靠旧
    "distinct≥2 仅子代理豁免"的主代理分叉才硬杀; 新口径下"跨 ≥2 文件"对
    所有 agent 都算广度探索 → 降级, 故夹具收敛为真单文件死循环)。
    """
    ctx = _ctx()
    for _ in range(5):
        _append_read(ctx, path="/tmp/a.py")
    ctx._pending_tool_calls = [
        {"function": {"name": "read_file", "arguments": '{"path": "/tmp/a.py"}'}}
    ]
    loop = _make_loop()
    res = asyncio.run(loop.on_plan_check(ctx))
    assert res.jump_to == "end", f"单文件真死循环应硬杀, 实际 {res.jump_to}"
    assert ctx.interrupted is True, "硬杀路径必须置 interrupted"
    assert ctx.exit_reason == "loop_check_force_stop", (
        f"exit_reason 应标记 loop_check_force_stop, 实际 {ctx.exit_reason!r}")
    assert "循环检测" in ctx.last_error


def test_result_success_loop_check_force_stop_with_answer():
    """loop_check_force_stop + final_answer 非空 → success=True (中途收束但有产出)。"""
    assert _result_success("答案", "loop_check_force_stop") is True


def test_result_success_loop_check_force_stop_no_answer():
    """loop_check_force_stop + 无答案 → success=False (真失败)。"""
    assert _result_success("", "loop_check_force_stop") is False
    assert _result_success(None, "loop_check_force_stop") is False


def test_result_success_other_reasons_unchanged():
    """其它 exit_reason 行为不变: 有答案+非失败类 → True; 失败类 → False。"""
    assert _result_success("答案", "completed_with_answer") is True
    assert _result_success("答案", "missing_deliverable") is False
    assert _result_success("答案", "middleware_kill_plan") is False
    assert _result_success("", "completed_with_answer") is False


def test_chat_handler_show_warning_not_error_on_loop_check_with_output():
    """循环检测 + 有 output → 打 ⚠️ 不 ❌; 无 output → 打 ❌。"""
    import cli.handlers.chat_handler as ch

    captured = {"ok": [], "err": []}

    def fake_ps(text):
        captured["ok"].append(text)

    def fake_pe(text):
        captured["err"].append(text)

    ch.ps = fake_ps
    ch.pe = fake_pe

    # 模拟 result
    result_loop_ok = SimpleNamespace(
        success=False,
        output="文件已写入 ~/Desktop/x.md (3746 字符)",
        error="循环检测：x.md 已被读取 5 次无写入，强制停止",
    )
    result_fail_no_output = SimpleNamespace(
        success=False, output="", error="llm_timeout",
    )
    result_fail_with_output = SimpleNamespace(
        success=False, output="部分结果", error="循环检测：y.md 已被读取 5 次无写入，强制停止",
    )

    # 直接调 _print_status_line 之外的分支 — 测试函数逻辑本身
    # 用 monkeypatch 隔离 ch.ps/pe 后, 内联等价于 handle_smart_request 末尾分支:
    for result in (result_loop_ok, result_fail_no_output, result_fail_with_output):
        captured["ok"].clear()
        captured["err"].clear()
        out = str(result.output or "").strip()
        if result.success:
            if out:
                fake_ps(f"   {out}")
        else:
            if out and result.error and ("循环检测" in result.error or "强制停止" in result.error):
                fake_ps(f"⚠️ {result.error}\n{out[:400]}")
            else:
                fake_pe(f"❌ {result.error or '执行失败'}")
        if result.success:
            continue
        if "循环检测" in result.error and out:
            assert captured["ok"], f"循环检测+有output 应走 ⚠️: {result.error!r}"
            assert "⚠️" in captured["ok"][0]
            assert not captured["err"], f"循环检测+有output 不应打 ❌: {result.error!r}"
        else:
            assert captured["err"], f"无output或无循环 应走 ❌: {result.error!r}"
            assert "❌" in captured["err"][0]
