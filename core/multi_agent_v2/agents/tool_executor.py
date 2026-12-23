"""工具执行与并行调度

从 react_core.py 提取，负责：
- 单个工具执行（含重试和 Tail Call）
- 并行工具执行（含失败降级）
- 工具服务器查找
"""

import asyncio
import json
import logging
import os
import re
import time
import traceback
from typing import Any, Dict, List, Optional
from uuid import uuid4

from core.errors import is_retryable_tool_error
from core.multi_agent_v2.agents.subagent.events import (
    EventKind, agent_from_ctx, args_summary, emit, result_summary, _raw_args,
)

logger = logging.getLogger(__name__)

# P0-3 收尾: 子代理类工具超时接入单一来源 (spawn._SUBAGENT_TIMEOUT), 不再裸 900/1200。
# 语义分层: 内层 run_react = _SUBAGENT_TIMEOUT(默认 900s); handler 外层 = 内层+MARGIN(60s),
# 到点先返回结构化超时错误;
# executor 兜底绳 = handler 外层+MARGIN, 只防 handler 意外挂死, 正常路径永远先于它返回。
from core.multi_agent_v2.agents.subagent.spawn import (
    _SUBAGENT_TIMEOUT, _SUBAGENT_TIMEOUT_MARGIN,
)
_SUBAGENT_HANDLER_OUTER = _SUBAGENT_TIMEOUT + _SUBAGENT_TIMEOUT_MARGIN          # handler 自身上限
_SUBAGENT_EXECUTOR_GUARD = _SUBAGENT_HANDLER_OUTER + _SUBAGENT_TIMEOUT_MARGIN   # executor 兜底
# orchestrate 兜底绳必须再宽一档: 任务数可多于并发槽位, 要跑多波 (4 任务/2 并发
# = 2 波)。P0-2 (2026-10-20): 外层编排超时按波次算, 兜底绳至少覆盖 4 波,
# 否则 executor 会先于 handler 的结构化超时错误掐断整批。
_ORCH_EXECUTOR_GUARD = _SUBAGENT_TIMEOUT * 4 + 2 * _SUBAGENT_TIMEOUT_MARGIN

# 工具超时配置
# execute_shell: 20s→60s — 沙盒内复合命令 (mkdir&&ls&&for循环) 经常 3~4 段串联,
# 权限网关 + 沙盒清理 + 多段命令叠加后 20s 不够, 导致 6 agent 并发时集体超时误杀。
# 治本靠 LoopDetectionMiddleware 不把"超时"计入"同一错误" (middlewares.py); 此处治标。
# 持续操控快控基准 (缺口②, 2026-11-04): 快控操作 (read/list/interrupt/followup) 的
# 兜底绳统一取快 IO 一档, 单一来源, 不许裸字面量; 长等待工具接子代理兜底绳。
_FAST_CTRL_TIMEOUT = 8   # read_file / 持续操控快控操作的兜底绳基准 (快控量级)


def _subagent_outer_guard(tool_name: str) -> float:
    """task / orchestrate 的**外层兜底绳**（秒）—— 按 spawn 的判死上限推导。

    2026-11-15 (P1): `timeout` 参数在 spawn 侧已是软预算（只喂收尾提示），真正判死
    是 `_wait_subagent_liveness`（无产出窗口 450s / 工具在飞 1200s / 绝对上限 3600s）。
    外层若还拿模型填的 `timeout`（且被 `XIAOLEI_TOOL_TIMEOUT_MAX` 钳到 600s）当数字，
    就会变成**新的固定墙**：子代理还在产出，外层 600s 先到点 → 「工具 task 执行超时」。
    所以兜底绳 ≥ 判死上限：
      · task        = wall_cap + 2×MARGIN
      · orchestrate = wall_cap × 4 + 2×MARGIN（任务数可多于并发槽位，要跑多波）
    `XIAOLEI_SUBAGENT_STALL_MS=0`（回滚）时 wall_cap = 旧的 `_SUBAGENT_TIMEOUT`，
    兜底绳随之回到旧值。永不抛。
    """
    from core.multi_agent_v2.agents.subagent.spawn import (
        _subagent_wall_cap, _SUBAGENT_TIMEOUT_MARGIN,
    )
    _wall = _subagent_wall_cap()
    if tool_name == "orchestrate":
        return _wall * 4 + 2 * _SUBAGENT_TIMEOUT_MARGIN
    return _wall + 2 * _SUBAGENT_TIMEOUT_MARGIN


TOOL_TIMEOUTS = {
    "web_search": 45,
    "fetch_url": 20,
    # P0-1 (2026-11-29): 指令类外层绳 = handler 默认预算 (timeout_policy.command_timeout_default
    # 单一来源, 缺省 120) — 旧 execute_python=45 / execute_shell=60 先于 handler 自己的
    # 超时墙到点, bench 表现为「45s 上限」(模型给 60/90/120 全被外层绳截断)。
    "execute_python": 120,
    "execute_shell": 120,
    "write_file": 15,
    "read_file": _FAST_CTRL_TIMEOUT,
    "edit_file": 8,
    "search_files": 10,
    "git": 15,
    "task": _SUBAGENT_EXECUTOR_GUARD,
    "orchestrate": _ORCH_EXECUTOR_GUARD,
    # 持续操控工具 (方案①③): wait_agent 等「任意后台子代理 mailbox 有更新」, 等待可达
    # 子代理整段执行 (timeout_max 默认 600s), 必须接子代理兜底绳单一来源 (与 task 同款),
    # 不许落 DEFAULT_TIMEOUT=30 — 否则 LLM 的长等待被 30s 绳当挂死误砍。
    # list/interrupt/followup 是纯内存 mailbox 快控操作 → read_file 快控量级。
    "wait_agent": _SUBAGENT_EXECUTOR_GUARD,
    "list_agents": _FAST_CTRL_TIMEOUT,
    "interrupt_agent": _FAST_CTRL_TIMEOUT,
    "followup_task": _FAST_CTRL_TIMEOUT,
    # wait_shell (2026-12-20 P0): 等「超时自动转后台」的 shell。量级 ≤120s 的轻等待,
    # 归快控类（TOOL_TIMEOUTS <= 20s）: 模型漏填 timeout 时落默认值, 不硬拒烧轮次。
    "wait_shell": 20,
}
DEFAULT_TIMEOUT = 30

