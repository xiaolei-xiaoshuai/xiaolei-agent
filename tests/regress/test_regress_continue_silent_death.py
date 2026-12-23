"""回归守卫: 点继续后续接用尽时不许静默死 (用户现场「点继续没反应」)

事故: 验证/契约门挂「继续修/收手」弹窗, 用户点「继续」→ CLI 带修复指令续跑 1 次
(verification_followup(retries=1))。若第二次 run 验证器**还是红**(问题没修好),
门侧 `_verification_blocked_retries>=1` 不再挂第二弹窗(防死循环红线), 但旧实现
在静默失败时:
  ① 门侧尾注只说「不标记成功」, 没告诉用户「续接机会已用完, 不会再有第二次弹窗」;
  ② 单命令模式 (python3 cli.py <任务>) 失败收尾, final_answer 里指路
     「运行 "xiaolei -c" 可接着继续」—— 那是交互 REPL 的续接口令, 单命令模式没有
     REPL, 用户没法在这条命令里敲 -c, 进程马上退出 → 用户感知「点了继续, 提示了个
     没法敲的命令, 没反应」。

修法:
  - react_core._attach_verification_blocked 的 else 分支 (retries>=1): 尾注点明
    「你已用过 N 次续接机会, 这是最后一次, 不会再有第二次弹窗了」。
  - cli/handlers/chat_handler 模块级 `_noninteractive_exit_hint` /
    `_rewrite_repl_continue_hint` 单一来源; **两条 handler 都接线**
    (单命令模式走 `handle_smart_request`, REPL 带历史走
    `handle_smart_request_with_history` —— 上一版只接了后者, 真机实测单命令模式
    一个字的提示都没打出来, 这条守卫因此按方法逐个校验)。

红线: ① 交互 REPL 场景的 -c 指路**不改**(有 REPL, -c 是真口令);
② 防死循环 (retries 只给 1 次) 不动; ③ 子代理不受影响; ④ 成功收尾不打终态提示。
"""

import inspect
import sys
from pathlib import Path
from types import SimpleNamespace

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from core.multi_agent_v2.agents import react_core
from cli.handlers import chat_handler as ch


def _red_ctx(retries, final_answer="验证通过"):
    """验证器持续红 + 预算已用尽的最小 ctx (触发 _attach_verification_blocked else 分支)。"""
    return SimpleNamespace(
        tool_results=[
            {"success": True,
             "tool_call": {"name": "execute_shell",
                           "arguments": {"command": "bash verify.sh"}},
             "result": {"ok": True,
                        "content": [{"text": "3/5 checks passed\nFAILED: x"}]},
             "metadata": {"exit": 1}},
        ],
        task_description="跑 verify.sh 全绿",
        final_answer=final_answer,
        last_error="",
        exit_reason="",
        interrupted=False,
        _verification_blocked_retries=retries,
        _verification_blocked=False,
        _is_subagent=False,
        clarification_options=None,
    )


# ── ① 门侧: 续接用尽必须说清「最后一次」 ────────────────────────────────

def test_retries_used_tail_note_says_last_chance():
    """retries>=1 静默失败时, 尾注必须点明「续接已用完, 不会再有第二次弹窗」。

    P1-C (2026-11-21) 语义换防: 尾注首句从通用「验证证据不足」改成按 kind
    (verification_failed) 出文案, 本用例补一条 kind 归因句断言, 测试未删。
    """
    ctx = _red_ctx(retries=1)
    react_core._attach_verification_blocked(
        ctx, "verification_failed", "验证器 3/5 仍红")
    assert ctx.interrupted is True, "retries>=1 → 判死 (不挂弹窗, 防死循环)"
    assert not ctx.clarification_options, "retries>=1 不挂第二弹窗"
    _ans = str(ctx.final_answer)
    assert "验证器最后一次运行是红的" in _ans, (
        f"尾注必须按 kind 出 verification_failed 专属归因句 (P1-C), 实际: ...{_ans[-120:]}")
    assert "不会再有第二次弹窗" in _ans, (
        f"静默失败尾注应点明续接已用完, 实际尾注: ...{_ans[-120:]}")
    assert "1 次" in _ans, "尾注应说明已用过的续接次数"


