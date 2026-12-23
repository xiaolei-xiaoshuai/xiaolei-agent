"""AgentEventBus — 多智能体分屏 TUI 数据层事件契约 (阶段 A, 纯旁路)。

背景 (2026-10-12 设计, 见 Hermes执行记录-2026-10-12-多智能体分屏TUI前两件设计与代码摸底.md):
  子智能体的可观测状态 (state/phase/rounds/files_touched) 此前只落 JSON 检查点
  (persist_subagent_checkpoint), stdout 又被 spawn._push_stdout 缓冲、完成时经
  _drain_print_queue 折叠 3 行打印 —— TUI 拿不到"谁在跑 / 在做什么 / 成没成功"
  的结构化数据。本模块补上"核心层 → UI"的唯一事件通路。

分层红线 (与并行 TUI 渲染改动解耦, 渲染实现归 cli/ 侧同事):
  - 只依赖标准库, 不 import react_core / spawn / cli; 反向由渲染层经 get_event_bus()
    单向消费本模块。
  - publish 全程 best-effort: 订阅者异常逐个吞掉, 纯旁路, 不改变任何工具返回值 /
    状态机语义 (与 persist_subagent_checkpoint 同款旁路约定: 旁路失败绝不打断主流程)。
  - 前两件口径: 渲染层用 drain_recent() / agents() 拉取, 在完成时 / 轮次边界重绘,
    不承诺逐帧实时; "边跑边刷 + 并排多子代理" 是第三件, 本模块接口不阻塞该扩展。
  - agents() 返回 dict 快照 (对齐 spawn.list_agents 的消费习惯), 供子区卡片渲染;
    events 是唯一数据来源, 渲染层不再回读 spawn 检查点拼卡片。

用法 (核心层, 阶段 A.2 接线):
    from core.multi_agent_v2.agents.subagent.events import (
        EventKind, agent_from_ctx, args_summary, emit)

    # 工具执行包裹点 (tool_executor.execute_tool_call):
    sid, label, task = agent_from_ctx(ctx)
    emit(EventKind.TOOL_START, sid, label, task,
         tool=name, args_summary=args_summary(name, arguments))

用法 (渲染层):
    bus = get_event_bus()
    cards = bus.agents()                 # 子智能体活动区: 卡片数据 (排除 main, 倒序=最近活动)
    log = bus.drain_recent(50, sid)      # 聚焦某子代理的最近活动行 (sid=main 即主区步骤行)
"""

from __future__ import annotations

import json
import time
from collections import deque
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Deque, Dict, List, Optional
from urllib.parse import urlparse

from ..text_utils import extract_display_task


class EventKind(str, Enum):
    """7 种事件 kind — TUI 两区渲染的唯一分类来源。

    str Enum: 值可直接当字符串用 (EventKind.STATE == "state"), 与 LLM JSON 兼容。
    """

    STATE = "state"          # 生命周期: pending/running/completed/error/interrupted
    PHASE = "phase"          # phase_machine 阶段推进 (react/reflect/...)
    ROUND = "round"          # 轮次推进: rounds_done / max
    TOOL_START = "tool_start"
    TOOL_END = "tool_end"
    MESSAGE = "message"      # 子代理 stdout 行 (原样给主区行流)
    SAY = "say"              # 智能体本轮说的话 (assistant 文本) — 对话视图的内容主来源
    RESULT = "result"        # 终态详情: success/error/files
    THROTTLE = "throttle"   # LLM 429 限流退避 (纯旁路, 渲染层可据此提示用户)
    SESSION_START = "session_start"  # 新会话边界: 清除旧任务显示, 防 stale goal card


# 主代理约定 sid — 卡片与 drain 过滤共用 (渲染层按此区分"主对话区/子代理区")
MAIN_AGENT_SID = "main"

