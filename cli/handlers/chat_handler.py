"""Chat / Run / Analyze / Scrape / Automate / Orchestrate / Smart / Workflows handlers."""

import asyncio
import json
import logging
import os
import re
import subprocess
import sys
import traceback
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

# 2026-11-13 (用户现场「点继续没反应」的**真正根因**): 本模块三处 `logger.xxx`
# (L~1942 验证门「继续」分支 / L~2020 FeedbackHub 兜底 / L~2126 同上) 一直引用
# 一个**不存在的模块级 `logger`**。两处「选继续 → 带修复指令续跑」于是必抛
# NameError: 用户点「继续」的瞬间崩在 logger.info 这行, 续跑代码一行都没执行,
# 屏幕上也看不出异常 → 感知就是"点了继续, 没反应"。
# (另一处 debug 被外层 except 吞掉, 症状是日志永远不出现。)
logger = logging.getLogger(__name__)


# ── Workflow 生成 prompt 拼装（单一来源, 可单测, 不依赖 LLM 桩）────────
# 2026-11-02: ② 串行流水线现场——_forced_pattern 正确传到，但 prompt 里无条件
# 追加「禁止串行」硬规则把 ② 模板推翻。顺序规则必须跟 Pattern 类型走。
def _pattern_order_rule_rule(matched_pattern: str, extracted: str = "") -> str:
    """模块级单一来源（ChatHandler._pattern_order_rule 委托到这里）。"""
    serial_marks = ("串行", "迭代", "→验证", "→ 验证")
    is_serial = (matched_pattern in ("③",)
                 or any(w in (matched_pattern or "") for w in serial_marks)
                 or any(w in (extracted or "") for w in serial_marks))
    if is_serial:
        return ("严格按模板的依赖顺序执行：有数据依赖的步骤必须串行"
                "（前一步输出传给后一步），不要拆成并行；"
                "彼此完全独立的步骤才可并行。\n")
    return "独立模块必须用 parallel() 并行，禁止串行。\n"


def _compose_workflow_prompt(
    matched_pattern: str,
    extracted: str,
    base_template: str,
    task: str,
) -> str:
    """拼 LLM 生成 workflow 的完整 prompt（模板有/无两个分支统一走这里）。"""
    order_rule = _pattern_order_rule_rule(matched_pattern, extracted)
    if extracted:
        return (
            f"【匹配 Pattern: {matched_pattern}】\n"
            "严格按照以下模板的结构生成 workflow。\n"
            + order_rule
            + "可以组合/嵌套多个模板来满足任务需求。\n\n"
            "参考模板：\n" + extracted + "\n\n"
            + "任务：" + task[:600]
        )
    base_prompt = (base_template or "").replace("{{task}}", task[:600])
    return (
        f"【匹配 Pattern: {matched_pattern}】\n"
        "严格按照该 pattern 的示例代码结构生成 workflow。\n"
        + order_rule
        + "\n" + base_prompt
    )


from cli.colors import (
    CliColors,
    print_chat_bubble,
    print_color,
    print_error,
    print_success,
    print_warning,
)
from cli.command_parser import CommandType, ParsedCommand
# 2026-10-07 P1+P2: 澄清/编排共用的选项弹窗 (模块级导入, 消费方 monkeypatch 点)
from cli.popups import parse_clarified_options, select_option
from cli.tui_bridge import maybe_offload


def _sel_followup(sel) -> str:
    """P0-3: 弹窗返回值 → "补充信息：" 段的文本。

    PickedOption (真 select_option) → as_followup() 带 action 语义
    (驳回/用户修改 各有措辞); str (测试 fake / 老调用) 原样 — 红线③。
    """
    if hasattr(sel, "as_followup"):
        return sel.as_followup()
    return str(sel)


# ── 2026-11-12 P1-B: 非交互场景「继续修/收手」弹窗静默收手修复 ──────────
# 现场 (5587bdb0): 弹窗挂上后走非交互/后台路径 (group 唤醒 / API 调用, 无
# TUI/终端 UI), `select_option` 无可弹 → 返回 None = 等同「收手」→ 静默失败,
# 日志里也没有「弹窗被跳过」的痕迹。判「非交互」: 无 TUI 会话 且 非 TTY。

def _is_interactive_tty() -> bool:
    """判定当前能否弹「继续修/收手」框: TUI 会话活着 或 stdin/stdout 是 TTY。

    TUI: cli/tui_bridge 的 active_session() 非空 → pick_blocking 可弹。
    终端: stdin+stdout 双 TTY → curses_radiolist 可弹。
    两者都无 → 非交互 (后台 / API / 管道), 弹窗不可用。
    判定必须惰性 import cli.tui_bridge (core 零 UI 红线: 本函数在 CLI 层)。
    """
    try:
        from cli.tui_bridge import active_session
        if active_session() is not None:
            return True
    except Exception:
        pass
    try:
        import sys
        return bool(sys.stdin.isatty()) and bool(sys.stdout.isatty())
    except Exception:
        return False


def _non_interactive_auto_continue(meta: dict, _vb_opts: list):
    """P1-B 非交互自动「继续」判定 (模块级, 可单测/E2E 直接驱动, 打 WARNING 日志)。

    返回 `(auto_continue: bool, picked)`:
      - 非交互 (`_is_interactive_tty()=False`) + `retries<1` → `(True, PickedOption(「继续」项))`
        并打 WARNING「非交互场景「继续修/收手」弹窗不可用 → 自动选择继续修复（续接 N/1）」;
      - 非交互 + `retries>=1` → `(False, None)` (收手防死循环, 不打 WARNING);
      - 交互场景 → `(False, None)` (走 select_option, 由调用方处理, 行为不变)。

    调用方 (handle_smart_request / handle_smart_request_with_history 的验证弹窗分支):
    `auto, sel = _non_interactive_auto_continue(meta, _vb_opts)`;
    `auto` 为 True 时 `sel` 是「继续」的 PickedOption, 直接喂 `_verification_followup(sel)`
    续跑 (不弹 select_option)。WARNING 在此统一打 (单一来源, 两处 handler 不各写一套)。
    """
    if _is_interactive_tty():
        return False, None
    _retry0 = int(meta.get("verification_blocked_retries") or 0)
    if _retry0 >= 1:
        # 续接已用过 → 收手 (防死循环不变), 不自动继续
        return False, None
    if not _vb_opts:
        return False, None
    from core.multi_agent_v2.agents.clarification_options import (
        PICK_ACTION_ACCEPT_PASS_SPEC, PickedOption,
    )
    # P3: 非交互优先「放行 spec 缺失」（若弹窗提供该项），避免无意义续跑；
    # 否则选第一项（「继续修复验证」）。
    _sel_dict = _vb_opts[0]
    for _o in _vb_opts:
        if _o.get("action") == PICK_ACTION_ACCEPT_PASS_SPEC:
            _sel_dict = _o
            break
    sel = PickedOption(
        label=_sel_dict.get("label", "继续修复验证"),
        description=str(_sel_dict.get("description", "")),
        action=_sel_dict.get("action", "accepted"),
    )
    _tag = ("放行 spec 缺失（未验证标记）"
            if sel.action == PICK_ACTION_ACCEPT_PASS_SPEC
            else "继续修复验证")
    logging.getLogger(__name__).warning(
        f"非交互场景「继续修/收手」弹窗不可用 → 自动选择{_tag}"
        f" (续接 {_retry0 + 1}/1)")
    return True, sel


def _verification_followup(sel, opts=None, has_verifier_family: bool = False,
                           gate_reason: str = "") -> str:
    """验证/契约弹窗选「继续」→ 续跑的修复指令 (模块级纯函数, 可单测, 不依赖 LLM 桩)。

    2026-11-11: 验证证据门 3 次催改用尽后挂「继续修/收手」弹窗, 选「继续」时
    带修复指令重跑 (只给 1 次, 防死循环)。措辞红线: 只补缺的, 修完重跑验证器
    并贴通过输出 (对齐 verify_claim 的 ONLY_MISSING_PARTS_HINT 口径)。
    sel 可以是 PickedOption (真弹窗) 或带 label/description 的对象 (测试 fake);
    "收手" (rejected) 由调用方判掉, 本函数只产「继续」措辞。
    2026-11-15: 裸 str (弹窗「其他」自定义文本, 默认 allow_custom 翻转后验证门
    会回传) 无 .label → 落到自身; PickedOption 语义不变 (description 优先)。
    2026-11-21 P0-B 断章修复 (会话 8614b72b):
      - 「失败原因」槽只喂**门自己的归因** (gate_reason > 所选/首个选项的
        description > 默认归因), 用户文本永不进该槽 (旧实现 `or sel` 会把「其他」
        输入误读成失败原因);
      - 用户「其他」输入 (裸 str) 单列「用户补充指示」槽, 逐字保留;
      - 「修完重跑验证器」改条件: 仅当会话有验证器族运行记录
        (has_verifier_family, 调用点经 _session_has_verifier_family 解析) 才说,
        否则「补齐证据」—— 没有验证器的任务不许被教去重跑不存在的验证器。
    """
    _reason = str(gate_reason or "").strip() or _gate_attribution(sel, opts)
    _note = _user_followup_note(sel)
    _lines = [
        "验证未通过（3 次催改后仍红），请继续修复。",
        f"上次失败原因：{_reason}",
    ]
    if _note:
        _lines.append(f"用户补充指示：{_note}")
    _lines.append(
        "只补缺的，不要从头重做；"
        + ("修完重跑验证器，贴出通过输出后再收尾。"
           if has_verifier_family
           else "补齐证据（回读/交叉核对交付物），贴出证据后再收尾。"))
    return "\n".join(_lines)


def _progress_lines_from_meta(meta: dict) -> list:
    """2026-12-20 oil-pipe 会话: 把 meta['clarification_progress'] 数据块渲染成
    「任务进度核对」多行块 (select_option 的 progress_lines 参数消费)。

    现场: 契约/验证门弹窗只问「继续/收手」, 不列「哪些做完了/哪些没做/下一步
    干嘛」, 用户原话「我哪知道他完成到哪了」。core 侧挂纯数据
    (completion_contract.contract_progress_block), CLI 这里渲染成 4 行:
      📋 任务进度核对 / ✅ 已完成 / ❌ 未完成 / ▶ 下一步。
    meta 缺键 / 空块 → 返回 [] (select_option 不传 progress_lines, 行为逐字不变)。
    """
    _p = meta.get("clarification_progress") or {}
    if not _p:
        return []
    lines = ["📋 任务进度核对"]
    _w = [str(x) for x in (_p.get("written") or [])]
    _ok = int(_p.get("tools_ok") or 0)
    _fl = int(_p.get("tools_fail") or 0)
    _done = f" ✅ 已完成: {_ok} 次工具调用成功" + (f" / {_fl} 失败" if _fl else "")
    _done += (f" · 已写文件: {', '.join(_w)}" if _w else " · 本轮未写任何文件")
    lines.append(_done)
    _open = [str(x) for x in (_p.get("open_items") or [])]
    lines.append(
        (" ❌ 未完成: " + "；".join(_open)) if _open else " ✅ 无缺项"
    )
    lines.append(" ▶ 下一步: " + str(_p.get("next_step") or ""))
    return lines


# ── P0-B 数据源 (2026-11-21): 门归因/用户文本分离 + 验证器族记录判定 ─────────
# 弹窗两类型 (react_core::_attach_verification_blocked / 契约门兜底) 的选项
# description 前缀「验证未通过:」/「任务契约未满足:」+ 后缀「，再给一轮机会」是
# 弹窗 chrome, 不是归因 —— 剥掉, 只留门自己的措辞。
_GATE_ATTR_PREFIX_RE = re.compile(
    r"^\s*(?:验证未通过|任务契约未满足)[:：]\s*")
_GATE_ATTR_TAIL = "，再给一轮机会"
_GATE_ATTR_DEFAULT = "没有改动之后的验证器通过记录（门未接受本次验证证据）"


def _gate_attribution(sel, opts=None) -> str:
    """门自己的归因（「失败原因」槽单一来源, 用户文本永不进此槽）。

    优先级: 所选选项的 description (PickedOption 回传的原文) → 裸 str (「其他」
    输入) 无 description → 首个非空 description 的选项 (「继续」项带门 message) →
    默认归因。弹窗前后缀剥净。
    """
    text = ""
    if not isinstance(sel, str):
        text = str(getattr(sel, "description", "") or "").strip()
    if not text:
        for o in (opts or []):
            d = ""
            if isinstance(o, dict):
                d = str(o.get("description") or "")
            else:
                d = str(getattr(o, "description", "") or "")
            d = d.strip()
            if d:
                text = d
                break
    text = _GATE_ATTR_PREFIX_RE.sub("", text).strip()
    if text.endswith(_GATE_ATTR_TAIL):
        text = text[: -len(_GATE_ATTR_TAIL)].rstrip()
    if not text:
        text = _GATE_ATTR_DEFAULT
    return text[:200]


def _user_followup_note(sel) -> str:
    """「用户补充指示」槽: 弹窗「其他」裸 str 输入逐字进槽; 选内置选项无补充。

    P0-B: 用户新指令单列, 与门归因明确分离 (旧实现把它读成失败原因)。
    """
    if isinstance(sel, str):
        return sel.strip()
    return ""


def _session_has_verifier_family(user_id: str, session_id: str) -> bool:
    """P0-B: 会话账本里是否有验证器族运行记录。

    2026-12-11: 不再依赖 verify_claim.is_verifier_command 的命令名字正则
    (已删除)。改为直接判账本里是否有 execute_shell / execute_python 工具行：
    任一命令执行过就视为会话内有"验证器族"运行记录。措辞侧据此决定是否
    说「你已有验证器运行记录」还是「请运行验证器」。

    判据复用账本 tool 行 (tool_data.args 带命令前 200 字)。
    只读 + best-effort: 账本缺失/读失败 → False (保守: 措辞落「补齐证据」,
    绝不把任务没有验证器的场景教去「重跑验证器」; 读失败也不许挡弹窗续跑)。
    """
    if not session_id:
        return False
    try:
        from core.memory.conversation_ledger import session_rows_compat
    except Exception:
        return False
    try:
        for row in session_rows_compat(str(session_id),
                                       str(user_id or "default_user")) or []:
            td = row.get("tool_data") or {}
            if str(td.get("tool_name") or "") in ("execute_shell",
                                                   "execute_python"):
                return True
    except Exception:
        return False
    return False


# ── 单命令模式失败收尾指路 (2026-11-13 用户现场「点继续后没反应」) ─────────
# 背景: 验证/契约门挂「继续修/收手」弹窗 → 用户点「继续」→ 带修复指令续跑 1 次
# (verification_followup(retries=1))。第二次 run 若还是红, 门侧按防死循环红线
# 不再挂第二弹窗 → 收尾正文里可能带 `⚠️ 本次任务被中途强制终止…运行 "xiaolei -c"
# 可接着继续`。这句指路是**交互 REPL** 的口令, 而 `python3 cli.py <任务>` 单命令模式
# 没有 REPL: 用户没法在这条命令里敲 -c, 进程随后退出 —— 感知就是"点了继续却没反应"。
# 修法: 单命令模式把该指路改写成可执行的续接方式, 并明确告知进程即将退出。
_REPL_CONTINUE_HINT = '运行 "xiaolei -c" 可接着继续'
_NONINTERACTIVE_HINT_PLACEHOLDER = "（单命令模式无 REPL，见下方续接指路）"
_NONINTERACTIVE_EXIT_HINT = (
    "\n"
    "—— 单命令模式：本次任务未达成收尾目标，进程即将退出。\n"
    "   要继续请重开命令并加续接：`xiaolei -c`（或 `python3 cli.py -c`），"
    "它会接上进度快照接着做；"
    "或在任务文本里直接说明\"继续，把上次没做完的补齐\"。"
)


def _rewrite_repl_continue_hint(text: str) -> str:
    """纯改写: 把 REPL 的 `-c` 指路换成单命令模式可读的占位说明。

    只替换指路那一句, 正文其它内容原样保留 (模型给的方案/选项不能丢)。
    """
    _t = str(text or "")
    if _REPL_CONTINUE_HINT not in _t:
        return _t
    return _t.replace(_REPL_CONTINUE_HINT, _NONINTERACTIVE_HINT_PLACEHOLDER)


def _noninteractive_exit_hint(cli) -> str:
    """单命令模式(失败收尾)专属终态提示; 交互 REPL / 正常路径返回空串 = 零改动。"""
    if not getattr(cli, "noninteractive", False):
        return ""
    return _NONINTERACTIVE_EXIT_HINT


def _rewrite_output_in_place(result) -> None:
    """把 result 里所有给用户看的正文中的 REPL `-c` 指路就地改写 (渲染前调用)。

    两处都要改: `output`(原始答复, 进 chat_history/续接) 与
    `metadata.answer_display`(答复卡, **屏幕上真正显示的那份**)。
    result 不可写/字段缺失时静默跳过 (显示层不许因改写崩)。
    """
    try:
        _out = getattr(result, "output", None)
        if isinstance(_out, str) and _REPL_CONTINUE_HINT in _out:
            result.output = _rewrite_repl_continue_hint(_out)
    except Exception:  # noqa: BLE001
        pass
    try:
        _meta = getattr(result, "metadata", None)
        if isinstance(_meta, dict):
            _disp = _meta.get("answer_display")
            if isinstance(_disp, str) and _REPL_CONTINUE_HINT in _disp:
                _meta["answer_display"] = _rewrite_repl_continue_hint(_disp)
    except Exception:  # noqa: BLE001
        pass


# 修复: Python 3.11 f-string 不允许内嵌反斜杠，原代码在 f-string 里写
# {"<span class=\"retry-badge\">...</span>" if ... else ""} 会 SyntaxError。
# 提取为模块级常量，两处直接用变量名。
_RETRY_BADGE_HTML = '<span class="retry-badge">🔄 重试</span>'
from cli.logging_system import log_error, log_info, log_success, log_warning
from cli.thinking_engine import (
    think_analyze,
    think_complete,
    think_log,
    think_plan,
    think_start,
    think_step,
    think_summarize,
)


_PRIOR_CONTEXT_MAX_MSGS = 8
_PRIOR_CONTEXT_MAX_CHARS = 3000
_PRIOR_TOOLS_MAX = 20
_PRIOR_TOOLS_MAX_CHARS = 1500

# 提问 / 继续 的粗略分流词 (只用于注入提示, 见 _looks_like_question)
_CONTINUE_HINTS = ("继续", "接着", "把剩下的", "做完", "往下", "再补", "补完")
_QUESTION_HINTS = ("？", "?", "什么", "怎么", "为什么", "哪", "谁", "多少",
                   "是否", "有没有", "吗", "呢")


async def _read_chat_line(cli) -> Optional[str]:
    """聊天模式读一行: 全屏 TUI 常驻走应用输入行, 其它情况走原同步提示符。

    TUI 下 `get_chat_input()` 是同步的, 在事件循环线程里读 stdin 会冻住整个界面
    (旧实现只能报"交互弹窗不受支持")。返回 None 表示应用已退出。
    """
    try:
        from cli import tui_bridge
        sess = tui_bridge.active_session()
        if sess is not None and sess.on_loop_thread():
            return await sess.next_line()
    except Exception:
        pass
    from cli.prompt import get_chat_input
    return get_chat_input(cli)


def _session_task_hint(cli) -> str:
    """当前 CLI 会话的任务原文 (`meta.task`)，供续接块"只认同一件事"。

    为什么 (2026-10-20 真机): `/switch` 切进 deerflow 那条会话说"继续上次",
    旧实现永远挂"全局最新"的断点 —— 可能接着去做另一个项目。切进哪条会话,
    就该接着哪件事。
    """
    sid = str(getattr(cli, "session_id", "") or "").strip()
    if not sid:
        return ""
    try:
        from core.conversation_threads import get_thread_manager
        row = get_thread_manager()._db.get_session_row(sid) or {}
        meta = json.loads(row.get("meta_json") or "{}") or {}
        return str(meta.get("task") or meta.get("task_summary") or "").strip()
    except Exception:
        return ""


def _prior_tool_actions_block(cli) -> str:
    """把旧会话里**已经跑过的工具动作**压成一段 (无 → "")。

    为什么要 (2026-10-20 真机实测): 切进一个被打断的分析任务说"继续", 模型只拿到
    user/assistant 两条人话 (被打断的会话常常连 assistant 都没有) → 它把已经跑过的
    ls / read_file 全部重跑一遍, 等于从头重做。而工具流水本来就在库里躺着。
    """
    sid = str(getattr(cli, "session_id", "") or "").strip()
    if not sid:
        return ""
    try:
        from core.conversation_threads import recent_tool_actions
        acts = recent_tool_actions(sid, limit=_PRIOR_TOOLS_MAX)
    except Exception:
        return ""
    if not acts:
        return ""
    body = "\n".join(f"- {a}" for a in acts)
    if len(body) > _PRIOR_TOOLS_MAX_CHARS:
        body = body[-_PRIOR_TOOLS_MAX_CHARS:]
    return ("\n\n<上次已经做过的探查>\n" + body + "\n</上次已经做过的探查>\n"
            "（以上这些已经做过了: 不要原样重跑同样的命令; 先基于已有结果往下推进, "
            "缺什么再补抓/补读）")