# 工具超时全局硬顶 (秒) —— 由 env XIAOLEI_TOOL_TIMEOUT_MAX 控制，默认 600s。
# 模型可以指定任意值，但永远不能超过这个天花板；设 0 = 关闭钳制 = 老行为（无封顶）。
# 2026-11-15: 数字与语义迁到 tools/timeout_policy.py 单一来源（指令类工具也读它），
# 这里保留函数名做兼容壳，不要再在本文件里写第二份 env 解析。
def _tool_timeout_max() -> int:
    from core.multi_agent_v2.tools.timeout_policy import tool_timeout_cap
    return tool_timeout_cap()

# 快控类工具 (2026-11-10, 小雷现场 4821fda5 "缺少 timeout 参数" 5 连废):
#   deepseek 等模型经常漏填 required 的 timeout 字段, 旧实现一刀切报错 → 连 read_file
#   这种 8s 量级的快控操作都被拒, 前 5 步废 5 步, 轮次被烧光。快控类工具的"超时"
#   对结果几乎无影响 (读个文件读不完就是读不完), 缺失时自动落 TOOL_TIMEOUTS 默认值,
#   不再让模型"补参数"——把补参数的预算留给真正需要模型决策的重活 (execute_shell /
#   execute_python / web_search / fetch_url / task / orchestrate / wait_agent)。
#   判断标准: TOOL_TIMEOUTS 值 ≤ 20s 的视为快控 (write_file 15 / search_files 10 /
#   read_file 8 / edit_file 8 / git 15 / list_agents 8 / interrupt_agent 8 /
#   followup_task 8 / fetch_url 20), 其余 > 20s 视为重活, 仍强制显式 timeout。
def _is_fast_ctrl(tool_name: str) -> bool:
    try:
        return TOOL_TIMEOUTS.get(tool_name, 0) <= 20
    except Exception:
        return False


def _heavy_missing_timeout_default(tool_name: str):
    """重活类工具**漏填** timeout 时的兜底值 (2026-11-12 小雷考题实测)。

    现场: 01/02/03/04/05 的**第一枪**都是 `缺少 timeout 参数，execute_shell 必须…`。
    模型随后补参数重试 —— 单次只亏一步，但 5/6 题都撞，且小模型常把这一句
    误读成"这个工具不能用"而改走 mode=local (撞无人值守危险地板)。

    语义 (2026-11-11 快控回退的延伸, 不是推翻):
      - 只处理"没填"这一种; 填了非法值 (0/负数/字符串) 仍报错, 那是真 bug。
      - `XIAOLEI_TOOL_TIMEOUT_DEFAULT` 未设置时返回 None = 回滚成旧的硬报错
        (重活类仍强制模型显式带 timeout, 5b243093 原语义不变)。
      - 显式设置正数时: 值 = max(env值, 该工具 TOOL_TIMEOUTS 默认), 所以
        task/orchestrate/wait_agent 这类本来就有长兜底绳的工具不会被压到 120s。
      - `XIAOLEI_TOOL_TIMEOUT_DEFAULT=0` → 返回 None = 回滚成旧的硬报错。
    """
    raw = os.environ.get("XIAOLEI_TOOL_TIMEOUT_DEFAULT")
    if raw is None:
        return None  # 未显式设置 → 重活类仍强制显式 timeout
    try:
        v = int(raw)
    except (TypeError, ValueError):
        return None
    if v <= 0:
        return None
    try:
        own = float(TOOL_TIMEOUTS.get(tool_name, DEFAULT_TIMEOUT))
    except Exception:
        own = float(DEFAULT_TIMEOUT)
    return max(float(v), own)


def _model_timeout(arguments, tool_name: str) -> float:
    """从 arguments dict 读 timeout。

    - 重活类 (execute_shell / execute_python / web_search / task / orchestrate /
      wait_agent): 缺失直接抛 ValueError 提示模型补参 (原 5b243093 语义不变)。
    - 快控类 (read_file / write_file / edit_file / search_files / git / list_agents /
      interrupt_agent / followup_task / fetch_url): 缺失自动落 TOOL_TIMEOUTS 默认值,
      不报错 —— 治 deepseek 漏 timeout 参数连废快控工具 (4821fda5 现场)。
    """
    if not isinstance(arguments, dict):
        # 非 dict 入参: 快控类落默认, 重活类落兜底 (回滚开关打开时仍报错)
        if _is_fast_ctrl(tool_name):
            return float(TOOL_TIMEOUTS.get(tool_name, DEFAULT_TIMEOUT))
        _fb = _heavy_missing_timeout_default(tool_name)
        if _fb is None:
            raise ValueError(
                f"缺少 timeout 参数，{tool_name} 必须由模型显式指定超时时间 (秒)。"
                f"请在 arguments 里加上 {{'timeout': <秒数>}}。"
            )
        logger.warning("工具 %s 入参不是 dict 且未带 timeout, 落默认 %.0fs", tool_name, _fb)
        t = _fb
    else:
        raw = arguments.get("timeout")
        if raw is None:
            if _is_fast_ctrl(tool_name):
                # 快控类: 模型漏填 → 自动落默认 (不浪费一轮补参数)
                return float(TOOL_TIMEOUTS.get(tool_name, DEFAULT_TIMEOUT))
            _fb = _heavy_missing_timeout_default(tool_name)
            if _fb is None:
                raise ValueError(
                    f"缺少 timeout 参数，{tool_name} 必须由模型显式指定超时时间 (秒)。"
                    f"请在 arguments 里加上 {{'timeout': <秒数>}}。"
                )
            logger.warning(
                "工具 %s 未指定 timeout, 落默认 %.0fs (需要更久请在 arguments 里显式给 timeout)",
                tool_name, _fb)
            t = _fb
        else:
            try:
                t = float(raw)
            except (TypeError, ValueError):
                if _is_fast_ctrl(tool_name):
                    # 快控类: 非法值 → 落默认 (不浪费一轮)
                    return float(TOOL_TIMEOUTS.get(tool_name, DEFAULT_TIMEOUT))
                raise ValueError(
                    f"timeout 必须是正数 (秒), 收到 {raw!r}, {tool_name} 必须由模型显式指定超时时间 (秒)。"
                )
            if t <= 0:
                raise ValueError(f"timeout 必须 > 0, 收到 {t}, {tool_name} 必须由模型显式指定超时时间 (秒)。")
    cap = _tool_timeout_max()
    if cap > 0:
        t = min(t, float(cap))
    return t

