"""Session handlers — 会话/上下文管理命令（对标 hermes CLI）

命令:
    /save       导出当前会话到 ~/Desktop（复用 export_dialog）
    /compress   手动压缩上下文（复用 ContextCompactor L0-L4）
    /undo       回退 N 轮会话历史
    /title      为当前会话设置/查看标题
    # /branch /fork 已于 ponytail P2 删除 (生成分支快照无下游消费方, 死功能)

设计铁律（对齐 skill）:
- 不自造引擎: compress 复用 get_compactor(), save 复用 export_dialog。
- 可观测: 每个 handler 打印带 ◇ 前缀的结果行, 用户日志能对上。
"""

import json
import logging
import os
import re
import shutil
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Optional

from cli.colors import (
    BOLD,
    CLAUDE,
    INACTIVE,
    SUBTLE,
    SUCCESS,
    WARNING,
    _console,
    print_color,
    print_error,
    print_success,
    print_warning,
    print_info,
)
from cli.command_parser import CommandType, ParsedCommand
from core.memory import conversation_ledger as _cl
from core.memory.conversation_ledger import DIALOG_ROLES, session_entries
from rich.markup import escape

logger = logging.getLogger(__name__)


def _session_project_id(all_projects: bool = False) -> Optional[str]:
    """/switch /sessions 的项目过滤锚点（2026-12-20）。

    ``--all`` 或门控 ``XIAOLEI_SESSION_PROJECT_SCOPE=0`` → None（看全部项目，
    旧行为）。返回 None 时 session_overview 不过滤；老会话无 project_id 标记
    在任何项目里都可见，不会丢历史数据。失败一律静默回落（不阻塞命令）。
    """
    if all_projects:
        return None
    # 测试封闭宇宙里 cwd 与造数据时的 cwd 常不一致（conftest 的隔离目录），
    # 默认过滤会把守卫造的会话全滤掉。测试态统一不过滤；生产行为不变。
    if os.environ.get("XIAOLEI_TEST_MODE", "") == "1":
        return None
    try:
        from core.memory.session_db_standard import project_scope_on
        if not project_scope_on():
            return None
        from core.project_config import current_project_id
        return current_project_id()
    except Exception:  # noqa: BLE001 - 过滤是增强，失败退回全量列表
        return None


# /switch panel 的「已收尾」标记 (2026-11-19 Phase 1): 开栏/关栏/用户 ESC 取消时
# _switch_panel_enter 返回它, 调用方直接 return; 返回 sid 字符串 = 窄终端回落
# picker 选中了一条 → 继续走「切换到指定会话」原流程。
_SWITCH_PANEL_DONE = object()


def _sync_web_sessions(mgr) -> int:
    """把网页端 ``ui_sessions.json`` 的新消息补进 CLI 会话库（失败不影响命令）。

    为什么放在列出/切换前（2026-10-26 用户现场）: 网页端默认走轻引擎，会话只落在
    ``state_dir()/ui_sessions.json``，而 ``/switch`` / ``/sessions`` 只读
    ``session_standard.db`` —— 用户看到网页里明明有 ``#1b31de5d``，CLI 却报
    “会话不存在”。补一刀之后，老会话和新会话都能直接切进去继续。
    """
    try:
        from core.ui_session_bridge import import_ui_sessions

        return int(import_ui_sessions(db=getattr(mgr, "_db", None)) or 0)
    except Exception as e:  # noqa: BLE001 — 补桥是增强，坏掉不能拖垮命令
        logger.debug("网页端会话同步跳过: %s", e)
        return 0


def _joined_command_args(parsed_cmd: Optional[ParsedCommand]) -> str:
    """把 ParsedCommand 的 action / remaining / params 拼回一条参数字符串。

    为什么必须带 `remaining` (2026-10-19 用真 CLI 冒烟跑出来的):
      命令解析器把**第一个 token** 放进 action, 其余全放进 remaining ——
      `/switch --delete abc` → action='--delete', remaining='abc'。
      而 handle_switch 原先只拼 action + params, 载荷被整条吞掉 →
      `--new <名字>` / `--delete <id>` / `--archive <id>` 在真 CLI 下全部退化成
      "用法: /switch --delete <对话线ID>"（id 根本没传进去）。
      e2e 测试手搓 ParsedCommand 时把整串塞进 action, 所以这个 bug 一直没被抓到。
    """
    if not parsed_cmd:
        return ""
    parts = [parsed_cmd.action or "", parsed_cmd.remaining or ""]
    parts += [str(v) for v in (parsed_cmd.params or {}).values()]
    return " ".join(p for p in parts if p).strip()


def _split_verb(raw: str) -> tuple:
    """把命令参数拆成 (子命令动词, 载荷)。

    为什么不再用 `"new" in raw.lower()` 这种**子串**判断 (2026-10-19 真 CLI 冒烟后改):
      ① `--unarchive x` 里含 `archive` → 子串判断会让"取消归档"落进"归档"分支,
         只能靠"分支顺序"兜住, 加一个动词就可能踩一次;
      ② `/switch xlist`(目标里带 list 的 id/名字) 会**打列表而不是切换**。
    按第一个 token 判动词, 这一整类隐患消失。

    动词统一去掉前导 `-` 并小写 → `--new`/`new` 等价; 无参数返回 ("", "")。
    """
    toks = (raw or "").split()
    if not toks:
        return "", ""
    return toks[0].lstrip("-").lower(), " ".join(toks[1:]).strip()


def _resolve_thread_manager(cli) -> "ConversationThreadManager":
    """取会话管理器: 测试注入的**真**管理器优先, 否则走单例。

    为什么加 isinstance 检查 (2026-10-19): 测试里 `cli` 常是裸 `MagicMock`,
    `getattr(cli, "thread_manager", None)` 会自动造一个 MagicMock 出来 (不是 None),
    它没有真 API → 调用即炸。这里只认真的 `ConversationThreadManager`, 其余一律
    回落到单例 (真实运行路径也是单例)。
    """
    from core.conversation_threads import ConversationThreadManager, get_thread_manager

    mgr = getattr(cli, "thread_manager", None)
    return mgr if isinstance(mgr, ConversationThreadManager) else get_thread_manager()


def _term_width(default: int = 100) -> int:
    """当前终端列数 (取不到就按 100)。

    为什么要 (2026-10-20, 用户截图): 窄终端 (80 列) 下 rich 会在第 80 列**折行**,
    而折行后的续行顶到第 0 列 —— 列表看起来像"被冲散"的一坨。按宽度截断任务名
    比让它折行整齐得多。
    """
    try:
        return shutil.get_terminal_size((default, 24)).columns
    except Exception:
        return default


def _fit_cells(text: str, budget: int) -> str:
    """按**显示宽度**截断 (中文占 2 格), 放不下加省略号。"""
    from rich.cells import cell_len

    text = text or ""
    if budget <= 1:
        return "…"
    if cell_len(text) <= budget:
        return text
    out, used = [], 0
    for ch in text:
        w = cell_len(ch)
        if used + w > budget - 1:
            break
        out.append(ch)
        used += w
    return "".join(out) + "…"


def _overview_row_parts(it: dict, current_sid: str = "", *, with_mark: bool = True) -> tuple:
    """一行会话的 (定宽前缀, 任务名) —— 打印与 TUI 选择器共用。

    为什么要拆开 (2026-10-20 用户截图里标题被折断): 旧代码用固定 `width - 52`
    算任务名预算, 但前缀其实会长短不一 —— 带 `(疑似已断)` 的状态标签更长,
    更早的会话时间要带"月-日"(比今天的"时:分"多 6 格) —— 于是实测
    63 格前缀 + 28 格标题 = 91 > 80, rich 把标题折到下一行, 看着像排版坏了。
    现在按**每行真实前缀宽度**算预算。

    `with_mark=False` 给 curses 选择器用: 那边自己会画 `→ (●)` 光标/单选标记,
    再叠一个 ○/● 就是两个指示灯说两件事 —— 改成在任务名前挂 `(当前)`。
    """
    from core.conversation_threads import display_session_id

    is_current = it.get("id") == current_sid
    mark = "" if not with_mark else ("● " if is_current else "○ ")
    label = it.get("label") or "?"
    if it.get("stale"):
        label += "(疑似已断)"
    title = (it.get("title") or "(无标题)").replace("\n", " ")
    if not with_mark and is_current:
        title = "(当前) " + title
    child = " ↳子任务" if it.get("is_child") else ""
    # 时间: **今天**只留"时:分", 更早才带"月-日" —— 省下来的列给任务名
    when = (it.get("last_activity") or "")[:16].replace("T", " ")
    today = datetime.now().strftime("%Y-%m-%d")
    if when[:10] == today:
        when = f"今天 {when[11:]}"          # "今天 18:21" 比一排空格好认
    else:
        when = when[5:]
    # 时间是**右对齐**到 11 格: 今天"17:59"补在前面, 才能和更早的"10-19 14:10"
    # 在同一条竖线上 (左对齐会让今天那一列的任务名整体右移 6 格)
    prefix = (
        f"  {mark}"
        f"{display_session_id(str(it.get('id'))):<8} [{label}]{child} "
        f"{it.get('turns', 0):>3} 轮/{it.get('rows', 0):>4} 行  {when:>11}  "
    )
    return prefix, title


def _overview_rows(items: list, current_sid: str = "", width: int = 100, *,
                   with_mark: bool = True) -> list:
    """`[(item, 整行文本)]` — 任务名按**该行真实剩余宽度**截断。"""
    from rich.cells import cell_len

    rows = []
    for it in items:
        prefix, title = _overview_row_parts(it, current_sid, with_mark=with_mark)
        budget = max(8, width - cell_len(prefix) - 1)
        rows.append((it, prefix + _fit_cells(title, budget)))
    return rows


def _pick_session(mgr, current_sid: str = "", *, only_running: bool = False,
                   include_children: bool = False):
    """TUI 选会话 (↑↓ 选 · 回车进入 · `/` 搜索 · ESC 取消)。

    Returns:
        (handled, sid):
          - (False, None) — 非双 TTY (管道/CI) 或列表为空 → 调用方回落文本列表
          - (True, None)  — 用户 ESC 取消 → 什么都不做, 直接回提示符
          - (True, sid)   — 选中 → 调用方按 `/switch <id>` 走原切换流程
    """
    if not _is_interactive():
        return False, None
    overview = mgr.session_overview(limit=200, include_empty=False,
                                    only_running=only_running,
                                    include_children=include_children,
                                    project_id=_session_project_id())
    items = overview.get("items") or []
    if not items:
        return False, None
    # curses 自己会画 ` → (●) ` 前缀 (7 格): 标签预算要扣掉, 否则任务名被右缘切掉
    width = max(40, min(max(_term_width(), 60), 120) - 7)
    rows = _overview_rows(items, current_sid, width, with_mark=False)
    labels = [text for _it, text in rows]
    ids = [str(it.get("id")) for it, _t in rows]
    selected = next(
        (i for i, (it, _t) in enumerate(rows) if it.get("id") == current_sid), 0)
    try:
        from cli.curses_ui import curses_radiolist
        idx = curses_radiolist(
            "切进哪个会话？", labels, selected=selected, cancel_returns=-1,
            description="↑↓ 选 · 回车进入 · 按 / 搜索 · ESC 取消",
            searchable=True,
        )
    except Exception:
        return False, None
    if idx is None or idx < 0 or idx >= len(ids):
        return True, None
    return True, ids[idx]