def _looks_like_question(request: str) -> bool:
    """这句话是在**问**东西, 还是在**让**它干活 (粗略分流, 只用于注入提示)。

    为什么要分 (2026-10-20 真机): 切进旧会话问"你刚刚完成了什么样的任务？" ——
    历史里有"报告/HTML/文件"这些词, 而 ReAct 的产出型判定
    (`_is_production_task_sync`) 是**对整段 task_description 做关键词匹配**。
    于是: 提问被当成"要产出文件的任务" → 模型答完还要被追着写交付物,
    最后落 `missing_deliverable` / 空白答案。这里对提问明确说一句
    "不要写文件、不要生成报告、不要保存" —— 既符合用户意图, 也命中
    `_PROD_NEGATIONS`, 把误判掰回来。
    """
    t = (request or "").strip()
    if not t or any(h in t for h in _CONTINUE_HINTS):
        return False
    return any(h in t for h in _QUESTION_HINTS)


# 2026-10-26 真机: `/switch` 后问"你完成的是什么任务"——只在提示词里写
# "提问不要调工具"压不住，模型仍去 ls/read/write，把 merged.md 又改了一遍，
# 最后回了一段英文推理，问题一个字没答。所以这类"追问上次做了什么/结果在哪"
# 直接走**无工具直答**（见 _answer_prior_question），根本不进 ReAct。
#
# 2026-10-26 第二次真机: 只列固定短语漏了"你**刚刚完成的是**什么任务"
# （"刚刚"夹在"你"和"完成"中间）→ 又重跑了一遍。改成按句式匹配：
#   ① 你/您 + 若干字 + 动作 + 若干字 + 什么/哪/多少
#   ② 上次/刚刚/刚才/之前 + … + 动作/任务/结果 + … + 问句
#   ③ 文件/产物/结果 + 在哪/写到哪
_PRIOR_VERB = r"(?:完成|做|干|执行|跑|交付|产出|生成|写|保存|存放|处理)"
_QUESTION_TAIL = r"(?:什么|啥|哪些|哪一个|哪|哪儿|哪里|多少|怎么样|如何|吗|呢|？|\?)"
_RE_PRIOR_ASK = re.compile(
    rf"(?:你|您)[^，。！？?!]{{0,8}}?{_PRIOR_VERB}[^，。！？?!]{{0,6}}?{_QUESTION_TAIL}"
)
_RE_PRIOR_TIME = re.compile(
    rf"(?:上次|上一次|上回|刚刚|刚才|之前)[^，。！？?!]{{0,14}}?"
    rf"(?:{_PRIOR_VERB}|任务|结果|文件|报告|产物)[^，。！？?!]{{0,10}}?{_QUESTION_TAIL}"
)
_RE_FILE_LOCATION = re.compile(
    r"(?:文件|产物|结果|报告|交付物)[^，。！？?!]{0,8}?"
    r"(?:在哪|在哪里|写到哪|写在哪|保存到哪|存到哪|放到哪)"
    r"|(?:写到哪|写在哪|保存到哪|存到哪|放到哪)"
)
_RE_EN_PRIOR = re.compile(
    r"\bwhat\s+(?:did|have)\s+you\s+(?:just\s+)?"
    r"(?:do|done|finish|finished|complete|completed|build|built|write|written)\b",
    re.IGNORECASE,
)
# 问"现在文件里是什么/当前状态"的，需要现场读取 → 不拿历史冒充当前状态。
_FILE_REF_RE = re.compile(r"(?:文件|目录|路径|\.md|\.py|\.txt|\.json|/)")
_CONTENT_WORD_RE = re.compile(r"(?:内容|正文|里面|里是|是什么|有什么)")
_CURRENT_STATE_RE = re.compile(
    r"(?:现在|当前|目前|此刻)[^，。！？?!]{0,10}?(?:状态|怎么样|进展|如何)"
)
_ACTION_REQUEST_MARKERS = (
    "继续", "接着", "帮我", "请你", "麻烦你", "重做", "重写", "改一下",
    "改成", "补完", "写完", "生成一个", "写一个", "跑一下", "运行一下",
    "完成一下", "做一下", "弄一下", "处理一下", "整理一下", "看一下",
    "查一下", "读一下", "写一下", "生成一下", "补一下",
)


def _looks_like_prior_work_question(request: str) -> bool:
    """是否在追问"上次做了什么/结果在哪"（而不是让它继续干活）。

    按句式判断（不依赖固定短语顺序），且排除动作请求与"当前内容"提问。
    正常任务照旧走 ReAct。
    """
    t = (request or "").strip()
    if not t:
        return False
    if any(m in t for m in _ACTION_REQUEST_MARKERS):
        return False
    if _CURRENT_STATE_RE.search(t):
        return False
    if _FILE_REF_RE.search(t) and _CONTENT_WORD_RE.search(t):
        return False
    return bool(
        _RE_PRIOR_ASK.search(t)
        or _RE_PRIOR_TIME.search(t)
        or _RE_FILE_LOCATION.search(t)
        or _RE_EN_PRIOR.search(t)
    )


async def _answer_prior_question(prior: str, request: str) -> str:
    """只读历史/工具流水直答，不挂工具、不碰文件（纯问答短路）。

    成功返回答复文本；没有历史 / provider 不可用 / 异常 → ""，调用方回退 ReAct。
    """
    if not prior:
        return ""
    prompt = (
        f"{prior}\n\n"
        f"<当前任务>\n{request}\n</当前任务>\n\n"
        "（这是一次提问：只根据上面的对话和工具记录，用一两句话直接回答；"
        "不要调用任何工具，不要改写/重写任何文件，不要声称验证通过。）"
    )
    try:
        from core.engine.llm_backend import get_llm_router

        router = get_llm_router()
        if not router.is_available():
            return ""
        resp = await router.chat(
            [
                {"role": "system", "content":
                 "你在回答用户关于上次任务的问题。只依据给出的记录直接回答，"
                 "不要调用工具，不要补做任务。"},
                {"role": "user", "content": prompt},
            ],
            temperature=0.2,
            max_tokens=600,
        )
        return str(resp or "").strip()
    except Exception as e:
        log_error(f"历史追问直答失败: {e}")
        return ""


async def _try_answer_prior_work_question(cli, request: str) -> bool:
    """纯问答短路：切回旧会话问"上次做了什么" → 只读历史直答，不进 ReAct。

    返回 True 表示已经答复（调用方直接 return，不再创建 WorkAgent）。
    """
    if not _looks_like_prior_work_question(request):
        return False
    try:
        prior = _prior_conversation_block(cli, request)
    except Exception:
        return False
    if not prior:
        return False
    answer = await _answer_prior_question(prior, request)
    if not answer:
        return False
    print_chat_bubble(_clip_for_screen(answer), is_user=False)
    # 同一 REPL 的下一句要能接上这次问答：补"用户问 + 助手答"两条。
    # (`handle_smart_request` 正常路径是收尾时才 append, 这里提前返回, 得自己补)
    try:
        hist = getattr(cli, "chat_history", None)
        if isinstance(hist, list):
            if not (hist and hist[-1].get("role") == "user"
                    and str(hist[-1].get("content") or "").strip() == request.strip()):
                hist.append({"role": "user", "content": request})
            hist.append({"role": "assistant", "content": answer})
    except Exception:
        pass
    # C9 (2026-11-17): SQLite `messages` 停写 — 此短路问答只写 JSONL 账本
    # （full=True 全量）；旧 SQLite 双写缝随 C9 拆除（读口 /switch 已翻
    # JSONL-first, C2）。测试模式不碰生产存储。
    if os.environ.get("XIAOLEI_TEST_MODE", "").strip().lower() not in (
            "1", "true", "yes", "on"):
        sid = str(getattr(cli, "session_id", "") or "").strip()
        if sid:
            try:
                from core.memory.conversation_ledger import append_entry
                _uid = str(getattr(cli, "user_id", "") or "default_user")
                append_entry(_uid, sid, "user", request, full=True)
                append_entry(_uid, sid, "assistant", answer, full=True)
            except Exception:
                pass
    return True


def _is_new_target_task(request: str, hist: list) -> bool:
    """当前消息是否指向**历史里没出现过的新目录/新项目**。

    2026-10-22 dive 真机: 会话里聊过 deerflow, 用户发"分析
    /Volumes/.../dive-into-llms 的 11 章" —— 这是新目标, 但旧实现仍把
    deerflow 的历史整段灌进去, 模型第一句就接着 deerflow 做。
    判据保守: 必须带绝对路径, 且该路径不在历史正文里; 同一项目的追问
    (`/Volumes/.../deerflow 的第 2 章`) 路径已出现过 → 仍带历史。
    """
    req = str(request or "")
    if not req:
        return False
    paths = re.findall(r"(?<![\w])/(?:[^\s/]+/)*[^\s/，。；、）】]+", req)
    if not paths:
        return False
    hist_text = "\n".join(str(m.get("content") or "") for m in (hist or []))
    norm = lambda s: str(s or "").rstrip(".,;:!?，。；：！？)）】]").lower()
    hist_norm = norm(hist_text)
    for p in paths:
        pn = norm(p)
        if pn and pn not in hist_norm:
            return True
    return False


def _prior_conversation_block(cli, request: str = "") -> str:
    """把"刚切进来的旧会话"的历史拼成一段上下文, 拼在新消息前面 (无历史 → "")。

    为什么要 (2026-10-20 真机实测): `/switch 1b9a6925` 之后说一句"你上次交付了什么",
    实际发生的是 —— WorkAgent 随机新会话 + 历史为空, LLM 回答"我没有跨会话记忆"。
    也就是说切换只影响了**屏幕显示**, 对模型毫无作用 (那句"接着说话=继续这个会话"
    是空头支票)。这里补上两段:

    1. `<之前的对话>` — cli.chat_history (切换时已由 load_thread_messages 回灌)
    2. `<上次已经做过的探查>` — 库里的工具流水摘要 (`recent_tool_actions`),
       治"切进去把同样的 ls/read_file 从头重跑一遍"

    2026-11-08 摘要折叠 (对齐 OpenCode msgs[summaryInex:]): 本会话上一轮已落盘
    `turn_summary` 时, 优先用「摘要(转事实描述) + 摘要点之后的新消息」替代原话
    回放 —— 摘要把旧任务降级成事实, 不再当可执行旧指令, 且省 context。
    无摘要 → 回退旧 `<之前的对话>` + `<上次已经做过的探查>` 两段 (向后兼容)。
    """
    # A/B 实验开关 (2026-10-23): 关跨会话记忆时，不把旧会话历史/旧工具流水
    # 拼进当前任务；调用方无需改签名。
    if os.environ.get("XIAOLEI_DISABLE_CROSS_SESSION", "").strip().lower() in (
            "1", "true", "yes", "on"):
        return ""
    # 2026-11-08 摘要折叠: 本会话 (cli.session_id) 有落盘摘要 → 优先折叠块
    try:
        from core.multi_agent_v2.agents.turn_summary import build_summary_fold_block
        _sid = str(getattr(cli, "session_id", "") or "").strip()
        if _sid:
            _hist = [
                {"role": m.get("role", "user"), "content": str(m.get("content", ""))}
                for m in (getattr(cli, "chat_history", None) or [])
            ]
            _folded = build_summary_fold_block(
                _sid, _hist, str(request or ""))
            if _folded:
                return "\n\n" + _folded
    except Exception:
        pass
    parts = []
    hist = list(getattr(cli, "chat_history", None) or [])
    # 聊天模式在调用前已把"当前这句"append 进历史了 → 去掉尾部重复, 否则同一句出现两次
    req = (request or "").strip()
    while req and hist and hist[-1].get("role") == "user" \
            and str(hist[-1].get("content") or "").strip() == req:
        hist = hist[:-1]
    if hist and _is_new_target_task(req, hist):
        # 新目录/新项目: 旧历史 + 旧工具流水都不带 (指代用不上, 反而会被当成
        # 当前任务)。只留一句边界说明, 让模型知道"没丢上下文, 是故意省略的"。
        return (
            "\n\n（检测到当前消息指向一个新目录/新项目，已省略旧会话历史与旧工具流水；"
            "历史里的旧任务/旧补跑与本次无关，请不要接着做旧任务。）\n"
        )
    lines = []
    for m in hist[-_PRIOR_CONTEXT_MAX_MSGS:]:
        role = "你" if m.get("role") == "user" else "助手"
        text = " ".join(str(m.get("content") or "").split())
        if text:
            lines.append(f"{role}: {text[:400]}")
    if lines:
        body = "\n".join(lines)
        if len(body) > _PRIOR_CONTEXT_MAX_CHARS:
            body = body[-_PRIOR_CONTEXT_MAX_CHARS:]
        parts.append("\n\n<之前的对话>\n" + body + "\n</之前的对话>\n"
                     "（这是同一个会话里之前说过的话, **不是当前任务**；"
                     "当前任务以消息末尾的 <当前任务> 为准。"
                     "请按**新消息本身的意图**处理:\n"
                     "  · 如果它是在**提问**（问你做过什么 / 结果是什么 / 文件在哪 / 有多少条），"
                     "就直接在回复正文里用上面的记录回答，不要重新执行任务，"
                     "也不要把上次结尾的“下一步选项”当成新指令；\n"
                     "    这种纯问答**不要调用任何工具**（尤其不要调用 update_goal —— 那是"
                     "“交付物已经写完”的完成声明，纯问答没有交付物，会被判成失败）；\n"
                     "  · 只有在它明确要求“继续 / 接着做 / 把剩下的做完”时，才继续执行，"
                     "并接着上次的进度做，不要从头重做；\n"
                     "  · 如果它是一个**新项目/新目录的新任务**，忽略历史里的旧目标和旧补跑，"
                     "不要因为历史提过别的项目就接着做那个项目。）")
        if _looks_like_question(request):
            # 命中 _PROD_NEGATIONS, 让 ReAct 别把这次提问当成"要产出文件的任务"
            parts.append("\n（这是一次提问：直接在正文里回答就行 —— "
                         "不要写文件、不要生成报告、不要保存任何东西。）")
    parts.append(_prior_tool_actions_block(cli))
    return "".join(p for p in parts if p)


def _task_description_with_prior(request: str, prior: str) -> str:
    """历史在前、**当前任务在后并显式包裹** —— 防模型把旧任务当成当前任务。

    2026-10-22 dive 真机 (`9c67867c`): 切进旧会话后发一个全新任务
    "分析 dive-into-llms 的 11 章", `description=request + _prior` 把
    `<之前的对话>` 放在最后; 模型把历史里 deerflow 的旧目标当成了当前任务,
    第一句就是"我已经派了子代理分析 deerflow... 现在补跑 echo hello && date",
    然后才去 dive 目录。旧任务在上下文里的**位置更靠后 = 更显著**。

    修法: 历史仍然保留 (指代/后续追问需要), 但当前任务放到最后并包进
    `<当前任务>`; 同时明说历史里的旧项目/旧补跑与当前任务无关。
    """
    req = str(request or "")
    if not prior:
        return req
    return (
        f"{prior}\n\n"
        "<当前任务>\n"
        f"{req}\n"
        "</当前任务>\n"
        "（以上 <当前任务> 才是本次要执行的事；<之前的对话> 只用于理解指代。"
        "若当前任务指向新的项目/目录，忽略历史里的旧目标和旧补跑，"
        "不要把历史里的旧任务当成当前任务。）"
    )


def _answer_for_display(result) -> str:
    """取"给人看的答复" — 优先答复卡 (answer_display), 回退原始 output。

    2026-10-26: react_core 收尾新增 answer_display（结论/产物/验证/没做），
    原始 output 仍是模型原文（chat_history / 记忆 / 续接都该用原文，不能用卡）。
    2026-10-28: 后端全不可用时的 `[LLM_MOCK]` 占位**不是答复**，一律当空正文，
    交给调用方的报错分支（真机见过它被当答案打给用户："系统正在处理您的请求"）。
    """
    def _clean(text) -> str:
        t = str(text or "").strip()
        return "" if _is_mock_text(t) else t

    try:
        if isinstance(result, dict):
            meta = result.get("metadata") or {}
            display = _clean(meta.get("answer_display") or result.get("answer_display") or "")
            if display:
                return display
            return _clean(result.get("output") or result.get("answer") or "")
        meta = getattr(result, "metadata", None) or {}
        display = _clean(meta.get("answer_display") or "")
        if display:
            return display
    except Exception:
        pass
    return _clean(getattr(result, "output", "") or "")


def _is_mock_text(text) -> bool:
    """`[LLM_MOCK] ...` 是后端全候选失败的占位哨兵，不是模型说的话。

    2026-10-28 真机（Agnes 429 期间）：`/task` 收尾已经正确打了
    "⚠️ 任务未按预期收尾: LLM 服务暂不可用…"，紧接着又把
    `[LLM_MOCK] 系统正在处理您的请求...` 当正文打到屏幕上 —— 那是句假话
    （系统并没有在处理）。显示层一律当"没有正文"。
    """
    return "[LLM_MOCK]" in str(text or "")[:64]


def _clip_for_screen(text: str, limit: int = 0) -> str:
    """屏幕显示 — 2026-12-13 用户拍板：**默认完全不截断，全量显示**。

    旧语义 limit=2000 把长答复砍在半句话上，用户「截断了我还看啥」。
    现在 `limit<=0`（默认）原样全量返回；调用方**显式**传 `limit>0`
    才走截断 + 自然断点 + 尾部提示语（提示语去向随 `XIAOLEI_DESKTOP_RESULT`
    开关，与 react_core._desktop_result_file_enabled 同源）。
    """
    t = str(text or "")
    if limit <= 0 or len(t) <= limit:
        return t
    cut = t[:limit]
    brk = max(cut.rfind("\n\n"), cut.rfind("\n-"), cut.rfind("。\n"), cut.rfind("。"))
    shown = t[:brk + 1] if brk > limit // 2 else cut
    try:
        from core.multi_agent_v2.agents.react_core import (
            _desktop_result_file_enabled,
        )
        tail = (
            "…（完整答复已保存到桌面 v2_result.txt）"
            if _desktop_result_file_enabled()
            else "…（完整答复已打进执行日志）"
        )
    except Exception:  # noqa: BLE001
        tail = "…（完整答复已打进执行日志）"
    return shown + "\n\n" + tail


def _emit_llm_reply(cli, text) -> None:
    """把 LLM 兜底回复打到屏幕上 —— 空回复时也必须出声。

    `_chat_with_llm()` 在 provider 不可用/超时/限流时返回空串。调用点原来清一色写
    `if llm_response: print_chat_bubble(...)` —— 空串就**什么都不打**, 用户敲完消息
    看到的是纯黑屏 (2026-10-28 真机, 与"结尾没回复"同一类)。
    这里统一收口: 有回复就正常气泡 + 记账; 没回复就明确告知"没答上来", 不许静默。
    """
    reply = str(text or "").strip()
    if reply:
        print_chat_bubble(reply, is_user=False)
        try:
            cli.chat_history.append({"role": "assistant", "content": reply})
        except Exception:  # noqa: BLE001
            pass
        return
    print_warning(
        "⚠️ 没有可用的大模型（provider 不可用 / 超时 / 限流），这条消息没有得到回答。"
    )
    print_color("   可用 /model 查看当前模型，或稍后重试。", CliColors.GRAY)


def _subagent_output_for_screen(output) -> str:
    """子代理输出是给主代理看的 XML 信封 —— 打给用户前只取正文 (+产物路径)。

    `spawn.task()` 返回
    `<task id state><summary>…</summary><task_result>…</task_result><partial>…
     <subagent_handoff>…<task>` —— 这些标签是给主代理接续用的元数据。
    CLI 的 `/task` `/explore` `/build` 直接 print 它, 用户屏幕上就会出现
    `</task_result>\n</task>` 这种内部包装 (2026-10-28 真机)。

    规则: 有 `<task_result>` 就只取它; 顺带保留 `<artifacts>` (产物路径对用户有用);
    其余 (`<summary>` / `<partial>` / `<subagent_handoff>` / 失败续做指令) 一律不显示。
    没有信封 (普通文本) 时原样返回。
    """
    text = str(output or "")
    m = re.search(r"<task_result>\s*(.*?)\s*</task_result>", text, re.S)
    if not m:
        return text.strip()
    body = m.group(1).strip()
    a = re.search(r"<artifacts>\s*(.*?)\s*</artifacts>", text, re.S)
    if a and a.group(1).strip():
        body = f"{body}\n\n【产物】{a.group(1).strip()}"
    return body


