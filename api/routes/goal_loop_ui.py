"""api/routes/goal_loop_ui.py — 网页版 /goal · /loop 内联斜杠命令（UI_COMMANDS 侧）。

背景：网页版「目标/循环」视图（GoalLoopView）走 REST `/api/goal-loop/*`，但聊天输入框
的内联 `/` 快挑菜单 + 斜杠分派 + ⌘K 目录合并**三处都以 `session_adapter.UI_COMMANDS`
为单源**。/goal /loop 此前只在 CLI 侧、没进 UI_COMMANDS，所以网页内联菜单搜不到。

本模块补两条 UI 命令（`goal` 一次性自检 · `loop` 事件触发型，镜像 CLI 语义），
直接复用 goal_loop.py 的原语（_get_or_restore / _run_one_tick / create 逻辑 /
loop_continuation.list_loops），不重造、不 import cli（满足 api 顶层 no-cli-import AST 锁）。

语义对齐 CLI loop_handler：
  /goal [任务 "条件"]   → 新建 /goal loop（watch=False）+ 立即 tick；空参 → 列在途
  /goal status          → 最近一个 loop 进度（任务/条件/轮次/exit_reason）
  /goal stop [loop_id]  → 停（缺省停最近一个在途）
  /goal add [任务] [条件]→ 追加任务/条件（镜像 CLI /goal add，缺省追加到最近在途）
  /loop …               → 同 /goal，但 watch=True（事件触发型，进常驻驱动）
"""

from __future__ import annotations

import re
from typing import Any, Dict

from core.memory.loop_continuation import list_loops

from . import goal_loop as gl


# ---------------------------------------------------------------------------
# rest 解析（「任务」「条件」或 任务 "条件"，支持引号包裹）
# ---------------------------------------------------------------------------

_QUOTE_RE = re.compile(r'["“”]([^"“”]+)["“”]')


def _split_task_condition(rest: str) -> tuple[str, str]:
    """'/goal 写报告 检查全过' → ('写报告','检查全过')；引号包裹同 CLI 口径。"""
    rest = (rest or "").strip()
    if not rest:
        return "", ""
    m = _QUOTE_RE.search(rest)
    if m:
        condition = m.group(1).strip()
        # 条件 = 引号内那段；任务 = 引号之前（去掉尾部残留引号/空格）
        before = rest[: m.start()].strip()
        task = before
        return task, condition
    # 无引号：首个空格切分（任务 / 条件）
    parts = rest.split(None, 1)
    return (parts[0].strip(), parts[1].strip() if len(parts) > 1 else "")


def _subcommand(rest: str) -> tuple[str, str]:
    """rest 以 status/stop/add/tick 开头 → 子命令；否则 ('', rest)。"""
    r = (rest or "").strip()
    if not r:
        return "", ""
    head, _, tail = r.partition(" ")
    head = head.lower()
    if head in ("status", "stop", "add", "tick"):
        return head, tail.strip()
    return "", r


def _recent_loop(watch: bool) -> Dict[str, Any] | None:
    """最近一个 loop（按 saved_at 新→旧）；watch=True 时优先取 watch 型。"""
    rows = list_loops(gl.ui_user_id())
    if not rows:
        return None
    rows = sorted(rows, key=lambda r: str(r.get("saved_at", "")), reverse=True)
    if watch:
        w = [r for r in rows if r.get("watch")]
        if w:
            return w[0]
    return rows[0]


# ---------------------------------------------------------------------------
# UI_COMMANDS 注册体（被 session_adapter UI_COMMANDS 末尾合并）
# ---------------------------------------------------------------------------


