"""共享选项弹窗 — 澄清结构化选项与裸 /orchestrate Pattern 选择共用同一条弹窗路径。

根因 (2026-10-07 P1+P2): ClarificationMiddleware 中断只回纯文本, CLI 曾只能自由文本
回显, 用户得手抄编号; 裸 /orchestrate 也只打印 2 种 Pattern 让人抄编号重敲。
本模块是唯一 select_option 入口:
  - TTY 且 curses 可用 → cli/curses_ui.curses_radiolist (对齐 cli/model_picker.py:104)
  - 非 TTY / curses 失败 → 打印编号列表 + cli.colors._console.input 读编号
契约: cancel / EOF / 非交互 → None; 返回选中项原始 label (调用方自带编号原样保留)。
架构红线: core 不得 import UI; 本文件位于 cli 层, 依赖方向仅 cli→core。
"""
import re
import sys
from typing import Any, List, Optional

from core.multi_agent_v2.agents.clarification_options import (
    PickedOption,
    parse_clarified_options,
    parse_numbered_options,
)

__all__ = ["select_option", "confirm_permission", "render_preview",
           "parse_clarified_options", "parse_numbered_options"]

PREVIEW_MAX_LINES = 12
PREVIEW_MAX_CHARS = 4000

_PERMISSION_CHOICES = [
    ("允许", "allow", "仅本次执行"),
    ("本次会话允许", "allow_session", "同类操作本会话不再问"),
    ("授权 + 输入密码", "allow_with_password", "提权命令: 输入 sudo 密码继续"),
    ("拒绝", "deny", "不执行, 零副作用"),
]

# 提权降问 (2026-11-09): 弹窗多一路「授权 + 输入密码」, 选中后跟一个 mask
# 输入框 (getpass, 终端不回显; 仿 _prompt_custom_input 的取消语义)。
_PERMISSION_PASSWORD_LABEL = "授权 + 输入密码"


async def _prompt_password_input() -> Optional[str]:
    """提权命令的 mask 密码输入 (getpass, 终端不回显)。

    TUI 会话在跑时走 TUI 文本输入 (pt_app.ask_text), 否则 getpass.getpass。
    EOF/取消/空输入 → None。
    测试替身 (没有 ask_text) → getpass 老路径, 不静默吞掉密码通道。
    """
    try:
        from cli import tui_bridge
        sess = tui_bridge.active_session()
        use_tui = sess is not None and hasattr(sess, "ask_text")
    except Exception:
        use_tui = False
    if use_tui:
        text = await sess.ask_text("  sudo 密码 (回车取消): ")
        return text if text else None
    import getpass
    try:
        text = getpass.getpass("  sudo 密码 (回车取消): ")
    except (EOFError, KeyboardInterrupt):
        return None
    return text if text else None

# T1 (2026-11-06): 权限弹窗 header 补 session 差异说明 —— 此前三态选项在
# UI 上像二选一, 用户不知道选 2 的好处 (选一次 vs 本会话免问), 结果几乎
# 永远按「允许」, allow_session 路径形同虚设。对齐 OpenCode 权限弹窗
# 「Allow for session」按钮的文案口径。
_PERMISSION_HEADER_NOTE = "选「本次会话允许」后, 同类操作本会话不再问"


def _normalize(options: Any) -> List[dict]:
    """归一化为 [{"label","description","preview"?,"action"?}] 列表; str 项只作 label, 空 label 丢弃。

    P0-1 (2026-11-10): dict 项若带 "preview" ({"kind","text"} / str) 原样保留,
    供 show_preview 路径渲染; 无 preview 键 → 老行为零变化。
    2026-11-21 (用户现场「收手仍执行」): dict 项若带 "action" (core 挂载的
    rejected/accepted) 原样保留, 供 _confirm_loop 在选中后如实产出 PickedOption.action;
    无 action 键 → 老行为零变化 (默认 accepted)。
    """
    norm: List[dict] = []
    for opt in options or []:
        if isinstance(opt, dict):
            entry = {
                "label": str(opt.get("label", "")),
                "description": str(opt.get("description") or ""),
            }
            if opt.get("preview"):
                entry["preview"] = opt["preview"]
            if opt.get("action"):
                entry["action"] = opt["action"]
            norm.append(entry)
        else:
            norm.append({"label": str(opt), "description": ""})
    return [o for o in norm if o["label"]]


