"""btw handler — 会话中插话侧栏（对标 Claude Code / OpenCode /btw）

设计（见 Hermes执行记录/2026-11-17-btw会话中插话侧栏计划.md）：
- 入口: /btw（弹面板输入）或 /btw <问题>（带参直答）。
- TUI: 复用 tui_bridge 活跃会话的 pick_option_blocking（输入行当问题框）+
  有界等待骨架；答案单轮 LLM 直答，note() 落日志窗口。
- 非 TUI: input() 两行问答。
- 红线:
  * 面板不切 session、不入 _line_queue、不 set_dispatch_task —— 纯显示层叠加,
    主任务照常跑（P1 执行态同一通道）。
  * 答案不落 turn_summary / conversation_ledger 主账（插话旁路）。
  * 上下文取 conversation_ledger.recent() 最近 N 条 + 问题本身, 单轮 chat, max_tokens 有界。
  * 执行型 (2026-11-18 用户三拍: 先对齐 OpenCode 默认关 → 「全部都开通」改**默认开**
    → 「它永远不是子代理」改**独立 agent 会话**):
    _triage_btw 分流 LLM 判 direct/execute; execute 起一个**独立 agent 会话**
    (run_react 直调, 非子代理通道 — 不走 spawn.task, 没有 SUBAGENT_PRIORITY 降级,
    主会话流程/队列/渲染路径零占用), 任务书注入主会话最近上下文窗口 (随时可看主
    会话在干什么), 可 fetch_url 取数, 结论回流侧栏。
    开关 **默认开** (仅 XIAOLEI_BTW_EXEC=0 回滚关闭, 关闭后连分流 LLM 都不调);
    XIAOLEI_BTW_EXEC_TIMEOUT 内层软预算。
"""

import logging
import os
from typing import Optional

from cli.command_parser import ParsedCommand

logger = logging.getLogger(__name__)

_BTW_SYSTEM = (
    "你是小雷版编程助手的「插话快捷问答」模式。用户在主任务进行中或空闲时"
    "随口问了一句。基于下面给出的**本次会话完整执行流水** (含每次工具调用的"
    "工具名 / 参数 / 结果原文), 用 2-6 句中文直接回答, 如实概括任务目标、"
    "做过哪些调用与结果、当前进度和卡点; 不要执行任何操作, 不要提及你被压缩/被拦截过。"
    "你没有任何工具, 只能基于已有会话上下文/常识回答。"
    "若问题需要获取新数据或执行操作 (如『查找/抓取 XX』), 不要说『我可以(继续/稍后)执行』"
    "这类你兑现不了的承诺, 而是直接说明: 你取不到这个新数据 (你没有任何工具, "
    "不能发起网络抓取/命令执行/写文件); 需要抓取/执行时, 用户可以在主输入框"
    "发指令让主代理执行。"
)

_BTW_TRIAGE_SYSTEM = (
    "你是小雷版编程助手的「插话快捷问答」分流员。判断用户的问题能否用给定的"
    "最近会话上下文直接回答。只输出一行 JSON, 不要任何其他文字:\n"
    "可用已有上下文/常识直接回答 → {\"mode\": \"direct\"}\n"
    "需要新数据或操作 (搜索/抓取特定网站数据、跑命令、文件操作等) → "
    "{\"mode\": \"execute\", \"task\": \"<一句话中文任务: 去哪取什么数据, 得出什么结论>\"}\n"
    "拿不准时选 direct。"
)