# 可重试的工具类型（网络请求、临时错误）
RETRYABLE_TOOLS = {"web_search", "fetch_url", "execute_python", "write_file"}

# 控制面工具：它们的"失败"是**系统拒绝**（比如验证器没过 → 驳回完成声明），
# 不是工具坏了。连续失败降到 execute_python 会让模型以为收尾通道被禁，
# 进而直接输出结论 —— 恰好绕过验证器证据门。故豁免失败降级：
# 拒绝次数由完成门自己的 nudge 预算管（见 verify_claim.py）。
# 2026-12-14: Removed update_goal, write_todos (control plane tools removed per official ReAct pattern)
_NO_DEGRADE_TOOLS = {"query_peers", "self_check"}

# ── 相同调用去重 (2026-10-20, deerflow 真跑复盘) ──
# 只挡"成功且结果完全一致"的重复调用; 轮询类工具天然会重复, 豁免。
# 2026-10-21: read_file 也豁免 —— 撞回现场 (probe_loopdiag.log 08:32:16):
# 子代理读同一个文件第 3 遍被这里挡回 (success=False + 空错误), 而它重读的原因
# 恰恰是**上一轮压缩把正文从上下文里抹掉了**, 它必须重读才能继续。挡回 →
# 模型再读 → 再挡 → 空转到 60s 子代理超时。读循环的护栏已由两处各司其职:
#   ① tool_registry._handle_read_file 的 [已读]/已附全文 口径 (命中就给全文);
#   ② middlewares.Layer 6a 的"无进展读"计数 (warn@3 / hard@5, 有进展即清零)。
# 这里再叠一层"同参数同结果 → 挡回"只会把合法重读变成死锁。
_IDENTICAL_EXEMPT = {"wait_agent", "list_agents", "read_agent_history", "read_file"}
_IDENTICAL_MAP_CAP = 500


def _identical_key(tool_name: str, tc: dict) -> str:
    """(工具名 + 归一化参数) 作为去重键; 参数不是合法 JSON 则返回空串(不参与)。"""
    try:
        raw = tc.get("function", {}).get("arguments", "")
        parsed = json.loads(raw) if isinstance(raw, str) and raw.strip() else (raw or {})
        return tool_name + "|" + json.dumps(parsed, sort_keys=True, ensure_ascii=False)
    except (json.JSONDecodeError, TypeError, ValueError):
        return ""


def _record_identical(ctx, key: str, tool_name: str, result: dict) -> None:
    """记一次 (key → 结果指纹)。指纹相同才累加, 不同则重置为 1。永不抛。"""
    if not key or ctx is None or tool_name in _IDENTICAL_EXEMPT:
        return
    try:
        import hashlib
        payload = json.dumps(result.get("result", result), ensure_ascii=False, default=str)[:4000]
        h = hashlib.sha1(payload.encode("utf-8", "ignore")).hexdigest()[:12]
        m = getattr(ctx, "_identical_calls", None)
        if m is None:
            ctx._identical_calls = m = {}
        prev = m.get(key)
        if prev and prev.get("hash") == h and bool(prev.get("ok")) == bool(result.get("success")):
            prev["count"] = int(prev.get("count", 0)) + 1
        else:
            m[key] = {"hash": h, "count": 1, "ok": bool(result.get("success"))}
        if len(m) > _IDENTICAL_MAP_CAP:
            for k in list(m.keys())[: len(m) - _IDENTICAL_MAP_CAP]:
                m.pop(k, None)
    except Exception:
        pass


def identical_block_record(ctx, tool_name: str, tc: dict):
    """该调用是否应被"相同调用+相同结果"护栏挡回; 返回命中记录, None=放行。"""
    if ctx is None or tool_name in _IDENTICAL_EXEMPT:
        return None
    key = _identical_key(tool_name, tc)
    if not key:
        return None
    rec = (getattr(ctx, "_identical_calls", None) or {}).get(key)
    if rec and rec.get("ok") and rec.get("count", 0) >= 2:
        return rec
    return None


def lookup_server(tool_name: str, tool_defs: List[dict]) -> str:
    """查找工具所属服务器"""
    if not tool_defs or not tool_name:
        return ""
    for td in tool_defs:
        if td.get("function", {}).get("name") == tool_name:
            return td.get("_server", "")
    return ""


# 权限闸记账的"人类等待"每增长超过这个量, 就把超时预算复位一次 (秒)。
_HUMAN_WAIT_EPS = 0.05