def _goal_loop_handler(cmd_name: str):
    """生成 fn(s, rest) → str；cmd_name ∈ {goal, loop}。watch = (cmd_name=='loop')。"""
    watch = cmd_name == "loop"

    def _usage() -> str:
        w = "事件触发型（/loop，进常驻驱动）" if watch else "一次性自检（/goal）"
        return (
            f"/{cmd_name} 用法（{w}）:\n"
            f"- `/{cmd_name} 「任务」「条件」` 新建 + 立即跑一轮（条件可选）\n"
            f"- `/{cmd_name} status` 看最近一个循环进度\n"
            f"- `/{cmd_name} add 「任务」/「条件」` 追加（缺省到最近在途）\n"
            f"- `/{cmd_name} stop [loop_id]` 强制终止（缺省停最近在途）\n"
            f"- `/{cmd_name} tick [loop_id]` 手动立即跑一轮（不受驱动开关限）"
        )

    def _fmt_status(st: Dict[str, Any]) -> str:
        tasks = st.get("tasks") or []
        conds = st.get("conditions") or []
        t_done = sum(1 for t in tasks if t.get("done"))
        c_sat = sum(1 for c in conds if c.get("satisfied"))
        lines = [
            f"**循环 {st.get('loop_id','')[:8]}** — iter {st.get('iteration',0)}/{st.get('max_iterations','?')}"
            f" · 任务 {t_done}/{len(tasks)} · 条件 {c_sat}/{len(conds)}"
            + (f" · {st.get('exit_reason')}" if st.get("exit_reason") else "")
            + (" · ✅完成" if st.get("done") else " · 在途"),
        ]
        for t in tasks:
            lines.append(f"  {'✅' if t.get('done') else '⬜'} {t.get('desc','')[:60]}")
        for c in conds:
            lines.append(f"  {'🔎' if c.get('satisfied') else '⚠'} {c.get('desc','')[:60]}")
        return "\n".join(lines)

    def fn(s: Dict[str, Any], rest: str) -> str:
        sub, tail = _subcommand(rest)
        # 列在途（空参 / 只写了子命令名）
        if not sub:
            task, cond = _split_task_condition(rest)
            if not task:
                rows = list_loops(gl.ui_user_id())
                pend = [r for r in rows if not r.get("done")]
                if not pend:
                    return "（当前无在途外层循环；`/" + cmd_name + " 「任务」「条件」` 新建一个）"
                r0 = sorted(rows, key=lambda r: str(r.get("saved_at", "")), reverse=True)[0]
                lm = gl._get_or_restore(r0["loop_id"])
                return _fmt_status(lm.get_status() if lm else r0)
            # 新建 + 立即 tick
            sid = s.get("id", "")
            lm = gl.LoopManager(gl.ui_user_id(), sid)
            lm.start_loop([task], [cond] if cond else [], 10)
            lm.watch = watch
            lm.persist()
            gl._MANAGERS[lm.loop_id] = lm
            gl._FN_CACHE.pop(lm.loop_id, None)
            import asyncio

            asyncio.create_task(gl._run_one_tick(lm.loop_id))
            return f"已发起 /{cmd_name} 循环 `{lm.loop_id[:8]}`（任务: {task[:40]}{(' · 条件: ' + cond[:40]) if cond else ''}），正在跑第 1 轮…"
        if sub == "status":
            target = _recent_loop(watch)
            if not target:
                return "（无循环）"
            lm = gl._get_or_restore(target["loop_id"])
            return _fmt_status(lm.get_status() if lm else target)
        if sub == "stop":
            lid = tail or (_recent_loop(watch) or {}).get("loop_id")
            if not lid:
                return "（无可停的循环）"
            lm = gl._get_or_restore(lid)
            if lm is None:
                return f"⚠️ 循环 {lid[:8]} 不存在"
            lm.stop_loop()
            lm.persist()
            return f"已停止循环 `{lid[:8]}`（user_stopped）"
        if sub == "add":
            a_task, a_cond = _split_task_condition(tail)
            target = _recent_loop(watch)
            if not target:
                return "（无在途循环可追加；先 `/" + cmd_name + " 「任务」` 新建）"
            lid = target["loop_id"]
            lm = gl._get_or_restore(lid)
            if lm is None:
                return f"⚠️ 循环 {lid[:8]} 不存在"
            if a_task:
                lm.add_task(a_task)
            if a_cond:
                lm.add_condition(a_cond)
            has_pending = any(not t.get("done") for t in lm.tasks) or any(
                not c.get("satisfied") for c in lm.conditions
            )
            if has_pending:
                lm.done = False
                lm.exit_reason = None
                gl._ensure_budget(lm)
                lm.persist()
                import asyncio

                asyncio.create_task(gl._run_one_tick(lid))
                return f"已追加到循环 `{lid[:8]}`（任务 {'+' + a_task[:30] if a_task else ''} {'条件+' + a_cond[:30] if a_cond else ''}）并重启驱动"
            lm.persist()
            return f"已追加到循环 `{lid[:8]}`（无在途项，仅记录）"
        if sub == "tick":
            lid = tail or (_recent_loop(watch) or {}).get("loop_id")
            if not lid:
                return "（无可 tick 的循环）"
            if gl._get_or_restore(lid) is None:
                return f"⚠️ 循环 {lid[:8]} 不存在"
            import asyncio

            asyncio.create_task(gl._run_one_tick(lid))
            return f"已触发循环 `{lid[:8]}` 立即跑一轮（非阻塞）"
        return _usage()

    return fn


_GOAL_DESC = "目标循环（一次性自检）：`/goal 「任务」「条件」` 发起；status/add/stop/tick 子命令"
_LOOP_DESC = "触发循环（事件型，进常驻驱动）：`/loop 「任务」「条件」` 发起；status/add/stop/tick 子命令"

GOAL_LOOP_UI_COMMANDS = [
    {
        "name": "goal",
        "desc": _GOAL_DESC,
        "fn": _goal_loop_handler("goal"),
        "example": 'goal 写报告 "检查全过"',
        "engine": False,
    },
    {
        "name": "loop",
        "desc": _LOOP_DESC,
        "fn": _goal_loop_handler("loop"),
        "example": 'loop 监控构建 "构建成功"',
        "engine": False,
    },
]