# 进度类插话专用直答提示词 (2026-12-17): 问「执行得怎么样了/进度如何」时, 旧直答
# 只看最近 8 条账本 → 只报当前一轮, 像敷衍。进度类改喂「结构化进度档案」(原任务+
# 进度快照+结构化状态+最近记录), 要求回顾从开工到现在的整个历程。仍单轮无工具。
_BTW_PROGRESS_SYSTEM = (
    "你是小雷版编程助手的「插话快捷问答」模式。用户在主任务进行中随口问进度。"
    "基于下面给出的任务档案 (原任务 / 进度快照 / 结构化状态 / 最近记录), 用 2-5 句"
    "中文回顾这个任务: 它最初要做什么、已经完成了什么、现在进行到哪一步、有没有"
    "遇到失败或卡点、接下来要做什么。要覆盖从开工到现在的整个历程, 不要只复述"
    "最近一两条工具操作。你没有任何工具, 只能基于已给材料回答; 材料里没有的信息"
    "如实说不知道, 不要编造, 也不要说『我可以继续执行』这类你兑现不了的承诺。"
)

# 进度类问题确定性关键词 (2026-12-17): 命中即走进度直答, 不经分流 LLM (零成本、
# 比分流更准)。「进度/进展」单词兜底 + 常见进度问法; 不含"怎么样"这类过泛词,
# 避免把「天气怎么样」误判成进度。
_PROGRESS_HINTS = (
    "进度", "进展", "执行得怎么样", "执行到哪", "做得怎么样", "做到哪", "做完了吗",
    "进行到哪", "进行得怎么样", "到哪一步", "到哪了", "还在跑吗", "还在执行吗",
    "跑完了吗", "完成了吗", "搞定了吗", "当前状态", "任务状态",
)


def _btw_exec_enabled() -> bool:
    """btw 执行通道开关: **默认开** (2026-11-18 用户拍板「全部都开通」→「它永远不是
    子代理」: 执行型 = 独立 agent 会话, 记录挂主会话名下共享, 主会话流程零占用)。
    仅 XIAOLEI_BTW_EXEC=0 回滚关闭 (关闭后纯无工具直答 + 路由主输入框, 连分流
    LLM 都不调)。"""
    return os.environ.get("XIAOLEI_BTW_EXEC", "1") != "0"


def _btw_system_prompt() -> str:
    """直答系统提示词: 执行通道开启时 (默认开) 补一句「数据型问题会走执行通道后台
    抓取」— 只在真的会执行时才说, 避免新的假承诺; 回滚关闭 (=0) 后纯直答立场:
    取不到的新数据明说, 路由主输入框。"""
    p = _BTW_SYSTEM
    if _btw_exec_enabled():
        p += (" (本会话已开启 btw 执行通道: 若问题确实需要新数据, 会走执行通道"
              "后台抓取并把结论回流侧栏, 可如实告知用户这一点。)")
    return p


def _collect_context(cli, limit: int = 8) -> str:
    """取当前会话最近 N 条账本条目拼成上下文块（只读, 不写账）。

    仅服务执行分流 (_triage_btw, limit=4); 直答上下文已升级为完整执行流水
    _execution_transcript (2026-12-17)。
    """
    sid = getattr(cli, "session_id", "") or ""
    uid = getattr(cli, "user_id", "") or "default_user"
    try:
        from core.memory import conversation_ledger as ledger
        rows = ledger.recent(uid, limit=limit, session_id=sid)
    except Exception:
        rows = []
    lines = []
    for r in rows:
        role = r.get("role", "?")
        content = str(r.get("content", "")).strip()[:300]
        if content:
            lines.append(f"[{role}] {content}")
    return "\n".join(lines)


async def _answer_btw(cli, question: str) -> str:
    """单轮 LLM 直答（插话要快, max_tokens 有界; 失败返回空串）。"""
    question = (question or "").strip()
    if not question:
        return ""
    try:
        from core.engine.llm_backend import get_llm_router
        router = get_llm_router()
        if router is None or not getattr(router, "is_available", lambda: False)():
            return ""
        messages = [
            {"role": "system", "content": _btw_system_prompt()},
            {"role": "user",
             "content": f"本次会话执行流水:\n{_execution_transcript(cli)}\n\n问题: {question}"},
        ]
        resp = await router.chat(messages, temperature=0.3, max_tokens=300)
        return (resp or "").strip()
    except Exception as e:
        logger.warning(f"btw LLM 直答失败: {e}")
        return ""