def test_retries_zero_still_pops():
    """retries=0 (首次) → 照旧挂弹窗 (防死循环红线不动)。"""
    ctx = _red_ctx(retries=0)
    react_core._attach_verification_blocked(
        ctx, "verification_failed", "验证器 3/5 仍红")
    assert ctx.clarification_options, "首次耗尽必须挂「继续修/收手」弹窗"
    assert ctx.interrupted is False, "弹窗态不置 interrupted"
    assert "不会再有第二次弹窗" not in str(ctx.final_answer), (
        "首次弹窗不该出现「最后一次」措辞")


# ── ② 单命令模式: 终态提示 + REPL 指路改写 ──────────────────────────────

def test_exit_hint_present_for_single_command():
    """单命令模式失败收尾 → 必须给出可执行续接方式 + 明确进程将退出。"""
    hint = ch._noninteractive_exit_hint(SimpleNamespace(noninteractive=True))
    assert hint, "单命令模式失败收尾必须有终态提示 (旧实现完全静默)"
    assert "即将退出" in hint, "必须告知进程即将退出, 不留'还能继续'错觉"
    assert "xiaolei -c" in hint, "必须给出**可执行**的续接命令"


def test_exit_hint_empty_for_interactive_repl():
    """交互 REPL → 不追加终态提示 (恒久红线: REPL 行为零变化)。"""
    assert ch._noninteractive_exit_hint(SimpleNamespace(noninteractive=False)) == ""
    assert ch._noninteractive_exit_hint(SimpleNamespace()) == "", "缺标志按交互处理"


def test_rewrite_repl_continue_hint_keeps_body():
    """REPL 的 -c 指路被改写, 模型正文 (方案/选项) 一字不丢。"""
    body = "需要你拍板：1. 改成 3/3；2. 接受未通过。"
    src = body + '\n\n⚠️ 本次任务被中途强制终止（进度快照已保存）。' \
                 '运行 "xiaolei -c" 可接着继续。'
    out = ch._rewrite_repl_continue_hint(src)
    assert body in out, "正文不能丢"
    assert ch._REPL_CONTINUE_HINT not in out, "单命令模式下不许再指路 REPL 的 -c"
    assert ch._NONINTERACTIVE_HINT_PLACEHOLDER in out


def test_rewrite_noop_when_hint_absent():
    """正文里没有 REPL 指路 → 原样返回 (幂等, 不乱改内容)。"""
    assert ch._rewrite_repl_continue_hint("普通失败正文") == "普通失败正文"
    assert ch._rewrite_repl_continue_hint("") == ""


def test_rewrite_output_in_place_rewrites_before_render():
    """渲染前就地改写 (屏幕上不能再出现敲不了的 `xiaolei -c`)。"""
    from types import SimpleNamespace as NS
    res = NS(output='正文\n' + ch._REPL_CONTINUE_HINT + '。',
             metadata={"answer_display": '卡片\n' + ch._REPL_CONTINUE_HINT + '。'})
    ch._rewrite_output_in_place(res)
    assert ch._REPL_CONTINUE_HINT not in res.output
    assert "正文" in res.output
    # 答复卡才是屏幕上真正显示的那份 → 必须一起改写
    assert ch._REPL_CONTINUE_HINT not in res.metadata["answer_display"]
    assert "卡片" in res.metadata["answer_display"]


def test_rewrite_output_in_place_survives_bad_result():
    """result 不可写 / 无 output → 静默跳过 (显示层不许因改写崩)。"""
    from types import SimpleNamespace as NS

    class _Frozen:
        @property
        def output(self):
            return "x " + ch._REPL_CONTINUE_HINT

        def __setattr__(self, k, v):
            raise RuntimeError("frozen")

    ch._rewrite_output_in_place(_Frozen())        # 不抛
    ch._rewrite_output_in_place(NS())             # 无 output
    ch._rewrite_output_in_place(object())         # 什么都没有


