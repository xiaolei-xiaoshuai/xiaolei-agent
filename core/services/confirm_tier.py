"""确认档位 (confirm tier) — 会话内三档确认强度, 对标 Claude Code 的 Shift+Tab 切模式.

下沉自 cli/confirm_tier.py (2026-11-16 O1/O2 分层修复): core 层不得反向依赖 cli。
cli/confirm_tier.py 保留为 re-export 薄壳, 所有既有导入路径不变。

三档真值表 (should_auto_approve, kind ∈ {KIND_SHELL_GATE, KIND_UI_CONFIRM}):

    │ 档位 │ kind       │ dangerous │ 结果 │
    │ T0 严格 │ *        │ *         │ False (零变化, 默认) │
    │ T1 仅危险 │ shell_gate │ False    │ True  │
    │ T1 仅危险 │ shell_gate │ True     │ False (危险地板仍弹) │
    │ T1 仅危险 │ ui_confirm │ *        │ False │
    │ T2 全自动 │ shell_gate │ *        │ True  (自动模式: 所有命令权限通用) │
    │ T2 全自动 │ ui_confirm │ *        │ True  (自动模式: 所有命令权限通用) │

危险地板 (T0/T1 不绕过, 弹窗照弹; T2 自动模式下全放行, 不再弹):
  - banned (gate 硬拒, 到不了回调, 与档位无关)
  - priv (sudo/su/doas, T2 下自动放行; T0/T1 仍确认 + 密码)
  - 破坏性 shell (rm -rf 级, is_destructive_command, T2 下自动放行)
  - mode=local 出墙 (无沙盒隔离, T2 下自动放行)
  - 敏感路径写入 (is_sensitive_write_path: ~/.ssh / /etc / /usr ..., T2 下自动放行)

档位**仅会话内有效** (纯内存, 不落配置): 启动开关 `--confirm-tier` /
env `XIAOLEI_CONFIRM_TIER` + 运行期 Shift+Tab 循环 + `/confirm` 手切。
自动放行返回的是 "allow" (单此一次), 不是 "allow_session" (不写会话记忆)。
"""
from typing import Dict, Optional

# ── 会话内状态 (纯内存, 不落盘; 进程级单例) ──
_STATE: Dict[str, object] = {"tier": 0, "t0_allow": set()}

# 2026-12-02: 档位变更同步回调。CLI 启动时注册（传 parser），core 不反向 import cli。
# set_tier / cycle 切档后自动调它，把 parser.plan_mode 标记位对齐到档位——
# 根治「档位切到 T1/T2 但标记位残留 True → 底栏仍显示规划模式 + 下一轮任务仍走规划」。
# 回调签名: () -> None；内部防御式，失败不影响档位切换本身。
_STATE["_sync_cb"] = None

_ENV = "XIAOLEI_CONFIRM_TIER"

KIND_SHELL_GATE = "shell_gate"     # 权限闸弹窗 (shell/write/edit/fetch)
KIND_UI_CONFIRM = "ui_confirm"     # 通用 Y/N UI 确认 (模型切换 / 续接 / select_option 确认循环)

_TIER_NAMES = {"0": 0, "1": 1, "2": 2,
               "strict": 0, "lite": 1, "auto": 2}

# 2026-11-22 用户拍板: T0 档位 = 规划模式 = /plan 效果 (只写计划到 ~/.xiaolei/plans/,
# 不执行不写 Desktop)。旧语义 T0 仅是"每步都弹确认"的权限档位, 不改任务执行方式,
# 用户现场 (session 29dc95fe) 跑 T0 仍走纯 ReAct 写 Desktop/v2_result.txt, 证明纯改名不够。
# 修法: T0 档位即 plan_only 状态 — 任务入口 (chat_handler/base) 读 parser.plan_mode_active
# 时 T0 自动点亮, 任务轮结束后 sync_parser_state 把 plan_mode 翻回 False, 下一轮正常执行。
# 切到 T1/T2 时 sync 把 plan_mode 关掉。`/plan` 命令仍独立可用 (toggle plan_mode 直接翻位)。
_MODE_NAMES = {0: "规划模式", 1: "调试模式", 2: "自动模式"}


def plan_only_active() -> bool:
    """当前档位是否处于规划 (plan_only) 状态。

    2026-11-22: T0 档位 = 规划模式 = /plan 效果, 直接返回 True; T1/T2 返回 False。
    任务入口 (chat_handler L2060/L2339 同口径) 用这个判断是否走 plan_only 链路;
    任务轮结束时调 sync_parser_state 把 parser.plan_mode 翻回 False (下一轮正常执行)。
    """
    return get_tier() == 0


def get_tier() -> int:
    """当前档位 (0/1/2)。"""
    return int(_STATE["tier"])


def _notify_sync() -> None:
    """档位变更后触发 CLI 注册的同步回调（对齐 parser.plan_mode 标记位）。"""
    cb = _STATE.get("_sync_cb")
    if cb is None:
        return
    try:
        cb()
    except Exception:
        pass


def register_sync_callback(cb) -> None:
    """CLI 启动时注册档位→标记位同步回调（core 不反向依赖 cli）。"""
    _STATE["_sync_cb"] = cb