_ARGS_CAP = 80              # args_summary 单字段截断
_RESULT_CAP = 300           # result_summary 默认截断
# 2026-10-29: SAY 单条文本上限。对话视图是"读"的界面, 一条几百字够看;
# 环形缓冲 _RECENT_MAX=1000 条 × 600 字 ≈ 600KB 上界, 不会无界膨胀。
_SAY_CAP = 600
# C10: 按工具名分档 cap (web_search 信息密度高→400, read_file 内容量大→200)
_RESULT_CAP_BY_TOOL: Dict[str, int] = {
    "web_search": 400,
    "fetch_url": 400,
    "read_file": 200,
    "execute_shell": 200,
    "execute_python": 200,
    "write_todos": 400,
}
# 2026-11-15 用户现场: write_todos 的 data = "计数行 + 清单逐行" (多行)。
# 通用压平会把整个清单糊进 M1 单行; 这里按工具名声明"摘要取首行, 其余行进
# 展开区", 让时间线摘要行只显 "✅ 任务清单已更新 (N/M 完成)", 清单本体走 M2 展开。
# key 为工具名 (空串 = 不指定工具时的兜底), 值为 True 表示"多行取首行"。
_MULTI_LINE_FIRST_LINE: Dict[str, bool] = {"write_todos": True}
_RECENT_MAX = 1000          # drain_recent 环形缓冲上限 (内存有界)
_AGENTS_MAX = 64            # agent 快照上限 (超限按 last_ts 淘汰最旧)
_FILES_CAP = 10             # 快照里 files 列表上限
_TOOL_DUP_LRU = 32          # per-session tool_dup LRU 桶大小 (超限淘汰最旧)


@dataclass(frozen=True)
class AgentEvent:
    """单条结构化事件 — frozen, 构造后只读。

    kind 用 str 注解但约定传 EventKind 成员; label/task 允许空串
    (空串表示"不覆盖已有快照值", 见 _merge)。
    """

    ts: float
    agent_sid: str
    agent_label: str
    agent_task: str
    kind: str
    data: Dict[str, Any] = field(default_factory=dict)


def _clip(text: str, cap: int) -> str:
    """压平空白 + 超长截断 (末尾省略号)。"""
    flat = " ".join(text.split())
    if len(flat) <= cap:
        return flat
    return flat[: cap - 1] + "…"


def _tail(path: str) -> str:
    """路径尾 2 段 — 短且可读 (卡片不显示绝对长路径)。"""
    parts = [p for p in path.replace("\\", "/").split("/") if p]
    if len(parts) >= 2:
        return "/".join(parts[-2:])
    return path or "?"


def _host(url: str) -> str:
    """URL → 域名 (抓取类工具的人话摘要)。"""
    try:
        return urlparse(url).netloc or _clip(url, _ARGS_CAP)
    except ValueError:
        # urlparse 对非法 IPv6 括号等会抛 ValueError — 具体异常, 降级截断
        return _clip(url, _ARGS_CAP)


def args_summary(tool: str, arguments: Any) -> str:
    """工具参数 → 确定性人话短句 (零 LLM, 供主区步骤行 / 子区"当前动作")。

    入参边界即解析: arguments 非 dict 直接退回 tool 名 (LLM JSON 解析产物不保证形状)。
    """
    if not isinstance(arguments, dict):
        return tool
    if tool == "read_file":
        return f"读 {_tail(str(arguments.get('path', '')))}"
    if tool in ("write_file", "edit_file"):
        return f"写 {_tail(str(arguments.get('path', '')))}"
    if tool == "execute_shell":
        return _clip(str(arguments.get("command", "")), _ARGS_CAP)
    if tool == "execute_python":
        return f"执行代码 {len(str(arguments.get('code', '')))} 字"
    if tool == "web_search":
        return f"搜索 {_clip(str(arguments.get('query', '')), _ARGS_CAP)}"
    if tool == "fetch_url":
        return f"抓取 {_host(str(arguments.get('url', '')))}"
    if tool == "task":
        # 派子代理 (前台/后台) — 人话: 派 [profile] 任务描述
        return _clip(f"派子代理 [{arguments.get('agent', 'general')}] "
                     f"{str(arguments.get('description', ''))}", _ARGS_CAP)
    if tool == "orchestrate":
        # DAG 编排 — 报任务数 (完整 DAG 结构走 spawn 侧 orch 事件, 摘要不展开)
        _tasks = arguments.get("tasks")
        return f"编排 {len(_tasks)} 任务" if isinstance(_tasks, (list, tuple)) else "编排任务"
    if tool in ("followup_task", "interrupt_agent"):
        return _clip(f"{tool} #{str(arguments.get('session_id', ''))[:8]}", _ARGS_CAP)
    # 未知工具兜底: tool + 最像"目标"的字段 (path/query/url/file_path)
    # path/file_path 走 _tail (与读写工具一致, 卡片不显示绝对长路径), 其余原样
    for key in ("path", "query", "url", "file_path"):
        if arguments.get(key):
            value = str(arguments[key])
            if key in ("path", "file_path"):
                value = _tail(value)
            return _clip(f"{tool} {value}", _ARGS_CAP)
    return tool


