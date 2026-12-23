"""守卫: 收尾状态不理想 ≠ 没有回答 —— 三条显示链路都不许静默丢答案。

## 现场 (2026-10-28, 用户反馈"结尾没回复")

`_render_agent_result` 早在 2026-10-20 就修过"有正文就必须显示", 但**另外三条
显示链路没跟上**, 各自留着自己的 `if success:` 闸门:

| 链路 | 旧行为 |
|---|---|
| `EnhancedCLI._display_workflow_result` (`/run` `/analyze` `/scrape` `/automate`) | `if not success: print_error(); return` → 答完了只打"执行失败"; 另加 `len(answer) > 10` → **短答案一个字都不打** |
| `/orchestrate` (`_run_ad_hoc`) | `if wr.success and wr.output` → 失败但确实有产出时只打"编排完成但无结果" |
| `/chat` 模式 (`handle_smart_request_with_history`) | 整个显示只有 `if result.success:` 一支, **失败时什么都不打** |

用户看到的就是"执行完了, 屏幕上没有回复"。

## 契约 (本守卫锁死)

1. 有正文 → 一定显示 (失败也显示, 前面加一行说明)
2. 没正文 → 才谈失败 / "无结果"
3. 短答案不许因为长度被丢
4. 成功且空正文 → 不打 (不引入噪声)
"""

import asyncio
from types import SimpleNamespace

import pytest

import cli.enhanced_cli as ec
import cli.handlers.chat_handler as ch


# ── /run /analyze /scrape /automate ───────────────────────────────

def _call_display(monkeypatch, result, capsys):
    """调 _display_workflow_result, 返回 (stdout, 错误消息列表, 警告消息列表)。"""
    errs, warns = [], []
    monkeypatch.setattr(ec, "print_error", lambda t: errs.append(str(t)))
    monkeypatch.setattr(ec, "print_warning", lambda t: warns.append(str(t)))
    ec.EnhancedCLI._display_workflow_result(None, result)
    return capsys.readouterr().out, errs, warns


def test_workflow_result_shows_answer_on_failure(monkeypatch, capsys):
    """失败收尾但模型给了正文 → 正文必须打出来, 不能只打"执行失败"。"""
    out, errs, _ = _call_display(monkeypatch, {
        "success": False,
        "error": "idle_round_limit",
        "result": "验证结论：文件内容与期望逐字一致，任务已完成。",
    }, capsys)
    assert "验证结论" in out, f"失败收尾把正文吞了: out={out!r} errs={errs!r}"
    assert not any("执行失败" in e for e in errs), f"有正文时不该只报错: {errs}"


def test_workflow_result_shows_short_answer(monkeypatch, capsys):
    """短答案 (≤10 字) 也必须显示 —— 旧代码 `len(...) > 10` 会静默丢掉。"""
    out, errs, _ = _call_display(monkeypatch, {
        "success": True,
        "result": "是，内容一致。",
    }, capsys)
    assert "内容一致" in out, f"短答案被长度阈值吞了: out={out!r} errs={errs!r}"


def test_workflow_result_error_only_when_no_answer(monkeypatch, capsys):
    """真没正文时, 才该打错误。"""
    out, errs, _ = _call_display(monkeypatch, {
        "success": False,
        "error": "llm_timeout",
        "result": "",
    }, capsys)
    assert any("llm_timeout" in e for e in errs), f"无正文时应报错: {errs}"
    assert "Result" not in out


def test_workflow_result_success_empty_prints_nothing(monkeypatch, capsys):
    """成功但空正文 → 不打 Result 头 (不引入噪声)。"""
    out, errs, warns = _call_display(monkeypatch, {
        "success": True, "result": "",
    }, capsys)
    assert "Result" not in out
    assert not errs and not warns


# ── /orchestrate (JS workflow) ────────────────────────────────────

def _fake_wr(success, output, error="", phases=None):
    return SimpleNamespace(success=success, output=output, error=error,
                           phases=phases or [], elapsed=1.0, agent_graph=None)


_JS_SCRIPT = 'export const meta = {name: "t"}\n\nexport default async function() {}\n'


