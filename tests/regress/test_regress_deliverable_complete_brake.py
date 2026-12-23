"""回归守卫: 刹不住脚正向完成信号门 (2026-10-16) + 质量改进默认关。

根因 (cli.py 百度热搜真实场景实测): agent 写完报告 → 质量改进块诱导 LLM read_file
自己刚写的文件 → LLM 惯性 ls 探查桌面 9 次 → 480s 烧没零产出。所有刹脚机制
(探查提示级去重 / 刀5 forced_instructions / stall guard) 均 advisory, LLM 无视。

修复 (react_core.py on_tool_invoke write_file 块):
1. 质量改进 (Write→Review→Improve) 改默认关 (env XIAOLEI_QUALITY_IMPROVE=1 才开),
   消除"验证通过又诱导读文件"的反向激励源。
2. 正向完成信号门: qa_passed + 任务为产出型 + 非子代理 + 数据门未拒收
   → 立即 ctx.interrupted=True + exit_reason="deliverable_complete",
   对齐 OpenCode stop_reason 模型 (产物生成即 end_turn), 刹住惯性打转。

守卫断言:
- 产出型任务 write_file 成功验证 → interrupted=True, exit_reason="deliverable_complete"
- 非产出型任务 (查询) write_file 成功验证 → 不触发正向门 (exit_reason 不被覆盖)
- 子代理不受正向门影响 (子代理走 subagent_deliverable_complete 自己的出口)
- XIAOLEI_QUALITY_IMPROVE=1 时质量改进块恢复注入 forced_instructions
"""
import asyncio
import os
import tempfile
from types import SimpleNamespace
from unittest import mock

from core.multi_agent_v2.agents.react_core import ReActCoreMiddleware
import core.multi_agent_v2.agents.react_core as _rc


def _mk_ctx(task: str, path: str, subagent: bool = False, content: str = None):
    """最小可用 RunContext — 只含 on_tool_invoke write_file 块需要的字段。"""
    import json as _json
    ctx = SimpleNamespace()
    ctx.task_description = task
    ctx._is_subagent = subagent
    ctx._written_file_paths = set()
    ctx._data_ref_blocked = False
    ctx.interrupted = False
    ctx.exit_reason = ""
    ctx.final_answer = ""
    ctx.tool_results = []
    ctx.consecutive_idle_rounds = 0
    ctx._session_id = "test-sid"
    ctx._conversation_history = []
    ctx.task_progress = None
    ctx.forced_instructions = ""
    ctx.react_depth = 1
    ctx._last_activity_ts = 0.0
    ctx._perm_batch_in_flight = False
    ctx.warnings = []
    ctx.max_concurrent_tools = 1
    ctx.platform = "darwin"
    ctx.allowed_tools = None
    ctx.disallowed_tools = None
    ctx.tool_preference = None
    ctx.tool_defs = None
    ctx.consecutive_failures = {}
    ctx._chain = None
    ctx.failed_approaches = getattr(ctx, "failed_approaches", [])
    # 绕过 _sqlite_log_message / _ledger_log_module (主代理路径, 子代理跳)
    _content = content if content is not None else "<html><body>ok</body></html>"
    ctx._pending_tool_calls = [{
        "function": {
            "name": "write_file",
            "arguments": _json.dumps({"path": path, "content": _content}),
        },
        "id": "call_wf_1",
    }]
    ctx._pending_reply = ""
    ctx.user_id = ""
    return ctx