def _raw_args(arguments: Any) -> str:
    """工具原始参数 → 展开用的第一手原文 (M2 弹窗逐行展开: RAW 段)。

    dict 走 JSON 确定性序列化 (单行, 中文可读); 非 dict 原样压平。空 → ""。
    展示层字段, 与 tool 返回契约无关。
    """
    if arguments is None:
        return ""
    if isinstance(arguments, dict):
        import json as _json
        try:
            return " ".join(_json.dumps(arguments, ensure_ascii=False).split())
        except (TypeError, ValueError):
            return " ".join(str(arguments).split())[:240]
    return " ".join(str(arguments).split())


def result_summary(success: Any, result: Any, tool_name: str = "") -> str:
    """工具结果 / 子代理 result → 首行截断摘要 (成败由 success 着色, 摘要只做展示)。

    dict 不再 str() 字面化 (M2: 弹窗里 "— {ok: True, data:…}" 噪声即此):
    按优先级取首行人话 — result.content[0].text (LLM 消息形态) →
    result.data / result.text / result.content, 全落空才退 str() 兜底。
    C10: tool_name 非空时按分档 cap 截断 (web_search/fetch_url 400, read_file 200, 默认 300)。
    """
    cap = _RESULT_CAP_BY_TOOL.get(tool_name, _RESULT_CAP) if tool_name else _RESULT_CAP
    # 2026-10-16 根因修复: execute_shell 等 handler 规范返回 {"result": {"content":[...]}}
    # 双层壳 — 顶层只有 "result" key, 旧代码 content/data/text 全落空 → 整 dict str() 字面 dump。
    # 递归剥 "result" 壳直到出现可读 payload (content/data/text/error/str)。
    while isinstance(result, dict) and "result" in result \
            and isinstance(result["result"], (dict, list, str)):
        result = result["result"]
        # content[0].text 是 LLM 消息原文, 剥到它即止; 再剥会把 LLM 自己的壳混进来
        if isinstance(result, dict) and ("content" in result or "error" in result):
            break
    if isinstance(result, dict):
        # 1) 先取 content[0].text (LLM 消息形态) — content 是 list, 独立于 key 循环
        text = ""
        content = result.get("content")
        if isinstance(content, list):
            for item in content:
                if isinstance(item, dict) and item.get("text"):
                    text = str(item.get("text"))
                    break
        # 2) content 为空串/缺失时退 key 优先 data/text (content 已在上面单独取过, 不再进循环)
        if not text:
            for key in ("error", "data", "text"):
                v = result.get(key)
                if isinstance(v, str) and v:
                    text = v
                    break
                if isinstance(v, dict) and v.get("message"):
                    text = str(v["message"])
                    break
        # 3) 全落空才 str() 兜底
        if not text:
            text = str(result if result is not None else "")
    else:
        text = str(result if result is not None else "")
    # 2026-11-15: 多行结果 (write_todos 的清单逐行) — 摘要取首行, 不压平整段。
    # 首行 = "✅ 任务清单已更新 (N/M 完成)"; 清单本体留给 M2 展开区 (raw_output)。
    if _MULTI_LINE_FIRST_LINE.get(tool_name or "") and "\n" in text:
        text = text.split("\n", 1)[0].strip()
    # 记录截断前原长, 仅当原长 > cap 才加截断标记 (修 C1 边界误标)
    orig_len = len(" ".join(text.split()))
    text = _clip(text, cap)
    if not text:
        return "完成" if success else "失败(无详情)"
    if orig_len > cap:
        text = f"{text} […已截]"
    return text


# M2 逐行展开: 单段 RAW 块行数/单行宽 上限 (超出的部分截断, 弹窗不再无限长)
_EXPAND_LINES = 12
_EXPAND_LINE_CAP = 120
_EXPAND_CAP = 160           # raw_output 摘要截断 (展开块内 OUTPUT 段上限)