def _radio_items(norm: List[dict]):
    """curses radiolist 行 — 带 description 的选项用 dim 段拼在 label 后。"""
    items = []
    for o in norm:
        if o["description"]:
            items.append([(o["label"], None), (f"  {o['description']}", "dim")])
        else:
            items.append(o["label"])
    return items




def _make_picked(o: dict, label: str = "", action: str = "",
                 original: str = "") -> PickedOption:
    """norm dict + 可能改过的 label → PickedOption (core 数据类, 零 UI)。

    action 缺省 (空串) → 读 o["action"] (core 挂载的 rejected/accepted);
    都没有 → PICK_ACTION_ACCEPTED (老调用零差异)。
    显式传入 "rejected" (reject_mode 的 r 键) / "edited" (编辑) 优先于 o["action"]。
    """
    from core.multi_agent_v2.agents.clarification_options import PICK_ACTION_ACCEPTED
    lbl = label or o["label"]
    act = action or o.get("action") or PICK_ACTION_ACCEPTED
    return PickedOption(
        label=lbl,
        description=o.get("description", ""),
        preview=o.get("preview"),
        action=act,
        original_label=original or o["label"],
    )

def _popup_description(norm: List[dict], *, extra_hint: str = "") -> str:
    """P0-2: curses 弹窗上方说明行 — 键位提示 + 带预览选项提示 (最多 3 行)。

    渲染路径只读内存快照 (norm 纯数据), 不读盘不 subprocess。
    """
    lines: List[str] = []
    if extra_hint:
        lines.append(extra_hint.strip())
    pv = [o for o in norm if o.get("preview")]
    if pv:
        lines.append(f"  带预览: {', '.join(o['label'] for o in pv[:3])}"
                     + (f" 等 {len(pv)} 项" if len(pv) > 3 else ""))
    return "\n".join(lines)


