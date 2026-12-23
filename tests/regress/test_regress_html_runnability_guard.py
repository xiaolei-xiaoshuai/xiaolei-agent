"""回归守卫: 可运行 HTML 交付物「入口/引用一致性」静态守卫 (类 6, 2026-11-06)。

## 现场 (JS 编排 ~/Desktop/mario_game/, 会话 ex_9a9c1e33)

`/orchestrate` 生成 `index.html` + `src/{engine,objects,ui,resources}.js`：
**能写出来、静态语法全对，但浏览器打开卡在「未检测到可用的游戏入口」**。
根因是入口/引用命名不一致：

- `index.html` 内联 boot 探测 `window.game | window.Game | window.UI.init | window.Engine`，
  而 JS 模块实际暴露的是 `global.MarioEngine | global.UIAPI | global.ui | global.MarioGame`
  → 探测名与暴露名**交集为空**；
- `engine.js` 的 autoBoot 找 `#game`，但 canvas 的 id 是 `#game-canvas`
  → `getElementById('game')` 拿不到节点。

旧三道门对「可运行 HTML」零覆盖（file_validator 只查标签数 / selftest 只认 .py /
contract 只查文件存在），于是「文件存在 + 结构有效」就 `update_goal(complete)` 了。

## 本文件钉住的行为 (只读 ctx.tool_results, 不落盘, 宁漏勿误杀)

三条检查（任一命中出 issue；三前置「任务要可运行 + 本会话写过 .html + 引用外部
`<script src>`」全过才查，缺任一直接放行）：

1. `html_ref_missing`      （soft, 催 1 次不判死）引用的 src/*.js 本会话没 write_file 过。
2. `html_element_mismatch` （hard, 催 3 次判死/挂弹窗）JS/内联里 `getElementById('X')` 的 X
   在 HTML 无对应 id/class，且该源没有 querySelector 兜底。
3. `html_entry_mismatch`   （hard, 催 3 次判死/挂弹窗）HTML 探测的 `window.NAME` 与 JS 暴露的
   `global./window./self. NAME=` 交集为空。

预算全走 `consume_verification_nudge`（soft 上限 1 / hard 上限 2）；判死后
`exit_reason=verification_html_not_runnable`；`update_goal(complete)` 对两条 hard
直接驳回。
"""

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from core.multi_agent_v2.agents.middleware import RunContext  # noqa: E402
from core.multi_agent_v2.agents.react_core import _postcondition_gate  # noqa: E402
from core.multi_agent_v2.agents.verify_claim import (  # noqa: E402
    consume_verification_nudge,
    html_runnability_issue,
    verification_issue,
)
from core.multi_agent_v2.tools.tool_registry import _handle_update_goal  # noqa: E402

# 任务要求「可运行 + 浏览器里能玩 + 打开后自动运行」→ 命中前置 a 关键词
_TASK = ("在 ~/Desktop/htmlgame/ 做一个超级马里奥, 在浏览器里能玩, "
         "确保页面打开后游戏自动运行, 产出可运行的 index.html。")

_BASE = "~/Desktop/htmlgame"

# 各 fixture 刻意只让**一条**检查命中（其余两条都干净），便于断言精确 kind。

# ── ① ref_missing: 只写 HTML（引用的 JS 都没写）──────────────────────
_HTML_REF = (
    '<html><body><canvas id="game-canvas"></canvas>'
    '<script src="src/engine.js"></script>'
    '<script src="src/objects.js"></script>'
    '<script>if (window.Game) { }</script>'
    '</body></html>'
)

# ── ② element_mismatch: JS getElementById('game') 但 HTML 是 #game-canvas ──
_JS_ELEM = "global.Game = { start: function(){} };\nvar c=document.getElementById('game');\n"
_HTML_ELEM = (
    '<html><body><canvas id="game-canvas"></canvas>'
    '<script src="src/engine.js"></script>'
    '<script>if (window.Game) { window.Game.start(); }</script>'
    '</body></html>'
)

# ── ③ entry_mismatch: HTML 探测 Zz/Yy, JS 只暴露 MarioEngine ────────
_JS_ENTRY = "global.MarioEngine = { createGame: function(){} };\n"
_HTML_ENTRY = (
    '<html><body><canvas id="game-canvas"></canvas>'
    '<script src="src/engine.js"></script>'
    '<script>if (window.Zz) { } if (window.Yy) { }</script>'
    '</body></html>'
)

# ── 干净基线: 引用一致 + 元素对得上 + 入口有交集 → 必须放行 ─────────
_JS_OK = "global.Game = { start: function(){} };\n"
_HTML_OK = (
    '<html><body><canvas id="game-canvas"></canvas>'
    '<script src="src/engine.js"></script>'
    '<script>if (window.Game) { window.Game.start(); }</script>'
    '</body></html>'
)

# 静态无 JS（前置 c 不过）
_HTML_STATIC = '<html><body><canvas id="c"></canvas><p>hello</p></body></html>'