# ── 执行流水上下文 (2026-12-17): 让 BtW 看到完整工具调用, 根治「敷衍」观感 ──
#
# 旧直答上下文 = 最近 8 条账本 (每条截断 300 字), 看不到跑了什么工具、结果如何 →
# 问「执行得怎么样了」只能复述最近一两轮, 像敷衍。现 `_execution_transcript` 从
# 账本的工具角色条目拼出**完整流水** (工具名 / 参数 / 结果原文), 直答与进度
# 直答都用它; 进度类另配「回顾全程」提示词, 仍是单轮无工具旁路插话。


def _execution_transcript(cli, tool_limit: int = 60, result_chars: int = 1200) -> str:
    """本次会话的**完整执行流水** (只读): 原任务 + 进度快照 + 逐次工具调用。

    工具调用来自 conversation_ledger 的 role="tool" 条目 (full=True 落账): 工具名 /
    tool_args 参数 / content 结果原文 (命令输出、文件内容、错误) 全部带齐 — 这是
    「跑了哪些东西、调了哪些工具、有什么结果」的单一真相源, 不是摘要。

    tool_limit / result_chars 只为防上下文爆炸; 绝大多数任务 60 次调用足以全覆盖。
    任何一处读失败都跳过, 绝不抛 (旁路插话不许拖垮侧栏)。
    """
    sid = getattr(cli, "session_id", "") or ""
    uid = getattr(cli, "user_id", "") or "default_user"
    parts: list = []
    entries: list = []
    try:
        from core.memory import conversation_ledger as ledger
        entries = ledger.recent(uid, limit=max(400, tool_limit * 6), session_id=sid)
    except Exception:
        entries = []
    # 任务锚 + 进度快照
    try:
        from core.memory import run_state
        rdir = run_state.run_dir(sid)
        task_file = rdir / "task.md"
        notes_file = rdir / "notes.md"
        if task_file.is_file():
            parts.append("【原任务】\n" + task_file.read_text(encoding="utf-8")[:600].strip())
        if notes_file.is_file():
            parts.append("【进度快照】\n" + notes_file.read_text(encoding="utf-8")[:1000].strip())
        if (rdir / "done").is_file():
            parts.append("【完成标记】该任务已收尾 (done 标记存在)")
    except Exception:
        pass
    # 完整工具流水: 工具名 + 参数 + 结果原文 (非摘要)
    calls = [e for e in entries if e.get("tool")]
    if calls:
        lines = [f"【本次会话完整工具流水 — 共 {len(calls)} 次调用, 含工具名 / 参数 / 结果原文】"]
        for i, e in enumerate(calls[-tool_limit:], 1):
            name = str(e.get("tool") or "?")
            ok = e.get("tool_success")
            mark = "成功" if ok is True else ("失败" if ok is False else "未记录")
            args = str(e.get("tool_args") or "").strip()[:300]
            result = str(e.get("content") or "").strip()[:result_chars]
            lines.append(f"\n{i}. [{name}] {mark}")
            if args:
                lines.append(f"   参数: {args}")
            if result:
                lines.append(f"   结果: {result}")
        parts.append("\n".join(lines))
    if not calls:
        # 无工具流水时退到对话条目, 至少让模型知道会话在聊什么
        lines = []
        for e in entries[-12:]:
            role = str(e.get("role") or "?")
            content = str(e.get("content") or "").strip()[:400]
            if content:
                lines.append(f"[{role}] {content}")
        if lines:
            parts.append("【最近对话记录】\n" + "\n".join(lines))
    return "\n\n".join(parts) or "(该会话暂无执行流水)"