async def select_option(question: str, options, *, header: str = "",
                       show_preview: bool = True,
                       allow_custom: Optional[bool] = None,
                       searchable: bool = True,
                       edit_mode: bool = False,
                       reject_mode: bool = False,
                       multi: bool = False,
                       progress_lines: list | None = None) -> "Optional[PickedOption]":
    """弹出单选框 → 选中项原始 label; 取消/EOF/非交互 → None。

    options 接受 List[str] 或 List[{"label","description","preview"?}];
    header 为可选横幅, 会与 question 拼成弹窗标题。
    TTY 走 curses radiolist, 非 TTY/curses 失败走编号兜底。
    2026-12-20: progress_lines — 「任务进度核对」多行块 (✅已完成/❌未完成/
      ▶下一步, 契约门/验证门弹窗挂的 clarification_progress 数据渲染)。
      按渲染路径分流, 各路径零新风险:
        · 全屏 TUI: 拼进 title (面板问题区本来就限高渲染多行问题文本);
        · curses: 弹窗**前** print 到终端 (curses 初始化清屏前, 保留在滚动区);
        · 编号兜底 (非 TTY): rich 打印在 title 之前。

    P0-1 (2026-11-10):
    - show_preview=True (默认): 选中带 preview 的选项后先渲染预览再确认;
      无 preview 的选项直接返回 (老行为零变化)。
    - allow_custom=True: 列表末尾追加「自定义输入」项, 选中后开文本框;
      返回用户输入文本 (非 None 空串); 取消自定义 → 回选原列表 (curses 下
      循环回主列表, 编号兜底下直接取消)。
    P0-2 (2026-11-10):
    - searchable=True (默认): curses 路径开 `/` 过滤 (fuzzy, 与命令面板同款
      口径), 全屏 TUI 路径开"打字即过滤"。过滤只改显示顺序与可见集,
      返回的 label 原样不变 (跨期红线④: 快捷键/过滤只加速不改语义)。
      老调用传 searchable=False 回到 P0-2 前行为。
    P0-3 (2026-11-10):
    - 返回值升级为 PickedOption (有 .label / .action / .as_followup()),
      老调用 `sel = await select_option(...)` 后 `f"补充信息：{sel}"` 的
      str 拼接场景: PickedOption.__str__ 直接给 label, 零改。
      要 action 语义用 `sel.as_followup()` (edited/rejected 各有措辞)。
    - edit_mode=True: 选中项后开内联编辑框 (只改 label, 不动 preview),
      回车保存 = edited, 空输入/取消 = 回 accepted。
    - reject_mode=True: 确认回路多一个 "r 驳回" 分支 (LLM 侧换方案),
      驳回 → PickedOption(action=rejected)。
    2026-11-12 方块布局:
    - TUI 路径把选项 description 随 pick_blocking(descriptions=) 传过去,
      面板渲染三段式方块 (问题区限高 / 编号选项带描述 / 提示行 + 1-9 直选);
      老调用方 (不传 descriptions 的 pick_blocking 调用) 保持老条状逐字渲染。
    2026-11-15 「其他」自动 + 多选:
    - allow_custom 默认翻 True (不传参 = 自动带「其他」行); 系统固定弹窗
      (权限三态 / 确认 yes-no / /orchestrate Pattern) 显式传 False 零变化。
    - multi=True: 勾选 1..N 项 (TUI 走 pick_option_blocking 单面板 SPACE 勾选;
      TTY 走 curses_checklist; 非 TTY 编号输入空格分隔)。勾选 1 项 = 既有
      单条确认回路零差异; ≥2 项 = PickedOption(label="1. X; 2. Y") 直接返回
      (不进 preview/reject 回路); 「其他」文本 → 裸 str (沿用旧 ask_text 语义)。
    契约: 老调用 (不传 P0-1/P0-2/P0-3 新 kwarg) 行为不变 — 返回值 .label
    即老 label 字符串, str(PickedOption) == label (红线③)。
    """
    norm = _normalize(options)
    if not norm:
        return None
    q = (question or "").strip()
    title = " — ".join(x for x in ((header or "").strip(), q) if x) or "请选择"
    # 2026-12-20: 「任务进度核对」块 (progress_lines) — 拼出多行文本; 各渲染
    # 路径分流: TUI 拼进 title (问题区限高渲染) / curses 弹窗前 print / 兜底 rich
    _progress_text = "\n".join(str(l).rstrip() for l in (progress_lines or [])
                               if str(l).strip())
    _progress_printed = False  # 2026-12-20: curses 路径已 print 则编号兜底不重打
    has_any_preview = any(o.get("preview") for o in norm)
    # 2026-11-15: 「其他」自动 — 默认翻 True; 系统固定调用点显式传 False
    if allow_custom is None:
        allow_custom = True
    # P0-1: allow_custom 时末尾追加「自定义」哨兵 (index = len(norm))
    CUSTOM_IDX = len(norm) if allow_custom else -1
    total = len(norm) + (1 if allow_custom else 0)
    _searchable = bool(searchable)

    # 全屏 TUI (2026-11-02 现场: 选择器被拒): 同步弹窗必须丢 worker 线程,
    # UI 由事件循环线程画; 循环线程里同步等 = 死锁, 面板会自己拒绝。
    # 测试替身 (没有 pick_blocking 的 fake session) → 不认 TUI 路径, 落到
    # 下方终端/curses 路径 (P0-3 踩过: fake 缺 pick_blocking → 静默降级
    # 兜底, 选中值全丢 — 判据改成"有 pick_blocking 才走 TUI")。
    try:
        from cli import tui_bridge
        sess = tui_bridge.active_session()
        use_tui = sess is not None and hasattr(sess, "pick_blocking")
    except Exception:
        use_tui = False
    if use_tui:
        # 2026-12-20: 进度核对块 — TUI 面板问题区限高渲染多行, 拼进 title
        if _progress_text:
            title = title + "\n" + _progress_text
        norm_items = [o["label"] for o in norm]
        tui_descs = [str(o.get("description") or "") for o in norm]
        # ── 能力层 (2026-11-15): 新会话 (pick_option_blocking) + multi/其他
        #    → 单面板「其他」行 + SPACE 多选 + 输入态; 「其他」行由面板侧
        #    (_open_pick) 追加, items 侧这里不加 (防双加) ──
        if (multi or allow_custom) and hasattr(sess, "pick_option_blocking"):
            def _new_pick():
                return sess.pick_option_blocking(
                    title, norm_items, selected=0, multi=multi, initial=(),
                    allow_custom=allow_custom, searchable=_searchable,
                    descriptions=tui_descs)

            class _PanelExc:  # 哨兵: 能力层异常 → 落下方老能力 (老语义 L215-216)
                __slots__ = ()

            try:
                r = await tui_bridge.maybe_offload(_new_pick)
            except Exception:
                r = _PanelExc()
            if not isinstance(r, _PanelExc):
                # ① 「其他」文本 → 裸 str (沿用旧 ask_text 语义, 空文本=取消)
                if isinstance(r, str):
                    return r if r else None
                # ② 多选勾选 → 1 项走既有单条回路 (零差异);
                #    ≥2 项拼接直返, 不进 preview/reject 回路
                if isinstance(r, list):
                    valid = [i for i in r if 0 <= i < len(norm)]
                    if not valid:
                        return None
                    if len(valid) == 1:
                        return await _confirm_loop_tui(
                            sess, norm[valid[0]], show_preview,
                            has_any_preview, edit_mode, reject_mode)
                    joined = "; ".join(
                        f"{i + 1}. {norm[i]['label']}" for i in valid)
                    return PickedOption(label=joined, action="accepted")
                # ③ 单选 / 取消 → int (-1 = 取消 / 越界 → 同编号兜底取消语义)
                if isinstance(r, int) and 0 <= r < len(norm):
                    return await _confirm_loop_tui(
                        sess, norm[r], show_preview, has_any_preview,
                        edit_mode, reject_mode)
                return None
        # ── P0-3 回落 a (2026-11-15): 无 pick_option_blocking 的 fake/老会话
        #    上 multi → 既有 pick_multi_blocking 拼接 (无「其他」行/文本输入;
        #    仅 fake 场景可达, 真实会话必有新方法) ──
        if multi and hasattr(sess, "pick_multi_blocking"):
            try:
                chosen = await tui_bridge.maybe_offload(
                    lambda: sess.pick_multi_blocking(title, norm_items,
                                                     set(), set()))
            except Exception:
                chosen = None
            if chosen is not None:
                valid = [i for i in chosen if 0 <= i < len(norm)]
                if not valid:
                    return None
                if len(valid) == 1:
                    return await _confirm_loop_tui(
                        sess, norm[valid[0]], show_preview,
                        has_any_preview, edit_mode, reject_mode)
                joined = "; ".join(
                    f"{i + 1}. {norm[i]['label']}" for i in valid)
                return PickedOption(label=joined, action="accepted")
            # maybe_offload 异常 → 落到下方 terminal/编号路径 (老语义, 不静默丢)
        # ── P0-3 回落 b: 既有代码 (单选 + items 侧「其他」行 + 关面板后
        #    ask_text); 既有 fake 测试断言依赖 items 侧加行, 逐字保留 ──
        if not multi:
            try:
                tui_items = list(norm_items)
                tui_item_descs = list(tui_descs)
                # 方块布局 (2026-11-12): 选项的 description 随面板传过去, 面板渲染
                # 三段式方块 (问题区/带描述的编号选项/提示行 + 1-9 直选)。
                if allow_custom:
                    tui_items.append("✎ 自定义输入")
                    tui_item_descs.append("回车输入 · Esc 回列表")

                def _pick_with_fallback():
                    try:
                        return sess.pick_blocking(
                            title, tui_items, 0, -1,
                            searchable=_searchable, descriptions=tui_item_descs)
                    except TypeError:
                        # 测试替身 / 旧会话没有 descriptions kwarg → 回落老调用
                        # (P0-3 教训: fake 缺 kwarg 时不能崩, 也不能静默丢参)。
                        return sess.pick_blocking(
                            title, tui_items, 0, -1,
                            searchable=_searchable)
                idx = await tui_bridge.maybe_offload(_pick_with_fallback)
            except Exception:
                idx = None   # 面板异常 → 落到下方兜底 (终端路径保持老行为)
            # 面板已 resolve: 预览确认 / 自定义输入在 try 外做 — 它们的异常是
            # 逻辑错误, 不该被"面板打不开"的兜底吞掉 (老代码把整段裹在 try 里,
            # 确认 n 一旦抛错就静默降级 curses 重弹一次, 语义漂移)
            if isinstance(idx, int) and idx == CUSTOM_IDX:
                text = await sess.ask_text("  自定义输入 (回车取消): ")
                return text if text else None
            if isinstance(idx, int) and 0 <= idx < len(norm):
                return await _confirm_loop_tui(sess, norm[idx],
                                               show_preview, has_any_preview,
                                               edit_mode, reject_mode)
            return None   # 取消 / 越界 → 同编号兜底的取消语义
        # multi=True 且两层能力都缺 → 落到下方 terminal/curses/编号路径
        # (curses 走 checklist, 非 TTY 编号走空格分隔解析, multi 都有分支)

    if sys.stdin.isatty() and sys.stdout.isatty():
        try:
            # 2026-12-20: 进度核对块 — curses 弹窗前 print (清屏前落到滚动区,
            # 弹窗里不画: 单行 title 加换行会叠行); 已 print 则兜底不再重打
            if _progress_text:
                print(_progress_text)
                _progress_printed = True
            # 多选 (2026-11-15): 非 TUI 的勾选走 curses_checklist + 「其他」行
            # 选中后 input() 文本; 单选 multi=False 路径逐字不动。
            if multi:
                from cli.curses_ui import curses_checklist
                items = [o["label"] for o in norm]
                if allow_custom:
                    items.append("✎ 自定义输入")
                chosen = set(curses_checklist(
                    title, items, selected=set(), cancel_returns=set()))
                if allow_custom and CUSTOM_IDX in chosen:
                    from cli.colors import _console
                    raw = (await tui_bridge.maybe_offload(
                        lambda: _console.input("  自定义输入 (回车取消): "))).strip()
                    return raw if raw else None
                valid = sorted(i for i in chosen if 0 <= i < len(norm))
                if not valid:
                    return None
                if len(valid) == 1:
                    from cli.colors import _console
                    return await tui_bridge.maybe_offload(
                        lambda: _confirm_loop_console(
                            _console, norm[valid[0]], show_preview,
                            has_any_preview, edit_mode, reject_mode))
                joined = "; ".join(
                    f"{i + 1}. {norm[i]['label']}" for i in valid)
                return PickedOption(label=joined, action="accepted")
            from cli.curses_ui import curses_radiolist
            items = _radio_items(norm)
            if allow_custom:
                items.append("✎ 自定义输入")
            _search_labels = ([o["label"] for o in norm]
                              + (["✎ 自定义输入"] if allow_custom else []))
            _desc = _popup_description(
                norm, extra_hint="  / 过滤 · 首字母跳 · ENTER 选 · ESC 取消"
                if _searchable else "  ENTER 选 · ESC 取消")
            idx = curses_radiolist(
                title, items, selected=0, cancel_returns=-1,
                searchable=_searchable, search_labels=_search_labels,
                description=_desc)
            if isinstance(idx, int) and idx == CUSTOM_IDX:
                from cli.colors import _console
                raw = (await tui_bridge.maybe_offload(
                    lambda: _console.input("  自定义输入 (回车取消): "))).strip()
                return raw if raw else None
            if isinstance(idx, int) and 0 <= idx < len(norm):
                from cli.colors import _console
                return await tui_bridge.maybe_offload(
                    lambda: _confirm_loop_console(_console, norm[idx],
                                                  show_preview, has_any_preview,
                                                  edit_mode, reject_mode))
            return None
        except Exception:
            # curses 弹框失败 → 落到编号兜底 (对齐 model_picker 的降级顺序)
            from cli.colors import print_warning
            print_warning("curses 弹框失败, 改用编号选择")

    from cli.colors import _console
    if _progress_text and not _progress_printed:
        # 2026-12-20: 进度核对块 — 编号兜底 (非 TTY) 路径, rich 多行无碍
        # (curses 路径已 print 过的不重打)
        _console.print(_progress_text)
    _console.print(f"\n  [yellow]{title}[/yellow]")
    for i, o in enumerate(norm, 1):
        desc = f"  [dim]— {o['description']}[/dim]" if o["description"] else ""
        _console.print(f"  {i:>2}. {o['label']}{desc}")
    if allow_custom:
        _console.print(f"  {total:>2}. [dim]✎ 自定义输入[/dim]")
    _console.print()
    try:
        if multi:
            # 多选编号输入 (2026-11-15): 「1 3 5」空格分隔; 单选 multi=False
            # 路径逐字不动 (raw.isdigit() 整串判定, 兼容老输入)。
            raw = (await tui_bridge.maybe_offload(
                lambda: _console.input(
                    f"  输入编号 [1-{total}] (空格分隔多选, 回车取消): "))).strip()
        else:
            raw = (await tui_bridge.maybe_offload(
                lambda: _console.input(
                    f"  输入编号 [1-{total}] (回车取消): "))).strip()
    except (EOFError, KeyboardInterrupt):
        return None
    if multi:
        nums = [int(t) for t in raw.split() if t.isdigit()]
        if allow_custom and CUSTOM_IDX + 1 in nums:
            try:
                custom = (await tui_bridge.maybe_offload(
                    lambda: _console.input("  自定义输入 (回车取消): "))).strip()
            except (EOFError, KeyboardInterrupt):
                return None
            return custom if custom else None
        valid = [n - 1 for n in nums if 1 <= n <= len(norm)]
        if not valid:
            return None
        if len(valid) == 1:
            return await tui_bridge.maybe_offload(
                lambda: _confirm_loop_console(_console, norm[valid[0]],
                                              show_preview, has_any_preview,
                                              edit_mode, reject_mode))
        joined = "; ".join(f"{i + 1}. {norm[i]['label']}" for i in valid)
        return PickedOption(label=joined, action="accepted")
    if raw.isdigit() and raw == str(CUSTOM_IDX + 1):
        try:
            custom = (await tui_bridge.maybe_offload(
                lambda: _console.input("  自定义输入 (回车取消): "))).strip()
        except (EOFError, KeyboardInterrupt):
            return None
        return custom if custom else None
    if raw.isdigit() and 1 <= int(raw) <= len(norm):
        idx = int(raw) - 1
        return await tui_bridge.maybe_offload(
            lambda: _confirm_loop_console(_console, norm[idx],
                                          show_preview, has_any_preview,
                                          edit_mode, reject_mode))
    return None