# 纯 .py 交付物（前置 b 不过）
_PY_WITH_MAIN = (
    "def f():\n    return 1\n\n"
    "if __name__ == '__main__':\n    assert f() == 1\n"
)

_VERIFIER_PASS = {
    "tool_call": {"name": "execute_shell", "arguments": {"command": "cd /tmp && python -m pytest -q"}},
    "success": True,
    "result": {"content": [{"text": "[本地] 返回码 0\n11 passed in 2.1s"}]},
}


# ── 构造工具账本（照 selftest gate 同模式）──────────────────────────

def _write(path, content):
    return {
        "tool_call": {"name": "write_file", "arguments": {"path": path, "content": content}},
        "success": True,
        "result": {"content": [{"text": "ok"}]},
    }


def _ctx(results, task=_TASK, answer=""):
    ctx = RunContext(task_description=task)
    ctx.tool_results = list(results)
    ctx.final_answer = answer
    return ctx


def _declare(ctx, answer="已完成，index.html 与 src/ 下脚本已写入桌面。"):
    ctx.final_answer = answer
    ctx._agent_declared_complete = True
    return ctx


def _p(rel):
    return f"{_BASE}/{rel}"


# ── ① 引用缺失（soft）────────────────────────────────────────────────

def test_ref_missing_is_flagged_soft():
    """只写 HTML，引用的 src/*.js 本会话没 write_file 过 → soft 轻推。"""
    ctx = _ctx([_write(_p("index.html"), _HTML_REF)])
    issue = verification_issue(ctx, "")
    assert issue, "引用的 JS 没写过 → 必须报问题"
    assert issue["kind"] == "html_ref_missing", issue
    assert issue.get("severity") == "soft", issue
    assert issue["counter"] == "_html_ref_missing_nudges"


# ── ② 元素对不上（hard）──────────────────────────────────────────────

def test_element_mismatch_hard():
    """JS getElementById('game') 但 HTML 只有 #game-canvas 且无 querySelector 兜底。"""
    ctx = _ctx([_write(_p("src/engine.js"), _JS_ELEM),
                _write(_p("index.html"), _HTML_ELEM)])
    issue = verification_issue(ctx, "")
    assert issue, "getElementById 目标在 HTML 无对应 id/class → 必须报 hard"
    assert issue["kind"] == "html_element_mismatch", issue
    assert issue.get("severity") is None  # hard（无 severity 键）
    assert issue["counter"] == "_html_element_mismatch_nudges"
    assert "getElementById" in issue["message"] or "game" in issue["message"]


# ── ③ 入口交集为空（hard）────────────────────────────────────────────

def test_entry_mismatch_hard():
    """HTML 探测的 window.Zz/Yy 与 JS 暴露的 MarioEngine 交集为空。"""
    ctx = _ctx([_write(_p("src/engine.js"), _JS_ENTRY),
                _write(_p("index.html"), _HTML_ENTRY)])
    issue = verification_issue(ctx, "")
    assert issue, "探测名与暴露名无交集 → 页面停在上屏提示, 必须报 hard"
    assert issue["kind"] == "html_entry_mismatch", issue
    assert issue.get("severity") is None
    assert issue["counter"] == "_html_entry_mismatch_nudges"


# ── 预算用尽 → 如实失败（不报成功）──────────────────────────────────

def test_hard_budget_exhausted_marks_run_not_success():
    """hard 纠正预算（3 次, 2026-11-11 前为 2 次）用尽 → 主代理挂「继续修/收手」
    弹窗数据, 不再静默判死 (旧守卫语义迁移: 原断言 interrupted=True 改为弹窗态 +
    exit_reason 先挂着, 收手时才正式失败)。"""
    ctx = _ctx([_write(_p("src/engine.js"), _JS_ELEM),
                _write(_p("index.html"), _HTML_ELEM)])
    for _ in range(3):
        _declare(ctx)
        blocked, _reason = _postcondition_gate(ctx)
        assert blocked, "前三次是纠正, 不是判死"
    _declare(ctx)
    blocked, _reason = _postcondition_gate(ctx)
    assert blocked
    assert getattr(ctx, "interrupted", False) is False, "弹窗态不该立即判死 (选收手才判)"
    assert ctx.exit_reason == "verification_html_not_runnable", ctx.exit_reason
    assert getattr(ctx, "_verification_blocked", False) is True
    assert len(getattr(ctx, "clarification_options", None) or []) == 2


def test_subagent_hard_budget_exhausted_still_hard_fails():
    """护栏: 子代理侧不挂弹窗, 预算用尽直接判死 (后台跑无交互上下文)。"""
    ctx = _ctx([_write(_p("src/engine.js"), _JS_ELEM),
                _write(_p("index.html"), _HTML_ELEM)])
    ctx._is_subagent = True
    for _ in range(3):
        _declare(ctx)
        blocked, _reason = _postcondition_gate(ctx)
        assert blocked
    _declare(ctx)
    blocked, _reason = _postcondition_gate(ctx)
    assert blocked
    assert ctx.interrupted is True, "子代理侧预算用尽必须判死 (不许报成功)"
    assert ctx.exit_reason == "verification_html_not_runnable", ctx.exit_reason
    assert getattr(ctx, "clarification_options", None) is None


