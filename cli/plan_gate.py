"""Plan-only 模式完成弹窗 — 三分支门 (2026-11-20)。

照 /think 链路做: plan-only 轮跑完 (ctx.plan_only_mode, 只写计划 + 只读探查)
且成功后, 弹三分支让用户拍板:

  ✅ 执行计划   → 解除 plan 门, 计划文件文本注入请求, 调用 execute_fn 直接开工;
  ✋ 不执行     → 停止, 计划已存盘 ~/.xiaolei/plans/<sid>.md,
                  提示「可用 -c / resume 续接」(接 task_continuation);
  ✏️ 其他(补充) → blocking_input() 收自由补充 → 带补充重进 plan-only 跑一轮
                  (replan_fn) → 完事再弹 (循环), 直到选执行或不执行。

UI 路径 (照 popups 的既有分工):
  - 全屏 TUI: select_option 内部走 pick_blocking (maybe_offload 丢 worker 线程),
    补充输入走 sess.blocking_input;
  - 非 TUI 终端: curses radiolist / 编号兜底, 补充输入走 input()。
  - 非交互 (stdin 不可读/取消) → 返回 None: 不阻塞主流程, 计划照存盘。

返回值契约:
  ("execute", 增强后的请求文本)     — 调用方拿文本跑 execute_fn;
  ("not_execute", None)            — 调用方把本轮当「计划已存盘」收尾;
  None                              — 弹窗不可用, 调用方保留 plan-only 原结果。
"""
from __future__ import annotations

import os
from typing import Any, Awaitable, Callable, Optional, Tuple

_OPT_EXECUTE = "✅ 执行计划"
_OPT_NOT = "✋ 不执行"
_OPT_SUPPLEMENT = "✏️ 补充并重规划"

# 补充循环上限 — 防无限重规划 (用户随时可选手动分支跳出)
_MAX_SUPPLEMENT_ROUNDS = 5


def _plan_text(session_id: str) -> str:
    """读落盘计划文件; 没有/读不出 → 空串 (不崩)。"""
    try:
        from core.multi_agent_v2.agents.plan_mode_gate import plan_file_path
        path = plan_file_path(session_id)
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                return f.read().strip()
    except Exception:
        pass
    return ""


def plan_ready(session_id: str) -> bool:
    """规划轮是否产出了可执行的计划 — plan_gate 触发的权威判据。

    2026-11-22 真机死锁修复: 旧口径用 `result.success` 判断规划轮是否该弹三分支,
    但规划模式下 agent 被禁止写桌面交付物 → 完成契约因"缺少必需文件"判 success=False
    → plan_gate 永远不弹 → 无法切 T1 → 死锁。规划轮的真正产出是**计划文件本身**,
    不是交付物, 所以判定改为"计划已落盘": 只要 plans/<sid>.md 存在且非空, 就给用户
    「执行 / 不执行 / 补充」的选择权。
    """
    return bool(_plan_text(session_id))


def build_execution_request(user_request: str, session_id: str) -> str:
    """执行分支: 计划文件文本并入请求 — 执行轮看到批准的计划, 不从头重做。

    2026-12-05 计划去腐化第二层: 把旧软话「发现有误先说明再调整」升级为可操作的
    硬流程 —— 发现计划与现场事实不符时, 先声明「计划修订 vN + 理由」再改 todo,
    禁止静默重建清单 (旧行为导致清单换三次、进度标不准)。
    """
    text = _plan_text(session_id)
    parts = [
        str(user_request or ""),
        "\n\n[计划执行] 上述任务已完成规划并经用户批准, 照下面已批准的计划执行, "
        "不要从头重新规划。"
        "\n[计划修订·硬流程] 执行中一旦发现计划与现场事实不符, 禁止静默重建 todo / "
        "偷偷换清单。必须先用文本声明一次「计划修订 vN: <理由>」(N 为递增版本号: "
        "计划文件里 `计划修订版本: N` 存在则取其值 +1, 否则从 1 起; 同一轮多次修订"
        "依次递增), 说清哪条计划错、错在哪、现场事实是什么, 再用 write_todos 调整清单。"
        "进度只有单一真相源: write_todos 清单是唯一进度载体; 批准的计划只做意图参考, "
        "不在计划里重复列进度; spec / 需求文档只做验收基准。",
    ]
    if text:
        parts.append("\n## 已批准计划\n" + text + "\n")
    return "\n".join(parts)


def _notice_no_execute(session_id: str = "") -> str:
    try:
        from core.multi_agent_v2.agents.plan_mode_gate import plan_file_path
        return (f"计划已存盘: {plan_file_path(session_id)} (按本会话 sid 命名)。"
                f"稍后可用 -c / resume 续接执行, 或直接 /plan 关掉规划模式后重发任务。")
    except Exception:
        return "计划已存盘 (~/.xiaolei/plans/), 稍后可用 -c / resume 续接。"


def _print_notice(msg: str) -> None:
    """渲染走 stdout — TUI 下桥接管进日志区, 终端直出。"""
    try:
        print(msg, flush=True)
    except Exception:
        pass