async def _confirm_loop_tui(sess, o: dict, show_preview: bool,
                            has_any_preview: bool, edit_mode: bool,
                            reject_mode: bool) -> PickedOption:
    """TUI 路径的确认/编辑/驳回回路 (P0-3; 2026-11-11 面板化)。

    预览渲染 + 「是/否」选择面板确认 (items 按 reject_mode/edit_mode 动态加
    「⌫ 驳回」「✎ 编辑 label」两项); 选中「编辑」后接 ask_text 改 label
    (文本输入仍走输入行)。ESC/app 关闭 = 取消 → None。
    老行为 (edit/reject 都关): 是 = accepted, 否/取消 = None (同 P0-1 前)。
    假会话口径: 有 pick_async 走面板; 只有 ask_text → 老文本回路 (y/n/r/e);
    两者都没有 → 直接 accepted (与 P0-3 前 "选中即返回" 的老 TUI 语义一致)。
    """
    label = o["label"]
    if show_preview and has_any_preview and o.get("preview"):
        from cli.colors import _console
        _print_option_preview(_console, o["preview"], f"「{label}」的预览:")
    # 确认档位 T2 (2026-11-10): 全自动 → 跳过 y/n 确认门, 直接 accepted
    # (select_option 确认循环是"一般可以不要"的那种; 危险地板不走这里)。
    # T1/T0 保持原回路。放在向后兼容早退之后: 无预览早退语义不变。
    from cli import confirm_tier
    if confirm_tier.auto_approve(confirm_tier.KIND_UI_CONFIRM):
        return _make_picked(o)
    # 向后兼容: 无预览 + 非 edit/reject 模式 → 走老行为 (直接 accepted),
    # 不浪费一次交互。有预览或需要 edit/reject 时才走确认回路.
    # (2026-11-10 guard 口径对齐 console L318: 以前 TUI 只看 show_preview,
    #  默认 show_preview=True 时即使选中项无预览也要多按一次 y/n — 用户"按烦了"
    #  根因; 现改为与 console 同款"选中项真的有预览才确认")
    if not (show_preview and has_any_preview and o.get("preview")) and not edit_mode and not reject_mode:
        return _make_picked(o)
    if hasattr(sess, "pick_async"):
        # 面板版确认回路 (2026-11-11): 「是/否」+ 按需「驳回/编辑」
        _items = ["✓ 是 · 确认选择", "✗ 否 · 取消"]
        _actions = ["yes", "no"]
        if reject_mode:
            _items.append("⌫ 驳回 (换方案)")
            _actions.append("reject")
        if edit_mode:
            _items.append("✎ 编辑 label")
            _actions.append("edit")
        # 方块布局 (2026-11-12): 确认弹窗同款统一 — 描述行让键位含义可见
        _descs = ["确认这项, 回给调用方", "取消 → 回 None"]
        if reject_mode:
            _descs.append("LLM 侧换方案")
        if edit_mode:
            _descs.append("回车保存 = 改 label")
        try:
            idx = await sess.pick_async(
                f"确认「{label}」?", _items, 0, -1, descriptions=_descs)
        except TypeError:
            # 老会话/假会话 pick_async 没有 descriptions 参 → 回落老调用 (P0-3 教训)
            idx = await sess.pick_async(f"确认「{label}」?", _items, 0, -1)
        act = _actions[idx] if 0 <= idx < len(_actions) else "cancel"
        if act in ("no", "cancel"):
            return None
        if act == "reject":
            return _make_picked(o, action="rejected")
        if act == "edit":
            ed = (await sess.ask_text(
                f"  编辑 (原: {label}) [回车不改]: ")).strip()
            if ed and ed != label:
                return _make_picked(o, label=ed, action="edited", original=label)
            return _make_picked(o)
        return _make_picked(o)
    if not hasattr(sess, "ask_text"):
        return _make_picked(o)   # 假会话: 无确认回路, 直接 accepted
    _prompt = "  确认选择? y/n"
    if reject_mode:
        _prompt += "/r(驳回)"
    if edit_mode:
        _prompt += "/e(编辑)"
    _prompt += ":"
    ans = (await sess.ask_text(_prompt)).strip()
    if ans.lower() in ("n", "否"):
        return None
    if ans.lower() in ("r", "驳回") and reject_mode:
        return _make_picked(o, action="rejected")
    if edit_mode:
        ed = (await sess.ask_text(
            f"  编辑 (原: {label}) [回车不改]: ")).strip()
        if ed and ed != label:
            return _make_picked(o, label=ed, action="edited", original=label)
    return _make_picked(o)