def _detect_progress_question(question: str) -> bool:
    """进度类插话识别 (确定性关键词, 零 LLM 成本)。

    命中直接走进度直答, 不经分流 LLM (比分流更准更快), 且不受执行通道开关
    影响 — 「进度如何」是只读回顾, 与执不执行无关。
    """
    q = (question or "").strip()
    if not q:
        return False
    return any(h in q for h in _PROGRESS_HINTS)


async def _answer_progress_btw(cli, question: str) -> str:
    """进度类插话: 单轮直答, 用完整执行流水 + 「回顾全程」提示词。

    与 _answer_btw 用**同一个** _execution_transcript 上下文 (完整工具流水:
    工具名 / 参数 / 结果原文), 区别只在提示词更强调「覆盖从开工到现在的全程」;
    仍是单轮无工具 router.chat, 保持旁路插话语义。
    """
    question = (question or "").strip()
    if not question:
        return ""
    try:
        from core.engine.llm_backend import get_llm_router
        router = get_llm_router()
        if router is None or not getattr(router, "is_available", lambda: False)():
            return ""
        messages = [
            {"role": "system", "content": _BTW_PROGRESS_SYSTEM},
            {"role": "user",
             "content": f"本次会话执行流水:\n{_execution_transcript(cli)}\n\n问题: {question}"},
        ]
        resp = await router.chat(messages, temperature=0.3, max_tokens=600)
        return (resp or "").strip()
    except Exception as e:
        logger.warning(f"btw 进度直答失败: {e}")
        return ""


# ── 执行型 btw (2026-11-18 用户拍板): 分流 + 独立 agent 会话 + 答案回流侧栏 ──
#
# 直答是 11-17 设计定案 (单轮无工具, 要快); 数据型问题 («查找/抓取 XX») 在直答
# 通道里唯一诚实回答是「没有该数据」。执行型补上这个口: 分流 LLM 判 direct/
# execute, execute 起一个**独立 agent 会话** (非子代理通道: 没有子代理角色
# 降级、没有子代理专属副作用面; 主会话的流程/队列/渲染路径都不被它占用),
# 任务书注入主会话最近上下文窗口 (随时可看主会话在干什么), 可联网取数,
# 结论回流侧栏。
# **默认开** (2026-11-18 用户拍板「全部都开通」→「它永远不是子代理」)
# — 仅 XIAOLEI_BTW_EXEC=0 回滚关闭 (见 _btw_exec_enabled)。


def _parse_triage(text: str) -> dict:
    """宽容解析分流 JSON; 解析失败 → direct (fail-safe: 保持快, 不误起执行会话)."""
    import json
    import re
    m = re.search(r"\{.*\}", text or "", re.S)
    if not m:
        return {"mode": "direct"}
    try:
        obj = json.loads(m.group(0))
    except Exception:
        return {"mode": "direct"}
    if isinstance(obj, dict) and str(obj.get("mode")) == "execute":
        task = str(obj.get("task") or "").strip()
        if task:
            return {"mode": "execute", "task": task[:200]}
    return {"mode": "direct"}


async def _triage_btw(cli, question: str) -> dict:
    """btw 分流: 单轮 LLM 判 direct (直答) / execute (起独立 agent 会话执行)。

    开关口径: **默认开** (执行型 = 独立 agent 会话, 记录挂主会话名下共享);
    仅 XIAOLEI_BTW_EXEC=0 回滚关闭 (关闭后纯直答 + 路由主输入框)。
    进度类问题 («执行得怎么样了/进度如何/做到哪了») 由 _detect_progress_question
    前置识别 (确定性关键词, 零 LLM 成本, 不受执行开关影响) → progress, 走
    _answer_progress_btw 的结构化进度档案直答。
    通道关闭 / LLM 不可用 / 解析失败 → direct。
    """
    question = (question or "").strip()
    if not question:
        return {"mode": "direct"}
    if _detect_progress_question(question):
        return {"mode": "progress"}
    if not _btw_exec_enabled():
        return {"mode": "direct"}
    try:
        from core.engine.llm_backend import get_llm_router
        router = get_llm_router()
        if router is None or not getattr(router, "is_available", lambda: False)():
            return {"mode": "direct"}
        messages = [
            {"role": "system", "content": _BTW_TRIAGE_SYSTEM},
            {"role": "user",
             "content": f"最近上下文:\n{_collect_context(cli, limit=4) or '(空)'}\n\n问题: {question}"},
        ]
        resp = await router.chat(messages, temperature=0.0, max_tokens=120)
        return _parse_triage(resp or "")
    except Exception as e:
        logger.warning(f"btw 分流失败, 回落直答: {e}")
        return {"mode": "direct"}