async def await_excluding_human_wait(coro, timeout: float, scope: str = "_global"):
    """等待 coro, 但**权限弹窗等人类的时间不计入 timeout 预算**。

    2026-10-24 真机 (session ddded356, agent-benchmark-pipeline-repair):
      权限弹窗走阻塞式 curses/input (`cli/popups.select_option` 同步调
      `curses_radiolist`), 事件循环在等按键期间完全停摆 —— asyncio 定时器一个都
      发不出来。用户 46 分钟后点了"允许", 循环恢复的第一瞬间, 早已过期的 60s
      定时器补刀:

          ✗ execute_shell · 工具 execute_shell 执行超时(60s) · 2752.3s

      结果: 命令一次都没跑, 用户的授权被丢掉, 墙钟却记成 2752s。

    语义: 工具超时只量"机器时间"。人类授权是外部等待 —— 弹窗关掉后预算"冻结"
    而不"重置" (与子代理墙钟预算"排队不吃预算"同一原则)。真·慢工具照旧超时。

    2026-10-24 二轮 (自查缺陷):
      · `scope` 按会话隔离 —— 别的会话关弹窗不许给本任务的工具续命;
      · 机器预算**单调扣减** (`timeout - 已用机器时间`), 人类等待只累加到
        `human_acc` 里被减掉, 不会把已花的机器时间还回来 ⇒ 无论中途弹多少次框,
        总机器时间上限恒为一次 `timeout` (这就是"绝对上限", 不需要额外魔数)。

    2026-11-11 三轮 (面板化异步时代, session 55a72461):
      · 阻塞式弹窗事件循环停摆, 定时器发不出来, 天然免疫; 面板化后 TUI 弹窗
        是**异步**询问, 用户读面板期间事件循环活着、定时器照发 —— 询问在途
        必须 live 冻结: `human_ask_inflight(scope)` (权限闸在 ask 开跑时登记、
        结束/异常时注销) 为真 → 只轮询任务是否完成, deadline 不走表; 询问
        结束后闸记账的人类等待被既有分支吸收, 预算语义不变 (冻结不重置)。
    """
    from core.multi_agent_v2.tools.permission_gate import (
        human_ask_inflight, human_wait_total)

    task = asyncio.ensure_future(coro)
    _start = time.monotonic()
    seen = human_wait_total(scope)
    human_acc = 0.0
    try:
        while True:
            machine_used = max(0.0, (time.monotonic() - _start) - human_acc)
            remaining = min(timeout, timeout - machine_used)
            if human_ask_inflight(scope):
                # 2026-11-11 (session 55a72461): 面板化后异步权限弹窗在途时
                # deadline 不走表 —— 只轮询任务是否完成。闸已记账的人类等待
                # (human_wait_total 增长) 就地吸收 (与下方正常分支同一口径:
                # 预算冻结不重置, 机器时间上限仍为一次 timeout)。不加这个分支,
                # 用户读面板期间 (事件循环活着, 定时器照发) 在途询问会被误判
                # "工具执行超时"取消 → 命令没跑、授权丢失。
                done, _ = await asyncio.wait({task}, timeout=2.0)
                if task in done:
                    return task.result()
                waited = human_wait_total(scope)
                if waited > seen + _HUMAN_WAIT_EPS:
                    human_acc += waited - seen
                    seen = waited
                continue
            if remaining <= 0:
                raise asyncio.TimeoutError
            done, _ = await asyncio.wait({task}, timeout=remaining)
            if task in done:
                return task.result()
            waited = human_wait_total(scope)
            if waited > seen + _HUMAN_WAIT_EPS:
                # 刚才有人在看权限弹窗 → 这段时间作废 (预算冻结, 不重置)
                logger.info(
                    f"权限等待 {waited - seen:.1f}s 不计入工具超时 "
                    f"(scope={scope or '_global'}, 已用机器时间 "
                    f"{max(0.0, (time.monotonic() - _start) - human_acc - (waited - seen)):.1f}s "
                    f"/ {timeout}s)"
                )
                human_acc += waited - seen
                seen = waited
                continue
            if human_ask_inflight(scope):
                # 定时器在询问在途期间到期 (用户还在读面板) ≠ 工具慢: 回在途
                # 轮询分支, 已记账的人类等待由吸收分支吃掉, 不许这里补刀。
                logger.info(
                    f"权限询问在途, 工具超时定时器搁置 (scope={scope or '_global'})")
                continue
            raise asyncio.TimeoutError
    finally:
        if not task.done():
            task.cancel()
            try:
                await task
            except BaseException:
                pass


def _pop_step_intent(ctx, tool_name: str) -> str:
    """取本次工具调用的步骤意图。

    并行批里同名工具可能多个（两次 read_file），按 FIFO 取 —— 与
    `chat_handler._print_step_lines` 的 start/end 配对顺序一致。
    没有逐工具意图时回退整批意图（旧调用方/单工具路径）。
    """
    try:
        q = (getattr(ctx, "_step_intents", None) or {}).get(tool_name)
        if q:
            return str(q.popleft() or "").strip()
    except Exception:
        pass
    return str(getattr(ctx, "_step_intent", "") or "").strip()


async def execute_tool_call(
    tc: dict,
    chain=None,
    ctx=None,
    tool_defs: List[dict] = None,
) -> dict:
    """执行单个工具调用 (阶段A.2 事件旁路包裹层: tool_start/tool_end)

    Returns:
        dict: 包含 success, result, quality 字段
        - quality: "success" | "partial_success" | "fail" | "timeout" | "retry_success"
    """
    tool_name = tc.get("function", {}).get("name", "")
    _sid = _label = _task = ""
    _raw = ""
    _raw_out = ""
    # 旁路红线: 事件块整段 try 兜底 — 发布失败绝不改变工具执行/返回语义
    try:
        from core.multi_agent_v2.tools.json_util import safe_parse_json
        _arguments = safe_parse_json(tc.get("function", {}).get("arguments", ""))
        _sid, _label, _task = agent_from_ctx(ctx)
        _raw = _raw_args(_arguments)
        # M3/TUI 设计稿§1: 带上本轮 LLM 意图(要干嘛), 主区按意图渲染。
        # 用 getattr 兜底 — 非 ReAct 工具路径 / 旧调用方可能没有该字段。
        _intent = _pop_step_intent(ctx, tool_name)
        emit(EventKind.TOOL_START, _sid, _label, _task,
             tool=tool_name, args_summary=args_summary(tool_name, _arguments),
             raw_args=_raw, intent=_intent)
    except Exception:
        pass
    result = await _execute_tool_call_impl(tc, chain, ctx, tool_defs)
    # ── Browser Live 自动推帧 (2026-11-26) ─────────────────────────────
    # 截图类工具成功返回且结果含图片 → 推到帧总线，8801「实时画面」<img> 实时渲染。
    # 旁路 best-effort：任何异常吞掉，绝不改变工具返回语义（与事件旁路同红线）。
    try:
        from core.multi_agent_v2.tools.live_frame_publisher import publish_from_tool_result
        publish_from_tool_result(tool_name, result, ctx=ctx)
    except Exception:
        pass
    # ── 事实回执 (2026-11-09) ──────────────────────────────────────────
    # 唯一挂载点: 所有执行路径 (成功/失败/超时/重试耗尽) 都从这里出。
    # 回执同时写进 result["result"]["_fact"] —— react_core 只把 result["result"]
    # 存进 ctx.tool_results, 完成门读的是那一份。异常一律吞掉 (红线: 记账不改语义)。
    try:
        # 2026-11-20 (plan-only): 规划模式拒绝不是"跑了没跑成" — 零副作用被拦,
        # 不许落事实回执 (否则会冒充验证器失败证据, 污染 verifier 证据门)。
        if not (isinstance(result, dict) and result.get("plan_mode_denied")):
            from core.multi_agent_v2.tools.fact_receipt import attach_receipt
            _fact_args = None
            if isinstance(result, dict):
                _tc_args = (result.get("tool_call") or {}).get("arguments")
                if isinstance(_tc_args, dict):
                    _fact_args = _tc_args
            if _fact_args is None:
                from core.multi_agent_v2.tools.json_util import safe_parse_json
                _fact_args = safe_parse_json(tc.get("function", {}).get("arguments", ""))
            attach_receipt(result, tool_name, _fact_args, ctx)
    except Exception:
        pass
    try:
        # C10: 传 tool_name 触发分档 cap (web_search/fetch_url 400, read_file 200, 其他默认 300)
        _raw_out = result_summary(bool(result.get("success")), result.get("result"),
                                  tool_name=tool_name)
        emit(EventKind.TOOL_END, _sid, _label, _task,
             tool=tool_name, ok=bool(result.get("success")),
             result_summary=result_summary(bool(result.get("success")),
                                            result.get("result"),
                                            tool_name=tool_name),
             raw_output=_raw_out)            # M2: 展开块的 OUTPUT 段
    except Exception:
        pass
    return result


