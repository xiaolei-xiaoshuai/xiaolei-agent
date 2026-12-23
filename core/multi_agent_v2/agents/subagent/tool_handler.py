"""Subagent 工具处理器 — 注册到 V2 ToolRegistry 中

作为 LLM 可调用的内置工具：
- task: 生成单个子代理（foreground/background）
- orchestrate: DAG 并行编排多个子代理
"""

import asyncio
import logging
import re
from typing import Any, Dict, List

from .types import SUBAGENT_TYPE_ENUM

logger = logging.getLogger(__name__)

# 修复 #015: 延迟初始化 _builder — 之前 module-level 立即调 get_builder()，
# 一旦失败会导致整个模块无法加载（cached in sys.modules）。
_builder = None


def _get_builder():
    """懒加载 builder — 失败时返回 None 而不是让模块崩。"""
    global _builder
    if _builder is None:
        try:
            from core.multi_agent_v2.prompts import get_builder
            _builder = get_builder()
        except Exception as e:
            logger.error(f"SubAgent prompt builder 初始化失败: {e}", exc_info=True)
            _builder = False  # 标记失败，避免重复尝试
    return _builder if _builder is not False else None


class _NullBuilder:
    """builder 不可用时的 fallback — 返回空描述避免崩。"""

    @staticmethod
    def get_tool_desc(name: str) -> str:
        return f"[builder unavailable] {name}"


# 2026-10-22 dive: 主代理曾派子代理去"等待子代理" (572b0c71d025)，
# 自己 300s 超时、files_read=[]，白占槽位 + 一份 429 配额。
# 等待后台子代理只能用 wait_agent / list_agents，不该再开一个子代理。
_WAITER_RE = re.compile(r"(等待|等候|等着|盯着|守着|监控|watch|wait)", re.I)
_AGENT_TARGET_RE = re.compile(
    r"(子代理|子任务|后台任务|后台子代理|subagent|background\s*agent|agent)", re.I
)
_WAITER_REJECT = (
    "不要用 task 派'等待子代理'：后台子代理由系统管理，等待不占子代理槽位。"
    "直接调用 wait_agent（等任意后台子代理 mailbox 更新）或 list_agents（看状态/phase）；"
    "需要看内层流水用 read_agent_history。"
)


def _looks_like_waiter_task(text: str) -> bool:
    """是否是"等/盯/监控 + 子代理"的空转任务。

    必须同时命中"等待类动词"和"子代理类目标"才算 —— "等待编译完成后再跑测试"
    是正常任务，不能被误杀。
    """
    t = str(text or "")
    return bool(_WAITER_RE.search(t) and _AGENT_TARGET_RE.search(t))


def _current_subagent_timeout() -> int:
    """任务 schema 用的超时默认值 — 从 spawn 常量现取（单一来源）。

    2026-10-30: schema 原来写死 "默认 300"，常量却是 900（10-22 从 600 调上去），
    两次调常量都没改描述 → LLM 照 schema 主动降档到 300，复杂子代理跑 6 步就被
    掐死。这里每次构建 schema 时现取常量，保证不会再漂移；测试也靠它 monkeypatch。
    """
    from .spawn import _SUBAGENT_TIMEOUT

    return int(_SUBAGENT_TIMEOUT)