def _render_session_overview(mgr, current_sid: str = "", *, only_running: bool = False,
                             include_all: bool = False, overview: dict = None,
                             scope_label: str = None, filtered: bool = False,
                             include_children: bool = False) -> dict:
    """打印**真实会话**列表 — `/switch --list` / `--running` / `--all` / 裸 `/switch` 共用。

    (2026-10-19) 为什么不再是"对话线列表": `list_threads` 只列 status='active' 的
    对话线, 生产库里 9368 条会话只有 2 条是这个状态 —— 用户敲 /switch 看到 2 条空壳,
    反馈"没看出效果"。现在直接读会话机制里的真实会话 (含在跑的 running), 让他一眼
    看到"有哪些任务、跑到哪一步", 再 /switch <id> 切进去接着干。

    返回 `session_overview()` 的结果 (测试可直接断言, 不必抓 stdout)。
    """
    from cli.colors import print_info, print_warning

    if overview is None:
        overview = mgr.session_overview(
            limit=50 if (include_all or include_children) else 15,
            include_children=include_all or include_children,
            include_empty=include_all,
            only_running=only_running,
            project_id=_session_project_id(include_all),
        )

    items = overview.get("items") or []
    if not items:
        print_warning("◇ 没有可切换的会话" + ("（当前没有在跑的任务）" if only_running else ""))
        print_info("  · /switch --new [名称] 新建对话线 · /switch --all 连子任务/空会话一起看")
        return overview

    scope = scope_label or ("在跑的会话" if only_running else "会话 (含在跑的任务)")
    total = overview.get("total_sessions", "?")
    matched = overview.get("matched")
    if filtered and matched is not None:
        head = f"显示 {len(items)} / 匹配 {matched} 条 (库内共 {total})"
    else:
        head = f"显示 {len(items)} / 共 {total} 条"
    print_info(
        f"◇ {scope} — {head}"
        f" (有内容 {overview.get('total_with_content', '?')}, 在跑 {overview.get('total_running', '?')})"
    )
    width = _term_width()
    # 每行按**自己前缀的实际宽度**分配任务名预算 (中文双宽 + 状态标签长短不一,
    # 用固定 width-52 会把标题挤到下一行 —— 2026-10-20 用户截图里的折行)
    for _it, line in _overview_rows(items, current_sid, width):
        print_info(escape(line))
    print_info("  · /switch 上下键选, 切进去继续 (id 可只写前几位, 如 /switch 823d)")
    if only_running:
        print_info("  · /switch --list 看全部会话")
    else:
        print_info("  · /switch --running 只看在跑的 · /switch --all 含子任务与空会话 · /switch --new 新建")
    if overview.get("stale_running"):
        print_info(
            f"  · 有 {overview['stale_running']} 条「进行中」超过 15 分钟没动静 (疑似已断); "
            f"/switch --prune 可把它们标记为「未完成」"
        )
    return overview


def _join_exit_reasons(items: list) -> None:
    """CC 面板 (Phase 3) 的 exit_reason 注入 — 命令层数据面, 2026-11-19。

    面板「已完成/失败」tab 优先按精确 exit_reason 判 (provider 双口径设计:
    缺键回落 status 口径, 行为仍正确但粒度粗)。来源 = runs/ 痕迹:
      * 未完成会话: `run_state.list_unfinished` (notes.md 收尾原因 / interrupted);
      * 已 done 会话: done 文件里的 `exit_reason:` 行。
    没有痕迹的会话**保持不注** — provider 按 status 降级, 宁缺勿错。
    只许在命令层 (worker 线程, `/switch cc` 触发时) 跑; 渲染路径零 IO 红线不变
    (灌好的 items 快照进 provider 后, 按键/渲染全在内存)。
    """
    if not items:
        return
    try:
        from core.memory import run_state
    except Exception:
        return
    reasons = {}
    try:
        for u in run_state.list_unfinished(limit=200):
            sid = str(u.get("session_id") or "")
            reason = str(u.get("exit_reason") or "")
            if sid and reason:
                reasons[sid] = reason
    except Exception:
        pass
    done_file = getattr(run_state, "_DONE_FILE", "done")
    for it in items:
        if it.get("exit_reason"):          # 已有精确值不覆盖 (账本/上游注入优先)
            continue
        sid = str(it.get("id") or "")
        if not sid:
            continue
        er = reasons.get(sid, "")
        if not er:
            try:
                if run_state.is_done(sid):
                    for line in (run_state.run_dir(sid) / done_file).read_text(
                            encoding="utf-8", errors="replace").splitlines():
                        if line.startswith("exit_reason:"):
                            er = line.split(":", 1)[1].strip()
                            break
            except Exception:
                er = ""
        if er:
            it["exit_reason"] = er


# ── 2026-11-20 (用户拍板): 切会话后历史压缩 ────────────────────────────────────
# 根因 (会话 ex_87e7fb5e): 旧任务全文被回灌进 chat_history → _prior_conversation_block
# 塞进新任务包 → goal_store.load_unfinished_goal 包含匹配误命中旧任务 (旧任务全文成了钥匙)。
# 修法: 历史压成「上次任务 X (已完成/未完成)」一句 + 最近 2 条人话; 旧任务全文不进模型,
# 模型需要时靠 search_history 翻账本。短历史 (总量 < 门槛) 原样保留, 压了反而伤追问精度。
# 2026-12-01 (用户拍板): 摘要行升级为 OpenCode 式 checkpoint 分节
# (## 目标 / ### 工作进度 / ### 下一步 / ### 重要上下文)。两级生成:
# ① LLM 级 (XIAOLEI_SWITCH_COMPRESS_LLM=auto 默认): 对标 OpenCode compaction.ts 的
#    LLM SUMMARY_TEMPLATE — 把被丢弃的人话历史喂给 LLM 浓缩成分节 checkpoint
#    (同 spawn._llm_handoff_v2 的「LLM 主 + 机械兜底」先例); 输出必须过防劫持红线
#    检查 (不得逐字回带旧会话 ≥50 字段落), 不过/失败/超时/无 router → ② 回落。
# ② 确定性级: _checkpoint_summary 纯渲染 (≤40 字标签 + 状态 + 续跑指引 + search_history 指针),
#    任何 LLM 故障都是兜底, XIAOLEI_SWITCH_COMPRESS_LLM=off 直接走这里 (回滚旧行为)。
# 防劫持红线不变: 旧任务全文绝不进回灌的 chat_history (goal_store 包含匹配「找不到钥匙」)。
# 对标 OpenCode packages/core/src/session/compaction.ts 的 SUMMARY_TEMPLATE:
# "you may omit sections that aren't applicable" — 没有来源的分节直接略。
_COMPRESS_MIN_TOTAL_CHARS = 400   # 人话总量低于此不压缩
_COMPRESS_TAIL_MSGS = 2           # 压缩后保留的最近人话条数


def _checkpoint_summary(state: str, task_label: str) -> str:
    """OpenCode 式 checkpoint 分节 (2026-12-01): 确定性渲染, 不调 LLM。

    只含安全信息: ≤40 字任务标签 + 已完成/未完成 + 「继续」续跑指引 + search_history 指针。
    绝不带旧任务全文 (goal_store 包含匹配「找不到钥匙」的红线不变)。
    不适用的分节按 OpenCode 模板规则省略 (无可确定性提取的需求/决定/相关文件)。
    """
    lines = [
        "## 之前的会话 checkpoint（已压缩）",
        "### 目标",
        f"- 上次任务: {task_label} ({state})" if task_label else f"- 上次任务: (状态 {state})",
        "### 工作进度",
        f"- 上次任务{state}。",
        "### 下一步",
    ]
    if state == "已完成":
        lines.append("- (无)")
    else:
        lines.append("- 想接着做就说「继续 / 接着上次」; 要开新任务直接说新任务。")
    lines += [
        "### 重要上下文",
        "- 旧会话全文未带入; 翻旧账(任务全文/工具流水)用 search_history 查账本。",
    ]
    return "\n".join(lines)


# ── 2026-12-01 LLM 级 checkpoint (OpenCode compaction.ts 同款: LLM 浓缩 + 兜底) ─────
_COMPRESS_LLM_TIMEOUT = 20.0       # 单次 LLM 浓缩上限 (对齐 spawn._llm_handoff_v2 的 20s)
_COMPRESS_LLM_INPUT_BUDGET = 8000  # 喂给 LLM 的旧历史字符上限 (超了截首尾, 中间省略)
_COMPRESS_LLM_MAX_OUT = 800        # checkpoint 输出上限 (prompt 要求 ≤400, 留一倍余量硬截)
_COMPRESS_LLM_LEAK_WINDOW = 50     # 防劫持红线: 逐字段落窗宽 (40 字标签 < 50, 引标签不误杀)

_COMPRESS_LLM_PROMPT = (
    "你是把刚切出的旧会话历史压缩成 OpenCode 式结构化 checkpoint。用户刚切进新会话, "
    "这个 checkpoint 会注入新会话的 chat_history。按以下 markdown 结构输出"
    "（中文 bullet, 总长 ≤ 400 字）:\n"
    "## 之前的会话 checkpoint（已压缩）\n"
    "### 目标\n- 一句: 上个会话做的任务 (只写 ≤40 字短标签, 禁止抄原文)\n"
    "### 工作进度\n- 已完成 / 进行中 / 受阻 的要点; 状态是已完成就写「任务已完成」\n"
    "### 下一步\n- 已完成写「(无)」; 未完成写一句「继续 / 接着上次」类建议\n"
    "### 重要上下文\n- 值得记住的事实(关键决定/重要文件路径/坑); 没有写「(无)」\n"
    "硬规则: 1) 禁止逐字抄旧任务全文或旧会话长段落 — 「目标」只允许短标签; "
    "2) 不要提及「压缩/总结过程」本身; 3) 没有内容的分节可省略, 写 (无); "
    "4) 只输出 checkpoint 正文, 不要前言和解释。"
)


def _switch_compress_llm_mode() -> str:
    """XIAOLEI_SWITCH_COMPRESS_LLM (2026-12-01): auto(默认)=LLM 浓缩+确定性兜底;
    off/0/no/false/deterministic = 纯确定性 (回滚到 LLM 引入前的行为, 不发起 LLM 调用)。"""
    v = os.environ.get("XIAOLEI_SWITCH_COMPRESS_LLM", "auto").strip().lower()
    if v in ("off", "0", "no", "false", "deterministic"):
        return "off"
    return "auto"


def _llm_output_leaks_old_text(output: str, dropped_msgs: list) -> bool:
    """红线检查: LLM checkpoint 不得逐字回带被丢弃历史的 ≥_COMPRESS_LLM_LEAK_WINDOW 字段落。

    goal_store.load_unfinished_goal 是包含匹配: 旧任务全文一旦重新进模型侧就成劫持钥匙。
    判法: 对每条被丢弃人话取 50 字逐字窗口 (步长 10), 任一窗口出现在 output → True。
    40 字任务标签 < 窗宽, 正常引用标签不误杀; 空输出按泄漏处理 (直接回落)。
    """
    out = str(output or "")
    if not out.strip():
        return True
    for m in dropped_msgs or []:
        text = " ".join(str(m.get("content") or "").split())
        if len(text) < _COMPRESS_LLM_LEAK_WINDOW:
            continue
        for i in range(0, len(text) - _COMPRESS_LLM_LEAK_WINDOW + 1, 10):
            if text[i:i + _COMPRESS_LLM_LEAK_WINDOW] in out:
                return True
    return False


def _run_coro_sync(coro):
    """同步上下文里跑掉一个协程 (与 cli/subagent_view._run_coro 同谱系):
    无 running loop → asyncio.run; 已在事件循环里 → 独立线程跑, 不嵌套。"""
    import asyncio
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if loop is not None and loop.is_running():
        import concurrent.futures
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(asyncio.run, coro).result()
    return asyncio.run(coro)


def _llm_checkpoint_summary(dropped_msgs: list, state: str, task_label: str,
                            *, timeout: float = _COMPRESS_LLM_TIMEOUT) -> Optional[str]:
    """LLM 级 OpenCode 式 checkpoint (2026-12-01, 对标 spawn._llm_handoff_v2 的「LLM 主 + 兜底」)。

    只喂被丢弃的人话历史 (最近 _COMPRESS_TAIL_MSGS 条原样注入, 不进摘要 prompt)。
    无 router / 不可用 / 超时 / 缺分节且 NUDGE 重试仍缺 / 红线泄漏 → None (调用方
    回落确定性 _checkpoint_summary)。永不抛。
    """
    if not dropped_msgs:
        return None
    src = "\n".join(
        f"{m['role']}: {' '.join(str(m.get('content') or '').split())}"
        for m in dropped_msgs
    )
    if len(src) > _COMPRESS_LLM_INPUT_BUDGET:
        _head, _tail = src[:2000], src[-5000:]
        src = f"{_head}\n…(中段省略, 原文共 {len(src)} 字)…\n{_tail}"
    user_content = (
        _COMPRESS_LLM_PROMPT
        + f"\n会话状态: {state}\n"
        + f"任务标签: {task_label or '(无标签)'}\n"
        + f"旧会话历史(节选 — 最近 {_COMPRESS_TAIL_MSGS} 条人话已原样注入, 此处不必重复):\n{src}"
    )

    import asyncio

    async def _call(extra_note: str) -> str:
        from core.engine.llm_backend import get_llm_router
        router = get_llm_router()
        if router is None or not router.is_available():
            return ""
        resp = await asyncio.wait_for(
            router.chat(
                [{"role": "user", "content": user_content + (("\n" + extra_note) if extra_note else "")}],
                temperature=0,
                max_tokens=500,
            ),
            timeout=timeout,
        )
        return str(resp or "").strip()

    try:
        raw = _run_coro_sync(_call(""))
        if raw and "###" not in raw:
            # OpenCode 同款 NUDGE: 缺模板分节时补指令重试一次, 再缺就放弃 (回落确定性)。
            raw = _run_coro_sync(_call("分节结构缺失。请严格按上面 ### 分节标题重新输出。"))
        if not raw or "###" not in raw:
            return None
        if len(raw) > _COMPRESS_LLM_MAX_OUT:
            raw = raw[: _COMPRESS_LLM_MAX_OUT - 1].rstrip() + "…"
        if _llm_output_leaks_old_text(raw, dropped_msgs):
            logging.getLogger(__name__).warning(
                "switch 压缩 LLM checkpoint 回带旧会话逐字段落 → 回落确定性 checkpoint")
            return None
        return raw
    except Exception:
        return None