def _run_adhoc(monkeypatch, wr, capsys):
    """跑 _run_ad_hoc (直接给 JS 脚本, 跳过 LLM 写脚本), 返回 (stdout, log_status 列表)。"""
    import core.multi_agent_v2.workflow as wf
    import cli.colors as colors
    import cli.animated_spinner as spinner

    statuses = []
    monkeypatch.setattr(wf, "run_claude_workflow", lambda *a, **k: _async(wr))
    monkeypatch.setattr(colors, "log_status", lambda t, color=None: statuses.append(str(t)))
    monkeypatch.setattr(colors, "print_error", lambda t: statuses.append("ERR:" + str(t)))
    monkeypatch.setattr(spinner, "print_section", lambda *a, **k: None)

    asyncio.run(ch.ChatHandler._run_ad_hoc(SimpleNamespace(), _JS_SCRIPT))
    return capsys.readouterr().out, statuses


async def _async(value):
    return value


def test_orchestrate_shows_output_when_workflow_failed(monkeypatch, capsys):
    """编排 success=False 但确实产出了内容 → 必须显示, 不能只说"无结果"。"""
    out, statuses = _run_adhoc(monkeypatch, _fake_wr(
        False, "机械汇总：读过 cli.py / core/ui_session_bridge.py", error="idle_round_limit",
    ), capsys)
    assert "机械汇总" in out, f"编排失败时把产出吞了: out={out!r} statuses={statuses!r}"
    assert not any("编排完成但无结果" in s for s in statuses), statuses


def test_orchestrate_no_output_still_says_no_result(monkeypatch, capsys):
    """真没产出 → 仍按"无结果"报 (不伪造成功)。"""
    out, statuses = _run_adhoc(monkeypatch, _fake_wr(
        False, "", error="agent failed",
    ), capsys)
    assert any("编排完成但无结果" in s for s in statuses), statuses
    assert "Result" not in out


# ── /chat 模式 ───────────────────────────────────────────────────

def test_chat_mode_shows_answer_on_failure(monkeypatch):
    """chat 模式失败收尾 → 必须走 _render_agent_result, 不许一个字都不打。"""
    import core.memory.task_continuation as tc
    import core.multi_agent_v2.agents.base.work_agent as wa

    result = SimpleNamespace(
        success=False, output="我读完了 3 个文件，结论是 X。",
        error="idle_round_limit", exit_reason="idle_round_limit", metadata={},
    )
    rendered = []

    class _FakeAgent:
        def __init__(self, *a, **k):
            self.user_id = ""
        async def execute(self, task):
            return result

    class _NullGuard:
        async def __aenter__(self):
            return None
        async def __aexit__(self, *a):
            return False

    monkeypatch.setattr(tc, "list_request_from_text", lambda r: False)
    monkeypatch.setattr(tc, "maybe_attach_continuation",
                        lambda r, task_hint="": (r, False, False))
    monkeypatch.setattr(ch, "_try_answer_prior_work_question", _noop_false)
    monkeypatch.setattr(ch, "_prior_conversation_block", lambda cli, r: "")
    monkeypatch.setattr(ch, "_task_description_with_prior", lambda r, p: r)
    monkeypatch.setattr(ch, "_fleet_live_guard", lambda: _NullGuard())
    monkeypatch.setattr(ch, "_print_step_lines", lambda: None)
    monkeypatch.setattr(ch, "_render_agent_result", lambda r: rendered.append(r))
    monkeypatch.setattr(wa, "WorkAgent", _FakeAgent)

    cli = SimpleNamespace(session_id="s1", user_id="u1", chat_history=[])
    handler = SimpleNamespace(cli=cli)

    asyncio.run(ch.ChatHandler.handle_smart_request_with_history(handler, "查一下文件"))

    assert rendered, "chat 模式失败收尾时没有调用 _render_agent_result → 屏幕无输出"
    assert rendered[0].output.startswith("我读完了")
    # 失败收尾的正文也要进 chat_history (下一句接着聊)
    assert any(m["role"] == "assistant" and "我读完了" in m["content"]
               for m in cli.chat_history), cli.chat_history


async def _noop_false(*a, **k):
    return False


# ── /task /explore /analyze /build (子代理快捷命令) ────────────────
#
# 2026-10-28 语义迁移（不是删除守卫）：
# 这三条原来是**自己**打屏幕的（`_run_with_subagent` → spawn.task 直连），所以
# "失败但有正文也要显示" 必须在它自己身上验一遍。现在 `/task` 走主代理派发 +
# 汇总，屏幕由 `handle_smart_request_with_history` → `_render_agent_result` 负责 ——
# 也就是上面 `test_chat_mode_shows_answer_on_failure` 那一条链路。
#
# 所以这里的断言从"自己会不会丢正文"改成"**有没有真的交出去**"：
# 只要还直连 spawn.task，就等于又回到"用户看子代理原文"的老路。