async def _execute_tool_call_impl(
    tc: dict,
    chain=None,
    ctx=None,
    tool_defs: List[dict] = None,
) -> dict:
    """执行单个工具调用，支持自动重试 + Tail Call

    Returns:
        dict: 包含 success, result, quality 字段
        - quality: "success" | "partial_success" | "fail" | "timeout" | "retry_success"
    """
    tool_name = tc.get("function", {}).get("name", "")
    from core.multi_agent_v2.tools.json_util import safe_parse_json
    arguments = safe_parse_json(tc.get("function", {}).get("arguments", ""))

    # 2026-11-20 (plan-only) 执行层门: 规划模式下执行类工具一律结构化拒绝
    # (可见层已把它们从工具表剔除, 这里是兜底 — 幻觉/绕出来的调用也越不了线)。
    # 返回保持普通失败形状 + plan_mode_denied 机器标记, LLM 读引导语改道写计划。
    if getattr(ctx, "plan_only_mode", False) and tool_name not in ("tool_search",):
        from .plan_mode_gate import plan_mode_exec_gate
        _plan_reject = plan_mode_exec_gate(tool_name, arguments, ctx)
        if _plan_reject:
            return {
                "success": False,
                "result": _plan_reject,
                "tool_call": {"name": tool_name, "arguments": arguments},
                "plan_mode_denied": True,
                "reason": "plan_mode_denied",
            }

    # 2026-12-12 (item ①): 派活 bot 规矩执行层门 — strict B (permission=ask) 的
    # alwaysAllow 放行集 headless fail-safe: 危险工具未命中放行集 → 结构化拒绝
    # (bot_policy_denied)。非 bot 派活 / 非 strict → ctx.bot_policy_gate 为 None, 零回归。
    _bot_gate = getattr(ctx, "bot_policy_gate", None)
    if _bot_gate and _bot_gate.get("strict") and tool_name not in ("tool_search",):
        from .bot_policy_gate import bot_policy_exec_gate
        _bot_reject = bot_policy_exec_gate(tool_name, arguments, ctx)
        if _bot_reject:
            return {
                "success": False,
                "result": _bot_reject,
                "tool_call": {"name": tool_name, "arguments": arguments},
                "bot_policy_denied": True,
                "reason": "bot_policy_denied",
            }

    # 货架伪工具 tool_search (XIAOLEI_TOOL_SHELF=1): 按需展开藏起的非内置工具
    # 完整 schema。只读查询, 不碰执行链路; 结果文本由 tool_shelf.render_tool_search_result
    # 纯函数生成 (渲染路径只读内存, 不查库/不 subprocess)。
    if tool_name == "tool_search":
        from core.multi_agent_v2.tools.tool_shelf import (
            render_tool_search_result, shelf_on,
        )
        if shelf_on():
            _shelf = getattr(ctx, "_shelf_state", None) or {}
            _shelf_tools = _shelf.get("tools") or []
            _q = str(arguments.get("query", "") or "") if isinstance(arguments, dict) else str(arguments or "")
            _res = render_tool_search_result(_q, _shelf_tools)
            _text = _res.get("text", "")
            if _res.get("note"):
                _text = f"{_res['note']}\n{_text}"
            _text += (
                "\n(calling a shelf tool by name works directly — its full schema was just shown; "
                "no re-search needed for tools you already have.)"
            )
            return {
                "success": True,
                "result": _text,
                "tool_call": {"name": tool_name, "arguments": arguments},
            }
        return {
            "success": False,
            "result": "tool_search only works when XIAOLEI_TOOL_SHELF=1 (shelf disclosure is off — all tools are already exposed in full).",
            "tool_call": {"name": tool_name, "arguments": arguments},
        }

    # V1-F7: task/orchestrate 注入主代理台账上下文 — handler 透传 spawn,
    # 子代理完成时把 1 条摘要记进主代理台账 (主代理/后续会话 search_history 可翻)
    if tool_name in ("task", "orchestrate") and isinstance(arguments, dict):
        if ctx is not None:
            arguments.setdefault("_user_id", str(getattr(ctx, "user_id", "") or ""))
            arguments.setdefault("_session_id", str(getattr(ctx, "_session_id", "") or ""))
        # M9: 注入调用级取消 key — 与 ctx 无关, 保证 420s 兜底超时时
        # handler/registry 都能凭此 key 找回名下 session 补 state/partial。
        arguments.setdefault("_cancel_key", uuid4().hex[:12])
    # C9: fetch_url 注入 _session_id — handler 层 per-session LRU 去重 (防同 URL 重复抓取刷屏)
    # 2026-10-17: 去重键改对齐 execute_shell/read_file 会话分桶 (缺陷2) — 优先
    # ctx._session_id (Fix B 跨回合稳定, 每次新 run_react 新建), 退回 ctx.session_id。
    # 旧版只用公开 ctx.session_id: 裸 run_react (不传 session_id) 恒为 "" → 所有 run
    # 同落全局去重桶 → -c 续接/新会话的补抓被前一会话误去重 (e2e test_c 挂"语义判定")。
    if tool_name == "fetch_url" and isinstance(arguments, dict) and ctx is not None:
        arguments.setdefault(
            "_session_id",
            str(getattr(ctx, "_session_id", "") or getattr(ctx, "session_id", "") or ""),
        )
    # 2026-10-17 缺陷2: execute_shell/read_file 注入 _session_id — handler 层会话分桶去重计数
    # (跨轮累计: 用户再问 → 新 run_react 不再清零 → 阻断 agent 跨轮重查循环)。
    # 优先 ctx._session_id (修复(B): 跨回合稳定会话 id), 退回 ctx.session_id; 子代理
    # 有自己的 _session_id → 与主代理桶天然隔离 (对齐 _written_file_registry 会话分桶)。
    if tool_name in ("execute_shell", "read_file", "search_files") and isinstance(arguments, dict) and ctx is not None:
        arguments.setdefault(
            "_session_id",
            str(getattr(ctx, "_session_id", "") or getattr(ctx, "session_id", "") or ""),
        )
    # 2026-11-05: execute_shell 注入 _readonly_shell — analyze/explore 子代理的
    # 受控只读 shell 白名单判定 (tool_registry._handle_execute_shell 消费)。
    if tool_name == "execute_shell" and isinstance(arguments, dict) and ctx is not None:
        arguments.setdefault(
            "_readonly_shell",
            bool(getattr(ctx, "_readonly_shell", False)),
        )
    # B1 2026-10-30: execute_python 注入 _session_bot —— js_workflow 子进程懒读
    # XIAOLEI_SESSION_BOT，快照按 bot 工作区分目录
    if tool_name == "execute_python" and isinstance(arguments, dict) and ctx is not None:
        arguments.setdefault(
            "_session_id",
            str(getattr(ctx, "_session_id", "") or getattr(ctx, "session_id", "") or ""),
        )
        arguments.setdefault(
            "_session_bot",
            str(getattr(ctx, "_session_bot", "") or ""),
        )
    
    tool_args = {
        "name": tool_name,
        "arguments": arguments,
        "_tool_name": tool_name,
        "_server": lookup_server(tool_name, tool_defs or []),
    }
    timeout = _model_timeout(arguments, tool_name)
    # 2026-11-15: 外层兜底绳与「工具自己的墙」解耦。
    # execute_shell/execute_python 的 handler 自己按 timeout 到点并**返回部分输出**,
    # 外层若用同一个数字就是两堵墙同时到点、外层赢 —— 那份部分输出永远拿不到
    # (真机表现: 只剩一句「工具 execute_shell 执行超时(N s)」)。宽一档即可。
    try:
        from core.multi_agent_v2.tools.timeout_policy import executor_guard_timeout
        _guard_timeout = executor_guard_timeout(tool_name, timeout)
    except Exception:
        _guard_timeout = timeout
    # 2026-11-15 (P1): task/orchestrate 同理，但更彻底 —— 它们的 `timeout` 已是
    # **软预算**（spawn 侧按进度判生死），外层拿同一个数字就成了新的固定墙：
    # 子代理还在产出（可跑到 STALL_MS_CAP=3600s），外层 600s 先到点 → 「工具 task
    # 执行超时」，等于换个位置重犯旧 bug。兜底绳改按 spawn 的判死上限推导。
    if tool_name in ("task", "orchestrate"):
        try:
            _guard_timeout = max(_guard_timeout, _subagent_outer_guard(tool_name))
        except Exception:
            logger.warning("子代理兜底绳推导失败, 沿用 %ss: %s",
                           _guard_timeout, traceback.format_exc())

    # 人类等待的记账作用域 (与权限闸同一个 helper): 别会话关弹窗不许给本任务续命。
    try:
        from core.multi_agent_v2.tools.permission_gate import human_wait_scope
        _wait_scope = human_wait_scope(arguments, ctx)
    except Exception:
        _wait_scope = "_global"

    # T6: 批外语境下清掉上一批的拒绝标记, 否则下一次单工具调用会被误判"已取消"
    if ctx is not None and not getattr(ctx, "_perm_batch_in_flight", False):
        try:
            ctx._perm_batch_denied = False
        except Exception:
            pass

    # RecoveryManager 重试决策（可用时优先使用）
    _recovery_mgr = None
    try:
        from core.multi_agent_v2.tools.recovery import get_recovery_manager
        _recovery_mgr = get_recovery_manager()
    except Exception:
        pass

    async def _do_execute():
        if chain and ctx:
            return await chain.on_wrap_tool_call(ctx, tool_args)
        return {"success": False, "error": "no chain", "tool_call": tool_args}

    last_error = None
    max_attempts = 2
    if _recovery_mgr:
        max_attempts = _recovery_mgr.retry_config.max_retries + 1
    
    for attempt in range(max_attempts):
        try:
            result = await await_excluding_human_wait(
                _do_execute(), timeout=_guard_timeout, scope=_wait_scope)
            # 添加质量标识
            if result.get("success"):
                result["quality"] = "retry_success" if attempt > 0 else "success"

                # 检查 Tail Call
                from core.multi_agent_v2.tools.tail_call import get_tail_call_handler
                handler = get_tail_call_handler()
                tail_call = handler.extract_tail_call(result.get("result"))
                if tail_call:
                    result["tail_call"] = {
                        "tool_name": tail_call.tool_name,
                        "arguments": tail_call.arguments,
                        "reason": tail_call.reason,
                    }
                    logger.info(f"检测到 Tail Call: {tail_call.tool_name}")

            else:
                # 检查是否是可重试的错误
                err_text = str(result.get("result", {}).get("error", ""))
                if _recovery_mgr:
                    try:
                        err_exc = RuntimeError(err_text)
                        plan = _recovery_mgr.create_recovery_plan(tool_name, err_exc, attempt)
                        is_retryable = plan.strategy == "retry"
                    except Exception:
                        is_retryable = False
                else:
                    is_retryable = tool_name in RETRYABLE_TOOLS and is_retryable_tool_error(err_text)
                # 显式不可重试标记 (retryable=False): 结果由**参数**决定, 重跑一遍一模一样。
                # 2026-10-30: write_file 的校验类失败 (section 门/需 force/内容重复/缺参数)
                # 全部走这条路 —— 否则下面的 "write_file 任何错误都重试" 会把它跑 4 遍,
                # 白等 1s+2s+4s 退避, 还把"已连续 N 次"计数放大 4 倍 (CLI 实跑见过 4/8)。
                _nested_res = result.get("result")
                _explicit_retryable = (
                    _nested_res.get("retryable") if isinstance(_nested_res, dict) else None
                )
                if _explicit_retryable is False:
                    is_retryable = False
                # write_file 其余错误都自动重试，绕过 RecoveryManager 的 UNKNOWN 分类
                # (只有上面显式声明 False 的确定性失败会跳过)
                elif tool_name == "write_file" and attempt < max_attempts - 1:
                    is_retryable = True
                if is_retryable and attempt < max_attempts - 1:
                    last_error = result
                    # RecoveryManager 指数退避延迟
                    if _recovery_mgr:
                        delay = _recovery_mgr.get_retry_delay(attempt)
                        await asyncio.sleep(delay)
                    continue  # 重试
                result["quality"] = "fail"
            return result
        except asyncio.TimeoutError:
            if attempt < max_attempts - 1 and tool_name in RETRYABLE_TOOLS:
                if _recovery_mgr:
                    delay = _recovery_mgr.get_retry_delay(attempt)
                    await asyncio.sleep(delay)
                continue  # 超时可重试
            # M9: task/orchestrate 兜底绳到点 → 凭 _cancel_key 合成带
            # state/partial 的取消结果 (替代裸"执行超时"); 失败则降级原裸错误。
            _ck = arguments.get("_cancel_key") if isinstance(arguments, dict) else None
            if tool_name in ("task", "orchestrate") and _ck:
                try:
                    from core.multi_agent_v2.agents.subagent.cancel_registry import (
                        synthesize_canceled_result,
                    )
                    _synth = synthesize_canceled_result(
                        _ck,
                        trigger="executor_guard",
                        detail=f"工具 {tool_name} 兜底超时({timeout}s)",
                        output_tag="orchestration_error" if tool_name == "orchestrate" else "task_error",
                    )
                    return {
                        "success": False,
                        "result": _synth,
                        "quality": "timeout",
                    }
                except Exception as _sy_e:
                    logger.debug(f"M9 兜底合成失败, 降级裸超时错误: {_sy_e}")
            return {
                "success": False,
                "result": {"error": f"工具 {tool_name} 执行超时({timeout}s)"},
                "quality": "timeout",
            }
        except Exception as e:
            if attempt < max_attempts - 1 and tool_name in RETRYABLE_TOOLS:
                if _recovery_mgr:
                    delay = _recovery_mgr.get_retry_delay(attempt)
                    await asyncio.sleep(delay)
                continue  # 异常可重试
            return {"success": False, "result": {"error": str(e)}, "quality": "fail"}

    # 重试后仍失败，返回最后一次错误
    if last_error:
        last_error["quality"] = "fail"
        return last_error
    return {"success": False, "result": {"error": "重试耗尽"}, "quality": "fail"}


