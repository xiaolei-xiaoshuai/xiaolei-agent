"""cli/handlers/qa_handler.py — /qa 质检门运行时开关（2026-12-08）。

/qa              查看当前状态（总开关 + 新旧实现 + 本轮跳过标记）
/qa off          关闭整个质检门  → XIAOLEI_QUALITY_GATE=0
/qa on           开启整个质检门  → XIAOLEI_QUALITY_GATE=1
/qa old          切回旧实现（单次 LLM 审叙述）→ XIAOLEI_INDEPENDENT_QA=0
/qa new          切到新实现（独立 ReAct 查现场）→ XIAOLEI_INDEPENDENT_QA=1
/qa skip         仅下一轮跳过质检（一次性 env 标记，run_react 入口消费）

为什么是运行时改 os.environ 而不是落配置：
  `_quality_gate_enabled()`（react_core.py）与 `independent_qa_enabled()`
  （quality_agent.py）都是**每次调用才读 os.environ**，不缓存。故进程内改
  env 立即对当前会话后续所有质检门调用生效，无需重启 / export。
  不持久化到 .env —— 这是临时运行时开关，不是配置。
"""

from __future__ import annotations

import os

from cli.colors import print_error, print_info, print_success, print_warning

__all__ = ["handle_qa"]

_USAGE = (
    "用法:\n"
    "  /qa               查看当前质检门状态\n"
    "  /qa off           关闭质检门（等价于 XIAOLEI_QUALITY_GATE=0）\n"
    "  /qa on            开启质检门（XIAOLEI_QUALITY_GATE=1）\n"
    "  /qa old           切回旧质检实现（单次 LLM 审叙述）\n"
    "  /qa new           切到独立 ReAct 质检（查仓库现场）\n"
    "  /qa skip          仅下一轮跳过质检（一次性）\n"
)

# 环境变量常量（与 core 侧同源，避免字符串漂移）
_ENV_GATE = "XIAOLEI_QUALITY_GATE"
_ENV_INDEPENDENT = "XIAOLEI_INDEPENDENT_QA"
_ENV_SKIP_ONCE = "XIAOLEI_QA_SKIP_ONCE"


def _status() -> None:
    """读真实开关函数而非裸 env —— 反映"未设置默认关 / 显式 1 才开"的真实判定口径。"""
    try:
        from core.multi_agent_v2.agents.quality_agent import (
            INDEPENDENT_QA_IMPLEMENTED,
            independent_qa_enabled,
        )
        from core.multi_agent_v2.agents.react_core import _quality_gate_enabled

        gate = _quality_gate_enabled()
        qa = independent_qa_enabled()
        impl_ready = INDEPENDENT_QA_IMPLEMENTED
    except Exception as e:  # noqa: BLE001 — 状态展示失败不拖垮命令
        print_error(f"读取质检状态失败: {e}")
        return

    gate_env = os.environ.get(_ENV_GATE)
    qa_env = os.environ.get(_ENV_INDEPENDENT)
    skip = os.environ.get(_ENV_SKIP_ONCE, "") == "1"
    print_info("\n◇ 质检门状态")
    print_info(
        f"  · 总开关: {'开 🔔' if gate else '关 🔕'}"
        f"  (env {_ENV_GATE}={gate_env or '<未设置>'})"
    )
    if impl_ready:
        impl_label = "新 · 独立 ReAct 查现场" if qa else "旧 · 单次 LLM 审叙述"
    else:
        impl_label = "单次 LLM 审叙述（本分支未接独立 ReAct 质检，env 仅占位）"
    print_info(f"  · 实现:   {impl_label}")
    if impl_ready:
        print_info(f"    (env {_ENV_INDEPENDENT}={qa_env or '<未设置>'})")
    if skip:
        print_warning("  · 下一轮: 已标记跳过质检（/qa skip，一次性）")
    else:
        print_info("  · 下一轮: 正常质检")
    print_info(f"  切换: /qa off|on|old|new|skip — 详见 /qa")


def handle_qa(parsed_cmd, cli) -> None:
    """命令入口：解析子命令 → 改 env → 回执。"""
    raw = " ".join(
        p for p in (
            getattr(parsed_cmd, "action", "") or "",
            getattr(parsed_cmd, "remaining", "") or "",
        ) if p
    ).strip().lower()

    if raw in ("", "status", "状态", "?"):
        _status()
        return

    if raw in ("off", "disable", "关闭", "取消"):
        os.environ[_ENV_GATE] = "0"
        print_success("质检门已关闭 🔕（XIAOLEI_QUALITY_GATE=0，立即生效）")
    elif raw in ("on", "enable", "开启"):
        os.environ[_ENV_GATE] = "1"
        print_success("质检门已开启 🔔（XIAOLEI_QUALITY_GATE=1，立即生效）")
    elif raw in ("old", "legacy", "旧"):
        os.environ[_ENV_INDEPENDENT] = "0"
        print_info("已切回旧质检实现（XIAOLEI_INDEPENDENT_QA=0，单次 LLM 审叙述）")
    elif raw in ("new", "independent", "新"):
        os.environ[_ENV_INDEPENDENT] = "1"
        print_info("已切到独立 ReAct 质检（XIAOLEI_INDEPENDENT_QA=1，查仓库现场）")
        try:
            from core.multi_agent_v2.agents.quality_agent import INDEPENDENT_QA_IMPLEMENTED
            if not INDEPENDENT_QA_IMPLEMENTED:
                print_warning("⚠️ 本分支未接入独立 ReAct 质检实现，env 已置位但质检门仍走单次 LLM 审叙述")
        except Exception:  # noqa: BLE001
            pass
    elif raw in ("skip", "本轮跳过", "跳过"):
        os.environ[_ENV_SKIP_ONCE] = "1"
        print_warning("下一轮质检已标记跳过 ⏭️（一次性，run_react 入口消费后自动复位）")
    else:
        print_error(f"未知子命令: /qa {raw}")
        print_warning(_USAGE)
        return

    _status()