def test_subagent_command_delegates_display_to_main_agent(monkeypatch):
    """`/task` 必须把活交给主代理链路 —— 显示契约由主代理那条路负责。"""
    seen = []

    async def _fake_main(request):
        seen.append(request)

    handler = SimpleNamespace(cli=SimpleNamespace(),
                              handle_smart_request_with_history=_fake_main)

    asyncio.run(ch.ChatHandler._run_with_subagent(handler, "查一下", "explore"))

    assert seen, "/task 没有交给主代理 → 又会把子代理原文打到屏幕上"
    assert "explore" in seen[0]
    assert "查一下" in seen[0]


def test_subagent_command_never_calls_spawn_task(monkeypatch):
    """直连 spawn.task 的路必须彻底断掉（哪怕它抛错也不许回退）。"""
    import core.multi_agent_v2.agents.subagent.spawn as spawn

    called = []

    async def _fake_task(description, agent="general"):
        called.append(description)
        return {"success": False, "error": "subagent_timeout", "output": ""}

    async def _fake_main(request):
        return None

    monkeypatch.setattr(spawn, "task", _fake_task)
    handler = SimpleNamespace(cli=SimpleNamespace(),
                              handle_smart_request_with_history=_fake_main)

    asyncio.run(ch.ChatHandler._run_with_subagent(handler, "查一下", "explore"))

    assert called == [], "不该再直连 spawn.task"


# ── 子代理 XML 信封不许漏到用户屏幕 ───────────────────────────────

_ENVELOPE = """<task id="s1" state="complete">
<summary>做了 A 和 B</summary>
<task_result>
结果数字 2 已写入 answer.txt，任务已完成。
</task_result>
<artifacts>/tmp/answer.txt</artifacts>

<partial>
rounds_done=2
phase=wrapup
error=
</partial>

<subagent_handoff>
files_read=[cli/base.py]
</subagent_handoff>
→ 子代理未正常完成。用 read_agent_history(...) 接上。
</task>"""


def test_subagent_envelope_not_leaked_to_screen():
    """`/task` 打印的必须是正文, 不是给主代理看的 XML 信封。

    2026-10-28 真机: `/task` 输出里漏出 `</task_result>\n</task>` 等内部标签,
    还夹着 `<partial>` / `<subagent_handoff>` / "用 read_agent_history 接上"
    这类只对主代理有意义的指令。
    """
    out = ch._subagent_output_for_screen(_ENVELOPE)
    assert "结果数字 2" in out
    for leaked in ("<task_result>", "</task_result>", "</task>", "<partial>",
                   "<subagent_handoff>", "<summary>", "read_agent_history"):
        assert leaked not in out, f"信封标签漏到屏幕: {leaked!r} → {out!r}"
    # 产物路径对用户有用, 保留
    assert "/tmp/answer.txt" in out


def test_subagent_plain_text_passthrough():
    """没有信封 (普通文本) 时原样返回, 不误伤。"""
    assert ch._subagent_output_for_screen("普通文本回复") == "普通文本回复"
    assert ch._subagent_output_for_screen("") == ""
    assert ch._subagent_output_for_screen(None) == ""


# ── 超长结果不许静默截断 ──────────────────────────────────────────

def test_orchestrate_long_output_full_not_truncated(monkeypatch, capsys):
    """编排结果超长 → 不截断，全量显示（2026-12-13 用户拍板：截断了我还看啥）。

    语义演进（换防，未删用例）：
    ① 旧写法 `text[:1000]` 把长结果砍在半句话上，屏幕上没有任何提示，
    用户以为答复到那里就结束了 (2026-10-28 现场)；
    ② 修复 = 「截断 + 明确告知完整内容在哪」(_clip_for_screen limit=2000)；
    ③ 2026-12-13 用户拍板彻底不截断：默认 limit=0 全量显示，
    本用例断言从「截断必须宣告去向」迁移为「不许截断」。
    """
    long_text = "第一段结论。\n\n" + ("细节说明。" * 400)
    out, statuses = _run_adhoc(monkeypatch, _fake_wr(True, long_text), capsys)

    assert "第一段结论" in out
    assert long_text in out, (
        f"超长结果被截断，用户看不到全文: {out[-200:]!r}"
    )


