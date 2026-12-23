"""prompt_toolkit 常驻输入应用 — 对齐 OpenCode TUI 的"随时弹"弹窗模型

设计 (对标 OpenCode `internal/tui/tui.go`):
  - 输入态、命令面板态、模型选择器态 都是**同一个常驻事件循环里的 layout 切换**,
    不是"先退出 input 再弹 curses"的中断式 (旧 `cli/command_menu.py` 模型)。
  - 弹窗显隐 = bool 开关 (等价 OpenCode `showXxxDialog`) + 浮层 widget 显隐。
  - 按键绑定声明式 (KeyBindings), 等价 OpenCode `bubbles/key` 的 `key.Matches`。

浮层面板 (Step 2):
  - 面板打开时 status/panel 区渲染:
    * 标题行 + 匹配列表 (命令名 + 描述灰色右列, 对齐 OpenCode 截图 2)
    * 选中行高亮 (反色), 与 OpenCode `list` 组件的 cursor 行视觉一致
    * 面板关时该窗口 height=1 空白行 (不占内容, 等价 OpenCode `PlaceOverlay` 隐藏)

模型面板 (Step 3):
  - provider 分组 (Recent / 各 provider, provider 名从 pp.route 推断)
  - 当前模型 ⭐ 高亮, 打字搜索过滤 (过滤态平铺)
  - 按 `a` → Connect provider (回填 /model add, 走 repl 统一处理)

按键模型:
  - 输入框打 `/` → 命令面板自动弹出 (模糊过滤, 对齐 OpenCode `/` 补全下拉)
  - ctrl+k → 随时呼出命令面板 (对齐 OpenCode `ctrl+k commands`)
  - ctrl+o → 模型选择器面板 (对齐 OpenCode `ctrl+o model selection`)
  - ESC → 收起面板
  - 面板内 ↑↓/j/k 移动, ENTER 选中回填, 继续打参数 (对齐 `command_menu._backfill`)

非 TTY / 无 prompt_toolkit 时自动降级回 `cli.prompt.get_styled_input` (Rich input()),
保证 CI / 管道 / 老终端行为不变 (对齐 AGENTS.md conftest 封闭宇宙)。
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import unicodedata
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Dict, Iterable, List, Optional

if TYPE_CHECKING:
    from cli.enhanced_cli import EnhancedCLI


# ── CJK 显示宽度/换行工具 (选择面板方块布局, 2026-11-12) ───────────────────
# 口径同 cli/fleet_view.py 的 east_asian_width F/W=2: 中文全角字算 2 列。
# FormattedTextControl 拿不到布局宽度 (chrome 红线), 但面板整宽=终端宽度,
# 按终端列数预折行是安全的; 每帧渲染现算, 天然免疫窗口 resize。

_PICK_Q_CAP = 4   # 方块布局问题区的行数上限
_MODEL_PAGE = 8   # 模型面板可见模型行数 (光标出窗时自动翻页, 对齐 _panel_move 旧口径)

# 「其他」行 label (2026-11-15): allow_custom 的 pick 面板在 _pick_items 末尾
# 追加这一行; 条状渲染带勾选框 ([ ]), 方块渲染编号 N+1 — 行文案与 popups.py
# 回落路径的 items 侧加行同串 (两处独立来源, 改文案需同步)
_PICK_CUSTOM_ROW = "✎ 自定义输入"


def _is_fullwidth(ch: str) -> bool:
    return unicodedata.east_asian_width(ch) in ("F", "W")


def _disp_width(s: str) -> int:
    """字符串显示宽度 (中文全角=2 列, 与 fleet_view 同口径)。"""
    w = 0
    for ch in str(s):
        if ch in ("\n", "\r", "\t"):
            continue
        w += 2 if _is_fullwidth(ch) else 1
    return w


def _wrap_disp(s: str, width: int) -> List[str]:
    """按显示宽度折行 (全角字任意位可断; width 下限 4 防退化)。

    已有 \\n 保留为硬断行; 单行超宽不在此处理 (调用方按行 ellipsize)。
    """
    s = str(s or "")
    width = max(4, int(width))
    out: List[str] = []
    line = ""
    lw = 0
    for ch in s:
        if ch == "\n":
            out.append(line)
            line, lw = "", 0
            continue
        cw = 2 if _is_fullwidth(ch) else 1
        if lw + cw > width:
            out.append(line)
            line, lw = ch, cw
        else:
            line += ch
            lw += cw
    out.append(line)
    return out


def _ellipsize_disp(s: str, width: int) -> str:
    """按显示宽度截断 + '…' (放得下原样返回)。"""
    s = str(s or "")
    if _disp_width(s) <= width:
        return s
    out = ""
    w = 0
    for ch in s:
        cw = 2 if _is_fullwidth(ch) else 1
        if w + cw > width - 1:
            break
        out += ch
        w += cw
    return out + "…"


def _term_width() -> int:
    """终端列数 (面板整宽=终端宽; 无 TTY 回落 80, 测试确定性)。"""
    try:
        return max(40, shutil.get_terminal_size().columns)
    except Exception:
        return 80


def _term_height() -> int:
    """终端行数 (面板高度上限按它扣掉日志/输入/状态行; 无 TTY 回落 24)。"""
    try:
        return max(12, shutil.get_terminal_size().lines)
    except Exception:
        return 24


def _pick_option_rows(item: Any, width: int, prefix: str) -> List[str]:
    """一条选项折成多行 (显示宽度口径, CJK 全角 2 列); 续行按 prefix 宽缩进。

    2026-11-22 用户现场: 选项此前是单行, 终端不够宽就被横向裁掉, 必须拉宽
    窗口才看全。这里用已有的 _wrap_disp 折行, 宽度 = 终端宽 - 前缀宽。
    """
    cont = " " * _disp_width(prefix)
    segs = _wrap_disp(str(item), max(8, width - _disp_width(prefix)))
    return [(prefix if i == 0 else cont) + seg for i, seg in enumerate(segs)]


def _has_prompt_toolkit() -> bool:
    try:
        import prompt_toolkit  # noqa: F401
        return True
    except Exception:
        return False


def pt_input_enabled(cli) -> bool:
    """TTY + 环境变量未禁用 + prompt_toolkit 可导入 → 启用常驻 pt 输入。"""
    if not _has_prompt_toolkit():
        return False
    if os.environ.get("XIAOLEI_PT_INPUT") == "0":
        return False
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return False
    return True


def tui_enabled(cli) -> bool:
    """全屏 TUI (OpenCode 式固定输入框) 是否启用。

    门控: prompt_toolkit 可用 + TTY + `XIAOLEI_TUI=0` 未关。
    与 `XIAOLEI_PT_INPUT=0` 的关系: 关掉 pt 输入 = 回到 Rich input() 老路径,
    自然也没有全屏 TUI。
    """
    if not pt_input_enabled(cli):
        return False
    if os.environ.get("XIAOLEI_TUI", "").strip() == "0":
        return False
    return True


def _yn_validator(default: Optional[bool] = None):
    """y/n 输入校验器 (pt_confirm 专用) — 非法输入拒收并提示, 空输入按 default。"""
    from prompt_toolkit.validation import ValidationError, Validator

    class _YNValidator(Validator):
        def validate(self, document) -> None:
            t = document.text.strip().lower()
            if not t:
                if default is None:
                    raise ValidationError(message="请输入 y 或 n")
                return
            if t not in ("y", "yes", "n", "no", "是", "否"):
                raise ValidationError(message="请输入 y 或 n")

    return _YNValidator()


async def pt_confirm(message: str, *, default: Optional[bool] = None) -> Optional[bool]:
    """y/n 确认 — prompt_toolkit 原生输入; 非 TTY / 无 pt 降级 Rich Prompt.ask。

    返回 True (是) / False (否) / None (取消: EOF 或 Ctrl-C)。
    修复 2026-10-07: /model 切换确认用 rich Prompt.ask 在 pt 常驻会话之后
    弹出时输入被吞/校验循环卡死 ("Please select one of the available options")。
    2026-10-29: 全屏 TUI 下改走**同一个 app** 的内联确认 (再开第二个 PromptSession
    会跟常驻 app 抢终端)。
    """
    try:
        from cli import tui_bridge
        sess = tui_bridge.active_session()
        if sess is not None:
            # 确认档位 T2 (2026-11-10): 全自动 → UI 确认直接按 default (无 default 则
            # 视为确认通过), 跳过输入行上的 y/n 拍板; 危险地板不走这条 (上游 gate 拦)。
            from cli import confirm_tier
            if confirm_tier.auto_approve(confirm_tier.KIND_UI_CONFIRM):
                return default if default is not None else True
            return await sess.ask(message, default)
    except Exception:
        pass

    if sys.stdin.isatty() and sys.stdout.isatty() and _has_prompt_toolkit():
        from prompt_toolkit import PromptSession

        prompt_text = f"{message} [y/n]: "
        try:
            text = await PromptSession().prompt_async(
                prompt_text,
                validator=_yn_validator(default),
                validate_while_typing=False,
            )
        except (EOFError, KeyboardInterrupt):
            return None
        t = text.strip().lower()
        if not t:
            return default
        return t in ("y", "yes", "是")

    from rich.prompt import Prompt as RichPrompt

    try:
        ans = RichPrompt.ask(
            message,
            choices=["y", "n"],
            default="y" if default else ("n" if default is False else None),
        )
    except (EOFError, KeyboardInterrupt):
        return None
    return (ans or "").strip().lower() in ("y", "yes", "是")


# ── 面板数据面 (纯函数, 与 UI 解耦, 守卫测试直接调) ─────────────────────────

# 提供商名 → 显示名覆盖表（.capitalize() 不足以产出正确大小写的情况）
# deepseek→DeepSeek（S 要大写）、openrouter→OpenRouter（R 要大写）。
_PROV_DISPLAY: Dict[str, str] = {
    "deepseek": "DeepSeek",
    "openrouter": "OpenRouter",
}


def build_model_groups() -> List[dict]:
    """模型选择器分组数据 (Step 3) — 对齐 OpenCode models.go 的分组结构。

    返回:
      [
        {"title": "Recent",   "items": ["model-a", ...], "provider": "..."},
        {"title": "Agnes",    "items": [...], "provider": "Agnes"},
        ...
      ]
    当前模型排 Recent 首位; provider 名从 pp.route 推断 (不盲信 config)。
    """
    from cli.model_picker import _load_models, APP_CONFIG_PATH
    models, current, _ = _load_models()
    if not models:
        return []

    # 从 config llm.providers 构建 model → provider 显示名映射，
    # 作为 _prov 的终极回退：即使提供商档案未注册（如 pytest 里 XIAOLEI_STATE_DIR
    # 指向 temp 目录，插件发现找不到 ~/.xiaolei/plugins），也能按 config 声明
    # 把 deepseek-chat / deepseek-v4-flash / deepseek-coder 归到“DeepSeek”组。
    _config_prov_map: Dict[str, str] = {}
    try:
        if APP_CONFIG_PATH.exists():
            with open(APP_CONFIG_PATH, "r", encoding="utf-8") as _f:
                _cfg = json.load(_f)
            for _prov_name, _prov_info in (_cfg.get("llm", {}).get("providers", {}) or {}).items():
                _disp = (_prov_info.get("display") or _prov_name)
                for _m in _prov_info.get("models", []):
                    if _m and _m not in _config_prov_map:
                        _config_prov_map[_m] = _disp
    except Exception:
        pass

    # 按 provider 分组 (模型名 → provider 名)
    def _prov(m: str) -> str:
        """模型名 → 提供商显示名（用于模型选择器分组）。

        分组依据=「哪个提供商声明了这个模型」：default_model / fallback_models /
        别名精确命中，或 model_keyword 子串匹配；退一步走 config
        llm.providers 的声明映射；实在认不出来归「其他」。

        不要用 pp.route() 做分组：route() 是请求路由，它的 fallback_default
        兜底会把任意未命中模型都送到首个可用默认提供商（如 Qwen），会
        把 deepseek-coder / glm-4 / auto / fusion 等非 Qwen 模型全误归入
        Qwen 组；原有的「斜杠模型归第一个 model_passthrough 档案」分支
        同样会把任意 slug 模型误归，也已去掉。
        """
        m_low = m.lower()
        try:
            from core.engine import provider_profiles as pp
            # 1. 精确声明：default_model / fallback_models / 别名（先按注册序，
            #    谁先声明该模型，它就归哪个提供商组；与是否可用无关）
            for p in pp.list_profiles():
                if (
                    m == (p.default_model or "")
                    or m in p.fallback_models
                    or m in {str(a).lower() for a in (p.aliases or ())}
                ):
                    return p.display()
            # 2. 关键字子串匹配（非 slug 模型，避免 slug 被短关键字抢占）
            if "/" not in m:
                for p in pp.list_profiles():
                    pk = (p.model_keyword or "").lower()
                    if pk and pk in m_low:
                        return p.display()
        except Exception:
            pass
        # 3. 终极回退：config llm.providers 声明的模型 → 提供商。
        # 优先用注册档案的 display_name（如 "DeepSeek"），不存在则查显示名覆盖表，
        # 再退回首字母大写（大多数提供商如 agnes→Agnes、local→Local 均正确）。
        if m in _config_prov_map:
            prov_name = _config_prov_map[m]
            try:
                from core.engine import provider_profiles as pp
                for p in pp.list_profiles():
                    if p.name == prov_name:
                        return p.display()
            except Exception:
                pass
            return _PROV_DISPLAY.get(prov_name, prov_name.capitalize())
        return ""

    groups: List[dict] = []
    # Recent: 当前模型排第一
    if current:
        groups.append({"title": "Recent", "items": [current], "provider": _prov(current)})
    # 各 provider 分组
    seen: Dict[str, dict] = {}
    for m in models:
        if m == current:
            continue
        prov = _prov(m) or "其他"
        key = prov.lower()
        if key not in seen:
            seen[key] = {"title": prov, "items": [], "provider": prov}
            groups.append(seen[key])
        seen[key]["items"].append(m)
    return groups


class PTInputSession:
    """常驻 prompt_toolkit 输入会话 — 输入框 + 浮层面板 共用一个 Application。

    用法 (对齐 cli/repl.py 的 get_styled_input 调用点):
        session = PTInputSession(cli)
        text = await session.get_input_async()   # async 上下文 (repl 是 async)
        text = session.get_input()               # 同步上下文
        # text 为 "" 表示用户取消/退出; 否则是完整命令行

    2026-10-29 全屏模式 (persistent=True, 对标 OpenCode):
        不再是"要一行就 exit", 而是常驻整屏 app ——
        `HSplit([日志窗口, 面板, 状态行, 输入行])`, 输入框钉在屏幕最底。
        输出经 `cli.tui_bridge` 收进日志缓冲区 (上方可滚动区), 回车只清空 buffer
        并把这一行塞进队列 (`next_line()`), 命令在 REPL 里跑、TUI 不退出。
    """

    @staticmethod
    def _esc(s: str) -> str:
        """HTML 转义动态文本，防止 < > & 破坏 HTML() 解析。"""
        return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    def __init__(self, cli: "EnhancedCLI", persistent: bool = False):
        from prompt_toolkit import Application
        from prompt_toolkit.buffer import Buffer
        from prompt_toolkit.formatted_text import HTML, to_formatted_text
        from prompt_toolkit.key_binding import KeyBindings
        from prompt_toolkit.layout import Dimension, HSplit, VSplit, Layout, Window
        from prompt_toolkit.layout.controls import FormattedTextControl, BufferControl
        from prompt_toolkit.styles import Style
        from prompt_toolkit.filters import Condition

        self.cli = cli
        self._to_ft = to_formatted_text
        # 全屏常驻模式 (OpenCode 式): 日志窗口 + 固定输入区, 回车不退出 app
        self._persistent = bool(persistent)
        self._line_queue: Optional["asyncio.Queue"] = None
        self._dispatch_task = None
        self._ask_future = None
        self._ask_question = ""
        # 一次性动作反馈 (2026-11-08): 只闪在"输入框上方分隔线"上, 过期自动消失。
        # 渲染路径只读这两个内存字段 (红线: 不查库/不起线程/不放定时器进渲染面)。
        self._toast_text = ""
        self._toast_deadline = 0.0
        self._toast_handle = None
        self._pick_future = None
        self._pick_title = ""
        self._pick_items: List[str] = []
        self._pick_cursor = 0
        self._show_pick_panel = False
        # btw 右侧小窗 (2026-11-17): 敲 /btw 出 / 再敲消失; 不敲不显示,
        # 会话初始跟原来一模一样 (布局默认退化为纯 HSplit)。
        self._show_btw_sidebar = False
        self._btw_lines: List[str] = []      # 侧栏渲染行 (纯内存, 只读快照)
        self._btw_input = ""                # 侧栏内打字暂存 (待 ENTER 提交)
        self._btw_q: str = ""               # 最近一次 btw 问题
        self._btw_a: str = ""               # 最近一次 btw 答案
        self._btw_exec: str = ""            # 执行型 btw: 在跑子代理的任务描述 (侧栏「⏳ 执行中」占位)
        # 持久化会话侧栏 / 左栏 (2026-11-19 Phase 1 骨架, 用户拍板「进行持久化骨架」):
        # 默认关 → 布局与老版逐字节等价 (纯 HSplit, 不占列不显形);
        # /switch panel → 开 (常驻: 切会话/滚日志都不消失), /switch panel close 收起.
        self._show_session_sidebar = False
        self._session_rows: List[Dict] = []  # [{"sid","line","active"}] 纯内存快照, handler 层灌
        self._session_active_sid = ""
        self._session_click_sids: List[str] = []   # 渲染期快照 (行→sid, 与 sids_for_range 同口径)
        self._session_mouse_wired = False
        # 多选形态 (curses_checklist 替身, 2026-11-07): SPACE 勾选 / ENTER 保存 /
        # ESC 回原选择; 勾选态与取消值分开存 — 取消必须回原选择, 不能清空
        self._pick_multi = False
        self._pick_chosen: set = set()
        self._pick_cancel: set = set()
        # P0-2 searchable (2026-11-11 危险地板修复补齐): pick_blocking/_open_pick
        # 接受 searchable 参; 老面板逐字等价 (红线③)。__init__ 兜底初始化,
        # _pick_visible_indices 读它们不再 AttributeError。
        self._pick_searchable = False
        self._pick_search = ""
        # 方块布局 (2026-11-12, 用户拍板「独立方块+编号直选」): 调用方传了
        # descriptions (如 popups.select_option 的 TUI 分支) → 三段式方块渲染
        # (问题区限高/分隔线/带描述的编号选项/可操作提示行); 老调用方
        # (descriptions=None) 逐字节走老条状渲染 (红线③, 不破坏既有断言)。
        self._pick_block = False
        self._pick_descs: List[str] = []
        # 「其他」行输入态 (2026-11-15): allow_custom 面板在 items 尾追加
        # 「✎ 自定义输入」行, 用户直接打字 (可打印字符本就没有键位绑定, 照旧
        # 落进输入行); buffer 非空时 SPACE/数字键被文本吸收, ENTER 提交文本,
        # ESC 两段式 (先清字回列表, 再 ESC 取消)。非 custom 面板恒 False,
        # 所有新 filter 带 _pick_custom 门控 → 老面板逐字等价 (红线③)。
        self._pick_custom = False
        self._pick_custom_idx = -1
        self._pick_custom_hint_shown = False
        # 「进输入态」一次性提示 (2026-11-15 用户现场"空格后按 ENTER 没反应"):
        # 画面只静默换 ✎ 前缀, 用户以为按键失灵 — 首进闪一次告诉该打字了
        self._pick_typing_hint_shown = False
        self._loop = None
        self._closed = False

        # CC 式自定义面板通道 (/plugin, 2026-11-08): provider 状态机 + 光标 +
        # 阻塞 future + 缓存渲染行 — 按键/渲染逻辑全在 provider 里
        # (cli/plugin_panel_view.py), 搜索词 = 输入行文本
        # (on_text_changed 钩子同步, 不拦 Keys.Any)
        self._show_custom_panel = False
        self._custom_panel = None
        self._custom_future = None
        self._custom_cursor = 0
        self._custom_lines: list = []

        # ── 命令数据面: CATEGORY_GROUPS 单一权威 + 插件 cli 命令 ──
        from cli.repl import _plugin_completer_commands, _plugin_completer_help
        parser = cli.command_parser
        self._commands: List[str] = list(parser.COMMAND_MAP.keys()) + _plugin_completer_commands()
        self._help_map: Dict[str, str] = {**dict(parser.COMMAND_HELP), **_plugin_completer_help()}

        # ── 状态 (bool 开关 = OpenCode showXxxDialog) ──
        self._show_command_panel = False
        self._show_model_panel = False
        # 本交互轮次已完成过面板选中回填 — 提交/清空前 / 开头的内容不再触发重弹
        self._panel_filled = False
        # 命令面板
        self._cmd_cursor = 0
        # 模型面板
        self._model_groups: List[dict] = []
        self._model_flat: List[str] = []       # 展平后供光标索引
        self._model_group_start: List[int] = []  # 各分组在 flat 里的起始索引
        self._model_cursor = 0
        self._model_scroll = 0
        self._model_search = ""
        # ── fleet 智能体视图面板 (2026-10-17 落地; 2026-10-28 改 ctrl+f 开, ← 还给光标) ──
        # 复用执行期 fleet_live 的 bus 数据面 (AgentEventBus 单例), 渲染走 fleet_view 纯函数,
        # 让"看子代理/编排 DAG"不再只在执行期覆盖层可达 — 用户在 REPL 输入框空闲时
        # 也能 ctrl+f 看主代理最近工具步骤 / 子代理卡 / 编排 DAG。
        self._fleet_bus = None
        try:
            from core.multi_agent_v2.agents.subagent.events import get_event_bus
            self._fleet_bus = get_event_bus()
        except Exception:
            self._fleet_bus = None
        self._show_fleet_view = False
        # 2026-11-15 (P2): 思考面板开关 — ctrl+y 打开/关闭（ctrl+t 自 2026-12-04
        # 让给任务清单面板），显示思考模式状态与最近思考轨迹（纯显示层，不查库不 subprocess）。
        self._show_thinking_view = False
        # 2026-12-04: 任务清单面板 — Ctrl/Cmd+T 开来、再按一下关掉（对标 CodeBuddy）。
        # 纯显示层: 读 cli.tui_chrome.load_todos 的内存快照，不查库不 subprocess。
        self._show_todo_view = False
        # 2026-10-18 P2 状态机统一: 视图态收编进 cli/fleet_state.FleetState (与覆盖层
        # fleet_live._dispatch_key 同一公共件, 告别手工镜像复制); _fleet_area/_fleet_cursor/
        # _fleet_expanded 保留为 property 桥 (既有引用/测试零改动)。
        from cli import fleet_state as _ft_state
        self._fleet_state = _ft_state.FleetState("main")
        self._fleet_lines: list = []
        # 数据面指纹: 面板开着时后台每 0.3s 比一次, 变了才重渲染
        # (2026-10-29 用户问"怎么切换看子代理" → 发现面板只有按键才刷新, 盯着看是一帧静止图)
        self._fleet_fp = None

        # ── 执行期「看子代理」窗口 (2026-10-30, 与 /agent enter 切会话解耦) ──
        # 只是**显示层**聚焦: 把日志区的数据源换成 FocusSource, 主时间线照常往
        # _log_buffer 写 → esc 回来一行不丢。`cli.view_focus` 供底栏读 (内存属性)。
        self._view_focus_sid = ""
        self._view_focus_buf = None      # LogBuffer, 首次进入时建 (TTY 之外不建)
        self._view_focus_fp = None
        self.cli.view_focus = None

        # ── widgets ──
        # 全屏模式: ↑↓ 上翻历史 (与 readline 共用同一个 history 文件, 行格式相同)
        buf_history = None
        if self._persistent:
            try:
                from prompt_toolkit.history import FileHistory
                from cli.autocomplete import HISTORY_FILE
                buf_history = FileHistory(HISTORY_FILE)
            except Exception:
                buf_history = None
        input_buffer = Buffer(history=buf_history)
        self._input_buffer = input_buffer

        # 日志窗口 (仅全屏模式): 上方可滚动区, 吃掉面板/状态/输入行之外的全部高度
        log_window = None
        self._log_buffer = None
        self._log_control = None
        if self._persistent:
            from cli.tui_bridge import LogBuffer, LogControl
            from prompt_toolkit.layout import Dimension
            self._log_buffer = LogBuffer(max_lines=3000)
            self._log_control = LogControl(self._log_buffer)
            self._log_buffer.on_change = self._on_log_changed
            # weight=1: 吃掉面板/状态/输入行之外的全部高度 (不写死 height 会被
            # 当成"按内容高度 1 行" — 实测日志区只剩 1 行, 输入框跑到屏幕顶部)
            log_window = Window(self._log_control, height=Dimension(weight=1))
        self._log_window = log_window

        # 底栏 chrome 数据面 (2026-10-29 美化: 分隔线 + 两行状态栏)
        from cli.tui_chrome import ChromeInfo
        self._chrome = None                 # 全屏模式启动时才建采集线程
        self._chrome_info = ChromeInfo()
        self._watchdog = None               # 事件循环停摆看门狗 (2026-12-17 现场基建)

        # 面板窗口: FormattedTextControl — callable 无参, 返回 FormattedText
        # (list 里每项须是 plain str 或 (attr,text) 序列; HTML 对象要拍平)
        panel_window = Window(
            FormattedTextControl(lambda: self._panel_formatted_text()),
            height=1,
        )
        self._panel_window = panel_window

        if self._persistent:
            from cli.tui_bridge import LinesControl

            status_window = Window(
                LinesControl(lambda w: self._status_lines(w)),
                height=2,
            )
        else:
            status_window = Window(
                FormattedTextControl(lambda: self._status_formatted_text()),
                height=1,
            )
        self._status_window = status_window

        # 输入行: 全屏模式用 Claude Code 同款 "> " 前缀 (get_line_prefix 保证
        # 光标位置正确); 内联模式维持原样, 不扰动老路径。
        if self._persistent:
            def _input_prefix(_line_number: int, _wrap_count: int):
                if self._ask_question:
                    # 续行 (wrap_count>0) 缩进对齐 "? " 宽度 (2 字符), 保持折行
                    # 数学一致 (prefix 宽度必须恒定, 否则每行折行点漂移)。
                    return [("class:ask", "? ")] if _wrap_count == 0 else [("class:ask", "  ")]
                if self._show_pick_panel and self._pick_custom:
                    # 「其他」输入行 (2026-11-15): 输入行兼任自定义文本框
                    return [("class:pick_custom", "✎ ")] if _wrap_count == 0 else [("class:pick_custom", "  ")]
                return [("class:prompt", "> ")] if _wrap_count == 0 else [("class:prompt", "  ")]

            # 2026-11-30: 动态折行对标 Claude Code — 长输入折成多行, 首行 "> ", 续行缩进 2 格.
            # dont_extend_height=True: HSplit 填充循环不再把窗口撑到 max=8,
            # 空/短输入只占 1 行, 折行后按实际行数增长 (max=8 封顶).
            input_buffer_window = Window(
                BufferControl(input_buffer),
                height=Dimension(min=1, max=8),
                wrap_lines=True,
                dont_extend_height=True,
                get_line_prefix=_input_prefix,
            )
            # 输入框上方的分隔线 (右端嵌会话标题 / 确认问题)
            rule_window = Window(
                LinesControl(lambda w: [self._rule_line(w)]),
                height=1,
            )
        else:
            input_buffer_window = Window(BufferControl(input_buffer), height=1)
            rule_window = None
        self._input_window = input_buffer_window
        self._rule_window = rule_window

        # 布局: 日志区(吃剩余高度) → 面板 → 分隔线 → 输入行(钉底) → 状态栏
        # btw 右侧小窗 (2026-11-17): 侧栏开着 → VSplit([左侧主列, btw侧栏]);
        # 关着 (默认/会话初始) → 纯 HSplit, 与原来一模一样 (不占列不显形)。
        if self._persistent:
            left_children = [log_window, panel_window, rule_window,
                             input_buffer_window, status_window]
        else:
            left_children = [panel_window, status_window, input_buffer_window]
        self._left_children = left_children
        self._left_split = HSplit(left_children)
        # btw 侧栏窗口: 只读快照渲染 (LinesControl 按宽度渲染),
        # 宽度约占终端 20% (最小 24 列, 最大 60 列), 对标 OpenCode/Claude Code /btw 侧栏。
        if self._persistent:
            from cli.tui_bridge import LinesControl
            _term_w = shutil.get_terminal_size((80, 24)).columns
            _btw_w = max(24, min(60, _term_w // 5))
            btw_window = Window(
                # 2 参 render (width, height): 整高带框面板要按分配高度画满边框
                # (LinesControl 构造期探测形参个数, 1 参旧调用自动降级)。
                LinesControl(lambda w, h: self.btw_sidebar_lines(w, h)),
                width=_btw_w,
                height=Dimension(weight=1),
            )
            self._btw_window = btw_window
            # 会话历史侧栏已移除 (用户拍板：不保留会话历史列表，只保留智能体视图)。
            # session_window 不再创建，_session_window 恒为 None，布局中不渲染会话列表。
            self._session_window = None
        else:
            self._btw_window = None
            self._session_window = None
        self._rebuild_layout()
        # 焦点落在输入框 (否则落在面板区, 打字全进面板搜索框)
        try:
            self._layout.focus(input_buffer)
        except Exception:
            pass


        # ── 按键绑定 ──
        bindings = KeyBindings()

        @bindings.add("c-k", filter=Condition(lambda: not self._any_panel()))
        def _open_command_panel(_event) -> None:
            self._show_command_panel = True
            self._show_model_panel = False
            self._cmd_cursor = 0
            self._sync_panel_height()

        @bindings.add("c-o", filter=Condition(lambda: not self._any_panel()))
        def _open_model_panel(_event) -> None:
            self._show_model_panel = True
            self._show_command_panel = False
            self._reload_model_items()
            self._sync_panel_height()

        @bindings.add("escape")
        def _escape(_event) -> None:
            # CC 式自定义面板: ESC 归 provider 状态机 (保存值保留/原样关闭)。
            # 专属 escape 绑定注册在后 (LIFO 胜出), 这里是兜底防线
            if self._show_custom_panel:
                self._custom_key("esc")
                return
            self._show_command_panel = False
            self._show_model_panel = False
            self._show_fleet_view = False
            self._show_thinking_view = False
            self._show_todo_view = False
            # 全屏模式: ESC 也用于取消"确认 / 选择"模态 (resolve None / cancel 值)
            if self._ask_future is not None and not self._ask_future.done():
                fut, self._ask_future = self._ask_future, None
                self._ask_question = ""
                fut.set_result(None)
            if self._pick_future is not None and not self._pick_future.done():
                if (self._show_pick_panel and self._pick_custom
                        and self._input_buffer.text.strip()):
                    # 第一下 ESC = 丢弃已打的「其他」文本, 回选项列表 (面板保持打开,
                    # 2026-11-15); 第二下 ESC 落到下面照旧取消。必须在 _show_custom_panel
                    # 分支之后 (该面板 ESC 归 provider 语义不动)。
                    self._set_buffer_text("")
                    self._invalidate()
                    return
                self._close_pick(cancel=True)
            # 两段式 (2026-10-30): 先退「看子代理」窗口 (纯显示层), 再退子会话。
            if self._exit_view_focus():
                self._sync_panel_height()
                return
            # 子代理视角 (2026-10-30): 面板/模态全关 → ESC = /agent exit 回主会话
            self._escape_subagent_exit()
            self._sync_panel_height()

        # fleet 面板 (2026-10-17): ctrl+f / tab 开 agent 活动流; 开态内 ←→/tab 切区,
        # ↑↓/jk 选卡, ENTER 展开, ESC 收起。空闲输入态 (无其它面板) 才能 ctrl+f 开。
        #
        # 2026-10-28: ← 键原本是"开面板"开关 — 在输入行里按 ← 想移光标反而直接弹
        # 全屏面板, 只能再按 ESC 收起 (真机: 终端状态就是这么乱掉的)。
        # ← 现在完全还给光标移动, 面板换到 ctrl+f (和面板里其它快捷键同族)。
        def _fleet_gate():
            return not self._show_command_panel and not self._show_model_panel

        @bindings.add("c-f", filter=Condition(_fleet_gate))
        def _fleet_open(_event) -> None:
            # ctrl+f 一个键进出 (对齐 OpenCode 面板切换习惯): 已开 → 收起
            if self._show_fleet_view:
                self._show_fleet_view = False
            else:
                # 2026-10-30: 聚焦窗口开着时 ctrl+f = 先回主时间线再开面板
                # (否则日志区是新窗口、面板是旧列表, 两套上下文打架)
                if self._view_focus_sid:
                    self._exit_view_focus()
                # 空参 = 自动选区: 有子代理卡直落子代理区 (用户最想看的)
                self._open_fleet_view()
            self._sync_panel_height()
            _event.app.invalidate()

        # 2026-12-04: Ctrl/Cmd+T 开关「任务清单」面板 — 把 agent write_todos 计划
        # 的未完成项显示出来（对标 CodeBuddy 的 ☑/□ 任务清单），再按一下收起。
        # 注: 终端吞掉 Cmd 键，macOS 上实际按 ctrl+t 生效。
        @bindings.add("c-t", filter=Condition(_fleet_gate))
        def _todo_toggle(_event) -> None:
            self._show_todo_view = not self._show_todo_view
            if self._show_todo_view:
                # 与其它显示层面板互斥，避免两套上下文打架
                self._show_fleet_view = False
                self._show_command_panel = False
                self._show_model_panel = False
                self._show_pick_panel = False
                self._show_custom_panel = False
                self._show_thinking_view = False
            self._sync_panel_height()
            _event.app.invalidate()

        # 2026-11-15 (P2): 思考面板开关 — 2026-12-04 从 c-t 迁到 c-y
        # (c-t 让给任务清单; prompt_toolkit 无法表达 ctrl+shift+t)，显示思考模式
        # 状态与最近轨迹。
        @bindings.add("c-y", filter=Condition(_fleet_gate))
        def _thinking_toggle(_event) -> None:
            self._show_thinking_view = not self._show_thinking_view
            # 思考面板和其它面板互斥
            if self._show_thinking_view:
                self._show_fleet_view = False
                self._show_command_panel = False
                self._show_model_panel = False
                self._show_pick_panel = False
                self._show_custom_panel = False
                self._show_todo_view = False
            self._sync_panel_height()
            _event.app.invalidate()

        @bindings.add("left", filter=Condition(lambda: self._show_fleet_view))
        def _fleet_left(_event) -> None:
            self._fleet_step_area(-1)        # 开态 ← = 回退区 (main←→sub←→orch)

        @bindings.add("right", filter=Condition(lambda: self._show_fleet_view))
        def _fleet_right(_event) -> None:
            self._fleet_step_area(+1)        # 开态 → = 切区 (main→sub→orch)

        @bindings.add("tab", filter=Condition(lambda: self._show_fleet_view))
        def _fleet_tab(_event) -> None:
            self._fleet_step_area(+1)        # 开态 tab = 循环切区

        @bindings.add("down", filter=Condition(lambda: self._show_fleet_view))
        def _fleet_down(_event) -> None:
            self._fleet_move(+1)

        @bindings.add("up", filter=Condition(lambda: self._show_fleet_view))
        def _fleet_up(_event) -> None:
            self._fleet_move(-1)

        @bindings.add("enter", filter=Condition(lambda: self._show_fleet_view))
        def _fleet_enter_key(_event) -> None:
            self._fleet_enter()

        # 2026-10-30: 空格 = 展开/收起选中卡的最近工具流水
        # (原 ENTER 展开语义让位给「切入会话」, 与 OpenCode 点进去就切换对齐)
        @bindings.add("space", filter=Condition(lambda: self._show_fleet_view))
        def _fleet_space_key(_event) -> None:
            self._fleet_expand()

        # 2026-10-29: v 键切 对话/卡片 视图 (只读视图态, 不动会话)
        @bindings.add("v", filter=Condition(lambda: self._show_fleet_view))
        def _fleet_v_key(_event) -> None:
            self._fleet_toggle_mode()

        # 面板内导航 (仅面板开时生效)
        @bindings.add("down", filter=Condition(self._panel_active))
        def _panel_down(_event) -> None:
            self._panel_move(+1)

        @bindings.add("up", filter=Condition(self._panel_active))
        def _panel_up(_event) -> None:
            self._panel_move(-1)

        @bindings.add("enter", filter=Condition(self._panel_active))
        def _panel_select(_event) -> None:
            self._panel_select()

        @bindings.add("j", filter=Condition(self._panel_active))
        def _panel_j(_event) -> None:
            self._panel_move(+1)

        @bindings.add("k", filter=Condition(self._panel_active))
        def _panel_k(_event) -> None:
            self._panel_move(-1)

        # 多选面板 (2026-11-07): SPACE = 切换当前行勾选。只认"多选形态的选择面板" —
        # 单选面板按空格照旧落在输入框, fleet 面板的 space 专属绑定 (_show_fleet_view)
        # 互斥: _open_pick 会关掉 fleet 面板, 开 pick 时它不生效。
        # 「其他」输入态门控 (2026-11-15): _pick_custom 面板打字时 SPACE 是空格不是勾选
        # (非 custom 面板 _pick_custom=False → 子句恒 True, 老表达式求值等价零变化)
        @bindings.add("space", filter=Condition(
            lambda: (self._show_pick_panel and self._pick_multi
                     and (not self._pick_custom or not self._input_buffer.text))))
        def _pick_multi_toggle(_event) -> None:
            self._pick_toggle()

        # 方块布局数字直选 (2026-11-12): 单选方块面板里按 1-9 → 光标直跳第 N 项。
        # 只绑"方块形态单选" — 老条状/多选面板按数字照旧进输入框 (不改变既有键位语义),
        # 多选勾选面板数字无定义 (勾选走 SPACE, 跳行走 ↑↓)。
        # 「其他」输入态门控 (2026-11-15): 打字时数字是字符不是跳选 (同 SPACE 门控)。
        for _nk in ("1", "2", "3", "4", "5", "6", "7", "8", "9"):
            @bindings.add(_nk, filter=Condition(
                lambda: (self._show_pick_panel
                         and self._pick_block
                         and not self._pick_multi
                         and (not self._pick_custom or not self._input_buffer.text))))
            def _pick_number_key(_event, _k=_nk) -> None:
                self._pick_number_jump(_k)

        # ── CC 式自定义面板 (/plugin, 2026-11-08): 面板开时按键全交给 provider 状态机 ──
        # prompt_toolkit key_processor 每次按键只执行 matches[-1] (注册最晚的
        # 匹配绑定胜出) → 这组绑定注册在通用面板导航之后, 自定义面板打开时必然
        # 生效; 可打印字符没有任何绑定 → 照旧进输入框 = 搜索词。
        for _k in ("up", "down", "left", "right", "tab", "space", "enter"):
            @bindings.add(_k, filter=Condition(lambda: self._show_custom_panel))
            def _custom_key_handler(_event, _k=_k) -> None:
                self._custom_key(_k)

        @bindings.add("escape", filter=Condition(lambda: self._show_custom_panel))
        def _custom_esc(_event) -> None:
            self._custom_key("esc")

        # Connect provider: 模型面板开时按 ctrl+a → 回填 /model add
        @bindings.add("c-a", filter=Condition(lambda: self._show_model_panel))
        def _connect_provider(_event) -> None:
            self._launch_connect_provider()

        # 全屏 TUI: 空输入态按 ctrl+a → 复制全部日志到剪贴板。
        # 有输入时 c-a 仍走 readline 行首；模型面板内 c-a 仍归连接提供商；
        # 面板开时不拦截。回应"Ctrl+A/Ctrl+C 只能复制可见窗口"的诉求。
        @bindings.add("c-a", filter=Condition(lambda: (
            not self._any_panel()
            and not self._show_model_panel
            and not self._input_buffer.text
        )))
        def _copy_all_log_key(_event) -> None:
            self.copy_all_log()
            _event.app.invalidate()

        # 模型面板内打字 = 搜索过滤 — 通过 on_text_changed 钩子同步 (见下),
        # 不再用 Keys.Any 拦截 (那会让输入永远停在面板里, 退不出输入框)

        # 输入 `/` 自动弹命令面板 — 用 Buffer.on_text_changed 钩子实现:
        # 默认 buffer 绑定会把 '/' 吃掉 (作为普通字符), 按键绑定 "/" 拿不到数据;
        # on_text_changed 在文本变化后触发, 面板开时再输入走面板过滤, 不会死循环
        def _on_buffer_text_changed(buffer) -> None:
            # 程序化回填 (_panel_select / _launch_connect_provider) 时跳过,
            # 避免写 "/model ..." 误触发命令面板弹出
            if getattr(self, "_suppress_text_changed", False):
                return
            text = buffer.text
            # buffer 被清空 → 允许下一轮重新弹面板
            if not text:
                self._panel_filled = False
            # 面板弹出条件 (两层门):
            #   1. text 以 / 开头且面板当前关闭
            #   2. 本交互轮次尚未完成过"选中回填" (_panel_filled=True 时禁止重弹,
            #      直到用户提交整行或清空 buffer 后重置)
            if text.startswith("/") and not self._any_panel() and not self._panel_filled:
                if text == "/":
                    self._show_command_panel = True
                    self._cmd_cursor = 0
                    self._sync_panel_height()
            # 模型面板开着时, buffer 文本 = 搜索词 (与 _model_search 保持同步)
            if self._show_model_panel:
                # 只认非 / 开头的输入 (buffer 里 "/model ..." 是提交行, 不是搜索词)
                if not text.startswith("/"):
                    self._model_search = text
                    self._model_cursor = 0
                    self._model_scroll = 0
                    self._sync_panel_height()
            # CC 式自定义面板: buffer 文本 = 搜索词 (同款口径, 不拦 Keys.Any)
            if self._show_custom_panel:
                self._render_custom_panel()
                self._sync_panel_height()

        input_buffer.on_text_changed += _on_buffer_text_changed

        # C-d (空输入) → 退出
        @bindings.add("c-d", filter=Condition(lambda: not self._any_panel()))
        def _exit_on_empty(_event) -> None:
            if not self._input_buffer.text:
                self._closed = True
                _event.app.exit(result="")

        # ENTER (无面板) → 接受一行 (多行输入: 整段 buffer 一次性提交)
        @bindings.add("enter", filter=Condition(lambda: not self._any_panel()))
        def _accept_line(_event) -> None:
            text = self._input_buffer.text
            if not self._persistent:
                _event.app.exit(result=text)
                return
            # 全屏模式: 只清 buffer 不退出 app (输入框钉在原位)
            # 多行输入 (ctrl+m 换行) 写进 history 前先压成单行 —— 历史文件
            # (FileHistory) 是"一行一条"行格式, 与 readline 共用, 带 \n 会串行。
            if text.strip() and self._ask_future is None:
                flat_text = " ".join(text.split())
                try:
                    # append_string 同时更新 _loaded_strings (↑ 翻历史用的内存队列)
                    # 和 store_string (FileHistory 的落盘), 压平后写保证两条链路
                    # 都拿到干净的单行版本; 空行不写 (旧行为: 只有非空才 append)。
                    # Buffer.history 是 HistorySource (InMemoryHistory / FileHistory);
                    # 旧代码误写 _history (Buffer 无此属性, AttributeError 被 except 吞掉)。
                    self._input_buffer.history.append_string(flat_text)
                except Exception:
                    pass
            # reset() 会把 history 重新挂回 working_lines —— 只写 .text="" 的话,
            # ↑ 只能翻到"启动时那批"旧历史, 本次会话刚敲的命令永远翻不出来。
            self._input_buffer.reset()
            self._panel_filled = False
            # 确认模态优先: 输入内容当作 y/n 回答
            if self._ask_future is not None and not self._ask_future.done():
                fut, self._ask_future = self._ask_future, None
                self._ask_question = ""
                fut.set_result(text.strip())
            elif text.strip():
                stripped = text.strip()
                # /btw 右侧侧栏: 执行期也要立即生效, 不排队, 不入 _line_queue,
                # 纯显示层叠加, 主任务不阻塞 (对标 OpenCode/Claude Code /btw)。
                # 裸 /btw 切换显隐; /btw <问题> 开侧栏并把问题填进侧栏暂存。
                if stripped.startswith("/btw"):
                    q = stripped[len("/btw"):].strip()
                    self.toggle_btw_sidebar(q)
                    self._scroll_log_to_bottom()
                    # buffer 已在 L786 reset，输入行可继续打字；裸 /btw 仅切换显隐
                    if q:
                        # 带问题时异步获取 LLM 直答并回填侧栏（不阻塞 TUI）
                        asyncio.ensure_future(self._btw_fetch_answer(q))
                    _event.app.invalidate()
                    return
                # /goal（含 /goal add /goal status /goal stop /「任务」「条件」）：
                # 白名单，不入 _line_queue、不 _dispatch_running()、不 _submit_line、
                # 不显示"已排队"，独立后台运行（跟 /btw 一样）。
                if stripped.startswith("/goal"):
                    rest = stripped[len("/goal"):].strip()
                    from cli.handlers.loop_handler import handle_add, handle_loop
                    if rest.startswith("add"):
                        asyncio.ensure_future(handle_add(SimpleNamespace(action=rest), self.cli))
                    else:
                        asyncio.ensure_future(handle_loop(
                            SimpleNamespace(action=rest, _is_loop_cmd=False), self.cli))
                    self._scroll_log_to_bottom()
                    _event.app.invalidate()
                    return
                queued = self._dispatch_running()
                self._submit_line(text)
                # 2026-10-30 用户现场: 执行期敲命令"没反应" — 排队在 _line_queue,
                # 要等当前 dispatch 完才轮到。视觉上得给个即时提示, 否则用户以为坏了。
                if queued:
                    # 多行输入 (ctrl+m 换行/拖入长文本) 的提示压成一行,
                    # LogBuffer 是"一行一条"存储, 直接嵌 \n 会被当多条日志。
                    flat = " ".join(text.split())
                    self.note(f"⌛ 命令已排队「{flat}」, 等当前任务结束后执行 "
                              f"(ctrl+c 可打断当前任务让排队的命令立刻插队)")
            self._scroll_log_to_bottom()
            _event.app.invalidate()

        # Mac 物理 Delete / Backspace (\x7f): 有选区时删选中, 无选区时正常退格。
        # prompt_toolkit 默认只有 \x1b[3~ (forward Delete) 绑定了
        # `has_selection → cut_selection()`, 而 \x7f 走 backward-delete-char
        # 不删选中 → 用户现场"拖选复制后按 Delete 删不掉"。这里兜住它。
        @bindings.add("backspace", filter=Condition(lambda: not self._any_panel()))
        def _backspace_delete(_event) -> None:
            buf = self._input_buffer
            if buf.selection_state is not None:
                buf.cut_selection()
            else:
                buf.delete_before_cursor(1)
            _event.app.invalidate()

        # ctrl+j: 多行输入时插入真实换行 (与 enter 的区别: enter 是"提交整段",
        # ctrl+j 是"再打一行")。2026-11-30 输入框动态换行后, 用户拖入/粘贴长文本
        # 自动折行显示; 想自己主动分行就按 ctrl+j。用 c-j 而不是 c-m 是因为
        # c-m (Ctrl+M) 与终端里发送的 ENTER (CR, 同样映射成 "enter") 是同一个
        # 物理按键 (Shift+Enter 在多数终端里也发 CR, 无法区分), 绑 c-m 会把
        # "提交" 和 "换行" 撞在一起; c-j (Ctrl+J) 是另一个物理键, 不冲突。
        @bindings.add("c-j", filter=Condition(lambda: self._persistent and not self._any_panel()))
        def _insert_newline_j(_event) -> None:
            self._input_buffer.insert_text("\n")
            _event.app.invalidate()

        # ── 全屏模式专属键位 (OpenCode viewport 语义) ────────────────────────
        if self._persistent:
            @bindings.add("pageup")
            def _log_page_up(_event) -> None:
                self._scroll_log(+max(1, self._log_page()))
                _event.app.invalidate()

            @bindings.add("pagedown")
            def _log_page_down(_event) -> None:
                self._scroll_log(-max(1, self._log_page()))
                _event.app.invalidate()

            # 聚焦窗口切子代理 (2026-11-04 用户现场「多 agent 弹窗排队」): 窗口开着时
            # `[`/`]` = 上一个/下一个子代理, 纯内存换 `_view_focus_sid` (不退回主线、不排队)。
            # filter 必须含「输入行空」——否则用户在输入行敲 `[`/`]` 会被键位吞字符
            # (home/end 同款先例: `not self._input_buffer.text`)。
            @bindings.add("[",
                          filter=Condition(lambda: bool(self._view_focus_sid)
                                           and not self._input_buffer.text.strip()))
            def _view_focus_prev(_event) -> None:
                self._view_focus_step(-1)
                _event.app.invalidate()

            @bindings.add("]",
                          filter=Condition(lambda: bool(self._view_focus_sid)
                                           and not self._input_buffer.text.strip()))
            def _view_focus_next(_event) -> None:
                self._view_focus_step(+1)
                _event.app.invalidate()

            @bindings.add("home", filter=Condition(lambda: not self._input_buffer.text))
            def _log_home(_event) -> None:
                self._log_control.scroll_back = 10 ** 9   # 越界会被 create_content 夹住
                _event.app.invalidate()

            @bindings.add("end", filter=Condition(lambda: not self._input_buffer.text))
            def _log_end(_event) -> None:
                self._scroll_log_to_bottom()
                _event.app.invalidate()

            @bindings.add("c-c")
            def _cancel_or_quit(_event) -> None:
                task = self._dispatch_task
                if task is not None and not task.done():
                    task.cancel()
                    self.note("⏹ 已请求中断当前任务…")
                else:
                    self._closed = True
                    _event.app.exit(result="")
                _event.app.invalidate()

            # 滚轮 (2026-10-29 用户现场): 老式终端把滚轮发成 `\x1b[62~` / `\x1b[63~`,
            # prompt_toolkit 默认把它转成 ↑/↓ —— 结果"滚一下就把历史输入翻出来"。
            # 这两条绑定把无坐标的滚轮也接到日志滚动上 (SGR 滚轮走 mouse_handler)。
            from prompt_toolkit.keys import Keys

            @bindings.add(Keys.ScrollUp)
            def _wheel_up(_event) -> None:
                self._scroll_log(+3)
                _event.app.invalidate()

            @bindings.add(Keys.ScrollDown)
            def _wheel_down(_event) -> None:
                self._scroll_log(-3)
                _event.app.invalidate()

            # 确认档位循环 (2026-11-10, 对标 Claude Code Shift+Tab; 2026-11-11
            # 展示改模式式): 空闲时 s-tab (终端发 `\x1b[Z`) / tab (不吐 \x1b[Z
            # 的老终端 fallback) 循环 T0→T1→T2 (规划/调试/自动模式)。filter 双重
            # 门槛: 无面板 + 无待答确认, 否则会吞掉弹窗/确认里的方向键和输入。
            # 切模式只在底栏反映 (self._cycle_tier), 不再刷日志区。
            #
            # 2026-11-23 用户现场: 旧门槛第三条 "输入行空" 把 "输入几个字想切模式"
            # 挡死, 体验断档。放宽 — 输入行有内容时也允许切档, 只保留吞键风险
            # 相关的两条 (面板开 / 待答确认)。守卫 test_regress_shift_tab_allowed_with_input。
            @bindings.add("s-tab", filter=Condition(self._tier_gate))
            def _tier_s_tab(_event) -> None:
                self._cycle_tier(_event)

            @bindings.add("tab", filter=Condition(self._tier_gate))
            def _tier_tab(_event) -> None:
                self._cycle_tier(_event)

        # 鼠标上报开关: XIAOLEI_TUI_MOUSE=0 回退到"不开鼠标" (代价是滚轮又会被终端
        # 翻译成 ↑/↓, 但可以正常拖选文本)。默认开 —— 滚轮能用比拖选更重要。
        mouse_on = self._persistent and os.environ.get("XIAOLEI_TUI_MOUSE", "1") != "0"

        # ── 样式: 自定义 HTML 标签 = Style 类名 (prompt_toolkit 约定) ──
        self._style = Style([
            ("tags", "#888888"),
            ("prompt", "bold #d19a66"),
            ("panel_title", "bold"),
            ("panel_rule", "#3a3a3a"),   # 方块布局分隔线, 与底栏 chrome rule_line 同色 (C_RULE)
            ("panel_hint", "#888888"),
            ("cmd_desc", "#aaaaaa"),
            ("cmd_selected", "bold bg:#2a2a4a #ffffff"),
            ("model_group", "bold #d19a66"),
            ("model_selected", "bold bg:#2a2a4a #ffffff"),
            ("model_current", "fg:#4ec9b0"),
            ("ask", "bold #4ec9b0"),
            ("pick_custom", "bold #4ec9b0"),   # 「其他」行输入态前缀 ✎ (fg: 前缀, 与 ask 同色)
            ("hint", "#666666"),
            ("empty", ""),
            # CC 式 /plugin 面板 (2026-11-08): 横向 tab 条 / 灰副行 / 区块标题 /
            # 缩进灰描述 / 搜索行 / 斜体脚注 / 光标行
            ("cc_tab", "#888888"),
            ("cc_tab_active", "bold bg:#2a2a4a #ffffff"),
            ("cc_sub", "#aaaaaa"),
            ("cc_title", "bold"),
            ("cc_desc", "#888888"),
            ("cc_search", "#4ec9b0"),
            ("cc_footer", "italic #666666"),
            ("cc_cur", "bold"),
            # 拖选复制 (2026-11-08): 选中行反色高亮, 让用户"看见"选区
            ("sel_hi", "bg:#2a3a5a #ffffff"),
        ])

        # 裸 ESC 的 vt100 flush 阈值 (2026-12-17 现场「按 esc 退不出」已知坑加固):
        # pt 3.0.53 里 `Application.ttimeoutlen` 是**实例属性** (非构造参数, 默认 0.5),
        # `auto_flush_input` 用它 `await sleep(self.ttimeoutlen)` 冲刷裸 ESC — 越短 ESC
        # 越快落地。env XIAOLEI_TUI_TTIMEOUTLEN 覆盖; 0/负 = 保持 pt 默认 0.5 (回滚);
        # 未设 = 0.2 (比默认更快)。注意终端侧另有自身计时, 本项是「更快」不是「根治」;
        # 真·整循环停摆由 tui_watchdog 快照定位, 不在这里。必须赋 float (None 会炸 flush)。
        try:
            _tt_raw = float(os.environ.get("XIAOLEI_TUI_TTIMEOUTLEN", "") or 0.2)
        except ValueError:
            _tt_raw = 0.2
        _tt = 0.5 if _tt_raw <= 0 else _tt_raw

        # ── Application ──
        self._app = Application(
            layout=self._layout,
            style=self._style,
            key_bindings=bindings,
            full_screen=self._persistent,
            # 鼠标上报打开, 滚轮才是"滚轮事件"而不是被终端翻译成 ↑↓ (翻历史)。
            # 代价: 鼠标拖选文本要用 Shift/Alt 绕过 (与 Claude Code / OpenCode 同款取舍)。
            mouse_support=mouse_on,
        )
        # 裸 ESC flush 阈值 (实例属性, 见上注释) — 构造后再设。
        self._app.ttimeoutlen = _tt
        self._bindings = bindings
        if mouse_on:
            self._install_mouse_scroll()
            # 输入框拖选松手即复制到系统剪贴板: 包装在 _install_mouse_scroll 之后,
            # 这样 MOUSE_UP 先经内层(BufferControl 原生 handler 建立 selection),
            # 再回到外层(读 selection 写 pbcopy)。顺序反了会读到空选区。
            self._install_input_copy_on_select()
        self._install_crash_safety()

    # ── 崩溃兜底: 别把鼠标上报留给 prompt_toolkit 的崩溃屏 ──────────────────
    def _rebuild_layout(self) -> None:
        """按侧栏标志重建 Layout (会话左栏 / btw 右栏 / 双栏 / 纯 HSplit 切换)。

        - 会话侧栏 (左栏, 2026-11-19) 开 → 会话侧栏排在左;
        - btw 侧栏 (右栏) 开 → btw 侧栏排在右;
        - 都关 (默认) → 仅左侧主列, 与老布局逐字等价 (不显形不占列)。
        """
        from prompt_toolkit.layout import HSplit, VSplit, Layout
        if self._persistent and getattr(self, "_btw_window", None) is not None:
            if self._show_btw_sidebar:
                self._layout = Layout(VSplit([self._left_split, self._btw_window]))
            else:
                self._layout = Layout(self._left_split)
        else:
            self._layout = Layout(self._left_split)
        try:
            # Application 在构造时已快照 layout（第934行），这里必须把
            # 新 Layout 同步到 self._app.layout，否则重绘仍用旧布局，
            # btw 侧栏永远不会出现（2026-11-17 用户现场：/btw 无弹窗）。
            if getattr(self, "_app", None) is not None:
                self._app.layout = self._layout
            self._layout.focus(getattr(self, "_input_buffer", None))
        except Exception:
            pass

    def _disable_mouse_reporting(self) -> None:
        """关掉 1000h/1006h (SGR 鼠标上报)。幂等, 任何线程可调, 失败不抛。

        为什么要单独有这个: prompt_toolkit 的 `Application._handle_exception`
        (事件循环回调里抛异常) 会 `in_terminal()` + `_do_wait_for_enter(
        "Press ENTER to continue...")`, 但**只把 tty 切回 cooked, 不关鼠标上报**。
        于是用户一点鼠标, 终端把 `\\x1b[<32;66;43M` 当普通输入回显成
        `^[[<32;66;43M` 糊满屏幕 (2026-11-08 现场)。这里在它之前先关掉。

        **不能只写 `sys.stdout`**: TUI 会话里它已被 `tui_bridge.TuiStream` 接管,
        控制序列会被当文本吞进日志窗口 (到不了终端)。带 `tui_bridge` 标记时
        走裸 fd 1。
        """
        data = "\x1b[?1000l\x1b[?1006l"
        try:
            st = sys.stdout
            if getattr(st, "tui_bridge", False):
                os.write(1, data.encode())
            else:
                st.write(data)
                st.flush()
        except Exception:
            try:
                os.write(1, data.encode())
            except Exception:
                pass
        # renderer 内部记着"鼠标已开", 不重置它就不会再写 1000h —— 重置成 False,
        # 下一帧 `_redraw` 自动重开 (崩溃屏按 ENTER 回来后鼠标仍可用)。
        try:
            self._app.renderer._mouse_support_enabled = False  # type: ignore[attr-defined]
        except Exception:
            pass

    def _install_crash_safety(self) -> None:
        """把 `_disable_mouse_reporting` 挂进 app 的异常回调 (先关鼠标再弹提示)。"""
        app = self._app
        orig = getattr(app, "_handle_exception", None)
        if orig is None:
            return

        def _handle(loop, context):   # noqa: ANN001 — 与 pt 内部签名一致
            self._disable_mouse_reporting()
            try:
                return orig(loop, context)
            except Exception:
                return None

        try:
            app._handle_exception = _handle   # type: ignore[method-assign]
        except Exception:
            pass

    def _install_mouse_scroll(self) -> None:
        """把鼠标接到日志上: 滚轮 = 滚日志, **点块 = 进该子代理的聚焦窗口**。

        为什么要接管每个控件的 `mouse_handler`:
            prompt_toolkit 把 SGR 滚轮事件派发给**光标所在格子**的控件。`LogControl`
            是自绘可视窗口, 不走 Window 的 vertical_scroll, 默认滚轮对它是空操作;
            而 `BufferControl` 上滚也没意义。统一在这儿兜住 → 用户在哪滚都滚日志。
        非滚轮事件一律交还原 handler (输入行点击定位光标等行为不变)。

        2026-10-30 补: 用户现场「那个方块还是点不动」—— 块此前只有 `ctrl+f → ⏎`
        这条键位入口。点击落在 `LogControl.mouse_handler` 里 (行号 → sid 用渲染期
        快照, 见 `tui_bridge.LogBuffer.sids_for_range`), 这里只负责把回调接上。
        """
        from prompt_toolkit.mouse_events import MouseEventType, MouseModifier

        _SHIFT = MouseModifier.SHIFT
        _ALT = MouseModifier.ALT

        step = 3

        def _wrap(control) -> None:
            if control is None:
                return
            orig = getattr(control, "mouse_handler", None)

            def handler(event, _orig=orig):
                kind = getattr(event, "event_type", None)
                # Shift/Alt + 滚轮 → 终端原生纵向滚动 (scrollback), 不拦
                _mods = getattr(event, "modifiers", frozenset())
                _shift_alt = any(
                    m in (_SHIFT, _ALT) for m in _mods
                ) if _SHIFT else False
                if kind is MouseEventType.SCROLL_UP:
                    if _shift_alt:
                        return NotImplemented
                    self._scroll_log(+step)
                    self._invalidate()
                    return None
                if kind is MouseEventType.SCROLL_DOWN:
                    if _shift_alt:
                        return NotImplemented
                    self._scroll_log(-step)
                    self._invalidate()
                    return None
                if _orig is not None:
                    return _orig(event)
                return NotImplemented

            try:
                control.mouse_handler = handler
            except Exception:
                pass

        targets = [self._log_control,
                   self._panel_window.content,
                   self._status_window.content,
                   self._input_window.content]
        if self._rule_window is not None:
            targets.append(self._rule_window.content)
        for ctl in targets:
            _wrap(ctl)

        # 点块进窗口 (2026-10-30): 与滚轮同一通道, 但语义在 LogControl 里。
        if self._log_control is not None:
            self._log_control.on_line_click = self._on_block_click
            # 复制完成反馈走底栏分隔线 (日志区不写行, 2026-11-08 用户要求)
            self._log_control.on_copied = self._on_copied_lines
            # 思考块折叠/展开 (2026-11-16 P3): 点思考块头行 → toggle 展开/折叠
            self._log_control.on_thinking_click = self._on_thinking_click

        # 会话侧栏点击 (2026-11-19 Phase 1): 行 → sid 用渲染期快照
        # (_session_click_sids), 点击排 /switch <sid> (命令层排队, 不阻塞渲染路径)。
        self._wire_session_sidebar_mouse()

    def _input_selection_to_clipboard(self) -> None:
        """把输入框当前选区写进系统剪贴板 (pbcopy), 复制后**保留选区**。

        保留选区是为了让拖选→复制→Delete 这一串能删掉选中文字
        (prompt_toolkit 的 Delete/backspace 有选区时走 cut_selection())。
        空选区 / 无 selection: 不写剪贴板。
        """
        buf = self._input_buffer
        sel = getattr(buf, "selection_state", None)
        if sel is None:
            return
        original = getattr(sel, "original_cursor_position", None)
        cursor = buf.cursor_position
        if original is None:
            return
        lo = min(original, cursor)
        hi = max(original, cursor)
        if lo == hi:
            return
        text = buf.text or ""
        if lo < 0 or hi > len(text):
            return
        snippet = text[lo:hi]
        if not snippet:
            return
        import subprocess

        try:
            subprocess.run(["pbcopy"], input=snippet.encode("utf-8"), check=False)
        except Exception:
            pass
        # 复制后不 exit_selection: 选区保留, Delete 可继续删选中文字
        self.flash("已复制")

    def _install_input_copy_on_select(self) -> None:
        """在输入框 content.mouse_handler 外再包一层: MOUSE_UP 若存在非空选区,
        把选区文本写进 pbcopy (日志区拖选同一通道)。

        包装在 `_install_mouse_scroll` 之后: MOUSE_UP 先经内层
        (BufferControl 原生 handler 建立 selection), 再回到外层(读 selection
        写 pbcopy)。顺序反了会读到空选区 → 复制不到东西。
        非 MOUSE_UP 事件 (DOWN/MOVE) 一律不触发复制。
        """
        from prompt_toolkit.mouse_events import MouseEventType

        content = self._input_window.content
        orig = getattr(content, "mouse_handler", None)
        if orig is None:
            return

        def handler(event, _orig=orig):
            # 内层先跑 (建立 selection / 滚轮 / 定位光标)，再由外层在 MOUSE_UP 时
            # 读取选区写剪贴板 —— 这与 `_install_mouse_scroll` 的包装顺序一致。
            # 测试用的最小事件只带 event_type 不带 position，原生
            # BufferControl.mouse_handler 会因缺 position 报错；那样的事件
            # 不委派给原生 handler，只执行复制逻辑。真实 MouseEvent 总是
            # 带 position，不受影响。
            if _orig is not None and hasattr(event, "position"):
                _orig(event)
            if getattr(event, "event_type", None) is MouseEventType.MOUSE_UP:
                self._input_selection_to_clipboard()
            return None

        try:
            content.mouse_handler = handler
        except Exception:
            pass

    def _on_block_click(self, sid: str) -> None:
        """鼠标点块 → 进该子代理聚焦窗口 (与 `ctrl+f → ⏎` 同一条路)。

        纯显示层: 换日志区数据源, 不 `_submit_line`（不排队）、不切 session、
        不写库 —— 执行期点也立刻生效。
        """
        sid = str(sid or "")
        if not sid or sid == self._view_focus_sid:
            return
        if self._show_fleet_view:
            self._show_fleet_view = False
            self._sync_panel_height()
        self._enter_view_focus(sid)

    def _on_thinking_click(self, sid: str) -> None:
        """点思考块头行 → toggle 展开/折叠 (纯显示层, 不排队、不切 session、不写库)。

        执行期点也立刻生效: `LogBuffer.toggle_think` 翻 expanded 状态,
        下一帧 `create_content` 就会按新状态渲染头行或头行+内容行。
        """
        sid = str(sid or "")
        if not sid:
            return
        if self._log_buffer is not None:
            self._log_buffer.toggle_think(sid)
        self._invalidate()

    # ── fleet 视图态 property 桥 (→ cli/fleet_state.FleetState) ──────────────

    @property
    def _fleet_area(self) -> str:
        return self._fleet_state.area

    @_fleet_area.setter
    def _fleet_area(self, v: str) -> None:
        self._fleet_state.area = v

    @property
    def _fleet_cursor(self) -> int:
        return self._fleet_state.cursor

    @_fleet_cursor.setter
    def _fleet_cursor(self, v: int) -> None:
        self._fleet_state.cursor = int(v)

    @property
    def _fleet_expanded(self) -> str:
        return self._fleet_state.expanded

    @_fleet_expanded.setter
    def _fleet_expanded(self, v: str) -> None:
        self._fleet_state.expanded = v

    # 2026-10-29: 渲染模式 (chat 默认 / cards 回退) — 与 fleet_live 覆盖层同一状态机
    @property
    def _fleet_mode(self) -> str:
        return getattr(self._fleet_state, "mode", "chat") or "chat"

    @_fleet_mode.setter
    def _fleet_mode(self, v: str) -> None:
        self._fleet_state.mode = v

    def _fleet_toggle_mode(self) -> None:
        """v 键 — 对话视图 ↔ 卡片视图 (共用 fleet_state.toggle_mode 纯函数)。"""
        from cli import fleet_state as _ft_state

        if _ft_state.toggle_mode(self._fleet_state):
            self._render_fleet_panel()
            self._sync_panel_height()
            self._invalidate()

    # ── FormattedText 渲染面 (control callable 入口) ───────────────────────

    def _status_formatted_text(self):
        """提示符行: 上下文标签 + '❯ xiaolei'。返回 FormattedText (拍平后)。"""
        from prompt_toolkit.formatted_text import HTML
        # 用纯文本标签 (无 Rich 标记), 避免 [rgb(...)] 原样泄漏到终端
        tags = self._tag_text_plain()
        parts = []
        if tags:
            parts.append(("class:tags", tags))
        parts.append(self._to_ft(HTML('<prompt>❯ xiaolei </prompt>')))
        if self._ask_question:
            parts.append(("class:ask", f"  ? {self._ask_question} "))
        elif self._persistent:
            ctl = self._log_control
            if ctl is not None and ctl.scroll_back > 0:
                parts.append(("class:hint", f"  ↑ 已上翻 {ctl.scroll_back} 行 · PgDn/End 回到底部"))
            else:
                parts.append(("class:hint",
                              "  PgUp/PgDn 滚屏 · ctrl+k 命令 · ctrl+o 模型 · ctrl+f 智能体 · ctrl+c 中断"))
        # 拍平: FormattedText 是 list of FormattedText → 单一 StyleAndTextTuples
        flat: list = []
        for p in parts:
            if isinstance(p, list):
                flat.extend(p)
            else:
                flat.append(p)
        return flat

    # ── 底栏 chrome: 分隔线 + 两行状态栏 (2026-10-29 美化, 仅全屏模式) ──────

    def _chrome_snapshot(self):
        """底栏数据快照 (采集线程维护; 未启动时用空快照 → 只显示"就绪")。"""
        c = self._chrome
        if c is not None:
            try:
                return c.snapshot()
            except Exception:
                pass
        return self._chrome_info

    def _rule_line(self, width: int):
        """输入框上方分隔线; 确认态优先显示问题, 其次一次性反馈, 否则会话标题。"""
        from cli.tui_chrome import rule_line

        info = self._chrome_snapshot()
        return rule_line(width, info.title, self._ask_question,
                         toast=self._toast_now())

    def _toast_now(self) -> str:
        """当前有效的一次性提示文本 (过期即空) —— 只读内存, 无副作用。"""
        if not self._toast_text or not self._toast_deadline:
            return ""
        import time
        if time.monotonic() >= self._toast_deadline:
            return ""
        return self._toast_text

    def flash(self, text: str, ttl: float = 1.6) -> None:
        """在输入框上方分隔线闪一条提示 (ttl 秒后自动消失)。

        为什么不用日志行: 2026-11-08 用户现场 —— 每复制一次就多一行
        `✓ 已复制 N 行到剪贴板`, 把日志刷乱, 还会被下一次拖选又选中。
        这条通道不碰 LogBuffer, 过期由一个一次性 call_later 回调清理 (不是轮询)。
        """
        import time
        self._toast_text = str(text or "")
        self._toast_deadline = time.monotonic() + max(0.2, float(ttl))
        self._invalidate()
        try:
            loop = self._loop
            if loop is not None and loop.is_running():
                h = getattr(self, "_toast_handle", None)
                if h is not None:
                    try:
                        h.cancel()
                    except Exception:
                        pass
                self._toast_handle = loop.call_later(
                    max(0.2, float(ttl)) + 0.01, self._toast_expire)
        except Exception:
            pass

    def _toast_expire(self) -> None:
        """到点: 清掉提示并重绘一次 (只清一次, 不轮询)。"""
        self._toast_text = ""
        self._toast_deadline = 0.0
        self._toast_handle = None
        self._invalidate()

    def _on_copied_lines(self, n: int) -> None:
        """复制完成 → 分隔线闪 `✓ 已复制 N 行` (**不进日志区**)。"""
        self.flash(f"✓ 已复制 {int(n)} 行")

    def copy_all_log(self) -> None:
        """复制全部日志到系统剪贴板 (仅全屏 TUI 模式有效)。

        供 `/copy-all` 命令调用: 读 LogBuffer 全量文本, 写剪贴板,
        分隔线闪一次提示 (不进日志区)。无日志区则静默不做。
        """
        lc = self._log_control
        if lc is None:
            return
        lc.copy_all()

    def _status_lines(self, width: int):
        """两行状态栏: 数据行 (Model/Ctx/branch) + 运行行 (模式/工具/子代理)。"""
        from cli.tui_chrome import status_lines

        info = self._chrome_snapshot()
        ask = self._ask_question
        mode = getattr(self._fleet_state, "mode", "chat") or "chat"
        if ask:
            # ask 面板化 (2026-11-11) 后 _ask_question 只剩 ask_text 文本模态在用
            right1 = "回车提交 · ESC 取消"
        elif self._show_pick_panel:
            # 选择面板键位提示 (2026-11-15 「其他」行 + 多选): 纯内存读, 渲染红线不破
            if self._pick_custom and (self._input_buffer.text or "").strip():
                right1 = "已输入 · ENTER 提交 · ESC 回列表"
            elif self._pick_custom:
                right1 = ("空格勾选→ENTER 提交 · 打字=自定义 · ESC 取消"
                          if self._pick_multi else
                          "↑↓选/数字直选 · ENTER 确认 · 打字=自定义 · ESC 取消")
            elif self._pick_multi:
                right1 = "空格勾选→ENTER 提交 · ESC 取消"
            else:
                right1 = "↑↓选/数字直选 · ENTER 确认 · ESC 取消"
        elif getattr(self, "_view_focus_sid", ""):
            # 聚焦窗口: "[ ] 切子代理" (轻档) + "怎么出去" + 滚动
            right1 = "[ ] 切换子代理 · PgUp/PgDn 滚动 · esc 返回主时间线"
        elif self._show_fleet_view:
            # 面板开着时提示面板自己的键 (用户最需要的上下文)
            if mode == "chat":
                right1 = "↑↓ 选卡 · ⏎ 看/切 · 空格 展开 · v 对话/卡片 · tab/←→ 切区 · ctrl+f/ESC 收"
            else:
                right1 = "↑↓ 选卡 · ⏎ 看/切 · 空格 展开 · tab/←→ 切区 · o 全展/全收 · ESC 收起"
        elif self._dispatch_running():
            # 执行中: 唯一要教的就是"怎么打断"。老 spinner 那行写着
            # "esc to interrupt", 在 TUI 里是假的 (esc 只关面板/退视角),
            # 真键是 ctrl+c —— 现在 spinner 不写屏了, 这条提示得由底栏承担。
            right1 = "执行中 · ctrl+c 中断 · PgUp/PgDn 滚屏"
        else:
            right1 = "PgUp/PgDn 滚屏 · ctrl+t 任务 · ctrl+k 命令 · ctrl+o 模型 · ctrl+f 智能体"
        ctl = self._log_control
        scroll_note = ""
        if ctl is not None and ctl.scroll_back > 0:
            scroll_note = f"↑ 已上翻 {ctl.scroll_back} 行 · End 回底"
        try:
            sid = self._tag_text_plain() or str(getattr(self.cli, "session_id", "") or "")
        except Exception:
            sid = ""
        return status_lines(width, info, ask=ask, right1=right1,
                            right2=sid, scroll_note=scroll_note)

    def start_chrome(self) -> None:
        """启动底栏采集线程 (git / token / 模型名都在后台刷, 渲染只读快照)。"""
        if not self._persistent or self._chrome is not None:
            return
        from cli.tui_chrome import ChromeCollector

        self._chrome = ChromeCollector(self.cli, on_update=self._on_chrome_update)
        self._chrome.start()

    def _on_chrome_update(self, info) -> None:
        """采集线程回调 — 只有内容真变了才请求重绘 (空闲时不空转刷屏)。"""
        old = self._chrome_info
        self._chrome_info = info
        if info != old:
            self.request_redraw()

    def stop_chrome(self) -> None:
        if self._chrome is not None:
            try:
                self._chrome.stop()
            except Exception:
                pass
            self._chrome = None

    def start_watchdog(self) -> None:
        """启动事件循环停摆看门狗 (2026-12-17: 输入全死现场诊断基建)。

        后台线程周期发活性探针, 循环被某帧卡死超阈值时自动落快照到
        ~/.xiaolei/ (线程栈 + asyncio task 全貌), 让间歇性卡死可定位。
        必须在**运行中的事件循环**里调 (拿 loop) → run_persistent 内 start_chrome 后调。
        默认开; XIAOLEI_TUI_LOOP_WATCHDOG=0 回滚关闭。
        """
        if not self._persistent or self._watchdog is not None:
            return
        import asyncio
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        from cli.tui_watchdog import TuiLoopWatchdog
        self._watchdog = TuiLoopWatchdog(loop)
        if self._watchdog.enabled:
            self._watchdog.start()

    def stop_watchdog(self) -> None:
        if self._watchdog is not None:
            try:
                self._watchdog.stop()
            except Exception:
                pass
            self._watchdog = None

    def _panel_formatted_text(self):
        """面板行: 面板开时多行内容, 关时单行空白。返回 FormattedText (拍平后)。

        FormattedTextControl 渲染时 split_lines 按 \\n 分行, 所以多行内容
        必须在行之间插入 (attr, '\\n') 分隔符, 否则全部挤在一行。
        """
        if self._show_command_panel:
            lines = self._render_command_panel()
        elif self._show_model_panel:
            lines = self._render_model_panel()
        elif self._show_pick_panel:
            lines = self._render_pick_panel()
        elif self._show_fleet_view:
            # fleet 面板 (2026-10-17): 已缓存的样式段行 (List[List[(style,text)]]),
            # 直接拍平 — 不重渲染 (数据面由 fleet_live 覆盖层/按键驱动 _render_fleet_panel)
            lines = self._fleet_lines or [""]
        elif self._show_custom_panel:
            # CC 式自定义面板 (/plugin): provider 行已缓存 _custom_lines — 渲染路径
            # 不跑 subprocess / 不读盘; 缓存空时惰性补一次 (开面板时已预渲染)
            if not self._custom_lines:
                self._render_custom_panel()
            lines = self._custom_lines or [""]
        elif self._show_thinking_view:
            lines = self._render_thinking_panel()
        elif self._show_todo_view:
            lines = self._render_todo_panel()
        else:
            lines = [""]
        flat: list = []
        for i, l in enumerate(lines):
            if i > 0:
                flat.append(("", "\n"))
            # 裸 (style, text) 二元组是 provider 契约允许的行形状
            # (cli/plugin_panel_view.py), 但 prompt_toolkit 的 to_formatted_text
            # 只认 str / **这类 tuple 的 list** / HTML / ANSI —— 直接喂会 ValueError
            # (2026-11-08 现场: 面板一次都渲染不出来, TUI 死在 renderer)。
            if isinstance(l, tuple) and len(l) == 2 and isinstance(l[1], str):
                l = [l]
            ft = self._to_ft(l)
            if isinstance(ft, list):
                flat.extend(ft)
            else:
                flat.append(ft)
        return flat

    # ── 数据面 ──────────────────────────────────────────────────────────────

    def _tag_text(self) -> str:
        from cli.prompt import build_context_tags
        return build_context_tags(self.cli)

    def _tag_text_plain(self) -> str:
        """纯文本上下文标签 (无 Rich 标记) — pt_app 专用, 用 Style 上色。"""
        from cli.prompt import build_context_tags_plain
        return build_context_tags_plain(self.cli)

    def _filter_commands(self, query: str) -> List[str]:
        q = (query or "").lstrip("/").strip().lower()
        if not q:
            return self._commands
        out = []
        for c in self._commands:
            lc = c.lower()
            if q in lc or q in (self._help_map.get(c, "") or "").lower():
                out.append(c)
        return out

    def _tier_gate(self) -> bool:
        """Shift+Tab 档位循环的绑定门槛 (2026-11-10 引入; 2026-11-23 放宽)。

        双重门槛: 无面板 + 无待答确认。
        旧语义 (2026-11-10) 第三条 "输入行空" 已于 2026-11-23 放宽 — 输入行有
        内容时也允许切档, 只保留吞键风险相关的两条 (面板开 / 待答确认时
        s-tab/tab 必须原样交给面板/确认处理, 不能被档位循环吃掉)。
        守卫: tests/regress/test_regress_shift_tab_allowed_with_input.py。
        """
        return (not self._any_panel()
                and self._ask_future is None)

    def _any_panel(self) -> bool:
        # getattr 兜底: 最小化构造 (PTInputSession.__new__, 不跑 __init__) 的
        # 测试 session 可能没有 _show_todo_view — 缺省按"没开"处理。
        return (self._show_command_panel or self._show_model_panel
                or self._show_fleet_view or self._show_pick_panel
                or self._show_custom_panel or self._show_thinking_view
                or getattr(self, "_show_todo_view", False))

    def _panel_active(self) -> bool:
        # 任务清单是纯只读面板, 不接 ↑↓/ENTER 导航 (留给输入框), 但仍算
        # _any_panel 以阻止其它面板/发送在它开着时抢占同一块屏幕。
        return self._any_panel() and not getattr(self, "_show_todo_view", False)

    def _invalidate(self) -> None:
        """强制 layout 重算尺寸 — 面板高度变化后调, 否则新高度不生效。"""
        try:
            self._app.invalidate()
        except Exception:
            pass

    def _sync_panel_height(self) -> int:
        """面板行高同步 — 面板开时随内容行数, 关时归 1 (不占行)。"""
        if self._show_command_panel:
            # 命令面板固定 12 条可见区 + 3 行头尾 = 15 行 (不随总命令数膨胀)
            h = 15
        elif self._show_model_panel:
            n = len(self._visible_model_items())
            visible = self._model_page_lines()
            h = min((visible + 4) if visible else 4, 20)
        elif self._show_pick_panel:
            # 2026-11-22: 选项折行后每个物理行都要占高。在旧公式基础上只加
            # "多出来的折行行" (extra), 短选项 extra=0 → 高度与旧版完全一致。
            # 上限按终端可用高度算 (不再写死 18), 超出时面板内部滚动。
            width = _term_width() - 2
            cap = min(24, max(10, _term_height() - 6))
            items = self._pick_items or []
            sel_line = 0
            if self._pick_block and not self._pick_multi:
                n_q = min(len(_wrap_disp(self._pick_title or "选择", width)), _PICK_Q_CAP)
                sel_line = n_q + 1                      # 问题行 + 上分隔线
                extra = 0
                page = items[:12]
                label_w = max((_disp_width(str(it)) for it in page), default=0)
                descs = self._pick_descs
                for idx, item in enumerate(page):
                    label = str(item)
                    desc = str(descs[idx]) if idx < len(descs) else ""
                    pad = " " * (label_w - _disp_width(label)) if desc else ""
                    row = f" {idx + 1:>2}. {label}{pad}  {desc}" if desc else f" {idx + 1:>2}. {label}"
                    n_lines = len(_wrap_disp(row, width))
                    if idx == self._pick_cursor:
                        sel_line += n_lines // 2        # 选中块跨行时滚动到中部
                    extra += max(0, n_lines - 1)
                h = max(3, min(n_q + len(items) + 4 + extra, cap))
            else:
                sel_line = 1                            # 标题行
                extra = 0
                prefix = "  [ ] " if self._pick_multi else "  "
                for idx, item in enumerate(items[:12]):
                    n_lines = len(_pick_option_rows(item, width, prefix))
                    if idx == self._pick_cursor:
                        sel_line += n_lines // 2
                    extra += max(0, n_lines - 1)
                h = max(3, min(len(items) + 3 + extra, cap))
            # 折叠内容超出面板高度时滚动, 保证选中项始终可见 (不裁字)。
            scroll = getattr(self._panel_window, "vertical_scroll", 0)
            if sel_line >= scroll + h:
                scroll = sel_line - h + 1
            elif sel_line < scroll:
                scroll = sel_line
            self._panel_window.vertical_scroll = max(0, scroll)
        elif self._show_fleet_view:
            # fleet 面板 (2026-10-17): 随已缓存行数, 3~24 行截断 (不随工具事件膨胀)
            n = len(self._fleet_lines) if self._fleet_lines else 3
            h = max(3, min(n, 24))
        elif self._show_custom_panel:
            # CC 式自定义面板: 随 provider 行缓存, 4~24 行截断
            n = len(self._custom_lines) if self._custom_lines else 4
            h = max(4, min(n, 24))
        elif self._show_todo_view:
            # 任务清单: 随当前条目数, 4~24 行截断 (渲染只读内存, 不查库)
            n = len(self._render_todo_panel())
            h = max(4, min(n, 24))
        else:
            h = 1
        self._panel_window.height = h
        self._invalidate()
        return h

    def _set_buffer_text(self, text: str, cursor: Optional[int] = None) -> None:
        """程序化写 buffer (面板回填 / Connect provider), 绕开 on_text_changed 钩子。

        设 _suppress_text_changed 标志, 钩子检测后跳过, 避免
        写入 "/model ..." 时误弹命令面板。
        """
        self._suppress_text_changed = True
        try:
            self._input_buffer.text = text
            if cursor is not None:
                self._input_buffer.cursor_position = cursor
        finally:
            self._suppress_text_changed = False

    def _reload_model_items(self) -> None:
        self._model_groups = build_model_groups()
        self._model_flat = []
        self._model_group_start = []
        for g in self._model_groups:
            self._model_group_start.append(len(self._model_flat))
            self._model_flat.extend(g["items"])
        self._model_cursor = 0
        self._model_scroll = 0
        self._model_search = ""

    def _visible_model_items(self) -> List[str]:
        """搜索过滤后的展平模型列表。"""
        if not self._model_search:
            return self._model_flat
        s = self._model_search.lower()
        return [m for m in self._model_flat if s in m.lower()]

    def _model_page_lines(self) -> int:
        """当前模型面板翻页窗口内的条目行数 (不含 4 行面板 chrome)。

        分组模式: 每个有可见条目的组贡献 1 行组标题 + 可见条目数;
        搜索/平铺模式: 可见条目数。
        """
        items = self._visible_model_items()
        if not items:
            return 0
        page_start = self._model_scroll
        page_end = min(page_start + _MODEL_PAGE, len(items))
        if not self._model_search and self._model_groups:
            count = 0
            for gi, g in enumerate(self._model_groups):
                gstart = self._model_group_start[gi]
                gend = gstart + len(g["items"])
                vis_start = max(page_start, gstart)
                vis_end = min(page_end, gend)
                if vis_start < vis_end:
                    count += 1 + (vis_end - vis_start)
            return count
        return page_end - page_start

    # ── fleet 智能体视图面板 (2026-10-17 落地) — 数据面: bus 单例 + fleet_view 纯函数渲染 ──

    def _fleet_default_area(self) -> str:
        """空参打开时的默认区 — 有子代理卡看子代理, 只有编排卡看编排, 否则主代理。

        口径与执行期覆盖层 `fleet_live._default_area` 一致 (同一个"用户最想看什么"判断)。
        """
        from cli import fleet_view as _fv
        try:
            if _fv.sub_cards(self._fleet_bus):
                return "sub"
            if _fv.orch_cards(self._fleet_bus):
                return "orch"
        except Exception:
            pass
        return "main"

    def _open_fleet_view(self, area: str = "") -> bool:
        """打开 fleet 面板 — 渲染一次并缓存 lines, 同步高度。返回是否成功 (bus 未通电 → False)。"""
        if self._fleet_bus is None:
            return False
        self._fleet_area = area or self._fleet_default_area()
        self._show_fleet_view = True
        self._fleet_fp = self._fleet_fingerprint()
        self._render_fleet_panel()
        self._sync_panel_height()
        return True

    def _render_fleet_panel(self) -> list:
        """渲染当前 fleet 区 (main/sub/orch) 的样式段行 → _fleet_lines, 返回同一对象。

        与 fleet_live 同数据面 (bus 快照 + fleet_view.render(mode)), 纯读不 publish。
        """
        from cli import fleet_view as _fv
        lines = _fv.render(self._fleet_area, self._fleet_bus,
                           cursor=self._fleet_cursor,
                           expanded_sid=self._fleet_expanded,
                           mode=getattr(self._fleet_state, "mode", "chat") or "chat")
        # 2026-10-18 P2 状态栏去重: render_main 不再内置状态行 (覆盖层 _redraw
        # fixed 行统一出) — 面板侧补同一行, "思考/工具/成功失败/子代理" 不回退。
        try:
            from core.multi_agent_v2.agents.subagent.events import (
                status_line, MAIN_AGENT_SID)
            _sb = status_line(self._fleet_bus, MAIN_AGENT_SID)
            if _sb:
                lines.append([("class:fleet_dim", _sb)])
        except Exception:
            pass
        self._fleet_lines = lines
        return lines

    # ── 思考面板 (P2) ──────────────────────────────────────────────────

    # ── btw 右侧小窗 (2026-11-17) ─────────────────────────────────────────
    # 交互: 敲 /btw 出 (toggle on), 再敲 /btw 消失 (toggle off); 不敲不显,
    # 会话初始 _show_btw_sidebar=False → 纯 HSplit, 与老布局逐字等价。
    # 侧栏是纯显示层: 渲染只读 _btw_lines 快照 (不查库不读盘不跑子进程),
    # 主任务照常跑在左侧日志区 — 两边同时可见互不遮挡。

    def toggle_btw_sidebar(self, question: str = "") -> bool:
        """/btw 命令入口: 切换右侧小窗显隐。

        question 非空 → 开侧栏并把问题填进输入暂存 (用户接着打字/直接发);
        question 空 → 纯切换 (开着的关, 关着的开)。
        返回开侧栏后是否为"开"态。
        """
        if question:
            self._show_btw_sidebar = True
            self._btw_input = question
            self._btw_q = question
            self._btw_a = ""
            self._btw_exec = ""
        else:
            self._show_btw_sidebar = not self._show_btw_sidebar
            if not self._show_btw_sidebar:
                self._btw_input = ""
                self._btw_exec = ""
        self._rebuild_layout()
        self._invalidate()
        return self._show_btw_sidebar

    def btw_sidebar_visible(self) -> bool:
        return self._show_btw_sidebar

    def set_btw_answer(self, question: str, answer: str) -> None:
        """LLM 直答/执行结果回填侧栏 (主任务/worker 线程调, 只读快照刷新)。

        旧结果不盖新问题: question 与当前 _btw_q 不一致 (用户已问新插话) → 直接丢弃。
        """
        if question and self._btw_q and question != self._btw_q:
            return
        self._btw_q = question or self._btw_q
        self._btw_a = answer or ""
        self._btw_input = ""
        self._btw_exec = ""
        self._invalidate()

    def set_btw_exec(self, question: str, task_desc: str) -> None:
        """执行型 btw: 侧栏显示「⏳ 执行中」占位 (纯内存状态, 主任务不阻塞)。

        与 set_btw_answer 同款旧结果守卫: 不是当前问题就不刷。
        """
        if question and self._btw_q and question != self._btw_q:
            return
        self._btw_exec = (task_desc or "").strip()
        self._invalidate()

    def fire_btw_answer(self, question: str) -> bool:
        """把 btw 分流/直答/执行整条流水丢上事件循环 (worker 线程调, 不阻塞调用方)。

        命令 handler 在 worker 线程被 offload 调起时, 执行型 btw 要跑几分钟 —
        不能在 worker 线程同步等 (旧 _run_coro 60s 有界等待会把执行型卡死),
        整条流水 fire-and-forget 丢事件循环, 结果经 set_btw_answer 回流。
        成功返回 True (调用方不再同步直答); 无活事件循环 → False (回落同步直答)。
        """
        loop = self._loop
        if loop is None or loop.is_closed():
            return False
        if self.on_loop_thread():
            asyncio.ensure_future(self._btw_fetch_answer(question))
        else:
            # 不在 loop 线程 (worker 线程): create_task 必须在 loop 线程调,
            # call_soon_threadsafe 把调度动作本身丢过去, 回调里再 create。
            loop.call_soon_threadsafe(
                lambda: asyncio.ensure_future(self._btw_fetch_answer(question)))
        return True

    async def _btw_fetch_answer(self, question: str) -> None:
        """btw 单一入口: 分流 → 进度直答/普通直答/执行型, 回流侧栏（不阻塞 TUI）。

        在 _accept_line 的 sync 按键 handler 里调用 asyncio.ensure_future,
        结果回来通过 set_btw_answer 刷新侧栏; 失败时保持占位。
        进度类 («执行得怎么样了/进度如何», 2026-12-17) 走 _answer_progress_btw:
        上下文换成结构化进度档案 (原任务+进度快照+结构化状态), 单轮无工具直答,
        回顾从开工到现在的全程而非只报最近一轮。
        执行型走 _execute_btw (**独立 agent 会话**: run_react 直调, 非子代理通道,
        会话身份 `btw_<8hex>` 新建 — 历史记忆天然隔离, 跑完不续主会话;
        归属挂主会话 sid; 主会话流程/队列/渲染路径零占用), 起跑先置「⏳ 执行中」态。
        注意: 执行通道**默认开** (2026-11-18 用户拍板「全部都开通」→「它永远不是
        子代理」), 仅 XIAOLEI_BTW_EXEC=0 回滚关闭, 关闭后 _triage_btw 一律判 direct。
        """
        from cli.handlers.btw_handler import (
            _triage_btw, _answer_btw, _execute_btw, _answer_progress_btw,
        )
        try:
            verdict = await _triage_btw(self.cli, question)
        except Exception:
            verdict = {"mode": "direct"}
        if verdict.get("mode") == "progress":
            # 进度类 (2026-12-17): 结构化进度档案直答, 回顾全程; 单轮无工具,
            # 不派独立会话、不走子代理通道。
            try:
                answer = await _answer_progress_btw(self.cli, question)
            except Exception:
                answer = ""
        elif verdict.get("mode") == "execute":
            task_desc = str(verdict.get("task") or question).strip()
            self.set_btw_exec(question, task_desc)
            try:
                answer = await _execute_btw(self.cli, question, task_desc)
            except Exception as e:
                answer = f"(btw 执行出错: {e})"
        else:
            try:
                answer = await _answer_btw(self.cli, question)
            except Exception:
                answer = ""
        self.set_btw_answer(question, answer)

    def btw_sidebar_lines(self, width: int, height: int) -> list:
        """btw 侧栏渲染行 (LinesControl 按 宽度/高度 渲染)。纯内存快照。

        整高带框面板 (2026-11-18 用户现场「占那么一小块、显示的字又不全」):
          ╭─ ◇ btw 插话 ─────────────╮
          │ Q: 问题 (CJK 换行, 不截断)   │
          │ 答案行 (换行, 不截半字)       │
          │ (等待回答…)              │
          │ ...空白填充至整高...      │
          ╰─ 再敲 /btw 收起 ────────╯
        - 高度取布局分配的**全高**: 内容不足填空白, 边框画满 (旧实现无边框只贴顶
          几行, 窗口撑满也看着像一小块, 用户以为「高度修复没生效」);
        - 内容走 `_wrap_disp` 显示宽度换行 (全角字任意位可断, 与 fleet_view 同口径),
          不再硬截断 (旧实现每行切到 width-4, 长答案/长问题尾部直接丢字);
        - 换行后超出内框高度 → 尾锚定 + `↑ N 行未显示` 标记 (最新内容最重要),
          总行数恒 = height, 不撕裂布局。

        返回 List[List[(style, text)]] (FormattedText): 每行是 (style, text) 元组列表。
        必须返回格式化文本，不能返回裸字符串：prompt_toolkit 的
        fragment_list_to_text 会对每行按字符迭代并执行 item[1]，单字符串会抛
        IndexError (string index out of range) → 整个 TUI 进入"Press ENTER to continue…"
        崩溃屏死循环。
        """
        from cli.tui_chrome import C_RULE, C_LABEL, C_VALUE, C_DIM, C_ASK, C_TITLE

        width = max(10, int(width))
        height = max(4, int(height))
        inner_w = width - 4                      # │_内容_│ 内容列宽

        # ── 内容行 (Q / 答案 / 输入暂存) → 显示宽度换行, 零截断 ──
        content: List[tuple] = []                # [(style, text)]
        if self._btw_q or self._btw_a:
            if self._btw_q:
                content.append((C_LABEL, f"Q: {self._btw_q}"))
            if self._btw_a:
                for ln in self._btw_a.split("\n"):
                    content.append((C_VALUE, ln))
            elif self._btw_exec:
                # 执行型 btw: 子代理在跑 (答案未回流前), 占位换成「执行中 + 任务首行」
                content.append((C_DIM, f"⏳ 执行中: {self._btw_exec.splitlines()[0][:80]}…"))
            else:
                content.append((C_DIM, "(等待回答…)"))
            # 输入暂存只在不同于 Q 时另显 (/btw <问题> 后 _btw_input == _btw_q, 两行重复浪费行高)
            if self._btw_input and self._btw_input != self._btw_q:
                content.append((C_ASK, "✎ " + self._btw_input))
        else:
            content.append((C_DIM, "(空) 在输入行打字"))
            if self._btw_input:
                content.append((C_ASK, "✎ " + self._btw_input))

        wrapped: List[tuple] = []
        for style, text in content:
            wrapped.extend((style, ln) for ln in _wrap_disp(text, inner_w))

        avail = max(1, height - 2)              # 框内行数
        if len(wrapped) > avail:
            keep = max(1, avail - 1)            # 留 1 行给「N 行未显示」标记
            hidden = len(wrapped) - keep
            wrapped = wrapped[-keep:]
            wrapped.insert(0, (C_DIM, f"↑ {hidden} 行未显示"))
        while len(wrapped) < avail:
            wrapped.append((C_DIM, ""))

        def _pad(s: str) -> str:
            return s + " " * max(0, inner_w - _disp_width(s))

        def _frame(head: str, head_style: str, tail: str, tail_style: str,
                   top: bool) -> list:
            corner_open = "╭─ " if top else "╰─ "
            corner_close = "╮" if top else "╯"
            fill = max(0, inner_w - _disp_width(head) - _disp_width(tail))
            row = [(C_RULE, corner_open)]
            if head:
                row.append((head_style, head))
            if tail:
                row.append((tail_style, tail))
            row.append((C_RULE, "─" * fill + corner_close))
            return row

        lines = [_frame("◇ btw 插话", C_TITLE, "", C_RULE, top=True)]
        for style, text in wrapped:
            lines.append([(C_RULE, "│ "), (style, _pad(text)), (C_RULE, " │")])
        lines.append(_frame("", C_RULE, "再敲 /btw 收起", C_DIM, top=False))
        return lines

    # ── 持久化会话侧栏 / 左栏 (2026-11-19 Phase 1 骨架) ──────────────────────
    # 对标 Claude Code 的常驻 session 侧边栏: /switch panel 开 → 左列会话列表
    # 常驻不消失 (切会话/滚日志都不影响), 点击行排 /switch <sid>; 窄终端 (<100 列)
    # 自动拒开回落 picker。渲染期纯内存快照 (_session_rows, handler 层灌)。

    _SESSION_SIDEBAR_MIN_COLS = 100   # 窄终端阈值: 低于它拒开侧栏 (单列回落)

    def _session_sidebar_term_w(self) -> int:
        return shutil.get_terminal_size((80, 24)).columns

    def toggle_session_sidebar(self, term_w: Optional[int] = None) -> bool:
        """/switch panel 入口: 切换持久会话侧栏 (左栏) 显隐。

        返回操作后是否为「开」态。窄终端 (<_SESSION_SIDEBAR_MIN_COLS 列) 拒开
        (单列回落, 调用方回落 picker); 关永远放行。term_w 显式传 = 测试口径。
        """
        if self._show_session_sidebar:
            self._show_session_sidebar = False
            self._session_click_sids = []
        else:
            w = int(term_w) if term_w is not None else self._session_sidebar_term_w()
            self._show_session_sidebar = w >= self._SESSION_SIDEBAR_MIN_COLS
        self._rebuild_layout()
        self._invalidate()
        return self._show_session_sidebar

    def session_sidebar_visible(self) -> bool:
        return self._show_session_sidebar

    def open_session_sidebar(self, rows, active_sid: str = "",
                             term_w: Optional[int] = None) -> bool:
        """开会话侧栏 + 刷新快照; 窄终端开不了 → 返回 False (调用方回落 picker)。

        rows: [{"sid": ..., "line": ..., "active": bool}] — handler 层用
        session_overview + _overview_row_parts 格式化 (与 picker 同口径);
        渲染期只读这份快照 (纯内存, 不查库不读盘)。
        """
        w = int(term_w) if term_w is not None else self._session_sidebar_term_w()
        if w < self._SESSION_SIDEBAR_MIN_COLS:
            return False
        self._session_rows = [
            {"sid": str(r.get("sid", "")), "line": str(r.get("line", "")),
             "active": bool(r.get("active", False)),
             "role": str(r.get("role", "")), "ts": str(r.get("ts", ""))}
            for r in (rows or [])
        ]
        self._session_active_sid = str(active_sid or "")
        self._show_session_sidebar = True
        self._rebuild_layout()
        self._invalidate()
        return True

    def refresh_session_sidebar_active(self, active_sid: str) -> None:
        """会话切换成功后刷高亮行 (纯内存, 不重建布局不读盘)。"""
        self._session_active_sid = str(active_sid or "")
        for r in self._session_rows:
            r["active"] = (r["sid"] == self._session_active_sid)
        self._invalidate()

    def update_session_sidebar_live(self, rows, active_sid: str = "") -> None:
        """侧栏数据 live 刷新 (Phase 2, 2026-11-19) — 供 SessionSidebarCollector
        后台线程每 3s 调: 期间新开会话/新轮次 ≤1 个周期内进栏, 不等下次敲命令。

        线程安全红线 (ChromeCollector 同口径): **只更新纯内存快照 + invalidate,
        不做 _rebuild_layout** — 布局树变更只许发生在命令行 (开/关栏的
        open_session_sidebar / toggle_session_sidebar); live 刷新时侧栏的显隐
        状态不变, 布局不动。侧栏关闭态只更新快照不 invalidate (下次开栏
        open() 灌的本来就是新数据)。invalidate 走 prompt_toolkit 线程外
        安全通道 (Application.invalidate, try/except 兜底)。
        """
        self._session_rows = [
            {"sid": str(r.get("sid", "")), "line": str(r.get("line", "")),
             "active": bool(r.get("active", False)),
             "role": str(r.get("role", "")), "ts": str(r.get("ts", ""))}
            for r in (rows or [])
        ]
        self._session_active_sid = str(active_sid or "")
        if self._show_session_sidebar:
            self._invalidate()

    def reset_log_view(self) -> None:
        """日志区替换视图 (C11 全量历史铺屏 /switch, 2026-11-19 Phase 3):
        清日志缓冲 + 归零上翻 (跳底)。

        语义是**替换**不是追加: 切会话后日志区只留新会话的历史, 旧会话日志
        全部让位; 先铺全量历史再清会把新历史堆在旧日志尾部 (日志变长, 且用户
        正上翻时 `_on_log_changed` 锚定 scroll_back, 新历史滚不回来 — 归零后
        `scroll_back=0` 即 follow(), 钉住最新, 后续 append 自动贴底)。
        `LogBuffer.clear()` 自带锁 + `_notify(0)` 触发重绘, 这里是幂等的组合口。
        非全屏模式无控件/缓冲 → no-op; 任何异常吞掉 — 命令层调用方 fire-and-forget。
        """
        try:
            buf = self._log_buffer
            if buf is not None:
                buf.clear()
            ctl = self._log_control
            if ctl is not None:
                ctl.scroll_back = 0
            self._invalidate()
        except Exception:
            pass

    def session_sidebar_lines(self, width: int, height: int) -> list:
        """会话侧栏 (左栏) 渲染行 (LinesControl 按 宽度/高度 渲染)。纯内存快照。

          ╭─ ◇ 会话 ───────────────────────╮
          │ ● aaaa00 你│ 写个快排            │
          │ ○ aaaa01 助手│ 已交付 qsort.py   │
          │ ...空白填充至整高...          │
          ╰─ 点行切换 · /switch panel 收起 ╯
        - 行由 handler 层灌好 (cleaned JSONL 最新对话条目, 带 role/ts),
          渲染期不查库/读盘/跑子进程 (TUI 渲染红线);
        - 非当前行按 role 上色: user=cyan / assistant=green / tool=yellow,
          与 C11 /switch 历史铺屏的 ANSI 色对齐; 当前行强制 C_ASK accent。
        - 每条数据行按内宽 _ellipsize_disp 截断 (不折行, 一条 = 一行, 点击映射 1:1);
        - 头锚定 (最新在上): 条目超内框高 → 保留前 N 条 + 「↓ N 条以下」标记行;
        - _session_click_sids = 渲染期快照 (与数据行 index 对齐, 与 sids_for_range
          同口径 — 免疫 deque 溢出/陈旧数据漂移), 标记行与空白行 sid="" (点击 no-op)。

        返回 List[List[(style, text)]] (FormattedText); 裸字符串会让
        fragment_list_to_text 抛 IndexError 进崩溃屏死循环 (btw 侧栏同款红线)。
        """
        from cli.tui_chrome import C_RULE, C_DIM, C_ASK, C_VALUE, C_TITLE

        # Role colors — 与 cli/handlers/session_handler.py C11 的 ANSI 色对齐
        # (user=cyan 36, assistant=green 32, tool=yellow 33)。
        _ROLE_STYLE = {"user": "fg:#06b6d4", "assistant": "fg:#22c55e", "tool": "fg:#eab308"}

        width = max(12, int(width))
        height = max(4, int(height))
        inner_w = width - 4                      # │_内容_│ 内容列宽

        rows = self._session_rows or []
        avail = max(1, height - 2)               # 框内行数
        shown = rows[:avail]
        overflow = len(rows) - len(shown)
        if overflow > 0:
            shown = shown[:max(1, avail - 1)]    # 留 1 行给「N 条以下」标记
            overflow = len(rows) - len(shown)
        self._session_click_sids = [r["sid"] for r in shown] + ([""] if overflow > 0 else [])

        data: List[tuple] = []
        for r in shown:
            is_active = r["active"] or r["sid"] == self._session_active_sid
            role = str(r.get("role", ""))
            style = C_ASK if is_active else _ROLE_STYLE.get(role, C_VALUE)
            data.append((style, _ellipsize_disp(r.get("line", ""), inner_w)))
        if not data:
            data.append((C_DIM, "(无会话)"))
        if overflow > 0:
            data.append((C_DIM, f"↓ {overflow} 条以下"))
        while len(data) < avail:
            data.append((C_DIM, ""))

        def _pad(s: str) -> str:
            return s + " " * max(0, inner_w - _disp_width(s))

        head = "◇ 会话"
        fill = max(0, inner_w - _disp_width(head))
        out: List[list] = [[(C_RULE, "╭─ "), (C_TITLE, head),
                            (C_RULE, "─" * fill + "╮")]]
        for style, text in data:
            out.append([(C_RULE, "│ "), (style, _pad(text)), (C_RULE, " │")])
        # 尾注比内框还宽时 (窄栏 < 32 列) 必须截断, 否则该行显示宽度 > 分配宽度,
        # prompt_toolkit 按最长行撑列 → 整屏错位.
        tail = _ellipsize_disp("点行切换 · /switch panel 收起", inner_w)
        tfill = max(0, inner_w - _disp_width(tail))
        out.append([(C_RULE, "╰─ "), (C_DIM, tail), (C_RULE, "─" * tfill + "╯")])
        return out

    def _wire_session_sidebar_mouse(self) -> None:
        """会话侧栏点击行 → 排 /switch <sid> (命令层排队; 滚轮照旧落日志)。

        与 _install_mouse_scroll 同通道: SGR 点击事件按光标所在格子派发,
        行号是 Window 包装器换算好的「控件内行号」。行→sid 用渲染期快照
        _session_click_sids (见 session_sidebar_lines); 标记行/空白行 sid="" no-op。
        幂等: 重复调用不双重包 handler (滚轮会被处理两次)。
        """
        if self._session_mouse_wired or self._session_window is None:
            return
        from prompt_toolkit.mouse_events import MouseEventType
        sc = self._session_window.content
        base = sc.mouse_handler      # _install_mouse_scroll 装的通用 wrapper (滚轮→日志)

        def _handle(event, _base=base):
            kind = getattr(event, "event_type", None)
            if kind in (MouseEventType.MOUSE_UP, MouseEventType.MOUSE_DOWN):
                y = getattr(getattr(event, "position", None), "y", -1)
                try:
                    idx = int(y) - 1      # 0 = 顶框行, 1.. = 数据行
                except (TypeError, ValueError):
                    return NotImplemented
                sids = self._session_click_sids
                if 0 <= idx < len(sids) and sids[idx]:
                    self._submit_line(f"/switch {sids[idx]}")
                    return None
                return NotImplemented
            return _base(event)

        try:
            sc.mouse_handler = _handle
            self._session_mouse_wired = True
        except Exception:
            pass

    def _render_thinking_panel(self) -> list:
        """渲染思考面板 — 纯显示层，读 thinking_engine + trace 的内存状态。

        展示:
          - 思考模式开关状态 (/think 命令控制)
          - 当前迭代轮次 / 阶段栈 / 计划步骤 (来自 trace)
        不查库、不跑子进程、不 publish。
        """
        lines = []
        try:
            from cli.thinking_engine import get_thinking_engine
            engine = get_thinking_engine()
            enabled = engine.is_enabled()
        except Exception:
            enabled = False

        # 标题
        lines.append([("class:panel_title", "💭 思考面板")])
        lines.append([("class:panel_rule", "─" * 40)])
        # 模式状态
        mode_seg = [("class:cmd_selected" if enabled else "class:cmd_desc",
                     f"思考模式: {'ON' if enabled else 'OFF'}" )]
        lines.append(mode_seg)
        lines.append([("class:panel_hint", "ctrl+y 开关 · /think 命令同步")])

        # trace 数据 (私有属性，直接读 — 同一项目内可用)
        try:
            from cli.thinking_trace import get_trace
            trace = get_trace()
            if trace.enabled:
                iteration = getattr(trace, "_iteration", 0)
                lines.append([("class:cmd_desc", f"当前迭代: #{iteration}")])
                phase_stack = getattr(trace, "_phase_stack", [])
                if phase_stack:
                    lines.append([("class:cmd_desc", f"当前阶段: {' → '.join(phase_stack[-3:])}")])
                plan = getattr(trace, "_plan", [])
                if plan:
                    lines.append([("class:panel_title", "计划:")])
                    for step in plan[:5]:
                        lines.append([("class:cmd_desc", f"  {step}")])
        except Exception:
            pass

        lines.append([("class:panel_hint", "ESC 收起面板")])
        return lines

    # ── 任务清单面板 (2026-12-04, Ctrl/Cmd+T) ──────────────────────────────

    def _render_todo_panel(self) -> list:
        """渲染任务清单面板 — 纯只读显示层, 数据源与底栏 X/Y 同款 (load_todos)。

        对标 CodeBuddy 的 ☑/□ 清单: 按 write_todos 写入顺序展示全部条目,
        未完成项高亮 (□/⏳/✗), 已完成项置灰 (☑), 标题给出 X/Y 进度。
        不查库、不跑子进程、不 publish。
        P1/§4.5 2026-12-05: 计数口径单一来源 (todo_store, 与回执同款);
        执行中新增项 (origin=discovered) 带「+」标注, 标题附「基线 N · 新增 M」
        双计数 —— 用户一眼分清哪些是原计划、哪些是执行中冒出来的。
        """
        from cli.tui_chrome import load_todos, todo_is_done
        from core.multi_agent_v2.tools import todo_store

        sid = str(getattr(self.cli, "session_id", "") or "")
        todos = load_todos(sid)
        done, total = todo_store.count_progress(todos)
        disc_n = sum(1 for t in todos if t.get("origin") == "discovered")

        lines: list = []
        _head = f"☑ 任务清单 ({done}/{total} 完成)"
        if disc_n:
            _head += f" · 基线 {total - disc_n} · 新增 {disc_n}"
        lines.append([("class:panel_title", _head)])
        lines.append([("class:panel_rule", "─" * 32)])
        if not todos:
            lines.append([("class:panel_hint", "当前会话还没有 write_todos 计划")])
        else:
            # 上限 16 条, 防止把上方日志区挤没 (其余条数在脚注提示)
            shown = todos[:16]
            for t in shown:
                status = t["status"]
                if todo_is_done(status):
                    mark, style = "☑", "class:cmd_desc"        # 完成 → 置灰
                elif status in ("in_progress", "running"):
                    mark, style = "⏳", "class:cmd_selected"   # 进行中 → 反白
                elif status == "failed":
                    mark, style = "✗", "class:ask"            # 失败 → 青色
                else:
                    mark, style = "□", "class:model_current"  # 未完成 → 高亮
                content = t["content"] or "(空)"
                _tag = " +" if t.get("origin") == "discovered" else ""
                # 打叉项必须显示原因（2026-12-05：打叉讲清为什么）
                if status == "failed" and str(t.get("reason") or "").strip():
                    content = f"{content} —— {str(t.get('reason') or '').strip()}"
                lines.append([(style, f" {mark}{_tag} {content}")])
            if total > len(shown):
                lines.append([("class:panel_hint", f"… 还有 {total - len(shown)} 条")])
        lines.append([("class:panel_hint", "ctrl+t 收起 · ESC 收起")])
        return lines

    def _fleet_step_area(self, delta: int) -> None:
        """←→/tab 循环: main→sub→orch→main (语义收编进 cli/fleet_state.cycle_area)。"""
        from cli import fleet_state as _fts
        _fts.cycle_area(self._fleet_state, delta)
        self._show_fleet_view = True
        self._render_fleet_panel()
        self._sync_panel_height()

    def _fleet_jump_area(self, area: str) -> None:
        """1/2/3 跳区 (main/sub/orch), 清展开 (语义收编进 fleet_state.jump_area)。"""
        from cli import fleet_state as _fts
        _fts.jump_area(self._fleet_state, area)
        self._show_fleet_view = True
        self._render_fleet_panel()
        self._sync_panel_height()

    def _fleet_move(self, delta: int) -> None:
        """↑↓/jk 选卡 — 仅 sub 区有效 (语义收编进 fleet_state.move_cursor)。"""
        from cli import fleet_state as _fts
        if _fts.move_cursor(self._fleet_state, delta, len(self._fleet_sub_sids())):
            self._render_fleet_panel()
            self._sync_panel_height()

    def _fleet_enter(self) -> None:
        """ENTER — sub 区选中卡 → **看**（聚焦窗口，只读、零排队、零副作用）。

        **2026-10-30 修**：「看」不再依赖"有没有命令在跑"。

        旧判据（错）:
            `if self._dispatch_running(): _enter_view_focus(sid)
             else: _submit_line("/agent enter " + sid)`
        后果：空闲态按 ⏎ 走 else → 排队 → 切子会话 → 弹出旧 fleet_live 对话视图
        （用户截图：`⏎` 进去看到的是「按智能体分段」，底栏 `Model: agnes-2.5-flash`），
        新加的聚焦窗口根本没机会显示。

        新语义（与"切"彻底解耦）:
          - ⏎ = **看**：换日志区数据源到该子代理实时窗口，主时间线照常记，
            esc 回主时间线，一行不丢。不切 session、不写库、不打断 dispatch。
          - 要"切进会话"（带上下文续接）→ 走底栏 `⛨ sub` 的 `/agent enter` 通道，
            两条路各管各的，互不抢。
        """
        from cli import fleet_state as _fts
        sids = self._fleet_sub_sids()
        if (getattr(self._fleet_state, "area", "") == "sub" and sids
                and 0 <= int(getattr(self._fleet_state, "cursor", 0)) < len(sids)):
            sid = sids[int(getattr(self._fleet_state, "cursor", 0))]
            self._show_fleet_view = False
            self._sync_panel_height()
            self._enter_view_focus(sid)          # ⏎ 永远"看"; "切"留给 ⛨ sub 通道
            return
        # 非 sub 区按 ⏎ = 回主区 (本地, 不排队, 不切 session)
        if getattr(self._fleet_state, "area", "") != "main":
            _fts.jump_area(self._fleet_state, "main")
            self._render_fleet_panel()
            self._sync_panel_height()
            return
        if _fts.expand_toggle(self._fleet_state, sids):
            self._render_fleet_panel()
            self._sync_panel_height()

    # ── 执行期「看子代理」窗口 (显示层聚焦, 2026-10-30) ──────────────

    def _dispatch_running(self) -> bool:
        """当前是否有一条命令正在执行 (面板 ⏎ 分流的唯一判据)。

        2026-11-17 修复: 旧判据只看 `_dispatch_task is not None` — 一旦某条
        handler 异常退出路径没清掉 (残留非 None 的 task), 后续所有 ENTER 提交
        都被当"执行期排队"处理 → 死锁 (用户现场: 能打字但发不出消息, 底栏显示
        "就绪" 因为 spinner 信号源跟 _dispatch_task 不同)。
        现判据: task 非 None **且未 done** 才算"正在跑"。done 的残留 task 直接
        放行 ENTER (不排队), 消除假死锁。
        """
        task = getattr(self, "_dispatch_task", None)
        if task is None:
            return False
        # task.done() 对已完成/已取消的 Task 返回 True — 残留 task 不算"正在跑"
        # 某些测试把 _dispatch_task 置为非 Task 对象，没有 done() 时视为运行中。
        if hasattr(task, "done") and task.done():
            return False
        return True

    def _ensure_focus_buffer(self):
        if self._view_focus_buf is None and self._persistent:
            from cli.tui_bridge import LogBuffer
            self._view_focus_buf = LogBuffer(max_lines=800)
        return self._view_focus_buf

    def _enter_view_focus(self, sid: str) -> bool:
        """把日志区数据源换成该子代理的窗口 (纯显示; 主时间线继续记)。"""
        buf = self._ensure_focus_buffer()
        if buf is None or self._log_control is None:
            return False
        self._view_focus_sid = str(sid or "")
        self._view_focus_fp = None
        self._refresh_view_focus(force=True)
        self._log_control.buffer = buf
        self._log_control.scroll_back = 0
        try:
            from cli import focus_view as _fv
            name = _fv.agent_name(self._fleet_bus, self._view_focus_sid)
            self.cli.view_focus = {"sid": self._view_focus_sid, "name": name,
                                   "title": _fv.focus_title(self._fleet_bus, self._view_focus_sid)}
        except Exception:
            self.cli.view_focus = {"sid": self._view_focus_sid, "name": "", "title": "⛨ 看"}
        self._invalidate()
        return True

    def _view_focus_step(self, delta: int) -> None:
        """聚焦窗口内 `[`/`]` 切上一个/下一个子代理 (2026-11-04 用户拍板「轻档」)。

        顺序 = `_fleet_sub_sids()`（面板选卡同款, `bus.agents()` 纯内存快照,
        红线: 不查库不读盘不 subprocess); 循环环绕。窗口关 / 无子代理卡 → no-op。
        内容切换走 `_enter_view_focus` (幂等): 换 sid → 重算窗口 + 底栏 + invalidate,
        **不退回主线、不排队**。当前 sid 已不在卡表 (卡片刚被摘掉) 时从边界入列。
        """
        if not self._view_focus_sid:
            return
        sids = self._fleet_sub_sids()
        if not sids:
            return
        cur = self._view_focus_sid
        try:
            i = sids.index(cur)
        except ValueError:
            i = -1 if delta > 0 else len(sids)   # 边界入列: ]→首个, [→末个
        nxt = sids[(i + delta) % len(sids)]
        if nxt != cur:
            self._enter_view_focus(nxt)

    def _exit_view_focus(self) -> bool:
        """回到主时间线 (再按 esc 才轮到 /agent exit 退会话 — 两段式)。"""
        if not self._view_focus_sid:
            return False
        self._view_focus_sid = ""
        self._view_focus_fp = None
        self.cli.view_focus = None
        if self._log_control is not None and self._log_buffer is not None:
            self._log_control.buffer = self._log_buffer
            self._log_control.scroll_back = 0
        self._invalidate()
        return True

    def _refresh_view_focus(self, force: bool = False) -> bool:
        """重渲染聚焦窗口 — **只读内存** (bus 快照 + 环形事件), 变了才重排。"""
        sid = self._view_focus_sid
        buf = self._view_focus_buf
        if not sid or buf is None or self._fleet_bus is None:
            return False
        try:
            from cli import focus_view as _fv
            fp = _fv.focus_fingerprint(self._fleet_bus, sid)
            if not force and fp == self._view_focus_fp:
                return False
            self._view_focus_fp = fp
            width = 96
            try:
                import shutil as _sh
                width = max(48, int(_sh.get_terminal_size((96, 24)).columns) - 2)
            except Exception:
                width = 96
            lines = _fv.focus_lines(self._fleet_bus, sid, width=width)
            buf.clear()
            for ln in lines:
                buf.append_line(ln)
        except Exception:
            return False
        self._invalidate()
        return True

    def _fleet_expand(self) -> None:
        """空格 — 展开/收起选中卡的最近工具流水 (原 ENTER 展开语义, 2026-10-30
        ENTER 让位给「切入会话」; 展开仍走 fleet_state.expand_toggle 公共件)。"""
        from cli import fleet_state as _fts
        if _fts.expand_toggle(self._fleet_state, self._fleet_sub_sids()):
            self._render_fleet_panel()
            self._sync_panel_height()

    def _escape_subagent_exit(self) -> bool:
        """ESC 在子代理视角（面板/模态全关）→ /agent exit 回主会话。

        返回是否触发。面板开着时 ESC 只收面板（再按一次才退视角）——
        对齐「ESC 收起 → ESC 返回」两段式手感。"""
        if self._any_panel():
            return False
        if self._ask_future is not None and not self._ask_future.done():
            return False
        if self._pick_future is not None and not self._pick_future.done():
            return False
        if not getattr(self.cli, "subagent_focus", None):
            return False
        self._submit_line("/agent exit")
        return True

    def open_fleet(self, area: str = "main") -> bool:
        """对外入口 — REPL 层 / 按键绑定调此开 fleet 面板。返回是否开成功。"""
        return self._open_fleet_view(area)

    def _fleet_fingerprint(self):
        """数据面指纹 — 只走公共 API (agents/stats/drain_recent), 不碰 bus 私有 deque。

        为什么不直接订阅 bus: `AgentEventBus.reset()` 会清空订阅者 (events.py 契约),
        而每个新会话开头都会 reset —— 启动时订阅好的回调跑到一半就静默失效, 面板
        又变回"按键才刷新"。轮询指纹反而没有这个坑。
        """
        bus = self._fleet_bus
        if bus is None:
            return None
        cards = bus.agents()
        stats = bus.stats()
        recent = bus.drain_recent(1)
        last = (round(float(recent[-1].ts), 3), str(recent[-1].kind)) if recent else (0.0, "")
        return (
            tuple(
                (c.get("sid"), c.get("state"), c.get("phase"), c.get("rounds"),
                 round(float(c.get("last_ts", 0.0) or 0.0), 3), bool(c.get("error")))
                for c in cards
            ),
            tuple(
                sorted(
                    (k, v.get("tool_total"), v.get("tool_ok"), v.get("tool_fail"),
                     v.get("rounds_done"), v.get("tool_dup"))
                    for k, v in stats.items()
                )
            ),
            last,
        )

    async def _drag_follow_loop(self) -> None:
        """拖选跟手自动滚屏 (2026-12-19, 清 2026-11-08 遗留「拖选无自动滚屏」)。

        左键拖选时鼠标停在日志窗上/下边缘区 (各 2 行) → `LogControl.
        _sel_edge_follow` 记下方向; 本循环每 ~0.1s 调一次
        `drag_edge_step()` 把冻结窗口沿该方向推 `max(1, H//10)` 行, 选区
        随之伸出可视窗口 —— 解决「往上面拉只能拉到窗口头, 不会跟着鼠标
        继续拉」: 鼠标物理顶到屏幕边动不了, 窗口仍持续跟手滚; 新日志还在
        进时停在底部边缘也能持续跟住最新。

        红线不破: tick 体只读内存 (边缘标记 + 冻结起点 + 行数), 不查库
        不读盘不跑子进程; 非拖选边缘时每 tick 只是两次布尔读取, 近零开销。
        """
        import asyncio

        while not self._closed:
            await asyncio.sleep(0.1)
            ctl = self._log_control
            if ctl is None:
                continue
            try:
                if ctl.drag_edge_step():
                    self._invalidate()
            except Exception:
                continue

    async def _fleet_watch_loop(self) -> None:
        """面板开着 / 聚焦窗口开着时每 0.3s 比一次指纹, 变了才重渲染 (空闲零开销)。

        2026-10-30: 门槛从 `_show_fleet_view` 扩成 `面板 or 聚焦窗口` —— 执行期
        「看子代理」靠这条已有轮询刷新, 不新起线程/定时器。
        """
        import asyncio

        while not self._closed:
            await asyncio.sleep(0.3)
            if self._fleet_bus is None:
                continue
            # 聚焦窗口优先 (它自己比对指纹, 未变就零成本返回)
            if self._view_focus_sid:
                try:
                    self._refresh_view_focus()
                except Exception:
                    pass
                continue
            if not self._show_fleet_view:
                continue
            try:
                fp = self._fleet_fingerprint()
                if fp is None or fp == self._fleet_fp:
                    continue
                self._fleet_fp = fp
                self._render_fleet_panel()
                self._sync_panel_height()
            except Exception:
                continue

    def _fleet_sub_sids(self) -> List[str]:
        """子区卡片 sid 序列 (光标取模 / enter 展开用); 数据面异常 → 空 (不动状态)。"""
        if self._fleet_bus is None:
            return []
        try:
            from cli import fleet_view as _fv
            return [str(c.get("sid", "")) for c in _fv.sub_cards(self._fleet_bus)]
        except Exception:
            return []

    # ── 面板渲染 (返回 plain str / HTML 混合 list, 由 _panel_formatted_text 拍平) ─

    def _render_command_panel(self) -> list:
        from prompt_toolkit.formatted_text import HTML
        match = self._filter_commands(self._input_buffer.text)
        lines = [
            HTML('<panel_title> 命令 </panel_title> '
                 '<panel_hint>↑↓ 移动 · / 过滤 · ENTER 选中回填 · ESC 收起</panel_hint>'),
        ]
        # 滚动窗口: 固定 12 条可见区, 光标出窗时自动滚 (对齐 model panel 语义)
        _PAGE = 12
        if self._cmd_cursor >= len(match):
            self._cmd_cursor = 0
        start = max(0, min(self._cmd_cursor, max(0, len(match) - _PAGE)))
        shown = match[start:start + _PAGE]
        for i, cmd in enumerate(shown):
            idx = start + i
            desc = (self._help_map.get(cmd, "") or "")[:44]
            if idx == self._cmd_cursor:
                # 选中行整行反色 (含描述)
                row = f"  {cmd:<22}{' ' + desc if desc else ''}"
                lines.append(HTML(f'<cmd_selected>{self._esc(row)}</cmd_selected>'))
            elif desc:
                # 非选中行: 命令名普通色, 描述灰色右列 (对齐 OpenCode 截图 2)
                lines.append([("", f"  {cmd:<22}"), ("class:cmd_desc", f" {desc}")])
            else:
                lines.append(f"  {cmd:<22}")
        lines.append(HTML('<panel_hint>(选中回填到输入框继续打参数) ↑↓循环</panel_hint>'))
        return lines

    def _render_model_panel(self) -> list:
        from prompt_toolkit.formatted_text import HTML
        from cli.model_picker import _load_models
        _, current, _ = _load_models()
        items = self._visible_model_items()  # 搜索过滤后的展平列表, 索引 = _model_cursor
        lines = [
            HTML('<panel_title> 模型选择 </panel_title> '
                 '<panel_hint>↑↓ 移动 · 打字过滤 · ENTER 切换 · ctrl+a 添加提供商 · ESC 收起</panel_hint>'),
        ]
        if not items:
            lines.append(HTML('<panel_hint>无匹配模型</panel_hint>'))
            lines.append(HTML('<panel_hint>＋ Connect provider (生成用户插件, 重启后生效)</panel_hint>'))
            return lines

        if not self._model_search and self._model_groups:
            # 按分组渲染 (组标题橙色, 当前模型 ⭐ 高亮, 选中行反色)
            page_start = self._model_scroll
            page_end = page_start + _MODEL_PAGE
            for gi, g in enumerate(self._model_groups):
                gstart = self._model_group_start[gi]
                gend = gstart + len(g["items"])
                vis_start = max(page_start, gstart)
                vis_end = min(page_end, gend)
                if vis_start >= vis_end:
                    # 整组都不在当前翻页窗口内 — 连组标题都不画
                    continue
                lines.append(HTML(f'<model_group>{self._esc(g["title"])}</model_group>'))
                for offset in range(vis_start - gstart, vis_end - gstart):
                    idx = gstart + offset
                    m = g["items"][offset]
                    mark = "→" if idx == self._model_cursor else " "
                    extra = " ⭐" if m == current else ""
                    row = self._esc(f"  {mark} {m}{extra}")
                    if idx == self._model_cursor:
                        lines.append(HTML(f'<model_selected>{row}</model_selected>'))
                    elif m == current:
                        lines.append(HTML(f'<model_current>{row}</model_current>'))
                    else:
                        lines.append(row)
        else:
            # 搜索模式: 不显示分组标题, 平铺
            page_start = self._model_scroll
            page_end = min(page_start + _MODEL_PAGE, len(items))
            for i in range(page_start, page_end):
                m = items[i]
                mark = "→" if i == self._model_cursor else " "
                extra = " ⭐" if m == current else ""
                row = self._esc(f"  {mark} {m}{extra}")
                if i == self._model_cursor:
                    lines.append(HTML(f'<model_selected>{row}</model_selected>'))
                elif m == current:
                    lines.append(HTML(f'<model_current>{row}</model_current>'))
                else:
                    lines.append(row)

        lines.append(HTML('<panel_hint>＋ Connect provider (生成用户插件, 重启后生效)</panel_hint>'))
        return lines

    def _render_pick_panel(self) -> list:
        """通用选择器面板 (curses_radiolist / curses_single_select / curses_checklist 的 TUI 替身)。"""
        from prompt_toolkit.formatted_text import HTML
        items = self._pick_items or []
        title = self._pick_title or "选择"
        # 方块布局 (2026-11-12): 传了 descriptions 的单选面板走三段式方块;
        # 多选勾选面板与老调用方 (descriptions=None) 保持老条状逐字渲染 (红线③)。
        if self._pick_block and not self._pick_multi:
            return self._render_pick_block(HTML, items, title)
        # 2026-12-08 方案一: hint 说人话 —— 多选明确「空格勾选，不是打字输方案名」;
        # 单选保留「数字直选/上下键+回车」直觉。仅文案, 不动键位/渲染分支。
        if self._pick_multi:
            hint = ("空格勾选要的选项 → ENTER 提交（打字=自定义，不是选方案） · ESC 取消"
                    if self._pick_custom else
                    "空格勾选 → ENTER 提交 · ESC 取消")
        else:
            hint = ("↑↓ 选 · 数字直选 · ENTER 确认 · 打字=自定义 · ESC 取消"
                    if self._pick_custom else
                    "↑↓ 选 · 数字直选 · ENTER 确认 · ESC 取消")
        lines = [HTML(f'<panel_title> {self._esc(title)} </panel_title> '
                      f'<panel_hint>{hint}</panel_hint>')]
        _PAGE = 12
        if self._pick_cursor >= len(items):
            self._pick_cursor = 0
        start = max(0, min(self._pick_cursor, max(0, len(items) - _PAGE)))
        width = _term_width() - 2
        for i, item in enumerate(items[start:start + _PAGE]):
            idx = start + i
            if self._pick_multi:
                box = "[✓]" if idx in self._pick_chosen else "[ ]"
                prefix = f"  {box} "
            else:
                prefix = "  "
            # 折行后每个物理行都独立高亮/渲染, 长选项不再被终端横向裁掉。
            for row in _pick_option_rows(item, width, prefix):
                if idx == self._pick_cursor:
                    lines.append(HTML(f'<cmd_selected>{self._esc(row)}</cmd_selected>'))
                else:
                    lines.append(row)
        # 2026-12-08 方案一: 删掉开发噪音尾行「选中值回给调用方 (等同原弹窗返回值)」
        # —— 方块布局 (2026-11-12 起) 早已把它换成人类可读 hint, 老条状分支漏删,
        # 用户现场看到不知所云、加剧「显示乱」。键位说明已在上方 title 行的 hint 里,
        # 这里不再重复。
        return lines

    def _render_pick_block(self, HTML, items: list, title: str) -> list:
        """方块布局 (2026-11-12 用户拍板「独立方块」): 三段式渲染。

        ① 问题区: 整宽折行, 行数上限 _PICK_Q_CAP=4, 超出截断加 '…';
        ② 分隔线上下各一 ('─', 与底栏 chrome 同一字符);
        ③ 选项区: `N. 标签` 编号 + 同页对齐的描述, 整行超宽 ellipsize,
           选中行走 cmd_selected (底色高亮, 即「边框+底色」里用户看到的块);
        ④ 提示行: `↑↓ 移动 · 1-N 直选 · ENTER 选中 · ESC 取消`
           (替掉「选中值回给调用方」的开发噪音尾行, 老条状渲染里它原样保留)。
        位置不变: 面板槽仍在输入行上方, 高度随内容 (上限 18 行), 上方日志区自动让位。
        渲染路径纯内存现算 (chrome 红线), 宽度取终端列数, resize 天然免疫。
        """
        width = _term_width() - 2
        q_lines = _wrap_disp(title, width)
        if len(q_lines) > _PICK_Q_CAP:
            # 超出上限: 保留前 3 行 + 第 4 行截断 (行尾 '…' 提示"还有更多")
            keep = q_lines[:_PICK_Q_CAP]
            if _disp_width(keep[-1]) >= width:
                keep[-1] = keep[-1][:-1] + "…"
            else:
                keep[-1] += "…"
            q_lines = keep
        lines: list = [HTML(f'<panel_title>{self._esc(ln)}</panel_title>')
                       for ln in q_lines]
        lines.append(HTML(f'<panel_rule>{"─" * width}</panel_rule>'))
        _PAGE = 12
        if self._pick_cursor >= len(items):
            self._pick_cursor = 0
        start = max(0, min(self._pick_cursor, max(0, len(items) - _PAGE)))
        descs = self._pick_descs
        page = items[start:start + _PAGE]
        label_w = max((_disp_width(str(it)) for it in page), default=0)
        for i, item in enumerate(page):
            idx = start + i
            label = str(item)
            num = f"{idx + 1:>2}. "
            desc = str(descs[idx]) if idx < len(descs) else ""
            if desc:
                pad = " " * (label_w - _disp_width(label))
                row = f" {num}{label}{pad}  {desc}"
            else:
                row = f" {num}{label}"
            # 2026-11-22: 折行取代 ellipsize。此前超宽行被截成 "…", 长选项
            # 描述读不全; 现在每个物理行都落在终端宽度内, 所有字符可达。
            for seg in _wrap_disp(row, width):
                if idx == self._pick_cursor:
                    lines.append(HTML(f'<cmd_selected>{self._esc(seg)}</cmd_selected>'))
                else:
                    lines.append(seg)
        lines.append(HTML(f'<panel_rule>{"─" * width}</panel_rule>'))
        # 2026-12-08 方案一: 与条状分支同口径, 明确「打字=自定义」。
        if self._pick_custom:
            _hint = (f'↑↓ 选 · 1-{min(9, len(items))} 直选 · ENTER 确认 · '
                     f'打字=自定义 · ESC 取消')
        else:
            _hint = (f'↑↓ 选 · 1-{min(9, len(items))} 直选 · ENTER 确认 · ESC 取消')
        lines.append(HTML(f'<panel_hint>{_hint}</panel_hint>'))
        return lines

    # ── 导航 / 选择 ────────────────────────────────────────────────────────

    def _panel_move(self, delta: int) -> None:
        # CC 式自定义面板: j/k 没有专属绑定, 落到这里 → 转 provider 状态机
        if self._show_custom_panel:
            self._custom_key("down" if delta > 0 else "up")
            return
        if self._show_pick_panel:
            n = len(self._pick_items)
            if n:
                self._pick_cursor = (self._pick_cursor + delta) % n
                self._sync_panel_height()
            return
        if self._show_command_panel:
            match = self._filter_commands(self._input_buffer.text)
            if match:
                self._cmd_cursor = (self._cmd_cursor + delta) % len(match)
        elif self._show_model_panel:
            # 光标索引空间 = 过滤后列表 (有搜索时), 无搜索时 = _model_flat
            items = self._visible_model_items()
            if items:
                self._model_cursor = (self._model_cursor + delta) % len(items)
                # 保持光标可见 (窗口最多显示 _MODEL_PAGE 条模型), 出窗即翻页
                if self._model_cursor < self._model_scroll:
                    self._model_scroll = self._model_cursor
                elif self._model_cursor >= self._model_scroll + _MODEL_PAGE:
                    self._model_scroll = self._model_cursor - (_MODEL_PAGE - 1)
                self._sync_panel_height()

    def _panel_select(self) -> None:
        # CC 式自定义面板: ENTER 有专属绑定 (后注册胜出), 这里是兜底防线
        if self._show_custom_panel:
            self._custom_key("enter")
            return
        if self._show_pick_panel:
            typed = (self._input_buffer.text or "").strip()
            if self._pick_custom and typed:
                # 「其他」文本提交 (2026-11-15): 输入态优先 — 已打字则无论光标在哪行,
                # ENTER 都提交文本 (多选时勾选项丢弃, 按需求可接受); 面板关闭
                self._set_buffer_text("")
                self._close_pick(value=typed)
                return
            idx = self._pick_cursor
            if self._pick_multi:
                if idx == self._pick_custom_idx:
                    # 多选「其他」行 + 无输入 (2026-11-15 用户现场: 旧代码在这里
                    # 拿空勾选集 [] 直接关面板, "光标在其他行按空格再按 ENTER"
                    # 弹窗凭空消失、后续打字全丢, 像"ENTER 没反应"): 进输入态,
                    # 面板不关 — 接着打自定义选项, ENTER 提交
                    self._enter_custom_typing()
                    return
                # 多选: ENTER = 保存全部勾选项 (返回勾选索引列表)
                self._close_pick(value=sorted(self._pick_chosen))
                return
            if idx == self._pick_custom_idx:
                # 「其他」行 + 空输入: ENTER = 进输入态, **面板不关** (核心需求);
                # 前缀/底栏已切「输入」态 (✎ 前缀 + 「已输入 · ENTER 提交」), 等打字
                self._enter_custom_typing()
                return
            if 0 <= idx < len(self._pick_items):
                self._close_pick(value=idx)
            else:
                self._close_pick(cancel=True)
            return
        if self._show_command_panel:
            typed = (self._input_buffer.text or "").strip()
            head = typed.split()[0] if typed else ""
            if head and head in self._commands:
                # /goal（含 /goal add /goal status /goal stop）：白名单，不入
                # _line_queue、不排队，独立后台运行（跟 /btw 一样）。
                if typed.startswith("/goal"):
                    rest = typed[len("/goal"):].strip()
                    from cli.handlers.loop_handler import handle_add, handle_loop
                    if rest.startswith("add"):
                        asyncio.ensure_future(handle_add(SimpleNamespace(action=rest), self.cli))
                    else:
                        asyncio.ensure_future(handle_loop(
                            SimpleNamespace(action=rest, _is_loop_cmd=False), self.cli))
                    self._show_command_panel = False
                    self._panel_filled = False
                    self._set_buffer_text("")
                    self._app.invalidate()
                    return
                # 命令已敲全 (可带参数) → **一次回车直接执行**。
                # 2026-11-08 现场: 旧语义"只回填" → 输入行变成 "/plugin " 光标停后面,
                # 用户按一次回车看到"完全没反应", 得再按第二次。
                self._show_command_panel = False
                self._panel_filled = False
                self._set_buffer_text("")
                self._submit_line(typed)
                self._sync_panel_height()
                return
            match = self._filter_commands(self._input_buffer.text)
            if self._cmd_cursor < len(match):
                cmd = match[self._cmd_cursor]
                # 回填: 输入框 = 命令 + 空格, 光标停在命令后继续打参数
                self._set_buffer_text(f"{cmd} ", cursor=len(cmd) + 1)
            self._show_command_panel = False
            self._panel_filled = True   # 回填完成, 本行内 / 开头不再触发重弹
            self._sync_panel_height()
        elif self._show_model_panel:
            items = self._visible_model_items()
            target = items[self._model_cursor] if self._model_cursor < len(items) else ""
            self._show_model_panel = False
            self._panel_filled = True   # 同上
            if target:
                # 模型切换走 /model <名> (repl 统一处理 async_model_switch)
                self._set_buffer_text(f"/model {target}", cursor=len(f"/model {target}"))
            self._sync_panel_height()

    def _launch_connect_provider(self) -> None:
        """模型面板按 ctrl+a → 触发"添加提供商" (对齐 OpenCode Connect provider)。

        面板收起后把 /model add 回填到输入框, repl 统一处理
        (handle_model action="add" → _launch_add_provider 交互)。
        """
        self._show_model_panel = False
        self._sync_panel_height()
        self._set_buffer_text("/model add ", cursor=len("/model add "))

    # ── 全屏常驻模式 API (2026-10-29 对标 OpenCode: 整屏布局 + 固定输入区) ──

    @property
    def log_buffer(self):
        """输出桥写入的日志缓冲 (cli.tui_bridge 用)。"""
        return self._log_buffer

    def install_output_bridge(self) -> None:
        """接管 stdout/stderr → 日志窗口。必须在 Application 创建之后调用
        (app 的输出对象在构造时已绑定真实 stdout, 之后再换 sys.stdout 才安全)。"""
        if not self._persistent:
            return
        from cli import tui_bridge
        tui_bridge.activate(self)

    def uninstall_output_bridge(self) -> None:
        from cli import tui_bridge
        tui_bridge.deactivate()

    async def run_persistent(self) -> None:
        """常驻运行到用户退出; 提交的行走 `next_line()`。"""
        import asyncio
        if self._line_queue is None:
            self._line_queue = asyncio.Queue()
        self._loop = asyncio.get_running_loop()
        self.start_chrome()
        self.start_watchdog()          # 事件循环停摆看门狗 (输入全死现场诊断基建)
        # fleet 面板实时刷新 (仅面板开着时空转; 关闭 → 立刻退出循环)
        watcher = asyncio.ensure_future(self._fleet_watch_loop())
        # 拖选跟手自动滚屏 (2026-12-19: 非拖选边缘时近零开销空转)
        drag_follow = asyncio.ensure_future(self._drag_follow_loop())
        try:
            await self._app.run_async()
        finally:
            for _t in (watcher, drag_follow):
                _t.cancel()
            for _t in (watcher, drag_follow):
                try:
                    await _t          # 别留 pending task 到解释器退出 (会打 destroyed 警告)
                except BaseException:
                    pass
            self.stop_chrome()
            self.stop_watchdog()
            # 兜底: 异常/中断退出路径上 pt 可能没走 renderer.reset, 鼠标上报要自己关,
            # 否则后续任何 input() 提示都会被鼠标点击刷成 ^[[<..M (幂等)。
            self._disable_mouse_reporting()
            self._closed = True
            if self._line_queue is not None:
                self._line_queue.put_nowait(None)

    async def next_line(self) -> Optional[str]:
        """取一行已提交的命令 (None = 会话结束 / 用户退出)。"""
        import asyncio
        if self._line_queue is None:
            self._line_queue = asyncio.Queue()
        return await self._line_queue.get()

    def close(self) -> None:
        self._closed = True
        self.stop_chrome()
        self.stop_watchdog()
        try:
            self._app.exit()
        except Exception:
            pass

    def _submit_line(self, text: str) -> None:
        if self._line_queue is None:
            import asyncio
            self._line_queue = asyncio.Queue()
        self._line_queue.put_nowait(text)

    def set_dispatch_task(self, task) -> None:
        """登记"正在执行的那条命令"的 task — ctrl+c 打断的就是它。

        2026-10-30: 新命令开始 (task 非 None) → 自动退出「看子代理」窗口,
        否则用户敲的下一条命令输出会被聚焦窗口挡住 (以为没反应)。
        """
        if task is not None and getattr(self, "_view_focus_sid", ""):
            self._exit_view_focus()
        self._dispatch_task = task

    def on_loop_thread(self) -> bool:
        """当前是否在 TUI 事件循环线程里 (同步 input() 会死锁, 用于兜底判断)。"""
        import asyncio
        try:
            return asyncio.get_running_loop() is self._loop
        except RuntimeError:
            return False

    def request_redraw(self) -> None:
        """任意线程可调的重绘请求 (输出桥每落一行就会调)。"""
        loop = self._loop
        app = self._app

        def _do() -> None:
            try:
                app.invalidate()
            except Exception:
                pass

        try:
            if loop is not None and loop.is_running():
                loop.call_soon_threadsafe(_do)
            else:
                _do()
        except Exception:
            pass

    def note(self, text: str) -> None:
        """TUI 自己往日志里落一条系统提示行。"""
        if self._log_buffer is not None:
            self._log_buffer.append_line(text)
            self.request_redraw()

    def _cycle_tier(self, _event=None) -> None:
        """Shift+Tab 模式循环 (T0 规划模式 → T1 调试模式 → T2 自动模式), 键位回调。

        2026-11-22 用户最终口径: "把计划模式替换为规划模式。然后就是规划模式、调试模式、
        自动模式，然后又是规划模式。规划模式就是 /plan 的效果。"
        Shift+Tab 循环 confirm_tier 三档，档位名已同步为 规划/调试/自动。
        底栏只显示当前档位名 (单一标签), 不再 "think · 计划模式" 混排。

        切换只走状态机 + `poke_chrome()` 立即刷底栏, 不落日志区、不刷盘。
        2026-11-11 修: 旧实现每切一次 `self.note(...)` 往日志区落一行 → 连按堆红字。
        """
        from cli import confirm_tier
        confirm_tier.cycle()
        self.poke_chrome()
        if _event is not None:
            try:
                _event.app.invalidate()
            except Exception:
                pass

    def poke_chrome(self) -> None:
        """立即刷一次底栏数据 (切模式等键位驱动场景; /confirm 手切同走这里)。

        走 `ChromeCollector.refresh(slow=False)` — 快数据 tick 是纯内存读
        (git 子进程/标题文件等慢项只在 slow tick 跑, 不破「渲染路径只读快照」
        红线); 内容真变了采集器回调自动 invalidate, 没变不刷屏。
        非全屏模式 `self._chrome` 为 None → no-op, 任意线程可调, 失败不抛。
        """
        chrome = self._chrome
        if chrome is None:
            return
        try:
            chrome.refresh(False)
        except Exception:
            pass

    def _on_log_changed(self, appended: int) -> None:
        """新行落定: 用户正上翻历史时锚定当前视图 (不跟着跳到底)。"""
        ctl = self._log_control
        if ctl is not None and ctl.scroll_back > 0:
            ctl.scroll_back += int(appended or 0)

    def _log_page(self) -> int:
        ctl = self._log_control
        return max(1, (ctl.view_height if ctl is not None else 10) - 2)

    def _scroll_log(self, delta: int) -> None:
        if self._log_control is not None:
            self._log_control.scroll(delta)

    def _scroll_log_to_bottom(self) -> None:
        if self._log_control is not None:
            self._log_control.follow()

    async def ask(self, question: str, default: Optional[bool] = None) -> Optional[bool]:
        """TUI 确认弹窗 (2026-11-11 面板化): 「是/否」两项选择面板。

        返回 True (是) / False (否) / None (取消: ESC 或 app 关闭)。
        default 用初始光标表达 (default=False → 光标起在「否」上, 回车=否);
        旧"输入行 y/n 文本"回路退役 — 键位复用选择面板既有的
        ↑/↓/j/k/ENTER/ESC (面板导航绑定, 零新增)。非 TUI 路径
        (PromptSession y/n / Rich Prompt) 一字不动。
        """
        items = ["是", "否"]
        selected = 1 if default is False else 0
        idx = await self.pick_async(question or "确认?", items,
                                     selected=selected, cancel_value=-1)
        if idx == 0:
            return True
        if idx == 1:
            return False
        return None

    async def ask_text(self, question: str = "") -> str:
        """TUI 内联自由文本输入 (input() 的 TUI 替身)。"""
        import asyncio
        loop = asyncio.get_running_loop()
        self._ask_future = loop.create_future()
        self._ask_question = question or "输入后回车"
        self._set_buffer_text("")
        self._invalidate()
        try:
            answer = await self._ask_future
        finally:
            self._ask_future = None
            self._ask_question = ""
            self._invalidate()
        return "" if answer is None else str(answer)

    def blocking_input(self, prompt: str = "") -> str:
        """后台线程 (executor) 里的同步 input(): 把问题交给 TUI, 阻塞等回答。

        只允许非事件循环线程调用 — 循环线程里会死锁 (调用方先判断
        `on_loop_thread()`, 见 cli.tui_bridge._tui_input)。
        """
        import asyncio
        import concurrent.futures

        loop = self._loop
        if loop is None or not loop.is_running():
            raise RuntimeError("TUI 未运行")
        fut: "concurrent.futures.Future" = concurrent.futures.Future()

        async def _run() -> None:
            try:
                if prompt:
                    self.note("  " + prompt.strip())
                val = await self.ask_text(prompt)
                if not fut.done():
                    fut.set_result(val)
            except Exception as exc:  # pragma: no cover - 防御
                if not fut.done():
                    fut.set_exception(exc)

        loop.call_soon_threadsafe(lambda: asyncio.ensure_future(_run()))
        # 同上: app 关闭后不再无限等 (EOF 语义), 避免 worker 线程被焊死
        while True:
            try:
                return fut.result(timeout=0.5)
            except concurrent.futures.TimeoutError:
                if self._closed:
                    raise EOFError("全屏 TUI 已退出")
            except Exception:
                raise EOFError("全屏 TUI 输入不可用")

    # ── 通用选择器 (curses 弹框的 TUI 替身) ─────────────────────────────────

    def _open_pick(self, title: str, items: List[str], selected: int,
                   fut, multi: bool = False,
                   chosen: Optional[set] = None,
                   cancel: Optional[set] = None,
                   searchable: bool = False,
                   descriptions: Optional[List[str]] = None,
                   allow_custom: bool = False) -> None:
        self._show_command_panel = False
        self._show_model_panel = False
        self._show_fleet_view = False
        self._show_pick_panel = True
        self._pick_title = title or "选择"
        self._pick_items = list(items)
        self._pick_multi = multi
        self._pick_chosen = set(chosen or ())
        self._pick_cancel = set(cancel or ())
        # P0-2 searchable 透传 (2026-11-11): 老面板逐字等价 (红线③);
        # 过滤当前走全量列表, 活体过滤键位是后续项, 但面板必须能开 (先修危险地板)。
        self._pick_searchable = bool(searchable)
        self._pick_search = ""
        # 方块布局 (2026-11-12): 传了 descriptions → 方块渲染; None → 老条状。
        # 多选形态忽略方块 (勾选面板无描述行, 语义保持)。
        self._pick_block = descriptions is not None
        self._pick_descs = [str(d or "") for d in (descriptions or [])]
        # 「其他」行 (2026-11-15): 追加进 _pick_items 末尾 (descs 补齐等长);
        # 输入态键位由 SPACE/数字 filter 门控 + _panel_select/_escape 分支承担
        if allow_custom:
            self._pick_items.append(_PICK_CUSTOM_ROW)
            self._pick_custom = True
            self._pick_custom_idx = len(self._pick_items) - 1
            self._pick_descs.append("打字填其他 · ENTER 提交 · ESC 回列表")
        else:
            self._pick_custom = False
            self._pick_custom_idx = -1
        self._pick_custom_hint_shown = False
        self._pick_typing_hint_shown = False
        n = len(self._pick_items)
        if multi:
            self._pick_cursor = 0
        else:
            # 光标钳制在 append 之后算 n → 天然含「其他」行 (选到它 = 进输入态)
            self._pick_cursor = max(0, min(int(selected or 0), max(0, n - 1)))
        self._pick_future = fut
        # 新弹窗从顶部看起: 清掉上一次的面板内滚动偏移 (折行后内容可能较高)。
        self._panel_window.vertical_scroll = 0
        self._set_buffer_text("")
        try:
            self._layout.focus(self._input_buffer)
        except Exception:
            pass
        self._sync_panel_height()


    def _pick_visible_indices(self) -> List[int]:
        """过滤后可见项 (原始下标); 无过滤词 = 全量。

        与 curses 路径同一套 fuzzy 评分 (cli.curses_ui._filter_indices),
        导入失败时退化为子串匹配 — 两边口径尽量一致, 但**原始下标语义不变**,
        选中返回值仍指向全量列表 (红线④: 过滤只改显示, 不改语义)。
        searchable=False 时完全不过滤 (老面板逐字等价, 红线③)。
        """
        if not self._pick_searchable:
            return list(range(len(self._pick_items)))
        if not self._pick_search.strip():
            return list(range(len(self._pick_items)))
        try:
            from cli.curses_ui import _filter_indices
            labels = [str(it) for it in self._pick_items]
            return _filter_indices(labels, self._pick_search.strip())
        except Exception:
            q = self._pick_search.strip().lower()
            return [i for i, it in enumerate(self._pick_items)
                    if q in str(it).lower()]

    def _pick_jump_first_char(self) -> None:
        """P0-2 首字母跳: 从当前项起环游, 跳到下一个"首字相同"的项。

        首字 = label 第一个字符的小写 (ASCII 忽略大小写; 中文取首字)。
        无下一个同首字 → 原地不动 (只加速不改语义)。
        """
        items = self._pick_items
        if len(items) < 2:
            return
        cur = self._pick_cursor % len(items)
        head = str(items[cur])[:1].lower()
        for delta in range(1, len(items)):
            idx = (cur + delta) % len(items)
            if str(items[idx])[:1].lower() == head:
                self._pick_cursor = idx
                self._sync_panel_height()
                return

    def _pick_number_jump(self, key: str) -> None:
        """方块布局数字直选: 按 N → 光标跳第 N 项; 越界/非方块形态 no-op。

        方法内守卫与键位 filter 双保险 (测试直接调方法也不破语义):
        多选面板没有"第 N 项直选"语义 (勾选走 SPACE), 老条状面板没绑数字键。
        跳完后照旧进 _sync_panel_height (选项页翻页跟随, 与 ↑↓ 同口径)。
        """
        if not self._pick_block or self._pick_multi:
            return
        i = int(key) - 1
        if 0 <= i < len(self._pick_items):
            self._pick_cursor = i
            self._sync_panel_height()

    def _pick_toggle(self) -> None:
        """多选面板 SPACE: 切换当前行勾选 (可反复按; ENTER 时统一保存, ESC 回原选择)。"""
        i = self._pick_cursor
        if i >= len(self._pick_items):
            return
        if i == self._pick_custom_idx:
            # 「其他」行不可勾选 — 走打字输入态 (2026-11-15); 每面板一次性闪
            # 提示, 免得用户以为"勾选失灵" (静默无反馈是真实 UX 毛边)
            if not self._pick_custom_hint_shown:
                self._pick_custom_hint_shown = True
                self.flash("「其他」行不能勾选 — 直接打字填其他")
            return
        if i in self._pick_chosen:
            self._pick_chosen.discard(i)
        else:
            self._pick_chosen.add(i)

    def _enter_custom_typing(self) -> None:
        """「其他」行上、空输入时按 ENTER/确认 → 进输入态, 面板**不关** (2026-11-15)。

        画面本身没有变化 (列表还在, 只有底栏前缀变 ✎), 用户很容易以为
        "按键没反应"。首次进入闪一条一次性提示, 明说"现在直接打字即可";
        标记随 _open_pick/_close_pick 复位, 每面板只闪一次。
        """
        if not self._pick_typing_hint_shown:
            self._pick_typing_hint_shown = True
            self.flash("已进入输入态 — 直接打字填其他 · ENTER 提交 · ESC 回列表")
        self._invalidate()

    def _close_pick(self, value: Optional[int] = None, cancel: bool = False) -> None:
        fut = self._pick_future
        multi = self._pick_multi
        cancel_set = self._pick_cancel
        self._pick_future = None
        self._show_pick_panel = False
        self._pick_items = []
        self._pick_multi = False
        self._pick_chosen = set()
        self._pick_cancel = set()
        # 「其他」态复位 (2026-11-15): 与 multi 同批快照/重置, 面板关了不再带旧输入态
        self._pick_custom = False
        self._pick_custom_idx = -1
        self._pick_custom_hint_shown = False
        self._pick_typing_hint_shown = False
        self._sync_panel_height()
        if fut is not None and not fut.done():
            try:
                if cancel:
                    # ENTER 保存 → 勾选列表; ESC 取消 → 原选择 (调用方靠它打"未做改动")
                    fut.set_result(sorted(cancel_set) if multi else -1)
                elif isinstance(value, str):
                    # 「其他」文本 (仅 custom 面板产生) — 必须先于 int 分支拦截:
                    # 旧式 sorted(int(i) for i in value) 吃到 str 会逐字符迭代,
                    # int(value) 会 TypeError (2026-11-15 回归点 6)
                    fut.set_result(value)
                elif multi:
                    fut.set_result(sorted(int(i) for i in (value or ())))
                else:
                    fut.set_result(-1 if (value is None or value < 0) else int(value))
            except Exception:
                pass

    def pick_blocking(self, title: str, items: List[str], selected: int = 0,
                      cancel_value: int = -1,
                      searchable: bool = False,
                      descriptions: Optional[List[str]] = None) -> int:
        """同步选择 (供 curses 选择器在 executor 线程里调用)。取消 → cancel_value。

        2026-11-12 方块布局: `descriptions=` 传选项描述列表 (与 items 等长) →
        面板走三段式方块渲染 (问题区/编号选项带描述/提示行 + 1-9 直选键);
        不传 (None) → 逐字节老条状渲染 (红线③, curses_ui._tui_pick 等老调用方不动)。

        P0-2 (2026-11-10) searchable: select_option / curses_ui._tui_pick 会传
        `searchable=` 开"打字过滤"。此前无此参 → 调用 TypeError 被上层吞掉 →
        面板永不弹出 (危险地板被 unaskable-allow 绕过, 2026-11-11 真机实证)。
        """
        import asyncio
        import concurrent.futures

        loop = self._loop
        if loop is None or not loop.is_running():
            return cancel_value
        fut: "concurrent.futures.Future" = concurrent.futures.Future()

        def _open() -> None:
            try:
                self._open_pick(title, items, selected, fut,
                                searchable=searchable,
                                descriptions=descriptions)
            except Exception as exc:  # pragma: no cover - 防御
                if not fut.done():
                    fut.set_exception(exc)

        loop.call_soon_threadsafe(_open)
        # 有界等待: app 被关掉时 fut 永远不会 resolve, 无界阻塞会把调用方线程焊死
        while True:
            try:
                return int(fut.result(timeout=0.5))
            except concurrent.futures.TimeoutError:
                if self._closed:
                    return cancel_value
            except Exception:
                return cancel_value

    async def pick_async(self, title: str, items: List[str], selected: int = 0,
                         cancel_value: int = -1,
                         descriptions: Optional[List[str]] = None) -> int:
        """异步版通用选择器 (事件循环线程原生, pick_blocking 的循环线程孪生)。

        pick_blocking 服务 worker 线程 (call_soon_threadsafe 把面板丢上循环画);
        而 ask() / 面板化确认回路 (2026-11-11) 本身就跑在事件循环线程 —
        直接 `_open_pick` + 有界轮询 fut (0.2s), app 关闭立即返回 cancel_value。
        键位复用既有面板导航 (↑/↓/j/k/ENTER/ESC), 取消 (ESC/关闭) → cancel_value。
        2026-11-12: `descriptions=` 同 pick_blocking (方块布局透传)。
        """
        import asyncio
        import concurrent.futures

        fut: "concurrent.futures.Future" = concurrent.futures.Future()
        self._open_pick(title, list(items), selected, fut,
                        descriptions=descriptions)
        while True:
            if fut.done():
                try:
                    return int(fut.result())
                except Exception:
                    return cancel_value
            if self._closed:
                return cancel_value
            await asyncio.sleep(0.2)

    def pick_multi_blocking(self, title: str, items: List[str],
                            selected: set = frozenset(),
                            cancel_value: set = frozenset(),
                            descriptions: Optional[List[str]] = None) -> List[int]:
        """同步多选 (供 curses_checklist 在 executor 线程里调用, 2026-11-07)。

        SPACE 勾当前行 (可反复切换), ENTER 保存 → 勾选索引的排序列表;
        ESC 取消 → 排序后的 cancel_value (回原选择, 不静默清空)。
        结构与 pick_blocking 同构: 面板在循环线程开, 调用方线程有界等待。
        2026-11-12: `descriptions=` 对称透传 (多选形态忽略方块渲染, 语义不变)。
        """
        import concurrent.futures

        cancel_list = sorted(set(int(i) for i in (cancel_value or ())))
        loop = self._loop
        if loop is None or not loop.is_running():
            return cancel_list
        fut: "concurrent.futures.Future" = concurrent.futures.Future()

        def _open() -> None:
            try:
                self._open_pick(title, list(items), 0, fut,
                                multi=True, chosen=set(selected or ()),
                                cancel=set(cancel_list),
                                descriptions=descriptions)
            except Exception as exc:  # pragma: no cover - 防御
                if not fut.done():
                    fut.set_exception(exc)

        loop.call_soon_threadsafe(_open)
        while True:
            try:
                return list(fut.result(timeout=0.5))
            except concurrent.futures.TimeoutError:
                if self._closed:
                    return cancel_list
            except Exception:
                return cancel_list

    def pick_option_blocking(self, title: str, items: List[str], *,
                             selected: int = 0, multi: bool = False,
                             initial: Iterable[int] = (),
                             allow_custom: bool = False,
                             searchable: bool = False,
                             descriptions: Optional[List[str]] = None,
                             cancel_value: int = -1) -> object:
        """同步「选项面板」(2026-11-15 弹窗「其他」行 + 多选; 结构同 pick_multi_blocking)。

        四态 resolve (调用方线程有界等待, app 关闭立即回 cancel 形态不挂死):
          - multi=False → int (选中索引; 取消/关 app → cancel_value, 默认 -1)
          - multi=True  → List[int] (勾选索引排序; ESC/关 app → sorted(initial))
          - allow_custom 且输入态 ENTER → str (「其他」自定义文本; 勾选项丢弃)
        str 分支必须先于 int 判断 — pick_blocking 的 int() 强转是「其他」文本
        语义的雷 (吃 str 逐字符迭代 / TypeError), 本方法是独立入口不复用它。
        """
        import concurrent.futures

        cancel_fallback = (sorted(set(int(i) for i in initial)) if multi
                          else cancel_value)
        loop = self._loop
        if loop is None or not loop.is_running():
            return cancel_fallback
        fut: "concurrent.futures.Future" = concurrent.futures.Future()

        def _open() -> None:
            try:
                self._open_pick(title, list(items), selected, fut,
                                multi=multi,
                                chosen=set(initial or ()),
                                cancel=set(initial or ()),
                                searchable=searchable,
                                descriptions=descriptions,
                                allow_custom=allow_custom)
            except Exception as exc:  # pragma: no cover - 防御
                if not fut.done():
                    fut.set_exception(exc)

        loop.call_soon_threadsafe(_open)
        while True:
            try:
                r = fut.result(timeout=0.5)
                if isinstance(r, str):      # 「其他」文本 — 绝不能 int()
                    return r
                if isinstance(r, list):
                    return r
                return int(r)
            except concurrent.futures.TimeoutError:
                if self._closed:
                    return cancel_fallback
            except Exception:
                return cancel_fallback

    # ── CC 式自定义面板通道 (/plugin, 2026-11-08) ──────────────────────────
    # provider 契约 (鸭子类型, 实现见 cli/plugin_panel_view.py):
    #   panel.render(cursor, search) -> List[行]
    #     行 = str / (style, text) / [(style, text), ...] (与 _to_ft 同口径)
    #   panel.on_key(key, cursor, search) -> (new_cursor|None, close_value|KEPT, clear_search)
    # 全部按键/渲染逻辑在 provider; 会话侧只存 cursor + future + 缓存行。
    # 搜索词 = 输入行文本 (on_text_changed 钩子同步, 与模型面板搜索同款口径)。

    def _custom_key(self, key: str) -> None:
        """按键 → provider 状态机 (事件循环线程执行)。"""
        p = self._custom_panel
        if p is None or not self._show_custom_panel:
            return
        from cli.plugin_panel_view import KEPT
        try:
            new_cursor, close_val, clear_search = p.on_key(
                key, self._custom_cursor, self._input_buffer.text)
        except Exception:
            return
        if new_cursor is not None:
            self._custom_cursor = int(new_cursor)
        if clear_search:
            self._set_buffer_text("")
        if close_val is not KEPT:
            self._close_custom(close_val)
            return
        self._render_custom_panel()
        self._sync_panel_height()

    def _render_custom_panel(self) -> None:
        """provider 行 → _custom_lines (渲染失败兜底单行空白, 不炸事件循环)。"""
        p = self._custom_panel
        try:
            self._custom_lines = list(p.render(self._custom_cursor,
                                                self._input_buffer.text))
        except Exception:
            self._custom_lines = [""]

    def _open_custom(self, panel, fut) -> None:
        """开自定义面板 (循环线程, call_soon_threadsafe 调来)。"""
        # 互斥: 关掉其它面板/模态 (与 _open_pick 同口径)
        self._show_command_panel = False
        self._show_model_panel = False
        self._show_fleet_view = False
        self._show_pick_panel = False
        self._custom_panel = panel
        self._custom_future = fut
        self._custom_cursor = 0
        self._show_custom_panel = True
        self._render_custom_panel()
        self._set_buffer_text("")
        try:
            self._layout.focus(self._input_buffer)
        except Exception:
            pass
        self._sync_panel_height()

    def _close_custom(self, value) -> None:
        """关自定义面板, close 值交给阻塞侧调用方。"""
        self._show_custom_panel = False
        self._custom_panel = None
        self._custom_lines = []
        self._set_buffer_text("")
        fut = self._custom_future
        self._custom_future = None
        if fut is not None and not fut.done():
            fut.set_result(value)

    def custom_panel_blocking(self, panel, default=None):
        """同步阻塞等自定义面板 close 值 (供 /plugin 在 worker 线程里调, 2026-11-08)。

        结构与 pick_blocking 同构: 面板在循环线程开, 本线程 0.5s 轮询有界等待;
        app 关掉后返回 default (worker 不被焊死)。
        返回值 = provider on_key 的 close 值 (installed 保存成功 → True, ESC 原样 →
        False, 其它 tab → 布尔/None, 调用方自认)。
        """
        import concurrent.futures

        loop = self._loop
        if loop is None or not loop.is_running():
            return default
        fut: "concurrent.futures.Future" = concurrent.futures.Future()
        loop.call_soon_threadsafe(self._open_custom, panel, fut)
        while True:
            try:
                return fut.result(timeout=0.5)
            except concurrent.futures.TimeoutError:
                if self._closed:
                    return default
            except Exception:
                return default

    # ── 主入口 ────────────────────────────────────────────────────────────

    def get_input(self) -> str:
        """同步阻塞读一行 — 等价 get_styled_input() 的契约 (""=空行, EOF=退出)。

        契约 (2026-10-20 修正):
          - ENTER (无面板) → _accept_line: exit(buffer 文本); 空行 → ""
          - ENTER (面板开) → _panel_select 回填, 应用不退出
          - C-d / 输入流结束 → **抛 EOFError** (旧: return "" —— 与"空行"无法区分,
            调用方 `if not user_input: continue` 就在 EOF 上**空转烧 CPU**)
          - C-c → 返回 ""
        """
        # 一行提交完毕 → 重置重弹门, 下一行输入 / 可以重新弹面板
        self._panel_filled = False
        try:
            result = self._app.run()
        except EOFError:
            raise
        except KeyboardInterrupt:
            return ""
        if result is None:
            return ""
        if isinstance(result, str):
            return result.strip()
        return self._input_buffer.text.strip()

    async def get_input_async(self) -> str:
        """async 版本 — 在 running asyncio loop 里调用 (repl.run() 是 async)。

        直接 await run_async(), 避免同步 run() 在已有 loop 里产生的
        "coroutine never awaited" 问题。
        """
        # 一行提交完毕 → 重置重弹门, 下一行输入 / 可以重新弹面板
        self._panel_filled = False
        try:
            result = await self._app.run_async()
        except EOFError:
            # C-d / 输入流结束: 必须让上层看见 (旧: return "" → 与空行混淆 → REPL 空转)
            raise
        except KeyboardInterrupt:
            return ""
        if result is None:
            return ""
        if isinstance(result, str):
            return result.strip()
        return self._input_buffer.text.strip()
