"""回归守卫: LoopDetectionMiddleware Layer 5 / 6a / 6b 改"事实锚定" (2026-10-19)。

大方向 (参考 OpenCode 源码哲学):
  防死循环的信号应该是"事实"(世界有没有变化 / 有没有进展), 而不是"次数"(你调了
  几次)。OpenCode 写工具成功后刷新"最后读取时间戳", 编辑前校验 mtime — 拦的是
  "你的知识过期了", 自己写过的自动放行, 外部改动才拦; 天然零误伤合法进展。

小雷版旧实现"数次数", 导致两类事故 (见
/Volumes/应用及项目扩展/Hermes执行记录/2026-10-19-百度热搜执行流程分析与修复方案.md):
  · Layer 5 — LLM 合法地反复 write_file 改报告 (每次内容都在变 = 有进展),
    被"写 10 次"硬杀, 已填完的报告被误杀, 用户拿到回退"备用画"。
  · Layer 6a — LLM 读 README 5 次 (其中多次是工具层返回 "[已读] 占位"的重复读,
    且中间还读了别的文件), 被"读 5 次无写入"硬杀。

本次重构 (middlewares.py):
  · Layer 5  — 只数"连续无进展写": 结果含 "文件内容相同，无需写入" → 该路径 +1;
    写成功且内容变化 → 清零。阈值 warn@5 / hard@10 不变, 但语义 = "连续 10 次
    写同内容"才杀。write_file 的纯次数上限 (Layer 2) 同步抬到 warn=12/hard=30,
    否则"10 次内容在变的写"仍会被纯次数硬杀。
  · Layer 6a — 只数"连续无进展读": 结果含 [已读]/[CACHED] 占位 → +1;
    真实内容 或 [文件已变更] → 清零该路径; 读失败 → 计入但保留探查豁免;
    成功 write/edit → 全清; 本批跨 ≥2 文件 **且有进展读** → 降级不硬杀;
    本批跨 ≥2 文件但**全占位** → 不降级, 照常硬杀 (2026-10-19 效果评估收窄:
    两文件交替刷占位是"世界没变"的真死循环, 不该被 distinct≥2 稀释)。
  · Layer 6b — 同一目录 shell 输出与上次【不同】(有新信息) → 清零该目录计数;
    输出【相同】才累计。

守卫方式: 真实驱动 LoopDetectionMiddleware.on_plan_check(ctx) (真 RunContext
+ 真 tool_results 落账), 不 mock 中间件; hermetic (tmp_path), 不碰真实家目录,
不打外网。
"""
import json
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.multi_agent_v2.agents.middleware import RunContext
from core.multi_agent_v2.agents.middlewares import LoopDetectionMiddleware


# ── 夹具 ────────────────────────────────────────────────────────────────

# 工具层在"内容未变"时返回的占位文本 (无进展写信号)
NO_PROGRESS_WRITE = "✅ 文件内容相同，无需写入: report.html"
# read_file 工具层对"重复读、无新信息"返回的两种占位标记
READ_PLACEHOLDER_READ = "[已读] 'x.md' 内容已在上下文中（已读 3 次）。"
READ_PLACEHOLDER_CACHED = "[CACHED] '/abs/x' 的内容已在上面提供。继续分析，不要再读这个文件。"
# read_file 工具层对"文件有变化、返回最新全文"的标记
READ_FILE_CHANGED = "[文件已变更] 'x.md' 自上次读取后有变化（返回最新全文）。规则可能已更新。"


def _ctx(task="事实锚定循环守卫"):
    ctx = RunContext(task)
    ctx.tool_results = []
    ctx._pending_tool_calls = []
    return ctx


def _write_pending(path, content):
    return [{"function": {"name": "write_file",
                          "arguments": json.dumps({"path": str(path), "content": content})}}]


def _write_result(path, text="ok"):
    return {"tool_call": {"name": "write_file",
                          "arguments": {"path": str(path), "content": "c"}},
            "success": True, "result": text, "quality": "ok"}


def _read_pending(path):
    return [{"function": {"name": "read_file",
                          "arguments": json.dumps({"path": str(path)})}}]


def _read_result(path, text):
    return {"tool_call": {"name": "read_file", "arguments": {"path": str(path)}},
            "success": True, "result": text, "quality": "ok"}