def test_orchestrate_no_output_names_failed_agents(monkeypatch, capsys):
    """"编排完成但无结果" 必须说清哪个 agent 挂了, 否则用户无从下手。"""
    wr = _fake_wr(False, "", error="无输出")
    wr.agent_graph = {"nodes": [
        {"label": "collect", "status": "done"},
        {"label": "write_verify", "status": "done"},
        {"label": "check_verify", "status": "failed"},
    ], "edges": []}
    _out, statuses = _run_adhoc(monkeypatch, wr, capsys)

    joined = " | ".join(statuses)
    assert "编排完成但无结果" in joined
    assert "check_verify" in joined, f"没告诉用户哪个 agent 挂了: {statuses!r}"
    assert "2 完成" in joined and "1 失败" in joined, statuses


# ── LLM 兜底回复为空时不许静默 ────────────────────────────────────

class _FakeCLI:
    def __init__(self):
        self.chat_history = []


def test_llm_reply_printed_when_present(monkeypatch):
    bubbles = []
    monkeypatch.setattr(ch, "print_chat_bubble", lambda t, is_user=False: bubbles.append(str(t)))
    cli = _FakeCLI()

    ch._emit_llm_reply(cli, "这是模型的回答")

    assert bubbles == ["这是模型的回答"]
    assert cli.chat_history == [{"role": "assistant", "content": "这是模型的回答"}]


def test_llm_reply_empty_speaks_up(monkeypatch):
    """LLM 不可用 → `_chat_with_llm` 返回空串。旧代码 `if llm_response:` 什么都不打,
    用户敲完消息看到纯黑屏。现在必须明确告知"没答上来"。"""
    warns, bubbles = [], []
    monkeypatch.setattr(ch, "print_chat_bubble", lambda t, is_user=False: bubbles.append(str(t)))
    monkeypatch.setattr(ch, "print_warning", lambda t: warns.append(str(t)))
    monkeypatch.setattr(ch, "print_color", lambda *a, **k: None)
    cli = _FakeCLI()

    ch._emit_llm_reply(cli, "")

    assert bubbles == [], "空回复不该伪造一个气泡"
    assert warns, "空回复必须出声, 不许静默"
    assert "没有可用的大模型" in warns[0]
    assert cli.chat_history == [], "失败消息不该写进对话历史污染上下文"


def test_all_chat_with_llm_call_sites_use_emitter():
    """守卫收口: 不许再出现 `if llm_response: print_chat_bubble(...)` 的静默写法。"""
    import inspect

    src = inspect.getsource(ch)
    assert "print_chat_bubble(llm_response" not in src, (
        "有调用点回退成了 `if llm_response: print_chat_bubble(...)` 的静默写法"
    )
    assert src.count("_emit_llm_reply(") >= 10, "调用点没有全部走 _emit_llm_reply"


# ── ⑦ 后端全挂的 [LLM_MOCK] 占位不是"正文" ─────────────────────
#
# 2026-10-28 真机 (Agnes 429 期间, `/task` 非交互跑):
#
#   思考0s·工具1次·成功1/失败0·子代理无·轮次1/10
#     ⚠️ 任务未按预期收尾: LLM 服务暂不可用（所有后端均失败…）
#   [LLM_MOCK] 系统正在处理您的请求...
#
# 上面刚说了"服务不可用", 下面又打一句"系统正在处理" —— 那是假话。
# 规则: `[LLM_MOCK]` 一律当**没有正文**, 走报错分支。

_MOCK = "[LLM_MOCK] 系统正在处理您的请求..."


def test_workflow_result_mock_placeholder_is_not_an_answer(monkeypatch, capsys):
    out, errs, _ = _call_display(monkeypatch, {
        "success": False,
        "error": "LLM 服务暂不可用",
        "result": _MOCK,
    }, capsys)
    assert "LLM_MOCK" not in out, f"占位哨兵被当答案打给用户: out={out!r}"
    assert "系统正在处理" not in out
    assert any("暂不可用" in e for e in errs), f"应走报错分支: errs={errs!r}"


def test_workflow_result_mock_with_success_still_not_shown(monkeypatch, capsys):
    """success=True 也不能把占位当正文打出来。"""
    out, _, _ = _call_display(monkeypatch, {"success": True, "result": _MOCK}, capsys)
    assert "LLM_MOCK" not in out and "Result" not in out


def test_answer_for_display_drops_mock_output():
    assert ch._answer_for_display({"output": _MOCK}) == ""
    assert ch._answer_for_display({"metadata": {"answer_display": _MOCK}}) == ""


def test_answer_for_display_keeps_real_text():
    """反向对照: 真正文一个字都不许丢。"""
    assert ch._answer_for_display({"output": "好"}) == "好"
    assert ch._answer_for_display(
        {"metadata": {"answer_display": "结论：文件已写入。"}}) == "结论：文件已写入。"