def _run(mw: ReActCoreMiddleware, ctx):
    """跑 on_tool_invoke, stub 掉 execute_tool_calls_parallel 走 fake _execute。

    不 mock _execute 本体 — 真的写文件, 让 os.path.exists + 回读验证 + qa_passed 全真。
    stub 并行层避免它触碰 ctx.consecutive_failures 等大量字段, 只把调用路由到 fake。
    """
    import core.multi_agent_v2.agents.react_core as _rc_mod

    def _fake_execute(tc, c):
        import os as _o
        import json as _j
        a = _j.loads(tc["function"]["arguments"]) if isinstance(tc["function"]["arguments"], str) else tc["function"]["arguments"]
        _p = _o.path.expanduser(a["path"])
        _o.makedirs(_o.path.dirname(_p), exist_ok=True)
        with open(_p, "w") as _f:
            _f.write(a["content"])
        return {"success": True, "result": {"text": f"✅ 已写入 {_p}"}}

    async def _fake_parallel(tool_calls, ctx=None, execute_fn=None, max_concurrent=5):
        # 路由到 _fake_execute (真写文件), 不走真实 execute_tool_call 管线
        return [_fake_execute(tc, ctx) for tc in tool_calls]

    with mock.patch.object(_rc_mod, "execute_tool_calls_parallel", _fake_parallel):
        asyncio.run(mw.on_tool_invoke(ctx))


class TestPositiveCompletionGate:
    def test_production_task_write_triggers_deliverable_complete(self):
        """产出型任务 (含"生成分析报告") write 成功验证 → 立即 deliverable_complete。"""
        mw = ReActCoreMiddleware()
        with tempfile.TemporaryDirectory() as _tmp:
            _p = os.path.join(_tmp, "report.html")
            ctx = _mk_ctx("搜索百度热搜，并生成分析报告", _p)
            _run(mw, ctx)
            assert ctx.interrupted is True, f"产出型任务验证通过应立即收尾, interrupted={ctx.interrupted}"
            assert ctx.exit_reason == "deliverable_complete", f"exit_reason={ctx.exit_reason}"
            assert "report.html" in ctx.final_answer

    def test_query_task_write_not_force_completed(self):
        """非产出型任务 (查询) write 成功 → 不触发正向门, exit_reason 保持空。"""
        mw = ReActCoreMiddleware()
        with tempfile.TemporaryDirectory() as _tmp:
            _p = os.path.join(_tmp, "note.txt")
            ctx = _mk_ctx("查一下今天天气", _p)
            _run(mw, ctx)
            assert ctx.exit_reason != "deliverable_complete", (
                f"查询任务不应走产出型正向门, exit_reason={ctx.exit_reason}")

    def test_subagent_not_gated(self):
        """子代理走自己的 subagent_deliverable_complete 出口, 不受主代理正向门影响。"""
        mw = ReActCoreMiddleware()
        with tempfile.TemporaryDirectory() as _tmp:
            _p = os.path.join(_tmp, "sub_report.html")
            ctx = _mk_ctx("生成报告", _p, subagent=True)
            _run(mw, ctx)
            assert ctx.exit_reason != "deliverable_complete", (
                f"子代理不应被主代理正向门抢收尾, exit_reason={ctx.exit_reason}")