def _compress_switched_session_history(
    raw_hist: list,
    *,
    status: str = "",
    task: str = "",
    llm_mode: Optional[str] = None,
) -> list:
    """切会话后压缩回灌历史 — 返回 list[{"role","content"}] (chat_history 形状)。

    Args:
        raw_hist: 切换时回灌的历史 (load_session_view / load_thread_messages 清洗后)。
        status: 会话 thread.status (complete/completed/running/interrupted/error/active)。
        task:   短任务标签 — 优先 task_summary, 回落 display_name, 再回落首条 user 行。
        llm_mode: 覆盖 XIAOLEI_SWITCH_COMPRESS_LLM 门控 (None = 读 env; "auto"/"off")。

    规则:
      * 只留 user/assistant 人话 (tool/机器行在 load 时已剔除)。
      * 总量 < _COMPRESS_MIN_TOTAL_CHARS 或条数不足以「丢弃前文」时 → 原样返回 (dict 拷贝)。
      * 否则 → OpenCode 式 checkpoint 分节 + 最近 _COMPRESS_TAIL_MSGS 条人话。
        checkpoint 两级: ① LLM 级 _llm_checkpoint_summary (auto 默认, 被丢弃历史喂 LLM
        浓缩, 输出过防劫持红线检查); ② 确定性 _checkpoint_summary 兜底 (LLM 失败/泄漏/off)。
        标签取短 (≤40 字), 绝不带旧任务全文, 让 goal_store 包含匹配「找不到钥匙」。
    """
    msgs = [
        {"role": str(m.get("role", "user")), "content": str(m.get("content", ""))}
        for m in (raw_hist or [])
        if str(m.get("role")) in ("user", "assistant")
        and str(m.get("content") or "").strip()
    ]
    if not msgs:
        return []
    total_chars = sum(len(m["content"]) for m in msgs)
    if total_chars < _COMPRESS_MIN_TOTAL_CHARS or len(msgs) <= _COMPRESS_TAIL_MSGS + 1:
        return [dict(m) for m in msgs]

    _st = str(status or "").lower()
    state = "已完成" if _st in ("complete", "completed") else "未完成"

    task_label = " ".join(str(task or "").split())
    if not task_label:
        for m in msgs:
            if m["role"] == "user" and m["content"].strip():
                task_label = " ".join(m["content"].split())
                break
    task_label = task_label[:40]

    # 2026-12-01: checkpoint 两级 — LLM 浓缩优先 (auto 默认), 失败/红线泄漏回落确定性;
    # 只保留最近 2 条人话; 旧任务全文不进模型, 需要靠 search_history 翻账本。
    _dropped = msgs[:-_COMPRESS_TAIL_MSGS]
    _mode = llm_mode if llm_mode is not None else _switch_compress_llm_mode()
    checkpoint = _llm_checkpoint_summary(_dropped, state, task_label) if _mode == "auto" else None
    if checkpoint is None:
        checkpoint = _checkpoint_summary(state, task_label)
    out = [
        {"role": "assistant", "content": checkpoint},
    ]
    out.extend(dict(m) for m in msgs[-_COMPRESS_TAIL_MSGS:])
    return out


def _compression_note(
    raw_hist: list,
    *,
    status: str = "",
) -> Optional[str]:
    """切会话后, 模型侧历史是否真的被压缩 → 返回一句人话提示 (None = 没压缩, 不打)。

    2026-11-20 (用户现场「切了会话怎么没看到压缩」): 压缩只作用于喂模型的
    cli.chat_history, 切会话屏幕上铺的「JSONL 全量」是给人翻账本的视图 (C11 拍板),
    两者不是一回事。用户看不到压缩有没有发生 → 门槛命中时打一句明示:
    模型只拿到「摘要+最近 N 条」, 下方全量仅给你看, 旧全文用 search_history 查。
    门槛必须与 _compress_switched_session_history 完全一致 (复用同一判定)。
    """
    msgs = [
        m for m in (raw_hist or [])
        if str(m.get("role")) in ("user", "assistant")
        and str(m.get("content") or "").strip()
    ]
    if not msgs:
        return None
    total_chars = sum(len(str(m.get("content") or "")) for m in msgs)
    if total_chars < _COMPRESS_MIN_TOTAL_CHARS or len(msgs) <= _COMPRESS_TAIL_MSGS + 1:
        return None
    _st = str(status or "").lower()
    state = "已完成" if _st in ("complete", "completed") else "未完成"
    return (
        f"  · 回灌模型: 历史已压缩为 OpenCode 式 checkpoint（LLM 浓缩分节摘要, 失败自动回落确定性版"
        f"；上次任务 ({state}) + 最近 {_COMPRESS_TAIL_MSGS} 条）"
        f"（共 {len(msgs)} 条对话, 旧全文 search_history 可查）; 下方 JSONL 全量仅给你翻账本"
    )


def _is_interactive() -> bool:
    """stdin/stdout 双 TTY 才算交互 — 确认拍的门 (2026-10-07 续接确认拍契约)。

    非双 TTY (管道/CI/重定向) 必须回落旧行为, 绝不触达交互弹层 (pt_confirm)。
    cli/cli.py argv -c 路径只准经由本函数 + confirm_continuation 接确认拍。
    """
    return bool(sys.stdin.isatty() and sys.stdout.isatty())


async def confirm_continuation(prompt: str, *, default: bool = True) -> Optional[bool]:
    """续接确认拍 (y/n) — /continue 与 argv -c 双入口共用的唯一 seam。

    根因 (2026-10-07): 续接静默执行无确认拍 — 用户没点头就直接续上次任务。
    并发契约: async (唯一 await 点是 pt_confirm); 返回 True/False = 拍板结果,
    None = 非双 TTY (本函数内直接返回, 不 import 不调用 pt_confirm, 调用方回落
    旧静默行为) 或交互下取消 — 调用方用 _is_interactive() 区分这两种 None。
    """
    if not _is_interactive():
        return None
    from cli.pt_app import pt_confirm
    return await pt_confirm(prompt, default=default)