async def _handle_task(args: Dict[str, Any]) -> Dict[str, Any]:
    """task 工具处理器 — 生成子代理执行子任务

    LLM 调用参数:
      description: str — 3-5 词简短描述
      prompt: str — 子代理要执行的任务
      subagent_type: str — explore|build|general|analyze|read_write (枚举见 types.SUBAGENT_TYPE_ENUM)
      task_id: str (optional) — 恢复已有子代理
      background: bool (optional) — 后台执行
    """
    from .spawn import task as do_task
    from .spawn import (
        _SUBAGENT_TIMEOUT, _SUBAGENT_TIMEOUT_MARGIN,
        live_background_count, _MAX_BACKGROUND_PER_PARENT,
    )

    description = args.get("description", "")
    prompt = args.get("prompt", "")
    subagent_type = args.get("subagent_type", "general")
    task_id = args.get("task_id")
    background = args.get("background", False)
    # P0-3: 调用方可传 timeout 覆盖内层上限(复杂任务给更长时间), 外层=内层+收尾余量
    _inner = int(args.get("timeout") or _SUBAGENT_TIMEOUT)
    _inner = _SUBAGENT_TIMEOUT if _inner <= 0 else min(_inner, _SUBAGENT_TIMEOUT)
    _outer = _inner + _SUBAGENT_TIMEOUT_MARGIN
    # P1-3: 递归开关会话级 — 只有顶层(非子代理)调用才可置 true, 子代理内强制 false
    _allow_recursion = bool(args.get("allow_recursion", False))
    # 方案④: 父上下文档位 — "none"(不继承)/"all"(默认全量)/"N"(tool_results 取最近 N 轮)
    _fork_turns = str(args.get("fork_turns") or "all")

    task_description = prompt or description
    if not task_description:
        return {"success": False, "error": "缺少 prompt 或 description 参数"}

    # P1-2: 禁止"等待子代理"空转任务 — 等待用 wait_agent，不占子代理槽位。
    if _looks_like_waiter_task(task_description):
        return {"success": False, "error": _WAITER_REJECT}

    # P1-2: 后台扇出上限 — 同一主会话最多 _MAX_BACKGROUND_PER_PARENT 个 live
    # 后台子代理；超限先 wait_agent 收割，避免 429 风暴里继续加并发。
    _owner_session = str(args.get("_session_id") or "")
    _parent_id = task_id or _owner_session or ""
    if background and _MAX_BACKGROUND_PER_PARENT > 0:
        _live_bg = live_background_count(_parent_id)
        if _live_bg >= _MAX_BACKGROUND_PER_PARENT:
            return {
                "success": False,
                "error": (
                    f"后台子代理已达上限 ({_live_bg}/{_MAX_BACKGROUND_PER_PARENT})。"
                    "先调用 wait_agent 收割已完成的后台子代理（或 list_agents 查看状态），"
                    "再派新的；不要用 task 空等。"
                ),
            }

    # M9: 注册调用级取消条目 — 外层 wait_for 到点时 spawn 已被掐,
    # 手里无 session_id; 凭 call_key 找回名下会话并补 state/partial。
    # call_key 由 tool_executor 注入 args["_cancel_key"] (无 executor 则自生成)。
    from .cancel_registry import register_call, release_call, synthesize_canceled_result
    call_key = register_call(str(args.get("_cancel_key") or ""))

    try:
        result = await asyncio.wait_for(
            do_task(
                description=task_description,
                agent=subagent_type,
                background=background,
                parent_id=_parent_id,
                timeout=_inner,
                allow_recursion=_allow_recursion,
                user_id=args.get("_user_id", ""),          # V1-F7: 透传台账归属
                ledger_session=args.get("_session_id", ""),
                fork_turns=_fork_turns,                     # 方案④: 父上下文档位
                cancel_key=call_key,                        # M9: spawn_subagent 挂到同一 entry
            ),
            timeout=_outer,
        )
        # idle timeout 部分结果透传 — spawn_subagent 已把断点存 session.metadata["partial"],
        # 这里取出来挂到返回 dict, 主代理可见"做到哪一步"以续接 (只要有 partial 即透传)。
        _partial = None
        try:
            from .spawn import get_session_manager as _get_sm
            _sess = _get_sm().get(result.get("session_id", ""))
            if _sess is not None:
                _partial = _sess.metadata.get("partial")
        except Exception:
            pass
        if _partial is not None:
            result = dict(result)
            result["partial"] = _partial
        return result
    except asyncio.TimeoutError:
        # M9: 裸超时 → 合成 canceled 结果 (state/partial/session_id/triggers)
        return synthesize_canceled_result(
            call_key,
            trigger="outer_timeout",
            detail=f"子代理执行超时 ({_inner}s)",
        )
    except Exception as e:
        logger.error(f"task 工具异常: {e}")
        return {"success": False, "error": str(e)}
    finally:
        release_call(call_key)  # M9: 幂等; 仍有活跃会话时 entry 保留供兜底查