def _think_seconds(v: Any) -> str:
    """思考耗时 → "Xs" 展示文本 (负值/缺省归零; <1s 显示 0s, 两位一收拢)。"""
    try:
        s = float(v or 0)
    except (TypeError, ValueError):
        s = 0.0
    return f"{max(0.0, s):.0f}s"


def _stat_fields(bus: "AgentEventBus", key: str) -> Dict[str, Any]:
    """bus 快照读出的字段 (键缺省 0/"-"), 渲染层永不 TypeError。"""
    s = bus.stats().get(key) or {}
    return {
        "tool_total": int(s.get("tool_total", 0) or 0),
        "tool_ok": int(s.get("tool_ok", 0) or 0),
        "tool_fail": int(s.get("tool_fail", 0) or 0),
        "rounds_done": int(s.get("rounds_done", 0) or 0),
        "max_rounds": int(s.get("max_rounds", 0) or 0),
        "think_s": float(s.get("think_s", 0.0) or 0.0),
        "tool_dup": int(s.get("tool_dup", 0) or 0),
    }


def main_spawn_segment(bus: "AgentEventBus") -> str:
    """主段 "子代理x/y" 口径的**共享 helper** (2026-10-18 P2: 渲染层 fleet_view.sub_status_line
    原靠正则反解析主段文本拿此段 — 字符串契约变即静默 0/0; 现职能集中在此, 主/子段单一来源)。

    口径: x = main 自己 task/orchestrate 的 TOOL_END 计数; y = max(子区卡片数, x);
    双无 (x==0 且无卡片) → "子代理无" (C4: 未派子代理显示"无")。
    """
    main_spawn = 0
    for e in bus.drain_recent(_RECENT_MAX, MAIN_AGENT_SID):
        if e.kind == EventKind.TOOL_END and \
                str(e.data.get("tool", "")) in ("task", "orchestrate"):
            main_spawn += 1
    subs = [c for c in bus.agents() if not str(c.get("sid", "")).startswith("orch:")]
    total = len(subs)
    if main_spawn == 0 and total == 0:
        return "子代理无"
    return f"子代理{main_spawn}/{max(total, main_spawn)}"


def status_line(bus: "AgentEventBus", agent_sid: str = "") -> str:
    """M3 状态栏 — 一行六段: `思考Xs·工具N次·成功a/失败b·子代理x/y·轮次r/max`。

    口径 (与渲染层 fleet_view.status_lines 共用, 主/子区各取各段):
      思考  主段 = 该 key 思考累加; 子段 = 全体 (含主) 累加
      工具/成功/失败  取 key 自身
      子代理 x/y = 卡片区 (排除 main/orch 伪 sid): 终态 x / 全部 y;
                   主段显示 main 自己的 task/orchestrate TOOL_END 计数,
                   子段显示全体子代理终态 x/y (口径与卡片区一致)
      轮次  key 自身 rounds_done/max_rounds

    纯旁路: 只读快照, 缺字段一律 0/"-" 安全降级; 主代理段 agent_sid 缺省 "main"。
    """
    key = agent_sid or MAIN_AGENT_SID
    f = _stat_fields(bus, key)
    # 子代理段: 全体 (含 main) 思考累加
    think_all = 0.0
    for s in bus.stats().values():
        try:
            think_all += float(s.get("think_s", 0.0) or 0.0)
        except (TypeError, ValueError):
            pass
    # 子代理卡片区口径 (排除 main 与 orch 伪 sid, 与 fleet_view._sub_cards 同源)
    subs = [c for c in bus.agents() if not str(c.get("sid", "")).startswith("orch:")]
    total = len(subs)
    done = sum(1 for c in subs if c.get("state") in
               ("completed", "error", "idle_timeout", "interrupted"))
    # 主段: 单一来源 helper (含 main 自己派子代理的 TOOL_END 计数 + C4"无")
    tool_dup = int((bus.stats().get(key) or {}).get("tool_dup", 0) or 0)
    seg = []
    seg.append(f"思考{_think_seconds(f['think_s'])}")
    seg.append(f"工具{f['tool_total']}次")
    seg.append(f"成功{f['tool_ok']}/失败{f['tool_fail']}")
    if tool_dup > 0:
        seg.append(f"重复{tool_dup}")
    if key == MAIN_AGENT_SID:
        seg.append(main_spawn_segment(bus))
    else:
        if total == 0:
            seg.append("子代理无")
        else:
            seg.append(f"子代理{done}/{total}")
    seg.append(f"轮次{f['rounds_done']}/{f['max_rounds'] or '-'}")
    return "·".join(seg)