def _confirm_loop_console(console, o: dict, show_preview: bool,
                          has_any_preview: bool, edit_mode: bool,
                          reject_mode: bool) -> PickedOption:
    """curses / 编号兜底路径的确认回路 (P0-3), 与 _confirm_loop_tui 同语义。"""
    label = o["label"]
    if show_preview and has_any_preview and o.get("preview"):
        _print_option_preview(console, o["preview"], f"「{label}」的预览:")
    # 向后兼容: 无预览需要确认 + 非 edit/reject 模式 → 走老行为 (直接 accepted),
    # 不浪费一次交互. 有预览或需要 edit/reject 时才走确认回路.
    if not (show_preview and has_any_preview and o.get("preview")) and not edit_mode and not reject_mode:
        return _make_picked(o)
    _prompt = "  确认选择? y/n"
    if reject_mode:
        _prompt += "/r(驳回)"
    if edit_mode:
        _prompt += "/e(编辑)"
    _prompt += ": "
    try:
        ans = console.input(_prompt).strip()
    except (EOFError, KeyboardInterrupt):
        return None
    if ans.lower() in ("n", "否"):
        return None
    if ans.lower() in ("r", "驳回") and reject_mode:
        return _make_picked(o, action="rejected")
    if edit_mode:
        try:
            ed = console.input(f"  编辑 (原: {label}) [回车不改]: ").strip()
        except (EOFError, KeyboardInterrupt):
            ed = ""
        if ed and ed != label:
            return _make_picked(o, label=ed, action="edited", original=label)
    return _make_picked(o)


