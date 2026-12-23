"""回归守卫: 交付物自带 __main__ 自测但没跑过/跑红 → 不许报成功 (2026-11-02 cli.py 实跑)。

## 现场 (cli.py `/orchestrate 2 ...`, run 1793622187)

任务描述明确要求「`cli_probe_calc.py`（CPM 算法 + 拓扑排序，不少于 150 行，
**含 `__main__` 自测**）」。落盘后直接 `python3 cli_probe_calc.py`：

```
File "cli_probe_calc.py", line 247, in _self_test
AssertionError: 关键路径不匹配: 期望 {(2,3),(0,2),(3,4)}, 实际 {(0,1),(3,4),(2,3),(0,2),(1,3)}
```

而账本上：

- 该节点 `status=done` / dur=156737ms，整条 DAG `success=True`；
- 收尾节点答复「两个交付物均已实际落盘 ✅」；
- 该节点会话 `ex_6ac1e115` 的工具流水只有 `write_file` —— **一次 execute_shell 都没有**
  （`grep -c "python3 cli_probe_calc.py"` = 0）。

## 根因：三道门全部漏网

| 门 | 为什么没拦住 |
|---|---|
| 完成契约 (`completion_contract`) | 只查「文件存在 + 路径对」 |
| 验证器证据门 (`verification_issue`) | 本会话没有验证器命令（pytest/verify.sh…），无对象 |
| 口头声称门 | 答复没写「验证通过」，无对象 |

「文件存在」不等于「文件能用」，而任务本身已经把验收方式写死了（跑自测）。

## 本文件钉住的行为

1. 任务要求自测 + 本会话写过带 `if __name__ == "__main__"` 的 `.py` + **没跑过**
   → `selftest_not_run`，注入「现在真跑一次」的纠正。
2. 跑过但输出里有 Traceback / AssertionError（即便工具 success=True）
   → `selftest_failed`，纠正预算用尽后如实失败 `verification_selftest_failed`。
3. 通过运行必须**晚于最后一次写该文件**（改完不重跑 = 不算）。
4. 不误伤：任务没要求自测 / 交付物不是 .py / 没有 `__main__` 守卫 /
   改动之后有通过的验证器运行 → 一律放行。
"""

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from core.multi_agent_v2.agents.middleware import RunContext  # noqa: E402
from core.multi_agent_v2.agents.react_core import _postcondition_gate  # noqa: E402
from core.multi_agent_v2.agents.verify_claim import (  # noqa: E402
    consume_verification_nudge,
    verification_issue,
)
from core.multi_agent_v2.tools.tool_registry import _handle_update_goal  # noqa: E402

_TASK = ("在 ~/Desktop/cli_probe/ 下产出 cli_probe_calc.py：CPM 算法 + 拓扑排序，"
         "不少于 150 行，含 __main__ 自测")

_PY_OK = (
    "class CPM:\n"
    "    pass\n"
    "\n"
    "if __name__ == '__main__':\n"
    "    print('ok')\n"
)

_PY_BROKEN = _PY_OK  # 内容本身看不出来坏 —— 只有真跑才会红

_TRACEBACK = (
    "============================================================\n"
    "CPM & 拓扑排序 — 自测\n"
    "============================================================\n"
    "Traceback (most recent call last):\n"
    "  File \"cli_probe_calc.py\", line 289, in <module>\n"
    "    _self_test()\n"
    "AssertionError: 关键路径不匹配: 期望 {(2, 3), (0, 2), (3, 4)}\n"
)


# ── 构造工具账本 ──────────────────────────────────────────────────────

def _write(path, content=_PY_OK, success=True):
    return {
        "tool_call": {"name": "write_file", "arguments": {"path": path, "content": content}},
        "success": success,
        "result": {"content": [{"text": "ok"}]},
    }


def _shell(command, text, success=True):
    return {
        "tool_call": {"name": "execute_shell", "arguments": {"command": command}},
        "success": success,
        "result": {"content": [{"text": text}]},
    }


_RUN_OK = _shell("python3 ~/Desktop/cli_probe/cli_probe_calc.py",
                 "自测通过\n[本地] 返回码 0")
_RUN_RED = _shell("python3 ~/Desktop/cli_probe/cli_probe_calc.py", _TRACEBACK)
_VERIFIER_PASS = _shell("cd /tmp && python -m pytest -q",
                        "[本地] 返回码 0\n11 passed in 2.1s")


def _ctx(results, task=_TASK, answer=""):
    ctx = RunContext(task_description=task)
    ctx.tool_results = list(results)
    ctx.final_answer = answer
    return ctx


def _declare(ctx, answer="已完成，文件已写入桌面。"):
    ctx.final_answer = answer
    ctx._agent_declared_complete = True
    return ctx


def _path():
    return "/Users/Admin/Desktop/cli_probe/cli_probe_calc.py"


# ── 1. 没跑过 → 必须拦 ────────────────────────────────────────────────