def _orchestrate_outer_timeout(inner: int, n_tasks: int, slots: int) -> tuple:
    """P0-2 (2026-10-20): 编排外层超时 = 内层 × 波次 + 收尾余量。

    任务数可以多于并发槽位 (4 任务 / 2 并发 = 2 波), 子代理的超时时钟各自
    从**拿到槽位后**才开始走, 所以外层必须给足所有波次的时长; 否则首波跑满
    时外层先到点, 次波刚起跑就被整批掐死 (deerflow 实测: 首波 300s 的活全丢)。

    Returns: (outer_seconds, waves)
    """
    from .spawn import _SUBAGENT_TIMEOUT_MARGIN as _margin
    _slots = max(1, min(int(slots or 1), 5))
    _waves = max(1, -(-max(1, int(n_tasks or 1)) // _slots))
    return int(inner) * _waves + _margin, _waves


async def _handle_orchestrate(args: Dict[str, Any]) -> Dict[str, Any]:
    """orchestrate 工具处理器 — DAG 并行编排多个子代理

    LLM 调用参数:
      tasks: [{id, description, prompt, agent?, depends_on?: [str]}]
      max_concurrent: int (optional) — 最大并发数
    """
    from .spawn import orchestrate as do_orch
    from .spawn import _SUBAGENT_TIMEOUT, _SUBAGENT_TIMEOUT_MARGIN
    from .spawn import _MAX_ORCH_CONCURRENCY
    from .spawn import clamp_orch_concurrency

    tasks = args.get("tasks", [])
    # 2026-10-20: 模型显式传参不得越过并发上限 (deerflow 实测它传 4/5 把默认 2 架空)
    max_concurrent = clamp_orch_concurrency(
        args.get("max_concurrent", _MAX_ORCH_CONCURRENCY))

    if not tasks:
        return {"success": False, "error": "缺少 tasks 参数"}

    # P0-3: 编排外层 = 单任务内层上限 + 收尾余量, 不再独立写死 900
    _inner = int(args.get("timeout") or _SUBAGENT_TIMEOUT)
    _inner = _SUBAGENT_TIMEOUT if _inner <= 0 else min(_inner, _SUBAGENT_TIMEOUT)
    # P0-2 (2026-10-20, deerflow 复盘): 外层必须覆盖**排队波次**, 不是单个子代理。
    # 实测 4 任务 / 2 并发 = 2 波: 首波跑满 _inner 之后次波才起跑, 旧式
    # `_inner + MARGIN` 会在次波刚起跑时把整个编排掐死, 首波干完的活全丢。
    _outer, _waves = _orchestrate_outer_timeout(_inner, len(tasks), max_concurrent)
    if _waves > 1:
        logger.info("编排分 %d 波 (%d 任务 / %d 并发), 外层预算 %ds",
                    _waves, len(tasks), min(max_concurrent, 5), _outer)

    # M9: 同 _handle_task — 编排调用也挂取消条目 (编排内全部子代理共享同一 entry)
    from .cancel_registry import register_call, release_call, synthesize_canceled_result
    call_key = register_call(str(args.get("_cancel_key") or ""))

    try:
        result = await asyncio.wait_for(
            do_orch(
                tasks=tasks,
                max_concurrent=min(max_concurrent, 5),
                task_timeout=_inner,
                user_id=args.get("_user_id", ""),          # V1-F7
                ledger_session=args.get("_session_id", ""),
                cancel_key=call_key,                       # M9: 透传给编排内各子代理
            ),
            timeout=_outer,
        )
        return result
    except asyncio.TimeoutError:
        # M9: 同 task — 裸超时合成带 state/partial 的编排取消结果
        return synthesize_canceled_result(
            call_key,
            trigger="outer_timeout",
            detail=f"编排执行超时 ({_outer}s)",
            output_tag="orchestration_error",
        )
    except Exception as e:
        logger.error(f"orchestrate 工具异常: {e}")
        return {"success": False, "error": str(e)}
    finally:
        release_call(call_key)  # M9: 幂等释放


async def _handle_coordinate_bots(args: Dict[str, Any]) -> Dict[str, Any]:
    """coordinate_bots 工具处理器 — 把一段活派给**另一个 bot（B 本人档案身份）**，
    结果定向私回发起方（resume 语义：B 的产出作为本工具输出回到发起方循环里继续用）。

    对齐 OMB coordinate_bots 的 work/consult 两态（notify MVP 一并走"派活拿回"，口径不同）。
    发起方把上下文带全（brief 自包含），目标 bot 按自己 soul/记忆/模型接活。

    LLM 调用参数:
      target (必): 目标 bot 的 id 或 名字
      brief  (必): 自包含任务书（含完整上下文，目标 bot 不重读全量）
      kind   (选): work(实质执行) / consult(只回答不改文件) / notify(单向知会)
      timeout(选): 内层执行上限覆盖（秒），缺省走 spawn 默认

    核心原语 = api.routes.bots.run_bot_handoff（web 侧单一来源）；core 侧只做
    target 解析 + 懒桥接，不 import web 层（红线: core 不 import api/routes）。
    """
    target = str(args.get("target") or "").strip()
    brief = str(args.get("brief") or "").strip()
    kind = str(args.get("kind") or "work").strip().lower()
    timeout = args.get("timeout")
    if kind not in ("work", "consult", "notify"):
        kind = "work"

    if not target:
        return {"success": False, "error": "缺少 target 参数（目标 bot 的 id 或名字）",
                "provenance": "missing_target"}
    if not brief:
        return {"success": False, "error": "缺少 brief 参数（自包含任务书）",
                "provenance": "missing_brief"}

    # 懒桥接 web 侧 bot 档案家（单一来源）—— 纯 CLI 无 web 栈时优雅降级
    try:
        from api.routes.bots import resolve_bot_target, run_bot_handoff
    except Exception as e:
        logger.error(f"coordinate_bots 桥接 bot 档案库失败: {e}")
        return {"success": False, "error": f"bot 档案库不可用（coordinate_bots 需 web 侧 bot 档案）: {e}",
                "provenance": "bridge_unavailable"}

    tgt = resolve_bot_target(target)
    if not tgt.get("ok"):
        return {"success": False, "error": tgt.get("error", "target 解析失败"),
                "provenance": "target_unresolved", "candidates": tgt.get("candidates", [])}

    res = await run_bot_handoff(
        brief=brief,
        target_bot_id=tgt["bot_id"],
        kind=kind,
        reply="resume",
        initiator_sid=str(args.get("_session_id") or ""),
        user_id=str(args.get("_user_id") or ""),
        timeout=timeout,
    )
    ok = bool(res.get("success"))
    _qwait = res.get("queued_wait_s")
    out = res.get("output", "")
    if _qwait:
        # 2026-12-12 8 态状态机: 目标 bot 忙过、本条排过队 → 如实告知（让发起方知道等位了多久）
        out = f"（{res.get('bot_name') or tgt.get('name', '目标 bot')} 正忙, 排队 {int(float(_qwait))}s 后接上这份）\n" + out
    return {
        "success": ok,
        "output": out,
        "bot_id": res.get("bot_id", tgt["bot_id"]),
        "bot_name": res.get("bot_name", tgt.get("name", "")),
        "session_id": res.get("session_id", ""),
        "kind": kind,
        "provenance": res.get("provenance", ""),
        "error": res.get("error", ""),
        "handoff_id": res.get("handoff_id", ""),
        "queued_wait_s": float(_qwait or 0),
    }


# ════════════════════════════════════════════════════════════════
# 可用代理类型列表（注入到 task/orchestrate 工具描述中）
# ════════════════════════════════════════════════════════════════







# ════════════════════════════════════════════════════════════════
# ToolDefinition 定义 — 供 ToolRegistry 注册
# ════════════════════════════════════════════════════════════════

def get_task_tool_def():
    """返回 task 工具的 ToolDefinition"""
    from core.multi_agent_v2.tools.tool_registry import ToolDefinition, SERVER_BUILTIN

    return ToolDefinition(
        name="task",
        server=SERVER_BUILTIN,
        tags=["agent", "subagent", "delegation"],
        description=(_get_builder() or _NullBuilder()).get_tool_desc("task"),
        parameters={
            "type": "object",
            "properties": {
                "description": {
                    "type": "string",
                    "description": "简短描述 (3-5 词)",
                },
                "prompt": {
                    "type": "string",
                    "description": (
                        "子代理要执行的完整任务。必须包含：\n"
                        "1. 清晰的任务描述\n"
                        "2. 预期的输出格式（返回什么信息）\n"
                        "3. 是否需要写代码还是只做研究\n"
                        "4. 如何验证结果（如相关测试命令）"
                    ),
                },
                "subagent_type": {
                    "type": "string",
                    # V1-F5: 枚举单源 (含 read_write) — 与主代理侧 registry 共用, 防漂移
                    "enum": SUBAGENT_TYPE_ENUM,
                    "description": f"子代理类型: {'|'.join(SUBAGENT_TYPE_ENUM)}",
                },
                "task_id": {
                    "type": "string",
                    "description": "恢复已有子代理时传入其 session_id",
                },
                "background": {
                    "type": "boolean",
                    "description": "后台执行（不等待结果即返回）",
                },
                "timeout": {
                    "type": "integer",
                    # 2026-10-30 修复: 原来写死"(默认 300)"，而常量是 900（10-22 从
                    # 600 调上去的）。LLM 照 schema 主动把复杂任务的 timeout 降档填成
                    # 300 → d661c4fa959b 跑 6 步就被掐死，留下 rounds_done=0 空 partial。
                    # 改为从常量插值: 以后调常量，schema 自动跟着走，不会再漂移。
                    "description": (
                        f"内层执行上限覆盖(秒)。**必填**：不传会被运行时拒绝（缺少 timeout 参数）。"
                        f"参考默认 {_current_subagent_timeout()}s；"
                        f"复杂任务（多文件分析/长链路写文件）按\"读 → 写 → 自检\"三轮预算给足，"
                        f"不要盲目调低"
                    ),
                },
                "allow_recursion": {
                    "type": "boolean",
                    "description": "允许子代理递归再 spawn task/orchestrate (默认 false, 仅顶层授权)",
                },
                "fork_turns": {
                    "type": "string",
                    "description": (
                        "父上下文档位 (方案④): \"none\"=不注入任何父上下文(子代理自包含, 省 token); "
                        "\"all\"=全量继承(默认, 现状); \"N\"(如 \"3\")=task/conversation/artifacts 保留, "
                        "tool_results 只取最近 N 轮。任务独立、不需要父代理已知信息时用 none。"
                    ),
                },
                "auto_decompose": {
                    "type": "boolean",
                    "description": (
                        "P5 自动任务分解: 复杂任务（多文件/多模块/并行调研）自动拆成多个独立子任务，"
                        "并发派给多个子代理，避免全部派给一个子代理。true 时系统用 LLM 将 task 分解"
                        "后通过 orchestrate 并发执行，聚合所有子任务结果返回。false（默认）按单子代理执行。"
                    ),
                },
            },
            # 2026-11-21: timeout 列为必填 —— 运行时对 task 这类重活工具硬拒缺 timeout。
            "required": ["description", "prompt", "subagent_type", "timeout"],
        },
        handler=_handle_task,
    )


def get_orchestrate_tool_def():
    """返回 orchestrate 工具的 ToolDefinition"""
    from core.multi_agent_v2.tools.tool_registry import ToolDefinition, SERVER_BUILTIN

    return ToolDefinition(
        name="orchestrate",
        server=SERVER_BUILTIN,
        tags=["agent", "orchestrate", "parallel"],
        description=(_get_builder() or _NullBuilder()).get_tool_desc("orchestrate"),
        parameters={
            "type": "object",
            "properties": {
                "tasks": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string", "description": "任务唯一标识"},
                            "description": {"type": "string", "description": "简短描述 (3-5 词)"},
                            "prompt": {"type": "string", "description": "子代理的完整任务提示"},
                            "agent": {
                                "type": "string",
                                "enum": ["explore", "build", "general", "analyze"],
                                "description": "代理类型"
                            },
                            "depends_on": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": "依赖的其他任务 id 列表"
                            },
                        },
                        "required": ["id", "description", "prompt"],
                    },
                    "description": "任务列表",
                },
                "max_concurrent": {
                    "type": "integer",
                    "description": "最大并发数（默认 2；可显式调高，硬上限 5）",
                },
                "timeout": {
                    "type": "integer",
                    "description": "执行超时秒数（上限）。**必填**：orchestrate 是重活工具，不传会被运行时拒绝（缺少 timeout 参数）。",
                },
            },
            # 2026-11-21: timeout 列为必填 —— 对齐运行时对重活工具的硬契约。
            "required": ["tasks", "timeout"],
        },
        handler=_handle_orchestrate,
    )