def render_preview(preview: Any, *, max_lines: int = PREVIEW_MAX_LINES) -> List[str]:
    """权限预览 → 截断后的展示行 (T4 知情同意: 让用户看见要执行什么再签)。

    preview 接受 {"kind","text"} / 纯字符串 / None; 返回纯文本行列表。
    """
    if not preview:
        return []
    if isinstance(preview, dict):
        kind = str(preview.get("kind") or "").strip()
        text = str(preview.get("text") or "")
    else:
        kind, text = "", str(preview)
    text = text.strip()
    if not text:
        return []
    if len(text) > PREVIEW_MAX_CHARS:
        text = text[:PREVIEW_MAX_CHARS] + f"\n… (共 {len(text)} 字符, 已截断)"
    lines = text.splitlines()
    if len(lines) > max_lines:
        omitted = len(lines) - max_lines
        lines = lines[:max_lines] + [f"… (另有 {omitted} 行)"]
    head = f"[{kind}]" if kind else ""
    return ([f"{head}"] if head else []) + lines


def _style_diff_line(ln: str) -> str:
    """diff 预览行着色 (2026-11-10 对齐 OpenCode 权限弹窗的 diff 呈现,
    diff.FormatDiff 视觉口径): 新增行绿 / 删除行红 / hunk·文件头 dim,
    摘要行与截断标记 dim。纯函数, 只读行文本, 不读文件 (渲染路径红线)。
    非 diff 行返回原样, 调用方按 kind 决定是否启用。"""
    s = ln.strip()
    if s.startswith("…") or re.match(r"^\+\d+/-\d+", s):
        # 截断标记 / "+N/-M 行 (path)" 摘要行
        return f"[dim]{ln}[/dim]"
    if s.startswith("@@") or s.startswith("---") or s.startswith("+++"):
        return f"[dim]{ln}[/dim]"
    if s.startswith("+"):
        return f"[green]{ln}[/green]"
    if s.startswith("-"):
        return f"[red]{ln}[/red]"
    return ln