def test_selftest_written_but_never_run_is_flagged():
    ctx = _ctx([_write(_path())])
    issue = verification_issue(ctx, "")
    assert issue, "交付物含自测且任务要求自测，从没跑过 → 必须报问题"
    assert issue["kind"] == "selftest_not_run", issue
    assert "python3" in issue["message"] or "cli_probe_calc.py" in issue["message"]


def test_selftest_issue_blocks_declared_complete():
    ctx = _declare(_ctx([_write(_path())]))
    blocked, reason = _postcondition_gate(ctx)
    assert blocked, "自测没跑就声明完成 → 完成门必须拦"
    assert "selftest" in reason, reason
    assert ctx.forced_instructions, "必须给模型可执行的纠正指令"
    assert not ctx.interrupted, "第一次是纠正, 不是判死"
    assert ctx.final_answer == ""


def test_update_goal_complete_rejected_when_selftest_never_ran():
    ctx = _ctx([_write(_path())])
    import asyncio
    res = asyncio.run(_handle_update_goal({"action": "complete"}, ctx))
    assert res.get("ok") is False, f"自测没跑就 announce complete 必须驳回: {res}"
    assert getattr(ctx, "_agent_declared_complete", False) is False
    assert "自测" in str(res.get("error") or ""), res


# ── 2. 跑红了（工具 success=True 但输出里有 Traceback）→ 必须拦 ─────────

def test_selftest_traceback_is_failure_even_if_tool_reported_success():
    ctx = _ctx([_write(_path()), _RUN_RED])
    issue = verification_issue(ctx, "")
    assert issue, "自测输出 AssertionError，工具返回 success=True 也不能当通过"
    assert issue["kind"] == "selftest_failed", issue
    assert "AssertionError" in issue["message"] or "Traceback" in issue["message"]


def test_selftest_failed_gives_up_honestly_after_budget():
    """selftest 预算（3 次, 2026-11-11）用尽 → 主代理挂「继续修/收手」弹窗,
    不再静默判死 (旧守卫语义迁移: 原断言 interrupted=True)。"""
    ctx = _ctx([_write(_path()), _RUN_RED])
    for _ in range(3):
        _declare(ctx)
        blocked, _r = _postcondition_gate(ctx)
        assert blocked
    _declare(ctx)
    blocked, _reason = _postcondition_gate(ctx)
    assert blocked
    assert getattr(ctx, "interrupted", False) is False, "弹窗态不该立即判死"
    assert ctx.exit_reason == "verification_selftest_failed", ctx.exit_reason
    assert getattr(ctx, "_verification_blocked", False) is True
    assert len(getattr(ctx, "clarification_options", None) or []) == 2
    assert "验证" in (ctx.final_answer or "") or "自测" in (ctx.final_answer or "")


# ── 3. 跑绿了才放行；改动之后必须重跑 ────────────────────────────────

def test_selftest_passing_run_after_write_releases_gate():
    ctx = _ctx([_write(_path()), _RUN_OK])
    assert verification_issue(ctx, "") is None


def test_selftest_pass_before_last_edit_is_stale():
    """跑绿之后又改了文件 → 通过记录过期，必须重跑。"""
    ctx = _ctx([_write(_path()), _RUN_OK, _write(_path(), _PY_BROKEN)])
    issue = verification_issue(ctx, "")
    assert issue, "跑绿是在改动之前 → 通过记录过期"
    assert issue["kind"] in ("selftest_not_run", "selftest_failed", "selftest_stale")


# ── 4. 不误伤 ───────────────────────────────────────────────────────

def test_task_without_selftest_request_is_not_gated():
    ctx = _ctx([_write(_path())], task="写一个数据清洗脚本，保存到 ~/Desktop/clean.py")
    assert verification_issue(ctx, "") is None


def test_non_python_deliverable_is_not_gated():
    ctx = _ctx([_write("/Users/Admin/Desktop/x/readme.md", "if __name__ == '__main__': 示例")])
    assert verification_issue(ctx, "") is None


def test_python_without_main_guard_is_not_gated():
    ctx = _ctx([_write(_path(), "def add(a, b):\n    return a + b\n")])
    assert verification_issue(ctx, "") is None


def test_fresh_passing_verifier_suppresses_selftest_gate():
    """改动之后有通过的验证器运行 → 说明验收已经发生过，别再多催一次。"""
    ctx = _ctx([_write(_path()), _VERIFIER_PASS])
    assert verification_issue(ctx, "") is None


def test_nudge_counter_is_bounded():
    issue = {"kind": "selftest_not_run", "counter": "_selftest_nudges", "message": "跑一下"}
    ctx = RunContext(task_description=_TASK)
    got = [consume_verification_nudge(ctx, issue) for _ in range(5)]
    assert got[0] and got[1] and got[2], "前 3 次给纠正 (2026-11-11 MAX_NUDGES=3)"
    assert not got[3] and not got[4], "第 4 次起不再催（交完成门: 主代理挂弹窗, 收手才失败）"