def get_coordinate_bots_tool_def():
    """返回 coordinate_bots 工具的 ToolDefinition — 把活派给另一个 bot（其本人档案身份）。

    对齐 OMB coordinate_bots：目标 bot 以自己 soul/记忆/模型接活，结果定向私回发起方
    （本工具输出回到发起方 ReAct 循环 = resume 语义），带 bot 溯源（provenance）。
    依赖 web 侧 bot 档案家（api.routes.bots）；纯 CLI 无档案库时调用返回 bridge_unavailable。
    """
    from core.multi_agent_v2.tools.tool_registry import ToolDefinition, SERVER_BUILTIN

    return ToolDefinition(
        name="coordinate_bots",
        server=SERVER_BUILTIN,
        tags=["agent", "delegation", "bot", "coordinate"],
        description=(
            "把一段活派给**另一个 bot**（以它本人的 soul/长期记忆/模型档案身份接活），"
            "它干完把结果定向私回给你（本工具输出即结果，你拿到后接着干）。"
            "用于需要借另一个 bot 的专业身份/记忆/工具面来推进当前任务时。"
            "务必把 brief 写成**自包含**任务书（带上目标 bot 需要的全部上下文，"
            "它不会重读你这边全量）。目标 bot 正忙时本条自动排队（per-bot FIFO）, 轮到再接上这份, "
            "排过队时结果带 queued_wait_s。参数: target=目标 bot 的 id 或名字; "
            "brief=自包含任务书; kind=work(实质执行,默认)/consult(只回答不改文件)/notify(单向知会); "
            "timeout=内层执行上限覆盖(秒,可选)。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "target": {
                    "type": "string",
                    "description": "目标 bot 的 id 或名字（必填）",
                },
                "brief": {
                    "type": "string",
                    "description": (
                        "自包含任务书：把目标 bot 需要的全部上下文写全（它不重读你这边全量），"
                        "以及期望的产出/验证口径"
                    ),
                },
                "kind": {
                    "type": "string",
                    "enum": ["work", "consult", "notify"],
                    "description": (
                        "work=实质完成并给结果(默认); consult=只基于其已知信息回答、不改任何文件; "
                        "notify=单向知会, 确认收到即可"
                    ),
                },
                "timeout": {
                    "type": "integer",
                    "description": "内层执行上限覆盖（秒，可选，缺省走 spawn 默认）",
                },
            },
            "required": ["target", "brief"],
        },
        handler=_handle_coordinate_bots,
    )


def register_subagent_tools(extra: dict = None) -> List[str]:
    """将 task + orchestrate 工具注册到全局 V2 ToolRegistry

    在 run_unified() 或 run_react() 初始化时调用。
    幂等调用 — 重复注册不会重复添加。

    Returns:
        注册的工具名列表
    """
    from core.multi_agent_v2.tools.tool_registry import get_tool_registry

    registry = get_tool_registry()

    registered = []
    for name, getter in [
        ("task", get_task_tool_def),
        ("orchestrate", get_orchestrate_tool_def),
        ("coordinate_bots", get_coordinate_bots_tool_def),
    ]:
        if name not in registry._tools:
            td = getter()
            registry.register({name: td})
            registered.append(name)
            logger.info(f"Subagent 工具已注册: {name}")

    # 注册额外工具（调用方传入）
    if extra:
        for name, getter in extra.items():
            if name not in registry._tools:
                registry.register({name: getter()})
                registered.append(name)

    return registered