def _print_option_preview(console, preview: Any, heading: str = "") -> None:
    """P0-1: 渲染选中选项的预览 (复用 render_preview + _style_diff_line)。

    渲染路径只读内存快照 — 不读盘、不 subprocess (AGENTS.md 红线)。
    diff kind 走逐行着色, 其它 kind 整段 cyan (与 confirm_permission 同口径)。
    """
    lines = render_preview(preview)
    if not lines:
        return
    kind = str((preview or {}).get("kind") or "") if isinstance(preview, dict) else ""
    if heading:
        console.print(f"  [dim]{heading}[/dim]")
    for ln in lines:
        if kind == "diff":
            console.print(f"  {_style_diff_line(ln)}")
        else:
            console.print(f"  [cyan]{ln}[/cyan]")


def _filter_permission_options(password_required: bool):
    """提权降问 (2026-11-09): 密码选项只对提权命令出现 — 普通 ask 弹窗
    (chmod/make/rm …) 不显示「授权 + 输入密码」, 保持弹窗简洁。"""
    out = []
    for lbl, token, desc in _PERMISSION_CHOICES:
        if lbl == _PERMISSION_PASSWORD_LABEL and not password_required:
            continue
        out.append({"label": lbl, "description": desc})
    return out


async def confirm_permission(question: str, *, preview: Any = None,
                             header: str = "权限请求",
                             password_required: bool = False) -> Optional[str]:
    """三态权限确认 (+ 提权降问的密码一路) →
    "allow" | "allow_session" | "allow_with_password" | "deny"; 取消/EOF/非交互 → None。

    对齐 OpenCode dialog/permission.go 的 Allow/Allow for session/Deny 三按钮;
    预览内容渲染在选项上方。None 交给调用方决定回退 (非 TTY 默认放行)。

    password_required=True (提权命令, 2026-11-09) 时多一路「授权 + 输入密码」:
    选中后跟 mask 输入框, 返回值是 (token, password) 元组 —— 调用方
    (enhanced_cli._permission_ask_cb) 消费: 注册瞬存 key → mark_priv_token。
    密码输入取消/空 → 返回 None (= 无法询问, 回退语义不变)。
    """
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return None

    q = (question or "").strip() or "需要授权"
    # header 缺省时带上 session 差异说明 (T1); 显式传入 header 的调用方不受影响
    _header = (header or "").strip() or _PERMISSION_HEADER_NOTE
    title = " — ".join(x for x in (_header, q) if x) or "权限请求"

    lines = render_preview(preview)
    if lines:
        from cli.colors import _console
        _kind = str((preview or {}).get("kind") or "") if isinstance(preview, dict) else ""
        _console.print(f"  [dim]{title}[/dim]")
        for ln in lines:
            if _kind == "diff":
                # diff 预览走逐行着色 (对齐 OpenCode); 其它 kind 保持整段 cyan
                _console.print(f"  {_style_diff_line(ln)}")
            else:
                _console.print(f"  [cyan]{ln}[/cyan]")
        _console.print()

    options = _filter_permission_options(password_required)
    # 系统固定弹窗 (2026-11-15): 权限三态/密码显式关「其他」行 — 默认翻转后
    # 不显式传 False 会自动带上「✎ 自定义输入」, 键位与渲染零变化要求
    picked = await select_option(q, options, header=_header, allow_custom=False)
    if picked is None:
        return None
    # P0-3 (2026-11-10) 漏改修复: select_option 回传升级 PickedOption 后,
    # 旧 `lbl == picked` (str == dataclass) 恒 False → 每个按钮都被作废 →
    # return None = "无法询问" → 危险 mode=local 误判拒 / 非危险误放行。
    # 归一走红线③契约 str(picked)==label (PickedOption / 老 str 返回都安全);
    # PickedOption.action=rejected (reject_mode) 归 "deny" (防御, 权限弹窗默认不开)。
    if getattr(picked, "action", "accepted") == "rejected":
        return "deny"
    _picked_label = str(picked)
    for lbl, token, _ in _PERMISSION_CHOICES:
        if lbl == _picked_label:
            if lbl == _PERMISSION_PASSWORD_LABEL:
                password = await _prompt_password_input()
                if not password:
                    return None
                return (token, password)
            return token
    return None