async def _free_input(prompt: str) -> Optional[str]:
    """补充输入: TUI → blocking_input (worker 线程, 界面照画); 终端 → input()。

    取消/EOF/不可用 → None (调用方回主列表, 不静默丢)。
    """
    try:
        from cli import tui_bridge
        sess = tui_bridge.active_session()
        if sess is not None and hasattr(sess, "blocking_input"):
            val = await tui_bridge.maybe_offload(lambda: sess.blocking_input(prompt))
            return (str(val).strip() if val is not None else None) or None
    except Exception:
        pass
    try:
        val = input(prompt)
        return (str(val).strip()) or None
    except (EOFError, KeyboardInterrupt):
        return None


async def _pick_three_options(plan_summary: str) -> Optional[str]:
    """三分支选择 — 走 popups.select_option (TUI/curses/编号 自动分派)。

    系统固定弹窗: allow_custom=False, show_preview=False (照 P0-1 口径)。
    取消/非交互 → None。
    """
    from cli import popups
    opts = [
        {"label": _OPT_EXECUTE, "description": "切执行模式, 注入计划直接开工"},
        {"label": _OPT_NOT, "description": "停止, 计划已存盘 (可用 -c / resume 续接)"},
        {"label": _OPT_SUPPLEMENT, "description": "输入补充 → 带补充重跑一轮规划"},
    ]
    try:
        sel = await popups.select_option(
            "规划完成 — 接下来怎么做?",
            opts,
            header=plan_summary,
            show_preview=False,
            allow_custom=False,
            searchable=False,
        )
    except Exception:
        return None
    if sel is None:
        return None
    label = str(sel) if not isinstance(sel, str) else sel
    if label in (_OPT_EXECUTE, _OPT_NOT, _OPT_SUPPLEMENT):
        return label
    return None


async def run_plan_gate(
    user_request: str,
    result: dict,
    execute_fn: Callable[[str], Awaitable[dict]],
    replan_fn: Callable[[str], Awaitable[dict]],
    session_id: str = "",
) -> Optional[Tuple[str, Any]]:
    """plan-only 成功后的三分支弹窗; 内部循环直到 执行 / 不执行。

    execute_fn(text): 解除 plan 门跑执行轮 (返回 run 结果 dict);
    replan_fn(text): 带补充重跑一轮 plan-only (返回 run 结果 dict)。
    """
    plan_text = _plan_text(session_id)
    plan_summary = (
        f"📋 计划 {len(plan_text)} 字" + (f" · {plan_text.splitlines()[0][:40]}" if plan_text else "")
    )

    rounds = 0
    while True:
        choice = await _pick_three_options(plan_summary)
        if choice is None:
            # 弹窗不可用 (非交互/取消) — 不阻塞: 计划照存, 原结果保留
            _print_notice(_notice_no_execute(session_id))
            return None
        if choice == _OPT_EXECUTE:
            # 2026-11-22: 用户拍板执行 → 切出规划模式 (T0→T1 调试), 下一任务轮走正常执行链路。
            # 旧行为: 执行完仍停在 T0, 下一任务轮又被 plan_only 拦截 (用户现场: 计划执行完
            # 后弹窗问"继续执行", 但档位没切, 调试/自动模式形同虚设)。
            try:
                from core.services import confirm_tier as _ct
                if _ct.get_tier() == 0:
                    # T0 → T1：set_tier 内部触发同步回调，自动把 parser.plan_mode 清成 False。
                    _ct.set_tier(1)  # 调试模式: 非危险 shell 自动放行, 危险地板仍弹
                else:
                    # /plan 独立开规划时档位可能非 T0（如 T1/T2 + plan_mode=True）。
                    # 此时 set_tier 不触发，必须显式同步清标记位，否则下一轮任务仍被
                    # plan_mode_active 误判成规划模式（2026-12-02 模式切换修复）。
                    from cli.command_parser import get_command_parser
                    _ct.sync_parser_state(get_command_parser())
            except Exception:
                pass
            return "execute", build_execution_request(user_request, session_id)
        if choice == _OPT_NOT:
            _print_notice(_notice_no_execute(session_id))
            return "not_execute", None

        # ── 补充分支: 收自由补充 → 带补充重跑一轮 plan-only → 再弹 ──
        rounds += 1
        if rounds > _MAX_SUPPLEMENT_ROUNDS:
            _print_notice(f"补充已达 {rounds - 1} 轮上限, 本轮不再重规划。"
                          " 计划已存盘, 稍后可 -c / resume 续接。")
            return "not_execute", None
        extra = await _free_input("✏️  补充说明 (回车=跳过本轮补充): ")
        if not extra:
            continue  # 空补充 → 回三分支重选
        rq = f"{user_request}\n\n[用户补充] {extra}"
        _print_notice(f"带补充重跑规划 (第 {rounds} 轮)…")
        new_result = await replan_fn(rq)
        if not new_result.get("success") or new_result.get("exit_reason") == "user_interruption":
            _print_notice("重规划未完成/被中断 — 计划已存盘, 稍后可 -c / resume 续接。")
            return "not_execute", None
        # 重规划成功 → 刷新计划摘要, 循环再弹
        result = new_result
        plan_text = _plan_text(session_id)
        plan_summary = (
            f"📋 计划 {len(plan_text)} 字 (已含补充)"
            + (f" · {plan_text.splitlines()[0][:40]}" if plan_text else "")
        )