def set_tier(value) -> bool:
    """设档位: 0/1/2 或 "strict"/"lite"/"auto"; 非法 no-op 返回 False。"""
    try:
        _STATE["tier"] = _TIER_NAMES[str(value).lower()]
        _notify_sync()   # 切档即清标记位（2026-12-02）
        return True
    except (KeyError, TypeError):
        return False


def cycle() -> int:
    """Shift+Tab 循环: 0 → 1 → 2 → 0。返回新档位。"""
    _STATE["tier"] = (int(_STATE["tier"]) + 1) % 3
    _notify_sync()   # 切档即清标记位（2026-12-02）
    return _STATE["tier"]


def parse_tier_arg(raw: Optional[str]) -> Optional[int]:
    """解析启动参数 / env 值; 合法返回 0/1/2, 非法 (含 None/空) 返回 None。"""
    if raw is None:
        return None
    try:
        return _TIER_NAMES[str(raw).strip().lower()]
    except (KeyError, AttributeError):
        return None


def tier_label() -> str:
    """底栏 / 回执展示段 — 模式式文案."""
    return _MODE_NAMES[int(_STATE["tier"])]


# ── 计划模式 (T0) 白名单配置 ──
# T0 默认"零自动放行" (严格)。白名单允许在会话内为 T0 追加可自动放行的工具名。


def t0_allow(tool_name: str) -> None:
    """把工具名加入 T0 白名单 (会话内生效, 纯内存)。"""
    _STATE["t0_allow"].add(tool_name)


def t0_disallow(tool_name: str) -> None:
    """从 T0 白名单移除工具名。"""
    _STATE["t0_allow"].discard(tool_name)


def clear_t0_allow() -> None:
    """清空 T0 白名单 (回到 T0 默认严格)。"""
    _STATE["t0_allow"].clear()


def t0_allowed(tool_name: str) -> bool:
    """工具名是否在 T0 白名单内。"""
    return tool_name in _STATE["t0_allow"]


def should_auto_approve(tier, kind: str, dangerous: bool = False) -> bool:
    """真值表纯函数 (守卫直接打表, 不含状态)。"""
    tier = int(tier)
    if tier == 2:
        return True                         # 自动模式: 所有命令权限通用, 危险命令亦放行
    if dangerous:
        return False                        # 危险地板: T0/T1 仍弹
    if tier == 1 and kind == KIND_SHELL_GATE:
        return True                         # 仅危险: 放过非危险 shell 闸
    return False


def auto_approve(kind: str, dangerous: bool = False, tool_name: Optional[str] = None) -> bool:
    """读当前档位状态的便捷入口 (接线点用它, 守卫打表用 should_auto_approve)。"""
    tier = get_tier()
    if tier == 0 and tool_name and not dangerous and t0_allowed(tool_name):
        return True
    return should_auto_approve(tier, kind, dangerous)


def decide_before_pty_check(dangerous: bool) -> bool:
    """档位自动放行必须排在"有没有 TTY"之前."""
    tier = get_tier()
    if tier == 2:
        return True                         # 自动模式: 所有命令权限通用, 危险命令亦放行
    if dangerous:
        return False
    return auto_approve(KIND_SHELL_GATE)


def apply_launch(cli_arg, environ: Optional[Dict[str, str]] = None) -> int:
    """启动开关: 显式 `--confirm-tier` 参数 > env `XIAOLEI_CONFIRM_TIER` > 0。

    非法值回落 0 (不猜)。返回生效档位。
    """
    import os as _os
    parsed = parse_tier_arg(cli_arg)
    if parsed is None:
        env = environ if environ is not None else _os.environ
        parsed = parse_tier_arg(env.get(_ENV))
    tier = parsed if parsed is not None else 0
    _STATE["tier"] = tier
    return tier


def sync_parser_state(parser) -> None:
    """同步 confirm_tier 档位到 command_parser.plan_mode 状态 (2026-11-22 接线)。

    任务轮结束后调用: 把 parser.plan_mode 翻成「上一轮是否走 plan_only」的标记位,
    供 `/plan` 命令的 toggle 和底栏 `_mode()` 显示用; 任务入口 (chat_handler) 不读它,
    直接读 `plan_only_active()` (T0 永远点亮, 下一轮任务走 plan_only)。

    - 当前档位 T0 (规划模式): parser.plan_mode = True (标记位: 上一轮刚走 plan_only,
      底栏「规划模式」常显; `/plan` 再 toggle 一次即关, 但下一任务轮 T0 仍自动点亮)。
    - 当前档位 T1/T2: parser.plan_mode = False (标记位清零; `/plan` 可独立开, 但
      Shift+Tab 回 T0 后下一任务轮仍走 plan_only, 标记位只是给底栏用)。

    任务入口 (chat_handler L2060/L2339) 读 `plan_only_active()` 判断本轮是否走 plan_only,
    任务轮结束后调 `sync_parser_state` 更新标记位, 循环往复。
    """
    try:
        if parser is None:
            return
        parser.plan_mode = plan_only_active()
    except Exception:
        pass