# ── update_goal(complete) 对两条 hard 直接驳回 ────────────────────────

def test_update_goal_rejected_on_entry_mismatch():
    ctx = _ctx([_write(_p("src/engine.js"), _JS_ENTRY),
                _write(_p("index.html"), _HTML_ENTRY)])
    import asyncio
    res = asyncio.run(_handle_update_goal({"action": "complete"}, ctx))
    assert res.get("ok") is False, f"入口对不上就 announce complete 必须驳回: {res}"
    assert getattr(ctx, "_agent_declared_complete", False) is False


def test_update_goal_rejected_on_element_mismatch():
    ctx = _ctx([_write(_p("src/engine.js"), _JS_ELEM),
                _write(_p("index.html"), _HTML_ELEM)])
    import asyncio
    res = asyncio.run(_handle_update_goal({"action": "complete"}, ctx))
    assert res.get("ok") is False, f"getElementById 目标缺失就 announce complete 必须驳回: {res}"
    assert getattr(ctx, "_agent_declared_complete", False) is False


# ── 不误伤（宁漏勿误杀）──────────────────────────────────────────────

def test_static_html_without_js_not_gated():
    """纯静态、无 <script src> → 前置 c 不过, 不查（不催不判死）。"""
    ctx = _ctx([_write(_p("index.html"), _HTML_STATIC)])
    assert html_runnability_issue(ctx) is None


def test_task_without_runnable_request_not_gated():
    """任务没提可运行/浏览器/自动运行 → 前置 a 不过, 不查。"""
    ctx = _ctx([_write(_p("src/engine.js"), _JS_ELEM),
                _write(_p("index.html"), _HTML_ELEM)],
               task="写一个 index.html 页面，保存即可。")
    assert html_runnability_issue(ctx) is None


def test_entry_probe_intersection_passes():
    """探测名有一个落在 JS 暴露集（交集非空）+ 元素对得上 → 放行。"""
    ctx = _ctx([_write(_p("src/engine.js"), _JS_OK),
                _write(_p("index.html"), _HTML_OK)])
    assert html_runnability_issue(ctx) is None


def test_sibling_js_written_passes_ref_check():
    """HTML 引用的所有 JS 都写过了、无元素/入口问题 → 放行。"""
    js_objects = "global.Objects = { Player: function(){} };\n"
    html = (
        '<html><body><canvas id="game-canvas"></canvas>'
        '<script src="src/engine.js"></script>'
        '<script src="src/objects.js"></script>'
        '<script>if (window.Game) { window.Game.start(); }</script>'
        '</body></html>'
    )
    ctx = _ctx([_write(_p("src/engine.js"), _JS_OK),
                _write(_p("src/objects.js"), js_objects),
                _write(_p("index.html"), html)])
    assert html_runnability_issue(ctx) is None


def test_py_deliverable_task_zero_impact():
    """纯 .py 自测任务（没写任何 .html）→ html 守卫前置 b 不过, 零影响。"""
    ctx = _ctx([_write("~/Desktop/x/clean.py", _PY_WITH_MAIN)],
               task="写 clean.py 含 __main__ 自测。")
    assert html_runnability_issue(ctx) is None
    # 即便 selftest 门命中（.py 未跑），也绝不该冒出 html_* kind
    issue = verification_issue(ctx, "")
    assert not (issue and str(issue.get("kind")).startswith("html_")), issue


def test_fresh_passing_verifier_suppresses_html_gate():
    """写坏 HTML 但改动之后有一次验证器通过 → 验收已发生, 同 selftest 一起放行。"""
    ctx = _ctx([_write(_p("src/engine.js"), _JS_ENTRY),
                _write(_p("index.html"), _HTML_ENTRY),
                _VERIFIER_PASS])
    assert verification_issue(ctx, "") is None


# ── 预算有界（soft 1 / hard 2）──────────────────────────────────────

def test_nudge_budget_bounded():
    soft = {"kind": "html_ref_missing", "severity": "soft",
            "counter": "_html_ref_missing_nudges", "message": "补写 JS"}
    ctx = RunContext(task_description=_TASK)
    got = [consume_verification_nudge(ctx, soft) for _ in range(3)]
    assert got[0], "soft 第 1 次给纠正"
    assert not got[1] and not got[2], "soft 只催一次, 之后放行不判死"

    hard = {"kind": "html_entry_mismatch",
            "counter": "_html_entry_mismatch_nudges", "message": "对齐入口名"}
    ctx2 = RunContext(task_description=_TASK)
    got2 = [consume_verification_nudge(ctx2, hard) for _ in range(5)]
    assert got2[0] and got2[1] and got2[2], "hard 前 3 次给纠正 (2026-11-11 MAX_NUDGES=3)"
    assert not got2[3] and not got2[4], "hard 第 4 次起交完成门 (主代理挂弹窗/子代理如实失败)"