# ── ③ 接线: 两条 handler 都要挂上 (上一版只接一条 → 真机零输出) ─────────

def test_single_command_handler_wired():
    """**单命令模式真正走的** `handle_smart_request` 必须调用终态提示。"""
    src = inspect.getsource(ch.ChatHandler.handle_smart_request)
    assert "_noninteractive_exit_hint(self.cli)" in src, (
        "cli.py 单命令模式 → handle_smart_request, 这里不接 = 用户点了继续后零输出")
    assert 'not getattr(result, "success", False)' in src, (
        "只在失败收尾打终态提示, 成功收尾不打")
    assert "_rewrite_output_in_place(result)" in src, (
        "改写要在渲染前做, 否则屏幕仍会打出敲不了的 `xiaolei -c`")
    assert src.index("_rewrite_output_in_place(result)") < src.index("_render_agent_result(result)"), (
        "改写必须早于渲染")


def test_history_handler_wired():
    """REPL 带历史路径 `handle_smart_request_with_history` 同样要接线。"""
    src = inspect.getsource(ch.ChatHandler.handle_smart_request_with_history)
    assert "_noninteractive_exit_hint(self.cli)" in src
    assert "_rewrite_output_in_place(result)" in src, (
        "失败正文里的 REPL -c 指路要在渲染前改写")
    assert src.index("_rewrite_output_in_place(result)") < src.index("_render_agent_result(result)")


# ── ④ 端到端: 点「继续」必须真的续跑, 且收尾有明确反馈 ─────────────────
# 这条是本轮的核心契约: 用户现场「点继续没反应」= 弹窗消费后既没续跑、也没提示。
# 不起真 LLM (429 拖死), 用假 agent + 假弹窗直接驱动 handle_smart_request。

def _install_chat_fakes(monkeypatch, fake_agent_cls):
    import core.multi_agent_v2.agents.base.work_agent as wa

    async def _no_prior(*_a, **_k):
        return False

    class _NoopGuard:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

    monkeypatch.setattr(wa, "WorkAgent", fake_agent_cls)
    monkeypatch.setattr(ch, "_try_answer_prior_work_question", _no_prior)
    monkeypatch.setattr(ch, "_prior_conversation_block", lambda *_a, **_k: "")
    monkeypatch.setattr(ch, "_task_description_with_prior", lambda req, _prior: req)
    monkeypatch.setattr(ch, "_fleet_live_guard", lambda: _NoopGuard())
    monkeypatch.setattr(ch, "_print_step_lines", lambda: None)
    monkeypatch.setattr(ch, "_is_interactive_tty", lambda: True)


def test_module_level_logger_defined():
    """「点继续」分支里的 logger 必须真的存在 (NameError = 点了没反应的根因)。

    2026-11-13: `logger.info("验证门弹窗: 用户选「继续」→ 带修复指令续跑")` 引用了
    一个**不存在**的模块级 logger → 点「继续」瞬间抛 NameError, 续跑代码一行未执行。
    """
    assert hasattr(ch, "logger"), "chat_handler 必须有模块级 logger"
    src = inspect.getsource(ch)
    assert "logger = logging.getLogger(__name__)" in src, (
        "模块级 logger 必须显式定义 (三处 logger.xxx 都依赖它)")