# ════════════════════════════════════════════════════════════════════════
# Layer 5 — 写: 有进展 (内容在变) 不杀 / 无进展 (内容未变) 才杀
# ════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_write_same_path_10_times_with_progress_not_killed(tmp_path):
    """1) 同一路径 write_file 10 次, 每次内容都不同 (成功写) → 不硬杀。

    旧实现按"写 10 次"纯次数硬杀 (百度热搜事故); 新口径"内容在变 = 有进展"。
    """
    p = tmp_path / "baidu_hot_search_report.html"
    mw = LoopDetectionMiddleware()
    ctx = _ctx("搜索百度热搜")
    hook = None
    for i in range(10):
        ctx._pending_tool_calls = _write_pending(p, f"第 {i} 版全文: " + ("内容" * (i + 1)))
        hook = await mw.on_plan_check(ctx)
        assert ctx.interrupted is False, (
            f"第 {i + 1} 次'内容在变'的写被硬杀 — 事实锚定失效: {ctx.interrupted_reason!r}")
        assert "write_file 写入" not in (ctx.last_error or ""), (
            f"合法进展写触发 Layer 5 硬杀: {ctx.last_error!r}")
        ctx.tool_results.append(_write_result(p, f"✅ 已写入 {p} ({i} 字符)"))
        ctx._pending_tool_calls = []

    assert ctx.interrupted is False, "10 次内容在变的写被硬杀 (百度热搜误杀回归)"
    assert not any("write_file 写入" in w for w in ctx.warnings), (
        f"合法进展写不应发出 Layer 5 写循环警告: {ctx.warnings}")
    assert hook is None or hook.jump_to == "continue"


@pytest.mark.asyncio
async def test_write_same_path_10_times_no_progress_hard_killed(tmp_path):
    """2) 同一路径连续 10 次"内容相同占位" → 硬杀 (真死循环)。

    结果含工具层占位 "文件内容相同，无需写入" = 无进展写。
    """
    p = tmp_path / "stuck.html"
    mw = LoopDetectionMiddleware()
    ctx = _ctx("卡死任务")
    hook = None
    for i in range(10):
        ctx._pending_tool_calls = _write_pending(p, "同样的一坨内容")
        hook = await mw.on_plan_check(ctx)
        if ctx.interrupted:
            break
        ctx.tool_results.append(_write_result(p, NO_PROGRESS_WRITE))
        ctx._pending_tool_calls = []

    assert ctx.interrupted is True, "连续 10 次'内容未变'写必须硬杀"
    assert hook is not None and hook.jump_to == "end", (
        f"无进展写硬杀应 jump_to=end, 实际 {getattr(hook, 'jump_to', None)!r}")
    assert "循环检测" in ctx.last_error and "write_file 写入" in ctx.last_error, (
        f"Layer 5 硬杀文案应含'循环检测/write_file 写入', 实际 {ctx.last_error!r}")


@pytest.mark.asyncio
async def test_write_progress_after_no_progress_streak_resets(tmp_path):
    """补充: 无进展写累计到 4 次后, 一次"内容变化"的写 → 清零, 不硬杀。"""
    p = tmp_path / "report.html"
    mw = LoopDetectionMiddleware()
    ctx = _ctx()
    for _ in range(4):
        ctx._pending_tool_calls = _write_pending(p, "同内容")
        await mw.on_plan_check(ctx)
        ctx.tool_results.append(_write_result(p, NO_PROGRESS_WRITE))
        ctx._pending_tool_calls = []
    # 每轮 check 只扫"上轮新增"结果 → 补一次 check 让第 4 条入账
    await mw.on_plan_check(ctx)
    key = f"write:{p}"
    assert mw._write_no_progress.get(key) == 4, mw._write_no_progress

    # 一次有进展的写落账 → 清零
    ctx.tool_results.append(_write_result(p, f"✅ 已写入 {p} (带新数据, 999 字符)"))
    await mw.on_plan_check(ctx)
    assert not mw._write_no_progress.get(key), (
        f"有进展写未清零无进展计数: {mw._write_no_progress}")

    # 之后继续保持有进展 → 永不硬杀
    for i in range(10):
        ctx._pending_tool_calls = _write_pending(p, f"v{i}")
        hook = await mw.on_plan_check(ctx)
        assert ctx.interrupted is False
        ctx.tool_results.append(_write_result(p, f"✅ 已写入 {p} (v{i})"))
        ctx._pending_tool_calls = []