def _btw_exec_timeout() -> int:
    """btw 执行型内层软预算 (秒): env XIAOLEI_BTW_EXEC_TIMEOUT, 默认 300, 下限 60。"""
    try:
        t = int(os.environ.get("XIAOLEI_BTW_EXEC_TIMEOUT", "300"))
    except ValueError:
        t = 300
    return max(60, t)


def _compose_btw_exec_task(question: str, task_desc: str) -> str:
    """独立 agent 会话任务书: 研究式提问 → 内联结论, 不落交付物 (btw 是插话, 不是任务)."""
    t = (task_desc or question).strip()
    return (
        f"轻量研究任务 (来自主会话插话侧栏, 用户原问题: {question[:120]})。\n"
        f"目标: {t}\n"
        "要求: 用可用工具 (如 fetch_url 抓取指定数据源) 取到所需数据; "
        "把最终结论写进你的收尾答复 (中文, ≤150 字, 直接给结论), "
        "不要创建交付物文件, 不要写桌面。"
    )


def _btw_main_context_window(cli, limit: int = 8, per_line_chars: int = 300) -> str:
    """主会话最近上下文窗口: 执行会话随时可看主会话在干什么 (只读, 不写账)。"""
    rows = []
    try:
        from core.memory import conversation_ledger as ledger
        sid = getattr(cli, "session_id", "") or ""
        uid = getattr(cli, "user_id", "") or "default_user"
        rows = ledger.recent(uid, limit=limit, session_id=sid)
    except Exception:
        rows = []
    out = []
    for r in rows:
        role = str(r.get("role") or "?")
        content = str(r.get("content") or "").strip()[:per_line_chars]
        if content:
            out.append(f"[{role}] {content}")
    return "\n".join(out)


def _btw_exec_result(result: dict, question: str) -> str:
    """独立 agent 会话 (run_react) 结果 dict → 侧栏可显示的结论文本。

    成功 → final_answer (收尾答复, 任务书已要求 ≤150 字内联结论) 或 output;
    失败 → exit_reason + 尾部 output (不冒充成功)。
    """
    import re
    out = str(result.get("output") or "")
    state = str(result.get("exit_reason") or result.get("state") or "")
    if result.get("success"):
        m = re.search(r"final_answer[:：]\s*(.{0,500})", out, re.S)
        tail = m.group(1).strip() if m else ""
        return (tail or out or "")[:500] or "(执行完成, 未抽到结论)"
    err = str(result.get("error") or state or "执行未成功")[:160]
    m = re.search(r"final_answer[:：]\s*(.{0,300})", out, re.S)
    partial = (m.group(1).strip() if m else "")[:300]
    head = f"(btw 执行未成功: {err})"
    if partial:
        head += f"\n已有进展: {partial}"
    return head