class TestRunBeforeCloseGate:
    """2026-10-25: 代码类交付物"写完没跑" → 先催一次真跑 (只催一次, 不死锁)。

    现场 session d1ee0208: 改完 pipeline.py 一次没运行, 只用 sed/cat 复核了 8 遍,
    完成门仍宣布"✅ 交付物已生成并验证"。静态检查通过 ≠ 运行通过。
    """

    def test_code_without_run_gets_one_nudge(self):
        mw = ReActCoreMiddleware()
        with tempfile.TemporaryDirectory() as _tmp:
            _p = os.path.join(_tmp, "pipeline.py")
            ctx = _mk_ctx("生成 pipeline.py 修复脚本", _p, content='print("ok")\n')
            _run(mw, ctx)
            assert ctx.interrupted is False, "没跑过不该直接收尾"
            assert ctx.exit_reason == "", f"exit_reason={ctx.exit_reason}"
            assert "必须先跑再交卷" in (ctx.forced_instructions or "")
            assert ctx._run_nudge_count == 1
            assert "已验证" not in (ctx.final_answer or ""), "不得提前宣称已验证"

    def test_second_nudge_allowed(self):
        """催过一次之后还允许再催一次 (跑挂了→改→再跑 的循环), 但不能无限催。"""
        mw = ReActCoreMiddleware()
        with tempfile.TemporaryDirectory() as _tmp:
            _p = os.path.join(_tmp, "pipeline.py")
            ctx = _mk_ctx("生成 pipeline.py 修复脚本", _p, content='print("ok")\n')
            ctx._run_nudge_count = 1
            _run(mw, ctx)
            assert ctx.interrupted is False
            assert ctx._run_nudge_count == 2

    def test_code_nudged_out_then_completes_honestly(self):
        """催满 2 次仍没跑 → 放行(不死锁), 但文案必须如实。"""
        mw = ReActCoreMiddleware()
        with tempfile.TemporaryDirectory() as _tmp:
            _p = os.path.join(_tmp, "pipeline.py")
            ctx = _mk_ctx("生成 pipeline.py 修复脚本", _p, content='print("ok")\n')
            ctx._run_nudge_count = 2
            _run(mw, ctx)
            assert ctx.interrupted is True
            assert ctx.exit_reason == "deliverable_complete"
            assert "未检测到运行/验收记录" in ctx.final_answer
            assert "已验证" not in ctx.final_answer

    def test_report_is_not_run_gated(self):
        """报告类产物不受"先跑"要求影响 (否则会把刹不住脚修复倒退回去)。"""
        mw = ReActCoreMiddleware()
        with tempfile.TemporaryDirectory() as _tmp:
            _p = os.path.join(_tmp, "report.html")
            ctx = _mk_ctx("搜索百度热搜，并生成分析报告", _p)
            _run(mw, ctx)
            assert ctx.interrupted is True, "报告类应立即收尾"
            assert ctx.exit_reason == "deliverable_complete"

    def test_code_artifact_detection(self):
        from core.multi_agent_v2.agents.react_core import _is_code_artifact

        for p in ("a.py", "b.js", "c.sh", "d.go", "e.rs", "f.ts"):
            assert _is_code_artifact(p), p
        for p in ("a.md", "b.html", "c.txt", "d.json", ""):
            assert not _is_code_artifact(p), p


class TestQualityImproveDefaultOff:
    def test_default_no_quality_improve_forced_instructions(self):
        """质量改进默认关 — write 成功后不再强制 LLM 读自己刚写的文件。"""
        mw = ReActCoreMiddleware()
        with tempfile.TemporaryDirectory() as _tmp:
            _p = os.path.join(_tmp, "report.html")
            ctx = _mk_ctx("搜索百度热搜，并生成分析报告", _p)
            _run(mw, ctx)
            # 默认不注入"质量改进"指令 (那是诱导 read 的源头)
            assert not any("质量改进" in (i or "") for i in [ctx.forced_instructions]
                           if i), "默认不得注入质量改进指令"

    def test_quality_improve_on_env_injects(self):
        """XIAOLEI_QUALITY_IMPROVE=1 时质量改进块恢复 — 向后兼容开关。"""
        mw = ReActCoreMiddleware()
        with tempfile.TemporaryDirectory() as _tmp:
            _p = os.path.join(_tmp, "report.html")
            ctx = _mk_ctx("搜索百度热搜，并生成分析报告", _p)
            with mock.patch.dict(os.environ, {"XIAOLEI_QUALITY_IMPROVE": "1"}):
                _run(mw, ctx)
            # 开开关后质量改进指令应被注入 (非产出型收尾, 走质量改进路径)
            assert "质量改进" in (ctx.forced_instructions or ""), (
                f"XIAOLEI_QUALITY_IMPROVE=1 应恢复质量改进注入, fi={ctx.forced_instructions!r}")


class TestWiringInReactCore:
    def test_quality_improve_env_gate_present(self):
        src = open(_rc.__file__, encoding="utf-8").read()
        assert "XIAOLEI_QUALITY_IMPROVE" in src, "质量改进 env 开关丢失"

    def test_positive_gate_exit_reason_present(self):
        src = open(_rc.__file__, encoding="utf-8").read()
        # 正向门设的 exit_reason 须落在 write_file 成功验证路径内
        idx = src.find('ctx.exit_reason = "deliverable_complete"')
        assert idx > 0, "正向完成信号门 exit_reason 赋值丢失"
