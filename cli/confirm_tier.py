"""确认档位 (confirm tier) — 会话内三档确认强度, 对标 Claude Code 的 Shift+Tab 切模式.

实现已下沉至 core/services/confirm_tier.py (2026-11-16 O1/O2 分层修复)。
本模块保留为 re-export 薄壳, 所有既有 from cli import confirm_tier ... 的导入路径不变。
"""
from core.services.confirm_tier import (  # noqa: F401
    KIND_SHELL_GATE,
    KIND_UI_CONFIRM,
    _ENV,
    _MODE_NAMES,
    _STATE,
    _TIER_NAMES,
    apply_launch,
    auto_approve,
    clear_t0_allow,
    cycle,
    decide_before_pty_check,
    get_tier,
    parse_tier_arg,
    plan_only_active,
    register_sync_callback,
    set_tier,
    sync_parser_state,
    t0_allowed,
    t0_allow,
    t0_disallow,
    tier_label,
    should_auto_approve,
)