def test_pick_continue_really_reruns_and_reports(monkeypatch, capsys):
    """点「继续修复验证」→ 必须带修复指令**再跑一次**, 且失败收尾有终态提示。"""
    import asyncio
    from types import SimpleNamespace as NS

    calls = []

    class FakeAgent:
        def __init__(self, agent_id=None):
            self.agent_id = agent_id
            self.user_id = ""

        async def execute(self, task):
            calls.append(task.description)
            if len(calls) == 1:
                return NS(
                    success=False,
                    output="首轮失败：验证器仍红",
                    error="verification_failed",
                    exit_reason="verification_failed",
                    metadata={
                        "verification_blocked": True,
                        "verification_blocked_retries": 0,
                        "clarification_question": "验证 3 次未通过，是否继续？",
                        "clarification_options": [
                            {"label": "继续修复验证", "description": "再给一轮",
                             "action": "accepted"},
                            {"label": "就此收手", "description": "保留改动",
                             "action": "rejected"},
                        ],
                    },
                )
            return NS(
                success=False,
                output="第二轮还是红\n" + ch._REPL_CONTINUE_HINT + "。",
                error="verification_failed",
                exit_reason="verification_failed",
                metadata={},
            )

    _install_chat_fakes(monkeypatch, FakeAgent)

    from core.multi_agent_v2.agents.clarification_options import PickedOption

    async def _pick(*_a, **_k):
        return PickedOption(label="继续修复验证", description="再给一轮",
                            action="accepted")

    monkeypatch.setattr(ch, "select_option", _pick)
    import core.memory.task_continuation as tc
    monkeypatch.setattr(tc, "list_request_from_text", lambda _r: False)
    monkeypatch.setattr(tc, "maybe_attach_continuation",
                        lambda req, **_k: (req, False, False))

    cli = SimpleNamespace(noninteractive=True, session_id="", user_id="u",
                          chat_history=[])
    handler = ch.ChatHandler(cli)
    asyncio.run(handler.handle_smart_request("跑 verify.sh 全绿"))

    assert len(calls) == 2, f"点「继续」必须真的再跑一次, 实际 {len(calls)} 次"
    assert "请继续修复" in calls[1], f"续跑必须带修复指令, 实际: {calls[1][:120]}"
    out = capsys.readouterr().out
    assert "单命令模式" in out, (
        "单命令模式续接用尽后必须有终态反馈 (旧实现: 用户点了继续, 屏幕上什么都没有)")
    assert ch._REPL_CONTINUE_HINT not in out, (
        "屏幕上不许留单命令模式下敲不了的 `xiaolei -c` 指路")


def test_pick_stop_does_not_rerun(monkeypatch):
    """点「就此收手」→ 不许续跑 (防用户选了停还被牵着跑一轮)。"""
    import asyncio
    from types import SimpleNamespace as NS

    calls = []

    class FakeAgent:
        def __init__(self, agent_id=None):
            self.agent_id = agent_id
            self.user_id = ""

        async def execute(self, task):
            calls.append(task.description)
            return NS(success=False, output="验证未通过", error="verification_failed",
                      exit_reason="verification_failed",
                      metadata={
                          "verification_blocked": True,
                          "verification_blocked_retries": 0,
                          "clarification_question": "是否继续？",
                          "clarification_options": [
                              {"label": "继续修复验证", "action": "accepted"},
                              {"label": "就此收手", "action": "rejected"},
                          ],
                      })

    _install_chat_fakes(monkeypatch, FakeAgent)

    from core.multi_agent_v2.agents.clarification_options import PickedOption

    async def _pick(*_a, **_k):
        return PickedOption(label="就此收手", description="保留改动", action="rejected")

    monkeypatch.setattr(ch, "select_option", _pick)
    import core.memory.task_continuation as tc
    monkeypatch.setattr(tc, "list_request_from_text", lambda _r: False)
    monkeypatch.setattr(tc, "maybe_attach_continuation",
                        lambda req, **_k: (req, False, False))

    cli = SimpleNamespace(noninteractive=True, session_id="", user_id="u",
                          chat_history=[])
    ch.ChatHandler(cli)
    asyncio.run(ch.ChatHandler(cli).handle_smart_request("跑 verify.sh 全绿"))

    assert len(calls) == 1, f"选「收手」不该续跑, 实际跑了 {len(calls)} 次"