async def _execute_btw(cli, question: str, task_desc: str = "") -> str:
    """执行型 btw: 起一个**独立 agent 会话** (run_react 直调, 非子代理) 取数。

    - 会话身份 = 新建 `btw_<8位hex>` 会话 (2026-11-18 现场定案: 「它就是单独一个
      对话」) —— 历史记忆天然隔离, 执行会话跑完**不会**把主会话的 short_term/
      记忆/账本历史续上 (旧实现直接传主会话 sid, 跑完即缠住, 已废)。
    - **归属** = 新会话的 parent_id/ledger 挂主会话 sid (/switch、账本可查,
      「记录挂主会话名下共享」语义保留) —— 身份独立、归属共享, 两件事分开。
    - 不占主会话流程: 主 ReAct 循环/TUI 渲染全程不 await 它; 不走子代理通道
      (没有角色降级、没有子代理专属副作用面 — 桌面结果/handoff 卡/fleet 活块)。
    - 「随时可看主会话在干什么」: 任务书正文注入主会话最近上下文窗口
      (ledger.recent 只读, 每次现取 — 执行中主会话还在跑就看得见), 是任务书
      的一部分, 不是会话历史继承。
    - 软预算 (P1 口径: 按无产出判死, 不按总时长砍)。
    """
    import asyncio
    import uuid
    from core.multi_agent_v2.orchestration.exec_context import exec_source
    sid = f"btw_{uuid.uuid4().hex[:8]}"
    main_sid = getattr(cli, "session_id", "") or ""
    uid = getattr(cli, "user_id", "") or "default_user"
    from core.multi_agent_v2.agents.react_core import run_react
    _inner = _btw_exec_timeout()
    _task = (
        _compose_btw_exec_task(question, task_desc)
        + f"\n\n【主会话当前上下文 (随时可看主会话在干什么, 据此接得上而不重做)】\n"
        f"{_btw_main_context_window(cli) or '(空)'}"
    )
    try:
        # exec_source("btw_exec"): 收尾时 react_core._save_final_answer_to_desktop
        # 查 is_btw_session() 跳过桌面 v2_result.txt 落盘 — 独立会话不跟主会话
        # 抢桌面文件（2026-11-18 现场: 主会话与 btw 会话各写一次互相覆盖）。
        # exec_source 是 ContextVar contextmanager, set/reset 随 asyncio 任务树继承,
        # 包在 run_react 外层 → 收尾路径读到的就是 "btw_exec"。
        with exec_source("btw_exec"):
            result = await asyncio.wait_for(
                run_react(
                    task_description=_task,
                    model="",
                    user_id=uid,
                    session_id=sid,
                    max_wall_seconds=float(_inner),
                ),
                timeout=_inner + 90,  # 外层余量, 同 tool_handler 的 inner+MARGIN 形状
            )
    except asyncio.TimeoutError:
        return ("(btw 执行超时: 独立 agent 会话连续无产出或撞上限, 已停) "
                "可把同一问题发到主输入框让主代理执行, "
                f"或用 /switch {sid} 查该会话流水。")
    except Exception as e:
        return f"(btw 执行出错: {e})"
    return _btw_exec_result(result, question)


def _emit(cli, text: str) -> None:
    """答案渲染: TUI 走日志窗口 note(), 非 TUI 直接 print。"""
    try:
        from cli import tui_bridge
        sess = tui_bridge.active_session()
        if sess is not None:
            sess.note(f"◇ btw → {text}")
            return
    except Exception:
        pass
    print(f"◇ btw → {text}")


def _run_coro(coro_fn, *args) -> str:
    """跑协程拿字符串结果: 有 running loop → 丢 worker 线程等; 否则 asyncio.run。

    TUI 下 handler 在 worker 线程被 maybe_offload 调起, 事件循环活着 →
    把协程 ensure_future 丢上事件循环, 本线程 60s 有界等待（防焊死）。
    非 TUI（无 running loop）→ asyncio.run 直接跑。
    """
    import asyncio
    import concurrent.futures
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        try:
            return asyncio.run(coro_fn(*args))
        except Exception as e:
            logger.warning(f"btw 直答失败: {e}")
            return ""
    fut = concurrent.futures.Future()

    async def _go():
        try:
            fut.set_result(await coro_fn(*args))
        except Exception as e:
            fut.set_exception(e)

    loop.call_soon_threadsafe(lambda: asyncio.ensure_future(_go()))
    try:
        return fut.result(timeout=60) or ""
    except Exception:
        return ""