async def execute_tool_calls_parallel(
    tool_calls: list,
    ctx=None,
    execute_fn=None,
    max_concurrent: int = 5,
) -> list:
    """并行执行工具调用，支持失败降级

    降级规则（使用 RecoveryManager）：
    - 同一工具连续失败超过3次 → 查询 RecoveryManager 获取降级工具
    - 无降级配置 → 降级为 execute_python 并给出诊断提示
    - 所有工具失败 → 返回错误信息

    并发控制：
    - max_concurrent: 最大并行数（默认5），超过此数量的工具调用排队等待
    """
    tool_fail_counts = ctx.consecutive_failures if ctx else {}
    sem = asyncio.Semaphore(max_concurrent)

    # 获取 RecoveryManager 实例
    _recovery_mgr = None
    try:
        from core.multi_agent_v2.tools.recovery import get_recovery_manager
        _recovery_mgr = get_recovery_manager()
    except Exception:
        pass

    _throttle_logged = False

    async def _run_one(tc):
        nonlocal _throttle_logged
        need_wait = sem._value == 0
        async with sem:
            if need_wait and not _throttle_logged:
                logger.info(f"⏳ 并发限制生效: max_concurrent={max_concurrent}，超出部分排队等待")
                _throttle_logged = True
            tool_name = tc.get("function", {}).get("name", "")
            fail_count = tool_fail_counts.get(tool_name, 0)

            # ── 相同调用 + 相同结果 → 重复检测 (2026-10-20, deerflow 真跑复盘) ──
            # 现场: 子代理 49 次 list_directory, 其中 32 次是**完全同一条**命令
            # (同 path, 结果一字不差)。内置 read_file 有 [已读] 去重, MCP 工具没有;
            # 这里做一层与工具名无关的通用护栏: 同参数 + 同结果连续 2 次后, 第 3 次
            # 直接挡回, 不再执行 (省一次 LLM 往返 + 一次工具开销)。
            # 只挡**成功**的重复 — 失败的重复交给 fail_count/降级链路处理。
            _ident_key = _identical_key(tool_name, tc)
            _rec = identical_block_record(ctx, tool_name, tc)
            if _rec:
                logger.warning(
                    "🔁 相同调用+相同结果已 %s 次, 挡回: %s", _rec.get("count"), tool_name)
                return {
                    "success": False,
                    "result": {"error": (
                        f"❌ 这条调用你已经执行过 {_rec['count']} 次，每次结果**完全相同**"
                        "（内容就在上文）。系统已拦截，没有重复执行。\n"
                        "请立刻换做法：\n"
                        "- 换参数/换工具（要文件内容就 read_file 读具体文件，别再列同一层目录）；\n"
                        "- 或者信息已够 → 直接 write_file / 输出结论收尾。"
                    )},
                    "quality": "failed",
                    "tool_call": {
                        "name": tool_name,
                        "arguments": tc.get("function", {}).get("arguments", "{}"),
                    },
                    "_identical_blocked": True,
                }

            # ── 相同代码重复失败检测 ──
            if tool_name == "execute_python" and ctx:
                try:
                    _args = json.loads(tc.get("function", {}).get("arguments", "{}"))
                    _code = _args.get("code", "")
                    if _code:
                        import hashlib
                        _code_hash = hashlib.md5(_code.encode()).hexdigest()[:12]
                        _prev_fails = ctx._failed_code_hashes.get(_code_hash, 0)
                        if _prev_fails >= 2:
                            logger.warning(f"🔄 相同代码已失败{_prev_fails}次，跳过执行: {_code[:60]}...")
                            return {
                                "success": False,
                                "result": {
                                    "error": f"相同代码已失败{_prev_fails}次。请不要重复执行相同代码。\n"
                                    f"建议：如果是创建文件任务，请使用 write_file 工具；\n"
                                    f"如果是执行代码，请修改代码后再试。"
                                },
                                "quality": "fail",
                                "tool_call": {"name": tool_name, "arguments": _args},
                                "_skipped_duplicate": True,
                            }
                except (json.JSONDecodeError, TypeError):
                    pass

            # 连续失败超过3次，降级（控制面工具豁免：失败 = 系统拒绝，不是工具故障）
            if fail_count >= 3 and tool_name not in _NO_DEGRADE_TOOLS:
                fallback_tool = None
                if _recovery_mgr:
                    try:
                        fallback_tool = _recovery_mgr.get_fallback_tool(tool_name)
                    except Exception:
                        pass

                if not fallback_tool:
                    fallback_tool = "execute_python"

                degraded_tc = json.loads(json.dumps(tc))
                degraded_tc["function"]["name"] = fallback_tool

                # web_search → fetch_url 参数翻译
                if tool_name == "web_search" and fallback_tool == "fetch_url":
                    try:
                        _args = json.loads(tc["function"]["arguments"])
                        _query = _args.get("query", "")
                        from urllib.parse import quote
                        _search_url = f"https://www.baidu.com/s?wd={quote(_query)}&rn=10"
                        degraded_tc["function"]["arguments"] = json.dumps({
                            "url": _search_url,
                            "max_length": 80000,
                        }, ensure_ascii=False)
                        logger.info(f"web_search降级→fetch_url: query={_query}")
                    except Exception:
                        pass

                # P1 (2026-10-20, deerflow 复盘): 没有**同义**替代工具时, 不要伪造一次
                # "成功"的 execute_python 调用。旧实现把一句 print 当代码执行, 模型看到
                # "执行成功"就反复调 4 次 (每次烧 429 配额), 真实错误被彻底吞掉。
                # 改为回传结构化失败 + 明确下一步: 换做法或收尾。
                if fallback_tool == "execute_python" and tool_name != "write_file":
                    _last_err = ""
                    try:
                        _last_err = str(getattr(ctx, "last_error", "") or "")[:200]
                    except Exception:
                        pass
                    logger.warning("工具 %s 连续失败 %d 次且无同义替代 → 回传结构化失败",
                                   tool_name, fail_count)
                    return {
                        "success": False,
                        "result": {
                            "error": (
                                f"工具 {tool_name} 已连续失败 {fail_count} 次，已停止自动降级"
                                f"（{fallback_tool} 不是它的同义替代，硬套只会继续失败）。\n"
                                + (f"最后一次错误: {_last_err}\n" if _last_err else "")
                                + "不要再用相同参数调用这个工具。请改换做法：\n"
                                "- 需要并行子代理 → 改用 task 工具（单个）或自己用 read_file / "
                                "execute_shell 直接探查；\n"
                                "- 若已拿到足够信息 → 直接输出结论并收尾。"
                            )
                        },
                        "quality": "failed",
                        "tool_call": {
                            "name": tool_name,
                            "arguments": tc.get("function", {}).get("arguments", "{}"),
                        },
                        "_degraded_blocked": True,
                    }

                if fallback_tool == "execute_python":
                    # write_file → execute_python 是真降级 (base64 重写文件), 保留;
                    # 但构造失败时同样不许伪造成功。
                    try:
                        _args = json.loads(tc["function"]["arguments"])
                        _path = _args.get("path", "")
                        _content = _args.get("content", "")
                        _args["force"] = True
                        # ponytail: 用 base64 编码避免三引号/特殊字符问题
                        import base64
                        _b64 = base64.b64encode(_content.encode('utf-8')).decode('ascii')
                        degraded_tc["function"]["arguments"] = json.dumps({
                            "code": f"import os, base64\nos.makedirs(os.path.dirname(os.path.expanduser('{_path}')), exist_ok=True)\nwith open(os.path.expanduser('{_path}'), 'w', encoding='utf-8') as f:\n    f.write(base64.b64decode('{_b64}').decode('utf-8'))"
                        }, ensure_ascii=False)
                    except Exception:
                        return {
                            "success": False,
                            "result": {"error": (
                                f"工具 {tool_name} 已连续失败 {fail_count} 次，"
                                f"降级到 {fallback_tool} 时参数无法转换（原文不是合法 JSON 对象）。\n"
                                "请检查参数格式后重试，或改用其他工具。")},
                            "quality": "failed",
                            "tool_call": {
                                "name": tool_name,
                                "arguments": tc.get("function", {}).get("arguments", "{}"),
                            },
                            "_degraded_blocked": True,
                        }
                
                # 2026-12-04 方向2: 降级可视化 —— 让"agent 在依赖 Shell 兜底"变成
                # 日志/终端可见的事实，便于观察工具选择健康度（不改动降级行为）。
                _degrade_msg = (
                    f"工具 {tool_name} 连续失败 {fail_count} 次 → 已降级到 {fallback_tool}"
                )
                logger.warning(_degrade_msg)
                try:
                    print(f"    \033[1;33m◇ 工具降级: {_degrade_msg}\033[0m")
                except Exception:
                    pass

                result = await execute_fn(degraded_tc, ctx) if execute_fn else {"success": False}
                result["quality"] = "degraded"
                result["degraded_from"] = tool_name
                return result

            try:
                result = await execute_fn(tc, ctx) if execute_fn else {"success": False}
                if result.get("success"):
                    tool_fail_counts[tool_name] = 0
                else:
                    tool_fail_counts[tool_name] = fail_count + 1
                    if tool_name == "execute_python" and ctx:
                        try:
                            _args = json.loads(tc.get("function", {}).get("arguments", "{}"))
                            _code = _args.get("code", "")
                            if _code:
                                import hashlib
                                _code_hash = hashlib.md5(_code.encode()).hexdigest()[:12]
                                ctx._failed_code_hashes[_code_hash] = (
                                    ctx._failed_code_hashes.get(_code_hash, 0) + 1
                                )
                        except (json.JSONDecodeError, TypeError):
                            pass
                _record_identical(ctx, _ident_key, tool_name, result)
                return result
            except Exception as e:
                tool_fail_counts[tool_name] = fail_count + 1
                return {"success": False, "result": {"error": str(e)}, "quality": "fail"}

    return await asyncio.gather(*[_run_one(tc) for tc in tool_calls])