class AgentEventBus:
    """进程内事件总线 — 发布方=核心层, 订阅/拉取方=渲染层。

    非线程安全: 约定 asyncio 单线程 + TUI 同线程消费 (与 spawn/repl 现状一致)。
    可多实例; 生产用模块级 get_event_bus() 单例, 测试各自 new 保持隔离。
    """

    def __init__(self, recent_max: int = _RECENT_MAX) -> None:
        """recent_max: drain_recent 环形缓冲上限 (deque maxlen, 自动淘汰最旧)。"""
        self._recent: Deque[AgentEvent] = deque(maxlen=recent_max)
        self._subs: List[Callable[[AgentEvent], None]] = []
        self._agents: Dict[str, Dict[str, Any]] = {}
        # M3 状态栏计数 (纯旁路快照, 只读消费): 键 = 该 sid (主代理即 MAIN_AGENT_SID),
        # 值 = {tool_total, tool_ok, tool_fail, rounds_done, max_rounds, think_s}。
        # TOOL_END/ROUND 事件合并, reset() 清空 — 语义与 _agents 快照同源。
        self._stats: Dict[str, Dict[str, Any]] = {}
        # C8 tool_dup: per-sid LRU 记录最近 _TOOL_DUP_LRU 条 TOOL_START key (tool+args_hash),
        # 命中已见过的 key → _stats[sid]["tool_dup"] += 1; 状态栏显示"重复N"。
        self._tool_dup: Dict[str, "deque"] = {}

    def publish(self, event: AgentEvent) -> None:
        """best-effort: 落环形缓冲 + 合并 agent 快照 + 通知订阅者; 任何异常吞掉不外抛。

        红线: 绝不影响发布方主流程 (工具返回值 / 状态机语义不变)。
        """
        try:
            self._recent.append(event)
            self._merge(event)
        except Exception:  # noqa: BLE001 — 旁路约定: 对齐 persist_subagent_checkpoint
            return
        for callback in list(self._subs):
            try:
                callback(event)
            except Exception:  # noqa: BLE001 — 单个订阅者炸不影响其他订阅者/发布方
                continue

    def subscribe(self, callback: Callable[[AgentEvent], None]) -> None:
        """注册订阅者 (渲染层); 重复注册同对象仅保留一份。"""
        if callback not in self._subs:
            self._subs.append(callback)

    def unsubscribe(self, callback: Callable[[AgentEvent], None]) -> None:
        """注销订阅者; 未注册时静默。"""
        if callback in self._subs:
            self._subs.remove(callback)

    def drain_recent(self, limit: int = 50, agent_sid: str = "") -> List[AgentEvent]:
        """最近 limit 条 (可按 sid 过滤), 时间升序。UI 重绘时拉取。"""
        if limit <= 0:
            return []
        items = list(self._recent)
        if agent_sid:
            items = [e for e in items if e.agent_sid == agent_sid]
        return items[-limit:]

    def agents(self, running_only: bool = False) -> List[Dict[str, Any]]:
        """子代理卡片快照 (子区数据), 按最近活动倒序; **排除 MAIN_AGENT_SID**
        (主代理活动只走 drain_recent 供主区行流, 不出卡片)。

        每项: sid/label/task/state/phase/rounds/max_rounds/success/error/files/last_ts,
        编排成员另带 orch dict (batch/task_id/description/agent/depends_on/level)。
        伪 sid 约定: 编排 DAG 的**未起跑任务**用 `orch:{batch}:{tid}` 伪 sid 出卡片
        (真实子代理起跑后其真 sid 卡片接管, 伪 sid 卡片终态后由渲染层过滤)。
        running_only=True 只留 pending/running (跑完的卡片从"进行中"区消失)。
        """
        cards = [
            dict(a) for a in self._agents.values()
            if a.get("sid") != MAIN_AGENT_SID
        ]
        if running_only:
            cards = [a for a in cards if a.get("state") in ("pending", "running")]
        cards.sort(key=lambda a: float(a.get("last_ts", 0.0)), reverse=True)
        return cards

    def stats(self) -> Dict[str, Dict[str, Any]]:
        """M3 计数快照 (主/子代理各自一行); 渲染层纯读, 键缺省各字段 0。"""
        return {k: dict(v) for k, v in self._stats.items()}

    def reset(self) -> None:
        """清空缓冲 / 快照 / 订阅 (测试隔离与新会话重置用)。"""
        self._recent.clear()
        self._subs.clear()
        self._agents.clear()
        self._stats.clear()
        self._tool_dup.clear()

    # ── 内部: 快照合并 ──────────────────────────────────────

    def _merge(self, event: AgentEvent) -> None:
        """事件 → agent 快照合并 (UI 零 LLM 拼出卡片的唯一来源)。"""
        agent = self._agents.get(event.agent_sid)
        if agent is None:
            agent = {
                "sid": event.agent_sid,
                "label": event.agent_label,
                "task": event.agent_task,
                "state": "running",
                "phase": "",
                "rounds": 0,
                "max_rounds": 0,
                "success": None,
                "error": "",
                "files": [],
                "orch": None,
                "last_ts": event.ts,
            }
            self._agents[event.agent_sid] = agent
            self._evict()
        if event.agent_label:  # 空 label/task 不覆盖已有值
            agent["label"] = event.agent_label
        if event.agent_task:
            agent["task"] = event.agent_task
        agent["last_ts"] = event.ts
        kind, data = event.kind, event.data
        # orch 元数据 (编排 DAG 区数据): STATE/RESULT 可携带, 快照保留;
        # None 键缺省 = 不动已有值 (与空 label 同语义)
        orch = data.get("orch")
        if orch is not None:
            agent["orch"] = dict(orch) if isinstance(orch, dict) else None
        if kind == EventKind.STATE:
            agent["state"] = str(data.get("state", agent["state"]))
        elif kind == EventKind.PHASE:
            agent["phase"] = str(data.get("phase", ""))
        elif kind == EventKind.ROUND:
            agent["rounds"] = int(data.get("rounds_done", 0) or 0)
            agent["max_rounds"] = int(data.get("max", 0) or 0)
            # M3 状态栏计数 (纯旁路): 与快照同步写 _stats
            s = self._stats.setdefault(event.agent_sid, {})
            s["rounds_done"] = agent["rounds"]
            s["max_rounds"] = agent["max_rounds"]
            s["think_s"] = float(s.get("think_s", 0.0) or 0.0) + \
                (float(data.get("think_ms", 0.0) or 0.0) / 1000.0)
        elif kind == EventKind.RESULT:
            ok = bool(data.get("success", False))
            agent["success"] = ok
            # 显式 state 优先 (idle_timeout/interrupted 等非二值终态由 spawn 传入),
            # 缺省才按 success 二值化
            agent["state"] = str(data.get("state") or ("completed" if ok else "error"))
            agent["error"] = str(data.get("error", "") or "")
            agent["files"] = [str(f) for f in (data.get("files") or [])][:_FILES_CAP]
            # 2026-10-31: 交付物已落盘、自检没做齐 → "delivered_unverified"
            # (渲染层据此画「⚠ 已交付·缺自检」, 而不是一刀切「✗ 未完成」)
            agent["delivery"] = str(data.get("delivery", "") or "")
        elif kind == EventKind.TOOL_START:
            s = self._stats.setdefault(event.agent_sid, {})
            # C8: tool_dup 计数 — per-sid LRU (最近 _TOOL_DUP_LRU 条 key)
            try:
                _tool = str(data.get("tool", ""))
                _arg_sum = str(data.get("args_summary", ""))[:80]
                _key = f"{_tool}|{_arg_sum}"
                _d = self._tool_dup.setdefault(event.agent_sid, deque(maxlen=_TOOL_DUP_LRU))
                if _key in _d:
                    s["tool_dup"] = int(s.get("tool_dup", 0) or 0) + 1
                _d.append(_key)
            except Exception:
                pass
        elif kind == EventKind.TOOL_END:
            s = self._stats.setdefault(event.agent_sid, {})
            s["tool_total"] = int(s.get("tool_total", 0) or 0) + 1
            ok = bool(data.get("ok", data.get("success", False)))
            s["tool_ok"] = int(s.get("tool_ok", 0) or 0) + (1 if ok else 0)
            s["tool_fail"] = int(s.get("tool_fail", 0) or 0) + (0 if ok else 1)
        # MESSAGE / SAY: 只刷 last_ts (MESSAGE=主代理插话, SAY=智能体本轮发言)
        # —— 纯内容事件, 绝不覆写 state/rounds/success (否则失败态会被后续发言刷回 running)

    def _evict(self) -> None:
        """快照上限淘汰: 超 _AGENTS_MAX 按 last_ts 淘汰最旧, 防长会话内存无界。"""
        while len(self._agents) > _AGENTS_MAX:
            oldest = min(
                self._agents,
                key=lambda sid: float(self._agents[sid].get("last_ts", 0.0)),
            )
            del self._agents[oldest]