def _tui_btw_sidebar(cli, question: str) -> None:
    """TUI 插话右侧小窗 (切换式): 敲 /btw 出 / 再敲消失; 不敲不显, 初始无变化。

    - 带参 (/btw <问题>): 开侧栏并把问题填进暂存 → 立即单轮直答 → 答案回填侧栏。
    - 裸 (/btw): 切换侧栏显隐; 已开且无参 → 收起 (再敲一次消失)。
    侧栏是纯显示层, 主任务照常跑在左侧日志区 — 两边同时可见互不遮挡。
    """
    from cli import tui_bridge
    sess = tui_bridge.active_session()
    if sess is None:
        # 无 TUI 会话 → 回落非 TUI
        _non_tui_btw(cli, question)
        return
    # 鸭子类型: 侧栏 API 在 PTInputSession 上; 没有就降级提示
    toggle = getattr(sess, "toggle_btw_sidebar", None)
    set_answer = getattr(sess, "set_btw_answer", None)
    visible = getattr(sess, "btw_sidebar_visible", None)
    if toggle is None:
        _emit(cli, "(btw 侧栏在当前 TUI 会话不可用)")
        return

    q = (question or "").strip()
    if q:
        # 带参: 开侧栏 + 分流/直答/执行整条流水丢事件循环 (worker 线程不同步等 —
        # 执行型要跑几分钟, 同步 _run_coro 会把 handler 焊死 60s 也拿不到结果)
        toggle(q)
        fire = getattr(sess, "fire_btw_answer", None)
        if callable(fire) and fire(q):
            return
        # 无活事件循环 → 回落同步直答 (60s 有界等待; 执行型通道此路不可用)
        answer = _run_coro(_answer_btw, cli, q)
        if set_answer is not None:
            set_answer(q, answer)
        _maybe_ledger_note(cli, q, answer)
    else:
        # 裸 /btw: 切换显隐 (开着的关, 关着的开)
        now_open = toggle("")
        if not now_open:
            _emit(cli, "btw 侧栏已收起 (再敲 /btw 重新打开)")


def _non_tui_btw(cli, question: str) -> None:
    """非 TUI 回退: input() 两行问答。"""
    q = (question or "").strip()
    if not q:
        try:
            q = input("btw> ").strip()
        except (EOFError, KeyboardInterrupt):
            return
    if not q:
        return
    answer = _run_coro(_answer_btw, cli, q)
    print(f"◇ btw → {q}")
    print(answer if answer else "(LLM 不可用, 未作答)")
    _maybe_ledger_note(cli, q, answer)


def _split_at_target(question: str) -> "tuple[str, str]":
    """把问题里的 @子代理短名 拆出: 返回 (剩余问题, 目标短名)。无 @ → ("", 原文)。

    取**第一个** @token (形如 @abc 或 @task_1), 其余保留在问题里。
    无 @ → (原文, "")。
    """
    import re
    m = re.search(r"@([\w\u4e00-\u9fff]{1,24})(?=\s|$)", question)
    if not m:
        return question, ""
    return question[:m.start()] + question[m.end():].strip(), m.group(1)


