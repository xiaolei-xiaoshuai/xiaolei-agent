"""Subagent 生成与编排 — OpenCode 风格子代理执行"""

import asyncio
import json
import logging
import os
import re
import time
import uuid
from typing import Any, Dict, List, Optional

from core.multi_agent_v2.prompts import get_builder
from .events import EventKind, emit, result_summary
from .types import (
    AgentProfile, PROFILE_PERMISSIONS,
    SubagentSession, OrchestrationTask, OrchestrationResult,
    get_session_manager,
    # 方案④: 父上下文档位常量单一来源 (spawn 重新导出, 见下方 re-export 行)
    FORK_TURNS_GEARS, FORK_TURNS_DEFAULT,
    _FORK_TASK_CAP, _FORK_CONVERSATION_CAP, _FORK_TOOL_RESULTS_CAP,
)

logger = logging.getLogger(__name__)


def _esc(text: Any) -> str:
    """XML 转义 (L1 交接卡用) — 防路径/字段里的 & < > " 撑坏 <partial> 解析。

    只转 4 个字符, 不引第三方库; 非 str 先 str() 归一。纯函数, 永不抛。
    """
    s = "" if text is None else str(text)
    return (
        s.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _build_handoff(result: Dict[str, Any], task_text: str = "") -> Optional[Dict[str, Any]]:
    """L1 交接卡 — 从 spawn_subagent 的完整结果 dict 提取 读/写 拆分 + 终态 + sid + 原任务。

    取舍 (与 task()/orchestrate() 出块规则一致):
      - 成功 且 无 读/写 细节 → None (正常收尾, 主代理拿 output 即可, 不出块, 零回归);
      - 失败 (成功=False) → 一定出卡 (哪怕 读/写 为空, 也告知"卡在哪个态 + 去哪查流水");
      - 成功 但 带 读/写 细节 → 出卡 (部分完成交接)。
    task_text: 主代理派给子代理的原始任务描述 (锚点抽取 — 保用户原话,
      对标 Hermes H10; 截 300 字, 空则省略, 零回归)。
    永不抛。
    """
    if not isinstance(result, dict):
        return None
    partial = result.get("partial") or {}
    did_read = [str(p) for p in (partial.get("did_read") or []) if str(p).strip()]
    did_write = [str(p) for p in (partial.get("did_write") or []) if str(p).strip()]
    if result.get("success") and not did_read and not did_write:
        return None
    _out: Dict[str, Any] = {
        "state": result.get("state"),
        "session_id": result.get("session_id"),
        "did_read": did_read,
        "did_write": did_write,
    }
    _orig = (task_text or "").strip()
    if _orig:
        _out["original_task"] = _orig[:300]
    return _out


def _resolve_handoff_files(result: Optional[Dict[str, Any]],
                           session_metadata: Optional[Dict[str, Any]] = None
                           ) -> tuple:
    """读/写清单单一来源 —— 成功/失败路径都能拿到（2026-10-30 修复）。

    根因 (f61afd533c44 真跑): `task()` 旧实现只从 `result["partial"]` 取
    did_read/did_write，而 `partial` 只在失败/idle/suspended 路径被赋值
    (`_merged_partial is not None` 分支)。成功路径 → partial=None →
    两个清单恒为 []，主代理被告知「无任何读/写记录（止于 state=completed），
    没有可交接的实质结论」，而实际该子代理 read_file×4 + edit_file×2 全成功。

    取值优先级（高 → 低）:
      1. `result["did_read"]` / `result["did_write"]`（spawn_subagent 已解析的顶层字段）
      2. `result["partial"]` 里的同名键（失败/idle 断点，语义最新）
      3. `session_metadata["files_touched_split"]`（M6 步骤断点，成功路径的唯一来源）
      4. `session_metadata["files_touched"]` 扁平清单 → 归 did_read
         （保守: 老数据无法区分读写，绝不谎称"写过"）

    注意 partial 一旦存在就**整体优先**（含空列表）—— 那是失败当时的快照，
    不能被可能已过期的 metadata 覆盖回旧值（与 `_partial_files_split` 同口径）。
    永不抛，坏输入返回 ([], [])。
    """
    _res = result if isinstance(result, dict) else {}
    _md = session_metadata if isinstance(session_metadata, dict) else {}

    def _clean(seq) -> list:
        out = []
        if not isinstance(seq, (list, tuple)):
            return out
        for x in seq:
            s = str(x).strip() if x is not None else ""
            if s:
                out.append(s)
        return out

    # 1/2. result 顶层 > partial
    _top_r = _clean(_res.get("did_read"))
    _top_w = _clean(_res.get("did_write"))
    _part = _res.get("partial") if isinstance(_res.get("partial"), dict) else None
    _part_r = _clean(_part.get("did_read")) if _part is not None else []
    _part_w = _clean(_part.get("did_write")) if _part is not None else []

    did_read = _top_r or _part_r
    did_write = _top_w or _part_w
    if did_read or did_write:
        return did_read, did_write

    # 3. M6 步骤断点（成功路径的唯一来源）
    _split = _md.get("files_touched_split")
    if isinstance(_split, dict):
        did_read = _clean(_split.get("did_read"))
        did_write = _clean(_split.get("did_write"))
        if did_read or did_write:
            return did_read, did_write

    # 4. 扁平面清单 → 只认 did_read（不谎称写过）
    return _clean(_md.get("files_touched")), []


def _render_handoff_card(handoff: Optional[Dict[str, Any]],
                         session_id: str = "", state: str = "") -> str:
    """L1 交接卡 → <subagent_handoff> 块; handoff 为 None / 全空 → 返回 '' (不出块)。

    单一来源: task() 与 orchestrate() 都调它, 保证两处 XML 形态一致。
    """
    if not handoff:
        return ""
    did_read = [str(p) for p in (handoff.get("did_read") or []) if str(p).strip()]
    did_write = [str(p) for p in (handoff.get("did_write") or []) if str(p).strip()]
    h_state = handoff.get("state") or state
    if not (did_read or did_write or h_state):
        return ""
    dr = "\n".join(f"  <did_read>{_esc(p)}</did_read>" for p in did_read) \
        or "  <did_read/>(无读记录)"
    dw = "\n".join(f"  <did_write>{_esc(p)}</did_write>" for p in did_write) \
        or "  <did_write/>(无写记录)"
    sid = handoff.get("session_id") or session_id
    # L2 临终遗言: 有才渲染 <last_words> 节点 (LLM 浓缩或机械兜底), 没有就不出 — 零回归。
    _lw = str(handoff.get("last_words") or "").strip()
    _lw_block = (f"<last_words>\n{_esc(_lw)}\n</last_words>\n" if _lw else "")
    # 原任务锚点: 主代理派给子代理的原始任务描述 (Hermes H10 对标 — 保用户原话)。
    # 有才渲染 <original_task>, 空则不出 (零回归)。
    _orig = str(handoff.get("original_task") or "").strip()
    _orig_block = (f"<original_task>{_esc(_orig)}</original_task>\n" if _orig else "")
    # 认知交接块 (handoff v2, 2026-10-29): known/open/next 有才渲染, 空则不出。
    # 注意: 这层只是给 LLM 看的渲染视图; 权威数据在 task() 返回 dict 的 "handoff" 键,
    # 格式化器截断渲染层不会丢结构化字段。
    def _bullet(tag: str, items: Any) -> str:
        _vals = [str(x).strip() for x in (items or []) if str(x).strip()]
        if not _vals:
            return ""
        body = "\n".join(f"  - {_esc(v)}" for v in _vals)
        return f"<{tag}>\n{body}\n</{tag}>\n"

    _cog_block = (
        _bullet("known", handoff.get("known"))
        + _bullet("open", handoff.get("open"))
        + _bullet("next", handoff.get("next"))
    )
    if _cog_block:
        _cog_block = "<cognitive_handoff>\n" + _cog_block + "</cognitive_handoff>\n"
    # 2026-10-28 降级指引: state="error" (硬超时/逻辑失败) 时提示主代理可以自行
    # 批量读 did_read 里的文件续做, 不必重新派子代理再烧一次超时。
    # 实测 (XIAOLEI_SUBAGENT_TIMEOUT=45): 主代理拿到 partial(rounds=0) 后不会降级,
    # 连派 3 个子代理全超时白烧 ~170s。"急需结果请自行批量读"此前只挂在
    # llm_unavailable_suspended 分支的 error 文案里, 硬超时的 handoff 没有。
    # scope: 只对 error 出; completed/idle_timeout/空 handoff 不出 (守卫锁死)。
    _hint_block = ""
    if h_state == "error":
        _hint_block = (
            "<fallback_hint>\n"
            "该子代理已终止。若急需其结论：直接自行 read_file / execute_shell "
            "批量读取上方 <did_read> 列出的文件继续，不必重新派子代理（重派大概率"
            "再次超时）；稍后需要时可凭 session_id 重派或 -c 续接。\n"
            "</fallback_hint>\n"
        )
    return (
        f"\n<subagent_handoff state=\"{_esc(h_state)}\" session_id=\"{_esc(sid)}\">\n"
        f"{_orig_block}"
        f"<did_read>\n{dr}\n</did_read>\n"
        f"<did_write>\n{dw}\n</did_write>\n"
        f"{_cog_block}"
        f"{_lw_block}"
        f"{_hint_block}"
        f"</subagent_handoff>\n"
    )


_MAX_SUBAGENT_ROUNDS = 50  # 子代理最大执行轮次（2026-11-18 方案 A: 15→50；原 ponytail 10→15）

# P0-3: 子代理超时单一来源 — 内层 run_react 的执行预算, 外层 tool_handler 跟随(+收尾余量)。
# 原 bug: 内层 300s vs 外层 900s 两层语义冲突, 内层先掐断外层形同虚设。
# XIAOLEI_SUBAGENT_TIMEOUT: 真实场景可覆盖预算(秒)。
# 2026-10-20 300 → 600 (deerflow 实测): 一个"分析 29MB 项目"的 explore 子代理,
# 300s 内只够跑 10~12 次工具往返 (实测每次 20-25s, 含 429 退避), 连一个完整
# ReAct 轮都跑不完 → 4/4 子代理全超时, partial 全空。600s 约合 24 次往返,
# 才够"列目录 + 读入口 + 读模块 + 读前端"这个量级。
# 注意: 这个时钟从**拿到并发槽位之后**才起走 (orchestrate_subagents 里
# `async with semaphore:` 之后才调 spawn_subagent), 排队等待不吃预算。
# 用途: 真实 LLM 场景用 XIAOLEI_SUBAGENT_TIMEOUT=1 快速触发 hard-timeout
#       (须同时 XIAOLEI_SUBAGENT_STALL_MS=0 走回滚固定墙, 否则只是软预算)。
# 2026-10-22: 600 → 900。mini4 实测: 分析型子代理 2 轮并行读完 26 个文件就用掉
# 600s(每轮 1 次带 26 份正文的 LLM 调用, Agnes 侧 250~300s), 第 3 轮(写文件)
# 必然被掐死 → write_file 永远 0 次。900s 才够"读 → 写 → 自检"三轮。
# ⚠️ 2026-11-15 (P1) 语义变更: 下面这个数字**不再砍人** —— 它只是喂 ReAct
# "60% 时强推先写交付物" 的软预算; 真正判死由 `_wait_subagent_liveness` 按
# 进度决定（见下方 P1 段）。别再把新逻辑写回 `wait_for(总时长)`。
_SUBAGENT_TIMEOUT = int(os.environ.get("XIAOLEI_SUBAGENT_TIMEOUT", "900") or 900)
_SUBAGENT_TIMEOUT_MARGIN = 60  # 外层比内层多的收尾余量
_SUBAGENT_IDLE_TIMEOUT = 60    # 子代理空闲看门狗: 距上次活动(LLM回复/工具结果/phase推进/mailbox)超过此秒数 → idle timeout 掐断

# ── P1 (2026-11-15): 子代理按「进度」判生死, 不再固定总时长硬砍 ─────────────
# 旧行为: `asyncio.wait_for(run_react, timeout=_SUBAGENT_TIMEOUT)` —— 900s（或调用方
# 传的 timeout）一到就砍, **哪怕它一直在读文件 / 写文件**。用户现场原话:
# 「他执行超时然后就判定任务错误，他没有看执行进度就判失败，确实离谱」。
# Hermes 没有墙钟总时长, 只按进度判生死（agent 里 ACTIVE/IN_TOOL 两级空闲窗口）。
# 这里对齐成同一套语义:
#   · XIAOLEI_SUBAGENT_STALL_MS       无产出窗口, 默认 450s（对齐 Hermes 值）;
#   · XIAOLEI_SUBAGENT_TOOL_STALL_MS  工具在飞窗口, 默认 1200s（工具自己可能
#                                     正跑满 600s 预算, 不能被 450s 误杀）;
#   · XIAOLEI_SUBAGENT_STALL_MS_CAP   绝对总时长上限, 默认 3600s（防真挂死烧额度）;
#   · XIAOLEI_SUBAGENT_STALL_MS<=0    → 回滚旧固定墙行为（整条链路可回退）。
# 「有产出」= react_core `_touch_agent_activity`: LLM 成功回复 / 工具批成功 /
# 工具批起跑 / mailbox 消息到达。数据源是 spawn 传进去的 `activity_ref` /
# `busy_ref`（单元素 list）, 与 orchestrator 的 `last_activity_ref` 同一语义。
_DEFAULT_SUBAGENT_STALL = 450.0
_DEFAULT_SUBAGENT_TOOL_STALL = 1200.0
_DEFAULT_SUBAGENT_STALL_CAP = 3600.0


def _subagent_stall_ms() -> float:
    """子代理「无产出」窗口（秒）。<=0 = 关闭进度判生死（回滚固定墙）。"""
    try:
        return float(os.environ.get("XIAOLEI_SUBAGENT_STALL_MS",
                                    str(_DEFAULT_SUBAGENT_STALL)))
    except (TypeError, ValueError):
        return _DEFAULT_SUBAGENT_STALL


def _subagent_tool_stall_ms() -> float:
    """子代理「工具在飞」窗口（秒）。工具自己可能跑满 600s，窗口必须更宽。"""
    try:
        return float(os.environ.get("XIAOLEI_SUBAGENT_TOOL_STALL_MS",
                                    str(_DEFAULT_SUBAGENT_TOOL_STALL)))
    except (TypeError, ValueError):
        return _DEFAULT_SUBAGENT_TOOL_STALL


def _subagent_stall_cap() -> float:
    """子代理绝对总时长上限（秒）。<=0 = 不封顶。"""
    try:
        return float(os.environ.get("XIAOLEI_SUBAGENT_STALL_MS_CAP",
                                    str(_DEFAULT_SUBAGENT_STALL_CAP)))
    except (TypeError, ValueError):
        return _DEFAULT_SUBAGENT_STALL_CAP


def _subagent_wall_cap() -> float:
    """子代理这轮**最多能跑多久**（判死上限，秒）—— 外层兜底绳的唯一依据。

    2026-11-15 (P1): `timeout` 参数已降级为软预算（只喂收尾提示），真正判死是
    `_wait_subagent_liveness`。于是 `task`/`orchestrate` 的**外层**兜底绳不能再拿
    软预算当数字（否则外层会按 600s 把还在产出的子代理砍掉，等于换个位置重犯旧 bug）。
      · 进度模式（默认）→ 绝对上限 STALL_MS_CAP（默认 3600s）；
      · 回滚模式（STALL_MS<=0）→ 旧的固定墙 _SUBAGENT_TIMEOUT。
    运行期读 env（不在 import 期冻结），测试 monkeypatch 也生效。
    """
    if _subagent_stall_ms() > 0:
        _cap = _subagent_stall_cap()
        if _cap > 0:
            return float(_cap)
        # 进度模式但用户关掉绝对上限 → 无法给上界, 用旧墙兜底(至少不让外层先到点)
        return float(_SUBAGENT_TIMEOUT)
    return float(_SUBAGENT_TIMEOUT)


async def _wait_subagent_liveness(
    task,
    *,
    start: float,
    label: str,
    activity_ref=None,
    busy_ref=None,
) -> str:
    """按进度等待子代理（对齐 Hermes「看进度不看总时长」）。

    返回:
      · "ok"    — 任务自己返回了（成功/失败都算正常返回，由调用方判）;
      · "stall" — 连续空闲超窗口 → 判挂死（调用方 cancel + 报「无产出」）;
      · "cap"   — 撞绝对总时长上限 → 判挂死（调用方 cancel + 报「撞上限」）。

    `activity_ref` / `busy_ref` 都是单元素 list（monotonic 时间戳；`busy_ref[0]=0`
    表示当前没有工具在飞）。取不到 → 退化为纯绝对上限（进程内 fake/旧路径安全）。
    """
    _idle_win = _subagent_stall_ms()
    _tool_win = _subagent_tool_stall_ms()
    _cap = _subagent_stall_cap()
    _poll = 2.0
    while True:
        if task.done():
            return "ok"
        _now = time.monotonic()
        if _cap > 0 and (_now - start) >= _cap:
            logger.warning(
                "Subagent [%s] 撞绝对总时长上限 %.0fs（stall=%.0fs）→ 判挂死",
                label, _cap, _idle_win,
            )
            return "cap"
        _last = None
        try:
            if activity_ref is not None and activity_ref[0] > 0:
                _last = float(activity_ref[0])
        except Exception:
            _last = None
        if _last is not None:
            _idle = _now - _last
            _busy = False
            try:
                _busy = bool(busy_ref is not None and busy_ref[0] > 0)
            except Exception:
                _busy = False
            _win = _tool_win if _busy else _idle_win
            if _win > 0 and _idle > _win:
                logger.warning(
                    "Subagent [%s] stall 看门狗命中: 连续 %.0fs 无产出"
                    "（%s窗口 %.0fs）→ 判挂死",
                    label, _idle, "工具在飞" if _busy else "空闲", _win,
                )
                return "stall"
        await asyncio.sleep(_poll)


# 2026-10-22 dive: 后台扇出上限 (同一主会话 live 后台子代理数)。
# 现场: 主代理 + 2 个 dive 内层 + 3 个 deerflow 子代理共享 ~7 RPM, 19:02–19:16
# 429 风暴; 其中一个还是"等待子代理"空转 300s。上限 2 = 一次分析最多两路
# 并行 (chapter1-6 / chapter7-11), 第三路先 wait_agent 收割再派。
# XIAOLEI_MAX_BACKGROUND_SUBAGENTS 可调, 0 = 不限制。
try:
    _MAX_BACKGROUND_PER_PARENT = max(
        0, int(os.environ.get("XIAOLEI_MAX_BACKGROUND_SUBAGENTS", "2") or 2)
    )
except ValueError:
    _MAX_BACKGROUND_PER_PARENT = 2

# M10: 超长结果 summary-as-message — 单一来源阈值 (字符), 对齐 OpenCode
# agent.go:535-703: 超长子代理结果不整段塞主上下文 — 全文落 messages 表,
# 上下文只留前缀摘要 + 持久化引用 (旧法 types._save_session 的 result[:5000]
# 一砍了之, 细节即丢; 现在全文在库, 摘要在场, 两边都不丢)。
_RESULT_SUMMARY_THRESHOLD = 5000  # 超过即触发 summary-as-message
_RESULT_SUMMARY_HEAD = 2000       # 上下文侧保留的正文前缀字数

# 方案⑦-2 边界补齐: 期望文件清单"扩展名白名单"单一来源 (原 5 处字面量散点,
# 加后缀要改 5 处易漏)。补齐配置文件后缀 .yaml/.yml/.toml — 此前只认
# py|md|txt|json|csv|html|log, "短任务(≤50字不调AI)+配置文件"组合会漏。
# 后果仅是"少查一个文件"(检查变松)而非误杀, 补齐只让检查更全。
_EXPECTED_FILE_EXTS = "py|md|txt|json|csv|html|log|yaml|yml|toml"


# ════════════════════════════════════════════════════════════════
# 方案⑦-2: LLM 文件清单提取 — 正则提取的增强通道 (双通道并集思想)
# 根因: 正则解析 LLM 自然语言 task 文本, LLM 换个说法就漏抓期望路径。
# LLM 通道: 问"任务要求写出哪些文件 / 必须读哪些文件", 返回 JSON 列表。
# 触发: 仅 task > 50 字 (短 task 正则足够, 省 LLM 调用)。
# 降级: LLM 失败/超时/无 router → 返回 ([], []) (调用方回退纯正则, 不回归)。
# ════════════════════════════════════════════════════════════════
_LLM_EXTRACT_PROMPT = (
    "分析下面的任务描述，列出:\n"
    "1. 任务要求 Agent 写出/创建/保存哪些文件 (完整路径, 相对路径也要写出来)。\n"
    "2. 任务要求 Agent 必须先读取/分析/查看哪些文件 (完整路径)。\n"
    "注意: 只列任务里**明确点名**的文件。任务说的是'某目录下所有 X 文件'时不要逐个展开"
    "(目录下有多少文件你并不知道), 该目录可以整体写进 read, 或直接留空。\n"
    '只返回 JSON: {"write": [路径列表], "read": [路径列表]}, 没有则返回空列表。不要解释。\n\n'
    "任务: "
)

# L2 临终遗言 — 子代理失败/部分完成时, 让 LLM 把散落的"已完成/已探明/剩余/坑"
# 浓缩成一句主代理可直接接上的话。机械优先: 拿不到 LLM (无 router / 超时 / 异常)
# 就回退 _mechanical_last_words 的机械日志, 绝不阻塞、绝不让 LLM 失败拖垮收尾。
_LLM_LAST_WORDS_PROMPT = (
    "一个子代理没做完它的任务。下面给你它的任务描述、终态、报错、已读/已写文件、"
    "以及它执行到一半时说的最后几句话。请用中文写一段 150 字以内的『交接备忘』, "
    "帮主代理无缝接上: (1) 已经完成了什么、探明了什么结论; "
    "(2) 还剩下什么没做; (3) 已踩过/要避开的坑; (4) 下一步该从哪接手。"
    "只输出备忘正文本身, 不要客套、不要复述原任务。\n\n"
    "任务: "
)


def _mechanical_last_words(handoff: Dict[str, Any]) -> str:
    """L2 机械兜底 — 无 LLM 时生成一句主代理可读的『临终遗言』。

    零 LLM 成本, 诚实: 只陈述 原任务锚点 + 读/写 已记录什么 + 终态 + 去哪查完整流水,
    不臆测子代理'本来要干嘛'。原任务锚点对齐 Hermes H10 — 即使 读/写 全空也保住
    用户原始请求, 主代理接盘时知道"本来要干啥"。"""
    did_read = [str(p) for p in (handoff.get("did_read") or []) if str(p).strip()]
    did_write = [str(p) for p in (handoff.get("did_write") or []) if str(p).strip()]
    state = handoff.get("state") or "error"
    sid = handoff.get("session_id") or ""
    rd = ", ".join(did_read[-5:]) if did_read else "无"
    wt = ", ".join(did_write[-5:]) if did_write else "无"
    _orig = str(handoff.get("original_task") or "").strip()
    _orig_part = f"原任务 [{_orig[:120]}]\n" if _orig else ""
    tail = (f"完整探查流水用 read_agent_history(session_id=\"{sid}\") 回查, "
            f"别凭此从头重做。" if sid else "没有会话 id 可回查。")
    return (f"子代理止于 state={state}: {_orig_part}已读 [{rd}] 已写 [{wt}]。"
            f"主代理应接续未完成部分, 复用上方读/写, 不要重做已探明的文件。{tail}")


# ───────────────────────────────────────────────────────────────────────────
# L2.5 认知交接块 (handoff v2) — 2026-10-29 用户拍板 P0
#
# 12:21 事故 (3dc8de08 + 1b31047c) 复盘: 主代理拿到的失败信息是「行为账本」
# (读了哪些文件/止于哪个态), 不是「认知状态」(知道了什么/结论到哪/还差什么)。
# 于是主代理只有两条路: ① 失败一次重新派 (从头烧 712s) ② 拿到东西后自己重读
# 13 份 (烧两遍)。缺的是"像接同事班一样接着脑子干"。
#
# 本块由子代理收尾轮生成: known=已确认结论, open=未竟部分, next=建议下一步。
# LLM 浓缩优先 (auto/full), 拿不到 LLM → 机械兜底 (零臆测, 只陈述事实)。
# 结构化字段随 task() 返回 dict 一起出 —— XML 只是它的渲染层, 格式化器怎么截都不丢。
# ───────────────────────────────────────────────────────────────────────────

_HANDOFF_MODES = ("auto", "full", "off")


def _handoff_mode() -> str:
    """认知交接块门控 — 单一来源 (勿在别处各自读 env)。

    auto (默认): 失败必出, 成功也出 (成功但无读写细节时由调用方短路, 零回归)
    full        : 一律生成 (含 LLM 浓缩)
    off         : 回滚老行为, 只出 XML 交接卡, 不生成认知块
    非法值 → auto。
    """
    raw = str(os.environ.get("XIAOLEI_HANDOFF_MODE", "") or "").strip().lower()
    return raw if raw in _HANDOFF_MODES else "auto"


_HANDOFF_V2_PROMPT = (
    "你是子代理的『收尾交接人』。下面给你它接到的任务、终态、报错、已读/已写文件、"
    "以及它执行过程中的最后输出。请把它脑子里的状态提炼成 JSON, 让主代理能"
    "**直接接着干**, 而不是从头重做:\n"
    '{"known": ["已确认的事实/结论(每条带出处: 文件:xxx §节 或 工具轮次)"],'
    ' "open": ["没做完的部分/卡在哪"],'
    ' "next": ["建议主代理直接做的下一步"]}\n'
    "硬约束: 只写有依据的内容, 不许臆测；known 最多 8 条, open/next 各最多 5 条；"
    "每条不超过 120 字；只输出 JSON 本身, 不要解释、不要 ``` 围栏。\n\n"
)


def _mechanical_handoff_v2(state: str, session_id: str,
                           did_read: List[str], did_write: List[str],
                           task_text: str, error: str) -> Dict[str, Any]:
    """机械兜底认知块 — 零 LLM、零臆测, 只陈述账本里的事实。

    红线: 绝不臆造结论, 也绝不把 state 翻成 completed (完成门/证据门照跑)。
    """
    known: List[str] = []
    if did_read:
        head = ", ".join(did_read[:5]) + ("…" if len(did_read) > 5 else "")
        known.append(f"已读 {len(did_read)} 份文件(完整清单见 did_read 字段): {head}")
    if did_write:
        head = ", ".join(did_write[:5]) + ("…" if len(did_write) > 5 else "")
        known.append(f"已写 {len(did_write)} 份文件: {head}")
    if not known:
        known.append(f"无任何读/写记录(止于 state={state}), 没有可交接的实质结论。")

    open_items: List[str] = []
    _task = (task_text or "").strip()
    if _task:
        open_items.append(f"原任务未竟: {_task[:160]}")
    if error:
        open_items.append(f"中断原因: {str(error)[:200]}")

    next_steps: List[str] = []
    if did_read:
        next_steps.append(
            "直接基于 did_read 清单继续, 不要从头重读; 只按缺口定点补读。"
            f"需要完整流水查 read_agent_history(session_id=\"{session_id}\")。"
        )
    elif session_id:
        next_steps.append(
            f"没有可复用的读记录; 需要过程细节查 read_agent_history(session_id=\"{session_id}\")。"
        )
    else:
        next_steps.append("无会话 id 可回查; 只能按原任务自行重做 (非重派)。")

    return {
        "state": state,
        "session_id": session_id,
        "did_read": list(did_read),
        "did_write": list(did_write),
        "known": known,
        "open": open_items,
        "next": next_steps,
        "origin": "mechanical",
    }


async def _llm_handoff_v2(handoff: Dict[str, Any], task_text: str = "",
                          error: str = "", output: str = "") -> Optional[Dict[str, Any]]:
    """LLM 通道: 把子代理的账本 + 最后输出浓缩成 {known, open, next}。

    失败/超时/无 router/JSON 解析失败 → None (调用方回退机械兜底)。
    永不抛。只喂事实, 不追加任何凭据类信息。
    """
    if not handoff:
        return None
    did_read = [str(p) for p in (handoff.get("did_read") or []) if str(p).strip()]
    did_write = [str(p) for p in (handoff.get("did_write") or []) if str(p).strip()]
    _blocks = [
        _HANDOFF_V2_PROMPT,
        f"终态: {handoff.get('state') or 'error'} (session={handoff.get('session_id') or ''})",
        f"已读文件: {', '.join(did_read) or '无'}",
        f"已写文件: {', '.join(did_write) or '无'}",
    ]
    _task = (task_text or "").strip()
    if _task:
        _blocks.insert(1, f"原任务描述: {_task[:300]}")
    if error:
        _blocks.append(f"报错: {str(error)[:400]}")
    if output:
        _blocks.append(f"子代理最后的输出: {str(output)[:1500]}")
    try:
        from core.engine.llm_backend import get_llm_router
        router = get_llm_router()
        if not router or not router.is_available():
            return None
        resp = await asyncio.wait_for(
            router.chat(
                [{"role": "user", "content": "\n".join(_blocks)}],
                temperature=0,
                max_tokens=700,
            ),
            timeout=20.0,
        )
        _raw = str(resp).strip() if resp else ""
        if not _raw:
            return None
        _m = re.search(r"\{.*\}", _raw, re.DOTALL)
        _data = json.loads(_m.group(0) if _m else _raw)
        if not isinstance(_data, dict):
            return None

        def _lst(key: str) -> List[str]:
            _v = _data.get(key) or []
            if isinstance(_v, str):
                _v = [_v]
            return [str(x).strip()[:200] for x in _v if str(x).strip()][:8]

        _out = {"known": _lst("known"), "open": _lst("open"), "next": _lst("next")}
        if not (_out["known"] or _out["open"] or _out["next"]):
            return None
        return _out
    except Exception:
        return None


def _build_handoff_v2(state: str, session_id: str,
                      did_read: Optional[List[str]] = None,
                      did_write: Optional[List[str]] = None,
                      task_text: str = "", error: str = "",
                      known: Optional[List[str]] = None,
                      open: Optional[List[str]] = None,
                      next: Optional[List[str]] = None,
                      mechanical: bool = True) -> Optional[Dict[str, Any]]:
    """组装认知交接块 (handoff v2); off 模式 → None (回滚路径)。

    mechanical=True 或 known/open/next 全空 → 机械兜底 (零臆测)。
    调用方 (task()) 把返回值原样放进返回 dict 的 "handoff" 键,
    XML 渲染只是它的一个视图。
    """
    if _handoff_mode() == "off":
        return None
    _dr = [str(p) for p in (did_read or []) if str(p).strip()]
    _dw = [str(p) for p in (did_write or []) if str(p).strip()]
    if mechanical or not (known or open or next):
        return _mechanical_handoff_v2(state, session_id, _dr, _dw, task_text, error)
    return {
        "state": state,
        "session_id": session_id,
        "did_read": _dr,
        "did_write": _dw,
        "known": [str(x)[:300] for x in (known or []) if str(x).strip()],
        "open": [str(x)[:300] for x in (open or []) if str(x).strip()],
        "next": [str(x)[:300] for x in (next or []) if str(x).strip()],
        "origin": "llm",
    }


def _mechanical_file_digest(path: str, max_defs: int = 12,
                            max_head: int = 4) -> tuple:
    """单文件机械摘要 —— 返回 (摘要文本, 总行数)。

    2026-10-28: 旧实现一律取"前 15 行"。对代码文件那 15 行基本是 license /
    import / docstring, 主代理拿不到任何结构信息。改为:
      · 小文件 (≤40 行) → 全文
      · 代码文件 → 头部 4 行 + **顶层定义骨架 (带行号)**, 最多 12 条
      · 没有可识别定义 (文档/数据) → 前 15 行
    纯读文件, 零 LLM; 异常由调用方兜底。
    """
    import re as _re
    with open(path, encoding="utf-8", errors="replace") as f:
        text = f.read()
    lines = text.splitlines()
    n = len(lines)
    if n <= 40:
        return "\n".join(lines), n

    # 顶层定义: py def/class, js function/class, go func/type, rust fn/struct,
    # 以及 js/ts 的 `const foo = (...) =>` 箭头函数。
    _def_re = _re.compile(
        r"^\s{0,4}(?:export\s+|pub\s+|async\s+|static\s+)*"
        r"(?:def|class|function|func|fn|struct|interface|type|impl)\s+([A-Za-z_]\w*)"
    )
    _arrow_re = _re.compile(
        r"^\s{0,4}(?:export\s+)?const\s+([A-Za-z_]\w*)\s*=\s*(?:async\s*)?\("
    )
    defs = []
    for i, ln in enumerate(lines, 1):
        if _def_re.match(ln) or _arrow_re.match(ln):
            defs.append(f"  L{i}: {ln.strip()[:110]}")
            if len(defs) >= max_defs:
                break
    head = "\n".join(lines[:max_head])
    if not defs:
        return "\n".join(lines[:15]), n
    body = f"{head}\n  … 结构骨架（共 {n} 行，前 {len(defs)} 个顶层定义）:\n" \
           + "\n".join(defs)
    return body, n


def _mechanical_subagent_fallback_summary(
    session: Any,
    task_description: str,
    error: str,
) -> str:
    """2026-10-27 根治: 子代理 LLM 超时/异常时, 基于已读文件机械汇总。

    真实现场 (69229af4 现场): LLM 不可用时子代理硬超时 (900s), partial 只有
    "读过的文件列表", 主代理拿不到任何分析结论 → 被迫自己从头读 7 个文件。
    机械汇总用零 LLM 成本把"它读了什么文件、文件多大、各模块路径"结构化输出,
    主代理可直接用这些事实下结论, 不必重新读。

    返回字符串: 空串 = 无已读文件 (无素材可汇总, 调用方退回原行为)。
    永不抛。
    """
    try:
        _files = list((session.metadata or {}).get("files_touched") or [])
        _files = [str(p) for p in _files if str(p).strip()]
        if not _files:
            return ""
        # 只取**真文件** (非目录), 按路径排序让输出稳定
        import os as _os
        _real_files = sorted(
            p for p in dict.fromkeys(_files) if _os.path.isfile(_os.path.expanduser(p))
        )
        if not _real_files:
            return ""
        _cap = 40  # 单文件取前 40 行, 20 个文件上限
        lines = [
            f"## 子代理已读文件（机械汇总，LLM 不可用时由 harness 生成，非子代理结论）",
            f"任务: {str(task_description or '')[:200]}",
            f"原因: {str(error or '')[:200]}",
            "",
        ]
        for _p in _real_files[:_cap]:
            try:
                _body, _n_lines = _mechanical_file_digest(_os.path.expanduser(_p))
                _rel = _p.replace("/Volumes/应用及项目扩展/小雷版agent/", "")
                _label = "全文" if _n_lines <= 40 else "头部 + 结构骨架"
                lines.append(f"### {_rel} ({_n_lines} 行，{_label})")
                lines.append(_body)
                lines.append("")
            except Exception:
                lines.append(f"### {_p} (读取失败)")
                lines.append("")
        if len(_real_files) > _cap:
            lines.append(f"… 还有 {len(_real_files) - _cap} 个已读文件未展示")
        lines.append(
            "\n注：以上由 harness 机械抓取，非子代理结论。主代理可据此下结论，"
            "如需深入某文件请自行 read_file，不必重做全部已读文件。"
        )
        return "\n".join(lines)
    except Exception:
        return ""


async def _llm_last_words(handoff: Dict[str, Any],
                          task_text: str = "", error: str = "",
                          output: str = "") -> Optional[str]:
    """L2 LLM 通道 — 把 读/写 拆分 + 终态 + 报错 + 最后输出 浓缩成一句交接备忘。

    失败/超时/无 router → 返回 None (调用方回退 _mechanical_last_words)。
    永不抛。prompt 里只喂事实 (读/写/终态/报错), 不喂敏感凭据 — 子代理结果文本
    本身可能含密钥, 这里不额外追加 env/key, 保持最小暴露面。"""
    if not handoff:
        return None
    did_read = [str(p) for p in (handoff.get("did_read") or []) if str(p).strip()]
    did_write = [str(p) for p in (handoff.get("did_write") or []) if str(p).strip()]
    state = handoff.get("state") or "error"
    sid = handoff.get("session_id") or ""
    _blocks = [
        _LLM_LAST_WORDS_PROMPT,
        f"终态: {state} (session={sid})",
        f"已读文件: {', '.join(did_read) or '无'}",
        f"已写文件: {', '.join(did_write) or '无'}",
    ]
    if error:
        _blocks.append(f"报错: {str(error)[:400]}")
    if output:
        _blocks.append(f"子代理最后的输出: {str(output)[:1000]}")
    _task_hint = (task_text or "").strip()
    if _task_hint:
        _blocks.insert(1, f"原任务描述: {_task_hint[:300]}")
    _brief = "\n".join(_blocks)
    try:
        from core.engine.llm_backend import get_llm_router
        router = get_llm_router()
        if not router or not router.is_available():
            return None
        resp = await asyncio.wait_for(
            router.chat(
                [{"role": "user", "content": _brief}],
                temperature=0,
                max_tokens=400,
            ),
            timeout=15.0,
        )
        text = str(resp).strip() if resp else ""
        return text[:800] if text else None
    except Exception:
        return None


async def _llm_extract_expected_files(task_text: str) -> tuple:
    """LLM 通道: 从 task 文本提取期望写文件 / 期望读文件清单。

    返回 (write_paths, read_paths) — 均为 expanduser 后的绝对路径列表。
    失败/超时/无 router/短 task → 返回 ([], []) (调用方回退纯正则)。
    收尾守卫 (sync 调用方) 用 asyncio.run(_llm_extract_expected_files(task)) 桥接;
    短 task / LLM 未命中时 0 次 router 调用, asyncio.run 开销可忽略。
    """
    if not task_text or len(task_text.strip()) <= 50:
        return [], []
    try:
        from core.engine.llm_backend import get_llm_router
        router = get_llm_router()
        if not router or not router.is_available():
            return [], []
        resp = await asyncio.wait_for(
            router.chat(
                [{"role": "user", "content": _LLM_EXTRACT_PROMPT + task_text[:2000]}],
                temperature=0,
                max_tokens=500,
            ),
            timeout=10.0,
        )
        _raw = str(resp).strip() if resp else ""
        # 容忍 LLM 输出 JSON 前后带 ``` 围栏或说明文字: 抠第一个 {...} 块
        _m = re.search(r"\{.*\}", _raw, re.DOTALL)
        _data = json.loads(_m.group(0) if _m else _raw) if _raw else {}
        _writes = [os.path.expanduser(str(p).strip()) for p in _data.get("write", []) if p]
        _reads = [os.path.expanduser(str(p).strip()) for p in _data.get("read", []) if p]
        return _writes, _reads
    except Exception:
        return [], []


def _materializable_report_text(text) -> str:
    """子代理返回的正文能否直接当交付物落盘？能则返回正文, 否则空串。

    判据（保守, 宁可判死也不写垃圾文件）:
      - ≥150 字（1 句话糊弄不算交付物）
      - 不是告警/占位文本（`⚠️` 开头、`请求过于频繁`、`[LLM_MOCK]`）
      - 不是原始 LLM JSON chunk

    背景 (2026-10-22 mini2/mini3): 子代理读完 12 个文件、写出 3.6k 字报告正文,
    但从不调用 write_file → 判"未返回有效结果" → 主代理只能重做。正文是真的产出,
    让 harness 代存一次即可, 比让用户拿不到报告诚实。
    """
    t = str(text or "").strip()
    if len(t) < 150:
        return ""
    for _bad in ("⚠️", "请求过于频繁", "[LLM_MOCK]"):
        if t.startswith(_bad):
            return ""
    if t.startswith("{") and '"choices"' in t[:200]:
        return ""
    return t


def _readonly_delivery_note(disallowed, task_text: str):
    """只读 agent + 任务要求"把结果写到 <path>" → (交付方式说明, 期望路径列表)。

    2026-10-22 mini6: 主代理把"分析 + 用 write_file 写到 /tmp/x.md"整包派给
    `explore`，而 explore 的 disallowed 里就有 write_file。它会读完 10 个文件、在
    正文里写"write_file 被禁用, 请主代理落盘"，然后被系统侧两道门（stall 强推写盘 /
    P0-3 续轮）继续逼着写 → 只能重读同一批文件 → Layer 6a 判"5 次相同调用"硬杀，
    或硬超时 900s；主代理最后自己重做一遍（整场 1492s）。

    这里不改 profile 权限（explore 只读是设计），只把"怎么写"说清楚：
    正文返回完整内容，落盘由 harness 代笔（spawn 的 `deliverable_materialized`）。
    无冲突（能写 / 任务不要求文件）→ 返回 ("", [])，调用方什么都不加。
    """
    try:
        if "write_file" not in (disallowed or []):
            return "", []
        _paths = _extract_expected_files(task_text or "")
        if not _paths:
            return "", []
        note = (
            "\n## 交付方式（重要）\n"
            f"你这一型 agent **不能写文件**（write_file 已禁用），而任务要求把结果写到 "
            f"{', '.join(_paths[:3])}。\n"
            "因此：把**完整内容**作为最终回复正文返回（Markdown，带具体路径/函数名等证据），"
            "系统会自动代你落盘到该路径。\n"
            "不要在正文里写「无法写入/请主代理落盘」之类的免责声明，也不要为了重试写盘"
            "去反复读同一批文件。\n"
        )
        return note, _paths
    except Exception:
        return "", []


def _extract_expected_files(text: str) -> List[str]:
    paths = set()
    _q = "['\"]"
    _nq = "[^'\"]"
    for m in re.finditer(
        "write_file" + _nq + "*?path\\s*[=:]\\s*" + _q + "(" + _nq + "+)" + _q,
        text, re.IGNORECASE
    ):
        paths.add(os.path.expanduser(m.group(1).strip()))
    for m in re.finditer(
        r"write_file[^。\n]{0,80}(?:写入|创建|生成|到)\s*['\"]?((?:~\/|\/)[^\s'\"\)\]\}]+\.\w+)",
        text, re.IGNORECASE
    ):
        paths.add(os.path.expanduser(m.group(1).strip()))
    # ponytail: bare filenames or full paths after "写入/创建/生成/到"
    # 裸文件名(如 "hello_test.html")相对 CWD，expanduser 后与 L378 的
    # os.path.exists(os.path.expanduser(p)) 校验口径一致，避免"在 ~/Desktop
    # 创建 x.html"被抠成相对路径而误判缺失。
    for m in re.finditer(
        r"(?:写入|创建|生成|到)\s+([\w~/\-]+\.\w{2,6})",
        text, re.IGNORECASE
    ):
        paths.add(os.path.expanduser(m.group(1)))
    # "在 <dir> 创建 <file>" — 目录前缀与文件名关联, 避免裸名相对 CWD 误判缺失
    for m in re.finditer(
        r"在\s+([\w~/\-]+(?:/[\w~.\-]+)*)\s+(?:创建|写入|生成|保存)\s+([\w.\-]+\.\w{2,6})",
        text, re.IGNORECASE
    ):
        paths.add(os.path.expanduser(m.group(1) + "/" + m.group(2)))
    return list(paths)


# ── "写入 / 交付目标" 识别 (2026-10-31, 05e7ee0fe8df 现场) ──────────────────
# 现场: task 第一行「输出文件路径：/Users/Admin/Desktop/八数码游戏.html」,
# 子代理写出 69s、交付物已落盘, 却被判 "读取不完整: 未读 1 个 (…八数码游戏.html)"。
# 根因是 LLM 增强通道把这一行也列进了 read, 而 `_task_names_path` 只看
# "basename 在 task 里出现过" → 输出路径被升级成硬性读清单。
# 所以"这个路径是不是产出物"必须有单一来源: 下面两个正则 + `_task_write_targets`。
# 口径与 `_extract_expected_reads` 内部一致 (同一份动词表 / 同一份路径 token 正则),
# 不要各写一份 —— 否则两条通道会各排各的。
_WRITE_KW_RE = re.compile(
    r"写入|写到|写成|写进|写为|写一个|写个|写一份|编写|改写|"
    r"保存为|保存成|保存到|保存至|另存为|存为|存成|"
    r"输出到|输出至|输出成|输出为|输出文件|输出路径|输出文件名|"
    r"导出到|落盘到|生成在|生成到|整理成|汇总为|汇总成|"
    r"交付到|交付至|产物路径|产出到|产出文件|落地到|"
    r"write\s+to|save\s+(?:it\s+)?(?:to|as)|output\s+(?:to|file|path)",
    re.IGNORECASE)

# 读取动词: 只用来在 `_task_write_targets` 里**切断写入语境**
# ("读取 a.md，写入 b.md，再读取 c.md" 中 c.md 不是写入目标)。
_READ_KW_RE = re.compile(r"读取|分析|查看|列出|读满|读一遍|读全部|全部读取|提取")

# 2026-11-04 读完整性误杀修正: "不可逐行读"的输入类型 (二进制打包/二进制/压缩包)。
# 现场: CocosCreator 3.8.8 分析, task 点名的必读清单里有 app.asar (802MB Electron asar 包)。
# analyze/explore 子代理工具面**没有 execute_shell** (types.py 禁了), 没法定位 asar 内部
# 逐行读; 旧守卫把"没读 app.asar"判成 fail → 一份完整报告被驳回, state=error (47a8061ad376)。
# 这类输入本质不是 read_file 能读的"文本文件", 子代理靠目录探查/strings/grep 线索已足够,
# 不该硬要"字面读完"。豁免口径: 基名扩展名命中下列任一 → 该路径不进"未读"驳回。
_NONREADLINE_EXTS = {
    "asar", "zip", "gz", "tgz", "tar", "bz2", "xz", "7z", "rar",
    "bin", "dylib", "so", "a", "o", "obj", "dat", "bundle",
    "png", "jpg", "jpeg", "gif", "webp", "icns", "ico",
    "pdf", "woff", "woff2", "ttf", "otf", "mp4", "mp3", "m4a",
}

def _is_nonreadline_input(path: str) -> bool:
    """该路径是否是"不可逐行读"的输入 (二进制/压缩包/媒体)。

    读完整性守卫的豁免判据: 命中扩展名表 → 子代理**没法定位逐行读**,
    不算缺失 (只算"已覆盖的探索线索"), 不驳回。基名口径, 大小写不敏感。
    判据: 扩展名 (最后一段 "." 切分) ∈ 表, 或 整个基名 (无扩展名, 如
    app.asar / foo.unpacked) ∈ 表。
    """
    _base = os.path.basename(str(path or "")).lower()
    if not _base:
        return False
    _ext = _base.rsplit(".", 1)[-1] if "." in _base else ""
    return _ext in _NONREADLINE_EXTS or _base in _NONREADLINE_EXTS


def _drop_nonreadline_inputs(paths: List[str]) -> List[str]:
    """从期望读清单里剔除不可逐行读的输入 (收尾门禁的豁免出口)。

    放在 `_missing_reads_from` 入口统一收口: 正则/LLM 任何通道混进来的
    asar/zip/bin/png 等都不进"未读"驳回, 避免"读不了就被判死"的误杀。
    文本类 (py/md/json/txt…) 原样保留, 不误放。
    """
    if not paths:
        return []
    return [p for p in paths if not _is_nonreadline_input(p)]


# 写入/读取动词交替切分器 (保留分隔符, 便于判断每段属于哪种语境)
_CUE_SPLIT_RE = re.compile(
    r"(" + _WRITE_KW_RE.pattern + r"|" + _READ_KW_RE.pattern + r")",
    re.IGNORECASE)

# 路径 token: 绝对路径 / 相对路径 / 裸文件名 (含中文文件名), 必须带已知扩展名。
# （与 `_extract_expected_reads` 里的 `_path_tok` 是同一份, 只是提到模块级复用）
_PATH_TOKEN_RE = re.compile(
    r"(?:~|/[\w.\-]+|[\w.\-]*?/)[^\s,，;；。、]*\.(?:" + _EXPECTED_FILE_EXTS + r")"
    r"|" + re.escape("~") + r"\S*\.(?:" + _EXPECTED_FILE_EXTS + r")"
    r"|\b[\w.\u4e00-\u9fff\-]+\.(?:" + _EXPECTED_FILE_EXTS + r")\b"
)


def _task_write_targets(text: str) -> set:
    """task 文本里被指定为**写入 / 交付目标**的文件基名集合 (小写)。

    只看"写入动词之后"出现的路径 token —— "读取 a.md，汇总写入 b.md" 里
    a.md 不是写入目标、b.md 是。返回基名而非全路径: 本门禁全链路
    (`_task_names_path` / `_missing_reads_from` / shell 读证据) 都是基名口径。

    用途: 这些路径**永远不进硬性读清单** —— 它们是产出物, 不是输入。
    """
    bases: set = set()
    if not text:
        return bases
    for _ln in str(text).splitlines():
        # 按"写入/读取"动词交替切段: 只有紧跟**写入动词**的那一段里的路径才算出物。
        # "读取 a.md，写入 b.md，再读取 c.md" → 只有 b.md 是交付物, c.md 仍是输入。
        _parts = _CUE_SPLIT_RE.split(_ln)
        _in_write = False
        for _i in range(1, len(_parts), 2):
            _cue = _parts[_i]
            _body = _parts[_i + 1] if _i + 1 < len(_parts) else ""
            _in_write = bool(_WRITE_KW_RE.fullmatch(_cue.strip()))
            if not _in_write:
                continue
            for _m in _PATH_TOKEN_RE.finditer(_body):
                _p = _m.group(0).strip().rstrip(",;，。、")
                if not re.search(r"\.(?:" + _EXPECTED_FILE_EXTS + r")$", _p):
                    continue
                _base = os.path.basename(_p).strip().lower()
                if _base:
                    bases.add(_base)
    return bases


def _drop_write_targets(paths: List[str], text: str) -> List[str]:
    """从期望读清单里剔除 task 指定为写入/交付目标的路径 (收尾门禁最后一道过滤)。

    放在最后一道而不是只改某个通道: 正则通道 / LLM 通道 / 未来新增通道
    都可能把产出物混进来, 出口统一收口才不会再漏。
    """
    if not paths:
        return []
    _write = _task_write_targets(text)
    if not _write:
        return list(paths)
    return [p for p in paths
            if os.path.basename(str(p).strip()).lower() not in _write]


def _extract_expected_reads(text: str) -> List[str]:
    """P0-2C: 从 task 中解析"要求读取"的文件清单（仅显式枚举文件时有效）。

    匹配 read_file 目标路径（参数式 或 "读取/分析/查看 <path>" 枚举式）。
    不枚举文件 → 返回空列表，收尾守卫跳过不误伤。
    """
    paths = set()
    _q = "['\\\"]"
    _nq = "[^'\\\"]"
    for m in re.finditer(
        "read_file" + _nq + "*?path\\s*[=:]\\s*" + _q + "(" + _nq + "+)" + _q,
        text, re.IGNORECASE
    ):
        paths.add(os.path.expanduser(m.group(1).strip()))
    # 枚举式: 含"读取/分析/查看/列出"的句子里，抽取"像文件路径"的 token（含扩展名）。
    # P0-2C 加固(2026-09-17): 全角/中文文件名、顿号/空格连列、跨行清单、"a~b"范围展开；
    # 写入侧目标路径剔除（"汇总后写入 X" 不算必读）。
    # 2026-10-31: 路径 token 正则与写入动词表提到模块级（`_PATH_TOKEN_RE` /
    # `_WRITE_KW_RE`），与 `_task_write_targets` 共用一份 —— 两条通道口径必须一致。
    _path_tok = _PATH_TOKEN_RE
    _range_tok = re.compile(
        r"([\w.\~/\-]*?)(\d+)\.((?:" + _EXPECTED_FILE_EXTS + r"))\s*[~～\-]\s*"
        r"([\w.\~/\-]*?)(\d+)\.((?:" + _EXPECTED_FILE_EXTS + r"))",
        re.IGNORECASE,
    )
    _read_kw = _READ_KW_RE
    # 2026-10-22 扩充: 只认"写入/写到/保存为"时, "把分析**写成** /tmp/out.md"
    # 这类写法漏拆 → 交付物路径被当成"必读文件", 子代理必然"未读 1 个"被驳回
    # (mini5 gateway 任务的同族误判)。补全常见落盘动词, 宁可多排一个也不误伤。
    # 2026-10-31: 动词表已补"输出文件/输出路径/交付到/产物路径" —— 覆盖
    # 05e7ee0fe8df 现场那行「输出文件路径：…」(旧表只有"输出到/输出至/输出成/输出为",
    # 一个都不匹配 → 正则通道放过它、LLM 通道又把它当读捞回来, 两处口径现在一致)。
    _write_kw = _WRITE_KW_RE
    _write_target = re.compile(r"\S+\.(?:" + _EXPECTED_FILE_EXTS + ")")

    # 行级合并: 关键词行后紧跟的纯文件清单行（无关键词）并入当前段，
    # 否则"读满以下报告：\nround1.md\nround2.md"跨行漏取（解析率测试 I 样例实测漏配）。
    _lines = text.splitlines()
    _segments, _pending = [], []
    for _ln in _lines:
        if _read_kw.search(_ln):
            _segments.append(" ".join(_pending + [_ln]))
            _pending = []
        elif _ln.strip():
            _pending.append(_ln.strip())
    if _pending and _segments:
        _segments[-1] = _segments[-1] + " " + " ".join(_pending)

    _write_targets = set()
    for _seg in _segments:
        _w = _write_kw.split(_seg)
        _read_part, _write_part = _w[0], " ".join(_w[1:])
        for _wp in _write_target.findall(_write_part):
            _write_targets.add(os.path.expanduser(_wp.strip().rstrip(",;，。")))
        for _pm in _path_tok.finditer(_read_part):
            _p = _pm.group(0).strip().rstrip(",;，。、")
            if _p and re.search(r"\.(?:" + _EXPECTED_FILE_EXTS + r")$", _p):
                paths.add(os.path.expanduser(_p))
        for _rm in _range_tok.finditer(_read_part):
            _prefix, _n1, _ext1 = _rm.group(1), int(_rm.group(2)), _rm.group(3)
            _n2, _ext2 = int(_rm.group(5)), _rm.group(6)
            # 两端扩展名一致才展开（a1.md ~ a5.md），否则 "a1.py ~ b2.md" 不误炸
            if _ext1.lower() != _ext2.lower():
                continue
            if 0 < _n1 <= _n2 and (_n2 - _n1) <= 50:  # 防爆炸：最多展开 50 个
                # 用第一个端点的前缀（通常含目录），round1.md ~ round15.md → 补全 2..14
                for _i in range(_n1, _n2 + 1):
                    paths.add(os.path.expanduser("{}{}.".format(_prefix, _i) + _ext1))
    paths -= _write_targets
    # 2026-09-20 审计: 排除通配符/glob 模式 (如 packages/*/*/package.json) —
    # glob 永远不等于一次实际 read_file 调用, 留在期望清单里必造成"读取不完整"误驳回。
    paths = {x for x in paths if not any(c in x for c in "*?{}[]")}
    # 2026-10-09 误杀修正: 已存在的目录不进"期望文件"清单。
    # "读取 core/ cli/ 两个目录" 会被旧 _path_tok 把目录 token 抓成期望文件 →
    # 4f422ad7951d 里 "未读 2 个 (core, cli)" 误驳回。目录不是 read_file 目标。
    paths = {x for x in paths if not os.path.isdir(os.path.expanduser(x))}
    return sorted(paths)


_SHELL_READ_VERBS = ("cat", "head", "tail", "less", "more", "sed", "grep", "rg", "awk", "bat")


def _shell_read_evidence(tool_results: List[Dict[str, Any]]) -> set:
    """成功的 execute_shell 命令里"实际读过的文件"基名集合 (小写)。

    读取完整性守卫的证据源之一: 子代理常用 `head -60 AGENTS.md` / `cat` / `grep` 代替
    read_file, 旧实现只认 read_file 的 ground truth → 大量误驳回 (2026-09-20 审计:
    deepseek-harness 分析里 7 个子代理全被误判"读取不完整")。
    只认读取型动词 + 命令参数里出现的完整文件 token (不整串 substring 匹配, 防"写到 X"误算)。
    """
    bases: set = set()
    for _tr in (tool_results or []):
        if not _tr.get("success"):
            continue
        _tc = _tr.get("tool_call", {})
        if _tc.get("name") != "execute_shell":
            continue
        _ap = _tc.get("arguments", {})
        if isinstance(_ap, str):
            try:
                _ap = json.loads(_ap)
            except Exception:
                _ap = {}
        _cmd = str(_ap.get("command", ""))
        if not _cmd:
            continue
        for _part in re.split(r"&&|\|\||;", _cmd):
            _part = _part.strip()
            if not _part:
                continue
            _toks = _part.split()
            if _toks[0] not in _SHELL_READ_VERBS:
                continue
            for _arg in _toks[1:]:
                _arg = _arg.strip("\"'")
                if len(_arg) >= 3 and re.search(r"\.(?:py|md|txt|json|csv|log|html)$", _arg):
                    bases.add(os.path.basename(_arg).lower())
    return bases


def _missing_reads_from(expected_reads: List[str],
                        tool_results: List[Dict[str, Any]]) -> List[str]:
    """给定期望清单, 用同一套证据算"实际未读"的文件 (读取完整性判定核心)。

    ground truth: 成功的 read_file (路径精确 / 基名命中) + shell 读取证据 (基名命中)
      + search_files 命中证据 (子代理用 search_files 探索代替逐个 read_file,
      期望文件出现在其命中结果里视为已覆盖 — 2026-10-09 误杀修正 80c228b64b28)。
    两者都未命中才算 "未读"。

    2026-10-22 抽出: 期望清单现在是"正则 ∪ task 点名的 LLM 路径"合并集,
    缺失判定必须用同一份证据 -- 旧实现在 LLM 通道只认 read_file, 用 shell
    `head/cat` 读过的文件照样算"未读", 又是一层误判。
    """
    if not expected_reads:
        return []
    # 2026-11-04: 不可逐行读输入 (asar/zip/bin…) 不进'未读'驳回 — 子代理没 shell 解包,
    # 它们靠目录探查/线索文件已覆盖, 硬要读完必误杀 (47a8061ad376 现场)。
    expected_reads = _drop_nonreadline_inputs(expected_reads)
    _read_paths = set()
    _search_hits = set()  # 基名小写 — search_files 命中即算"看到过该文件"
    for _tr in (tool_results or []):
        if not _tr.get("success"):
            continue
        _tc = _tr.get("tool_call", {})
        if _tc.get("name") == "read_file":
            _ap = _tc.get("arguments", {})
            if isinstance(_ap, str):
                try:
                    _ap = json.loads(_ap)
                except Exception:
                    _ap = {}
            _p = _ap.get("path", "") if isinstance(_ap, dict) else ""
            if _p:
                _read_paths.add(os.path.expanduser(str(_p)))
        elif _tc.get("name") == "search_files":
            # search_files 的结果是命中文件路径清单 (或含路径的文本)
            _res = _tr.get("result") or _tc.get("result") or ""
            if isinstance(_res, (list, tuple)):
                for _item in _res:
                    _s = str(_item)
                    _mb = re.search(r"[\w.\-~/]+$", _s)
                    if _mb:
                        _search_hits.add(os.path.basename(_mb.group(0)).lower())
            elif isinstance(_res, str) and _res:
                for _mtok in re.finditer(r"[\w.\-~/]+/\S+\.(?:\w+)", _res):
                    _search_hits.add(os.path.basename(_mtok.group(0)).lower())
    _read_basenames = {os.path.basename(_rp).lower() for _rp in _read_paths}
    _shell_bases = _shell_read_evidence(tool_results)
    _missing = []
    for _p in expected_reads:
        _exp = os.path.expanduser(_p)
        _base = os.path.basename(_p).lower()
        if _exp in _read_paths or _base in _read_basenames or _base in _shell_bases or _base in _search_hits:
            continue
        _missing.append(_p)
    return _missing


def _missing_expected_reads(task_description: str, tool_results: List[Dict[str, Any]]) -> List[str]:
    """正则通道的缺失判定 (P0-2C 守卫; 兼容旧调用/测试的单一来源入口)。"""
    return _missing_reads_from(_extract_expected_reads(task_description), tool_results)


# ── 读取完整性容忍线 (2026-10-22, mini5 复盘) ──────────────────────────────
# 现场: task 只说 "分析 gateway 目录下 py 文件", LLM 增强通道把目录**递归展开**
# 成 24 个路径 (含 auth/ routers/ 子目录); 子代理读了 12 个顶层文件、交付物也
# 已落盘, 仍被判 "读取不完整" → 主代理只能自己重做一遍。
# 规则:
#   ① LLM 通道展开出来、task 文本里**没点名**的路径只算"建议" — 不进硬性清单,
#      只打日志 (目录展开 ≠ 任务要求逐个读);
#   ② 硬性清单 (正则命中 + task 点名的 LLM 路径) 覆盖 ≥80% 也放行, 只告警 —
#      少量漏读不该否定已落盘的交付物; 覆盖 <80% 仍驳回 (16 份报告只读 1 份那种)。
_READ_COVERAGE_MIN_RATIO = 0.8
_READ_COVERAGE_RATIO_MIN_EXPECTED = 5


def _claim_without_evidence(answer: str, written_paths, tool_results) -> Optional[str]:
    """正文声称「自检过/验证过」, 但交付物从未被回读或运行过 → 返回事实陈述; None = 没问题。

    2026-10-31 现场 (074336_general 八数码): 子代理只调了 write_file + update_goal,
    正文却写「自检结论 / 验证过的关键点: `document.getElementById('board')` …均存在」,
    交付物从头到尾没 read_file、没 execute —— 它写的内容自己当然"知道", 但账本里
    查不到任何验证动作。旧链路靠"读取完整性"旁路兜底, 用户看到的是"文件明明写好了
    却 ✗ 未完成"。

    判定口径**不另立**: 声称识别走 verify_claim(单源), 交付物是否被观察过走
    react_core._check_deliverable_verified(单源)。本函数只负责拼一句人话 +
    给 spawn 一个"已交付·缺自检"的标记。
    """
    try:
        from core.multi_agent_v2.agents.verify_claim import claims_verification
        from core.multi_agent_v2.agents.react_core import _check_deliverable_verified
    except Exception:      # 门禁不能把子代理流程搞崩
        return None
    _files = [os.path.expanduser(str(p)) for p in (written_paths or []) if p]
    if not _files or not claims_verification(answer or ""):
        return None

    class _ObservedCtx:      # _check_deliverable_verified 只需 tool_results
        pass

    _ctx = _ObservedCtx()
    _ctx.tool_results = list(tool_results or [])
    _unobserved = [p for p in _files if not _check_deliverable_verified(_ctx, p)]
    if not _unobserved:
        return None
    _head = _unobserved[0]
    _more = f" 等 {len(_unobserved)} 个" if len(_unobserved) > 1 else ""
    return (
        f"自检声称无证据: 正文说「自检/验证过」, 但 {_head}{_more} 从未 read_file 回读、"
        f"也没运行过 —— 文件已落盘, 可这句『验证过』在账本里查不到。"
        f"请真的读回或跑一遍再声称; 主代理可据此自行复核。"
    )


def _claim_gap_classify(answer: str, written_paths, tool_results):
    """把"自称验证过但账本无证据"归一成 (gap_message, is_hard_claim)。

    gap_message=None → 没问题。is_hard_claim 仅在 gap_message 非 None 时有意义:
      True  = 硬声称("测试/验证 通过"、"all tests pass")无证据 → 真谎报, 应驳回;
      False = 软自称("自检结论"/"确认包含"/"验证过的关键点")无证据 → 交付物已在盘上,
              落 delivered_unverified 让主代理复核即可, 不驳回
              (避免"文件明明在桌面却 ✗ 终止"的假失败; 记录自述"新会话应走 completed 而非 error")。
    """
    _gap = _claim_without_evidence(answer, written_paths, tool_results)
    if not _gap:
        return (None, False)
    try:
        from core.multi_agent_v2.agents.verify_claim import claims_suite_verification
        _hard = bool(claims_suite_verification(answer or ""))
    except Exception:
        _hard = False
    return (_gap, _hard)


def _task_names_path(task_text: str, path: str) -> bool:
    """task 文本里是否**字面点名**了这个文件 (basename, 大小写不敏感)。

    "分析 gateway 目录下 py 文件" 不含任何文件名 → LLM 展开的 24 个路径都不算硬性;
    "读取 a.py 和 b.py" 含 basename → 硬性。目录不是 read_file 目标, 不参与点名
    (目录展开由上面 ① 兜住)。
    """
    _base = os.path.basename(str(path or "").rstrip("/")).strip().lower()
    if not _base or "." not in _base:
        return False
    _text = str(task_text or "").lower()
    if _base in _text:
        return True
    # 中文/长名文件名被 LLM 加了目录前缀时, 退一步认"扩展名前的裸名"(≥4 字符, 防误配)
    _stem = _base.rsplit(".", 1)[0]
    return len(_stem) >= 4 and _stem in _text


def _partition_llm_reads(task_text: str, llm_reads: List[str],
                         regex_reads: List[str]) -> tuple:
    """把 LLM 通道的读清单分成 (硬性, 建议)。

    硬性 = 正则已抓到 or task 文本点名; 其余 (LLM 替任务做的目录展开) 是建议,
    只记录不改判。返回 (hard, advisory) — 均为原始字符串。

    2026-10-31 (05e7ee0fe8df): **task 指定为写入/交付目标的路径直接丢弃**——
    既不硬性也不算建议。"输出文件路径: /x/a.html" 里的 a.html 是产出物, LLM 通道
    却把它列进 read, 再被 `_task_names_path` 按"basename 出现过"升成硬性,
    于是写出交付物的子代理被判"未读 1 个"、state=error。
    """
    _regex = {os.path.expanduser(str(p)) for p in (regex_reads or [])}
    _write_bases = _task_write_targets(task_text)
    hard: List[str] = []
    advisory: List[str] = []
    for _p in (llm_reads or []):
        _exp = os.path.expanduser(str(_p))
        if _write_bases and os.path.basename(_exp).strip().lower() in _write_bases:
            continue  # 交付物: 不是输入, 不参与读取完整性判定
        if _exp in _regex or _task_names_path(task_text, _exp):
            hard.append(str(_p))
        else:
            advisory.append(str(_p))
    return hard, advisory


def _read_coverage_verdict(expected_count: int, missing_count: int) -> str:
    """读取完整性判定: "ok"(达标) / "warn"(少量漏读, 放行但告警) / "fail"(驳回)。

    覆盖 ≥ `_READ_COVERAGE_MIN_RATIO` 且清单够长 (≥5) → warn; 其余有缺失 → fail。
    清单短 (2~4 个) 不设容忍: "读 a.py b.py" 漏一个就是真漏。
    """
    if missing_count <= 0:
        return "ok"
    if expected_count >= _READ_COVERAGE_RATIO_MIN_EXPECTED:
        _coverage = 1.0 - (missing_count / float(expected_count))
        if _coverage >= _READ_COVERAGE_MIN_RATIO:
            return "warn"
    return "fail"


# ── 读取完整性误判修正 (2026-12-15 现场 b96676a9 根因 B) ─────────────────
# 现场: 两个 explore 子代理的任务带「已知事实」交接块 + 「请你」清单, 期望清单 7 项
# (裸名 + 绝对路径同文件重复计数 + 子代理无 cwd 契约的相对路径), 子代理读 2 个并
# 产出完整可用的启动指南 → 覆盖率 2/7≈0.29 < 0.8 → 一票判 state=error → 主代理
# wait_agent 空转、会话"又死掉"。
# 两处口径修正 (verdict 函数本身不动, 既有 16 报告 / mini5 24 例锁定语义不变):
#   ① 期望清单构造: 裸名/相对路径项 (子代理无 cwd 契约, 不可定位) 降级 advisory;
#      分母按 basename 去重 (证据口径本就是 basename, 同一文件两种形态只算 1 项)。
#   ② 后果侧: 非读全类 (清单 <8 且无 每份/逐一/全部 措辞) + 已产出实质答复 →
#      漏读降级"标注放行" (success 保持 True, delivery_note 留痕供主代理决定重派),
#      对齐 2026-11-13 58ef4a58「验证器已通过 → 豁免判死, 留痕不改 state」口径。
#      读全类 (16 份报告读 1 那种) 照旧硬驳回。

_READ_ALL_HARD_MIN_EXPECTED = 8
_ANSWER_SUBSTANTIVE_MIN = 200
_ANSWER_FAIL_SELF_MARKER_RE = re.compile(
    r"^\s*(?:[⛔❌✗\-\*]\s*)?(?:任务|本次)?(?:未能|无法|不能)(?:完成|实现|执行|读取)"
    r"|^\s*(?:BLOCKED|llm_unavailable)\b",
    re.IGNORECASE | re.MULTILINE)


def _is_locatable_path(p: str) -> bool:
    """绝对 / ~ 根路径 = 可无歧定位; 裸名/相对路径依赖 cwd 契约 (子代理没有)。"""
    _p = str(p or "").strip()
    return _p.startswith("/") or _p.startswith("~")


def _dedup_expected_reads(paths) -> list:
    """期望读清单按 basename 去重 (证据口径是 basename, 分母必须一致)。

    同一文件的「裸名 + 绝对路径」两种形态各算一项 → 分母虚增、覆盖率低估
    (b96676a9: 7 项实为 5 个文件)。重复时优先保留可定位形态 (绝对/~ 根)。
    """
    _slot: Dict[str, int] = {}
    _out: List[str] = []
    for _p in (paths or []):
        _s = str(_p).strip()
        _key = os.path.basename(_s.rstrip("/")).lower() or _s
        if _key not in _slot:
            _slot[_key] = len(_out)
            _out.append(_s)
        elif _is_locatable_path(_s) and not _is_locatable_path(_out[_slot[_key]]):
            _out[_slot[_key]] = _s
    return _out


def _demote_unlocatable_reads(paths) -> tuple:
    """(硬性, 建议) — 裸名/相对路径项降级 advisory (只记日志, 不进分母)。

    子代理无 cwd 契约: `src/main/resources/application.yml` 可指向项目下任何子目录;
    任务同时给绝对形态时去重保留可定位那个, 只给裸形时不拿"没读"驳回。
    """
    _hard: List[str] = []
    _adv: List[str] = []
    for _p in (paths or []):
        (_hard if _is_locatable_path(_p) else _adv).append(_p)
    return _hard, _adv


def _answer_substantive(answer: str) -> bool:
    """答复算「实质完成」: 够长 + 开头没有失败自述。用于漏读后果降级判定。"""
    _a = str(answer or "").strip()
    if len(_a) < _ANSWER_SUBSTANTIVE_MIN:
        return False
    if _ANSWER_FAIL_SELF_MARKER_RE.search(_a[:200]):
        return False
    return True


def _is_read_all_task(task_text: str, expected_count: int) -> bool:
    """读全类: 清单 ≥8, 或 读动词 + 每份/逐一/逐个/全部/所有 措辞共现。

    读全类保留硬驳回 (2026-09-17 "16 份报告读 1" 锁定); 小清单 = "证据读取"类,
    漏读在已产出实质答复时降级标注放行 (b96676a9 现场)。
    """
    if expected_count >= _READ_ALL_HARD_MIN_EXPECTED:
        return True
    _t = str(task_text or "")
    return bool(re.search(
        r"(?:读取|读满|读一遍|读全部|分析|查看)[^。；;\n]{0,30}(?:每份|逐一|逐个|全部|所有)"
        r"|(?:每份|逐一|逐个|所有)[^。；;\n]{0,30}(?:读取|读满|读一遍|读全部|分析|查看)",
        _t))


# 编排最大并发数 (2026-10-20: 5 → 2)
# 根因: 4~5 个子代理同一瞬间各发一条 7.2k prompt → 请求堆在 provider 侧排队,
# TTFT 从 10s 膨胀到 68-69s, 撞穿首调看门狗 (deerflow 事故)。实测 4 并发里
# 两个 10-23s、两个 68-69s —— 长尾就是并发撞的。降到 2 让"同时在飞"可控,
# provider 侧不再排队; 子代理内部仍并行做工具 (read/shell), 总时长未必变长。
# env XIAOLEI_ORCH_CONCURRENCY 可调; LLM 显式传 max_concurrent 仍生效 (硬上限 5)。
_ORCH_CONCURRENCY_DEFAULT = 2


def _orch_concurrency_default() -> int:
    """默认编排并发 (env 可覆盖; 非法值回落 2)。"""
    try:
        return max(1, int(os.environ.get(
            "XIAOLEI_ORCH_CONCURRENCY", _ORCH_CONCURRENCY_DEFAULT)))
    except Exception:
        return _ORCH_CONCURRENCY_DEFAULT


_MAX_ORCH_CONCURRENCY = _orch_concurrency_default()  # 编排最大并发数


def clamp_orch_concurrency(requested, cap: int = None) -> int:
    """把编排并发夹到配置上限 — 2026-10-20 deerflow 复测后新增。

    事故: 默认并发 2 已经生效, 但模型在第二次 orchestrate 里显式传
    `max_concurrent: 5` (第一次传 4) → 4 个子代理同时起跑 → 429 风暴
    (38 分钟内 76 次 429), 默认值被架空。

    语义: 并发上限的**唯一旋钮是 env** `XIAOLEI_ORCH_CONCURRENCY` (启动时解析成
    `_MAX_ORCH_CONCURRENCY`), 不是模型心情。模型可以**调低** (传 1 做串行调试),
    但不能超过上限。内部调用方 (JS DAG / 测试) 直接调 `orchestrate_subagents`
    时仍可显式传更大值 —— 本函数只用在 LLM 工具入口。
    """
    _cap = _MAX_ORCH_CONCURRENCY if cap is None else int(cap)
    _cap = max(1, _cap)
    try:
        req = int(requested)
    except (TypeError, ValueError):
        return _cap
    if req < 1:
        return _cap
    return min(req, _cap)

# ponytail: stdout 重定向 + 有序打印队列，支持并发子代理嵌套
# P2-4: _push_stdout 返回 token, _pop_stdout 用 token 精确配对 pop (非盲 LIFO),
# 异常/CancelledError 路径 finally 保证配对, 并发各子代理不互相吞主代理输出。
import io, sys
_orig_stdout = sys.stdout  # import 期快照 — **只作最后兜底**, 见 _pop_stdout
# 2026-10-30 用户现场「一派子代理, Thinking 又跑进输入行」的根因就在下面两行之间:
# 栈空时旧实现恢复到 `_orig_stdout`(import 期 = 全屏 TUI **接管之前**的裸终端),
# 于是**第一次派完子代理, TUI 输出桥被永久卸掉** —— 之后 spinner 的 `\r` 帧、
# 主代理的 print 全都直写终端, 帧落在"当前光标行"(= 输入行), `> ` 被顶掉。
# 修法: 栈从空变非空时记住**那一刻**的流 (`_stdout_base`, 正常就是 TuiStream),
# 栈回到空时恢复到它 —— 不碰 import 期快照。
_stdout_base = None  # 外层基流 (首次 push 时的 sys.stdout)
_stdout_stack: List[tuple] = []  # [(prev_stdout, token), ...]
_stdout_buffers: Dict[int, Any] = {}  # token → 该子代理的独立 StringIO
_stdout_seq = 0
_stdout_print_queue: asyncio.Queue = asyncio.Queue()


def _tui_stream_if_active():
    """全屏 TUI 装着时返回它的输出桥, 否则 None (鸭子类型, 不 import cli/)。

    用于"栈空恢复"时的二次校正: 若基流是裸终端、但桥其实装着 (壳层在子代理
    跑动期间才 activate), 也别退回裸终端。
    """
    mod = sys.modules.get("cli.tui_bridge")
    if mod is None:
        return None
    try:
        if not mod.is_active():
            return None
        return getattr(mod, "_bridge_out", None)
    except Exception:
        return None


def _push_stdout() -> int:
    """push 当前 stdout, 切到该子代理独立 StringIO, 返回 token (供精确 pop)。"""
    global _stdout_seq, _stdout_base
    _stdout_seq += 1
    _token = _stdout_seq
    if not _stdout_stack:
        # 首次压栈: 记住真正的基流 (可能是 TUI 桥, 也可能是普通终端)
        _stdout_base = sys.stdout
    _stdout_stack.append((sys.stdout, _token))
    _buf = io.StringIO()
    _stdout_buffers[_token] = _buf
    sys.stdout = _buf
    return _token


def _pop_stdout(token: int) -> str:
    """用 token 精确 pop 该子代理层 — 并发+cancel 下不盲 LIFO 吞错层。"""
    global sys, _stdout_base
    _buf = _stdout_buffers.pop(token, None)
    # 移除本层 (按 token 精确匹配, 非盲 pop(-1))
    _kept = [(_prev, _tok) for (_prev, _tok) in _stdout_stack if _tok != token]
    _stdout_stack[:] = _kept
    # 恢复 sys.stdout: 弹回顶层 (上一层 buffer 或基流)
    if _kept:
        _prev = _kept[-1][0]
        # 上一层若还是活着的子代理 buffer 就用它; 已退场的 buffer 别回填
        sys.stdout = _stdout_buffers.get(_kept[-1][1], _prev)
    else:
        base = _stdout_base
        _stdout_base = None
        if base is None:
            base = _orig_stdout
        else:
            tui = _tui_stream_if_active()
            if tui is not None and not getattr(base, "tui_bridge", False):
                base = tui
        sys.stdout = base
    return _buf.getvalue() if _buf is not None else ""

async def _drain_print_queue() -> None:
    """按 FIFO 顺序打印队列中的所有子代理输出"""
    while not _stdout_print_queue.empty():
        captured = _stdout_print_queue.get_nowait()
        if captured.strip():
            _tag = "子代理"
            _lines = captured.splitlines()
            if len(_lines) <= 3:
                for _line in _lines:
                    print(f"  \033[2m[{_tag}]\033[0m {_line}")
            else:
                print(f"  \033[2m[{_tag}]\033[0m {_lines[0]}")
                print(f"  \033[2m[{_tag}]\033[0m \033[2m... {len(_lines)-2} lines omitted\033[0m")
                print(f"  \033[2m[{_tag}]\033[0m {_lines[-1]}")


# ════════════════════════════════════════════════════════════════
# 父代理上下文传递（全局状态，由 run_react 设置）
# ════════════════════════════════════════════════════════════════
_parent_state: Dict[str, Any] = {}


def set_parent_state(
    task_description: str = "",
    conversation_summary: str = "",
    tool_results_summary: str = "",
    artifacts_dir: str = "",
):
    """由主代理的 ReAct 循环在每轮 LLM 调用前设置
    
    子代理生成时会自动注入这些上下文，避免从零开始。
    task_description: 当前主代理的原始任务
    conversation_summary: 已执行的工具轮次摘要
    tool_results_summary: 已有工具结果的关键发现
    artifacts_dir: 父代理 artifact 目录路径，子代理可 read_file 读取
    """
    global _parent_state
    _parent_state = {
        "task": task_description,
        "conversation": conversation_summary,
        "tool_results": tool_results_summary,
        "artifacts_dir": artifacts_dir,
    }


def clear_parent_state() -> None:
    """清空父代理状态 — 顶层 run_react 结束时调用。

    压测修复(2026-09-22): _parent_state 是模块级全局, 顶层任务收尾后若不清,
    下一个任务的子代理会继承上一个任务的父上下文 (旧任务文本/旧工具结果),
    既污染子代理 LLM 输入, 又会让按文本判定的路由/去重机制误触发。
    """
    global _parent_state
    _parent_state = {}


def _fork_turns_last_n_segments(text: str, n: int) -> str:
    """方案④: 取 tool_results 摘要的最近 N 轮。

    数据形态（读 react_core.set_parent_state 调用点确认）: tool_results_summary
    是主代理 ReAct 循环设置的**逐轮纯文本摘要**，每轮一行，行首为
    '[<tool_name>]: <result>'（如 '[read_file]: ...'）。
    - 有轮次结构（含 '[xxx]:' 行首标记）→ 取最后 N 个完整轮次行；
    - 无轮次结构（整段无行首工具标记）→ 退化为按行取最后 N 段，仍不足则全量。
    N<=0 视为无效档位，退化为全量。
    """
    lines = text.split("\n")
    _turn_marker = re.compile(r"^\[\S+\]:\s")
    if any(_turn_marker.match(l) for l in lines):
        # 行首轮次标记的完整轮次（多行结果挂在同一标记行之后，直到下一个标记）
        _turns: List[str] = []
        _cur: Optional[str] = None
        for _ln in lines:
            if _turn_marker.match(_ln):
                if _cur is not None:
                    _turns.append(_cur)
                _cur = _ln
            elif _cur is not None and _ln.strip():
                _cur += "\n" + _ln
        if _cur is not None:
            _turns.append(_cur)
        return "\n".join(_turns[-n:]) if _turns else text
    # 无轮次结构 → 按非空行取最后 N 段; 行数不足 N 时全量保留
    _non_empty = [l for l in lines if l.strip()]
    return "\n".join(_non_empty[-n:]) if _non_empty else text


def _build_parent_context(fork_turns: str = FORK_TURNS_DEFAULT) -> str:
    """构建父代理上下文块 — 从 prompts/blocks/parent_context.txt 加载模板

    方案④ 档位:
      "none" — 返回空串 (不注入父上下文)
      "all"  — 现状 (task[:500] + conversation[:1000] + tool_results[:2000] + artifacts)
      "N"    — 与 all 相同, tool_results 只取最近 N 轮 (再套 _FORK_TOOL_RESULTS_CAP 上限)
    未知档位 → WARNING + 退化 all (向后兼容, 勿静默改变行为)。
    """
    gear = str(fork_turns).strip()
    if gear == "none":
        return ""
    if not (gear == "all" or gear.isdigit()):
        logger.warning(f"未知 fork_turns 档位 {fork_turns!r}, 退化为 all")
        gear = "all"
    ctx = _parent_state
    if not ctx or not any(ctx.values()):
        return ""
    _tool_results = (ctx.get("tool_results") or "")
    if gear.isdigit() and int(gear) > 0:
        _tool_results = _fork_turns_last_n_segments(_tool_results, int(gear))
    return get_builder().get_block("parent_context",
        task=(ctx.get("task") or "")[:_FORK_TASK_CAP],
        conversation=(ctx.get("conversation") or "")[:_FORK_CONVERSATION_CAP],
        tool_results=_tool_results[:_FORK_TOOL_RESULTS_CAP],
        artifacts=ctx.get("artifacts_dir", ""),
    )


# ════════════════════════════════════════════════════════════════
# M6: 子代理会话增量落盘检查点 (react_core 轮末/idle 调用)
# ════════════════════════════════════════════════════════════════

def persist_subagent_checkpoint(
    session_id: str,
    *,
    phase: Optional[str] = None,
    rounds_done: Optional[int] = None,
    steps_done: Optional[int] = None,
    state: Optional[str] = None,
    error: Optional[str] = None,
    exit_reason: str = "",
    files_touched: Optional[List[str]] = None,
    files_touched_split: Optional[Dict[str, List[str]]] = None,
) -> bool:
    """M6: 把子代理运行中的可观测进度 (phase/轮次/空闲态) 写进 SubagentSession JSON。

    best-effort: 任何异常都吞掉并返回 False — 调用点在轮末热路径上,
    落盘失败绝不能打断子代理执行。会话不在本管理器 (跨进程/测试替身) → False。

    files_touched: 步骤级断点 — 本轮已成功 read/write/edit_file 的文件路径清单
    (最近 N 条, react_core._touched_file_paths 计算)。中途掐断时供主代理续接用。
    files_touched_split: L1 交接卡 — 读/写 拆分 {"did_read": [...], "did_write": [...]}
    (react_core._touched_file_split 计算), 与 files_touched 并存 (后者是混合扁平清单,
    回归测试锁死不动; 本字段是新增, 主代理据此区分"读过的"和"写过的")。
    """
    if not session_id:
        return False
    try:
        mgr = get_session_manager()
        sess = mgr.get(session_id)
        if sess is None:
            return False
        if phase:
            sess.phase = phase
        if rounds_done is not None:
            sess.metadata["rounds_done"] = rounds_done
        # 2026-10-30: rounds_done 是"已完成的大轮"(react_depth), 只在步骤循环
        # (≤15 步) 用完 +1。子代理在一轮内烧完预算被掐时它恒为 0 —— 但实际
        # 可能已干了 6 步。steps_done 并列记录真实步数, 不改 rounds_done 语义。
        if steps_done is not None:
            sess.metadata["steps_done"] = steps_done
        if exit_reason:
            sess.metadata["last_exit_reason"] = exit_reason
        if state:
            sess.state = state
        if error:
            sess.error = error
        # 断点**追加式合并, 永不缩短** (2026-10-20 二轮, 断点被压缩擦掉的根因):
        # 上下文压缩会裁剪 ctx.tool_results, 轮末 M6 检查点据现算清单可能为空 →
        # 旧实现直接覆盖, 把步骤级断点已经写好的记录擦成 []。
        # 现场: 子代理 23:10:49 写入 2 条 → 23:14:02 被杀时读到 0 条。
        # 语义上断点就是"碰过哪些文件"(append-only), 合并没有信息损失;
        # 合并放在这里而不是各调用点, 保证任何写点都不会倒退。
        _CKPT_CAP = 30
        if files_touched is not None:
            _prev = list(sess.metadata.get("files_touched") or [])
            _merged = _prev
            for _p in files_touched:
                if _p not in _merged:
                    _merged.append(_p)
            sess.metadata["files_touched"] = _merged[-_CKPT_CAP:]
        if files_touched_split is not None:
            # L1 交接卡: 读/写 拆分 (与混合 files_touched 并存; 主代理接卡时用 split)
            _prev_split = sess.metadata.get("files_touched_split") or {}
            _new_split = {}
            for _k in ("did_read", "did_write"):
                _cur = list(_prev_split.get(_k) or [])
                for _p in (files_touched_split.get(_k) or []):
                    if _p not in _cur:
                        _cur.append(_p)
                _new_split[_k] = _cur[-_CKPT_CAP:]
            sess.metadata["files_touched_split"] = _new_split
        mgr._save_session(sess)
        return True
    except Exception as e:
        logger.debug(f"子代理检查点落盘跳过 (不影响主流程): {e}")
        return False


def _partial_files_split(session) -> Dict[str, List[str]]:
    """L1 交接卡 — 从 session.metadata 取 读/写 拆分 (did_read / did_write)。

    新会话 (M6 写点) 有 files_touched_split (react_core._touched_file_split 产出),
    直接取用; 老会话 / 未走 M6 的失败路径没有该字段 → 诚实回落到两个空列表
    (不臆测哪条是读哪条是写), 主代理仍能从 mixed files_read 看到"碰过哪些文件"。
    纯函数, 永不抛。
    """
    split = getattr(session, "metadata", None) or {}
    raw = split.get("files_touched_split")
    if isinstance(raw, dict):
        dr = [str(x) for x in (raw.get("did_read") or []) if str(x).strip()]
        dw = [str(x) for x in (raw.get("did_write") or []) if str(x).strip()]
        return {"did_read": dr, "did_write": dw}
    return {"did_read": [], "did_write": []}


# ════════════════════════════════════════════════════════════════
# 单个子代理生成
# ════════════════════════════════════════════════════════════════

async def spawn_subagent(
    task_description: str,
    profile: AgentProfile = AgentProfile.GENERAL,
    parent_id: str = "",
    model: str = "",
    parent_allowed: Optional[List[str]] = None,
    parent_disallowed: Optional[List[str]] = None,
    timeout: Optional[int] = None,
    allow_recursion: bool = False,
    user_id: str = "",        # V1-F7: 主代理 user_id (完成摘要台账归属)
    ledger_session: str = "",  # V1-F7: 主代理会话 id (摘要记到主代理会话下)
    fork_turns: str = FORK_TURNS_DEFAULT,  # 方案④: 父上下文继承档位 none/all/"N"
    cancel_key: str = "",  # M9: 取消注册表 call_key (tool_handler/executor 注入, 供外层超时合成 state/partial)
    orch: Optional[Dict[str, Any]] = None,  # 三区视图: 编排 DAG 元数据 (batch/task_id/depends_on/level...), 非编排任务传 None
    bot_context: Optional[Dict[str, Any]] = None,  # 2026-12-11 bot 间交接: {"block","policy","id","name"} — 以目标 bot 档案(soul/记忆/模型)身份接活, 非编排/非 bot 传 None
    **kwargs,
) -> Dict[str, Any]:
    """生成单个子代理并等待完成

    Args:
        task_description: 子任务描述
        profile: 代理类型
        parent_id: 父会话 ID
        model: 模型覆盖
        parent_allowed: 父代理工具白名单（用于权限派生）
        parent_disallowed: 父代理工具黑名单（用于权限派生）
        timeout: 内层执行上限覆盖(秒); None 用 _SUBAGENT_TIMEOUT
        allow_recursion: P1-3 会话级递归开关 — True 时子代理可再 spawn task/orchestrate
        fork_turns: 方案④ 父上下文档位 — "none"(不继承)/"all"(全量, 默认)/"N"(tool_results 只取最近 N 轮)
        cancel_key: M9 取消注册表 call_key — 起跑时 session 挂到该 entry, 终态释放
        orch: 三区视图编排元数据 — 非 None 时 STATE/RESULT 事件携带, 供编排协作区渲染 DAG 节点
        bot_context: 2026-12-11 bot 间交接 — 以目标 bot 档案身份接活:
            {"block": 档案注入块(soul/记忆, compose_bot_profile_block),
             "policy": {model,permission,alwaysAllow,mcpServers}(bot_execution_policy),
             "id","name"}。block 注入 full_task 头部, policy.model 在 model 缺省时生效,
            id/name 进返回 dict 供结果溯源。非 bot 派活传 None (行为零变化)。

    Returns:
        {"success": bool, "output": str, "session_id": str, "error": str}
    """
    _inner_timeout = timeout if timeout else _SUBAGENT_TIMEOUT
    sess_mgr = get_session_manager()
    session = sess_mgr.create(
        parent_id=parent_id,
        profile=profile,
        task=task_description,
    )

    # C10 (2026-11-18): 子代理 SQLite sessions upsert 退役 —— 子代理会话流水
    # 走 JSONL 账本（唯一真相源）; `~/.xiaolei/subagent_sessions/` 运行态
    # 由 session_manager._save_session 承担（上方 create() 已落 pending）。
    # 回滚 = 恢复旧块: StandardSessionDB().upsert(session.session_id, "running",
    #     parent_id=parent_id or None, meta={"task": ..., "profile": ...})

    perm = PROFILE_PERMISSIONS.get(profile, PROFILE_PERMISSIONS[AgentProfile.GENERAL])
    allowed = perm["allowed"]
    disallowed = list(perm["disallowed"] or [])
    hint = perm["system_hint"]
    _readonly_shell = bool(perm.get("readonly_shell", False))  # 2026-11-05: 受控只读 shell (analyze/explore)

    # 权限派生：合并父代理限制
    #   1. 父代理的 disallowed 列表继承给子代理
    #   2. 如果父代理有 allowed 白名单，子代理的 allowed 必须与之取交集
    if parent_disallowed:
        disallowed = list(set(disallowed + parent_disallowed))
    if parent_allowed and allowed:
        allowed = [t for t in allowed if t in parent_allowed]
    elif parent_allowed:
        allowed = list(parent_allowed)

    # 默认：子代理禁止递归生成子子代理
    # 修复 #014: 永远加 disallowed，不依赖父 allowed 链。
    # P1-3: 递归开关会话级化 — 不再读进程级 env (一开全开, 无法按任务/角色单独开),
    # 改由调用方传 allow_recursion 参数 (会话级)。子代理 is_subagent=True 时强制
    # allow_recursion=False, 除非顶层显式授权 (由顶层 run_react 调用方决定)。
    _ALLOW_RECURSIVE = bool(allow_recursion)
    if not _ALLOW_RECURSIVE:
        if "task" not in disallowed:
            disallowed.append("task")
        if "orchestrate" not in disallowed:
            disallowed.append("orchestrate")

    # 2026-12-12 (item ①) bot mcpServers → 被禁 MCP 工具名单（API 侧已按
    # session_adapter._bot_mcp_disallowed 单一口径算好）— 并入既有 disallowed_tools
    # 通道, 下方 "## 可用工具" prompt 段自动带出, 执行层 ctx 同值兜底。
    _bot_mcp_dis = [str(t).strip() for t in ((bot_context or {}).get("disallowed_mcp") or []) if str(t).strip()]
    if _bot_mcp_dis:
        disallowed = sorted(set(disallowed) | set(_bot_mcp_dis))

    # 构建子代理的完整任务 — 角色提示词 + 工具范围 + 父上下文 + 任务要求
    full_task = hint

    # 修 3 (2026-10-11): 子代理起步硬指令 — 降低 LLM 原地打转概率。
    # 此前子代理第 0 轮 LLM 常反复读第一个文件（≥5 次）不前进，
    # 撞 middlewares.py Layer 6a 循环检测硬杀，还没读到第二个文件就被断。
    # 起步指令与 Layer 6a 降级（e567cb8）形成"起步引导 + 循环软降级"双保险。
    full_task += (
        "\n\n## 起步规则（严格遵守）\n"
        "1. 第一步必须调用 read_file 读第一个目标文件，读完再读下一个，禁止反复读同一文件。\n"
        "2. 每读完一个文件立即记录要点，不要重读确认。\n"
        "3. 若任务涉及多个文件，按顺序逐一处理，不要跳来跳去。\n"
    )

    # 注入可用工具列表
    if allowed:
        full_task += (
            "\n\n## 可用工具\n"
            f"You may use：{', '.join(sorted(allowed))}。\n"
            ""
        )
    if disallowed:
        full_task += (
            f"\nDisallowed：{', '.join(sorted(disallowed))}。\n"
        )

    # 2026-10-22 mini6: 只读 agent + "把结果写到 <path>" = 结构性矛盾 —— 见
    # `_readonly_delivery_note` 的说明。这里只补一句"正文返回, 落盘由 harness 代笔"。
    _ro_note, _ro_paths = _readonly_delivery_note(disallowed, task_description)
    if _ro_note:
        full_task += _ro_note
        logger.warning(
            "Subagent [%s] (%s) 只读 agent + 要求写交付物 %s → 已改为"
            "「正文返回 + harness 代笔写盘」，避免逼写循环",
            session.session_id, profile.value, _ro_paths[:2],
        )

    # 2026-12-04 档2: 项目护照注入 —— 子代理"带地图上路"（对齐 OpenCode）。
    # 把技术栈/验收命令/目录红线/参考写法随任务一起下发，治"每次重新摸索"。
    # 失败静默、有 XIAOLEI_PROJECT_BRIEFING=0 回滚开关，绝不阻塞派活。
    try:
        import os as _pb_os
        if (_pb_os.environ.get("XIAOLEI_PROJECT_BRIEFING") or "1").strip().lower() not in ("0", "off", "false", "no"):
            from core.memory.project_briefing import get_briefing_block as _get_briefing
            _brief = _get_briefing()
            if _brief:
                full_task += "\n\n" + _brief
    except Exception as _pb_e:
        logger.debug("Subagent 项目护照注入跳过: %s", _pb_e)

    full_task += f"\n\n---\n## Task from Main Agent\n\n{task_description}"

    # 2026-12-11 bot 间交接: 以目标 bot 档案身份接活 —— 档案注入块(soul/记忆)拼进
    # full_task 头部(在任务原文之前, 让"人设"先于"任务"驱动子代理), 非 bot 派活无变化。
    _bot_block = str((bot_context or {}).get("block") or "").strip()
    if _bot_block:
        _bot_name = str((bot_context or {}).get("name") or (bot_context or {}).get("id") or "").strip()
        full_task = (
            f"## Bot 档案（此刻以「{_bot_name or '目标 bot'}」的身份接活, 按其 soul/记忆行事）\n"
            f"{_bot_block}\n" + full_task
        )
        # policy.model 在调用方未显式指定 model 时生效（bot 档案绑定的模型）
        _bot_model = str(((bot_context or {}).get("policy") or {}).get("model") or "").strip()
        if not model and _bot_model:
            model = _bot_model
            logger.info("Subagent [%s] bot 档案模型生效: %s", session.session_id, model)

    # 2026-12-12 (item ①) bot 派活规矩三条全接上 — B 的行为规矩不再只限 B 自己的 web 会话:
    # ① mcpServers → 被禁 MCP 工具名单（API 侧已用 session_adapter._bot_mcp_disallowed 算好,
    #    core 只并入既有 disallowed_tools 通道 → "## 可用工具" prompt 段自动带出）
    # ②③ permission=ask + alwaysAllow → 执行层 headless fail-safe 门（bot_policy_gate）:
    #    危险工具必须命中放行集, 未命中结构化拒绝; 非 strict（auto/full/edits）→ 门为 None, 零变化。
    # （① mcpServers 名单已在上方 recursion 块后并入 disallowed, 此处只管门。）
    _bot_policy = (bot_context or {}).get("policy") or {}
    _bot_policy_gate = None
    if bot_context and str(_bot_policy.get("permission") or "").strip().lower() == "ask":
        from core.multi_agent_v2.agents.bot_policy_gate import normalize_bot_allowlist
        _bot_policy_gate = {
            "strict": True,
            "bot": str((bot_context or {}).get("name") or (bot_context or {}).get("id") or "目标 bot"),
            "allow": normalize_bot_allowlist(_bot_policy.get("alwaysAllow") or []),
        }
        logger.info(
            "Subagent [%s] bot 派活规矩生效: permission=ask + 放行集 %d 条 (mcp 禁用 %d)",
            session.session_id, len(_bot_policy_gate["allow"]), len(_bot_mcp_dis),
        )

    logger.info(f"Subagent [{session.session_id}] ({profile.value}) 启动: {task_description[:80]}")

    session.state = "running"
    session.start_time = time.time()
    # 阶段A.2: 起跑 STATE 事件 — 子区卡片就此创建 (emit 内吞异常, 纯旁路)
    emit(EventKind.STATE, session.session_id, profile.value, task_description[:80],
         state="running", orch=orch)
    # M6: 起点检查点 — running/start_time 立即落盘。此前只在 create() 落 pending,
    # 中途崩溃则 JSON 永远停在 pending 且无起始时间; 现在 crash 后至少能看出
    # "何时起跑、跑在哪", 再由 types._reclaim_if_stale 按 TTL 回收为 interrupted。
    try:
        sess_mgr._save_session(session)
    except Exception as e:
        logger.debug(f"子代理 running 起点落盘失败 (不影响主流程): {e}")

    # M9: 统一取消注册表 — 起跑即登记 (call_key 由 tool_handler/executor 透传),
    # 终态时 release_session; 外层 wait_for / executor 兜底超时据此合成
    # 带 state + partial 的取消结果 (而非裸错误)。best-effort, 失败不阻塞。
    try:
        from .cancel_registry import register_session
        register_session(session.session_id, call_key=cancel_key,
                         handle=asyncio.current_task())
    except Exception as e:
        logger.debug(f"子代理取消注册表登记失败 (不影响主流程): {e}")

    result: Dict[str, Any] = {}  # V1-F7: 提前初始化 — 超时/异常路径下完成摘要也能安全取
    # M3: 同理提前初始化 — run_react 抛出前 output/success 从未赋值, 下方 except 的
    # `output = output or (...)` 会 UnboundLocalError 反噬, 把 _fail_partial 断点整个炸掉。
    output = ""
    success = False
    try:
        # ponytail: 移进 try 块 — _build_parent_context 的 .format() 遇到值里的 {/} 会抛异常
        parent_ctx = _build_parent_context(fork_turns)
        if parent_ctx:
            full_task += parent_ctx

        from core.multi_agent_v2.agents.react_core import run_react_guarded
        from core.multi_agent_v2.tools.tool_registry import get_tool_registry

        # ponytail: 捕获子代理输出，加前缀后集中打印，防止与主代理混叠
        _stdout_token = _push_stdout()
        logger.info("Subagent [%s] run_react 起跑 (准备阶段已用 %.1fs)",
                    session.session_id, time.time() - (session.start_time or time.time()))
        # 2026-11-15 (P1): 进度判生死的数据源 — 单元素 list, react_core 每有产出就刷
        # `_activity_ref[0]`；工具批在飞时刷 `_busy_ref[0]`，批结束置 0。
        _activity_ref: List[float] = [time.monotonic()]
        _busy_ref: List[float] = [0.0]
        _kill_reason = ""
        # P2 (2026-11-17): btw 插话旁路 — 预先初始化，确保超时/异常兜底路径
        # 也能安全引用（不翻 success，空列表表示无插话）。
        _btw_asides: list = []
        try:
            _react_task = asyncio.ensure_future(run_react_guarded(
                task_description=full_task,
                max_rounds=_MAX_SUBAGENT_ROUNDS,
                model=model,
                allowed_tools=allowed,
                disallowed_tools=disallowed,
                is_subagent=True,
                # P0-2B: 锚定原始 task_description 原文（非 full_task 拼接体），
                # 每轮 system 复注，上下文压缩后子代理任务目标不随摘要丢失
                goal_anchor=task_description,
                session_id=session.session_id,  # P2-2: 子代理会话独立分桶, 写去重不串主代理
                # 2026-10-21: 把内层超时作为"墙钟预算"交给 ReAct —— 用到 60% 时
                # 强推一次"先写交付物", 避免被砍时 write_file 还是 0 次。
                # 2026-11-15 (P1): 它只是**软预算**（触发收尾提示），不再是砍人的墙;
                # 砍人看进度（见 `_wait_subagent_liveness`）。
                max_wall_seconds=_inner_timeout,
                readonly_shell=_readonly_shell,  # 2026-11-05: 受控只读 shell 白名单
                activity_ref=_activity_ref,      # 2026-11-15 (P1): 进度判生死
                busy_ref=_busy_ref,
                # 2026-12-12 (item ①): strict bot 派活规矩门 (None = 非 strict/非 bot, 零回归)
                bot_policy_gate=_bot_policy_gate,
            ))
            if _subagent_stall_ms() > 0:
                # 有进度就续命：只有连续 N 秒无产出（或撞绝对上限）才砍。
                _kill_reason = await _wait_subagent_liveness(
                    _react_task,
                    start=time.monotonic(),
                    label=session.session_id,
                    activity_ref=_activity_ref,
                    busy_ref=_busy_ref,
                )
                if _kill_reason == "ok":
                    result = await _react_task
                else:
                    _react_task.cancel()
                    # wait 不传播子任务异常/CancelledError（区别于 await）
                    await asyncio.wait({_react_task}, timeout=10)
                    raise asyncio.TimeoutError(
                        f"子代理{'撞绝对总时长上限' if _kill_reason == 'cap' else '连续无产出'}"
                        f"（stall 看门狗判定挂死, 预算 {_inner_timeout}s）"
                    )
            else:
                # 回滚路径: XIAOLEI_SUBAGENT_STALL_MS<=0 → 旧的固定总时长墙
                result = await asyncio.wait_for(_react_task, timeout=_inner_timeout)
        finally:
            # P2-4: token 精确配对 pop, 异常/CancelledError 也保证恢复
            try:
                _captured = _pop_stdout(_stdout_token)
            except Exception:
                _captured = ""
                logger.warning("子代理 stdout 栈恢复异常，跳过")
        if _captured.strip():
            # ponytail: 入队而非即时打印，保证并行 agent 输出顺序
            _stdout_print_queue.put_nowait(_captured)

        # 2026-10-26 答复可读性: 子代理回给主代理的正文也走答复卡
        # (结论/产物/验证/没做)。模型原文仍在 result["answer"]，卡拿不到就回退原文。
        output = result.get("answer_display") or result.get("answer", "")
        success = result.get("success", False)
        error = result.get("error", "")

        # P2 (2026-11-17): btw 插话旁路 — 轮末 drain kind="btw" 消息，
        # 附 <btw_asides> 只读块进 result/output，不翻 success、不置 interrupted。
        # btw 是"顺带看"不是"继续跑/停下"，与 interrupt 语义区分（不改变目标）。
        try:
            from core.multi_agent_v2.agents.subagent import mailbox as _mb
            _mailbox = _mb.get_mailbox(session.session_id)
            _btws = _mailbox.drain_btw()
            if _btws:
                _btw_asides = [
                    {"author": m.author_session, "content": m.content[:300]}
                    for m in _btws
                ]
                result["btw_asides"] = _btw_asides
                _btw_block = "\n<btw_asides>" + "".join(
                    f"\n  [{x['author'][:8]}] {x['content']}"
                    for x in _btw_asides
                ) + "\n</btw_asides>"
                output = output + _btw_block
        except Exception as _btw_e:
            logger.debug(f"btw drain 失败 (不影响主流程): {_btw_e}")

        # 子代理空闲看门狗 idle timeout — run_react 正常返回 (非 asyncio.TimeoutError),
        # exit_reason == "subagent_idle_timeout"。与外层 _SUBAGENT_IDLE_TIMEOUT 看门狗配对:
        # 断点已存 goal_store, 主代理可据 partial 续接; 区别于下方硬超时 (_SUBAGENT_TIMEOUT) 的 state="error"。
        if result.get("exit_reason") == "subagent_idle_timeout":
            session.state = "idle_timeout"
            session.error = "子代理 60s 无有效活动 (idle timeout)"
            session.metadata["_idle_partial"] = {
                "rounds_done": result.get("iterations", 0),
                "steps_done": session.metadata.get("steps_done") or 0,
                "error": error or "子代理 60s 无有效活动 (idle timeout)",
                "files_read": session.metadata.get("files_touched", []),
            }
            success = False
            output = output or ""
            logger.warning(f"Subagent [{session.session_id}] idle timeout: rounds={session.metadata['_idle_partial']['rounds_done']}")
        elif result.get("exit_reason") == "subagent_first_call_stall":
            # W1 (2026-10-08): 子代理首调 LLM 60s 卡死 fail-fast。run_react 已在
            # on_llm_invoke 内捕获 60s TimeoutError 并正常返回(非外层 300s 硬超时),
            # 落此结构化标记 → state=error + 主代理拿到"这是首调卡死,不是普通失败"
            # 可切批量读 fallback, 而非干烧满 300s 白烧。
            session.state = "error"
            session.error = error or "子代理首调 LLM 60s 无响应 (first-call stall)"
            session.metadata["_first_call_stall"] = {
                "rounds_done": result.get("iterations", 0),
                "error": error or "子代理首调 LLM 60s 无响应 (first-call stall)",
            }
            success = False
            output = output or ""
            logger.warning(f"Subagent [{session.session_id}] first-call stall: rounds={session.metadata['_first_call_stall']['rounds_done']}")
        elif result.get("exit_reason") == "llm_unavailable_suspended":
            # 2026-10-20 对标 OpenCode: LLM 全后端不可用 (限流/欠费/断网) 不是"子代理逻辑失败",
            # 而是可恢复的中断。react_core 已先做有界退避重试 (_await_llm_recovery),
            # 耗尽后才落此 reason。这里落 _llm_suspended partial (rounds_done/files_read),
            # 主代理可据此重派或 -c 续接, 而不是把 3 个子代理的 402 当成任务死。
            # state 用 interrupted (既有终态, types/rescan/fleet_view 均已识别) —
            # 语义是"非正常完成的中断", 而非 error (逻辑错误)。
            _susp_cause = str(result.get("llm_suspended_cause", "") or "")
            session.state = "interrupted"
            if _susp_cause == "first_call_timeout":
                # B (2026-10-20): 首调超时 ≠ 逻辑失败 — 绝大多数是 provider 慢/排队。
                # 文案明确"可重派", 且提示主代理: 急需结果时自己批量读, 不必干等。
                session.error = error or (
                    "子代理首调 LLM 超时（provider 慢/排队）→ 已挂起，可重派；"
                    "主代理急需结果请自行批量读"
                )
            else:
                session.error = (
                    error
                    or "LLM 服务暂不可用（所有后端均失败：限流/欠费/超时），子代理已挂起"
                )
            session.metadata["_llm_suspended"] = {
                "rounds_done": result.get("iterations", 0),
                "error": session.error,
                "exit_reason": "llm_unavailable_suspended",
                "cause": _susp_cause,
                "budget_s": result.get("first_call_budget", 0.0),
                "files_read": session.metadata.get("files_touched", []),
                "resumable": True,
            }
            success = False
            output = output or ""
            # 2026-10-27: LLM 挂起 + 已读文件 → 机械汇总兜底 (同硬超时路径)。
            # 主代理拿到的 output 是"它读了什么、各模块路径、各文件前 15 行",
            # 而非空串。标记 mechanical_fallback, 主代理据此判断可信度。
            if not output.strip():
                _mech_susp = _mechanical_subagent_fallback_summary(session, task_description, session.error)
                if _mech_susp:
                    output = _mech_susp
                    session.metadata["mechanical_fallback"] = True
                    logger.info(
                        f"Subagent [{session.session_id}] LLM 挂起 → 机械汇总兜底 "
                        f"({len(_mech_susp)} 字符, files_touched={len(session.metadata.get('files_touched') or [])})"
                    )
            logger.warning(
                f"Subagent [{session.session_id}] LLM 不可用/超时 → 挂起 (非逻辑失败): "
                f"cause={_susp_cause or 'backends_exhausted'} "
                f"rounds={session.metadata['_llm_suspended']['rounds_done']} "
                f"files_read={len(session.metadata['_llm_suspended']['files_read'])}"
            )
        elif str(result.get("exit_reason", "")).startswith("middleware_kill"):
            # 2026-10-09 根治 (a959612b / 4a2ce411 循环检测硬杀): 同文件循环守卫
            # (middlewares Layer 6a) 硬杀是 run_react 正常返回 (非抛异常), 旧代码只有
            # idle/stall 两个 exit_reason 分支写 partial, middleware_kill_* 走不进任何
            # partial 分支 → 主代理拿不到断点。循环检测杀的会话其实已落 M6 checkpoint
            # (files_touched/rounds_done/last_exit_reason), 在此组装 partial 接回。
            _mk_reason = str(result.get("exit_reason", ""))
            session.state = "error"
            session.error = error or f"子代理被循环检测强制停止 ({_mk_reason})"
            session.metadata["_fail_partial"] = {
                "rounds_done": session.metadata.get("rounds_done")
                                or (result.get("iterations") or 0),
                "steps_done": session.metadata.get("steps_done") or 0,
                "error": session.error,
                "files_read": session.metadata.get("files_touched", []),
                "exit_reason": _mk_reason,
            }
            success = False
            output = output or ""
            logger.warning(
                f"Subagent [{session.session_id}] {_mk_reason} 硬杀, "
                f"保留 partial rounds={session.metadata['_fail_partial']['rounds_done']} "
                f"files_read={len(session.metadata['_fail_partial']['files_read'])}"
            )
        elif success and output:
            session.state = "completed"
            session.result = output
            # P1-4: 产出校验改用工具调用 ground truth (非 LLM 文本正则)。
            # 旧法(_extract_expected_files 正则解析 LLM 文本)会被 LLM 换个说法就漏检;
            # 而子代理真正调用过且成功的 write_file 在 result["tool_results"] 里是 ground truth。
            # 新逻辑:
            #   1. 优先用 tool_results 里真实成功过的 write_file 作为"实际产出了什么"。
            #   2. _extract_expected_files 降级为期望清单来源之一, 与实际 write_file 取差集:
            #      期望里有、实际 write_file 没成功过的 → 才判"产出缺失"。
            #   3. 两者都空 → 跳过校验(不误伤)。
            _written_paths = set()
            for _tr in (result.get("tool_results") or []):
                if not _tr.get("success"):
                    continue
                _tc = _tr.get("tool_call", {})
                if _tc.get("name") in ("write_file", "execute_python"):
                    _ap = _tc.get("arguments", {})
                    if isinstance(_ap, str):
                        try:
                            import json as _json
                            _ap = _json.loads(_ap)
                        except Exception:
                            _ap = {}
                    _p = _ap.get("path", "") if isinstance(_ap, dict) else ""
                    if _p:
                        _written_paths.add(os.path.expanduser(str(_p)))
            # 方案⑦-2: 双通道 — 正则主通道 + LLM 增强通道取并集。
            # 正则抓引导词式 ("写入/创建/生成/到"), LLM 抓自然语言漏网;
            # LLM 失败 → 纯正则 (降级不阻塞)。本调用点在 async spawn_subagent 内, 直接 await。
            _expected = set(_extract_expected_files(task_description))
            if len(task_description.strip()) > 50:
                _llm_w, _ = await _llm_extract_expected_files(task_description)
                _expected.update(_llm_w)
            _expected = sorted(_expected)
            # 2026-11-13 (58ef4a58 现场): 验证器通过 = 交付完成的 ground truth。
            # 子代理若真跑通过了验证器 (pytest 全绿 / 批改.sh 通过 / verify.sh 绿),
            # 产出文件缺失**不判死** — 旧实现把"没 write_file 预期文件"一律 state=error,
            # 误杀了"做完了、验证器全绿、只是没调 write_file"的验证型任务
            # (52d54f3a7d1f: 04 题 pytest 全绿, 但没 write_file 任何文件 → 被 L1894
            #  判 error → 主代理闭口等子代理却等不到"完成" → 整个会话静默死)。
            # 判据复用 verify_claim.latest_verification 的改动后通过口径 (单一来源):
            # 有 verdict=pass 的验证器记录 (且晚于最后一次写文件) → 豁免产出校验。
            _subagent_verifier_passed = False
            try:
                from core.multi_agent_v2.agents.verify_claim import latest_verification
                _lv = latest_verification(result.get("tool_results") or [])
                _subagent_verifier_passed = bool(
                    _lv and _lv.get("verdict") == "pass"
                    and _lv.get("idx", -1) > -1)
            except Exception:
                _subagent_verifier_passed = False

            if _expected:
                # 期望里有、但实际 write_file 没成功过的, 且文件确实不存在 → 缺失
                _missing = [
                    p for p in _expected
                    if os.path.expanduser(p) not in _written_paths
                    and not os.path.exists(os.path.expanduser(p))
                ]
                if _missing:
                    # 2026-10-22: 子代理把分析写成了**正文**却没落盘 (mini2/mini3 实测:
                    # 3656~3684 字报告躺在 answer 里, write_file 0 次, 最后被判"未返回
                    # 有效结果") → 由 spawn 用它的正文代笔下盘。
                    # 内容仍是子代理自己的产出, 只有"保存"这一步由 harness 完成; 如实
                    # 标记 metadata.deliverable_materialized, 不伪装成子代理调过 write_file。
                    _mtxt = _materializable_report_text(output)
                    _mtarget = _missing[0]
                    if _mtxt:
                        try:
                            _mpath = os.path.expanduser(_mtarget)
                            _mdir = os.path.dirname(_mpath)
                            if _mdir:
                                os.makedirs(_mdir, exist_ok=True)
                            with open(_mpath, "w", encoding="utf-8") as _mf:
                                _mf.write(_mtxt)
                            _written_paths.add(os.path.expanduser(_mtarget))
                            session.metadata["deliverable_materialized"] = {
                                "path": _mpath,
                                "chars": len(_mtxt),
                                "reason": "子代理只给了正文, 未调用 write_file",
                            }
                            logger.warning(
                                f"Subagent [{session.session_id}] 交付物缺失 → 用子代理正文"
                                f"代笔下盘 ({len(_mtxt)} 字): {_mpath}")
                        except Exception as _we:
                            logger.warning(f"代笔下盘失败 {_mtarget}: {_we}")
                    _still_missing = [
                        p for p in _missing
                        if os.path.expanduser(p) not in _written_paths
                        and not os.path.exists(os.path.expanduser(p))
                    ]
                    if _still_missing:
                        if _subagent_verifier_passed:
                            # 2026-11-13: 验证器已通过 (pytest 全绿 / 批改通过) → 任务
                            # 实质完成, 产出文件缺失只是"没单独 write_file", 不判死。
                            # 保留 success=True, 留痕标记但不改 state。
                            session.metadata["deliverable_missing_but_verified"] = _still_missing
                            logger.warning(
                                f"Subagent [{session.session_id}] 产出文件缺失 {', '.join(_still_missing)}"
                                f" 但验证器已通过 → 豁免判死 (58ef4a58 口径)")
                        else:
                            logger.warning(f"Subagent [{session.session_id}] 任务成功但产出文件缺失(未成功 write_file): {_still_missing}")
                            success = False
                            error = f"预期产出文件未创建(子代理未成功调用 write_file): {', '.join(_still_missing)}"
                            session.state = "error"
                            session.error = error
            # P0-2C: 读取完整性守卫 — task 显式枚举了"要读的文件清单"时，
            # 校验子代理实际 read_file 过的文件覆盖清单。不枚举则跳过（不误伤）。
            # 复用主代理 complete_rejected 思想：目标没做完就驳回，而不是
            # "读了 1 份就 complete"（2026-09-17 子代理 16 份报告只读 1 份的根因）。
            if success:
                _all_reads = result.get("tool_results") or []
                # 方案⑦-2: 读取期望双通道 — 正则主通道 (_extract_expected_reads)
                # + LLM 增强通道 (_llm_extract read 清单)。
                # 2026-10-22 修正: LLM 通道的路径**不再全量当硬性**。task 说
                # "分析 gateway 目录下 py 文件" 时 LLM 会递归展开 24 个 (含子目录),
                # 子代理读 12 个顶层 + 交付物已落盘仍被判失败。现在只把 task 文本
                # **点名**的 (或正则已抓到的) LLM 路径并入硬性清单, 其余记为建议;
                # 缺失判定统一走 _missing_reads_from (read_file + shell + search 证据)。
                _expected_reads = _extract_expected_reads(task_description)
                _advisory_reads: List[str] = []
                if len(task_description.strip()) > 50:
                    _llm_w2, _llm_r2 = await _llm_extract_expected_files(task_description)
                    if _llm_r2:
                        _hard_llm, _advisory_reads = _partition_llm_reads(
                            task_description, _llm_r2, _expected_reads)
                        _expected_reads = list(dict.fromkeys(_expected_reads + _hard_llm))
                        if _advisory_reads:
                            logger.info(
                                f"Subagent [{session.session_id}] LLM 目录展开的 "
                                f"{len(_advisory_reads)} 个读路径不算硬性清单 (task 未点名): "
                                f"{_advisory_reads[:3]}")
                # 2026-10-31 收口 (05e7ee0fe8df): 任何通道混进来的"产出物"都不算必读。
                # 现场: task 第一行「输出文件路径：…八数码游戏.html」被 LLM 通道当读,
                # 子代理写出交付物却被判"读取不完整"、state=error (69s 就死, 不是超时)。
                _before_drop = len(_expected_reads)
                _expected_reads = _drop_write_targets(_expected_reads, task_description)
                if len(_expected_reads) != _before_drop:
                    logger.info(
                        f"Subagent [{session.session_id}] 期望读清单剔除 "
                        f"{_before_drop - len(_expected_reads)} 个交付物路径 "
                        f"(task 指定写入目标, 不是输入)")
                # b96676a9 (2026-12-15 根因 B): 裸名/相对项子代理不可定位 → 降级建议;
                # 分母按 basename 去重 (证据口径是 basename, 同一文件两种形态只算 1 项)。
                _hard_exp, _unlocatable = _demote_unlocatable_reads(_expected_reads)
                if _unlocatable:
                    _advisory_reads = list(_advisory_reads) + _unlocatable
                    logger.info(
                        f"Subagent [{session.session_id}] {len(_unlocatable)} 个裸/相对读项"
                        f" 降级为建议 (子代理无 cwd 契约, 不可定位): {_unlocatable[:3]}")
                _deduped = _dedup_expected_reads(_hard_exp)
                if len(_deduped) != len(_hard_exp):
                    logger.info(
                        f"Subagent [{session.session_id}] 期望读清单 basename 去重 "
                        f"{len(_hard_exp)} → {len(_deduped)} (同文件多形态只算 1 项)")
                _expected_reads = _deduped
                _expected_reads_count = len(_expected_reads)
                _missing_reads = _missing_reads_from(_expected_reads, _all_reads)
                if _missing_reads:
                    _verdict = _read_coverage_verdict(_expected_reads_count, len(_missing_reads))
                    if _verdict == "fail":
                        # 后果侧降级 (2026-12-15 现场 b96676a9 根因 B): 非读全类 + 已产出
                        # 实质答复 → 标注放行, 主代理凭 delivery_note 决定是否重派补齐读取;
                        # 读全类 (≥8 / 每份·逐一·全部 措辞) 照旧硬驳回 (16 报告锁定)。
                        _rc_downgrade = (
                            not _is_read_all_task(task_description, _expected_reads_count)
                            and _answer_substantive(output)
                        )
                        if _rc_downgrade:
                            session.metadata["read_coverage_fail_downgraded"] = {
                                "expected": _expected_reads_count,
                                "missing": _missing_reads[:10],
                                "coverage": round(
                                    1.0 - len(_missing_reads) / float(max(1, _expected_reads_count)), 3),
                            }
                            session.metadata["delivery_state"] = "delivered_read_partial"
                            session.metadata["delivery_note"] = (
                                f"读取不完整(标注放行): task 要求读 {_expected_reads_count} 个文件, "
                                f"未读 {len(_missing_reads)} 个 ({', '.join(_missing_reads[:5])}) —— "
                                f"子代理已产出实质答复, 主代理可据此决定是否重派补齐读取。")
                            logger.warning(
                                f"Subagent [{session.session_id}] 读取不完整 "
                                f"(未读 {len(_missing_reads)}/{_expected_reads_count}) 但已产出"
                                f" 实质答复 → 降级标注放行 (58ef4a58 口径): {_missing_reads[:5]}")
                        else:
                            logger.warning(
                                f"Subagent [{session.session_id}] 读取不完整: "
                                f"task 要求读 {_expected_reads_count} 个文件, 未读 {len(_missing_reads)}: {_missing_reads[:5]}"
                            )
                            # 驳回而非直接判死：把缺口写进 error，主代理可据此补齐再总结
                            success = False
                            error = (
                                f"读取不完整: task 要求读取 {_expected_reads_count} 个文件，"
                                f"未读 {len(_missing_reads)} 个 ({', '.join(_missing_reads[:5])})。"
                                f"请补齐读取后再总结，不要只读一部分就收尾。"
                            )
                            session.state = "error"
                            session.error = error
                            if _written_paths:
                                # 交付物在盘上, 只是自检没做齐 —— 终态显示"已交付·缺自检"
                                session.metadata["delivery_state"] = "delivered_unverified"
                    else:
                        # 少量漏读不否定已落盘的交付物 (mini5 误判修正)
                        _coverage = 1.0 - len(_missing_reads) / float(max(1, _expected_reads_count))
                        logger.warning(
                            f"Subagent [{session.session_id}] 读取覆盖 {_coverage:.0%} "
                            f"({_expected_reads_count - len(_missing_reads)}/{_expected_reads_count}), "
                            f"放行 (未读: {_missing_reads[:5]})")
                        session.metadata["read_coverage_warn"] = {
                            "expected": _expected_reads_count,
                            "missing": _missing_reads[:10],
                            "coverage": round(_coverage, 3),
                        }
            # 2026-10-31 (05e7ee0fe8df / 46f8e95f6ee8 现场): 交付物写了, 但正文的
            # 「自检/验证过」在账本里没有任何 read_file/运行记录。区分硬/软声称:
            #   · 硬声称("测试/验证 通过"、"all tests pass")无证据 = 真谎报 → 驳回(state=error);
            #   · 软自称("自检结论"/"确认包含"/"验证过的关键点")无证据 = 交付物已在盘上,
            #     落 delivered_unverified 让主代理自行复核, **不驳回** —— 与"已交付·缺自检"
            #     呈现口径一致, 避免"文件明明在桌面却 ✗ 终止"的假失败。
            if success:
                _claim_gap, _hard_claim = _claim_gap_classify(
                    output, _written_paths, result.get("tool_results") or [])
                if _claim_gap:
                    session.metadata["delivery_state"] = "delivered_unverified"
                    session.metadata["delivery_note"] = _claim_gap
                    if _hard_claim:
                        # 硬声称无证据 = 真谎报, 驳回
                        success = False
                        error = _claim_gap
                        session.state = "error"
                        session.error = error
                    # 软自称无证据: 交付物在盘上 → 已交付·缺自检, success 保持 True
                    logger.warning(f"Subagent [{session.session_id}] {_claim_gap}")
            if success:
                logger.info(f"Subagent [{session.session_id}] 完成: {len(output)} 字符")
        else:
            session.state = "error"
            session.error = error or "子代理未返回有效结果"
            # 2026-10-09 根治续 (0e955c16d1ae): success-fallback error 分支旧不写 partial,
            # 但 M6 轮末已把 files_touched 落进 metadata — 子代理"读了/写了却没报错
            # 却被判失败"时主代理拿不到断点。files_touched 非空才落 partial (真没干活
            # 的无断点可给, 保持旧行为零回归)。
            _ft_sp = session.metadata.get("files_touched", [])
            if _ft_sp:
                session.metadata["_fail_partial"] = {
                    "rounds_done": session.metadata.get("rounds_done")
                                    or (result.get("iterations") if result else 0) or 0,
                    "steps_done": session.metadata.get("steps_done") or 0,
                    "error": session.error,
                    "files_read": _ft_sp,
                }
            logger.warning(f"Subagent [{session.session_id}] 失败: {session.error}")

    except asyncio.TimeoutError as _to:
        # 2026-11-15 (P1): 超时不再等于「执行满了 N 秒」—— 默认是 stall 看门狗
        # 判定「连续无产出 / 撞绝对上限」；XIAOLEI_SUBAGENT_STALL_MS<=0 时才回滚成
        # 旧的固定总时长墙。文案如实说清是哪种，别让主代理以为是「任务太大」。
        session.state = "error"
        session.error = str(_to) or f"子代理执行超时 ({_inner_timeout}s)"
        session.metadata["_fail_partial"] = {
            "rounds_done": session.metadata.get("rounds_done") or (result.get("iterations") if result else 0) or 0,
            # 2026-10-30: 真实步数 — 一轮内烧完预算被掐时 rounds_done 恒 0 (实跑 6 步)
            "steps_done": session.metadata.get("steps_done") or 0,
            "error": session.error,
            "files_read": session.metadata.get("files_touched", []),
        }
        success = False
        # 2026-10-27: 机械汇总兜底 — LLM 不可用时, 基于已读文件结构化合并,
        # 主代理拿到的 output 是"它读了什么、各模块路径、各文件前 15 行",
        # 而非空串。主代理不必重做已探明的文件。
        output = output or (result.get("answer", "") if result else "")
        if not output.strip():
            _mech = _mechanical_subagent_fallback_summary(session, task_description, session.error)
            if _mech:
                output = _mech
                session.metadata["mechanical_fallback"] = True
                logger.info(
                    f"Subagent [{session.session_id}] 硬超时 → 机械汇总兜底 "
                    f"({len(_mech)} 字符, files_touched={len(session.metadata.get('files_touched') or [])})"
                )
        logger.error(f"Subagent [{session.session_id}] 超时, 保留 partial rounds={session.metadata['_fail_partial']['rounds_done']}")

    except Exception as e:
        import traceback as _tb
        _tb_text = _tb.format_exc()
        # 截 2000 字符防撑爆 <partial> XML; 保 traceback 便于钉死根因
        # (51e023dc33f1 的 "slice(None, 500, None)" KeyError 无 traceback 无法定位)
        _tb_text = _tb_text[:2000]
        session.state = "error"
        session.error = f"子代理异常: {e}"
        session.metadata["_fail_partial"] = {
            "rounds_done": session.metadata.get("rounds_done") or (result.get("iterations") if result else 0) or 0,
            "steps_done": session.metadata.get("steps_done") or 0,
            "error": str(e),
            "files_read": session.metadata.get("files_touched", []),
            "traceback": _tb_text,
        }
        success = False
        # 2026-10-27: 机械汇总兜底 — LLM 不可用时, 基于已读文件结构化合并,
        # 主代理拿到的 output 是"它读了什么、各模块路径、各文件前 15 行",
        # 而非空串。主代理不必重做已探明的文件。
        output = output or (result.get("answer", "") if result else "")
        if not output.strip():
            _mech = _mechanical_subagent_fallback_summary(session, task_description, session.error)
            if _mech:
                output = _mech
                session.metadata["mechanical_fallback"] = True
                logger.info(
                    f"Subagent [{session.session_id}] 异常 → 机械汇总兜底 "
                    f"({len(_mech)} 字符, files_touched={len(session.metadata.get('files_touched') or [])})"
                )
        logger.error(f"Subagent [{session.session_id}] 异常: {e}, 保留 partial rounds={session.metadata['_fail_partial']['rounds_done']}")

    # 方案②: 轮末查表推进得到的终态 phase 同步进 SubagentSession (纯观测字段)。
    # 超时/异常路径 result 可能缺 "phase" → 落 blocked (终态, 保留断点可续接语义)。
    try:
        if result and "phase" in result:
            session.phase = result.get("phase") or "exploring"
        else:
            session.phase = "blocked"
    except Exception:
        session.phase = "blocked"

    # idle / 硬超时 / 异常 的 partial 断点统一并入 metadata["partial"],
    # 主代理 tool_handler 只要 metadata["partial"] 非空就透传 (M4),
    # 让 idle / 硬超时 / 异常 三类失败都有可续接的断点信息 (M3)。
    _idle_part = session.metadata.pop("_idle_partial", None)
    _fail_part = session.metadata.pop("_fail_partial", None)
    # 2026-10-20: LLM 全后端不可用 → 挂起 (_llm_suspended) 也必须并入 partial,
    # 否则 tool_handler 不会透传 (它只认 metadata["partial"]), 主代理看不到
    # "可续接"断点 —— 这会让"挂起"退化成跟 error 一样的黑盒失败。
    _llm_part = session.metadata.pop("_llm_suspended", None)
    _merged_partial = _idle_part or _fail_part or _llm_part
    if _llm_part is not None and _merged_partial is not None:
        _merged_partial.setdefault("resumable", True)
        # 让"为什么中断"进入 <subagent_handoff> 的 <last_words>, 主代理不用再翻日志
        if session.error:
            _merged_partial.setdefault("last_words", session.error)
    if _merged_partial is not None:
        _merged_partial["phase"] = session.phase
        # L1 交接卡: 把 读/写 拆分 + 真实 state + session_id 并入 partial,
        # task()/orchestrate() 的 <partial> 据此渲染 <subagent_handoff> 块,
        # 主代理据此接上而非从头重做 (老会话无 split → 两个空列表, 诚实回落)。
        _f_split = _partial_files_split(session)
        _merged_partial["did_read"] = _f_split["did_read"]
        _merged_partial["did_write"] = _f_split["did_write"]
        _merged_partial["state"] = session.state
        _merged_partial["session_id"] = session.session_id
        # 2026-10-27: 机械汇总标记 — 主代理据此知道 output 是 harness 机械抓取,
        # 而非子代理 LLM 结论, 可据此判断结论可信度并选择性深入。
        if session.metadata.get("mechanical_fallback"):
            _merged_partial["mechanical_fallback"] = True
        session.metadata["partial"] = _merged_partial

    # 2026-11-15 (P2): 子代理这轮被「工具预算到点」砍过 → 写进交接块。
    # 主代理据此知道该「加大 timeout 重派」而不是换写法重做/判任务失败
    # (对齐 Hermes: timed_out 是事实, 不是结果)。成功路径也带 (软提示)。
    _touts = result.get("tool_timeouts") if isinstance(result, dict) else None
    if _touts:
        _brief = [
            {
                "tool": t.get("tool"), "command": str(t.get("command") or "")[:120],
                "timeout_s": t.get("timeout_s"),
                # 2026-12-20 P0: 已自动转后台 → 带钥匙 (主代理据此 wait_shell 拉, 别重发)
                **({"auto_backgrounded": True,
                    "background_task": str(t.get("background_task") or ""),
                    "spill": str(t.get("spill") or "")}
                   if t.get("auto_backgrounded") else {}),
            }
            for t in _touts if isinstance(t, dict)
        ][-5:]
        _p = session.metadata.get("partial")
        if isinstance(_p, dict):
            _p["tool_timeouts"] = _brief
        else:
            # 无断点时也单独带一份 (主代理 tool_handler 只透传 metadata["partial"],
            # 这里补一个最小 partial 形状, 不写 rounds/files 等假值)
            session.metadata["partial"] = {
                "state": session.state,
                "session_id": session.session_id,
                "phase": session.phase,
                "tool_timeouts": _brief,
            }
        logger.warning(
            "Subagent [%s] 有 %d 次工具预算到点 → 交接块带 tool_timeouts",
            session.session_id, len(_touts),
        )

    session.end_time = time.time()
    elapsed = session.end_time - session.start_time
    logger.info(f"Subagent [{session.session_id}] 耗时: {elapsed:.1f}s")

    # 获取子代理的 artifact 路径
    _artifact_dir = ""
    try:
        from core.memory import session_manager as _art_mgr
        _sm = _art_mgr.get_session_manager()
        _artifact_dir = _sm.artifacts_dir or ""
    except Exception:
        pass

    # V1-F7: 完成时写 1 条台账摘要 — 主代理(及后续会话)可翻"子代理干了啥"
    # 逐工具流水仍按 N1-写侧 不入账 (防膨胀), 只有 ground-truth 摘要入账
    try:
        _record_subagent_ledger_summary(
            user_id=user_id or "default_user",
            session_id=ledger_session or parent_id or session.session_id,
            session=session,
            task_description=task_description,
            profile=profile,
            success=success,
            error=session.error,
            output=output,
            tool_results=result.get("tool_results") or [],
        )
    except Exception as e:
        logger.debug(f"子代理台账摘要写入失败 (不影响主流程): {e}")

    # 2026-09-20 审计: 同步路径 (task/orchestrate) 只在 create() 时落盘 pending,
    # 完成后从不回写 → ~/.xiaolei/subagent_sessions/* 永远停在 pending (观测性盲区)。
    # 与后台路径 (spawn_background) 同款收尾。
    try:
        get_session_manager()._save_session(session)
    except Exception as e:
        logger.debug(f"子代理会话终态落盘失败 (不影响主流程): {e}")

    # C10 (2026-11-18): 子代理 SQLite 终态回写退役 —— 子代理会话流水走 JSONL
    # 账本; 上方 session_manager._save_session JSON 终态落盘（M6）不受影响。
    # 回滚 = 恢复旧块: StandardSessionDB().upsert(session.session_id,
    #     <completed/error/idle_timeout 归一 interrupted>, meta={...phase})

    # M9: 终态释放取消注册表条目 (幂等) — 合成路径若已整体释放, 这里是 no-op。
    # 不释放则 entry 会随 call_key/session 双索引泄漏 (handler finally 只释放 call 侧)。
    try:
        from .cancel_registry import release_session
        release_session(session.session_id)
    except Exception as e:
        logger.debug(f"子代理取消注册表释放失败 (不影响主流程): {e}")

    # 阶段A.2: 终态 RESULT 事件 — 成败/错误/真实 state(idle_timeout 等)/触达文件
    # 一次发齐, 子区卡片据此显示结局 (emit 内吞异常, 纯旁路)
    emit(EventKind.RESULT, session.session_id, profile.value, task_description[:80],
         success=bool(success), state=str(session.state or ""),
         error=str(session.error or ""),
         summary=result_summary(success, output),
         files=list(session.metadata.get("files_touched") or []),
         # 2026-10-31: 交付物已落盘、只是自检/验证没做齐 → "delivered_unverified"。
         # 渲染层据此显示「⚠ 已交付·缺自检」而不是「✗ 未完成」(现场: 文件明明写好了,
         # 用户看到 ✗ 以为白干一场)。
         delivery=str(session.metadata.get("delivery_state", "") or ""),
         orch=orch)

    return {
        "success": success,
        "output": output,
        "session_id": session.session_id,
        "error": session.error,
        "elapsed": elapsed,
        "artifacts_dir": _artifact_dir,
        "state": session.state,  # M5: 真实 session 状态, 供 task() XML 透传
        "partial": session.metadata.get("partial"),  # M5: 有 partial 就带上, 无则 None
        # 2026-10-30 修复: 成功路径 partial=None 时读/写清单也要有 (f61afd533c44 实跑:
        # 实际 read×4 + edit×2 全成功, 主代理却收到 did_read=[] did_write=[])。
        # 顶层字段由 _resolve_handoff_files 在 task()/orchestrate() 侧统一消费。
        "did_read": (_partial_files_split(session) or {}).get("did_read") or [],
        "did_write": (_partial_files_split(session) or {}).get("did_write") or [],
        # 2026-10-31: "" (正常) / "delivered_unverified" (交付物在, 自检缺)
        "delivery_state": str(session.metadata.get("delivery_state", "") or ""),
        # P2 (2026-11-17): 轮末 drain 的 btw 插话，只读观察，不翻 success。
        "btw_asides": _btw_asides,
        # 2026-12-11 bot 间交接: 结果溯源 —— 本次以哪个 bot 档案身份接活 (非 bot 派活为空),
        # 供发起方/群流标注「B 本人产出」, 防 A 替 B 认领。
        "bot_id": str((bot_context or {}).get("id") or ""),
        "bot_name": str((bot_context or {}).get("name") or ""),
    }


def _record_subagent_ledger_summary(user_id: str, session_id: str, session,
                                    task_description: str, profile: AgentProfile,
                                    success: bool, error: str, output: str,
                                    tool_results: List[Dict[str, Any]]) -> None:
    """V1-F7: 子代理完成 → 写 1 条 role=tool 台账摘要 (ground truth, 非 LLM 自述)。

    内容定位"指路牌"不是"全文转储": 任务 + profile + 成败/原因 + 工具调用
    计数 (top3) + 成功 write_file 产出清单 (前3) + 结论前 120 字。
    """
    from core.memory.conversation_ledger import append_entry

    _tool_counts: Dict[str, int] = {}
    _written: List[str] = []
    _total = 0
    _ok = 0
    for _t in (tool_results or []):
        _tc = (_t or {}).get("tool_call", {}) or {}
        _n = _tc.get("name", "?")
        _tool_counts[_n] = _tool_counts.get(_n, 0) + 1
        _total += 1
        if _t.get("success"):
            _ok += 1
            if _n == "write_file":
                _ap = _tc.get("arguments", {})
                if isinstance(_ap, str):
                    try:
                        _ap = json.loads(_ap)
                    except Exception:
                        _ap = {}
                _p = (_ap or {}).get("path", "")
                if _p:
                    _written.append(os.path.expanduser(str(_p)))
    _top = sorted(_tool_counts.items(), key=lambda kv: -kv[1])[:3]
    if _top:
        _tools_str = " ".join(f"{n}×{c}" for n, c in _top)
        _tools_field = f"工具 {_total} 次 ({_tools_str}, 成功 {_ok}/{_total})"
    else:
        # 2026-10-30 修复: 超时/异常路径 result=None → tool_results 恒空,
        # 旧实现照写「工具 0 次」, 与真实(6 次工具)相反, 读账本的人被误导。
        # 有 steps_done 就读它, 连步数也没有才明说「未采集」。
        _sd = 0
        try:
            _sd = int((getattr(session, "metadata", None) or {}).get("steps_done") or 0)
        except Exception:
            _sd = 0
        if _sd:
            _tools_field = f"工具明细未采集 (已执行 {_sd} 步)"
        else:
            _tools_field = "工具明细不可用 (超时/异常路径未采集)"
    _written_str = ""
    if _written:
        _written_str = ", ".join(_written[:3]) + (f" +{len(_written) - 3} 个" if len(_written) > 3 else "")
    _status = "✅" if success else f"❌ {str(error)[:80]}"
    _content = (
        f"[子代理摘要] {task_description[:60]} → profile={profile.value} {_status} | "
        f"{_tools_field}"
    )
    if _written_str:
        _content += f" | 产出文件: {_written_str}"
    if success and output:
        _content += f" | 结论: {str(output)[:120]}"
    append_entry(
        user_id,
        session_id,
        "tool",
        _content,
        task=task_description[:200],
        tool="spawn_subagent",
        tool_success=success,
        tool_args=f"session={session.session_id} profile={profile.value}",
    )


# ════════════════════════════════════════════════════════════════
# 后台子代理（fire-and-forget）
# ════════════════════════════════════════════════════════════════

async def spawn_background(
    task_description: str,
    profile: AgentProfile = AgentProfile.GENERAL,
    parent_id: str = "",
    model: str = "",
    user_id: str = "",         # V1-F7
    ledger_session: str = "",
) -> str:
    """后台生成子代理（不等待结果，返回 session_id）

    子代理完成后自动通知：写入 ~/.xiaolei/subagent_sessions/{session_id}.json，
    主代理下次查询时可获取结果。
    """
    sess_mgr = get_session_manager()
    session = sess_mgr.create(
        parent_id=parent_id,
        profile=profile,
        task=task_description,
    )
    session.state = "running"
    # C10 (2026-11-18): 后台子代理 SQLite running 登记退役 —— 同 1680 块,
    # 子代理会话流水走 JSONL 账本; sess_mgr._save_session(session)（下一行）照旧。
    # 回滚 = 恢复旧块: StandardSessionDB().upsert(session.session_id, "running", ...)
    sess_mgr._save_session(session)
    # M9: 后台外层会话也入取消注册表 — interrupt_agent 的"取消意图"登记
    # (mark_cancel_requested, 软标记非 kill) 需要它挂账; _bg_run finally 释放。
    try:
        from .cancel_registry import register_session
        register_session(session.session_id, handle=asyncio.current_task())
    except Exception as e:
        logger.debug(f"后台子代理取消注册表登记失败 (不影响主流程): {e}")
    # 方案③: 后台子代理挂 mailbox — 主代理/其它子代理可在其运行中追加指令 (followup_task)。
    # 收尾时 drain: 有追加指令则并入 result 提示"有 followup 待处理" (供主代理决定是否续跑)。
    from core.multi_agent_v2.agents.subagent import mailbox as _mb
    _mailbox = _mb.get_mailbox(session.session_id)

    async def _bg_run():
        # M7 修复: 本函数内有 `session = sess_mgr.get(session.session_id)` 赋值,
        # session 因而成为局部变量 → 读自己的 RHS 必抛 UnboundLocalError, 终态
        # (JSON 落盘 + SQLite upsert) 从未执行。nonlocal 绑回 spawn_background 的 实例。
        nonlocal session
        # P1 (2026-10-12): 终态 mailbox 信号 — sid 在 session 被 sess_mgr.get() 重绑前先钉死
        # (若 get 返回 None, 下面直接读 session.session_id 会 AttributeError)。
        _term_sid = session.session_id
        _term_kind = "error"
        _term_summary = ""
        try:
            result = await spawn_subagent(
                task_description=task_description,
                profile=profile,
                parent_id=parent_id,
                model=model,
                user_id=user_id,           # V1-F7: 后台完成同样入账
                ledger_session=ledger_session,
            )
            # P1: 拿到结构化结果即定终态 — 成功 completed / 失败 error (下同)
            _term_kind = "completed" if result.get("success") else "error"
            _term_summary = str(result.get("output") or "") or str(result.get("error") or "")
            # 方案③: 收尾前 drain mailbox — 运行中收到的 followup 指令并入结果提示。
            _followups = _mailbox.drain()
            session = sess_mgr.get(session.session_id)
            if session:
                # P0-1 (2026-10-22 dive 真机): 外壳必须代理内层。
                # 旧实现只写 output/error/state, 内层 session_id / partial /
                # files_read 全丢 → 父代理拿到外壳 a374d4d5cbea (0 条消息,
                # metadata={}), 看不到内层 572005c51717 已读完 12 个文件、
                # 已在 seq=25 产出 6 章正文, 只好回退重派 chapter1-3。
                _inner_sid = str(result.get("session_id") or "")
                if _inner_sid:
                    session.metadata["inner_session_id"] = _inner_sid
                _inner_partial = result.get("partial")
                if isinstance(_inner_partial, dict) and _inner_partial:
                    session.metadata["partial"] = _inner_partial
                    _did_read = [str(p) for p in (
                        _inner_partial.get("did_read")
                        or _inner_partial.get("files_read")
                        or []
                    ) if str(p).strip()]
                    _did_write = [str(p) for p in (
                        _inner_partial.get("did_write") or []
                    ) if str(p).strip()]
                    if _did_read or _did_write:
                        session.metadata["files_touched_split"] = {
                            "did_read": _did_read[-30:],
                            "did_write": _did_write[-30:],
                        }
                        _flat = []
                        for _p in (_did_read + _did_write):
                            if _p not in _flat:
                                _flat.append(_p)
                        session.metadata["files_touched"] = _flat[-30:]
                _inner_state = str(result.get("state") or "")
                if _inner_state == "interrupted":
                    # 内层 LLM 挂起 / 被循环检测杀 = 可续接, 不是普通 error。
                    _term_kind = "interrupted"
                session.state = _inner_state or (
                    "completed" if result["success"] else "error"
                )
                session.result = result.get("output", "")
                session.error = result.get("error", "")
                session.end_time = time.time()
                if _followups:
                    _fu_texts = [f"[{m.author_session[:8]}] {m.content[:120]}" for m in _followups]
                    _prev = session.result or ""
                    session.result = f"{_prev}\n\n<followup_pending>{len(_followups)} 条追加指令未处理: " \
                                     f"{'；'.join(_fu_texts)}</followup_pending>"
                sess_mgr._save_session(session)
                # C10 (2026-11-18): 后台子代理 SQLite 终态回写退役 — 流水走 JSONL 账本,
                # JSON 终态落盘（上方 _save_session）照旧。
                # 回滚 = 恢复旧块: StandardSessionDB().upsert(session.session_id,
                #     session.state, meta={"task": ..., "profile": ...})
                logger.info(f"后台子代理 [{session.session_id}] 完成 "
                            f"({'成功' if result['success'] else '失败'})")
        except Exception as e:
            _mailbox.drain()  # 异常路径也清队列, 防悬挂消息
            session = sess_mgr.get(session.session_id)
            if session:
                session.state = "error"
                session.error = str(e)
                session.end_time = time.time()
                sess_mgr._save_session(session)
                # C10 (2026-11-18): 异常路径 SQLite 终态回写退役 — 同上, 流水走 JSONL 账本。
            logger.error(f"后台子代理 [{session.session_id}] 异常: {e}")
        finally:
            # P1: 终态信号必须在 release_mailbox **之前** 入队 (release 会 drain),
            # 让 wait_agent 能精确区分"子代理已完成"(kind=completed) vs "仅有人插了句话";
            # mailbox 层 release 时另留 _released_state 影子给在途 waiter 读。
            try:
                _mailbox.enqueue(
                    _mb.InterAgentMessage(
                        author_session=_term_sid,
                        content=(
                            f"{_term_kind}: session_id={_term_sid} | "
                            f"{_term_summary.strip()[:200] or '(无输出)'}"
                        ),
                        kind=_term_kind,
                    ),
                    mode=_mb.DeliveryMode.TRIGGER,
                )
            except Exception as _enq_e:
                logger.debug(f"后台子代理终态 mailbox 信号入队失败 (不影响主流程): {_enq_e}")
            _mb.release_mailbox(session.session_id)
            # M9: 终态释放外层会话的取消注册表条目 (幂等, 与 mailbox 同步收尾)
            try:
                from .cancel_registry import release_session
                release_session(session.session_id)
            except Exception as _cr_e:
                logger.debug(f"后台子代理取消注册表释放失败 (不影响主流程): {_cr_e}")

    asyncio.ensure_future(_bg_run())
    logger.info(f"后台子代理 [{session.session_id}] 已启动: {task_description[:60]}")
    print(f"    \033[2mBackground subagent [{session.session_id}] started\033[0m")
    return session.session_id


# ════════════════════════════════════════════════════════════════
# DAG 编排（OpenCode 风格 orchestrate）
# ════════════════════════════════════════════════════════════════

def _build_dag(tasks: List[OrchestrationTask]) -> tuple:
    """拓扑排序 + 循环检测 (Kahn 算法)"""
    in_degree = {t.id: len(t.depends_on) for t in tasks}
    children = {t.id: [] for t in tasks}
    id_to_task = {t.id: t for t in tasks}

    for t in tasks:
        for dep in t.depends_on:
            if dep in children:
                children[dep].append(t.id)

    queue = [tid for tid, deg in in_degree.items() if deg == 0]
    levels = []
    visited = set()

    while queue:
        levels.append(list(queue))
        next_queue = []
        for tid in queue:
            visited.add(tid)
            for child in children[tid]:
                in_degree[child] -= 1
                if in_degree[child] == 0:
                    next_queue.append(child)
        queue = next_queue

    if len(visited) != len(tasks):
        remaining = [t.id for t in tasks if t.id not in visited]
        raise ValueError(f"DAG 循环依赖: {remaining}")

    return levels, id_to_task


async def orchestrate_subagents(
    tasks: List[Dict[str, Any]],
    parent_id: str = "",
    model: str = "",
    max_concurrent: int = _MAX_ORCH_CONCURRENCY,
    task_timeout: Optional[int] = None,
    user_id: str = "",          # V1-F7
    ledger_session: str = "",
    cancel_key: str = "",       # M9: 取消注册表 call_key — 编排内全部子代理挂同一 entry
) -> Dict[str, Any]:
    """DAG 编排多个子代理并行执行

    Args:
        tasks: [{"id": str, "description": str, "prompt": str, "agent": str, "depends_on": [str]}]
        parent_id: 父会话 ID
        model: 模型覆盖
        max_concurrent: 最大并发数
        task_timeout: 单个子任务内层执行上限(秒), P0-3; None 用 _SUBAGENT_TIMEOUT

    Returns:
        {"success": bool, "results": [OrchestrationResult], "total": int, "completed": int}
    """
    orch_tasks = [
        OrchestrationTask(
            id=t.get("id", f"task_{i}"),
            description=t.get("description", ""),
            prompt=t.get("prompt", ""),
            agent=AgentProfile(t["agent"]) if t.get("agent") in AgentProfile.__members__.values() else None,
            depends_on=t.get("depends_on", []),
        )
        for i, t in enumerate(tasks)
    ]

    try:
        levels, id_to_task = _build_dag(orch_tasks)
    except ValueError as e:
        return {"success": False, "error": str(e), "results": []}

    logger.info(f"编排: {len(orch_tasks)} 个任务, {len(levels)} 层")
    all_results: Dict[str, OrchestrationResult] = {}
    semaphore = asyncio.Semaphore(max_concurrent)

    # 三区视图(编排协作区): 本批编排唯一 batch id — DAG 节点按它分组;
    # 伪 sid 约定 orch:{batch}:{tid} 承载"未起跑/已终态"节点, 真实起跑子代理
    # 用自己的真 sid 卡片 (经 spawn_subagent orch 透传) 接管同一 DAG 节点。
    _orch_batch = uuid.uuid4().hex[:8]

    for level_idx, level in enumerate(levels):
        logger.debug(f"编排 第{level_idx + 1}层: {level}")

        async def run_task(tid: str) -> OrchestrationResult:
            task = id_to_task[tid]
            prompt = task.prompt

            # 注入依赖结果（大结果自动压缩，避免撑爆上下文）
            if task.depends_on:
                dep_outputs = []
                for dep_id in task.depends_on:
                    if dep_id in all_results:
                        dep = all_results[dep_id]
                        if dep.success:
                            _out = dep.output
                            if len(_out) > 3000:
                                _out = _out[:3000] + "\n...(输出已截断)"  # ponytail: 3000字上限
                            dep_outputs.append(f"[{dep_id}] {_out}")
                if dep_outputs:
                    prompt = (
                        f"{prompt}\n\n## 前置任务结果（已压缩，不要重复获取这些信息）\n"
                        + "\n".join(dep_outputs)
                    )

            # 编排区: 伪节点 pending 事件 (DAG 完整结构在派发瞬间即可见, 不等起跑)
            _profile = task.agent or AgentProfile.GENERAL
            _orch_meta = {
                "batch": _orch_batch,
                "task_id": tid,
                "description": task.description or tid,
                "agent": _profile.value,
                "depends_on": list(task.depends_on or []),
                "level": level_idx,
            }
            _pseudo_sid = f"orch:{_orch_batch}:{tid}"
            emit(EventKind.STATE, _pseudo_sid, tid, (task.description or tid)[:80],
                 state="pending", orch=_orch_meta)

            async with semaphore:
                result = await spawn_subagent(
                    task_description=prompt,
                    profile=_profile,
                    parent_id=parent_id,
                    model=model,
                    timeout=task_timeout,
                    user_id=user_id,           # V1-F7: 编排的子代理逐个入账
                    ledger_session=ledger_session,
                    cancel_key=cancel_key,     # M9: 挂同一取消注册表 entry (多 session 共享)
                    orch=_orch_meta,           # 三区视图: 真 sid 卡片与伪节点同批 DAG 成员
                )
                # 编排区: 伪节点终态事件 — 即使真 sid 卡片在场, DAG 分组数据也闭环
                emit(EventKind.STATE, _pseudo_sid, tid, (task.description or tid)[:80],
                     state="completed" if result.get("success") else "error",
                     error=str(result.get("error") or "")[:120],
                     orch=_orch_meta)
                _orch_handoff = _build_handoff(result, task_text=task.description or prompt[:100])
                # L2: orchestrate 的 N 任务只走机械兜底 (不放 LLM — N 倍放大成本);
                # task() 单任务路径才跑 LLM 浓缩。这里把机械遗言挂上, 让 N 任务卡也有 <last_words>。
                if _orch_handoff is not None:
                    _orch_handoff["last_words"] = _mechanical_last_words(_orch_handoff)
                return OrchestrationResult(
                    task_id=tid,
                    success=result["success"],
                    output=result.get("output", ""),
                    error=result.get("error", ""),
                    handoff=_orch_handoff,  # L1: 携带子代理 读/写 拆分 + 终态 + sid (+机械遗言)
                )

        level_results = await asyncio.gather(
            *[run_task(tid) for tid in level],
            return_exceptions=True,
        )

        for i, r in enumerate(level_results):
            tid = level[i]
            if isinstance(r, Exception):
                all_results[tid] = OrchestrationResult(
                    task_id=tid, success=False, error=str(r)
                )
            else:
                all_results[tid] = r

    # ponytail: 所有并行 agent 完成后统一出队打印，保证顺序
    await _drain_print_queue()

    results = list(all_results.values())
    completed = sum(1 for r in results if r.success)
    total = len(results)

    logger.info(f"编排完成: {completed}/{total} 成功")

    return {
        "success": completed > 0,
        "results": [
            {"id": r.task_id, "success": r.success,
             "output": r.output[:6000], "error": r.error,
             "handoff": r.handoff}  # L1: 交接卡 (读/写 拆分 + 终态 + sid), None=不出块
            for r in results
        ],
        "total": total,
        "completed": completed,
    }


def _summarize_overlong_result(text: str, *, session_id: str = "",
                                parent_session: str = "", tool_name: str = "task",
                                user_id: str = "") -> str:
    """M10: 超长结果 summary-as-message — 全文入存档, 返回摘要+引用。

    - len(text) <= _RESULT_SUMMARY_THRESHOLD → 原样返回 (不存档, 不截断)。
    - C9 (2026-11-17) SQLite `messages` 停写: 全文不再落 messages 表
      （kind=full_result 行退役）。旧行对 C8 JSONL-first 读口不可见（账本
      无该行、SQLite 兜底只认零账本老会话），等于白写。改指两处：
      ① `tool_result.spill_full_text` 内容寻址存档（`~/.xiaolei/truncated/`,
      尊重 XIAOLEI_STATE_DIR, 测试可 hermetic）；
      ② 账本一条 tool 指针行（C8 读口扫子代理会话流水时可还原存档位置）。
    - 存档失败（spill 返回 None / 异常）→ **原样返回全文** (存档失败绝不
      丢细节, 守旧语义)。
    best-effort: 任何异常吞掉并降级为原样返回, 绝不阻塞 task() 收尾。
    """
    if not text or len(text) <= _RESULT_SUMMARY_THRESHOLD:
        return text
    sid = session_id or parent_session
    if not sid:
        return text  # 无会话可挂 → 不做静默截断
    full_len = len(text)
    spill_path = None
    try:
        from core.multi_agent_v2.tools.tool_result import spill_full_text
        spill_path = spill_full_text(f"{tool_name}_full", text)
    except Exception as e:
        logger.debug(f"M10 全文存档失败, 保持原文返回 (不丢细节): {e}")
    if not spill_path:
        return text
    # C9: 账本指针行 — 子代理会话流水（C8 读口）记下存档位置, best-effort
    try:
        from core.memory.conversation_ledger import append_entry
        append_entry(
            user_id or "default_user", sid, "tool",
            f"[{tool_name}] M10 全文存档 {full_len} 字符: <{spill_path}>",
            full=True, tool=tool_name, tool_success=True,
            tool_args=f"M10 full archive {full_len} chars",
        )
    except Exception:
        pass
    return (
        f"{text[:_RESULT_SUMMARY_HEAD]}\n\n"
        f"...[M10 已截断] 完整结果 {full_len} 字符已存档: <{spill_path}>, "
        f"用 read_file 读存档拿全文; 会话 {sid} 流水可用 "
        f"read_agent_history(session_id=\"{sid}\") 回查 "
        f"(JSONL 账本, 老会话 SQLite 兜底), 勿凭此前缀下结论。"
    )


# ════════════════════════════════════════════════════════════════
# 便捷函数 — 对外接口
# ════════════════════════════════════════════════════════════════

# ══════════════════════════════════════════════════════════════════
# P5: 子代理自动任务分解 (auto task decomposition)
# 复杂任务自动拆成若干独立子任务，并发派给多个子代理，避免"全部派给一个子代理"。
# ══════════════════════════════════════════════════════════════════

_TASK_DECOMPOSE_PROMPT = (
    "你是任务分解专家。将下面的复杂任务拆成若干个**可并行执行**的独立子任务。\n"
    "每个子任务必须：\n"
    "1. 职责单一，互不依赖（可并发派 task/orchestrate）\n"
    "2. 有明确的交付物（文件/报告/数据）\n"
    "3. 能被一个子代理独立完成\n\n"
    "只输出 JSON 数组，不要解释、不要 ``` 围栏：\n"
    '[{"id": "sub_1", "description": "3-5词简短描述", "prompt": "给子代理的完整指令", "agent": "explore|build|analyze|read_write|general", "depends_on": []}]\n\n'
    "原任务：{description}\n"
)


def _is_complex_task(description: str) -> bool:
    """启发式判断任务是否复杂，建议自动分解。"""
    if not description:
        return False
    d = description.lower()
    complexity_keywords = [
        "多个", "多个文件", "多模块", "跨目录", "跨模块",
        "并行", "批量", "全部", "每个", "所有",
        "分析", "调研", "梳理", "评估",
    ]
    keyword_hits = sum(1 for kw in complexity_keywords if kw in d)
    is_long = len(description) > 200
    has_multi_file = ("文件" in d and any(kw in d for kw in ["多个", "每个", "所有", "全部"]))
    return keyword_hits >= 2 or (is_long and has_multi_file)


async def _decompose_task_llm(
    description: str,
    profile: str = "general",
) -> Optional[List[Dict[str, Any]]]:
    """用 LLM 将复杂任务分解为独立子任务列表。

    失败/超时/解析失败 → None（调用方回退到单子代理路径）。
    永不抛。
    """
    try:
        from core.engine.llm_backend import get_llm_router
        router = get_llm_router()
        if not router or not router.is_available():
            return None
        prompt = _TASK_DECOMPOSE_PROMPT.format(description=description[:1500])
        resp = await asyncio.wait_for(
            router.chat(
                [{"role": "user", "content": prompt}],
                temperature=0,
                max_tokens=1500,
            ),
            timeout=20.0,
        )
        _raw = str(resp).strip() if resp else ""
        if not _raw:
            return None
        _m = re.search(r"\[.*\]", _raw, re.DOTALL)
        _data = json.loads(_m.group(0) if _m else _raw)
        if not isinstance(_data, list):
            return None
        _out = []
        for item in _data:
            if not isinstance(item, dict):
                continue
            _agent = str(item.get("agent", profile))
            if _agent not in AgentProfile.__members__.values():
                _agent = profile
            _out.append({
                "id": str(item.get("id", "sub_task")),
                "description": str(item.get("description", ""))[:100],
                "prompt": str(item.get("prompt", ""))[:2000],
                "agent": _agent,
                "depends_on": list(item.get("depends_on", [])),
            })
        return _out if _out else None
    except Exception:
        return None


async def task(
    description: str,
    agent: str = "general",
    background: bool = False,
    parent_id: str = "",
    model: str = "",
    timeout: Optional[int] = None,
    allow_recursion: bool = False,
    user_id: str = "",       # V1-F7: 主代理 user_id → 完成摘要台账归属
    ledger_session: str = "",  # V1-F7: 主代理会话 id
    fork_turns: str = FORK_TURNS_DEFAULT,  # 方案④: 父上下文档位 none/all/"N"
    cancel_key: str = "",  # M9: 取消注册表 call_key (tool_handler 注入, 超时合成 state/partial 用)
    auto_decompose: bool = False,  # P5: 复杂任务自动拆成多个并发子任务
    bot_context: Optional[Dict[str, Any]] = None,  # 2026-12-11 bot 间交接: 以目标 bot 档案身份接活
) -> Dict[str, Any]:
    """OpenCode 风格 task 工具 — 生成子代理

    Args:
        description: 3-5 词简短描述
        agent: 代理类型 (explore/build/general/analyze)
        background: 是否后台执行
        parent_id: 父会话 ID
        timeout: 内层执行上限覆盖(秒), P0-3 复杂任务给更长时间用
        allow_recursion: P1-3 会话级递归开关, 默认 False (子代理不能再 spawn)
        fork_turns: 方案④ 父上下文档位 — "none"/"all"(默认)/"N"(最近 N 轮工具结果)
        cancel_key: M9 取消注册表 call_key — 透传给 spawn_subagent 挂 entry

    返回格式与 OpenCode task 工具一致:
        <task id="..." state="completed|running|error">
          <summary>...</summary>
          <task_result>...</task_result>
        </task>
    """
    profile = AgentProfile(agent) if agent in AgentProfile.__members__.values() else AgentProfile.GENERAL

    # P5: 自动任务分解 — 复杂任务自动拆成多个并发子任务，避免"全部派给一个子代理"。
    # 失败时回退到单子代理路径。
    if auto_decompose:
        _sub_tasks = await _decompose_task_llm(description, profile.value)
        if _sub_tasks:
            logger.info(f"P5 自动分解: 任务拆成 {len(_sub_tasks)} 个子任务")
            _orch_result = await orchestrate_subagents(
                tasks=_sub_tasks,
                parent_id=parent_id,
                model=model,
                user_id=user_id,
                ledger_session=ledger_session,
                cancel_key=cancel_key,
            )
            _results = _orch_result.get("results", [])
            _all_success = all(r.get("success") for r in _results)
            _outputs = "\n\n".join(
                f"## {r.get('id', 'sub')}\n{r.get('output', '')}" for r in _results
            )
            _did_read: List[str] = []
            _did_write: List[str] = []
            for r in _results:
                _h = r.get("handoff") or {}
                _did_read.extend(_h.get("did_read", []) or [])
                _did_write.extend(_h.get("did_write", []) or [])
            _state = "completed" if _all_success else "error"
            return {
                "success": _all_success,
                "artifacts_dir": "",
                "state": _state,
                "session_id": "",
                "did_read": list(dict.fromkeys(_did_read)),
                "did_write": list(dict.fromkeys(_did_write)),
                "handoff": None,
                "output": (
                    f"<task id=\"auto_decompose\" state=\"{_state}\">\n"
                    f"<summary>自动分解为 {len(_results)} 个子任务，{'全部完成' if _all_success else '部分完成'}</summary>\n"
                    f"<task_result>\n{_outputs}\n</task_result>\n"
                    f"</task>"
                ),
            }

    if background:
        session_id = await spawn_background(
            task_description=description,
            profile=profile,
            parent_id=parent_id,
            model=model,
            user_id=user_id,
            ledger_session=ledger_session,
        )
        return {
            "success": True,
            "output": (
                f"<task id=\"{session_id}\" state=\"running\">\n"
                f"<summary>后台任务已启动: {description[:100]}</summary>\n"
                f"<task_result>子代理正在后台执行。</task_result>\n"
                f"<closure_instructions>\n"
                f"后台委派后 MUST 走收口闭环 (别自己重复它正在做的探查):\n"
                f"1. 停手, 调 wait_agent(timeout_min=60, timeout_max=600) 等它返回 — 别继续串行 read_file/execute_shell 查它已覆盖的文件。\n"
                f"2. 命中后 list_agents(include_completed=True) 查 state/completed 与产物。\n"
                f"3. 子代理写好的产物用 read_file 接住/确认 (它没写你再补), 不要凭它没完成就自己重做一遍。\n"
                f"4. 主代理只汇总子代理结果给用户 + 补缺口 (下游节点要成果走 query_peers / followup_task 对等直连, 不经主代理转述), 交付物落地后 update_goal(complete)。\n"
                f"任务 {session_id[:12]} 完成前, 你的重复探查都是浪费轮次。\n"
                f"</closure_instructions>\n"
                f"</task>"
            ),
        }

    result = await spawn_subagent(
        task_description=description,
        profile=profile,
        parent_id=parent_id,
        model=model,
        timeout=timeout,
        allow_recursion=allow_recursion,
        user_id=user_id,            # V1-F7
        ledger_session=ledger_session,
        fork_turns=fork_turns,     # 方案④: 父上下文档位透传
        cancel_key=cancel_key,     # M9: 挂取消注册表 entry
        bot_context=bot_context,   # 2026-12-11 bot 间交接: 以目标 bot 档案身份接活
    )

    session_id = result["session_id"]
    # M5: 透传真实 session.state (completed/idle_timeout/error), 不再二值化
    # 硬超时/异常 → "error", idle → "idle_timeout", 成功 → "completed"
    state = result.get("state", "completed" if result["success"] else "error")
    # 2026-10-08 修复 (Bug B): output 键永远存在 (可能空串), 旧 get("output", get("error"))
    # 双默认值兜底永不触发 → 错误文案丢在 XML 里 LLM 难注意。改 or 让空 output 落到 error。
    output = result.get("output") or result.get("error", "")
    # M10: 超长结果 summary-as-message — 前缀摘要 + 持久化引用 (阈值见文件头
    # _RESULT_SUMMARY_THRESHOLD); C9 起全文存 ~/.xiaolei/truncated/ + 账本指针行
    output = _summarize_overlong_result(output, session_id=session_id,
                                         parent_session=ledger_session,
                                         user_id=user_id)
    summary = output[:200] if output else "无输出"
    _artifacts = result.get("artifacts_dir", "")

    _artifact_note = ""
    if _artifacts and result["success"]:
        _artifact_note = f"\n<artifacts>{_artifacts}</artifacts>\n"

    # M5: 若 session.metadata["partial"] 存在, 附 <partial> 节点 (rounds_done/phase/error)
    _partial_note = ""
    _partial = result.get("partial")
    if _partial:
        _files_read = _partial.get("files_read", []) or []
        _files_line = f"files_read={_files_read}\n" if _files_read else ""
        # 2026-11-15 (P2): 工具预算到点次数 + 前几条命令 —— 主代理据此知道
        # 「该加大 timeout 重派」而不是换写法重做/判任务失败。
        _touts_line = ""
        _touts = _partial.get("tool_timeouts") or []
        if _touts:
            _cmds = ", ".join(
                str((t or {}).get("command") or "")[:40]
                for t in _touts[:3] if isinstance(t, dict)
            )
            # 2026-12-20 P0: 已自动转后台的条目 → 说「别重发、用 wait_shell 拉」
            # （进程还在跑），而非旧口径「加大 timeout 重发」（对 bg 是错的，会双开）。
            _bg = [t for t in _touts if isinstance(t, dict) and t.get("auto_backgrounded")]
            if _bg:
                _bg_ids = " ".join(
                    str(t.get("background_task")) for t in _bg[:3] if t.get("background_task")
                )
                _touts_line = (
                    f"tool_timeouts={len(_touts)}次预算到点"
                    f"{(' (' + _cmds + ')') if _cmds else ''}"
                    f"（其中 {len(_bg)} 条已自动转后台, 进程还在跑, 别重发、用 wait_shell 拉"
                    f"{(' task_id=' + _bg_ids) if _bg_ids else ''}）→ 不是任务失败\n"
                )
            else:
                _touts_line = (
                    f"tool_timeouts={len(_touts)}次预算到点"
                    f"{(' (' + _cmds + ')') if _cmds else ''}"
                    f" → 重发时加大 timeout, 不是任务失败\n"
                )
        _partial_note = (
            f"\n<partial>\n"
            f"rounds_done={_partial.get('rounds_done', '?')}\n"
            f"phase={_partial.get('phase', '?')}\n"
            f"error={_partial.get('error', '')}\n"
            f"{_touts_line}"
            f"{_files_line}"
            f"</partial>\n"
        )

    # L1 交接卡: 从 spawn_subagent 完整结果提取 读/写 拆分 + 终态 + sid,
    # 调共享渲染器出 <subagent_handoff> 块 — 主代理据此知道"它读了啥/写了啥/卡在哪个态",
    # 接上而非从头重做。成功 且 无 读/写 细节时整块不出, 零回归。
    _handoff = _build_handoff(result, task_text=description)
    # L2 临终遗言: 有卡时补一句主代理可直接接上的话。LLM 浓缩优先,
    # 拿不到 LLM (无 router / 超时 / 异常) 就回退机械日志, 绝不阻塞收尾。
    # 只在单任务 task() 路径跑 LLM — orchestrate() 的 N 任务不放 LLM (会 N 倍放大成本),
    # 那边只走机械兜底。
    if _handoff is not None:
        _lw_llm = await _llm_last_words(_handoff, task_text=description,
                                        error=result.get("error", ""), output=output)
        _handoff["last_words"] = _lw_llm or _mechanical_last_words(_handoff)

    # L2.5 认知交接块 (handoff v2, 2026-10-29 P0): known/open/next —— 主代理"接着脑子
    # 干活"的依据, 不是"读了哪些文件"的账本。结构化字段是主通道, XML 只是渲染视图。
    # 2026-10-30 修复: 旧实现只从 _partial 取 → 成功路径恒空 (f61afd533c44 实跑)。
    # 改走 _resolve_handoff_files 单一来源, 回退到 M6 步骤断点。
    _sess_meta: Dict[str, Any] = {}
    try:
        _sess_obj = get_session_manager().get(session_id)
        if _sess_obj is not None:
            _sess_meta = _sess_obj.metadata or {}
    except Exception:
        _sess_meta = {}
    _did_read, _did_write = _resolve_handoff_files(result, _sess_meta)
    _handoff_v2: Optional[Dict[str, Any]] = None
    if _handoff_mode() != "off":
        _cog = None
        if _handoff is not None:
            _cog = await _llm_handoff_v2(_handoff, task_text=description,
                                         error=result.get("error", ""), output=output)
        _handoff_v2 = _build_handoff_v2(
            state=state, session_id=session_id,
            did_read=_did_read, did_write=_did_write,
            task_text=description, error=result.get("error", ""),
            known=(_cog or {}).get("known"),
            open=(_cog or {}).get("open"),
            next=(_cog or {}).get("next"),
            mechanical=_cog is None,
        )
    # 渲染层: 认知块挂进同一张交接卡 (handoff dict 带上 known/open/next 即可)
    if _handoff_v2 and _handoff is not None:
        for _k in ("known", "open", "next"):
            _handoff[_k] = _handoff_v2.get(_k) or []
    _handoff_note = _render_handoff_card(_handoff, session_id=session_id, state=state)

    # 2026-10-08 修复 (Bug B): 失败/带 partial 时, 在 XML 末尾 (partial 之后) 追加明确指令,
    # 让主代理用 read_agent_history 接续子代理已完成的探查流水, 不要用同样的探查从头重做。
    _failure_note = ""
    if not result.get("success"):
        _failure_note = (
            f"\n→ 子代理未正常完成。用 read_agent_history(session_id=\"{session_id}\") "
            f"查它已完成的探查流水再接上，不要用同样的探查从头重做。"
            f"已完成的读/写见上方 <subagent_handoff>，直接续做未竟部分即可。\n"
        )
        # 2026-10-29 (消费规则): 有认知块时把"要么重派要么重读"改成"接着干或定点补"。
        # 12:21 事故里主代理两条路都白烧 —— 重派=从头烧, 重读=烧两遍。
        if _handoff_v2:
            _failure_note += (
                "→ 先看 <cognitive_handoff>：known=子代理已确认的结论，open=未竟部分。"
                "**直接基于 known 干活，open 项按 next 补做；只有 known 与你的交付冲突时"
                "才定点 read_file 复核，禁止从头重读 did_read 清单，也禁止原样重派子代理。**\n"
            )

    return {
        "success": result["success"],
        "artifacts_dir": _artifacts,
        "state": state,
        "session_id": session_id,
        "did_read": _did_read,
        "did_write": _did_write,
        "handoff": _handoff_v2,
        # 2026-12-11 bot 间交接: 结果溯源 —— 本次以哪个 bot 档案身份接活 (非 bot 派活为空)。
        "bot_id": result.get("bot_id", ""),
        "bot_name": result.get("bot_name", ""),
        "output": (
            f"<task id=\"{session_id}\" state=\"{state}\">\n"
            f"<summary>{summary}</summary>\n"
            f"<task_result>\n{output}\n</task_result>\n"
            f"{_artifact_note}"
            f"{_partial_note}"
            f"{_handoff_note}"
            f"{_failure_note}"
            f"</task>"
        ),
    }


async def orchestrate(
    tasks: List[Dict[str, Any]],
    parent_id: str = "",
    model: str = "",
    max_concurrent: int = _MAX_ORCH_CONCURRENCY,
    task_timeout: Optional[int] = None,
    user_id: str = "",         # V1-F7
    ledger_session: str = "",
    cancel_key: str = "",      # M9: 取消注册表 call_key 透传
) -> Dict[str, Any]:
    """OpenCode 风格 orchestrate 工具 — DAG 并行编排

    Returns 格式与 OpenCode orchestrate 工具一致:
        <orchestration-results>
          <task id="..." state="...">...</task>
        </orchestration-results>
    """
    result = await orchestrate_subagents(
        tasks=tasks,
        parent_id=parent_id,
        model=model,
        max_concurrent=max_concurrent,
        task_timeout=task_timeout,
        user_id=user_id,          # V1-F7
        ledger_session=ledger_session,
        cancel_key=cancel_key,    # M9: 透传给编排内各子代理
    )

    if not result["success"] and result.get("error"):
        return {"success": False, "output": f"<orchestration_error>{result['error']}</orchestration_error>"}

    lines = ["<orchestration-results>"]
    for r in result["results"]:
        _r_state = "completed" if r["success"] else "error"
        # L1 交接卡: 该任务子代理的 读/写 拆分 + 终态 + sid (orchestrate 路径此前整块丢失)
        _h_card = _render_handoff_card(
            r.get("handoff"), session_id=r.get("id", ""), state=_r_state
        )
        _fail_nudge = ""
        if not r["success"]:
            _fail_nudge = (
                f"\n→ 任务未正常完成。用 read_agent_history(session_id=\"{r.get('id', '')}\") "
                f"查它已完成的探查流水再接上，不要从头重做；读/写细节见上方 <subagent_handoff>。"
            )
        lines.append(
            f"  <task id=\"{r['id']}\" "
            f"state=\"{_r_state}\">"
            f"{r.get('output', r.get('error', ''))[:1000]}"
            f"{_h_card}{_fail_nudge}"
            f"</task>"
        )
    lines.append(f"  <summary>{result['completed']}/{result['total']} 任务完成</summary>")
    lines.append("</orchestration-results>")

    return {"success": result["success"], "output": "\n".join(lines)}


# ════════════════════════════════════════════════════════════════
# 方案③: 持续操控工具 — followup_task / list_agents
# 对齐 codex multi_agents_v2 (followup_task + list_agents)。
# 红线: 禁止 target 主代理 (root 不可 followup, 对齐 delivery.rs:88-95);
#       followup 只能发给"已 spawn 的子代理 session", 不改变 run_react 守卫。
# ════════════════════════════════════════════════════════════════

async def followup_task(
    session_id: str,
    message: str,
    trigger: bool = True,
    author_session: str = "",
) -> Dict[str, Any]:
    """方案③: 向已 spawn 的子代理追加指令 (对齐 codex followup_task)。

    Args:
        session_id: 目标子代理 session_id (须是"子代理", 非主代理 root)。
        message: 追加的指令内容。
        trigger: True=TRIGGER 语义 (idle 立即唤醒/running 消息边界投递);
                 False=QUEUE 语义 (入队不唤醒, 子代理收尾时统一 drain)。
        author_session: 发送方 session_id (子代理间互发时填; 主代理发起留空)。

    Returns:
        {"success": bool, "output": str, "depth": int, "delivery": "trigger"|"queue"}

    红线:
      - 禁止 target 主代理 (root): 目标是"已 spawn 的子代理 session",
        主代理 session_id 不在 mailbox 注册表 → 拒绝 (对齐 delivery.rs:88-95)。
      - 目标 session 不存在 → 报错 (不静默吞)。

    2026-11-20 (方案动作 4): 射程含 **standby 在架节点**（可回炉失败也算）——
    节点结束进架时 mailbox 保留 (orchestrator._standby_release 的 get_mailbox),
    故在架 sid 天然通过 is_mailbox_session 红线, 排队信件在唤醒时 (run_react
    轮末 drain, 同 ex_sid) 一并消费。无需改判定, 只在此把语义写明防误读
    「只认活着的后台子代理」。
    """
    from core.multi_agent_v2.agents.subagent import mailbox as _mb

    # 红线: 目标须是"挂了 mailbox 的子代理 session"。主代理 root 无 mailbox → 拒绝。
    if not _mb.is_mailbox_session(session_id):
        # 进一步区分: session 存在但非子代理 (主代理/未知) → 明确拒绝
        sess_mgr = get_session_manager()
        _sess = sess_mgr.get(session_id)
        if _sess is not None:
            return {
                "success": False,
                "output": (
                    f"拒绝 followup: session {session_id[:8]} 不是可追加的子代理"
                    f" (无 mailbox / 非后台子代理)。followup 只能发给"
                    f"通过 task(background=True)/spawn_background 派出的子代理。"
                ),
                "depth": 0,
                "delivery": "rejected",
            }
        return {
            "success": False,
            "output": f"未知 session {session_id[:8]}: 不存在或已释放。可用 list_agents 查当前在跑的子代理。",
            "depth": 0,
            "delivery": "rejected",
        }

    from core.multi_agent_v2.agents.subagent.mailbox import InterAgentMessage, DeliveryMode
    mb = _mb.get_mailbox(session_id)
    mode = DeliveryMode.TRIGGER if trigger else DeliveryMode.QUEUE_ONLY
    kind = "new_task" if trigger else "message"
    mb.enqueue(
        InterAgentMessage(author_session=author_session or "root", content=message, kind=kind),
        mode=mode,
    )
    # 阶段A.2: MESSAGE 事件 — 子区该卡片"最近活动"显示追加指令 (纯旁路)
    emit(EventKind.MESSAGE, session_id, "", "",
         author=author_session or "root", text=str(message)[:200], delivery=kind)
    return {
        "success": True,
        "output": (
            f"已{'唤醒' if trigger else '排队'}子代理 {session_id[:8]}: {message[:80]}"
        ),
        "depth": mb.depth,
        "delivery": mode,
    }


async def list_agents(prefix: str = "", include_completed: bool = False) -> Dict[str, Any]:
    """方案③: 列出当前会话下 live 子代理 (对齐 codex list_agents)。

    2026-11-08: 改 async — middleware 统一 `await handler(args)` (middleware.py:391),
    同步 def 返回的 dict 被 await 会炸 TypeError "object dict can't be used in 'await'"
    (session e4cbf139 现场: 承重工具 list_agents 直接 FAIL)。

    Args:
        prefix: 按 session_id 前缀过滤 (codex path_prefix 语义)。
        include_completed: 是否含已完成/出错 (默认只列 running)。

    Returns:
        {"success": True, "agents": [
            {"session_id", "profile", "state", "phase", "mailbox_depth", "task"}...
        ], "live": int}

    比 types.py get_children (静态快照) 多两个活字段:
      - phase (方案② phase 状态机产出)
      - mailbox_depth (方案③ 信箱深度)
    """
    from core.multi_agent_v2.agents.subagent import mailbox as _mb
    sess_mgr = get_session_manager()
    # 只取"挂了 mailbox 的子代理" = 后台子代理 (有持续操控语义的)
    candidates = _mb.live_mailboxes()
    agents = []
    for sid in candidates:
        if prefix and not sid.startswith(prefix):
            continue
        s = sess_mgr.get(sid)
        if s is None:
            continue
        # 默认只列 running; 要全量则 include_completed
        if not include_completed and s.state != "running":
            continue
        mb = _mb.get_mailbox(sid)
        agents.append({
            "session_id": sid,
            "profile": s.profile.value,
            "state": s.state,
            "phase": getattr(s, "phase", "exploring"),  # 方案②
            "mailbox_depth": mb.depth,
            "task": s.task_description[:80],
        })
    agents.sort(key=lambda a: a["session_id"])
    return {"success": True, "agents": agents, "live": len(agents)}


def live_background_count(parent_id: str = "") -> int:
    """当前 live 的后台子代理数 (可按父会话过滤)。

    只数"挂了 mailbox 且 state=running"的外层会话 = 真正的后台子代理；
    foreground task 没有 mailbox，不占后台扇出名额。
    """
    from core.multi_agent_v2.agents.subagent import mailbox as _mb
    sess_mgr = get_session_manager()
    n = 0
    for sid in _mb.live_mailboxes():
        s = sess_mgr.get(sid)
        if s is None or str(getattr(s, "state", "") or "") != "running":
            continue
        if parent_id and str(getattr(s, "parent_session_id", "") or "") != str(parent_id):
            continue
        n += 1
    return n


# ════════════════════════════════════════════════════════════════
# 方案①: wait_agent / interrupt_agent — "等待唤醒 + 软打断"
# 对齐 codex multi_agents_v2 wait.rs / interrupt.rs。
# 红线: interrupt 只能 target "挂了 mailbox 的子代理 session", 主代理 root 无 mailbox → 拒绝
#       (对齐 delivery.rs:88-95 / interrupt.rs:39 "root 不可打断")。
#       wait 不带 targets (对齐 codex wait.rs "等任意 live agent 的 mailbox 更新"),
#       本实现监听"主代理当前 spawn 的全部后台子代理" (经 list_agents 取候选)。
# ════════════════════════════════════════════════════════════════

# wait_agent 默认等待窗口 (秒) — 单一来源, 不裸字面量
_WAIT_AGENT_TIMEOUT_DEFAULT = 60.0
_WAIT_AGENT_TIMEOUT_MAX = 600.0
_WAIT_AGENT_SUMMARY_MAX_PER_AGENT = 200  # 每个有动静的子代理摘要截断字数 (防全文拖进主上下文)


async def wait_agent(
    timeout_min: int = int(_WAIT_AGENT_TIMEOUT_DEFAULT),
    timeout_max: int = int(_WAIT_AGENT_TIMEOUT_MAX),
) -> Dict[str, Any]:
    """方案①: 等"任意后台子代理 mailbox 有更新", 到点只回摘要 (对齐 codex wait_agent)。

    语义 (对齐 codex wait.rs "不带 targets, 等任意 live agent 的 mailbox 更新"):
      - 监听主代理当前会话下**全部**后台子代理 (live_mailboxes), 不指定单个。
      - 任一 mailbox 队列非空或 trigger set → 立即命中, 回"谁有动静"摘要。
      - 到 timeout_max 仍无更新 → 回"谁一直没动"摘要。
      - **只回摘要不回全文**: 每个有动静的子代理报 session_id[:8] + phase + mailbox_depth,
        摘要每 agent 截断 _WAIT_AGENT_SUMMARY_MAX_PER_AGENT 字。

    Args:
        timeout_min: 最小等待秒数 (命中前不提前返回, 给子代理缓冲; 本实现取 min/max 均值作实际上限)。
        timeout_max: 最大等待秒数 (到点必返回, 防无限等)。

    Returns:
        {"success": True, "hit": [{session_id, phase, mailbox_depth}...], "timed_out": [sid...],
         "output": str(摘要)}
    """
    from core.multi_agent_v2.agents.subagent import mailbox as _mb

    # 实际等待上限: min/max 之间 (对齐 codex "timeout min/max/default" 三段语义)
    _lo = max(0, int(timeout_min))
    _hi = max(_lo, int(timeout_max))
    _wait = (_lo + _hi) / 2.0

    # 候选 = 当前挂 mailbox 的后台子代理 (即"主代理 spawn 的协作对象")
    candidates = [sid for sid in _mb.live_mailboxes()
                  if _mb.is_mailbox_session(sid)]
    if not candidates:
        return {
            "success": True,
            "hit": [],
            "timed_out": [],
            "output": "<wait_agent>当前无后台子代理可等待。用 task(background=True) 先派, 再 wait_agent。</wait_agent>",
        }

    hit, timed_out = await _mb.wait_mailbox_update(candidates, timeout=_wait)

    # 拼装摘要 (只报谁有动静 + 各自 phase/深度/终态信号, 不拖全文)
    lines = []
    for _h in hit:
        sid = str(_h)  # hit 条目是 MailboxHit(sid) — 兼容 str 接口, 多带一个 .kind
        _s = get_session_manager().get(sid)
        _mbx = _mb.peek_mailbox(sid)  # 只读: 已 release 的 sid 用 get_mailbox 会凭空重建泄漏
        _phase = getattr(_s, "phase", "exploring") if _s else "exploring"
        _depth = _mbx.depth if _mbx else 0
        _state = _s.state if _s else "unknown"
        _signal = getattr(_h, "kind", "") or ""
        _line = f"[{sid[:8]}] state={_state} phase={_phase} mailbox_depth={_depth}"
        if _signal:
            _line += f" signal={_signal}"
        # P0-1: 后台子代理收尾时外壳已合并内层 partial — 让 wait_agent 直接告诉
        # 主代理"读了多少文件、可不可续", 不用再盲猜或重派。
        _part = (getattr(_s, "metadata", None) or {}).get("partial") if _s else None
        if isinstance(_part, dict) and _part:
            _files_read = _part.get("files_read") or _part.get("did_read") or []
            _line += f" files_read={len(_files_read)} partial=yes"
            if _part.get("resumable"):
                _line += " resumable=yes"
        lines.append(_line)
    _out_lines = ["<wait_agent>"]
    _out_lines.append(f"命中 {len(hit)} 个有动静的子代理 (等待上限 {_wait:.0f}s):")
    _out_lines.extend(lines[:10])
    if timed_out:
        _out_lines.append(f"一直没动 ({len(timed_out)} 个): "
                         + ", ".join(f"{s[:8]}" for s in timed_out[:10]))
    _out_lines.append("</wait_agent>")
    return {
        "success": True,
        "hit": hit,
        "timed_out": timed_out,
        "output": "\n".join(_out_lines)[:_WAIT_AGENT_SUMMARY_MAX_PER_AGENT * len(hit) + 400],
    }


async def interrupt_agent(
    session_id: str,
    reason: str = "",
) -> Dict[str, Any]:
    """方案①: 软打断某后台子代理 (对齐 codex interrupt_agent, 消息边界停步)。

    语义 (对齐 codex interrupt.rs "打断目标当前 turn, 返回 previous_status, 代理保持可用"):
      - 向目标子代理 mailbox 入队一条 kind="interrupt" 消息 (走 QUEUE_ONLY, 不唤醒 —
        打断是"停"不是"继续", 唤醒会让它多跑一轮反而与意图相悖)。
      - 子代理 ReAct 轮末 drain mailbox 时检查到 interrupt 消息 → 置 ctx.interrupted=True,
        在**消息边界** (轮末, 非 LLM 调用中途) 优雅停步, 子代理保持可 resume (非 kill)。
      - 返回 previous_state (打断前子代理 state), 供主代理判断"我打断的是跑到哪一步的"。

    红线 (对齐 delivery.rs:88-95 / interrupt.rs:39 "root 不可打断"):
      - 目标须是"挂了 mailbox 的后台子代理 session"。主代理 root / 未知 session → 拒绝 (不静默吞)。

    Args:
        session_id: 目标后台子代理 session_id。
        reason: 打断原因 (并入 interrupt 消息 content, 供子代理/主代理复盘)。

    Returns:
        {"success": bool, "output": str, "previous_state": str, "delivery": "interrupt"|"rejected"}
    """
    from core.multi_agent_v2.agents.subagent import mailbox as _mb
    from core.multi_agent_v2.agents.subagent.mailbox import InterAgentMessage, DeliveryMode

    # 红线: 目标须是"挂了 mailbox 的后台子代理 session"
    if not _mb.is_mailbox_session(session_id):
        _sess = get_session_manager().get(session_id)
        if _sess is not None:
            return {
                "success": False,
                "output": (
                    f"拒绝 interrupt: session {session_id[:8]} 不是可打断的后台子代理"
                    f" (无 mailbox)。interrupt 只能发给 task(background=True)/spawn_background 派出的子代理。"
                ),
                "previous_state": _sess.state,
                "delivery": "rejected",
            }
        return {
            "success": False,
            "output": f"未知 session {session_id[:8]}: 不存在或已释放。可用 list_agents 查当前在跑的子代理。",
            "previous_state": "unknown",
            "delivery": "rejected",
        }

    _sess = get_session_manager().get(session_id)
    _prev_state = _sess.state if _sess else "unknown"

    mb = _mb.get_mailbox(session_id)
    mb.enqueue(
        InterAgentMessage(
            author_session="root",
            content=f"[interrupt] {reason[:200]}" if reason else "[interrupt]",
            kind="interrupt",
        ),
        mode=DeliveryMode.QUEUE_ONLY,  # 不唤醒 — 打断是"停", 不追加新轮
    )
    # M9: 登记"已请求取消"意图 — 只打标记 (软, 非 kill), 合成取消结果时
    # 据此报 canceled=True + 原因; 不改变上面 QUEUE_ONLY 的消息边界语义。
    try:
        from .cancel_registry import mark_cancel_requested
        mark_cancel_requested(session_id, reason=reason or "interrupt_agent")
    except Exception as _mk_e:
        logger.debug(f"M9 取消意图登记失败 (不影响 interrupt): {_mk_e}")
    # 阶段A.2: MESSAGE 事件 — 子区该卡片"最近活动"显示软打断 (纯旁路)
    emit(EventKind.MESSAGE, session_id, "", "",
         author="root", text=f"[interrupt] {reason[:200]}" if reason else "[interrupt]",
         delivery="interrupt")
    return {
        "success": True,
        "output": f"已向子代理 {session_id[:8]} 发送软打断 (将在下一消息边界响应), 打断前 state={_prev_state}。",
        "previous_state": _prev_state,
        "delivery": "interrupt",
    }