class SessionHandler:
    """会话/上下文管理命令 — 全部委托到已有引擎"""

    def __init__(self, cli):
        self.cli = cli
        # Phase 2 (2026-11-19): 侧栏 3s live 刷新收集器实例槽 (SessionSidebarCollector
        # 或 None)。Thread 一次性语义 — 停了不复用, /switch panel 重开栏再 new 一个。
        self._sidebar_collector = None
        # 会话 → 最新 DIALOG_ROLES 条目缓存 (sid -> entry 或 None)。避免在 3s 轮询
        # 中反复读 JSONL 账本; 同一 handler 实例内复用。
        self._sidebar_latest_cache: dict = {}

    # ── 会话状态辅助 ─────────────────────────────────────────────────

    def _session_dir(self) -> Path:
        return Path.home() / ".xiaolei" / "sessions"

    def _session_id(self) -> str:
        sid = getattr(self.cli, "session_id", None)
        return str(sid) if sid else ""

    def _messages(self) -> list:
        """当前内存态会话历史 (chat_history), 兜底空列表"""
        return list(getattr(self.cli, "chat_history", []) or [])

    # ────────────────────────────────────────────────────────────────
    # /save  — 导出当前会话 (复用 export_dialog)
    # ────────────────────────────────────────────────────────────────

    def handle_save(self, parsed_cmd: ParsedCommand = None):
        """导出当前会话到 ~/Desktop（或 /save <目录>）"""
        from cli.export_dialog import export_session, export_from_store

        # action 全文: 可能是自定义目录, 或空 (默认 ~/Desktop)
        output_dir = (parsed_cmd.action or "").strip() if parsed_cmd else ""
        # 去掉可能残留的 -- 参数行
        if output_dir.startswith("--"):
            output_dir = ""
        sid = self._session_id()
        msgs = self._messages()

        try:
            # 优先走 StandardSessionDB SQLite (有 tool_results 全量)
            try:
                path = export_from_store(sid, output_dir or "~/Desktop")
                print_success(f"◇ 会话已导出 (SQLite): {path}")
                return
            except Exception:
                # SQLite 没有该会话 → 用内存 chat_history
                if not msgs:
                    print_warning("◇ 没有可导出的会话内容")
                    return
                path = export_session(sid, msgs, output_dir=output_dir or "~/Desktop")
                print_success(f"◇ 会话已导出 (内存历史): {path}")
        except Exception as e:
            print_error(f"✗ 导出失败: {e}")

    # ────────────────────────────────────────────────────────────────
    # /compress — 手动压缩上下文 (复用 ContextCompactor)
    # ────────────────────────────────────────────────────────────────

    def handle_compress(self, parsed_cmd: ParsedCommand = None):
        """手动压缩当前会话上下文

        用法:
            /compress          阈值触发 (未达阈值则原样)
            /compress --force  强制全量 L0-L4
        """
        from core.memory.context_compactor import get_compactor
        from core.memory.token_counter import count_messages_tokens

        # force 可能出现在 action (如 "--force") 或 params ("force"=true)
        raw = _joined_command_args(parsed_cmd).lower()
        force = "force" in raw
        msgs = self._messages()

        if not msgs:
            print_warning("◇ 当前没有会话历史, 无需压缩")
            return

        try:
            compactor = get_compactor()
            before = count_messages_tokens(msgs)
            compressed = compactor.compact(list(msgs), force=force)
            after = count_messages_tokens(compressed)
            saved = max(before - after, 0)

            if compressed is not msgs:
                self.cli.chat_history = compressed
            print_success(
                f"◇ 上下文压缩完成: {before}→{after} tokens"
                f"{' (强制全量L0-L4)' if force else ' (阈值触发)'} | 省 {saved} tokens"
            )
            _console.print(
                f"  [{INACTIVE}]压缩统计: {compactor.get_compaction_stats().get('total_compactions', 0)} 次[/{INACTIVE}]"
            )
        except Exception as e:
            print_error(f"✗ 压缩失败: {e}")

    # ────────────────────────────────────────────────────────────────
    # /undo — 回退 N 轮
    # ────────────────────────────────────────────────────────────────

    def handle_undo(self, parsed_cmd: ParsedCommand = None):
        """回退 N 轮会话历史 (一轮 = 最近 N 个 user 消息及其响应)"""
        msgs = self._messages()
        if not msgs:
            print_warning("◇ 当前没有会话历史, 无可回退")
            return

        # 轮数: /undo (1轮) 或 /undo 3 (3轮)
        n = 1
        if parsed_cmd and parsed_cmd.action:
            try:
                n = int(parsed_cmd.action)
            except ValueError:
                print_warning(f"◇ 无效轮数 '{parsed_cmd.action}', 回退 1 轮")
                n = 1

        # 找到第 N 个 user 消息的位置作为截断点
        user_count = sum(1 for m in msgs if m.get("role") == "user")
        if user_count == 0:
            print_warning("◇ 没有 user 消息, 无可回退")
            return
        n = min(n, user_count)
        target_user = user_count - n  # 截断到第 target_user 个 user 消息之前

        cut = 0
        for i, m in enumerate(msgs):
            if m.get("role") == "user":
                cut += 1
                if cut == target_user:
                    keep = msgs[:i]
                    break
        else:
            keep = []

        removed = len(msgs) - len(keep)
        self.cli.chat_history = keep
        print_success(f"◇ 已回退 {n} 轮: 移除 {removed} 条消息, 剩余 {len(keep)} 条")

    # ────────────────────────────────────────────────────────────────
    # /title — 会话标题
    # ────────────────────────────────────────────────────────────────

    def handle_title(self, parsed_cmd: ParsedCommand = None):
        """设置/查看当前会话标题

        用法:
            /title                查看当前标题
            /title <标题文本>     设置标题
        """
        sid = self._session_id() or "main"
        title_file = self._session_dir() / f"{sid}.title"

        text = (parsed_cmd.action or "").strip() if parsed_cmd else ""
        if not text:
            # 查看
            if title_file.exists():
                _console.print(
                    f"◇ [{BOLD}]当前会话标题: {title_file.read_text(encoding='utf-8').strip()}[/{BOLD}]"
                )
            else:
                _console.print(
                    f"◇ [{INACTIVE}]当前会话 ({sid}) 未设置标题, 用 /title <文本> 设置[/{INACTIVE}]"
                )
            return

        # 设置: 本地 title 文件（唯一真相源）+ C10 (2026-11-18) 起不再同步
        # SQLite sessions.meta_json.title（agent 流水已停写 sessions 表；该表只留给
        # web 桥与老会话兼容）。tui_chrome 读的是本地 title 文件（~/.xiaolei/sessions/
        # <sid>.title），这里不写 SQLite 不影响展示。
        self._session_dir().mkdir(parents=True, exist_ok=True)
        title_file.write_text(text, encoding="utf-8")
        print_success(f"◇ 会话 ({sid}) 标题已设为: {text}")

    # ────────────────────────────────────────────────────────────────
    # /branch /fork — ponytail P2 已删除
    # 生成分支快照 ({sid}_b{ts}.json) 无下游消费方, 死功能
    # ────────────────────────────────────────────────────────────────

    def handle_branch(self, parsed_cmd: ParsedCommand = None):
        """已废弃: /branch 于 ponytail P2 删除。"""
        print_warning("◇ /branch 已废弃 (生成分支快照无下游消费方), 请使用 /fork 或 /sessions")
        return

    handle_fork = handle_branch

    # ────────────────────────────────────────────────────────────────
    # /cmds — 分组轮播命令面板 (B 部分: 对标 hermes 输入 / 弹面板)
    # ────────────────────────────────────────────────────────────────

    def handle_cmds(self, parsed_cmd: ParsedCommand = None):
        """弹出可过滤命令菜单, 选中回填输入框 (对标 hermes)。
        由 repl 调用 handle_bare_slash 走完整"回填+继续打参数"链路;
        此方法用于 /cmds 入口 — 非 TTY 降级为静态分组面板。"""
        from cli.command_menu import handle_bare_slash
        from cli.colors import _console as c

        # TTY: 菜单 + 回填 (调用方 repl 已负责执行回填结果, 这里直接转发)
        result = handle_bare_slash(self.cli)
        if result is not None:
            # /cmds 入口: 打印回填结果让 REPL 之外的调用者可见
            c.print(f"  [{CLAUDE}]回填: {result.strip()}[/]")
            return result
        # 非 TTY 或取消 → 静态分组面板兜底
        from cli.command_panel import render_panel_carousel
        try:
            render_panel_carousel(self.cli.command_parser.COMMAND_HELP,
                                  interactive=False)
        except Exception as e:
            print_error(f"✗ 命令面板渲染失败: {e}")
        return None

    # ── 记忆/系统机制命令 ─────────────────────────────────────────────

    def handle_memory(self, parsed_cmd: ParsedCommand = None):
        """/memory — 查看/导出会话记忆摘要 (对标 hermes /memory)。

        /memory         显示当前会话的记忆摘要 (事实 + 关键决策 + 上下文压缩统计)
        /memory export  导出记忆到 ~/Desktop/<会话>.md
        """
        from cli.colors import print_success, print_info, print_warning
        _console = __import__("cli.colors", fromlist=["_console"])._console

        action = (parsed_cmd.action or "").strip().lower() if parsed_cmd else ""

        # 记忆摘要: 从会话历史提取事实 + 压缩统计
        lines = []
        msgs = getattr(self.cli, "chat_history", None) or []
        lines.append(f"会话消息数: {len(msgs)}")
        try:
            from core.memory.context_compactor import get_compactor
            stats = get_compactor().get_compaction_stats()
            lines.append(f"上下文压缩: {stats.get('total_compactions', 0)} 次 "
                         f"(阈值 {stats.get('threshold', '?')})")
        except Exception:
            pass
        try:
            from core.memory.conversation_ledger import stats as ledger_stats
            ls = ledger_stats(self._user_id())
            lines.append(f"对话账本条目: {ls.get('total_entries', 0)}")
        except Exception:
            pass

        if action == "export":
            out = self._export_memory_md()
            print_success(f"记忆已导出: {out}")
        else:
            print_info("\n◇ 会话记忆摘要")
            for l in lines:
                print_info(f"  · {l}")
            print_info("  (用 /memory export 导出到桌面)")
        return None

    def _export_memory_md(self) -> str:
        """导出会话记忆摘要为 markdown 到 ~/Desktop (写保护外, 用真实家目录)。"""
        import os
        from datetime import datetime
        msgs = getattr(self.cli, "chat_history", None) or []
        sid = getattr(self.cli, "session_id", "") or "unknown"
        buf = [f"# 会话记忆 {sid}", f"导出时间: {datetime.now().isoformat(timespec='seconds')}", "",
               f"消息数: {len(msgs)}", ""]
        try:
            from core.memory.conversation_ledger import recent
            for row in recent(self._user_id(), limit=20):
                role = row.get("role", "?")
                content = str(row.get("content", ""))[:200]
                buf.append(f"- **{role}**: {content}")
        except Exception:
            buf.append("(对话账本不可用)")
        out_path = os.path.expanduser(f"~/Desktop/小雷会话记忆_{sid}.md")
        os.makedirs(os.path.dirname(out_path), exist_ok=True)
        with open(out_path, "w", encoding="utf-8") as f:
            f.write("\n".join(buf))
        return out_path

    def handle_ledger(self, parsed_cmd: ParsedCommand = None):
        """/ledger — 检索对话流水账本 (append-only JSONL)。

        /ledger              显示最近 10 条账本
        /ledger <关键词>      全文搜索 (role=tool 行带工具流水元数据)
        /ledger write        只看工具写类操作 (write_file/edit_file 之前做了什么)
        """
        from cli.colors import print_info, print_warning

        raw = _joined_command_args(parsed_cmd)
        keyword = raw.lower()

        try:
            from core.memory import conversation_ledger as ledger
        except Exception as e:
            print_warning(f"对话账本不可用: {e}")
            return None

        if keyword == "write":
            # 工具写类流水 (翻"之前做了什么")
            uid = self._user_id()
            hits = ledger.search("write_file", user_id=uid, limit=20)
            if not hits:
                hits = ledger.search("edit_file", user_id=uid, limit=20)
            print_info("◇ 工具写类流水 (最近)")
            if not hits:
                print_info("  (无记录)")
            for h in hits:
                _self_render_ledger_hit(h)
        elif keyword:
            hits = ledger.search(keyword, user_id=self._user_id(), limit=15)
            print_info(f"◇ 账本搜索 '{keyword}' — {len(hits)} 条命中")
            for h in hits:
                _self_render_ledger_hit(h)
        else:
            recent = ledger.recent(user_id=self._user_id(), limit=10)
            print_info("◇ 最近 10 条对话账本")
            for r in recent:
                _self_render_ledger_row(r)
        return None

    def _user_id(self) -> str:
        """当前用户 ID (fallback default_user, 对齐 feedback 读路径同值)。"""
        return getattr(self.cli, "user_id", "default_user") or "default_user"

    async def handle_continue(self, parsed_cmd: ParsedCommand = None):
        """/continue — 跨会话续接提示 + 确认拍 (显示上次未完成任务的接续上下文)。

        对齐 core/memory/task_continuation.maybe_attach_continuation:
        找最近一条非完成类的 exit_reason, 提示可 -c 续接 + 补什么。

        根因 (2026-10-07): 续接静默执行无确认拍 — 用户没点头就直接续上次任务。
        现契约: async (dispatcher 的 asyncio.iscoroutine 分支自动 await);
        TTY 弹 y/n 确认拍 (confirm_continuation → pt_confirm), y 才真续接;
        非 TTY (管道/CI) 保持旧静默行为 — 只打信息行, 不弹不问不打取消行。
        """
        from cli.colors import print_info, print_warning

        try:
            from core.memory.task_continuation import find_last_unfinished
            hit = find_last_unfinished()
        except Exception as e:
            print_warning(f"续接数据不可用: {e}")
            return None

        if not hit:
            print_info("◇ 没有未完成的会话可续接")
            return None

        exit_reason = hit.get("exit_reason", "?")
        session_id = hit.get("session_id", "?")
        task_title = hit.get("task_title", "") or hit.get("task_summary", "")
        print_info(f"◇ 上次未完成: 会话 {session_id}")
        print_info(f"  退出原因: {exit_reason}")
        if task_title:
            print_info(f"  任务: {task_title[:80]}")
        print_info("  → 用 `python cli.py -c` 续接, 或输入 /continue 查看已抓取的上下文快照")
        ctx = hit.get("continuation_context") or hit.get("data_snapshot")
        if ctx:
            print_info(f"  快照: {str(ctx)[:120]}")

        # ── 2026-10-07 确认拍 (根因: 续接静默执行无确认拍) ──
        # 非 TTY: 不弹不问, 逐字节旧行为 (只留上面信息行);
        # TTY: y/n 拍板 — y 才真续接 (chat_handler 文本标记续接), 取消打消行。
        if not _is_interactive():
            return None
        ok = await confirm_continuation("是否现在续接上次未完成任务？", default=True)
        if ok is True:
            await self.cli.chat_handler.handle_smart_request("继续上次未完成任务")
            return None
        print_info("◇ 已取消续接")
        return None

    # ────────────────────────────────────────────────────────────────
    # /switch — 对话线切换 (对齐 OpenCode ctrl+s / Claude Code switch conversation)
    # ────────────────────────────────────────────────────────────────

    # ── 侧栏对话项行构建 (Phase 3, 2026-11-19: 用 cleaned JSONL 最新条目做行预览) ──
    def _latest_dialog_entry(self, sid: str, uid: str) -> Optional[dict]:
        """某会话的最新 DIALOG_ROLES 条目 (user/assistant/tool), 用于侧栏行预览。

        旧→新顺序取最后一条对话条目; 结果缓存进 _sidebar_latest_cache, 避免
        3s 轮询中反复读 JSONL 账本。
        """
        if sid in self._sidebar_latest_cache:
            return self._sidebar_latest_cache[sid]
        try:
            entries = _cl.session_entries(sid, uid)
            dialog = [e for e in entries if str(e.get("role", "")) in _cl.DIALOG_ROLES]
            latest = dialog[-1] if dialog else None
        except Exception:
            latest = None
        self._sidebar_latest_cache[sid] = latest
        return latest

    def _sidebar_dialog_row(self, it: dict, current_sid: str,
                            latest: Optional[dict]) -> dict:
        """把 overview item + 最新对话条目 格式化为侧栏对话项行.

        行文本: {mark} {sid[:8]} {role_label}│ {content}  [ts]
        无对话条目时回退到会话标题.
        """
        sid = str(it.get("id"))
        is_current = sid == current_sid
        mark = "● " if is_current else "○ "

        if latest:
            role = str(latest.get("role", ""))
            content = str(latest.get("content") or "")
            ts = str(latest.get("ts") or "")[:16]
            label = {"user": "你", "assistant": "助手", "tool": "⚙"}.get(role, role)
            ts_part = f" [{ts}]" if ts else ""
            line = f"{mark}{sid[:8]} {label}│ {content}{ts_part}"
        else:
            title = (it.get("title") or "(无标题)").replace("\n", " ")
            line = f"{mark}{sid[:8]} {title}"

        return {
            "sid": sid,
            "line": line,
            "active": is_current,
            "role": str(latest.get("role", "")) if latest else "",
            "ts": str(latest.get("ts") or "") if latest else "",
        }

    def _switch_panel_enter(self, mgr, rest: str):
        """`/switch panel` — 开持久化会话侧栏 (TUI 左栏, 开完不消失; 2026-11-19 Phase 1)。

        侧栏数据在**命令时**灌 (本层允许查库: session_overview), 渲染期
        pt_app.session_sidebar_lines 只读灌好的 _session_rows 快照 (渲染红线)。
        /switch panel close 收起。

        返回:
          - _SWITCH_PANEL_DONE: 已开/已关/用户取消 — 不需要再切换
          - sid 字符串: 非 TUI / 窄终端开不了栏 → 回落 picker 选中, 调用方继续
            走「切换到指定会话」(与裸 /switch 同口径, 不新造切换逻辑)
        """
        from cli import tui_bridge
        sess = tui_bridge.active_session()
        current_sid = getattr(self.cli, "session_id", "") or ""
        close = rest.strip().lower() in ("close", "off", "收起")

        panel_open = (sess is not None
                      and getattr(sess, "open_session_sidebar", None) is not None)
        if panel_open and close:
            sess.toggle_session_sidebar()
            self._stop_sidebar_collector()
            print_info("◇ 会话侧栏已收起 (左栏回到纯主区)")
            return _SWITCH_PANEL_DONE
        if panel_open and not close:
            overview = mgr.session_overview(limit=20, include_empty=False,
                                            include_children=True,
                                            project_id=_session_project_id())
            items = overview.get("items") or []
            uid = self._user_id()
            # 行由 cleaned JSONL 最新对话条目格式化 (role/ts 用于渲染期上色),
            # 侧栏实际内宽更窄, 渲染期 _ellipsize_disp 负责 CJK 安全省略。
            rows = [self._sidebar_dialog_row(it, current_sid,
                                             self._latest_dialog_entry(str(it.get("id")), uid))
                    for it in items]
            if sess.open_session_sidebar(rows, active_sid=current_sid):
                self._start_sidebar_collector(sess, mgr)
                print_info(
                    f"◇ 会话侧栏已开 (左栏常驻, {len(rows)} 条会话 · 3s 自动刷新) · "
                    f"点行切换 · 收起: /switch panel close")
                return _SWITCH_PANEL_DONE
            # 窄终端开不了 → 回落 picker (下面)
            print_warning("◇ 终端过窄 (<100 列), 会话侧栏不开; 回落到列表选择器")

        # 非 TUI / 窄终端: 与裸 /switch 同口径回落
        handled, picked = _pick_session(mgr, current_sid, include_children=True)
        if not handled:
            _render_session_overview(mgr, current_sid, include_children=True)
            return _SWITCH_PANEL_DONE
        if not picked:
            return _SWITCH_PANEL_DONE        # ESC 取消: 什么都不做
        return picked

    # ── 侧栏 3s live 刷新收集器 (Phase 2, 2026-11-19; cli/session_sidebar_refresh) ──

    def _sidebar_poll(self, sess, mgr) -> list:
        """收集器线程闭包: 查库 + 行格式化 (命令层数据面, 允许 DB 读) →
        [{"sid","line","active","role","ts"}]。DB 读发生在这条后台线程里;
        渲染路径 (pt_app.session_sidebar_lines) 仍只读灌好的 _session_rows
        快照。最新对话条目经 _latest_dialog_entry 缓存, 3s 轮询内不重复读账本."""
        cur = getattr(self.cli, "session_id", "") or ""
        uid = self._user_id()
        ov = mgr.session_overview(limit=20, include_empty=False,
                                  include_children=True,
                                  project_id=_session_project_id())
        items = ov.get("items") or []
        return [self._sidebar_dialog_row(it, cur,
                                         self._latest_dialog_entry(str(it.get("id")), uid))
                for it in items]

    def _start_sidebar_collector(self, sess, mgr) -> None:
        """开栏成功后起 3s 轮询收集器 (已存活不重复点火)。

        线程一次性 (CPython Thread): 关了/退了不许复用旧实例, close 后重开栏
        走这里 new 一个。on_update 绑 PTApp 的**线程安全** live 口
        update_session_sidebar_live (只刷快照+invalidate, 不重建布局)。
        """
        if getattr(sess, "update_session_sidebar_live", None) is None:
            return                              # 老 PTApp 桩: 无 live 口, 不起线程
        from cli.session_sidebar_refresh import SessionSidebarCollector
        cur = getattr(self, "_sidebar_collector", None)
        if cur is not None and cur.is_alive():
            return
        c = SessionSidebarCollector(
            lambda: self._sidebar_poll(sess, mgr),
            lambda rows, sid: sess.update_session_sidebar_live(rows, sid),
            interval=3.0)
        c.start()
        self._sidebar_collector = c

    def _stop_sidebar_collector(self) -> None:
        """收起栏 / 会话收尾时停收集器 (有界 stop, 到上界不挂死)。"""
        c = getattr(self, "_sidebar_collector", None)
        if c is not None:
            c.stop()
        self._sidebar_collector = None

    # ── CC 式 6-tab 会话面板 (Phase 3, 2026-11-19; cli/session_panel_view) ──

    def _switch_cc_panel_enter(self, mgr, rest: str):
        """`/switch cc [搜索词]` — CC 式 6-tab 会话面板 (blocking 模态, Phase 3)。

        TUI: 走既有 custom_panel_blocking 通道 (与 /plugin 同一套壳), provider
        CCStyleSessionPanel 数据全从命令时灌好的 state 进 (session_overview 快照
        + exit_reason 注入 + compute_stats), 渲染/按键路径纯内存 (红线)。
        详情 ENTER 的 close 值 = sid 字符串 → 返回它, 调用方落下方直接切换
        (与侧栏点行 / 裸 /switch 同一入口, 不新造切换逻辑, 切换后 C11 全量
        历史渲染 + 侧栏高亮随动照旧)。
        非 TUI / ESC: _SWITCH_PANEL_DONE (回落文本列表 / 什么都不做)。

        返回: _SWITCH_PANEL_DONE | sid 字符串
        """
        from cli import tui_bridge
        sess = tui_bridge.active_session()
        current_sid = getattr(self.cli, "session_id", "") or ""
        can_panel = (sess is not None
                     and getattr(sess, "custom_panel_blocking", None) is not None)
        if not can_panel:
            # 非 TUI 回落: 与 panel 动词同口径的文本总览 (不破裸 /switch 守卫)
            _render_session_overview(mgr, current_sid, include_children=True)
            print_info("  · CC 式 6-tab 面板需要全屏 TUI 环境 (python cli.py); "
                       "当前环境已回落文本列表")
            return _SWITCH_PANEL_DONE

        items = [dict(it) for it in
                 (mgr.session_overview(limit=200, include_empty=False,
                                        include_children=True,
                                        project_id=_session_project_id())
                   .get("items") or [])]
        _join_exit_reasons(items)
        state = {"items": items, "current_sid": current_sid,
                 "search": str(rest or "").strip()}
        from cli.session_panel_view import CCStyleSessionPanel, compute_stats
        state["stats"] = compute_stats(items, days=7)
        panel = CCStyleSessionPanel(state)

        val = sess.custom_panel_blocking(panel)
        if isinstance(val, str) and val:
            return val                          # 详情 ENTER → 切进该会话
        print_info("◇ CC 式会话面板已关闭 (未切换)")
        return _SWITCH_PANEL_DONE

    def handle_switch(self, parsed_cmd: ParsedCommand = None):
        """/switch — 对话线切换 (跨 C 线对话, 对齐 OpenCode/Claude Code)

        用法:
            /switch                  打开会话选择器 (↑↓ 选 · 回车进入 · / 搜索),
                                     非终端环境回落为文本列表 (只有 1 条时直接切)
            /switch <thread_id>      直接切换到指定会话 (id 可只写前几位)
            /switch --list           列出最近 15 条真实会话 (含在跑的任务)
            /switch --running        只看在跑的 (running/active)
            /switch --all            含子任务与空会话 (50 条)
            /switch --prune          把陈旧「进行中」(>15 分钟没动静) 标记为「未完成」
            /switch --new [名称]     创建新对话线并切换
            /switch --delete <id>    删除对话线
            /switch --archive <id>   归档对话线 (软删除)
            /switch --unarchive <id> 取消归档
            /switch --panel          (已移除) 不再保留会话历史侧栏
            /switch cc [搜索词]     (已移除) 不再保留 CC 会话面板
        """
        from core.conversation_threads import load_thread_messages, load_session_view

        # 使用 CLI 实例的 thread_manager (支持测试注入真管理器); 裸 MagicMock 的
        # "假管理器" 会被 _resolve_thread_manager 挡掉并回落到单例。
        mgr = _resolve_thread_manager(self.cli)

        raw = _joined_command_args(parsed_cmd)
        verb, rest = _split_verb(raw)

        # 网页端会话补桥 (2026-10-26): 网页默认轻引擎只写 ui_sessions.json,
        # 不补的话 /switch 永远说“会话不存在”。管理类动词不补, 避免刚删完又被加回来。
        if verb not in ("new", "delete", "archive", "unarchive", "prune"):
            _n = _sync_web_sessions(mgr)
            if _n:
                print_info(f"  · 已从网页端同步 {_n} 条消息到会话库")

        # ── 创建新对话线 ──
        if verb == "new":
            thread = mgr.create_thread(name=rest)
            self.cli.session_id = thread.thread_id

            # 清空当前 chat_history (新对话线从空白开始)
            self.cli.chat_history = []

            print_success(
                f"◇ 已创建新对话线: {thread.thread_id} ({thread.display_name})\n"
                f"  · 状态: 活跃 | 消息: 0 | 模型: {thread.model_override or '默认'}\n"
                f"  · 切换到旧对话线: /switch {thread.thread_id[:4]}..."
            )
            return None

        # ── 列出会话 (2026-10-19: 直接读真实会话, 含在跑的任务) ──
        #      /switch --list           最近 15 条有内容的顶层会话
        #      /switch --running        只看在跑的 (running/active)
        #      /switch --all            连子任务与空会话一起看 (50 条)
        if verb in ("list", "running", "all"):
            flags = rest.lower()
            _render_session_overview(
                mgr,
                getattr(self.cli, "session_id", "") or "",
                only_running=(verb == "running") or ("--running" in flags),
                include_all=(verb == "all") or ("--all" in flags),
            )
            return None

        # ── 回收陈旧的「进行中」(2026-10-19) ──
        # 进程被硬杀/硬超时/Ctrl-C 时走 asyncio.CancelledError (BaseException,
        # `except Exception` 拦不住) → 会话行永远停在 running。这里幂等收拾:
        # 只动 status='running' 且超过 15 分钟没动静的行, 真跑完的不受影响。
        if verb == "prune":
            n = mgr.reclaim_stale()
            if n:
                print_success(f"◇ 已回收 {n} 条陈旧的「进行中」→「未完成」(超过 15 分钟没动静)")
            else:
                print_info("◇ 没有需要回收的会话 (没有超过 15 分钟没动静的「进行中」)")
            return None

        # ── 删除对话线 ──
        if verb == "delete":
            target_id = rest
            if not target_id:
                print_warning("◇ 用法: /switch --delete <对话线ID>")
                return None

            # cascade_messages=True: 连消息行一起删 —— session 行删掉后那些行再没有
            # 任何 CLI 路径能读到, 留着就是孤儿 (2026-10-19 真跑发现原先一条没删)
            if mgr.delete_thread(target_id, cascade_messages=True):
                print_success(f"◇ 已删除对话线 {target_id}")
                if target_id == self.cli.session_id:
                    print_warning(f"  · 当前对话线被删除, session_id 已清空")
                    self.cli.session_id = ""
                    self.cli.chat_history = []
            else:
                print_warning(f"◇ 对话线 {target_id} 不存在或已删除")
            return None

        # ── 归档对话线 ──
        if verb == "archive":
            target_id = rest
            if not target_id:
                print_warning("◇ 用法: /switch --archive <对话线ID>")
                return None

            if mgr.archive_thread(target_id):
                print_success(f"◇ 已归档对话线 {target_id} (软删除, 保留消息)")
            else:
                print_warning(f"◇ 对话线 {target_id} 不存在")
            return None

        # ── 取消归档 (归档的反操作, 2026-10-19 补: 原先归档有去无回) ──
        if verb == "unarchive":
            target_id = rest
            if not target_id:
                print_warning("◇ 用法: /switch --unarchive <对话线ID>")
                return None

            if mgr.unarchive_thread(target_id):
                print_success(f"◇ 已取消归档对话线 {target_id} (回到列表)")
            else:
                print_warning(f"◇ 对话线 {target_id} 不存在")
            return None

        # ── 会话历史侧栏 / CC 式 6-tab 面板已移除 (2026-12-10 用户拍板) ──
        # 不保留会话历史列表，直接搜历史即可；只保留智能体 (fleet view) 视图。
        if verb in ("panel", "sidebar", "cc"):
            print_warning("◇ 会话历史侧栏 / CC 会话面板已移除 (不保留会话历史列表)。"
                          " 可用 /switch <id> 直接切会话，或 ctrl+f 查智能体活动流。")
            return _SWITCH_PANEL_DONE
        else:
            # ── 切换到指定会话 ──
            target_id = raw.strip()
        if not target_id:
            # 裸 `/switch` (2026-10-20 用户要求): 真终端里开 TUI 列表, ↑↓ 选 +
            # 回车直接进入, 不用记 id (对齐 OpenCode 的 session picker)。
            # 非双 TTY (管道/CI) 回落文本列表 —— 脚本与测试口径不变。
            handled, picked = _pick_session(
                mgr, getattr(self.cli, "session_id", "") or "",
                include_children=True)
            if handled:
                if not picked:
                    return None          # ESC 取消: 什么都不做, 别甩一屏列表
                target_id = picked           # 落到下面的直接切换
            else:
                # 只有 1 条可切时直接切 (兼容旧的"唯一对话线自动选"),
                # 其余情况打印真实会话列表 —— "敲一下就看到在执行哪些任务"。
                overview = mgr.session_overview(limit=15, include_children=True,
                                                project_id=_session_project_id())
                # 子代理会话 (is_child) 不自动切 —— 顶层线只有 1 条时才自动选,
                # 避免"敲一下 /switch 就跳进别人的子任务"。
                top_items = [it for it in overview["items"] if not it.get("is_child")]
                if len(top_items) == 1:
                    target_id = top_items[0]["id"]             # 落到下面的直接切换
                else:
                    _render_session_overview(mgr, getattr(self.cli, "session_id", "") or "",
                                             overview=overview, include_children=True)
                    return None

        # 直接指定 ID 切换 (支持**前缀**: /switch 823d —— 列表提示一直是这么写的,
        # 但以前 switch_to 只做精确匹配, 前 4 位根本切不过去, 2026-10-19 补上)
        resolved, candidates = mgr.resolve_session_id(target_id)
        if resolved is None and not candidates:
            # 网页端刚点“新会话”、还没说话的空会话：批量补桥故意跳过空壳，
            # 但用户明确 /switch <id> 时应该能切进去 → 按 id 定向补一行再解析。
            try:
                from core.ui_session_bridge import import_ui_session

                if import_ui_session(target_id, db=mgr._db):
                    resolved, candidates = mgr.resolve_session_id(target_id)
            except Exception as e:  # noqa: BLE001 — 补桥失败仍走原提示
                logger.debug("网页端空会话定向同步跳过: %s", e)
        if resolved is None:
            if candidates:
                print_warning(f"◇ 前缀 '{target_id}' 匹配到 {len(candidates)} 条会话, 请再写长一点:")
                for c in candidates[:8]:
                    print_info(f"    · {c}  {mgr.session_title(c)[:40]}")
            else:
                print_warning(f"◇ 会话 {target_id} 不存在")
                print_info("  可用会话 (最近 5 条):")
                for it in mgr.session_overview(limit=5,
                                               project_id=_session_project_id())["items"]:
                    _lbl = escape(f"[{it['label']}]")
                    print_info(f"    · {it['id']}  {_lbl}  {escape(str(it['title'][:40]))}")
            return None
        target_id = resolved

        try:
            thread = mgr.switch_to(target_id, load_history=True)
        except ValueError:
            print_warning(f"◇ 会话 {target_id} 不存在")
            return None

        self.cli.session_id = thread.thread_id
        # 会话侧栏快照跟上 (若开着, 2026-11-19 Phase 1): 高亮新的当前会话行 —
        # 纯内存刷新, 不读盘不查库 (渲染红线只约束渲染期, 这里是命令层收尾)。
        try:
            from cli import tui_bridge
            _panel_sess = tui_bridge.active_session()
            if (_panel_sess is not None
                    and getattr(_panel_sess, "refresh_session_sidebar_active", None) is not None):
                _panel_sess.refresh_session_sidebar_active(thread.thread_id)
        except Exception:
            pass
        # 2026-10-29: 任何一次会话切换都先清掉"子代理视角"标记 —— `/agent enter`
        # 会在切换成功后再把它设回去, 顺序保证切走就自动退视角。
        try:
            self.cli.subagent_focus = None
        except Exception:
            pass
        # 2026-10-29 (用户: "Switch 也是一样的"): 直接 `/switch <子代理 id>` 与
        # `/agent enter` 等价 —— 只要目标会话挂了父指针, 就当子代理视角处理,
        # 底栏出 `⛨ sub xxxxxxxx`, 敲字就是接着它干。
        _parent = str(getattr(thread, "parent_id", "") or "")
        if _parent:
            try:
                self.cli.subagent_focus = {
                    "session_id": thread.thread_id,
                    "parent": _parent,
                    "state": str(thread.status or ""),
                    "task": str(thread.task_summary or thread.display_name or ""),
                }
            except Exception:
                pass
            print_info(
                f"  ⛨ 这是子代理会话（父 {_parent}）—— 继续敲字 = 接着它干；"
                f"回主会话: /agent exit"
            )
            # 查子代理最近流水: 终态直接铺快照 (不轮询, 不卡输入框)。
            # 在跑的不铺全量 (防长任务刷屏), 只提示用 /agent watch <sid> 实时跟。
            try:
                from cli.subagent_view import _TERMINAL_STATES, _subagent_state, print_transcript_once
                _st = str(_subagent_state(thread.thread_id) or thread.status or "")
                if _st in _TERMINAL_STATES:
                    print_transcript_once(thread.thread_id, limit=40, full=False)
                else:
                    print_info(f"  · 它还在跑（{_st}）— 实时看: /agent watch {thread.thread_id}")
            except Exception:
                pass

        # 加载历史到 chat_history (tail=True: 长会话要的是最近 200 条, 不是最早 200 条)
        # C2 / JSONL 单一真相源: 先读 JSONL 账本全量事件流；老会话（账本零条目）
        # 才回落 SQLite 兜底（backfill 已于 C10 退役，不抬账本）。switch_to 的元数据
        # bookkeeping 不动。
        try:
            msgs = load_session_view(
                thread.thread_id, limit=200, user_id=self._user_id())
        except Exception:
            msgs = []
        if not msgs:
            msgs = load_thread_messages(thread.thread_id, limit=200, db=mgr._db, tail=True)

        # ── 2026-11-20 (用户拍板): 切会话后历史压缩 ──
        # 根因: 旧任务全文被回灌进 chat_history → _prior_conversation_block 把它
        # 塞进新任务包 → goal_store.load_unfinished_goal 包含匹配误命中旧任务。
        # 修法: 把历史压成"上次任务 X (已完成/未完成)"一句 + 最近 2 条人话,
        # 旧任务全文不进模型, 模型需要时靠 search_history 翻账本。
        raw_hist = [
            {"role": m["role"], "content": m["content"]}
            for m in msgs
        ]
        self.cli.chat_history = _compress_switched_session_history(
            raw_hist,
            status=str(thread.status or ""),
            task=(thread.task_summary or thread.display_name or ""),
        )

        # 恢复模型覆盖 (如果该对话线有固定模型)
        if thread.model_override:
            try:
                model_name = thread.model_override.get("model", "")
                if model_name:
                    from cli.task_handler import TaskHandler
                    # 调用现有的 /model 命令逻辑 (通过 handler_map)
                    # 简化: 直接打印提示
                    print_info(f"  · 模型: {model_name} (该对话线固定)")
            except Exception:
                pass

        # 状态翻人话 + 任务标题: 让用户知道"我切进了个什么东西、还能不能接着干"
        from core.conversation_threads import describe_session_status
        label, stale = describe_session_status(thread.status, thread.last_active_at or "")
        title = mgr.session_title(thread.thread_id)
        stale_note = " (疑似已断, 接着说要继续即可)" if stale else ""

        # 先把"给人看"的流水取出来 (后面要用它的最后时间)
        try:
            from core.conversation_threads import session_transcript
            window = session_transcript(thread.thread_id, limit=10, db=mgr._db)
        except Exception as e:
            window = []
            print_warning(f"  (历史展示失败: {e})")
        # 最后一条**消息**的时间 (2026-10-20): 不能用 thread.last_active_at ——
        # `switch_to` → `_touch_thread` 会把 last_active_ts 刷成"刚刚", 于是一个
        # 昨天就结束的任务会显示"最后活跃: 现在", 反而误导。
        last_msg_at = (window[-1].get("created_at") if window else "") or ""

        # "2 条对话 vs 10 行"要解释清楚 (2026-10-20 用户困惑点: 一个 10 行的会话
        # 里 8 行是工具流水, 只回灌 2 条人话 -> 用户以为切换没生效)
        skipped = max(0, (thread.message_count or 0) - len(msgs))
        print_success(
            f"◇ 已切换会话 {thread.thread_id}" + (f" — {title[:44]}" if title else "") + "\n"
            f"  · 状态: {label}{stale_note}\n"
            f"  · 历史: 共 {thread.message_count} 行 → 回灌 {len(msgs)} 条对话"
            + (f" (工具流水/占位行 {skipped} 条不进模型)" if skipped else "")
            + f" · {thread.turn_count} 轮\n"
            f"  · 最后一条消息: {last_msg_at[:19] if last_msg_at else '?'}"
        )
        # 2026-11-20 (用户现场「切了会话怎么没看到压缩」): 压缩发生在喂模型的
        # chat_history 上, 不打印。门槛命中时补一句明示, 免得用户以为"没压"。
        _cnote = _compression_note(raw_hist, status=str(thread.status or ""))
        if _cnote:
            print_info(_cnote)

        # ── 把完整历史日志铺到屏幕上 (C11 / 用户现场: /switch 或左键切换会话后，
        #    直接跳进去，显示该会话在 JSONL 账本里完完整整的全部历史日志，
        #    对齐 OpenCode / Claude Code 左侧选会话直接跳进去的体验) ──
        from cli.tui_bridge import _tui_log_buffer

        _uid = self._user_id()
        if not isinstance(_uid, str) or not _uid:  # 守测试里的 MagicMock cli
            _uid = "default_user"
        _entries = _cl.session_entries(target_id, _uid)  # 旧 → 新，全部条目
        _lb = _tui_log_buffer()

        # 方案 B：执行流程快照（kind="execution_flow"）
        # 任务完成时 react_core 写入 kind="execution_flow" 条目，C11 直接渲染完整页面。
        # 向后兼容：历史数据无 execution_flow 时回落原来的碎片重组渲染。
        _snapshot_entry = None
        for _e in _entries:
            if str(_e.get("kind", "")) == "execution_flow":
                _snapshot_entry = _e
                break

        if _snapshot_entry is not None:
            # 渲染快照完整页面（替代碎片条目渲染）
            if _lb is not None:
                try:
                    from cli import tui_bridge as _tb
                    _rv = _tb.active_session()
                    if (_rv is not None and getattr(_rv, "reset_log_view", None) is not None):
                        _rv.reset_log_view()
                except Exception:
                    pass
                _lb.append_line(f"=== 会话 {target_id} 执行流程快照（kind=execution_flow）===")
                _meta = _snapshot_entry.get("meta") or {}
                _task_name = str(_meta.get("task_name", ""))
                _thinking = _meta.get("thinking") or {}
                _session_status = str(_meta.get("session_status", ""))
                _saved_result = str(_meta.get("saved_result", ""))
                _memory_inject = _meta.get("memory_inject") or {}
                _work_memory = str(_meta.get("work_memory", ""))
                _react_mode = str(_meta.get("react_mode", ""))
                _content = str(_snapshot_entry.get("content") or "")

                if _task_name:
                    _lb.append_line(f"💭 Thinking · {_task_name}")
                if _work_memory:
                    _lb.append_line(f"📋 工作记忆: {_work_memory}")
                _lb.append_line(f"◇ Session {target_id[:8]}... → {_session_status}")
                _lb.append_line(f"[Agent]     ◇ {_react_mode}")
                _tc = _memory_inject.get("total_chars", 0)
                if _tc:
                    _st = _memory_inject.get("short_term", 0)
                    _pf = _memory_inject.get("profile", 0)
                    _an = _memory_inject.get("agent_notes", 0)
                    _vt = _memory_inject.get("vector", 0)
                    _lb.append_line(
                        f"🧠 记忆: {_tc} 字符已注入 [分层] short_term:{_st}字 | profile:{_pf}字 | agent_notes:{_an}字 | vector:{_vt}字")
                _ts_val = _thinking.get("think_s", 0)
                _tl = _thinking.get("tools", 0)
                _su = _thinking.get("success", 0)
                _fa = _thinking.get("failed", 0)
                _sb = _thinking.get("subagent", 0)
                _rn = _thinking.get("round", 0)
                _mr = _thinking.get("max_round", 10)
                _lb.append_line(f"[{_ts_val}] · 思考{_ts_val}s·工具{_tl}次·成功{_su}/失败{_fa}·子代理{_sb}·轮次{_rn}/{_mr}")
                if _saved_result:
                    _lb.append_line(f"◇ Saved result to {_saved_result}")
                _lb.append_line(f"🧠 记忆: 已持久化当前对话")
                if _content:
                    _lb.append_line("")
                    for _line in _content.split("\n"):
                        if _line.strip():
                            _lb.append_line(_line)
                _tasks = _meta.get("tasks") or []
                for _i, _t in enumerate(_tasks, 1):
                    _lb.append_line("")
                    _lb.append_line(f"{i}. {_t.get('name', '(无)')}（{_t.get('time', '')}）")
                    if _t.get("input"):
                        _lb.append_line(f"   输入：{_t['input']}")
                    if _t.get("output"):
                        _lb.append_line(f"   输出：{_t['output']}")
                    if _t.get("result"):
                        _lb.append_line(f"   结果：{_t['result']}")
                    _st_tag = {"success": "✅ success", "failed": "❌ failed"}.get(_t.get("status", ""), "⚠️ unknown")
                    _lb.append_line(f"   {_st_tag}")
            else:
                print_info(f"◇ 会话 {target_id} 执行流程快照（kind=execution_flow）:")
                _meta = _snapshot_entry.get("meta") or {}
                _task_name = str(_meta.get("task_name", ""))
                _content = str(_snapshot_entry.get("content") or "")
                if _task_name:
                    print_info(f"💭 Thinking · {_task_name}")
                if _content:
                    for _line in _content.split("\n"):
                        if _line.strip():
                            print_info(_line)

        if _entries and _snapshot_entry is None:
            # ── 清洗：只保留人话/助手话/工具流水，剔除 llm_round 等机器内部记录 ──
            # 白名单走账本单一来源 DIALOG_ROLES (gap 6 收敛; 与
            # conversation_threads._HISTORY_ROLES 的模型回灌口径不同, 勿混用)
            _clean = [e for e in _entries if str(e.get("role", "")) in _cl.DIALOG_ROLES]
            _n_clean = len(_clean)

            if _clean:
                # JSONL 有可清洗后的对话数据：铺完整历史 (C11)
                if _lb is not None:
                    # C11 语义 = **替换**不是追加: 铺之前先清掉日志区旧内容 + 归零
                    # 上翻 (跳底), 否则新会话全量历史堆在旧会话日志尾部, 用户正
                    # 上翻时锚定 scroll_back 还回不到底。PTApp 线程安全口
                    # (命令层 worker 线程调用; 非全屏 no-op, 异常吞掉)。
                    try:
                        from cli import tui_bridge as _tb
                        _rv = _tb.active_session()
                        if (_rv is not None
                                and getattr(_rv, "reset_log_view", None) is not None):
                            _rv.reset_log_view()
                    except Exception:
                        pass
                    # 全屏 TUI：直接落进日志缓冲，主面板立即渲染完整历史
                    _lb.append_line(
                        f"=== 会话 {target_id} 完整历史日志（JSONL 全量，共 {_n_clean} 条对话）===")
                    for _e in _clean:
                        _role = str(_e.get("role", ""))
                        _ts = str(_e.get("ts") or "")[:16]
                        _content = str(_e.get("content") or "")
                        if not _content:
                            continue
                        # 清洗编排注入的 <workflow_context> 等系统 XML 标签，
                        # 避免历史日志里漏出机器内部标记
                        _content = re.sub(
                            r"<workflow_context\b[^>]*>.*?</workflow_context>",
                            "", _content, flags=re.S,
                        )
                        _content = _content.replace("<workflow_context>", "").replace("</workflow_context>", "")
                        if not _content.strip():
                            continue
                        # 身份标识与时间戳已关闭：只保留内容本身
                        # 按换行符拆成多行落屏，避免 \n 被渲染成 ^J
                        for _line in _content.split("\n"):
                            if not _line.strip():
                                continue
                            _lb.append_line(f"    {_line}")
                else:
                    # 非 TUI：普通终端打印完整历史
                    print_info(
                        f"◇ 会话 {target_id} 完整历史日志（JSONL 全量，共 {_n_clean} 条对话）:")
                    for _e in _clean:
                        _content = str(_e.get("content") or "")
                        if not _content:
                            continue
                        _content = re.sub(
                            r"<workflow_context\b[^>]*>.*?</workflow_context>",
                            "", _content, flags=re.S,
                        )
                        _content = _content.replace("<workflow_context>", "").replace("</workflow_context>", "")
                        if not _content.strip():
                            continue
                        # 身份标识与时间戳已关闭：只保留内容本身
                        print_info(f"  {_content}")
            else:
                # 账本里只有机器记录（llm_round 等），没有人话/助手话/工具流水：
                # 回落旧的 session_transcript 压缩显示（与下方 JSONL 为空的分支共用）
                if window:
                    n_tool = sum(1 for w in window if w.get("role") == "tool")
                    more = max(0, (thread.message_count or 0) - len(window))
                    tail = f", 工具 {n_tool} 条" if n_tool else ""
                    print_info(f"  ── 上次对话 ── 最近 {len(window)} 条{tail}"
                               + (f" (更早还有 {more} 行)" if more else ""))
                    text_budget = max(24, _term_width() - 14)
                    for w in window:
                        # 身份标识已关闭：只保留内容本身（颜色仍按角色区分）
                        role = w.get("role")
                        if role == "user":
                            color = "cyan"
                        elif role == "assistant":
                            color = "green"
                        else:
                            color = "grey50"
                        line = f"    {_fit_cells(str(w.get('text') or ''), text_budget)}"
                        print_color(escape(line), color=color)
        else:
            # JSONL 为空（老会话尚未 backfill）：回落旧的 session_transcript 压缩显示
            if window:
                n_tool = sum(1 for w in window if w.get("role") == "tool")
                more = max(0, (thread.message_count or 0) - len(window))
                tail = f", 工具 {n_tool} 条" if n_tool else ""
                print_info(f"  ── 上次对话 ── 最近 {len(window)} 条{tail}"
                           + (f" (更早还有 {more} 行)" if more else ""))
                text_budget = max(24, _term_width() - 14)
                for w in window:
                    role = w.get("role")
                    if role == "user":
                        who, color = "你  ", "cyan"
                    elif role == "assistant":
                        who, color = "助手", "green"
                    else:
                        who, color = "⚙  ", "grey50"
                    # 内容是动态文本 → 必须 escape, 否则 rich 把 [xxx] 当样式吃掉
                    line = f"    {who} │ {_fit_cells(str(w.get('text') or ''), text_budget)}"
                    print_color(escape(line), color=color)

        print_info("  · 接着说话 = 继续这个会话/任务 (消息会记在同一条会话里)")
        return None

    # ── 机制命令: 系统已有机制的 CLI 暴露 (对齐 OpenCode ctrl+s / /init) ──

    def handle_sessions(self, parsed_cmd: ParsedCommand = None):
        """/sessions — 会话列表 (2026-10-19 起与 /switch **读同一本账**: sessions 表)。

        为什么改: 以前 /sessions 读 `sessions/index.json` (老账本, 只收
        status=completed 的 308 条), 而 /switch 读 sessions 表 —— 两边 id 格式都
        不同, 在 /sessions 里看到的名字拿去 /switch **根本切不过去**。用户要的是
        "在一个地方看到所有会话 / 在跑的任务, 然后切进去接着干", 所以统一到表上。

        /sessions                最近 15 条真实会话 (含在跑的任务)
        /sessions <关键词...>     每个词都要命中 (AND)
        /sessions --running      只看在跑的
        /sessions --all          含子任务与空会话 (50 条)
        /sessions --index        老账本 sessions/index.json (仅记录, 切不进去)
        """
        raw = _joined_command_args(parsed_cmd)
        low = raw.lower()

        if "--index" in low:
            return self._render_legacy_index()

        mgr = _resolve_thread_manager(self.cli)
        _n = _sync_web_sessions(mgr)
        if _n:
            print_info(f"  · 已从网页端同步 {_n} 条消息到会话库")
        only_running = "--running" in low
        include_all = "--all" in low

        # 多词 = **AND** (每个词都要命中)。2026-10-19 前: 只取 action(第一个词),
        # "修复 编辑" 的 "编辑" 被吞; 若改成"整串子串匹配", "修复 编辑" 作为
        # 整串几乎匹配不到任何会话 → 比只搜第一个词还糟。所以按词拆开 AND。
        #
        # 过滤交给 session_overview(terms=...), **必须**在截断之前做: 初版是
        # "先取最近 15 条再在这里过滤", 命中排 16 位之后就报"没有匹配" ——
        # 明明库里有的会话查不到, 用户只会觉得命令坏了。
        terms = [t for t in raw.split() if not t.startswith("--")]
        overview = mgr.session_overview(
            limit=50 if include_all else 15,
            include_children=include_all,
            include_empty=include_all,
            only_running=only_running,
            terms=terms or None,
            project_id=_session_project_id(include_all),
        )

        if terms:
            if not overview["items"]:
                print_info(f"◇ 没有匹配「{' '.join(terms)}」的会话")
                print_info("  · 换个词试试, 或用 /recall <关键词> 做语义检索")
                return None
            _render_session_overview(
                mgr, getattr(self.cli, "session_id", "") or "",
                only_running=only_running, include_all=include_all,
                overview=overview, scope_label=f"会话 (关键词: {' '.join(terms)})",
                filtered=True,
            )
            return None

        _render_session_overview(
            mgr, getattr(self.cli, "session_id", "") or "",
            only_running=only_running, include_all=include_all, overview=overview,
        )
        return None

    def _render_legacy_index(self):
        """老账本 (`sessions/index.json`) — 只读入口, 明确标注"切不进去"。

        为什么留这个入口 (2026-10-19): 统一到 sessions 表之后, 老索引里仍有
        一批会话不在表里 (生产库实测 454 条里 137 条), 若直接"看不见了"就是
        静默的可见性回退。留一个只读出口, 既不丢也不骗 (名字与表里的 id 不同源,
        所以这里**不**提供切换)。
        """
        try:
            from core.memory.session_manager import session_root
            path = session_root() / "index.json"
            if not path.exists():
                print_warning("◇ 没有老索引 (sessions/index.json)")
                return None
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception as e:
            print_warning(f"◇ 老索引不可读: {e}")
            return None

        entries = [v for v in data.values() if isinstance(v, dict)]
        entries.sort(key=lambda v: str(v.get("created_at") or ""), reverse=True)
        shown = entries[:20]
        print_info(f"◇ 老索引会话 — 共 {len(entries)} 条, 显示 {len(shown)} 条 (仅记录, 切不进去)")
        for v in shown:
            sid = v.get("session_id") or "?"
            title = str(v.get("task") or "").replace("\n", " ")[:40]
            _tag = escape(f"[{v.get('status') or '?'}]")
            print_info(f"  · {sid}  {_tag}  {escape(title)}")
        print_info("  · 续接这类老会话: python cli.py -c <会话ID>")
        return None

    def handle_recall(self, parsed_cmd: ParsedCommand = None):
        """/recall — 老会话语义检索 (翻之前做过什么, 对齐 OpenCode /search 语义)。

        /recall <关键词>   用会话向量索引做语义搜索 (SessionVectorIndex.search)
        """
        from cli.colors import print_info, print_warning

        query = _joined_command_args(parsed_cmd)
        if not query:
            print_info("◇ 用法: /recall <关键词> — 语义检索历史会话")
            print_info("  例: /recall 百度热搜 / /recall 修复编辑工具")
            return None

        try:
            from core.memory.session_vector_index import get_session_index
            hits = get_session_index().search(query, top_k=5)
        except Exception as e:
            print_warning(f"会话向量索引不可用: {e}")
            return None

        if not hits:
            print_info(f"◇ 未检索到与 '{query}' 相关的历史会话")
            return None

        print_info(f"◇ 语义检索 '{query}' — {len(hits)} 个命中")
        for h in hits:
            sid = h.get("session_id") or h.get("id") or "?"
            score = h.get("score", h.get("similarity", 0))
            title = str(h.get("title") or h.get("snippet") or h.get("text") or "")[:60]
            try:
                sc = round(float(score), 3)
            except (TypeError, ValueError):
                sc = score
            print_info(f"  {escape(f'[{sc}]')} {sid}  {escape(title)}")
        print_info("  (用 python cli.py -c <会话ID> 续接该会话)")
        return None

    def handle_profile(self, parsed_cmd: ParsedCommand = None):
        """/profile — 查看/编辑用户画像 (core/memory/user_profile)。

        /profile              显示 facts + preferences
        /profile edit <内容>  追加一条偏好 (UserProfile 事实库)
        """
        from cli.colors import print_info, print_warning

        uid = self._user_id()
        action = ""
        body = ""
        raw = _joined_command_args(parsed_cmd)
        if raw.lower().startswith("edit"):
            action = "edit"
            body = raw[4:].strip()

        try:
            from core.memory.user_profile import get_user_profile
            up = get_user_profile(uid)
        except Exception as e:
            print_warning(f"用户画像不可用: {e}")
            return None

        if action == "edit":
            if not body:
                print_info("◇ 用法: /profile edit <偏好内容>")
                return None
            # 2026-10-19 修 (真 CLI 冒烟暴露): 原先调的是
            # `up.add_fact(body, kind="preference")` —— 真实签名是
            # `add_fact(content, category=...)`, **没有 `kind`** → TypeError;
            # 而那个 `except Exception` 把真错误吞成了"当前 UserProfile 不支持写入"。
            # 于是 `/profile edit <内容>` **从来没写成功过**, 只是没人看得出来。
            # 现在: 走专门的 add_preference; 只在 AttributeError (旧版本没这方法)
            # 时降级到 add_fact; 其它异常**照实报**, 不再静默吞。
            add = getattr(up, "add_preference", None)
            try:
                fid = add(body) if add is not None else up.add_fact(body, category="preference")
            except Exception as e:
                print_warning(f"偏好写入失败: {type(e).__name__}: {e}")
                return None
            if fid:
                print_info(f"✓ 已记录偏好: {body[:60]}")
            else:
                # add_preference 返回 None = 被 _is_trivial 写入门控拦下 (临时/过程态)
                print_warning(f"◇ 未记录 (被记忆门控判为临时/无信号内容): {body[:60]}")
            return None

        data = up._data or {}
        facts = data.get("facts", [])
        prefs = data.get("preferences", [])
        print_info(f"◇ 用户画像 ({uid}) — 更新于 {data.get('updated_at', '?')}")
        print_info(f"  · 名称: {data.get('name', '(未设置)')}")
        print_info(f"  · 事实 {len(facts)} 条 / 偏好 {len(prefs)} 条")
        for f in facts[:8]:
            txt = f.get("text") or f.get("content") or str(f)
            kind = f.get("kind", "")
            print_info(f"    - {escape(f'[{kind}]')} {escape(str(txt)[:70])}")
        for p in prefs[:8]:
            print_info(f"    ※ {str(p)[:70]}")
        print_info("  (用 /profile edit <内容> 追加偏好)")
        return None

    def handle_limits(self, parsed_cmd: ParsedCommand = None):
        """/limits — ReAct 轮次/步数上限 + 当前上下文 token 用量。

        对齐 AGENTS.md 核心机制备忘: _MAX_ROUNDS=10 / _MAX_STEPS_PER_ROUND=15
        """
        from cli.colors import print_info
        import sys

        # ReAct 上限 (单一来源, 从 react_core 读, 不硬编码)
        rounds = steps = "?"
        try:
            from core.multi_agent_v2.agents.react_core import _MAX_ROUNDS, _MAX_STEPS_PER_ROUND
            rounds, steps = _MAX_ROUNDS, _MAX_STEPS_PER_ROUND
        except Exception:
            pass

        # 当前上下文 token 用量
        usage_line = "  (本会话未初始化上下文预算)"
        try:
            from core.memory.token_counter import count_messages_tokens, get_context_usage
            msgs = getattr(self.cli, "chat_history", None) or []
            tokens = count_messages_tokens(msgs)
            # 模型上下文上限从 router 读 (读不到用 200k 兜底)
            cap = 200000
            try:
                from core.engine.llm_backend import get_llm_router
                cap = get_llm_router().model_context_limit() or cap
            except Exception:
                pass
            ratio = get_context_usage(msgs, cap)
            usage_line = f"  当前上下文: {tokens} / {cap} tokens ({ratio:.0%} 已用)"
        except Exception:
            pass

        print_info("\n◇ ReAct 执行上限 (全局, 对齐 AGENTS.md 备忘)")
        print_info(f"  · 轮次上限 _MAX_ROUNDS = {rounds}")
        print_info(f"  · 每轮步数 _MAX_STEPS_PER_ROUND = {steps}")
        print_info(usage_line)
        print_info("  (弹窗交互 ctrl+k / ctrl+o 不占用以上预算)")
        return None

    # ── Skill 机制 + 模式切换 (可插拔热加载面) ─────────────────────────

    def handle_skill(self, parsed_cmd: ParsedCommand = None):
        """/skill — Skill 机制 (可插拔, SKILL.md 发现 + 注册中心)。

        /skill            列出已发现 + 已注册的 Skill
        /skill <名>       查看单个 Skill 描述
        /skill reload     热重载: 重扫 SKILL.md + 重注册 dispatcher (当场生效, 不重启)
        """
        from cli.colors import print_info, print_warning, print_success

        raw = _joined_command_args(parsed_cmd)

        if raw.lower() == "reload":
            # 热重载: 重扫 skill 目录 (System A: SKILL.md 文件发现，无中央 dispatcher)
            try:
                from core.multi_agent_v2.skills.skill_loader import discover_skills
                found = discover_skills(force_reload=True)
                print_success(
                    f"◇ Skill 热重载: 发现 {len(found)} 个 SKILL.md — 当场生效 (无需重启)"
                )
                for name in sorted(found):
                    info = found[name]
                    desc = (getattr(info, "description", "") or "")[:50]
                    print_info(f"  ● {name}  {desc}")
            except Exception as e:
                print_warning(f"Skill 热重载失败: {e}")
            return None

        # 2026-10-19 修: `target` 原先**从没被赋值** —— 下面 `if target:` 会
        # `NameError: name 'target' is not defined`。裸 `/skill`(列全部) 与
        # `/skill <名>`(看单个) 必崩, 只有 `/skill reload` 因提前 return 才幸免。
        # 2026-11-14: `/skill list` 也按"列全部"处理 (帮助里写了 /skill list,
        # 旧实现会把它当成一个叫 list 的 Skill 去查 → 永远"未找到")。
        target = "" if raw.lower() in ("", "list", "ls") else raw
        try:
            from core.multi_agent_v2.skills.skill_loader import discover_skills
            found = discover_skills()
            reg = found  # System A: discover_skills() 返回的 dict 即是注册表
        except Exception as e:
            print_warning(f"Skill 机制不可用: {e}")
            return None

        if target:
            info = found.get(target)
            if info:
                print_info(f"◇ Skill: {target}")
                print_info(f"  · 来源: {getattr(info, 'location', '?')}")
                print_info(f"  · 描述: {getattr(info, 'description', '')[:80]}")
                print_info(f"  · 已发现 SKILL.md: {'是' if target in reg else '否'}")
            else:
                print_info(f"◇ 未找到 Skill '{target}' (可用: {', '.join(sorted(found)) or '(无)'})")
            return None

        print_info(f"◇ Skill 机制 — 发现 {len(found)} 个 SKILL.md (可插拔, SKILL.md 驱动)")
        for name in sorted(found):
            info = found[name]
            desc = (getattr(info, "description", "") or "")[:56]
            mark = "●" if name in reg else "○"
            print_info(f"  {mark} {name:<20} {desc}")
        print_info("  (●=已发现 ○=未发现; 用 /skill reload 热重载, 不重启)")
        print_info("  新装: 放 ~/.xiaolei/skills/<名>/SKILL.md (或插件 skills/ + register_skill_provider)")
        return None

    def handle_mode(self, parsed_cmd: ParsedCommand = None):
        """/mode — 模式切换可见入口 (chat/think/debug/default)。

        /mode              显示当前模式状态
        /mode chat         进入聊天模式 (handle_chat)
        /mode think        切换思考模式 (handle_think toggle)
        /mode debug        切换调试模式 (handle_debug toggle)
        /mode default      退出聊天模式, 回到普通 CLI 输入
        """
        from cli.colors import print_info, print_success, print_warning

        raw = _joined_command_args(parsed_cmd).lower()

        parser = self.cli.command_parser
        if not raw:
            print_info("\n◇ 当前模式")
            print_info(f"  · chat_mode:  {'ON' if getattr(self.cli, 'chat_mode', False) else 'OFF'}")
            print_info(f"  · think_mode: {'ON' if parser.think_mode else 'OFF'}")
            print_info(f"  · debug_mode: {'ON' if parser.debug_mode else 'OFF'}")
            print_info("  (切模式: /mode chat /mode think /mode debug /mode default)")
            return None

        if raw == "chat":
            self.cli.chat_mode = True
            print_success("→ 已进入聊天模式 (下次输入按聊天模式处理; 用 /mode default 退出)")
        elif raw == "think":
            parser.think_mode = not parser.think_mode
            try:
                self.cli.utility_handler.handle_think()
            except Exception:
                print_info(f"think_mode → {parser.think_mode}")
            print_success(f"→ 思考模式: {'ON' if parser.think_mode else 'OFF'}")
        elif raw == "debug":
            parser.debug_mode = not parser.debug_mode
            try:
                self.cli.utility_handler.handle_debug()
            except Exception:
                print_info(f"debug_mode → {parser.debug_mode}")
            print_success(f"→ 调试模式: {'ON' if parser.debug_mode else 'OFF'}")
        elif raw in ("default", "normal", "cli"):
            self.cli.chat_mode = False
            parser.think_mode = True
            parser.debug_mode = False
            print_success("→ 已回到普通 CLI 输入模式")
        else:
            print_warning(f"未知模式 '{raw}' — 可选: chat / think / debug / default")
        return None

    def handle_confirm(self, parsed_cmd: ParsedCommand = None):
        """/confirm — 确认档位查看/手切 (T0 规划 / T1 调试 / T2 自动, 模式式命名)。

        /confirm           查看当前模式 + 危险地板说明
        /confirm 0|1|2     手切 (等价 strict/lite/auto)

        档位仅会话内有效 (纯内存, 不落配置); 危险地板 (sudo / rm -rf / 敏感路径写 /
        local 出墙) 任何档位都不免。TUI 下切完走 poke_chrome() 立即刷底栏
        (2026-11-11: 不再 note() 打日志区 — 显示面只留底栏一处)。
        """
        from cli.colors import print_info, print_success, print_warning
        from cli import confirm_tier

        raw = _joined_command_args(parsed_cmd).strip().lower()

        if raw:
            if not confirm_tier.set_tier(raw):
                print_warning(f"无效档位 '{raw}' — 可选: 0 / 1 / 2 (或 strict / lite / auto)")
                return None
            print_success(f"→ {confirm_tier.tier_label()} (T{confirm_tier.get_tier()}) · 危险地板仍弹")
        else:
            _t = confirm_tier.get_tier()
            print_info(f"\n◇ 当前模式: {confirm_tier.tier_label()} (T{_t})")
            print_info("  · 规划模式 (T0): 只写计划不执行, 每个操作都弹确认 (即 /plan 效果)")
            print_info("  · 调试模式 (T1): 放过非危险 shell, 危险地板仍弹")
            print_info("  · 自动模式 (T2): 放过非危险 shell + 普通 UI 确认, 危险地板仍弹")
            print_info("  (Shift+Tab 循环切档位: 规划模式 → 调试模式 → 自动模式 → 规划模式; 危险地板 = sudo/rm -rf/敏感路径写/local 出墙, 任何档位都不免)")
            return None

        # TUI: 模式显示在底栏, 切完 poke 采集器立即刷新 (2026-11-11: 旧实现
        # note() 往日志区又落一行, 与上面 print_success 回执重复且是用户现场
        # "别显示到上面"的红字块来源, 已删)。
        try:
            from cli import tui_bridge
            sess = tui_bridge.active_session()
            poke = getattr(sess, "poke_chrome", None)
            if poke is not None:
                poke()
        except Exception:
            pass
        return None


def _self_render_ledger_row(row):
    """渲染单条账本行 (role + 内容截断 + 工具元数据)。"""
    from cli.colors import print_info
    role = row.get("role", "?")
    tool = row.get("tool", "")
    ok = row.get("tool_success")
    content = str(row.get("content", ""))[:90].replace("\n", " ")
    suffix = ""
    if tool:
        suffix = f"  [工具 {tool} {'✓' if ok else '✗'}]"
    print_info(f"  {role}: {content}{suffix}")


def _self_render_ledger_hit(hit):
    """渲染账本搜索命中 (带工具元数据, 突出之前做了什么)。"""
    _self_render_ledger_row(hit)


def register_commands(registry):
    """若走 CommandRegistry (markdown frontmatter) 命令体系, 可在此注册;
    当前项目实际生效的是 command_parser.COMMAND_MAP, 此函数留作扩展点。"""
    pass