# ════════════════════════════════════════════════════════════════════════
# Layer 6a — 读: 无进展占位才累计硬杀 / 真实内容与穿插读不杀
# ════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
@pytest.mark.parametrize("placeholder", [READ_PLACEHOLDER_READ, READ_PLACEHOLDER_CACHED])
async def test_read_same_file_5_times_placeholder_hard_killed(tmp_path, placeholder):
    """3) 同一文件读 5 次, 每次结果都是"内容未变"占位 → 硬杀。"""
    f = tmp_path / "README.md"
    f.write_text("readme\n")
    mw = LoopDetectionMiddleware()
    ctx = _ctx("卡死读")
    hook = None
    for i in range(5):
        ctx._pending_tool_calls = _read_pending(f)
        hook = await mw.on_plan_check(ctx)
        if ctx.interrupted:
            break
        ctx.tool_results.append(_read_result(f, placeholder))
        ctx._pending_tool_calls = []

    assert ctx.interrupted is True, (
        f"连续'内容未变占位'读必须硬杀 (占位={placeholder!r})")
    assert hook is not None and hook.jump_to == "end"
    assert ctx.exit_reason == "loop_check_force_stop"
    assert "强制停止" in ctx.interrupted_reason


@pytest.mark.asyncio
async def test_read_same_file_5_times_real_content_not_killed(tmp_path):
    """4a) 同一文件读 5 次, 但结果是真实内容 → 有进展 → 不硬杀。"""
    f = tmp_path / "README.md"
    f.write_text("readme\n")
    mw = LoopDetectionMiddleware()
    ctx = _ctx()
    for i in range(5):
        ctx._pending_tool_calls = _read_pending(f)
        await mw.on_plan_check(ctx)
        ctx.tool_results.append(_read_result(f, f"# README\n第 {i} 段真实内容..."))
        ctx._pending_tool_calls = []

    assert ctx.interrupted is False, "真实内容读被误判为无进展死循环"
    assert not any("同文件循环" in w for w in ctx.warnings), ctx.warnings


@pytest.mark.asyncio
async def test_read_file_changed_marker_not_killed(tmp_path):
    """4b) 结果带 [文件已变更] 标记 (返回最新全文) → 有进展 → 不硬杀。"""
    f = tmp_path / "config.md"
    f.write_text("c\n")
    mw = LoopDetectionMiddleware()
    ctx = _ctx()
    for i in range(5):
        ctx._pending_tool_calls = _read_pending(f)
        await mw.on_plan_check(ctx)
        ctx.tool_results.append(_read_result(f, READ_FILE_CHANGED))
        ctx._pending_tool_calls = []

    assert ctx.interrupted is False, "[文件已变更] 最新全文读被误判为死循环"


@pytest.mark.asyncio
async def test_read_interleaved_other_file_not_hard_killed(tmp_path):
    """4c) 反复读同一文件 (占位), 但中间穿插读了别的文件且**读到了真东西** → 不硬杀。

    新口径下"本批跨 ≥2 文件 + 至少一次有进展读"= 真·广度探索 → 撞 5 次阈值时
    降级为强制作结 (对比 4d: 全占位跨文件仍硬杀)。
    """
    a = tmp_path / "README.md"
    b = tmp_path / "other.md"
    a.write_text("a\n")
    b.write_text("b\n")
    mw = LoopDetectionMiddleware()
    ctx = _ctx()
    hook = None
    for i in range(5):
        ctx._pending_tool_calls = _read_pending(a) + _read_pending(b)
        hook = await mw.on_plan_check(ctx)
        assert ctx.interrupted is False, (
            f"穿插读别的文件仍被硬杀 (claude-code README 误杀回归): {ctx.interrupted_reason!r}")
        ctx.tool_results.append(_read_result(a, READ_PLACEHOLDER_READ))
        ctx.tool_results.append(_read_result(b, f"# other\n第 {i} 版真实内容"))
        ctx._pending_tool_calls = []

    assert ctx.interrupted is False
    assert hook is None or hook.jump_to == "continue"


@pytest.mark.asyncio
async def test_two_files_alternating_all_placeholder_hard_killed(tmp_path):
    """4d) 两文件交替「占位读」(世界完全没变) → 硬杀 (真死循环)。

    2026-10-19 效果评估收窄洞: 上一轮把 distinct≥2 降级放开给所有 agent 后,
    "两文件交替重读、两边都返回 [已读] 占位" 被误当广度探索 → 全程不杀。
    世界没变就是死循环 — 只有"本批至少一次有进展读"才算广度探索。
    """
    a = tmp_path / "a.md"
    b = tmp_path / "b.md"
    a.write_text("a\n")
    b.write_text("b\n")
    mw = LoopDetectionMiddleware()
    ctx = _ctx("两文件交替空转")
    hook = None
    for i in range(5):
        ctx._pending_tool_calls = _read_pending(a) + _read_pending(b)
        hook = await mw.on_plan_check(ctx)
        if ctx.interrupted:
            break
        ctx.tool_results.append(_read_result(a, READ_PLACEHOLDER_READ))
        ctx.tool_results.append(_read_result(b, READ_PLACEHOLDER_CACHED))
        ctx._pending_tool_calls = []

    assert ctx.interrupted is True, (
        "两文件交替全占位读 (世界没变) 必须硬杀 — distinct≥2 不得稀释真死循环")
    assert hook is not None and hook.jump_to == "end", (
        f"全占位跨文件应硬杀 end, 实际 {getattr(hook, 'jump_to', None)!r}")
    assert "强制停止" in ctx.interrupted_reason