def _render_agent_result(result) -> None:
    """把一次 agent 结果打到屏幕上 — 单一裁决: **只要模型给了答案就必须显示**。

    2026-10-20 真机 (切进旧会话问"你刚刚完成了什么样的任务？"): 模型答得很好,
    完整总结已经落进 `artifacts/final_answer.md`, 但收尾状态是 `idle_round_limit`
    → success=False, 旧代码只打一句 "❌ 执行失败", 答案直接被吞掉。用户看到的就是
    "它失败了" —— 其实它答完了。

    2026-10-26: 优先显示答复卡 (answer_display)；idle_round_limit 不再用 ⚠️ 吓人。
    """
    _out = _answer_for_display(result)
    from cli.colors import print_error as pe, print_success as ps
    if getattr(result, "success", False):
        if _out:
            ps(f"   {_out}")
        return
    if _out:
        _why = (str(getattr(result, "error", "") or "").strip()
                or str(getattr(result, "exit_reason", "") or "").strip())
        if _why == "idle_round_limit":
            # 真机最常见的收尾方式: 答案给完了, 模型没有更多动作 → 空闲收尾。
            # 这对用户不是错误, 别用"未按预期收尾"吓人。
            _head = "· 已给出回答（模型没有更多动作，自动收尾，不是报错）"
        elif _why:
            _head = f"⚠️ 任务未按预期收尾: {_why}"
        else:
            _head = "⚠️ 任务未正常收尾"
        ps(f"{_head}\n{_clip_for_screen(_out)}")
        return
    _err = str(getattr(result, "error", "") or "").strip()
    if not _err:
        # 模型只调了 update_goal 声明完成、正文一个字没写 → 别只打"执行失败"
        pe("❌ 没拿到回答：模型没有输出正文就结束了"
           "（它可能只声明了完成）。请再说一次，或直接点明「请用一段话回答」。")
    else:
        pe(f"❌ {_err}")


def _print_status_line() -> None:
    """M3 状态栏 — 主打印流末尾一行: 思考Xs · 工具N次 · 成功a/失败b · 子代理x/y · 轮次r/max。

    数字全部来自 AgentEventBus.stats() 事件累加 (纯快照读, 零副作用); import 失败静默,
    主流程零影响 (与 _fleet_live_guard 同红线)。"""
    try:
        from core.multi_agent_v2.agents.subagent import events as _ev
        from cli.colors import print_color, INACTIVE
        print_color("\n" + _ev.status_line(_ev.get_event_bus(), _ev.MAIN_AGENT_SID),
                    INACTIVE)
    except Exception:
        pass


def _print_step_lines() -> None:
    """M4 主打印流步骤列表 — 对齐 TUI 设计稿 §1「意图先于命令」。

    每条工具执行渲染为单行步骤 (非矩形框):
      ▸ 目标 · {task_description}            (如有)
      ✓/✗/▸ {intent_name} · {note} · {dur}s [展开]
    底栏分隔线 + 状态栏一行。
    无工具事件或 import 失败静默跳过, 主流程零影响。
    """
    try:
        from core.multi_agent_v2.agents.subagent.events import (
            get_event_bus, MAIN_AGENT_SID)
        from cli.colors import print_color, INACTIVE as _IN, CliColors as _C
        bus = get_event_bus()

        # 取主代理最近工具事件 + 最近一轮 task (goal)
        all_ev = bus.drain_recent(200, MAIN_AGENT_SID)
        tool_ev = [e for e in all_ev if e.kind in ("tool_start", "tool_end")]
        if not tool_ev:
            # 没有工具事件也要有状态栏（否则调用方还得自己补一行 → 重复）
            _print_status_line()
            return

        # 目标行 (从最近的 agent_task 字段提取)
        goal = next((str(getattr(e, "agent_task", "") or "").strip()
                     for e in reversed(all_ev)
                     if str(getattr(e, "agent_task", "") or "").strip()), "")
        if goal:
            # 2026-11-22 label 污染修复: 走统一清洗入口剥掉验证续跑脚手架
            # (半截 <当前任务> / "验证未通过"/"上次失败原因")，只显示用户原任务。
            try:
                from core.multi_agent_v2.agents.react_core import _continuation_task_label
                _goal_line = _continuation_task_label(goal)
            except Exception:
                _goal_line = (" ".join(goal.split()))[:64]
            # 清洗为空 = 全是脚手架且无原任务来源 → 不显示误导性的目标行
            if _goal_line:
                if len(_goal_line) > 64:
                    _goal_line = _goal_line[:63] + "…"
                print_color(f"  ▸ 目标 · {_goal_line}", _C.CYAN)

        # 配对 start/end → 步骤行。
        # 2026-10-26: 一轮里可能并发多个工具（读 merged.md 失败 + 读 a.md 成功），
        # 旧实现 `pending = {单个}` 会被后一个 start 覆盖 → 步骤显示成
        # "✗ 读 merged.md · 读 a.md · 路径不存在"（标题和结果错位）。
        # 改为按工具名排队，FIFO 配对。
        pending: dict = {}
        steps = []
        for e in tool_ev:
            tool = str(e.data.get("tool", ""))
            if e.kind == "tool_start":
                pending.setdefault(tool, []).append(e)
            elif e.kind == "tool_end" and pending.get(tool):
                start = pending[tool].pop(0)
                if not pending[tool]:
                    pending.pop(tool, None)
                ok = bool(e.data.get("ok", e.data.get("success", False)))
                intent = " ".join(str(start.data.get("intent", "") or "").split())
                head = (intent[:36] + "…") if len(intent) > 36 else (intent or tool)
                # 步骤摘要只留一行一句话: 旧写法原样贴工具长输出（读文件时是
                # "路径 + 覆盖几行 + 别再重读…"整段），一屏被它占满。
                note = " ".join(str(e.data.get("result_summary", "") or "").split())
                if len(note) > 60:
                    note = note[:59] + "…"
                dur = float(e.ts) - float(start.ts)
                icon = "✓" if ok else "✗"
                color = _C.GREEN if ok else _C.RED
                steps.append((icon, color, head, note, dur))

        # 进行中步骤（同一工具可能还有多个未收尾的 start）
        for tool, starts in pending.items():
            for s in starts:
                intent = " ".join(str(s.data.get("intent", "") or "").split())
                head = (intent[:36] + "…") if len(intent) > 36 else (intent or tool)
                steps.append(("▸", _C.CYAN, head, "进行中", 0.0))

        if not steps:
            _print_status_line()
            return

        # 渲染每步
        for icon, color, head, note, dur in steps:
            note_part = f" · {note}" if note else ""
            line = f"  {icon} {head}{note_part} · {dur:.1f}s"
            print_color(line, color)

        # 分隔线 + 状态栏
        print_color("  ─" + "─" * 48, _C.DIM)
        _print_status_line()
    except Exception:
        pass


def _fleet_live_guard():
    """执行期智能体视图守卫工厂 — 方案 A「单流时间线」默认接管 (cli/stream_view.py)。

    2026-10-28 用户拍板: 全屏覆盖层 (cli/fleet_live.py, alt-screen + fd 静音 dup2 +
    键读线程 — 四层补丁叠出来的架构) 退役为回退档, 默认走方案 A:
    不打断主打印流 (M1 人话工具行原样滚动), 子代理 = 流内的一行活动线 (前景窗口
    原地重写 / 后台窗口落定行), 引擎基础设施 WARNING 折叠 `△ 摘要`, 每轮末一条
    M3 状态行 (口径唯一), 每行带 HH:MM:SS 时间锚。

    开关: XIAOLEI_STREAM_VIEW=0 → 回退 legacy 全屏覆盖层 (再由 XIAOLEI_FLEET_LIVE
    门控);  门控未命中 (非 TTY/管道) → no-op 上下文, 主流程零影响。
    接线契约不变: 仍是守卫工厂行 + async with 包住 agent.execute 行
    (regress 守卫 test_regress_fleet_live_wiring 源读断言所在),
    覆盖全部入口 (REPL / one-shot argv / /agent·/chat·/smart / 续接)。
    """
    if os.environ.get("XIAOLEI_STREAM_VIEW", "").strip() == "0":
        try:
            from cli.fleet_live import fleet_live_guard
            return fleet_live_guard()
        except Exception:
            pass
    try:
        from cli.stream_view import stream_view_guard
        return stream_view_guard()
    except Exception:
        class _Noop:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

        return _Noop()


def _workflow_gen_timeout() -> float:
    """LLM 生成 workflow 脚本的单次等待上限（秒）。

    2026-10-28 真机: 固定 120s 把正常生成砍死 —— ⑦ 复跑（20:06）日志
    `LLM 写脚本失败 (降级固定模板): LLM 写脚本异常: TimeoutError`，
    而同机实测单次 LLM 调用常见 80~140s（`LLM 慢调用 138.8s`），
    复杂任务的脚本（含 GUIDE + 模板）必然超 120s → 每次都降级单 agent，
    ⑦/⑩ 因此从来没跑到真正的多 agent 编排。
    默认 240s（够 8k token 输出的两倍余量），`XIAOLEI_WORKFLOW_GEN_TIMEOUT` 可覆盖。
    """
    _raw = (os.environ.get("XIAOLEI_WORKFLOW_GEN_TIMEOUT") or "").strip()
    try:
        _v = float(_raw)
        if _v > 0:
            return _v
    except ValueError:
        pass
    return 240.0


# ── 自动断点续跑：LLM 语义（非正则）意图识别 + 自动恢复（2026-12-15 P0）────────

async def _classify_resume_intent(user_text: str, latest_fail: dict) -> bool:
    """用 LLM 语义（千万不要正则）判断用户输入是否表达"断点续跑"意图。

    仅在存在失败断点时才被调用，避免空转。返回 True 表示用户想"继续/接着做/结合
    上面的分析"等，系统应自动恢复断点并续跑。

    失败/不可用时返回 False（降级：不自动续跑，按新任务处理），绝不抛异常。
    """
    try:
        from core.engine.llm_backend import get_llm_router

        router = get_llm_router()
        if not router or not router.is_available():
            return False

        exit_reason = str(latest_fail.get("exit_reason", "") or "")
        label = str(latest_fail.get("label", "") or "")
        workdir = str(latest_fail.get("workdir", "") or "")
        ts = str(latest_fail.get("ts", "") or "")
        prompt = (
            "用户刚才输入了一句话，系统里有一个之前失败的任务断点。请判断用户这句话是否"
            "表达了“继续之前失败的任务 / 断点续跑 / 接着完成 / 结合上面的分析”这类意图。\n\n"
            f"用户输入：{user_text}\n\n"
            f"失败断点：中断原因={exit_reason}，时间={ts}，工作目录={workdir}，标签={label}\n\n"
            "只输出 JSON：{\"resume\": true/false, \"confidence\": 0.0-1.0}\n"
            "不要输出其他文字。"
        )
        resp = await asyncio.wait_for(
            router.chat(
                [{"role": "user", "content": prompt}],
                temperature=0,
                max_tokens=120,
            ),
            timeout=10,
        )
        raw = str(resp or "").strip()
        if not raw:
            return False
        import json as _json
        _start = raw.find("{")
        _end = raw.rfind("}")
        if _start >= 0 and _end > _start:
            _data = _json.loads(raw[_start:_end + 1])
        else:
            _data = _json.loads(raw)
        return bool(_data.get("resume", False)) and float(
            _data.get("confidence", 0) or 0
        ) >= 0.5
    except Exception:  # noqa: BLE001 — 意图分类旁路，绝不阻断主链路
        logger.debug("_classify_resume_intent 降级为 False", exc_info=True)
        return False


async def _auto_restore_and_continue(cli, user_text: str, latest_fail: dict) -> str | None:
    """自动恢复断点检查点的文件状态，返回拼接后的续跑请求文本（或 None 表示不恢复）。

    流程：
      1. 用 checkpoints.restore 把文件恢复到检查点时的状态（基于 git 影子仓库 .orig 快照）
      2. 返回提示语，告诉模型文件已恢复、接着哪里做

    失败时返回 None，主流程按新任务处理，绝不抛异常。
    """
    try:
        from core.services.checkpoints import restore as _ckpt_restore

        sid = str(latest_fail.get("sid", "") or "")
        cp_id = str(latest_fail.get("id", "") or "")
        workdir = str(latest_fail.get("workdir", "") or "") or os.getcwd()
        if not sid or not cp_id:
            return None

        ok = _ckpt_restore(sid, cp_id, workdir=workdir)
        if not ok:
            logger.warning("自动断点续跑：checkpoints.restore 失败，sid=%s cp=%s", sid, cp_id[:12])
            return None

        exit_reason = str(latest_fail.get("exit_reason", "") or "未知")
        return (
            f"[自动断点续跑] 已把文件恢复到检查点 {cp_id[:12]} 的状态（中断原因：{exit_reason}）。"
            "请基于恢复后的文件状态，接着完成之前未做完的任务，重新验证并落地交付物。"
        )
    except Exception:  # noqa: BLE001 — 恢复旁路，绝不阻断
        logger.debug("_auto_restore_and_continue 旁路失败", exc_info=True)
        return None