_bus: Optional[AgentEventBus] = None


def get_event_bus() -> AgentEventBus:
    """进程级单例 — 核心层 publish / 渲染层 subscribe 的同一入口 (单线程共用)。"""
    global _bus
    if _bus is None:
        _bus = AgentEventBus()
    return _bus


def agent_from_ctx(ctx: Any) -> "tuple[str, str, str]":
    """RunContext → (sid, label, task): 子代理用其 session_id, 主代理/无 ctx 落 MAIN_AGENT_SID。

    子代理的 label/task 不从 ctx 取 (ctx 无 profile) — 卡片这两个字段由 spawn 起跑
    STATE 事件建立, 此处返回空串即"不覆盖"。
    """
    if ctx is not None and getattr(ctx, "_is_subagent", False):
        sid = str(getattr(ctx, "session_id", "") or getattr(ctx, "_session_id", "") or "")
        return (sid or "subagent"), "", ""
    # 2026-10-26: 目标行只显示"这次要干什么" —— 旧写法直接 task_description[:80]，
    # 会把 `<之前的对话>` 的前 80 字当目标显示（现场 `▸ 目标 · <之前的对话>`）。
    task = extract_display_task(
        str(getattr(ctx, "task_description", "") or "")
    ) if ctx is not None else ""
    return MAIN_AGENT_SID, "main", task