@pytest.mark.asyncio
async def test_two_files_alternating_with_progress_downgraded(tmp_path):
    """4e) 两文件交替读, 但至少一个文件读到真实内容 → 不硬杀 (降级强制作结)。"""
    a = tmp_path / "a.md"
    b = tmp_path / "b.md"
    a.write_text("a\n")
    b.write_text("b\n")
    mw = LoopDetectionMiddleware()
    ctx = _ctx("交替探查")
    hook = None
    for i in range(5):
        ctx._pending_tool_calls = _read_pending(a) + _read_pending(b)
        hook = await mw.on_plan_check(ctx)
        assert ctx.interrupted is False, (
            f"有进展读的交替探查被硬杀: {ctx.interrupted_reason!r}")
        ctx.tool_results.append(_read_result(a, READ_PLACEHOLDER_READ))
        ctx.tool_results.append(_read_result(b, f"# b\n第 {i} 版真实内容"))
        ctx._pending_tool_calls = []

    assert ctx.interrupted is False
    assert hook is None or hook.jump_to == "continue"


# ════════════════════════════════════════════════════════════════════════
# Layer 6b — 目录语义循环: 输出变化 = 有进展, 不累计
# ════════════════════════════════════════════════════════════════════════

def _shell_result(cmd, out):
    return {"tool_call": {"name": "execute_shell", "arguments": {"command": cmd}},
            "success": True, "result": out}


@pytest.mark.asyncio
async def test_dir_shell_output_change_does_not_accumulate(tmp_path):
    """5) 同目录 shell 输出每次不同 (有新信息) → 不累计 (Layer 6b 进展锚定)。

    对比: 输出完全一样的重复 find 仍会累计 (由
    test_regress_semantic_loop_window_recount 的硬杀红线守住)。
    """
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "f0.py").write_text("x")

    mw = LoopDetectionMiddleware()
    ctx = _ctx("探查")
    for i in range(4):
        ctx._pending_tool_calls = [{"function": {"name": "execute_shell",
                                                 "arguments": json.dumps({"command": f"echo r{i}"})}}]
        await mw.on_plan_check(ctx)
        ctx.tool_results.append(_shell_result(f"find {proj} -name '*.py'", f"第 {i} 次不同的输出\n"))
        ctx.tool_results.append({"tool_call": {"name": "read_file", "arguments": {"path": str(proj / "f0.py")}},
                                 "success": True, "result": f"真实内容 {i}\n"})
        ctx._pending_tool_calls = []

    state = mw._semantic_loop_states.get(str(proj))
    assert state is not None, "find 应被归属到目录"
    assert state["shell_count"] == 1, (
        f"输出变化的目录探查被错误累计: shell_count={state['shell_count']} "
        f"(进展锚定失效 — 每次输出都不同应清零重数)")
    assert ctx.interrupted is False, (
        f"输出变化的目录探查被硬杀: {ctx.interrupted_reason!r}")


@pytest.mark.asyncio
async def test_dir_shell_identical_output_still_accumulates(tmp_path):
    """反例红线: 同目录 shell 输出完全一样 (世界没变) → 仍累计, 不因锚定而放空。"""
    proj = tmp_path / "proj2"
    proj.mkdir()
    (proj / "f0.py").write_text("x")

    mw = LoopDetectionMiddleware()
    ctx = _ctx("死循环探查")
    ctx.tool_results = [_shell_result(f"find {proj} -name '*.py' -v{i}", "同样的输出") for i in range(3)]
    mw._semantic_scan_offset = 0
    ctx._pending_tool_calls = [{"function": {"name": "execute_shell",
                                             "arguments": json.dumps({"command": "echo x"})}}]
    await mw.on_plan_check(ctx)
    state = mw._semantic_loop_states.get(str(proj))
    assert state is not None and state["shell_count"] == 3, (
        f"输出相同的重复探查应累计: {state}")