class ChatHandler:
    """Handles chat, run, analyze, scrape, automate, orchestrate, smart, workflow commands."""

    def __init__(self, cli):
        self.cli = cli
        self._prompt_template = self._load_prompt_template()
        # 2026-10-07 P1+P2: 澄清弹窗单轮守卫 — 每个用户请求最多弹一次, 重跑期间保持 True
        self._clarification_round = False

    def _current_session_bot(self) -> str:
        """B1b 2026-10-30（遗留项 1）: 取「本会话归属 bot」——JS 工作区目录 / 提示词注入用。

        优先读会话层显式注入的 `self.cli.session_bot`（CLI/UI 会话携带归属 bot 时设置）；
        未设则懒读子进程 env `XIAOLEI_SESSION_BOT`（tool_executor 在 execute_python 注入，
        与 js_workflow._resolve_workflow_by_name / 快照落桶同口径）。
        回滚开关 `XIAOLEI_WF_BOT_DIR=0` 生效时返回 ""（跳过 bot 目录，恢复旧行为）。
        """
        if os.environ.get("XIAOLEI_WF_BOT_DIR", "1") == "0":
            return ""
        bot = getattr(self.cli, "session_bot", "") or os.environ.get("XIAOLEI_SESSION_BOT", "")
        return str(bot or "").strip()

    def _load_prompt_template(self) -> str:
        """从 workflows/.workflow_prompt_template.md 读取 workflow prompt 模板"""
        template_path = (
            Path(__file__).parent.parent.parent
            / "workflows" / ".workflow_prompt_template.md"
        )
        if template_path.exists():
            return template_path.read_text(encoding="utf-8")
        return self._builtin_template()

    def _builtin_template(self) -> str:
        """内置后备模板（文件被删时保证可用）"""
        return (
            "生成 JS Workflow 脚本，必须包含 export const meta + export default async function。\n\n"
            "【可用 API】\n"
            "  - agent(prompt, {label, isFinal}) — 启动一个子 Agent 执行子任务\n"
            "  - parallel([thunks]) — 并行启动多个 agent，等待全部完成\n"
            "  - $dag({key: spec}) — 声明式 DAG 编排\n"
            "  - phase(title) — 标记阶段性进度分组\n"
            "  - log(msg) — 输出进度消息\n\n"
            "任务：{{task}}\n\n"
            "开始写 workflow："
        )

    # ──────────────────────────────────────────────
    # /run
    # ──────────────────────────────────────────────

    async def handle_run(self, parsed_cmd: ParsedCommand):
        """处理执行工作流命令"""
        request = parsed_cmd.action if parsed_cmd.action else parsed_cmd.remaining
        if not request:
            print_error("请提供任务描述")
            return

        from cli.base import WorkflowEngineWrapper

        wrapper = WorkflowEngineWrapper()
        start = time.time()
        result = await wrapper.create_and_execute(request, session_id=self.cli.session_id)
        elapsed = time.time() - start

        success = result.get("success", False)
        self.cli._display_workflow_result(result)
        log_info(f"执行完成: success={success}, 耗时={elapsed:.1f}s")

    # ──────────────────────────────────────────────
    # /orchestrate
    # ──────────────────────────────────────────────

    # ──────────────────────────────────────────────
    # /task /explore /analyze /build — 子代理快捷命令
    # ──────────────────────────────────────────────

    async def handle_task_subagent(self, parsed_cmd: ParsedCommand):
        """用 task 子代理执行（通用）"""
        request = parsed_cmd.action or parsed_cmd.remaining or ""
        if not request:
            print_error("请提供任务描述")
            return
        await self._run_with_subagent(request, "general")

    async def handle_explore_subagent(self, parsed_cmd: ParsedCommand):
        """用 explore 子代理探索"""
        request = parsed_cmd.action or parsed_cmd.remaining or ""
        if not request:
            print_error("请提供任务描述")
            return
        await self._run_with_subagent(request, "explore")

    async def handle_analyze_subagent(self, parsed_cmd: ParsedCommand):
        """用 analyze 子代理深度分析"""
        request = parsed_cmd.action or parsed_cmd.remaining or ""
        if not request:
            print_error("请提供任务描述")
            return
        await self._run_with_subagent(request, "analyze")

    async def handle_build_subagent(self, parsed_cmd: ParsedCommand):
        """用 build 子代理开发构建"""
        request = parsed_cmd.action or parsed_cmd.remaining or ""
        if not request:
            print_error("请提供任务描述")
            return
        await self._run_with_subagent(request, "build")

    async def _run_with_subagent(self, request: str, agent_type: str):
        """子代理快捷命令 —— **走主代理派发 + 汇总**（2026-10-28 简化，另一条线 ①）。

        旧实现直连 `spawn.task()`，屏幕上打的是子代理原文：`<task_result>` XML
        信封、`<partial>` 断点、`⚠️ 子代理未按预期收尾` 系统话术、"你声明任务完成
        但系统中没有交付物"这类**写给模型看的指令**。用户要的是**主代理看完了
        给你的一句话**，所以改走主代理链路：

          主代理 → 用 task 工具派子代理 → 需要时 read_agent_history 查它做到哪
                 → 写汇总（结论 + 产物 + 失败原因）→ 屏幕上只有汇总。

        子代理的原始流水只落 `messages` 表，想看就 `/agent watch <id>` / 裸 `/agent <id>`
        切过去。不碰 react_core 判定线（判定归并行会话），这里只改屏幕链路派发。
        """
        _hint = (
            f"[子代理模式 · {agent_type}]\n"
            f"用 task 工具派一个 {agent_type} 子代理去执行下面这件事，然后由你向我汇总。\n"
            f"硬要求：\n"
            f"  1) 必须用 task 工具派子代理，不要自己直接动手；\n"
            f"  2) 汇总只写结论 + 产物路径 + 失败原因，**不要粘贴子代理的原始输出或 XML 标签**；\n"
            f"  3) 子代理没跑完/报错，就用 read_agent_history 查它做到了哪一步，如实汇报；\n"
            f"  4) 结尾给一句「想看过程：/agent watch <session_id>」。\n\n"
            f"任务：\n{request}"
        )
        await self.handle_smart_request_with_history(_hint)

    async def handle_orchestrate(self, parsed_cmd: ParsedCommand):
        """多Agent JS 编排 — 2 种 Pattern 可显式指定, 不指定则 LLM 自动选。

        /orchestrate <任务>           LLM 自动匹配 Pattern
        /orchestrate 1 <任务>        强制 ① 纯并行收集→汇总
        /orchestrate 3 <任务>        强制 ③ 复杂 DAG 拓扑
        /orchestrate help            列出 2 种 Pattern 说明
        """
        _PATTERN_NAMES = {
            "1": "① 纯并行收集→汇总（最常用）",
            "3": "③ 复杂 DAG 拓扑（部分依赖 + 部分并行）",
        }
        action = (parsed_cmd.action or "").strip()
        remaining = parsed_cmd.remaining or ""
        full = remaining or action or ""

        # Phase 1 (2026-11-18): /orchestra / /orchestrate 运行时自动开启 DAG 状态机，
        # 使编排 run 能接线状态机钩子并向 WebSocket 广播实时事件。退出前恢复原值，
        # 避免污染后续非编排命令（XIAOLEI_DAG_STATE_MACHINE 默认关，不影响其他命令）。
        _dag_sm_was = os.environ.get("XIAOLEI_DAG_STATE_MACHINE", "")
        os.environ["XIAOLEI_DAG_STATE_MACHINE"] = "1"

        def _reset_dag_sm_env() -> None:
            if _dag_sm_was:
                os.environ["XIAOLEI_DAG_STATE_MACHINE"] = _dag_sm_was
            else:
                os.environ.pop("XIAOLEI_DAG_STATE_MACHINE", None)

        def _show_pattern_list(title: str = ""):
            """显示 2 种 Pattern 完整列表 (第二层可见性)。"""
            from cli.colors import print_info
            if title:
                print_info(f"\n{title}")
            print_info("  2 种 Pattern:")
            for k, v in _PATTERN_NAMES.items():
                print_info(f"  {k:>2}  {v}")
            print_info("  用法: /orchestrate <编号> <任务>  (不写编号 → LLM 自动匹配)")
            print_info("  示例: /orchestrate 1 对比三个搜索平台的百度热搜")
            print_info("        /orchestrate 3 分析当前项目架构")

        if full.lower() == "help":
            _show_pattern_list("◇ 多Agent JS 编排 — 2 种 Pattern (workflows/.workflow_prompt_template.md)")
            _reset_dag_sm_env()
            return

        # Phase 4 (2026-11-19): 独立 HTML 监控网页（替代 Electron 窗口）。
        # 编排结束后在 _run_ad_hoc 出口处打印 dag-monitor.html URL（带 runId），
        # 用户直接在浏览器打开即可查看实时/历史 DAG 状态。Electron 不再启动。
        # 裸 /orchestrate (无参数) — TTY 弹 Pattern 选择框 (与澄清选项共用 popups);
        # 非 TTY (管道/重定向) 保留原打印列表 (第二层可见, 行为逐字节不变)
        if not full:
            if sys.stdin.isatty() and sys.stdout.isatty():
                sel = await maybe_offload(lambda: select_option(
                    "请选择 Pattern 编号",
                    [f"{k}. {v}" for k, v in _PATTERN_NAMES.items()],
                    allow_custom=False,   # 系统固定 2 Pattern (2026-11-15 默认翻转后显式关「其他」)
                ))
                from cli.colors import print_info
                m_sel = re.match(r"^(\d+)", str(sel)) if sel else None
                # P0-3 (2026-11-10) 漏改修复: sel 现为 PickedOption (红线③
                # str(sel)==label), re.match 不得直接吃对象 (TypeError)。
                number = m_sel.group(1) if m_sel else ""
                if number not in _PATTERN_NAMES:
                    print_info("已取消 /orchestrate")
                    _reset_dag_sm_env()
                    return
                from cli.colors import _console
                from cli.tui_bridge import maybe_offload
                try:
                    # 全屏 TUI: 同步 input() 在事件循环线程里会冻界面 (被兜底拒绝)
                    task = (await maybe_offload(
                        lambda: _console.input("请输入任务描述: "))).strip()
                except (EOFError, KeyboardInterrupt):
                    task = ""
                if not task:
                    print_info("已取消 /orchestrate")
                    _reset_dag_sm_env()
                    return
                from cli.colors import log_status
                log_status(f"使用 Pattern {_PATTERN_NAMES[number].split(' ')[0]}: "
                           f"{_PATTERN_NAMES[number].split(' ')[1]}", color="cyan")
                # 强制指定时直接传给 _llm_write_workflow, 跳过 LLM 自动分类 (同编号前缀路径)
                self._forced_pattern = number
                await self._run_ad_hoc(task)
                self._print_dag_monitor_url()
                _reset_dag_sm_env()
                return
            _show_pattern_list("◇ 多Agent JS 编排 — 请选择 Pattern 编号")
            _reset_dag_sm_env()
            return

        # 提取可选的 Pattern 编号前缀 (1 或 3, 数字 + 空格)
        forced_pattern = ""
        m = re.match(r"^(\d+)\s*", full)
        if m and m.group(1) in _PATTERN_NAMES:
            forced_pattern = m.group(1)
            task = full[m.end():].strip()
        else:
            task = full

        if not task:
            # 裸编号 (如 /orchestrate 3) 缺任务 — 列 2 种 + 示例
            from cli.colors import print_info
            _show_pattern_list(f"◇ Pattern {forced_pattern} 已选，还缺任务描述:")
            print_info(f"\n  完整示例: /orchestrate {forced_pattern} <你的任务描述>")
            _reset_dag_sm_env()
            return

        if forced_pattern:
            from cli.colors import log_status
            log_status(f"使用 Pattern {_PATTERN_NAMES[forced_pattern].split(' ')[0]}: "
                       f"{_PATTERN_NAMES[forced_pattern].split(' ')[1]}", color="cyan")
            # 强制指定时直接传给 _llm_write_workflow，跳过 LLM 自动分类
            self._forced_pattern = forced_pattern
        await self._run_ad_hoc(task)
        self._print_dag_monitor_url()
        # 同步启动 Electron 监控窗口（带 runId，加载我们修复的 dag-monitor.html）。
        # 若 Electron 不可用或不希望弹窗，用户可直接在浏览器打开上面打印的 URL。
        try:
            from core.multi_agent_v2.orchestration.exec_context import current_run_id as _current_run_id
            _rid = _current_run_id()
            if _rid:
                self._start_electron_monitor(_rid)
        except Exception:
            pass
        _reset_dag_sm_env()

    def _print_dag_monitor_url(self) -> None:
        """编排结束后打印独立 DAG 监控网页 URL（带 runId），并自动打开浏览器。

        用户直接在浏览器打开即可查看实时/历史 DAG 状态。
        可通过 XIAOLEI_DAG_MONITOR_BASE 覆盖监控页基地址（默认 http://127.0.0.1:8001）。

        2026-11-19: 实际逻辑委托给 exec_context.print_dag_monitor_url，
        以便 js_workflow 的建机点也能直接调用，在编排执行期间即可打开浏览器，
        而不必等到编排全部结束。
        """
        from core.multi_agent_v2.orchestration.exec_context import print_dag_monitor_url
        print_dag_monitor_url()

    def _start_electron_monitor(self, run_id: str | None = None) -> None:
        """启动 Electron DAG 监控窗口（--monitor=<runId> 标志）。

        Electron 不可用时不阻塞编排；窗口在编排期间通过 WebSocket
        接收 DAG 状态机的实时广播事件。
        传入 run_id 后窗口会加载 dag-monitor.html?runId=<run_id> 并直接展示该运行的 DAG 拓扑。
        """
        # 双通道去重（2026-11-29）：编排期/结尾的浏览器 tab 已为该 run 认领过
        # 监控面 → 不再重复弹 Electron 窗。三条通道同进程，共用 runId 认领。
        if run_id:
            try:
                from core.multi_agent_v2.orchestration.exec_context import claim_monitor_open
                if not claim_monitor_open(run_id):
                    return
            except Exception:
                pass
        try:
            ui_omb_dir = "/Volumes/应用及项目扩展/小雷版agent/ui/omb"
            electron_bin = os.path.join(ui_omb_dir, "node_modules", ".bin", "electron")
            main_script = os.path.join(ui_omb_dir, "electron-xlb", "main.mjs")
            args = [electron_bin, main_script]
            if run_id:
                args.append(f"--monitor={run_id}")
            else:
                args.append("--monitor")
            subprocess.Popen(
                args,
                cwd=ui_omb_dir,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except Exception as e:
            logger.error("Electron 监控窗口启动失败: %s", e)

    async def _llm_decompose_task(self, task: str) -> list:
        """用 LLM 动态将任务分解为子任务"""
        try:
            from core.engine.llm_backend import get_llm_router

            router = get_llm_router()
            if not router or not router.is_available():
                return []

            prompt = (
                "将以下任务拆解为3个独立的子任务，每个子任务聚焦一个不同的维度。\n"
                "输出格式：每行一个子任务标题，不要序号，不要引号。\n\n"
                f"任务：{task[:200]}\n\n"
                "如果是分析类任务，示例：网站架构分析 | 用户体验评估 | 性能优化建议\n"
                "如果是创建/构建类任务（写代码、做游戏、生成文件），示例：界面和样式创建 | 游戏逻辑实现 | 交互和输出文件\n"
                "开始："
            )
            resp = await asyncio.wait_for(
                router.chat(
                    [{"role": "user", "content": prompt}],
                    temperature=0.3,
                    max_tokens=300,
                ),
                timeout=15.0,
            )
            text = str(resp).strip() if resp else ""
            if not text or "[LLM_MOCK]" in text:
                return []

            lines = [line.strip() for line in text.split("\n") if line.strip()]
            lines = [line for line in lines if line and not line.startswith("示例")]
            lines = [re.sub(r"^\d+[\.\)、]\s*", "", line) for line in lines]
            return lines[:3]
        except Exception:
            return []


    @staticmethod
    def _normalize_html_path(path: str) -> str:
        """把 did_write_paths / facts.artifacts 里的路径归一成真实落盘路径。

        处理 LLM 的路径幻觉（run 1795507757_bccd192d）：agent 真写到了
        ~/Desktop/site-test/index.html，但 did_write_paths 记的是
        `<cwd>/~/Desktop/site-test/index.html`（cwd 拼在字面 ~ 前）。
        os.path.expanduser 只处理 `~` 在开头的情况，故按「去掉 ~ 之前的前缀」
        还原；仅在归一化后的路径真存在时才采用，否则回退原路径由调用方跳过。
        """
        if not isinstance(path, str) or not path.strip():
            return ""
        p = path.strip()
        cand = os.path.expanduser(p)
        if os.path.exists(cand):
            return cand
        if "~/" in p:
            idx = p.index("~/")
            if idx > 0:
                cand2 = os.path.expanduser(p[idx:])
                if os.path.exists(cand2):
                    return cand2
        return cand

    @staticmethod
    def _extract_html_paths_from_wr(wr) -> List[str]:
        """从 WorkflowResult 的 agent_graph 节点元数据中提取实际写入的 .html 产物路径。

        节点元数据里的 facts.artifacts[].path 和 did_write_paths 记录了
        agent 实际写入的文件路径（已 expanduser），比脚本里声明的路径更准确。
        """
        html_paths: List[str] = []
        seen: set[str] = set()
        nodes = (getattr(wr, "agent_graph", None) or {}).get("nodes") or []
        for node in nodes:
            if not isinstance(node, dict):
                continue
            meta = node.get("metadata") or {}
            facts = meta.get("facts") or {}
            for art in (facts.get("artifacts") or []):
                if isinstance(art, dict):
                    path = art.get("path")
                    if path and re.search(r"\.html?$", path, re.I):
                        p = ChatHandler._normalize_html_path(path)
                        if p and p not in seen and os.path.exists(p):
                            seen.add(p)
                            html_paths.append(p)
            for path in (meta.get("did_write_paths") or []):
                if path and re.search(r"\.html?$", path, re.I):
                    p = ChatHandler._normalize_html_path(path)
                    if p and p not in seen and os.path.exists(p):
                        seen.add(p)
                        html_paths.append(p)
        return html_paths

    async def _run_ad_hoc(self, task: str):
        """ad-hoc 模式：JS Workflow 编排"""
        from cli.animated_spinner import print_section
        from cli.colors import CLAUDE, log_status, print_error as pe

        print_section("Multi-Agent Orchestration")

        script = ""

        if task.strip().startswith("export const meta") or task.strip().startswith(
            "export default"
        ):
            log_status("检测到 JS 脚本，直接执行", color=CLAUDE)
            script = task
        elif task.endswith(".js") and os.path.exists(task):
            log_status(f"加载 JS 文件: {task}", color=CLAUDE)
            with open(task, "r", encoding="utf-8") as f:
                script = f.read()
        else:
            log_status("LLM 正在编写 JS Workflow 脚本...", color=CLAUDE)
            script = await self._llm_write_workflow(task)
            if script:
                self._archive_workflow_script(script, task)
            if script and not self._validate_workflow_script(script, task):
                log_status("LLM 脚本语义校验未通过，使用固定模板", color="yellow")
                script = ""
            if not script:
                _reason = getattr(self, "_last_workflow_reject_reason", "")
                log_status(
                    "LLM 写脚本失败，使用固定模板"
                    + (f"（产物命名红线拒收: {_reason}）" if _reason else ""),
                    color="yellow",
                )
                task_safe = task[:300].replace("`", "\\`").replace("$", "\\$")
                script = f"""
export const meta = {{
    name: "单Agent执行",
    description: "LLM不可用，直接用agent执行任务",
    phases: [
        {{"title": "执行", "detail": "直接执行任务"}},
    ],
}}

export default async function() {{
    globalThis._globalTask = `{task_safe}`
    const results = await $dag({{ 执行: {{ task: async () => {{
        phase("执行")
        return await agent(`{task_safe}`, {{ label: "执行", timeout: 300, isFinal: true }})
    }} }} }})
    return results["执行"]
}}
"""

        try:
            from core.multi_agent_v2.workflow import run_claude_workflow

            # ponytail: 如果 task 是本地目录路径，作为 args.path 传入 workflow
            workflow_args = None
            _stripped = task.strip()
            if os.path.isdir(_stripped):
                workflow_args = {"path": os.path.abspath(_stripped)}

            wr = await run_claude_workflow(script, args=workflow_args)

            _wr_text = str(wr.output or "").strip()
            if _wr_text:
                # 有产出就显示 —— success=False 只是"没按预期收尾", 不是"没结果"。
                # 2026-10-28: 旧写法 `if wr.success and wr.output` 会把失败但确实
                # 产出了内容的编排打成"编排完成但无结果", 与机械汇总的初衷相反。
                if not wr.success:
                    log_status(
                        f"编排未按预期收尾: {wr.error or '无输出'}"
                        " —— 以下是各 agent 的实际产出",
                        color="yellow",
                    )
                text = _wr_text
                print(f"\n  \033[1;37m◇ \033[0m\033[1mResult\033[0m")
                # 2026-10-28: 原来 `text[:1000]` 是**静默截断** —— 长结果被砍在
                # 半句话上, 用户以为答复就到那里结束了。改走 _clip_for_screen
                # (2026-12-13 起用户拍板不截断: 默认全量显示，不再传 1000 上限)。
                print(f"  {_clip_for_screen(text)}")
                if wr.phases:
                    print(f"\n  \033[2mPhases: {' → '.join(p.title for p in wr.phases)}  ·  {wr.elapsed:.1f}s\033[0m")
                if wr.agent_graph and (wr.agent_graph.get('nodes') or wr.agent_graph.get('edges')):
                    g = wr.agent_graph
                    phases_data = [{"title": p.title, "detail": p.detail} for p in wr.phases] if wr.phases else []
                    g['_phases'] = phases_data
                    _render_agent_graph(g)
            else:
                # 2026-10-28: 光说"无结果"用户不知道死在哪。把 agent 执行情况带上 ——
                # 失败节点名 + 完成/失败计数, 否则用户只能看到一个空错误。
                _nodes = [n for n in ((wr.agent_graph or {}).get("nodes") or []) if isinstance(n, dict)]
                _failed = [str(n.get("label") or "?") for n in _nodes if n.get("status") == "failed"]
                _done_n = sum(1 for n in _nodes if n.get("status") == "done")
                _detail = ""
                if _nodes:
                    _detail = f" · {len(_nodes)} 个 agent: {_done_n} 完成 / {len(_failed)} 失败"
                    if _failed:
                        _detail += f"（失败: {', '.join(_failed[:5])}）"
                log_status(
                    f"编排完成但无结果: {wr.error or '无输出'}{_detail}",
                    color="yellow",
                )

            # ── 2026-11-24: 编排完成后自动打开交付物网页 ──
            # 节点元数据里记录的实际写入路径比脚本声明的更准确；
            # 只打开真正落盘的 .html/.htm，不存在的跳过，失败不影响编排结果。
            try:
                _html_paths = self._extract_html_paths_from_wr(wr)
                if not _html_paths:
                    # 回落到脚本静态提取（只保留真实存在的）
                    from core.multi_agent_v2.workflow.js_workflow import (
                        _extract_html_paths_from_script,
                    )
                    _html_paths = [
                        p for p in _extract_html_paths_from_script(script)
                        if os.path.exists(p)
                    ]
                for _html_path in _html_paths:
                    try:
                        subprocess.Popen(
                            ["open", _html_path],
                            start_new_session=True,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                        )
                        log_status(f"已打开交付物网页: {_html_path}", color="cyan")
                    except Exception as _open_err:
                        logger.warning(
                            "打开交付物网页失败 %s: %s", _html_path, _open_err)
            except Exception:
                logger.warning(
                    "自动打开交付物网页异常 (不影响编排结果): %s",
                    traceback.format_exc())
        except Exception as e:
            # ponytail: 语法错误时打印前500字符方便调试
            if script:
                _snippet = script[:500].replace("\\", "\\\\").replace("`", "\\`")
                print(f"    \033[2;37m[debug] 生成脚本前500字符:\033[0m\n{_snippet}\n    \033[2;37m[debug] 脚本总长度: {len(script)} 字符\033[0m")
            pe(f"编排执行失败: {e}")

        # ── 2026-10-28: 游戏任务确定性命中 ③（贪吃蛇/打砖块/俄罗斯方块等常见游戏词）。
    # 词表命中走本地判定，省掉一次 LLM 分类调用 + 不受 temp=0 漂移影响。
    # 命中任一关键词（小写包含）→ _match_game_task 返回 True。
    # 2026-11-20: 10 种 Pattern 精简为 ①/③ 两种，游戏开发本质是 DAG
    # （设计→并行实现模块→集成），原 ⑩ 游戏专用 pattern 删除，关键词重定向到 ③。
    _GAME_TASK_KEYWORDS = (
        "贪吃蛇", "打砖块", "俄罗斯方块", "植物大战僵尸", "数独",
        "消消乐", "愤怒的小鸟", "2048", "贪食蛇", "四子棋", "五子棋",
        "国际象棋", "纸牌", "扫雷", "弹球", "街机",
    )

    @staticmethod
    def _match_game_task(task: str) -> bool:
        """任务文本含任一游戏关键词 → True（确定性命中 ③，游戏开发是 DAG 场景）。"""
        low = (task or "").lower()
        return any(kw in low for kw in ChatHandler._GAME_TASK_KEYWORDS)

    def _archive_workflow_script(self, script: str, task: str) -> str:
        """把 LLM 生成的脚本存到桌面：`{name}.js` + `_last_workflow.js`。

        返回实际存档路径（失败返回空串，不抛）。

        2026-10-28 真机根因（逐 pattern 扫描期间的第二个 D 类 bug）：
        这段存档逻辑原来直接写在 `_run_ad_hoc` 里，用了**从未 import 的** `_re`
        （模块只 `import re`）→ 每次都抛 `NameError: name '_re' is not defined`
        → 被 `except Exception` 吞掉 → 桌面永远没有脚本存档，而旧守卫只做
        源码文本断言（`except` 里有 log 就行）+ 自己复刻一遍存档逻辑，
        所以"修好了"的判定纯属自欺。现在拆成方法本身可被真实调用测试。
        """
        try:
            _name = "workflow"
            _m = re.search(r"name:\s*['\"]([^'\"]+)", script)
            if _m:
                _name = _m.group(1).strip().replace(" ", "_")[:40]
            else:
                _safe = re.sub(r"[^\w]", "_", task[:30]).strip("_")[:30]
                if _safe:
                    _name = _safe
            # B1b 2026-10-30（遗留项 1）: bot 感知存档 —— 有归属 bot 时存档进
            # $HOME/.xiaolei/workflows/{bot_key}/（与 _resolve_workflow_by_name 最优先
            # 搜索路径同目录，LLM 生成的「按名引用 workflow」放这里最优先被解析）；
            # 无 bot / 回滚开关 XIAOLEI_WF_BOT_DIR=0 → 保持桌面旧行为（不回归）。
            _bot_dir = ""
            try:
                from core.multi_agent_v2.workflow.js_workflow import (
                    _current_bot_workspace_dir,
                    _safe_bot_key,
                )

                if self._current_session_bot():
                    _home = os.environ.get("HOME", "")
                    if _home:
                        # 与 _resolve_workflow_by_name 的 bot 目录同口径
                        # （~/.xiaolei/workflows/{bot_key}），但 HOME 感知（测试可重定向）
                        _bot_dir = os.path.join(
                            _home, ".xiaolei", "workflows",
                            _safe_bot_key(self._current_session_bot()),
                        )
            except Exception:
                _bot_dir = ""
            if _bot_dir:
                _archive_dir = _bot_dir
            else:
                _archive_dir = os.path.expanduser("~/Desktop")
            os.makedirs(_archive_dir, exist_ok=True)
            _path = os.path.join(_archive_dir, f"{_name}.js")
            # 如果文件已存在，加序号
            if os.path.exists(_path):
                _base = _path.rsplit(".", 1)[0]
                _n = 1
                while os.path.exists(f"{_base}_{_n}.js"):
                    _n += 1
                _path = f"{_base}_{_n}.js"
            # 同时更新 _last_workflow.js 方便快速查看最新（随存档目录走）
            _last = os.path.join(_archive_dir, "_last_workflow.js")
            with open(_last, "w", encoding="utf-8") as _f:
                _f.write(script)
            with open(_path, "w", encoding="utf-8") as _f:
                _f.write(script)
            try:
                from cli.colors import log_status
                log_status(f"已保存脚本到 {_path}", color="white")
            except Exception:
                pass
            return _path
        except Exception as _e:
            # 2026-10-28: 存档失败不得静默（原 bare pass 导致桌面缺脚本零感知）
            _st = f"workflow 脚本存档到桌面失败（不影响执行）: {_e}"
            try:
                from cli.colors import log_status
                log_status(_st, color="yellow")
            except Exception:
                print(f"⚠️ {_st}")
            return ""

    # ── Pattern 顺序规则（2026-11-02 实跑暴露）────────────────────────
    # 现场 (run 1793622187): /orchestrate 2 (② 串行流水线) 日志打印「使用
    # Pattern ②」，_forced_pattern 也正确传进来，但拼 prompt 时无条件追加
    # 「独立模块必须用 parallel() 并行，禁止串行」→ 与 ② 模板直接冲突，
    # 生成出 [Phase] 并行生成 / [Parallel] Starting 2 tasks（串行变并行，
    # 前一步输出传不过去）。串行型 pattern 必须反过来要求串行。
    _SERIAL_PATTERNS = {"③"}  # 复杂 DAG 拓扑（有数据依赖，需串行）
    _SERIAL_PATTERN_WORDS = ("串行", "迭代", "→验证", "→ 验证")

    def _pattern_order_rule(self, matched_pattern: str, extracted: str = "") -> str:
        """按 Pattern 类型给「串行/并行」规则（委托模块级单一来源）。"""
        return _pattern_order_rule_rule(matched_pattern, extracted)

    async def _llm_write_workflow(self, task: str) -> str:
        """用 LLM 根据任务描述生成 JS Workflow 脚本"""
        try:
            from core.engine.llm_backend import get_llm_router

            router = get_llm_router()
            if not router or not router.is_available():
                self._forced_pattern = ""
                return ""

            # ── 第一步：匹配 Pattern（_forced_pattern 由 /orchestrate <编号> 显式指定; 否则 LLM 自动分类）──
            _forced = getattr(self, "_forced_pattern", "")
            if _forced:
                # 显式指定编号 → 直接转成 ①/③ 圈码, 跳过 LLM 分类
                _NUM2CIRC = {"1": "①", "3": "③"}
                matched_pattern = _NUM2CIRC.get(_forced, "")
            else:
                # ── 确定性前置：任务含游戏关键词 → 直接 ③（游戏开发是 DAG 场景），省掉 LLM 分类调用 ──
                # 2026-10-28 贪吃蛇事故：游戏词命中 → ③ 复杂 DAG（设计→并行实现模块→集成），
                # 省掉 LLM 分类调用，确定性命中。不命中才走 LLM 分类 prompt（仅 ①/③）。
                matched_pattern = ""
                _kw_hit = self._match_game_task(task)
                if _kw_hit:
                    matched_pattern = "③"
                if not matched_pattern:
                    pattern_match_prompt = (
                        "从以下2个pattern中选出最匹配以下任务的编号，只输出编号(如 ③)，不要其他文字。\n\n"
                        "① 纯并行→汇总（多源搜索/多平台对比）\n"
                        "③ 复杂DAG（代码生成/多模块）\n\n"
                        "任务：" + task[:300] + "\n\n编号："
                    )
                    pattern_resp = await asyncio.wait_for(
                        router.simple_chat(pattern_match_prompt, temperature=0, max_tokens=10),
                        timeout=15.0,
                    )
                    matched_pattern = str(pattern_resp or "").strip()[:3]
            # 用完即清, 不跨调用残留
            self._forced_pattern = ""

            # ── 第二步：靶向注入 Pattern 提示 ──
            extracted = self._extract_pattern_sections(matched_pattern)
            order_rule = self._pattern_order_rule(matched_pattern, extracted)
            if extracted:
                rules = (
                    "严格按照以下模板的结构生成 workflow。\n"
                    + order_rule
                    + "可以组合/嵌套多个模板来满足任务需求。\n"
                )

                prompt = _compose_workflow_prompt(
                    matched_pattern, extracted, self._prompt_template, task)
                del rules  # 已并入 _compose_workflow_prompt（单一来源）
            else:
                prompt = _compose_workflow_prompt(
                    matched_pattern, extracted, self._prompt_template, task)
            # ── 产物命名契约: 结构自由(模板仅参考), 命名红线机器门禁 ──
            # 事故 2026-09-20: LLM 自由作文的 workflow 里 8 个 agent 互写桌面文件,
            # 产物文件名与 agent 无关 → 互相覆盖 + 无法追溯 (见 workflow_contract docstring)
            from core.multi_agent_v2.workflow.workflow_contract import (
                WORKFLOW_CONTRACT_GUIDE,
                js_syntax_error,
                lint_workflow_script,
                violations_to_feedback,
            )
            # 2026-11-21: 约束前置 —— 红线必须在参考模板/任务之前出现。
            # 事故复盘: 旧写法把 GUIDE 拼在末尾, 模型先看到完整模板再读到红线,
            # 模板示例主导生成, 红线被当成脚注 → xxx.js 这种"引用没人写的文件"
            # 反复出现。把契约放最前, 模型先读约束再看例子。
            prompt = WORKFLOW_CONTRACT_GUIDE + "\n\n" + prompt
            # B1b 2026-10-30（遗留项 1）: bot 工作区目录指引 —— LLM 侧此前不知道
            # 「你的 JS 存到 ~/.xiaolei/workflows/{bot}/」（_resolve_workflow_by_name
            # 搜索路径已插最前，但生成期/存档期没人告知 LLM）。注入一段，让 LLM
            # 生成「按名称引用 workflow」的脚本时优先写进本 bot 工作区目录。
            _bot = self._current_session_bot()
            if _bot:
                try:
                    from core.multi_agent_v2.workflow.js_workflow import (
                        _current_bot_workspace_dir,
                    )

                    _wf_dir = _current_bot_workspace_dir()
                except Exception:
                    _wf_dir = ""
                if _wf_dir:
                    prompt += (
                        f"\n\n【本会话 bot 工作区目录】{_wf_dir}\n"
                        "若生成的 workflow 需要「按名称引用 / 嵌套调用其它 workflow」"
                        "（workflow(name) 形式），优先把对应 .js 文件写到该 bot 工作区目录"
                        f"（{_wf_dir}），执行期会被最优先解析。"
                        "产物文件（agent 的 write_file 落盘目标）仍按任务本身要求，"
                        "不要把产物写到该工作区目录。"
                    )
            self._last_workflow_reject_reason = ""

            def _script_problems(_text: str):
                """生成期门禁 = 命名契约(lint) + JS 语法(node --check)。

                2026-10-28 真机 (run 1793179124): 语法错脚本 lint 全过 → 直接丢给
                Node → SyntaxError → 0 个 agent 跑起来、整条编排零产出。语法错必须
                走和 lint 同一条打回/降级路径。
                """
                if not _text:
                    return []
                _v = lint_workflow_script(_text)
                if _v:
                    return _v
                _err = js_syntax_error(_text)
                if _err:
                    return [
                        "脚本 JS 语法错误，Node 无法加载: "
                        + _err
                        + " —— 请检查模板串/括号/引号是否闭合，重新输出完整脚本"
                    ]
                return []

            text = await self._generate_workflow_once(router, prompt)
            violations = _script_problems(text)
            # 拒收 + 打回重生成 (保持结构自由, 只修红线项)。2026-10-27: 1 次 → 2 次,
            # mario 案: 首写 DESIGN.md 不带 label, 打回 1 次后 LLM 仍不合规 → 整条
            # 多 agent 编排被降级单 agent; 多 1 次打回显著降低降级概率。
            reject_rounds = 0
            while violations and reject_rounds < 2:
                reject_rounds += 1
                retry_prompt = prompt + violations_to_feedback(violations)
                text = await self._generate_workflow_once(router, retry_prompt)
                violations = _script_problems(text)
            if violations:
                self._last_workflow_reject_reason = "; ".join(violations[:3])
                log_warning(f"LLM workflow 脚本产物命名红线未达标, 拒收(打回 {reject_rounds} 次后): {self._last_workflow_reject_reason}")
                return ""
            return text
        except Exception as e:
            # P3 (2026-10-27 治可观测缺口): LLM 写脚本失败原本静默吞掉
            # (except Exception: return ""), 用户只看到"LLM 写脚本失败, 使用固定模板"
            # 不知道是 pattern_match 超时 / generation 失败 / LLM 全挂中的哪一种。
            # 把具体原因记进 _last_workflow_reject_reason (降级文案会展示) + 日志,
            # 下次 15:20 那种"全挂降级"事故能直接看出"LLM 写脚本失败: <原因>"。
            import traceback
            _reason = f"LLM 写脚本异常: {type(e).__name__}: {str(e)[:120]}"
            self._last_workflow_reject_reason = _reason
            try:
                log_warning(_reason)
            except Exception:
                pass
            try:
                import logging
                logging.getLogger(__name__).warning(
                    "LLM 写脚本失败 (降级固定模板): %s\n%s",
                    _reason, traceback.format_exc()[:800])
            except Exception:
                pass
            return ""

    async def _generate_workflow_once(self, router, prompt: str) -> str:
        """单次 LLM 生成 + 提取 JS 脚本 (去 markdown 包裹, 截掉代码后散文)。

        提取失败/LLM 不可用返回 ""。
        """
        resp = await asyncio.wait_for(
            router.chat(
                [{"role": "user", "content": prompt}],
                temperature=0.3,
                max_tokens=8192,
            ),
            timeout=_workflow_gen_timeout(),
        )
        text = str(resp).strip() if resp else ""
        if not text:
            # 2026-10-28 真机: ⑥/⑩ 多次"LLM 写脚本失败，使用固定模板"后面什么都没有,
            # 用户无从判断是限流、超时、还是脚本不合规 —— 空返回必须留下原因。
            self._last_workflow_reject_reason = (
                "LLM 返回空（限流/超时/所有后端均失败）→ 降级固定单 agent 模板"
            )
            return ""
        if "[LLM_MOCK]" in text:
            self._last_workflow_reject_reason = (
                "LLM 返回 [LLM_MOCK] 占位（没有可用后端）→ 降级固定单 agent 模板"
            )
            return ""

        # 去掉 markdown 代码块标记
        text = text.removeprefix("```javascript").removeprefix("```js").removeprefix("```")
        text = text.removesuffix("```").strip()
        # 去掉 LLM 在代码前加的中文说明
        export_idx = text.find("export const meta")
        if export_idx >= 0:
            text = text[export_idx:].strip()
        # 截掉代码后面的中文说明
        # ponytail: 跳过 template literal `...` 内的 ${...} 避免 brace 计数被干扰
        fn_idx = text.find("export default async function")
        if fn_idx >= 0:
            brace_count = 0
            started = False
            in_backtick = False
            for i in range(fn_idx, len(text)):
                ch = text[i]
                if ch == '`':
                    in_backtick = not in_backtick
                    continue
                if in_backtick:
                    continue
                if ch == '{':
                    brace_count += 1
                    started = True
                elif ch == '}':
                    brace_count -= 1
                    if started and brace_count == 0:
                        text = text[:i+1].strip()
                        break
        if "export const meta" not in text:
            self._last_workflow_reject_reason = (
                "LLM 返回内容里没有可执行的 workflow 脚本（缺 export const meta，提取失败）"
                "→ 降级固定单 agent 模板"
            )
            return ""
        return text

    def _extract_pattern_sections(self, pattern_str: str) -> str:
        """从 workflow 模板中提取匹配编号的代码段"""
        nums = re.findall(r'[①-⑩]', pattern_str)
        if not nums:
            return ""
        path = Path(__file__).parent.parent.parent / "workflows" / ".workflow_prompt_template.md"
        if not path.exists():
            return ""
        sections = re.split(r"\n(?=### [①-⑩])", path.read_text(encoding="utf-8"))
        matched = []
        for s in sections:
            m = re.match(r"### ([①-⑩])", s.strip())
            if m and m.group(1) in nums:
                matched.append(s.strip())
        return "\n\n---\n\n".join(matched)

    def _validate_workflow_script(self, script: str, task: str) -> bool:
        if "export const meta" not in script:
            return False
        if "export default" not in script or "async function" not in script:
            return False
        return True

    # ──────────────────────────────────────────────
    # /analyze
    # ──────────────────────────────────────────────

    async def handle_analyze(self, parsed_cmd: ParsedCommand):
        """/analyze 命令"""
        action = parsed_cmd.action or "visualize"
        params = parsed_cmd.params

        think_start(f"数据分析: {action}")
        think_analyze("数据分析")
        think_plan([
            {"title": "数据分析", "description": f"执行{action}分析"},
            {"title": "生成结果", "description": "生成分析报告或图表"},
        ])

        think_step(1)
        think_log(f"正在执行{action}分析...")

        try:
            from cli.base import WorkflowEngineWrapper

            wrapper = WorkflowEngineWrapper()
            workflow = {
                "name": f"分析_{action}",
                "description": f"{action}分析",
                "steps": [{
                    "type": "analyze", "action": action, "params": params,
                    "description": f"执行{action}分析",
                }],
                "generate_report": True,
            }
            # ponytail P2: 原把 str(workflow) JSON 串传成 user_request (与 workflow 语义不符);
            # 现直接写临时 workflow 文件, 按文件执行
            import json as _json
            import tempfile
            _tmp = Path(tempfile.gettempdir()) / f"xiaolei_analyze_{action}.json"
            _tmp.write_text(_json.dumps(workflow, ensure_ascii=False), encoding="utf-8")
            result = await wrapper.execute_workflow_file(str(_tmp))
            think_complete(1, success=True)
            think_step(2)
            think_log("生成分析结果...")
            think_complete(2, success=True)
            think_summarize(True, result)
            self.cli._display_workflow_result(result)
        except Exception as e:
            think_complete(1, success=False, error=str(e))
            think_summarize(False)
            log_error(f"分析失败: {e}")

    # ──────────────────────────────────────────────
    # /scrape
    # ──────────────────────────────────────────────

    async def handle_scrape(self, parsed_cmd: ParsedCommand):
        """/scrape 命令"""
        site = parsed_cmd.action or "微博"
        action = parsed_cmd.params.get("action", "热搜top10")

        think_start(f"爬取{site}: {action}")
        think_analyze("数据爬取")
        think_plan([
            {"title": "连接网站", "description": f"访问{site}网站"},
            {"title": "获取数据", "description": f"获取{action}数据"},
            {"title": "保存结果", "description": "保存数据到文件"},
        ])

        think_step(1)
        think_log(f"正在连接{site}...")

        try:
            from cli.base import WorkflowEngineWrapper

            wrapper = WorkflowEngineWrapper()
            workflow = {
                "name": f"爬虫_{site}",
                "description": f"爬取{site}数据",
                "steps": [{
                    "type": "scrape", "site": site, "action": action,
                    "description": f"爬取{site}{action}",
                }],
                "generate_report": True,
            }
            result = await wrapper.create_and_execute(str(workflow), mode="workflow", session_id=self.cli.session_id)
            think_complete(1, success=True)
            think_step(2)
            think_log(f"获取{action}数据...")
            think_complete(2, success=True)
            think_step(3)
            think_log("保存数据...")
            think_complete(3, success=True)
            think_summarize(True, result)
            self.cli._display_workflow_result(result)
        except Exception as e:
            think_complete(1, success=False, error=str(e))
            think_summarize(False)
            log_error(f"爬取失败: {e}")

    # ──────────────────────────────────────────────
    # /automate
    # ──────────────────────────────────────────────

    async def handle_automate(self, parsed_cmd: ParsedCommand):
        """/automate 命令"""
        action = parsed_cmd.action
        params = parsed_cmd.params
        if not action:
            print_error("请提供自动化操作，如: /automate open_app --app Safari")
            return

        think_start(f"自动化操作: {action}")
        think_analyze("GUI自动化")
        think_plan([{"title": f"执行{action}", "description": f"执行{action}操作"}])

        think_step(1)
        think_log(f"正在执行{action}...")

        try:
            from cli.base import WorkflowEngineWrapper

            wrapper = WorkflowEngineWrapper()
            workflow = {
                "name": f"CLI自动化_{action}",
                "description": f"CLI触发的{action}操作",
                "steps": [{
                    "type": "automate", "action": action, "params": params,
                    "description": f"执行{action}",
                }],
                "generate_report": False,
            }
            result = await wrapper.create_and_execute(str(workflow), mode="workflow", session_id=self.cli.session_id)
            think_complete(1, success=True)
            think_summarize(True, result)
            self.cli._display_workflow_result(result)
        except Exception as e:
            think_complete(1, success=False, error=str(e))
            think_summarize(False)
            log_error(f"自动化失败: {e}")

    # ──────────────────────────────────────────────
    # /chat
    # ──────────────────────────────────────────────

    async def handle_chat(self, parsed_cmd: ParsedCommand):
        """/chat 命令"""
        valid_modes = {"simple", "deep", "expert", "quick"}
        action = parsed_cmd.action or ""
        remaining = parsed_cmd.remaining.strip()

        if action in valid_modes:
            mode = action
            initial_message = remaining
        else:
            mode = "simple"
            initial_message = (action + " " + remaining).strip()

        if initial_message:
            self.cli.chat_mode = True
            print_color(f"\n进入聊天模式 ({mode})...", CliColors.BLUE)
            print_chat_bubble(initial_message, is_user=True)
            self.cli.chat_history.append({"role": "user", "content": initial_message})
            await self.handle_smart_request_with_history(initial_message)
            await self._chat_mode_loop()
        else:
            await self._start_chat_mode(mode)

    async def _start_chat_mode(self, mode: str = "simple"):
        """进入聊天模式"""
        self.cli.chat_mode = True
        print_color(f"\n进入聊天模式 ({mode})...", CliColors.BLUE)
        print_color("输入 quit/exit/bye 退出聊天模式，/clear 清空历史", CliColors.GRAY)
        print_color(f"当前会话: {self.cli.session_id}", CliColors.GRAY)
        await self._chat_mode_loop()

    async def _chat_mode_loop(self):
        """聊天模式核心循环"""
        while self.cli.chat_mode:
            try:
                # 全屏 TUI 常驻时, 同步 get_chat_input() 会在事件循环线程里读 stdin
                # → 冻住整个界面 (旧实现只能报"不支持")。改走应用自带的输入行。
                user_input = await _read_chat_line(self.cli)
                if user_input is None:      # 应用被关掉 (C-d) → 退出聊天模式
                    self.cli.chat_mode = False
                    break

                if user_input.lower() in ["quit", "exit", "bye", "结束"]:
                    print_color("👋 退出聊天模式", CliColors.BLUE)
                    self.cli.chat_mode = False
                    break

                if not user_input.strip():
                    continue

                # 方案C: /feedback 命令识别
                if user_input.strip().lower().startswith("/feedback"):
                    await self.handle_feedback(user_input)
                    continue

                self.cli.chat_history.append({"role": "user", "content": user_input})
                print_chat_bubble(user_input, is_user=True)

                parsed_cmd = self.cli.command_parser.parse(user_input)

                if parsed_cmd.is_command:
                    if parsed_cmd.command_type == CommandType.CLEAR:
                        self.cli.chat_history = []
                        print_color("聊天历史已清空", CliColors.BLUE)
                    else:
                        await self.cli.handle_command(parsed_cmd)
                else:
                    await self.handle_smart_request_with_history(user_input)

            except KeyboardInterrupt:
                print_color("\n👋 退出聊天模式", CliColors.BLUE)
                self.cli.chat_mode = False
                break
            except Exception as e:
                log_error(f"聊天处理失败: {e}")

    async def handle_smart_request_with_history(self, request: str):
        """带历史记录的智能请求处理"""
        if not request.strip():
            return

        # 文本内 -c/--continue/继续上次 识别（同 handle_smart_request, 不靠 argv）
        from core.memory.task_continuation import (
            list_request_from_text, maybe_attach_continuation, render_unfinished_list,
        )
        if list_request_from_text(request):
            # REPL 里的 `-c list`: 与 argv 同口径 —— 只列不接, 不进 ReAct
            print(render_unfinished_list())
            return
        # 2026-11-29 D 组: pending 外层循环「继续」回复通道 —— 内层 waiting_for_user
        # / task_stuck 交接后, 用户的「继续/继续修复」或同任务换词必须先重驱原循环
        # 而不是开新 smart_request 又拉闸; 无候选/无命中返回 False 落原流程。
        try:
            from cli.handlers.loop_handler import try_resume_pending_loop
            if await try_resume_pending_loop(request, self.cli):
                return
        except Exception:
            logger.warning("外层循环继续回复通道异常（非致命）", exc_info=True)
        request, _c_attached, _c_marker = maybe_attach_continuation(
            request, task_hint=_session_task_hint(self.cli))
        if _c_marker and not _c_attached and "<任务接续>" not in request:
            print_warning("没有可续接的未完成任务 (goals/ 下无未完成快照), 按新任务处理")
            if not request.strip():
                return

        # 2026-10-26: 切回旧会话追问"上次做了什么" → 直答历史，不进 ReAct。
        if await _try_answer_prior_work_question(self.cli, request):
            return

        from core.multi_agent_v2.agents.base.models import Task
        from core.multi_agent_v2.agents.base.work_agent import WorkAgent

        initial_message = request
        # 修复(B): 用 CLI 会话 id 作为 agent_id 传入——同一 CLI 会话的所有任务复用
        # 同一个 session id，~/.xiaolei/sessions/{id}.json 对话历史能跨任务累加，
        # "上回合说过什么/最近产物是什么" 才能被记住。否则每个 WorkAgent 随机 id，
        # 历史文件永远读不到上一回合。
        # 2026-10-20 修正: 不再 `[:8]` 截断 —— /switch 切进的会话 id 可能是
        # ISO (`2026-10-19T12:38:41...`) 或 slug (`2026-10-01_053510_标题`) 形态,
        # 截断成 8 位会落到**另一条**会话上 (消息写错地方)。
        _cli_sess = str(getattr(self.cli, 'session_id', '') or '').strip() or uuid.uuid4().hex[:8]
        agent = WorkAgent(agent_id=_cli_sess)
        # ponytail: cli_user 默认 id，接 user_id 模块后可替换
        agent.user_id = str(getattr(self.cli, 'user_id', 'cli_user'))
        _prior = _prior_conversation_block(self.cli, request)
        task = Task(task_id=uuid.uuid4().hex[:8], type="general",
                    description=_task_description_with_prior(request, _prior))

        # ── 规划模式 (2026-11-20): /plan 开着的 chat 轮 — 只写计划 + 只读探查 ──
        # 与 base.py::execute 入口同链路: 完成后走 cli/plan_gate 三分支弹窗
        # (执行 / 不执行 / 补充重规划)。flag 经 task.context 传给 WorkAgent → run_unified。
        _plan_active = False
        try:
            _p = self.cli.command_parser if hasattr(self.cli, "command_parser") else None
            # 2026-11-22: 读属性 (合并 /plan 标记位 + confirm_tier T0 档位);
            # T0 档位即规划模式 (Shift+Tab 切到), 下一任务轮自动走 plan_only,
            # 只写计划到 ~/.xiaolei/plans/, 不执行不写 Desktop。
            _plan_active = bool(getattr(_p, "plan_mode_active", False))
        except Exception:
            _plan_active = False
        if _plan_active:
            task.context["plan_only_mode"] = True

        guard = _fleet_live_guard()  # 执行期智能体视图覆盖层 — 见模块级 _fleet_live_guard 文档
        async with guard:
            try:
                result = await agent.execute(task)
            except Exception as e:
                print_error(f"❌ 执行异常: {e}")
                return
        # 步骤列表末尾自带状态栏 (无工具事件也会打), 不再单独打一次 → 避免重复两行
        _print_step_lines()
        # 2026-11-22: 任务轮结束同步标记位 (T0 规划模式下一轮仍自动点亮, 标记位仅供
        # /plan 命令 toggle 和底栏「规划模式」常显; 任务入口不读它, 读 confirm_tier.plan_only_active)。
        try:
            from core.services import confirm_tier as _ct
            _ct.sync_parser_state(self.cli.command_parser if hasattr(self.cli, "command_parser") else None)
        except Exception:
            pass

        # ── 规划模式完成弹窗 (2026-11-20): 与 base.py::execute 入口同一条链路 ──
        # /plan 开着的 chat 轮: 规划轮跑完弹三分支 (执行 / 不执行 / 补充重规划)。
        # 2026-11-22 死锁修复: 判据从 result.success 改为「计划已落盘」——规划模式
        # 禁止写交付物, success 必 False, 旧口径导致弹窗永不出现、无法切 T1。
        # 选执行 → 带计划文本重跑执行轮 (解门), 结果走下方正常显示路径。
        try:
            from cli.plan_gate import plan_ready as _plan_ready
        except Exception:
            _plan_ready = None
        _has_plan = bool(_plan_ready(_cli_sess)) if _plan_ready else False
        if _plan_active and (result.success or _has_plan) and str(getattr(result, "exit_reason", "") or "") != "user_interruption":
            try:
                from cli.plan_gate import run_plan_gate

                def _ar_to_dict(_ar) -> dict:
                    return {"success": bool(_ar.success),
                            "exit_reason": str(getattr(_ar, "exit_reason", "") or ""),
                            "output": _ar.output}

                async def _chat_plan_reexec(text: str) -> dict:
                    _ar = await WorkAgent(agent_id=_cli_sess).execute(
                        Task(task_id=uuid.uuid4().hex[:8], type="general", description=text))
                    return _ar_to_dict(_ar)

                async def _chat_plan_replan(text: str) -> dict:
                    _t2 = Task(task_id=uuid.uuid4().hex[:8], type="general", description=text)
                    _t2.context["plan_only_mode"] = True
                    _ar = await WorkAgent(agent_id=_cli_sess).execute(_t2)
                    return _ar_to_dict(_ar)

                _gate = await run_plan_gate(request, {"success": True},
                                            _chat_plan_reexec, _chat_plan_replan,
                                            session_id=_cli_sess)
                if _gate is not None:
                    _gate_action, _gate_extra = _gate
                    if _gate_action == "execute":
                        guard2 = _fleet_live_guard()
                        async with guard2:
                            result = await WorkAgent(agent_id=_cli_sess).execute(
                                Task(task_id=uuid.uuid4().hex[:8], type="general",
                                     description=_gate_extra))
                        _print_step_lines()
            except Exception:
                pass

        # ── 澄清结构化选项弹窗 (2026-10-07 P1+P2): 同 handle_smart_request 的
        #    单轮守卫 + "补充信息：<label>" 重跑, 无选项/取消走下方原有显示 ──
        meta = getattr(result, "metadata", None) or {}
        opts = meta.get("clarification_options")
        question = meta.get("clarification_question")
        if not opts and result.success and str(result.output or "").lstrip().startswith("需要您的确认"):
            question, opts = parse_clarified_options(str(result.output))
        # ── 2026-11-11: 验证/契约门 3 次催改用尽后的「继续修/收手」弹窗 — 专用分支,
        #    必须在通用 opts 弹窗之前 (它只认 "需要您的确认" 前缀 + result.success 真值,
        #    本分支的 result.success=False 走不到通用分支)。选「继续」→ 带修复指令续跑
        #    (retries 由门侧 _verification_blocked_retries 把关, 只给 1 次, 防死循环:
        #    同轮第二次弹窗被门侧挡住); 选「收手」/取消 → 原样显示失败结果。
        _vb_seen = False
        if meta.get("verification_blocked") and meta.get("clarification_options"):
            _vb_opts = meta.get("clarification_options")
            _vb_q = meta.get("clarification_question") or "验证未通过（3 次催改后仍红），是否继续？"
            # P0-B (2026-11-21 断章修复): 续跑措辞数据源 —— 门归因 (opts) + 验证器族
            # 记录 (本会话账本, user_id 口径同 agent.user_id = cli.user_id); 弹窗「其他」
            # 用户输入不再被读成失败原因, 「重跑验证器」只在会话真有验证器族记录时说。
            _vb_uid = str(getattr(self.cli, "user_id", "cli_user") or "cli_user")
            # P1-B (2026-11-12): 非交互 (无 TUI/终端) → select_option 无可弹, 老行为
            # 静默收手; 现自动走「继续」(带 1 次续接), 日志标注 (WARNING 单一来源
            # 在 _non_interactive_auto_continue); 交互场景行为零变化 (走 select_option)。
            _vb_auto_continue, _vb_sel = _non_interactive_auto_continue(meta, _vb_opts)
            from core.multi_agent_v2.agents.clarification_options import (
                PICK_ACTION_ACCEPT_PASS_SPEC,
            )
            if not _vb_auto_continue and _is_interactive_tty():
                try:
                    _vb_sel = await maybe_offload(lambda: select_option(
                        _vb_q, _vb_opts, reject_mode=True, multi=True,
                        progress_lines=_progress_lines_from_meta(meta)))
                except Exception:
                    _vb_sel = None
            if _vb_auto_continue:
                if getattr(_vb_sel, "action", "accepted") == PICK_ACTION_ACCEPT_PASS_SPEC:
                    # P3: 用户/系统裁决放行 spec 缺失 —— 不续跑修复，保留失败结果供显示
                    logger.warning(
                        "验证门弹窗: 用户裁决放行 spec 缺失（标记 spec 未验证，不作完成凭证）")
                    _vb_seen = True
                else:
                    _vb_followup = _verification_followup(
                        _vb_sel, opts=_vb_opts,
                        has_verifier_family=_session_has_verifier_family(
                            _vb_uid, _cli_sess))
                    from core.multi_agent_v2.agents.verify_claim import verification_followup
                    _vb_retry = int(meta.get("verification_blocked_retries") or 0) + 1
                    with verification_followup(_vb_retry):
                        await self.handle_smart_request_with_history(_vb_followup)
                    return
            if _vb_sel is not None:
                _vb_action = getattr(_vb_sel, "action", "accepted")
                if _vb_action == PICK_ACTION_ACCEPT_PASS_SPEC:
                    # P3: 用户/系统裁决放行 spec 缺失 —— 不续跑修复，保留失败结果供显示
                    logger.warning(
                        "验证门弹窗: 用户裁决放行 spec 缺失（标记 spec 未验证，不作完成凭证）")
                    _vb_seen = True
                elif _vb_action == "rollback":
                    # P1 (2026-12-15): 回滚续做 —— 把文件恢复到检查点状态后继续执行
                    _rc_meta = meta.get("rollback_confirm")
                    if _rc_meta:
                        from types import SimpleNamespace
                        from core.memory.rollback_confirm import (
                            RollbackConfirmPayload,
                            rollback_action_selected,
                        )
                        _rc = RollbackConfirmPayload(**_rc_meta)
                        _rb_ctx = SimpleNamespace(rollback_confirm=_rc)
                        _rb = rollback_action_selected(
                            _rb_ctx, checkpoint_id=_rc.checkpoint_id)
                        if _rb.get("ok"):
                            _rolled = ", ".join(_rb.get("rolled_back", []))
                            logger.info(
                                "验证门弹窗: 用户选「回滚续做」→ 已回滚到 %s, 文件：%s",
                                _rb["checkpoint_id"][:12], _rolled)
                            _vb_followup = (
                                f"已回滚到检查点 {_rb['checkpoint_id'][:12]}"
                                + (f"（文件：{_rolled}）" if _rolled else "")
                                + "，文件已恢复到检查点状态，请基于回滚后的状态继续执行任务，重新验证并落地交付物。"
                            )
                            from core.multi_agent_v2.agents.verify_claim import verification_followup
                            _vb_retry = int(meta.get("verification_blocked_retries") or 0) + 1
                            with verification_followup(_vb_retry):
                                await self.handle_smart_request_with_history(_vb_followup)
                            return
                        else:
                            logger.warning("回滚失败：%s", _rb.get("error"))
                            _vb_seen = True
                    else:
                        logger.warning("回滚续做：未找到 rollback_confirm 载体")
                        _vb_seen = True
                elif _vb_action in ("accepted", "edited"):
                    _vb_followup = _verification_followup(
                        _vb_sel, opts=_vb_opts,
                        has_verifier_family=_session_has_verifier_family(
                            _vb_uid, _cli_sess))
                    logger.info("验证门弹窗: 用户选「继续」→ 带修复指令续跑")
                    # 防死循环: 续接只给 1 次 —— 把已用次数经 ContextVar 交给下个 run_react
                    # (新 ctx), 门侧 retries>=1 就不再弹第二次, 直接如实失败。
                    from core.multi_agent_v2.agents.verify_claim import verification_followup
                    _vb_retry = int(meta.get("verification_blocked_retries") or 0) + 1
                    with verification_followup(_vb_retry):
                        await self.handle_smart_request_with_history(_vb_followup)
                    return
                # rejected / 取消 → 继续到 _vb_seen = True
            _vb_seen = True   # 收手/取消/放行 → 下方通用分支不再重弹同一组选项
            # 收手 / 取消 → 落回下方原有失败显示 (exit_reason=verification_failed, success=False)
        # ── 2026-11-20 Part A: 任务收尾「未完成任务 → 是否继续执行 <task>?」确认弹窗 ──
        # core 只挂 goal_continue 标记 + 两个选项 (core 零 UI); 本分支消费:
        #   交互: 选「继续」→ 带续做词显式续跑 (goal_continue_followup 封顶, 防死循环);
        #          选「收手」/取消 → 休眠 (旧 goal 已 save_unfinished_goal 留盘, 后续 继续 / -c 仍可接)。
        #   非交互: 不自动续跑 (自动续跑正是要堵的静默劫持面), 打一行休眠指路后落失败显示。
        if (not _vb_seen and meta.get("goal_continue") and meta.get("clarification_options")
                and not getattr(self, "_clarification_round", False)):
            _gc_task = str(meta.get("goal_continue_task") or "").strip()
            _gc_opts = meta.get("clarification_options")
            _gc_q = str(meta.get("clarification_question") or "") or f"任务「{_gc_task}」未完成，是否继续执行？"
            if _is_interactive_tty():
                _gc_sel = None
                try:
                    _gc_sel = await maybe_offload(lambda: select_option(_gc_q, _gc_opts, reject_mode=True,
                                                   multi=False, allow_custom=True))
                except Exception:
                    _gc_sel = None
                # 2026-12-18 P0-B: 自定义输入通道 — 用户作答原文透传进续跑指令
                # (meta 键 goal_continue_user_reply; select_option 自定义返回裸 str,
                # 空输入 → None = 取消, 落收手分支)
                _gc_ok, _gc_reply = _gc_reply_from_select(_gc_sel)
                if _gc_ok:
                    if _gc_reply:
                        meta["goal_continue_user_reply"] = _gc_reply
                    from core.multi_agent_v2.agents.goal_store import goal_continue_followup
                    _gc_n = int(meta.get("goal_continue_retries") or 0) + 1
                    with goal_continue_followup(_gc_n):
                        await self.handle_smart_request_with_history(
                            _gc_continuation_instruction(_gc_task, meta))
                    return
                _vb_seen = True   # 收手/取消 → 休眠, 下方通用分支不再重弹同一组选项
            else:
                log_info(
                    f"任务「{_gc_task}」未完成已保存，可用 `xiaolei -c` 或说「继续」接着做"
                    "（本次不自动续跑）。")
                _vb_seen = True   # 非交互: 不自动续跑, 走下方普通失败渲染
        if not _vb_seen and opts and not getattr(self, "_clarification_round", False):
            self._clarification_round = True
            try:
                sel = await maybe_offload(lambda: select_option(question or str(result.output or "")[:120], opts,
                                          allow_custom=True,
                                          reject_mode=True, multi=True))
                if sel:
                    # P0-3: PickedOption — 驳回走 "（驳回）..." 措辞, LLM 换方案;
                    # str(sel) == sel.label (老行为), as_followup() 带 action 语义
                    followup = f"{request}。补充信息：{_sel_followup(sel)}"
                    await self.handle_smart_request_with_history(followup)
                    return
            finally:
                self._clarification_round = False

        if result.success:
            answer = str(result.output or "")
            if answer:
                # 2026-10-26: 屏幕显示答复卡 (answer_display)；chat_history / 记忆
                # 仍存模型原文 (下一轮上下文不能被"结论/产物"卡污染)。
                _display = _clip_for_screen(_answer_for_display(result) or answer)
                # 2026-10-28 安全网（另一条线 ①）: 主代理偶尔会把子代理的
                # `<task …>` XML 信封原样贴回来 —— 用户不该看到 `<task_result>` /
                # `<subagent_handoff>` 这些内部标签。命中完整信封时只取正文
                # (正常路径由提示词禁止, 这里是显示层兜底)。
                if "<task " in _display and "</task>" in _display:
                    _display = _clip_for_screen(_subagent_output_for_screen(_display))
                print_chat_bubble(_display, is_user=False)
                self.cli.chat_history.append({"role": "assistant", "content": answer})
        else:
            # 2026-10-28: 收尾状态不理想 ≠ 没有答案。旧实现在这里**什么都不打**
            # (整个分支只有 if result.success)，用户看到的就是"执行完没回复"。
            # 走与主路径同一个裁决函数: 有正文就显示 (带一行 ⚠️ 说明), 无正文才报错。
            # 2026-11-13 (用户现场「点继续后没反应」): 单命令模式下先改写 REPL 的
            # `-c` 指路**再渲染**, 否则屏幕上仍会先打出用户敲不了的 `xiaolei -c`。
            _tail = _noninteractive_exit_hint(self.cli)
            if _tail:
                _rewrite_output_in_place(result)
            _render_agent_result(result)
            _fail_out = str(result.output or "").strip()
            if _fail_out:
                # 同一 REPL 的下一句还得接着这段聊, 失败收尾的正文也要记
                self.cli.chat_history.append({"role": "assistant", "content": _fail_out})
            if _tail:
                print(_tail)

            # ponytail: 对话结束后提取事实，失败静默
            try:
                from core.memory.memory_middleware import get_memory_middleware
                from core.learning.feedback import get_hub, FeedbackEvent
                mw = get_memory_middleware()
                uid = str(getattr(self.cli, 'user_id', 'cli_user'))
                asyncio.ensure_future(mw.process_turn(uid, initial_message, str(answer)[:2000]))

                # 方案C: 同步 emit every_turn 事件，让 MemorySink 记录每轮对话
                try:
                    hub = get_hub()
                    event = FeedbackEvent(
                        user_id=uid,
                        event_type="every_turn",
                        source="chat_handler",
                        payload={
                            "user_message": initial_message[:200],
                            "assistant_reply": str(answer)[:500],
                        },
                    )
                    asyncio.ensure_future(hub.emit(event))
                except Exception as hub_e:
                    logger.debug(f"FeedbackHub every_turn emit 失败: {hub_e}")
            except Exception:
                pass

    async def handle_smart_request(self, request: str):
        """处理智能请求"""
        print(f"\n{'='*70}")
        print(f"[DEBUG-ENTRY] handle_smart_request 开始 | 任务: {request[:120]}")
        print(f"{'='*70}\n")
        if not request.strip():
            return

        # 输入清洗：移除首尾匹配的引号对
        while len(request) >= 2 and request[0] == request[-1] and request[0] in '"''"':
            request = request[1:-1]
        request = request.strip()

        # 文本内 -c/--continue/继续上次 识别（不靠 argv）: goals 有未完成任务 →
        # 挂 <任务接续> 块续接, 避免 REPL 里"继续上次"开全新会话跑偏 (对齐 hermes -c)
        from core.memory.task_continuation import (
            list_request_from_text, maybe_attach_continuation, render_unfinished_list,
            build_continuation_context,
        )
        from core.memory.rollback_confirm import find_latest_failure_checkpoint
        if list_request_from_text(request):
            # REPL 里的 `-c list`: 与 argv 同口径 —— 只列不接, 不进 ReAct
            print(render_unfinished_list())
            return
        # 2026-11-29 D 组: pending 外层循环「继续」回复通道（同 with_history 版）
        try:
            from cli.handlers.loop_handler import try_resume_pending_loop
            if await try_resume_pending_loop(request, self.cli):
                return
        except Exception:
            logger.warning("外层循环继续回复通道异常（非致命）", exc_info=True)
        request, _c_attached, _c_marker = maybe_attach_continuation(
            request, task_hint=_session_task_hint(self.cli))
        if _c_marker and not _c_attached and "<任务接续>" not in request:
            from cli.colors import print_warning as _pw
            _pw("没有可续接的未完成任务 (goals/ 下无未完成快照), 按新任务处理")
        if not request.strip():
            return

        # ── 自动断点续跑：LLM 语义（非正则）识别“继续”意图（2026-12-15 P0）────────
        # 用户无需输入 /resume <cp_id>，也不必带 -c/--continue/继续上次 标记。
        # 若存在已记录的失败断点，用 LLM 语义判断用户输入是否表达“继续/接着做/结合上面的分析”
        # 这类续跑意图；是则自动恢复文件状态并拼接续接上下文，接着执行。
        # 红线：意图识别**不得用正则**，仅用 LLM；且仅在有失败断点时才调用 LLM（避免空转）。
        if not _c_attached:
            _latest_fail = find_latest_failure_checkpoint(
                sid=str(getattr(self.cli, "session_id", "") or "").strip() or None
            )
            if _latest_fail:
                try:
                    _resume_intent = await _classify_resume_intent(request, _latest_fail)
                except Exception:
                    _resume_intent = False
                    logger.debug("自动续跑意图分类异常，按新任务处理", exc_info=True)
                if _resume_intent:
                    _rc = await _auto_restore_and_continue(self.cli, request, _latest_fail)
                    if _rc is not None:
                        request = _rc
                    # 无论是否恢复成功，都把续接上下文拼进请求，让模型知道要接着干
                    _cont_block = build_continuation_context(
                        task_hint=_session_task_hint(self.cli),
                        session_id=str(_latest_fail.get("sid", "") or ""),
                    )
                    if _cont_block and "<任务接续>" not in request:
                        request = f"{request}\n\n{_cont_block}"

        # 问候快速路径：不调用ReAct，直接返回简短回应（已禁用）
        # greeting_patterns = ['你好', 'hello', 'hi', '嘿', '嗨', '早上好', '晚上好', '早安', '晚安']
        # if any(p in request.lower() for p in greeting_patterns):
        #     from cli.colors import print_success as ps
        #     ps(f"   你好！有什么可以帮你的？")
        #     return

        from cli.colors import print_error as pe, print_success as ps
        from cli.thinking_trace import get_trace
        from core.multi_agent_v2.agents.base.models import Task
        from core.multi_agent_v2.agents.base.work_agent import WorkAgent

        trace = get_trace()
        trace.enabled = True
        # 2026-10-26: 不再 [:80] 硬切 —— 续接请求的前 80 字是 "继续上次未完成任务
        # <任务接续> …"，切在 原任务: 之前 → 回显变成内部提示词。交给
        # display_request_text 先抽任务本体再截断。
        trace.start(request)
        # 2026-10-26: 切回旧会话追问"上次做了什么" → 直答历史，不进 ReAct
        # （否则会重新 ls/read/write，把交付物又改一遍，最后不回答问题）。
        if await _try_answer_prior_work_question(self.cli, request):
            return

        # 会话 id: 用**当前 CLI 会话**(/switch 之后就是被切进去那条)作 agent_id ——
        # WorkAgent 把它当 session_id 传给 ReAct, 消息才会落进同一条会话行。
        # 2026-10-20 真机实测: 这里原来 `WorkAgent()` 不带 id → 每句话都开新会话,
        # 切进旧会话说"继续"等于开了个空会话, 交付物/历史全断。
        _cli_sess = str(getattr(self.cli, 'session_id', '') or '').strip()
        agent = WorkAgent(agent_id=_cli_sess) if _cli_sess else WorkAgent()
        agent.user_id = str(getattr(self.cli, 'user_id', 'cli_user'))
        # 切进来的旧会话历史 → 随任务送进模型 (否则它不知道上次聊到哪)
        _prior = _prior_conversation_block(self.cli, request)
        task = Task(task_id=uuid.uuid4().hex[:8], type="general",
                    description=_task_description_with_prior(request, _prior))

        # ── 规划模式 (2026-11-20): 纯文本任务路径也要读 /plan 开关 ──
        # 与 handle_smart_request_with_history (1953-1963) 对称: /chat 命令路径已接线,
        # 本纯文本任务路径漏接 → /plan 只亮横幅不进门 (活测: 写 Desktop / execute_shell 照走,
        # ~/.xiaolei/plans/ 从未创建)。flag 走 task.context → WorkAgent → run_unified → 双门。
        _plan_active = False
        try:
            _p = self.cli.command_parser if hasattr(self.cli, "command_parser") else None
            # 2026-11-22: 读属性 (合并 /plan 标记位 + confirm_tier T0 档位); T0 即规划模式。
            _plan_active = bool(getattr(_p, "plan_mode_active", False))
        except Exception:
            _plan_active = False
        if _plan_active:
            task.context["plan_only_mode"] = True

        guard = _fleet_live_guard()  # 执行期智能体视图覆盖层 — 见模块级 _fleet_live_guard 文档
        async with guard:
            try:
                result = await agent.execute(task)
            except Exception as e:
                pe(f"❌ 执行异常: {e}")
                return
        # 2026-11-22: 任务轮结束同步标记位 (T0 规划模式下一轮仍自动点亮; 标记位供
        # /plan toggle 和底栏「规划模式」常显; 任务入口不读它, 读 confirm_tier.plan_only_active)。
        try:
            from core.services import confirm_tier as _ct
            _ct.sync_parser_state(self.cli.command_parser if hasattr(self.cli, "command_parser") else None)
        except Exception:
            pass

        # ── 规划模式完成弹窗 (2026-11-20): 与 handle_smart_request_with_history 对称 ──
        # /plan 开着的纯文本任务轮: 规划轮跑完弹三分支 (执行 / 不执行 / 补充重规划)。
        # 2026-11-22 死锁修复: 判据从 result.success 改为「计划已落盘」。
        # 选执行 → 带「已批准计划」文本重跑执行轮 (解门), 结果落下方正常显示路径。
        try:
            from cli.plan_gate import plan_ready as _plan_ready2
        except Exception:
            _plan_ready2 = None
        _has_plan2 = bool(_plan_ready2(_cli_sess)) if _plan_ready2 else False
        if _plan_active and (result.success or _has_plan2) and str(getattr(result, "exit_reason", "") or "") != "user_interruption":
            try:
                from cli.plan_gate import run_plan_gate

                def _ar_to_dict(_ar) -> dict:
                    return {"success": bool(_ar.success),
                            "exit_reason": str(getattr(_ar, "exit_reason", "") or ""),
                            "output": _ar.output}

                async def _sr_plan_reexec(text: str) -> dict:
                    _ar = await agent.execute(
                        Task(task_id=uuid.uuid4().hex[:8], type="general", description=text))
                    return _ar_to_dict(_ar)

                async def _sr_plan_replan(text: str) -> dict:
                    _t2 = Task(task_id=uuid.uuid4().hex[:8], type="general", description=text)
                    _t2.context["plan_only_mode"] = True
                    _ar = await agent.execute(_t2)
                    return _ar_to_dict(_ar)

                _gate = await run_plan_gate(request, {"success": True},
                                             _sr_plan_reexec, _sr_plan_replan,
                                             session_id=_cli_sess)
                if _gate is not None:
                    _gate_action, _gate_extra = _gate
                    if _gate_action == "execute":
                        guard2 = _fleet_live_guard()
                        async with guard2:
                            result = await agent.execute(
                                Task(task_id=uuid.uuid4().hex[:8], type="general",
                                     description=_gate_extra))
                        _print_step_lines()
            except Exception:
                pass

        # ── 澄清结构化选项弹窗 (2026-10-07 P1+P2): 弹一次 → "补充信息：<label>" 重跑;
        #    单轮守卫: 重跑期间 _clarification_round=True 拦下二次弹窗, 返回后 finally 复位;
        #    无选项 / 取消 → 落回下方原有纯文本显示 (行为逐字节不变) ──
        meta = getattr(result, "metadata", None) or {}
        opts = meta.get("clarification_options")
        question = meta.get("clarification_question")
        if not opts and result.success and str(result.output or "").lstrip().startswith("需要您的确认"):
            question, opts = parse_clarified_options(str(result.output))
        # ── 2026-11-11: 验证/契约门 3 次催改用尽后的「继续修/收手」弹窗 (同上专用分支;
        #    选「继续」→ 修复指令续跑, 收手/取消 → 原样失败显示; 同轮不重弹)
        _vb_seen = False
        if meta.get("verification_blocked") and meta.get("clarification_options"):
            _vb_opts = meta.get("clarification_options")
            _vb_q = meta.get("clarification_question") or "验证未通过（3 次催改后仍红），是否继续？"
            # P0-B (2026-11-21 断章修复): 同 handle_smart_request_with_history 口径 —
            # 门归因 (opts) + 验证器族记录 (本会话账本); 无 _cli_sess 时保守落「补齐证据」。
            _vb_uid = str(getattr(self.cli, "user_id", "cli_user") or "cli_user")
            # P1-B (2026-11-12): 非交互 (无 TUI/终端) → select_option 无可弹, 老行为
            # 静默收手; 现自动走「继续」(带 1 次续接), 日志标注 (WARNING 单一来源
            # 在 _non_interactive_auto_continue); 交互场景行为零变化 (走 select_option)。
            _vb_auto_continue, _vb_sel = _non_interactive_auto_continue(meta, _vb_opts)
            from core.multi_agent_v2.agents.clarification_options import (
                PICK_ACTION_ACCEPT_PASS_SPEC,
            )
            if not _vb_auto_continue and _is_interactive_tty():
                try:
                    _vb_sel = await maybe_offload(lambda: select_option(
                        _vb_q, _vb_opts, reject_mode=True, multi=True,
                        progress_lines=_progress_lines_from_meta(meta)))
                except Exception:
                    _vb_sel = None
            if _vb_auto_continue:
                if getattr(_vb_sel, "action", "accepted") == PICK_ACTION_ACCEPT_PASS_SPEC:
                    # P3: 用户/系统裁决放行 spec 缺失 —— 不续跑修复，保留失败结果供显示
                    logger.warning(
                        "验证门弹窗: 用户裁决放行 spec 缺失（标记 spec 未验证，不作完成凭证）")
                    _vb_seen = True
                else:
                    _vb_followup = _verification_followup(
                        _vb_sel, opts=_vb_opts,
                        has_verifier_family=_session_has_verifier_family(
                            _vb_uid, _cli_sess))
                    from core.multi_agent_v2.agents.verify_claim import verification_followup
                    _vb_retry = int(meta.get("verification_blocked_retries") or 0) + 1
                    with verification_followup(_vb_retry):
                        await self.handle_smart_request(_vb_followup)
                    return
            if _vb_sel is not None:
                _vb_action = getattr(_vb_sel, "action", "accepted")
                if _vb_action == PICK_ACTION_ACCEPT_PASS_SPEC:
                    # P3: 用户裁决放行 spec 缺失 —— 不续跑修复，保留失败结果供显示
                    logger.warning(
                        "验证门弹窗: 用户裁决放行 spec 缺失（标记 spec 未验证，不作完成凭证）")
                    _vb_seen = True
                elif _vb_action == "rollback":
                    # P1 (2026-12-15): 回滚续做 —— 把文件恢复到检查点状态后继续执行
                    _rc_meta = meta.get("rollback_confirm")
                    if _rc_meta:
                        from types import SimpleNamespace
                        from core.memory.rollback_confirm import (
                            RollbackConfirmPayload,
                            rollback_action_selected,
                        )
                        _rc = RollbackConfirmPayload(**_rc_meta)
                        _rb_ctx = SimpleNamespace(rollback_confirm=_rc)
                        _rb = rollback_action_selected(
                            _rb_ctx, checkpoint_id=_rc.checkpoint_id)
                        if _rb.get("ok"):
                            _rolled = ", ".join(_rb.get("rolled_back", []))
                            logger.info(
                                "验证门弹窗: 用户选「回滚续做」→ 已回滚到 %s, 文件：%s",
                                _rb["checkpoint_id"][:12], _rolled)
                            _vb_followup = (
                                f"已回滚到检查点 {_rb['checkpoint_id'][:12]}"
                                + (f"（文件：{_rolled}）" if _rolled else "")
                                + "，文件已恢复到检查点状态，请基于回滚后的状态继续执行任务，重新验证并落地交付物。"
                            )
                            from core.multi_agent_v2.agents.verify_claim import verification_followup
                            _vb_retry = int(meta.get("verification_blocked_retries") or 0) + 1
                            with verification_followup(_vb_retry):
                                await self.handle_smart_request(_vb_followup)
                            return
                        else:
                            logger.warning("回滚失败：%s", _rb.get("error"))
                            _vb_seen = True
                    else:
                        logger.warning("回滚续做：未找到 rollback_confirm 载体")
                        _vb_seen = True
                elif _vb_action in ("accepted", "edited"):
                    _vb_followup = _verification_followup(
                        _vb_sel, opts=_vb_opts,
                        has_verifier_family=_session_has_verifier_family(
                            _vb_uid, _cli_sess))
                    logger.info("验证门弹窗: 用户选「继续」→ 带修复指令续跑")
                    from core.multi_agent_v2.agents.verify_claim import verification_followup
                    _vb_retry = int(meta.get("verification_blocked_retries") or 0) + 1
                    with verification_followup(_vb_retry):
                        await self.handle_smart_request(_vb_followup)
                    return
                # rejected / 取消 → 继续到 _vb_seen = True
            _vb_seen = True   # 收手/取消/放行 → 下方通用分支不再重弹同一组选项
        # ── 2026-11-20 Part A: 任务收尾「未完成任务 → 是否继续执行 <task>?」确认弹窗 ──
        # 与 handle_smart_request_with_history 同一判据 (Site 2 单命令路径), 续跑走
        # handle_smart_request (本 handler 非 REPL 历史版)。交互选「继续」→ 显式续跑;
        # 「收手」/非交互 → 休眠 (旧 goal 留盘, 后续 继续 / -c 仍可接), 不自动续跑。
        if (not _vb_seen and meta.get("goal_continue") and meta.get("clarification_options")
                and not getattr(self, "_clarification_round", False)):
            _gc_task = str(meta.get("goal_continue_task") or "").strip()
            _gc_opts = meta.get("clarification_options")
            _gc_q = str(meta.get("clarification_question") or "") or f"任务「{_gc_task}」未完成，是否继续执行？"
            if _is_interactive_tty():
                _gc_sel = None
                try:
                    _gc_sel = await maybe_offload(lambda: select_option(_gc_q, _gc_opts, reject_mode=True,
                                                   multi=False, allow_custom=True))
                except Exception:
                    _gc_sel = None
                # 2026-12-18 P0-B: 自定义输入通道 — 用户作答原文透传进续跑指令
                # (meta 键 goal_continue_user_reply; select_option 自定义返回裸 str,
                # 空输入 → None = 取消, 落收手分支)
                _gc_ok, _gc_reply = _gc_reply_from_select(_gc_sel)
                if _gc_ok:
                    if _gc_reply:
                        meta["goal_continue_user_reply"] = _gc_reply
                    from core.multi_agent_v2.agents.goal_store import goal_continue_followup
                    _gc_n = int(meta.get("goal_continue_retries") or 0) + 1
                    with goal_continue_followup(_gc_n):
                        await self.handle_smart_request(
                            _gc_continuation_instruction(_gc_task, meta))
                    return
                _vb_seen = True   # 收手/取消 → 休眠, 下方通用分支不再重弹同一组选项
            else:
                log_info(
                    f"任务「{_gc_task}」未完成已保存，可用 `xiaolei -c` 或说「继续」接着做"
                    "（本次不自动续跑）。")
                _vb_seen = True   # 非交互: 不自动续跑, 走下方普通失败渲染
        if not _vb_seen and opts and not getattr(self, "_clarification_round", False):
            self._clarification_round = True
            try:
                sel = await maybe_offload(lambda: select_option(question or str(result.output or "")[:120], opts,
                                          allow_custom=True,
                                          reject_mode=True, multi=True))
                if sel:
                    # C6: 关外层 trace, 防递归 handle_smart_request(followup) 再打 Request:
                    # P0-3: as_followup() 带 action 语义 (驳回/用户修改 各有措辞)
                    trace.done(True, detail=f"补充：{_sel_followup(sel)}")
                    followup = f"{request}。补充信息：{_sel_followup(sel)}"
                    await self.handle_smart_request(followup)
                    return
            finally:
                self._clarification_round = False

        # 2026-11-13 (用户现场「点继续后没反应」): **单命令模式走的就是这条路径**
        # (cli.py `_exec_argv` → `handle_smart_request`)。续接用尽后失败收尾时,
        # 旧实现只把正文打出来就退出进程 —— 用户点了「继续」、问题没修好、屏幕没有
        # 明确终态, 感知就是"没反应"。这里补一句可执行的续接指路 + 明确进程将退出;
        # 正常成功收尾/交互 REPL 一律不打 (helper 内部判 noninteractive)。
        # 改写必须在渲染**之前**做, 否则屏幕上仍先打出用户敲不了的 `xiaolei -c`。
        _tail = ""
        if not getattr(result, "success", False):
            _tail = _noninteractive_exit_hint(self.cli)
            if _tail:
                _rewrite_output_in_place(result)
        _render_agent_result(result)
        if _tail:
            print(_tail)
        # 让同一 REPL 里的**下一句**也带着这一轮 (否则 /switch 进来的历史只生效一次)
        try:
            _hist = getattr(self.cli, "chat_history", None)
            if isinstance(_hist, list):
                _hist.append({"role": "user", "content": request})
                _out_hist = str(result.output or "").strip()
                if _out_hist:
                    # 收尾状态不理想也要记 (同一 REPL 的下一句还得接着这段聊)
                    _hist.append({"role": "assistant", "content": _out_hist})
        except Exception:
            pass
        # 步骤列表末尾自带状态栏 (无工具事件也会打), 不再单独打一次 → 避免重复两行
        _print_step_lines()

    # ──────────────────────────────────────────────
    # MCP recommendation / Clarification helpers
    # ──────────────────────────────────────────────

    async def _handle_mcp_recommendation(
        self, mcp_result: Dict[str, Any], original_request: str
    ):
        """处理MCP服务器推荐结果"""
        if not mcp_result.get("success"):
            log_warning(f"MCP推荐失败: {mcp_result.get('error')}")
            return

        from cli.colors import _console

        recommendation_text = mcp_result.get("recommendation_text", "")
        if recommendation_text:
            print_color(recommendation_text, CliColors.CYAN)

        try:
            from cli.tui_bridge import maybe_offload
            user_choice = (await maybe_offload(
                lambda: _console.input("\n[yellow bold]请选择: [/]"))).strip().lower()
        except (EOFError, KeyboardInterrupt):
            user_choice = "no"

        recommended_servers = mcp_result.get("recommended_servers", [])

        selected_server = None
        if user_choice in ["是", "yes", "y", "1"]:
            if recommended_servers:
                selected_server = recommended_servers[0]["server_name"]
        elif user_choice.isdigit():
            index = int(user_choice) - 1
            if 0 <= index < len(recommended_servers):
                selected_server = recommended_servers[index]["server_name"]
        elif user_choice in ["否", "no", "n"]:
            print_color("\n好的，我将使用普通聊天模式回复您。", CliColors.GREEN)
            llm_response = await self._chat_with_llm(original_request)
            _emit_llm_reply(self.cli, llm_response)
            return
        else:
            print_warning("无效选择，将使用普通聊天模式")
            llm_response = await self._chat_with_llm(original_request)
            _emit_llm_reply(self.cli, llm_response)
            return

        if not selected_server:
            print_warning("未找到匹配的服务器，将使用普通聊天模式")
            llm_response = await self._chat_with_llm(original_request)
            _emit_llm_reply(self.cli, llm_response)
            return

        print_color(f"\n🔗 正在连接MCP服务器: {selected_server}...", CliColors.CYAN)
        from core.mcp.awesome_mcp_manager import awesome_mcp_manager

        connect_result = await awesome_mcp_manager.quick_connect(selected_server)

        if not connect_result or not connect_result.get("success"):
            print_error(f"连接MCP服务器失败: {connect_result.get('error', '未知错误')}")
            print_color("将使用普通聊天模式", CliColors.YELLOW)
            llm_response = await self._chat_with_llm(original_request)
            _emit_llm_reply(self.cli, llm_response)
            return

        print_success(f"✅ 成功连接到 {selected_server}")
        await self._smart_call_mcp_tool(selected_server, original_request)

    async def _handle_clarification(
        self, clarification_result: Dict[str, Any], original_request: str
    ):
        """处理反问结果"""
        if not clarification_result.get("success"):
            log_warning(f"反问步骤失败: {clarification_result.get('error')}")
            return

        from cli.colors import _console

        clarification_text = clarification_result.get("clarification_text", "")
        if clarification_text:
            print_color(clarification_text, CliColors.CYAN)

        try:
            from cli.tui_bridge import maybe_offload
            user_answer = (await maybe_offload(
                lambda: _console.input("\n[yellow bold]请输入您的回答: [/]"))).strip()
        except (EOFError, KeyboardInterrupt):
            user_answer = ""

        if user_answer:
            enhanced_request = f"{original_request}。补充信息：{user_answer}"
            print_color(f"\n好的，我将根据您的补充信息重新处理：{enhanced_request}", CliColors.GREEN)

            from cli.base import WorkflowEngineWrapper

            wrapper = WorkflowEngineWrapper()
            result = await wrapper.create_and_execute(
                enhanced_request, chat_history=self.cli.chat_history,
                session_id=self.cli.session_id,
            )

            if result.get("success") and result.get("results"):
                first_result = result["results"][0] if result["results"] else {}
                if first_result.get("type") == "mcp_interaction":
                    await self._handle_mcp_recommendation(first_result, enhanced_request)
                else:
                    response = result.get("summary", result.get("result", "任务完成"))
                    print_chat_bubble(response, is_user=False)
                    self.cli.chat_history.append({"role": "assistant", "content": response})
            else:
                llm_response = await self._chat_with_llm(enhanced_request)
                _emit_llm_reply(self.cli, llm_response)
        else:
            print_color("\n未收到您的回答，将使用普通聊天模式", CliColors.YELLOW)
            llm_response = await self._chat_with_llm(original_request)
            _emit_llm_reply(self.cli, llm_response)

    async def _chat_with_llm(self, message: str) -> str:
        """直接使用LLM响应聊天消息"""
        try:
            from core.engine.llm_backend import get_llm_router

            llm_router = get_llm_router()
            if not llm_router.is_available():
                return ""

            messages = []
            system_prompt = """
你是小雷版小龙虾AI助手，一个友好、聪明的聊天伙伴。
请用自然、友好的语言回应用户的请求。
如果是故事请求，请讲一个有趣的小故事。
如果是问题，请给出清晰的回答。
            """.strip()
            messages.append({"role": "system", "content": system_prompt})
            if self.cli.chat_history:
                for msg in self.cli.chat_history[-5:]:
                    messages.append(msg)
            messages.append({"role": "user", "content": message})

            response = await llm_router.chat(messages, temperature=0.7, max_tokens=1000)
            return response.strip() if response else ""
        except Exception as e:
            log_error(f"LLM聊天失败: {e}")
            return ""

    async def _smart_call_mcp_tool(self, server_name: str, user_request: str):
        """智能调用MCP工具"""
        from core.mcp.awesome_mcp_manager import awesome_mcp_manager

        print_color("\n🔍 正在分析您的需求并选择合适工具...", CliColors.CYAN)

        tools = await awesome_mcp_manager.get_server_tools(server_name)
        if not tools:
            print_warning("未找到可用工具，将使用普通聊天模式")
            llm_response = await self._chat_with_llm(user_request)
            _emit_llm_reply(self.cli, llm_response)
            return

        best_tool = self._match_best_tool(tools, user_request)
        if not best_tool:
            print_warning("未找到合适的工具，将使用普通聊天模式")
            llm_response = await self._chat_with_llm(user_request)
            _emit_llm_reply(self.cli, llm_response)
            return

        tool_name = best_tool["name"]
        print_success(f"✅ 选择工具: {tool_name}")
        print_color(f"   描述: {best_tool.get('description', 'N/A')}", CliColors.GRAY)

        required_params = best_tool.get("inputSchema", {}).get("required", [])
        extracted_params = self._extract_tool_params(user_request, best_tool)
        missing_params = [p for p in required_params if p not in extracted_params]

        if missing_params:
            print_color("\n❓ 需要提供以下信息:", CliColors.YELLOW)
            for param in missing_params:
                try:
                    from cli.tui_bridge import maybe_offload
                    value = (await maybe_offload(
                        lambda: input(f"   {param}: "))).strip()
                    if value:
                        extracted_params[param] = value
                except (EOFError, KeyboardInterrupt):
                    print_warning("用户取消输入")
                    return

        print_color(f"\n🚀 正在调用 {server_name}.{tool_name}...", CliColors.CYAN)
        result = await awesome_mcp_manager.call_server_tool(
            server_name, tool_name, extracted_params
        )

        if result and isinstance(result, dict) and result.get("success"):
            print_success("✅ 工具调用成功")
            response_text = result.get("result", "操作完成")
            print_chat_bubble(str(response_text), is_user=False)
            self.cli.chat_history.append({"role": "assistant", "content": str(response_text)})
        else:
            error_msg = (
                result.get("error", "未知错误") if isinstance(result, dict) else "未知错误"
            )
            print_error(f"❌ 工具调用失败: {error_msg}")
            llm_response = await self._chat_with_llm(user_request)
            _emit_llm_reply(self.cli, llm_response)

    def _match_best_tool(self, tools: List[Dict[str, Any]], user_request: str) -> Optional[Dict[str, Any]]:
        """根据用户请求匹配最合适的工具"""
        message_lower = user_request.lower()
        best_score = 0
        best_tool = None

        for tool in tools:
            tool_name = tool.get("name", "").lower()
            tool_desc = tool.get("description", "").lower()
            score = 0
            if tool_name in message_lower:
                score += 3
            keywords = tool_desc.split()
            matched_keywords = [kw for kw in keywords if len(kw) > 2 and kw in message_lower]
            score += len(matched_keywords) * 0.5
            if score > best_score:
                best_score = score
                best_tool = tool

        return best_tool if best_score >= 1.0 else None

    def _extract_tool_params(self, user_request: str, tool: Dict[str, Any]) -> Dict[str, Any]:
        """从用户请求中提取工具参数"""
        params = {}
        properties = tool.get("inputSchema", {}).get("properties", {})

        for param_name, param_schema in properties.items():
            param_type = param_schema.get("type", "string")

            if param_name.lower() in ["city", "location", "place"]:
                city_match = re.search(r"([一-龥]+市|[一-龥]+省)", user_request)
                if city_match:
                    params[param_name] = city_match.group(1)
            elif param_type == "string" and (
                "url" in param_name.lower() or "link" in param_name.lower()
            ):
                url_match = re.search(r"https?://\S+", user_request)
                if url_match:
                    params[param_name] = url_match.group(0)
            elif param_type in ["number", "integer"]:
                number_match = re.search(r"(\d+\.?\d*)", user_request)
                if number_match:
                    num_value = float(number_match.group(1))
                    if param_type == "integer":
                        num_value = int(num_value)
                    params[param_name] = num_value

        return params

    # ──────────────────────────────────────────────
    # /smart
    # ──────────────────────────────────────────────

    async def handle_smart(self, parsed_cmd: ParsedCommand):
        """/smart 命令"""
        action = parsed_cmd.action.lower() if parsed_cmd.action else ""
        remaining = parsed_cmd.remaining.strip()

        if action in ("demo", "status"):
            print_color(
                'ℹ️  /smart demo/status 已不再支持，直接使用 /smart "任务" 执行',
                CliColors.YELLOW,
            )
            return

        user_query = (action + " " + remaining).strip() if action else remaining
        if user_query:
            await self.handle_smart_request(user_query)
        else:
            print_error('请提供任务描述，如: /smart "爬取微博热搜并分析"')
            print_color("\n💡 智能多Agent命令用法:", CliColors.CYAN)
            print_color("────────────────────────", CliColors.GRAY)
            print_color('/smart "任务描述" - 使用智能Agent执行任务', CliColors.WHITE)
            print_color("直接输入自然语言 - 自动识别处理（无需前缀）", CliColors.WHITE)

    # ──────────────────────────────────────────────
    # /workflows
    # ──────────────────────────────────────────────

    async def handle_workflows(self, parsed_cmd: ParsedCommand):
        """处理工作流进度查看命令"""
        print_color("\n📋 多Agent编排", CliColors.BOLD)
        print_color("─" * 50, CliColors.GRAY)
        print_color('使用 /orchestrate "任务" 启动多Agent自动编排', CliColors.GRAY)
        print_color('使用 /smart "任务" 启动智能Agent执行', CliColors.GRAY)

    async def handle_feedback(self, user_input: str) -> None:
        """方案C: 处理 /feedback <rating> [comment] 命令
        用法:
            /feedback 5 完美
            /feedback 1 不喜欢
            /feedback 3 (无评论)
        """
        from core.learning.feedback import get_hub, create_user_rating_event
        import re

        # 解析: /feedback <rating> [comment...]
        m = re.match(r"^/feedback\s+(\d)\s*(.*)$", user_input.strip(), re.IGNORECASE)
        if not m:
            print_color("用法: /feedback <1-5> [评论]", CliColors.YELLOW)
            print_color("示例: /feedback 5 完美", CliColors.WHITE)
            return
        rating = int(m.group(1))
        comment = m.group(2).strip() or None
        if rating < 1 or rating > 5:
            print_color(f"评分必须 1-5，当前: {rating}", CliColors.RED)
            return

        # 修复(B3): fallback 对齐 "default_user"（enhanced_cli 读路径同值）
        user_id = getattr(self.cli, "user_id", "default_user") or "default_user"
        hub = get_hub()
        event = create_user_rating_event(
            user_id=user_id,
            rating=rating,
            comment=comment,
            task_id=getattr(self.cli, "current_task_id", None),
            source="cli_user",
        )
        await hub.emit(event)
        verdict = "✅ 满意" if event.success else "⚠️ 差评（已触发自我进化）"
        print_color(f"反馈已记录: {rating}/5, comment='{comment or ''}'", CliColors.GREEN)
        print_color(f"  → {verdict}", CliColors.CYAN)
        print_color(f"  → 已写入 data/feedback_events.jsonl", CliColors.WHITE)


# ═══════════════════════════════════════════════════════════════
# 协作图渲染
# ═══════════════════════════════════════════════════════════════

def _badge_style(status: str, truncated: bool):
    if status == "failed":
        return "❌", "fill:#fee2e2,stroke:#ef4444", "#ef4444"
    if truncated:
        return "⚠️", "fill:#fef3c7,stroke:#f59e0b", "#f59e0b"
    if status == "done":
        return "✅", "fill:#dcfce7,stroke:#22c55e", "#22c55e"
    return "⏳", "fill:#e0f2fe,stroke:#3b82f6", "#3b82f6"


def _gc_continuation_instruction(task: str, meta: dict) -> str:
    """goal_continue 续跑指令：把判词带进 request（2026-12-18 P0-A 判词 + P0-B 末句/用户作答）。
    - 有判词/末句 → 明确告诉模型"哪条没通过 + 剩余未做项 + 上轮停在哪"；
    - meta["goal_continue_user_reply"] 非空（弹窗自定义输入通道）→
      「用户已回答：…」直接按此结论行动，不重问；
    - 无作答仅确认继续 → 附「别重问」硬约束（治 48c6f585 重驱后原样重列 1/2/3
      菜单的死循环：内层 agent 在交接点反复问同一句话）；
    - 全空 → 逐字等于旧文案（老断言不破）。"""
    _reason = str(meta.get("goal_continue_reason") or "").strip()
    _pending = [str(x) for x in (meta.get("goal_continue_pending") or []) if str(x).strip()]
    _last = str(meta.get("goal_continue_last_line") or "").strip()
    _reply = str(meta.get("goal_continue_user_reply") or "").strip()
    if not (_reason or _pending or _last or _reply):
        return f"{task}（用户确认继续，把上次没做完的补齐）"
    _parts = [f"{task}（用户确认继续，把上次没做完的补齐）"]
    if _reason:
        _parts.append(f"上次未完成原因：{_reason}")
    if _pending:
        _parts.append("剩余未做：" + "；".join(_pending[:6]))
    if _last:
        _parts.append(f"上轮收尾时 agent 最后一句：「{_last}」")
    if _reply:
        _parts.append(f"用户已回答：「{_reply}」→ 直接按此结论行动，不要重问、不要再列选项")
    else:
        _parts.append(
            "用户未追加回答即选择继续 → 不要把上轮已完成的步骤重做一遍；"
            "若上轮在等用户决策，不要重问，自行选定路径直接执行")
    return "。".join(_parts)


def _gc_reply_from_select(_gc_sel) -> tuple:
    """goal_continue 弹窗选择归一（2026-12-18 P0-B 自定义输入通道）：
    自定义输入（select_option 返回裸 str）→ (True, 用户原文)；
    常规选项 accepted/edited（PickedOption）→ (True, "")；
    收手（rejected）/取消（None）/异常 → (False, "")。"""
    if isinstance(_gc_sel, str):
        _r = _gc_sel.strip()
        return (bool(_r), _r)
    if _gc_sel is not None and getattr(_gc_sel, "action", "rejected") in ("accepted", "edited"):
        return (True, "")
    return (False, "")



def _render_agent_graph(graph: dict):
    """将 agent_graph 渲染为执行报告 HTML（含阶段/依赖/重试标记）"""
    nodes = graph.get("nodes", [])
    edges = graph.get("edges", [])
    retry_events = graph.get("retryEvents", [])
    comp_warnings = graph.get("compressionWarnings", [])
    phases_meta = graph.get("_phases", [])
    if not nodes and not edges:
        return

    from cli.colors import print_success, log_status, CLAUDE
    log_status("正在生成执行报告...", color=CLAUDE)

    retry_map = {}
    for e in retry_events:
        retry_map.setdefault(e.get("label"), []).append(e)

    # ── 按 phase 分组 ──
    phase_names = [p["title"] for p in phases_meta] if phases_meta else []
    phase_groups: dict[str, list] = {}
    for n in nodes:
        p = n.get("phase") or ""
        phase_groups.setdefault(p, []).append(n)
    # 无 phase 的归入"未分组"
    if "" in phase_groups and len(phase_groups[""]) == len(nodes):
        phase_groups.clear()

    # ── 构建 Mermaid ──
    mermaid_lines = ["graph TD"]
    global_nid = 0
    node_ids = {}
    all_details = []

    def _emit_node(n):
        nonlocal global_nid
        nid = f"N{global_nid}"
        global_nid += 1
        label = n.get("label", nid)
        status = n.get("status", "unknown")
        duration = n.get("duration", 0)
        dur_str = f"{duration/1000:.1f}s" if duration else ""
        truncated = bool((n.get("metadata") or {}).get("truncated"))
        has_retry = label in retry_map
        badge, style, _ = _badge_style(status, truncated)

        display = f"{badge} {label}"
        if dur_str:
            display += f" ({dur_str})"
        mermaid_lines.append(f'    {nid}["{display}"]')
        mermaid_lines.append(f'    style {nid} {style}')
        node_ids[label] = nid

        rows = [f"<tr><td>状态</td><td>{badge} {status}</td></tr>"]
        if dur_str:
            rows.append(f"<tr><td>耗时</td><td>{dur_str}</td></tr>")
        model = n.get("model", "")
        if model:
            rows.append(f"<tr><td>模型</td><td>{model}</td></tr>")
        if truncated:
            rows.append(f'<tr><td style="color:#f59e0b">截断</td><td style="color:#f59e0b">⚠️ 输出不完整</td></tr>')
        prompt = n.get("prompt", "")
        if prompt:
            rows.append(f"<tr><td>任务</td><td style='font-size:12px;color:#666'>{prompt[:120]}</td></tr>")
        all_details.append({"label": label, "rows": "".join(rows), "has_retry": has_retry, "phase": n.get("phase", "")})

        return nid

    # 按 phase 分组 + 时间排序
    phase_order = []
    _auto_edge_count = 0
    PHASE_FILLS = ["#f0f7ff", "#fefce8", "#f0fdf4", "#fef2f2", "#f5f3ff"]
    if phase_groups:
        for phase_title, phase_nodes in phase_groups.items():
            phase_nodes.sort(key=lambda x: x.get("startTime", 0) or 0)
            phase_order.append((phase_title, phase_nodes))
        # 按最早 startTime 排序
        phase_order.sort(key=lambda x: min((n.get("startTime", 0) or 0) for n in x[1]))
        for idx, (phase_title, phase_nodes) in enumerate(phase_order):
            display_phase = phase_title if phase_title else "未分组"
            phase_color = PHASE_FILLS[idx % len(PHASE_FILLS)]
            mermaid_lines.append(f"    subgraph SG{idx}[{display_phase}]")
            mermaid_lines.append(f"    style SG{idx} fill:{phase_color},stroke:#cbd5e1,stroke-width:1")
            for n in phase_nodes:
                _emit_node(n)
            mermaid_lines.append("    end")
        # ── 自动在 phase 之间加边（fan-out / fan-in / 顺序连） ──
        for idx in range(len(phase_order) - 1):
            _, cur_nodes = phase_order[idx]
            _, next_nodes = phase_order[idx + 1]
            if not cur_nodes or not next_nodes:
                continue
            cn_ids = [node_ids.get(n.get("label", "")) for n in cur_nodes if node_ids.get(n.get("label", ""))]
            nn_ids = [node_ids.get(n.get("label", "")) for n in next_nodes if node_ids.get(n.get("label", ""))]
            if not cn_ids or not nn_ids:
                continue
            if len(cn_ids) == 1 and len(nn_ids) >= 1:
                for nid in nn_ids:
                    mermaid_lines.append(f"    {cn_ids[0]} --> {nid}")
                    _auto_edge_count += 1
            elif len(nn_ids) == 1:
                for cid in cn_ids:
                    mermaid_lines.append(f"    {cid} --> {nn_ids[0]}")
                    _auto_edge_count += 1
            else:
                mermaid_lines.append(f"    {cn_ids[-1]} -->|阶段| {nn_ids[0]}")
                _auto_edge_count += 1
    else:
        # 无 phase 信息：纯时间线
        sorted_nodes = sorted(nodes, key=lambda x: x.get("startTime", 0) or 0)
        for i, n in enumerate(sorted_nodes):
            _emit_node(n)
            # 自动加顺序边
            if i > 0:
                prev_id = node_ids.get(sorted_nodes[i-1].get("label", ""))
                cur_id = node_ids.get(n.get("label", ""))
                if prev_id and cur_id:
                    mermaid_lines.append(f"    {prev_id} --> {cur_id}")

    # 显式依赖边
    for e in edges:
        frm = e.get("from", "")
        to = e.get("to", "")
        if frm in node_ids and to in node_ids:
            mermaid_lines.append(f"    {node_ids[frm]} -->|依赖| {node_ids[to]}")

    # 重试虚线
    seen_retry = set()
    for e in retry_events:
        label = e.get("label", "")
        if label in seen_retry:
            continue
        seen_retry.add(label)
        if label in node_ids:
            mermaid_lines.append(f"    {node_ids[label]} -.->|重试| {node_ids[label]}")

    mermaid_code = "\n".join(mermaid_lines)

    # ── 按 phase 分组的详情卡片 ──
    phase_detail_blocks = []
    if phase_groups:
        for phase_title, phase_nodes in phase_groups.items():
            display_phase = phase_title if phase_title else "未分组"
            total = len(phase_nodes)
            ok = sum(1 for n in phase_nodes if n.get("status") == "done")
            cards = ""
            for n in phase_nodes:
                label = n.get("label", "?")
                has_retry = label in retry_map
                badge, _, color = _badge_style(n.get("status", "unknown"), (n.get("metadata") or {}).get("truncated", False))
                dur_str = f"{(n.get('duration', 0) / 1000):.1f}s" if n.get("duration") else ""
                cards += f'''
      <div class="node-card" style="border-left:4px solid {color}">
        <h3>{badge} {label} <span class="node-time">{dur_str}</span></h3>
        {_RETRY_BADGE_HTML if has_retry else ""}
      </div>'''
            phase_detail_blocks.append(f'''
    <div class="phase-detail">
      <div class="phase-detail-header">
        <h2>📁 {display_phase}</h2>
        <span class="phase-stats">{ok}/{total} 成功</span>
      </div>
      {cards}
    </div>''')
    else:
        # 无 phase：平铺卡片
        for d in all_details:
            phase_detail_blocks.append(f'''
    <div class="node-card">
      <h3>{d["label"]}</h3>
      {_RETRY_BADGE_HTML if d["has_retry"] else ""}
    </div>''')

    detail_html = "".join(phase_detail_blocks)

    warning_html = ""
    if comp_warnings:
        warning_html = '<div class="warnings"><h3>⚠️ 压缩警告</h3><ul>' + "".join(
            f'<li><strong>{w.get("label","?")}</strong>: {w.get("detail","")}</li>' for w in comp_warnings
        ) + "</ul></div>"

    html = f'''<!DOCTYPE html>
<html lang="zh-CN">
<head><meta charset="UTF-8">
<title>Workflow 执行报告</title>
<style>
  * {{ margin:0; padding:0; box-sizing:border-box; }}
  body {{ background:#f0f2f5; font-family:-apple-system,"Microsoft YaHei",sans-serif; padding:40px; }}
  .container {{ max-width:1200px; margin:0 auto; }}
  h1 {{ font-size:22px; margin-bottom:4px; color:#1a1a2e; }}
  .subtitle {{ font-size:13px; color:#666; margin-bottom:24px; }}
  .layout {{ display:flex; gap:24px; align-items:flex-start; }}
  @media (max-width:900px) {{ .layout {{ flex-direction:column; }} }}
  .diagram {{ flex:1; min-width:0; background:#fff; border-radius:12px; padding:24px; box-shadow:0 2px 12px rgba(0,0,0,0.08); overflow-x:auto; }}
  .diagram svg {{ max-width:100%; height:auto; }}
  .details {{ width:340px; display:flex; flex-direction:column; gap:16px; }}
  @media (max-width:900px) {{ .details {{ width:auto; }} }}
  .phase-detail {{ background:#fff; border-radius:10px; overflow:hidden; box-shadow:0 1px 6px rgba(0,0,0,0.06); }}
  .phase-detail-header {{ display:flex; justify-content:space-between; align-items:center; padding:10px 14px; background:#f8fafc; border-bottom:1px solid #e2e8f0; }}
  .phase-detail-header h2 {{ font-size:14px; margin:0; color:#1e293b; }}
  .phase-stats {{ font-size:11px; color:#64748b; background:#e2e8f0; padding:1px 8px; border-radius:8px; }}
  .node-card {{ padding:10px 14px; border-bottom:1px solid #f0f0f0; }}
  .node-card:last-child {{ border-bottom:none; }}
  .node-card h3 {{ font-size:13px; margin:0; color:#1a1a2e; display:flex; align-items:center; gap:4px; }}
  .node-time {{ font-size:11px; color:#94a3b8; font-weight:normal; margin-left:auto; }}
  .retry-badge {{ font-size:10px; background:#fef3c7; color:#d97706; padding:1px 6px; border-radius:3px; }}
  .warnings {{ background:#fef3c7; border:1px solid #f59e0b; border-radius:10px; padding:16px; margin-top:20px; }}
  .warnings h3 {{ font-size:15px; color:#d97706; margin-bottom:8px; }}
  .warnings li {{ font-size:13px; margin:4px 0; color:#92400e; }}
  .legend {{ display:flex; gap:20px; margin-top:16px; font-size:12px; color:#666; }}
</style>
</head>
<body><div class="container">
<h1>🔄 Workflow 执行报告</h1>
<p class="subtitle">{len(nodes)} 个 Agent · {len(edges) + _auto_edge_count} 条依赖 · {len(retry_events)} 次重试 · {len(comp_warnings)} 个压缩警告 · {len(phase_names)} 阶段</p>
<div class="layout">
<div class="diagram">
<div class="mermaid">
{mermaid_code}
</div>
<div class="legend">
<span>✅ 成功</span> <span>⚠️ 输出截断</span> <span>❌ 失败</span> <span>⏳ 运行中</span>
<span style="margin-left:16px;border-bottom:2px dashed #999">─ 重试</span>
</div>
</div>
<div class="details">
{detail_html}
{warning_html}
</div>
</div>
</div>
<script src="https://cdn.jsdelivr.net/npm/mermaid@11/dist/mermaid.min.js"></script>
<script>mermaid.initialize({{startOnLoad:true,theme:'neutral',flowchart:{{useMaxWidth:true,htmlLabels:true}}}})</script>
</body></html>'''

    import tempfile, subprocess
    path = os.path.join(tempfile.gettempdir(), "workflow-exec-report.html")
    with open(path, "w", encoding="utf-8") as f:
        f.write(html)
    subprocess.Popen(["open", path])
    # 2026-11-02: 路径很长，重定向到文件时 rich 按 80 列折行会把路径甩到
    # 下一行顶格（现场 "执行报告已打开:" 和 /var/folders/.../workflow-exec-report.html
    # 断成两行）。print_success_nowrap 用 soft_wrap=True 不折行不裁剪。
    from cli.colors import print_success_nowrap
    print_success_nowrap(f"☝️  执行报告已打开: {path}")