def handle_btw(cli, parsed_cmd: ParsedCommand = None) -> Optional[str]:
    """/btw 入口: TUI 走侧栏面板（显示层叠加, 主任务不阻塞）, 非 TUI 走 input()。

    问题带 @子代理短名 → P2 经 mailbox 旁路入该子代理 (只读, 不翻 success);
    无 @ → P0/P1 主任务直答 (TUI 弹面板 / 非 TUI input())。
    """
    # BTW 走自然语言解析 (command_parser._nl_commands), 问题全文在 action 里
    question = ""
    if parsed_cmd is not None:
        question = (getattr(parsed_cmd, "action", "") or "").strip() or (parsed_cmd.remaining or "").strip()
    # P2 路由: 问题带 @子代理短名 → 解析并在跑子代理, 命中则入 mailbox
    sub_q, target = _split_at_target(question)
    if target:
        sid = _resolve_subagent(target)
        if sid:
            if _btw_to_subagent(cli, sid, sub_q or question):
                _emit(cli, f"已把插话入子代理 {sid[:8]} 信箱 (只读, 不改变其目标)")
                return None
            _emit(cli, f"子代理 {target} 不可达 (非在跑 mailbox session), 插话未送达")
            return None
    try:
        from cli import tui_bridge
        sess = tui_bridge.active_session()
    except Exception:
        sess = None
    if sess is not None:
        _tui_btw_sidebar(cli, question)
    else:
        _non_tui_btw(cli, question)
    return None


def _maybe_ledger_note(cli, question: str, answer: str) -> None:
    """P1 可选: XIAOLEI_BTW_LEDGER=1 时把插话 Q/A 以 meta.btw 备注进 ledger 主账。

    默认关 (插话旁路不落账)。开了也标 meta.btw=True → task_continuation 续接块
    过滤掉 (只读参考, 不污染跨会话续接快照)。
    """
    import os
    if not os.environ.get("XIAOLEI_BTW_LEDGER"):
        return
    sid = getattr(cli, "session_id", "") or ""
    uid = getattr(cli, "user_id", "") or "default_user"
    if not sid or not question:
        return
    try:
        from core.memory import conversation_ledger as ledger
        ledger.append_entry(
            uid, sid, role="user", content=f"[btw 插话] {question}",
            meta={"btw": True}, full=True,
        )
        if answer:
            ledger.append_entry(
                uid, sid, role="assistant", content=answer[:500],
                meta={"btw": True}, full=True,
            )
    except Exception:
        pass


def _running_subagents() -> list:
    """在跑子代理卡片快照 (bus.agents running_only), 纯内存只读。"""
    try:
        from core.multi_agent_v2.agents.subagent.events import get_event_bus
        cards = get_event_bus().agents(running_only=True)
    except Exception:
        return []
    # 只留真实 mailbox session (排除 orch: 伪 sid / 非后台子代理)
    from core.multi_agent_v2.agents.subagent.mailbox import is_mailbox_session
    return [c for c in cards if is_mailbox_session(str(c.get("sid", "")))]


def _resolve_subagent(target: str) -> str:
    """把 @短名 / 完整 sid 解析成在跑子代理的 session_id; 解析不到返回 ""。

    匹配规则 (宽松, 大小写不敏感):
      - 完全等于 sid 或 label
      - sid 前 8 位 / label 子串
    """
    target = (target or "").strip().lstrip("@")
    if not target:
        return ""
    for c in _running_subagents():
        sid = str(c.get("sid", ""))
        label = str(c.get("label", ""))
        if target == sid or target == label:
            return sid
    # 短名 / 前缀匹配
    hits = [c for c in _running_subagents()
            if target in (str(c.get("sid", ""))[:8], str(c.get("label", "")))]
    if len(hits) == 1:
        return str(hits[0].get("sid", ""))
    return ""


def _btw_to_subagent(cli, target_sid: str, question: str) -> bool:
    """P2: 把插话经 mailbox 旁路入指定子代理 (QUEUE_ONLY 不唤醒, 只读观察)。

    非 mailbox session → False (同 interrupt_agent 红线, 不静默吞)。
    """
    if not target_sid or not question:
        return False
    try:
        from core.multi_agent_v2.agents.subagent import mailbox as _mb
        return _mb.enqueue_btw(target_sid, question)
    except Exception as e:
        logger.warning(f"btw 入子代理 mailbox 失败: {e}")
        return False
