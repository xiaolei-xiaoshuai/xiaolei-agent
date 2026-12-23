"""cli/handlers/resume_cp_handler.py — /resume <cp_id> 断点续跑。

/resume <cp_id>          回滚到检查点状态并续跑任务（可寻址任意 checkpoint）
/resume                  列出可用检查点（新→旧）

安全：核心零 UI，只产结构化数据 + 打印；回滚依据 core.patches.restore
（基于 .orig 改前快照，避免 diff 格式不规范导致的还原失败）。
"""

from __future__ import annotations

import shlex
from types import SimpleNamespace

from cli.colors import print_error, print_info, print_success, print_warning
from core.memory.rollback_confirm import (
    find_checkpoint,
    list_available_checkpoints,
    rollback_action_selected,
)

__all__ = ["handle_resume"]

_USAGE = (
    "用法:\n"
    "  /resume <cp_id>     回滚到检查点并续跑任务\n"
    "  /resume             列出可用检查点（新→旧）\n"
)


def _short(cid: str) -> str:
    return cid[:12] if cid else "—"


async def handle_resume(parsed_cmd, cli) -> None:
    """处理 /resume <cp_id> 命令。

    回滚文件到检查点状态后，尝试续跑当前会话的任务。
    """
    action = (getattr(parsed_cmd, "action", "") or "").strip()
    try:
        tokens = shlex.split(action)
    except ValueError as e:
        print_error(f"参数解析失败: {e}")
        return

    if not tokens:
        cps = list_available_checkpoints()
        if not cps:
            print_info("暂无可用检查点。")
            return
        print_info(f"可用检查点（新→旧，共 {len(cps)} 个）:")
        for cp in cps:
            print_info(f"  {_short(cp.checkpoint_id)}  {cp.summary[:70]}")
        print_info("用法: /resume <cp_id> 回滚到该检查点并续跑")
        return

    cp_id = tokens[0]
    target = find_checkpoint(cp_id)
    if target is None:
        print_error(f"未找到检查点: {cp_id}")
        print_info("提示: 先用 /resume 列出可用检查点，再指定完整 ID 或前缀。")
        return

    # 执行回滚：构造最小 ctx 载体，传入 checkpoint_id 直接定位
    _rc_ctx = SimpleNamespace()
    _rb = rollback_action_selected(_rc_ctx, checkpoint_id=target.checkpoint_id)
    if not _rb.get("ok"):
        print_error(f"回滚失败：{_rb.get('error')}")
        return

    _rolled = ", ".join(_rb.get("rolled_back", []))
    print_success(
        f"已回滚到检查点 {_short(target.checkpoint_id)}"
        + (f"（文件：{_rolled}）" if _rolled else "")
    )
    print_info(f"检查点摘要：{target.summary}")

    # 续跑：把回滚后的状态作为新任务提交，让主代理基于回滚后文件继续执行
    _followup = (
        f"已回滚到检查点 {_short(target.checkpoint_id)}，文件已恢复到该检查点记录的状态"
        + (f"（{_rolled}）" if _rolled else "")
        + "。请基于回滚后的状态继续执行之前的任务，重新验证并落地交付物。"
    )
    try:
        await cli.chat_handler.handle_smart_request(_followup)
    except Exception as e:  # noqa: BLE001 — 续跑触发失败不应让命令本身报错
        print_warning(f"回滚已完成，但自动续跑未触发：{e}")
        print_info("请手动输入任务描述继续执行，或说「继续」恢复。")