def emit(kind: str, sid: str, label: str, task: str, **data: Any) -> None:
    """best-effort 构造并发布事件到全局总线 — 任何异常吞掉, 调用方零 try/except 样板。

    接线红线的统一收口: 调用点 (spawn/react_core/tool_executor) 全是热路径,
    事件旁路失败绝不允许改变主流程行为。
    """
    try:
        get_event_bus().publish(AgentEvent(time.time(), sid, label, task, kind, data))
    except Exception:  # noqa: BLE001 — 旁路红线: 绝不影响调用方主流程
        return


def say_from_ctx(ctx: Any, text: Any) -> None:
    """本轮 LLM 说的话 → SAY 事件 (对话视图的唯一内容来源)。

    2026-10-29: 此前总线只有 MESSAGE 带文本, 而 MESSAGE 只在 followup/interrupt
    两处发 —— 子代理自己说的话一个字都没进总线, 面板只能画轮次/工具名, 所以
    用户说"很抽象"。这里把每轮 assistant 文本发出来, 主代理 (MAIN_AGENT_SID)
    与子代理共用一条通路 (sid 由 agent_from_ctx 决定)。

    纯内容事件: 不改变 agents() 快照的 state/rounds/success, 只刷 last_ts。
    空文本不发 (避免空泡), 超长按 _SAY_CAP 截断 (环形缓冲内存有界)。
    """
    try:
        flat = " ".join(str(text or "").split())
        if not flat:
            return
        if len(flat) > _SAY_CAP:
            flat = flat[: _SAY_CAP - 1] + "…"
        sid, label, task = agent_from_ctx(ctx)
        emit(EventKind.SAY, sid, label, task, text=flat)
    except Exception:  # noqa: BLE001 — 旁路红线同上
        return
