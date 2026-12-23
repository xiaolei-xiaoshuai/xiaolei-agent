"""
中间件实现库 — 精简版

只保留核心中间件：
  - ReActDepthMiddleware       — 深度控制 + 连续失败检测
  - ReflectionMiddleware       — 定期反思，写入 temp_memory
  - KEPAMiddleware             — 知识沉淀 + 跨 Agent 共享（SharedBus）
  - LoopDetectionMiddleware    — 双层循环检测：哈希 + 频率
  - ClarificationMiddleware    — 拦截澄清请求，中断等待用户确认
  - TodoMiddleware             — 防止 agent 在有未完成任务时过早退出
  - PermissionMiddleware       — 三级权限控制 + Shell 命令安全检查
  - HookMiddleware             — 工具调用前后 Hook 拦截器
"""

import asyncio
import hashlib
import json
import logging

from core.multi_agent_v2.tools.json_util import safe_parse_json
# 2026-10-07 P1+P2: 澄清选项解析 (core 零 UI, 只依赖标准库 re)
from core.multi_agent_v2.agents.clarification_options import parse_numbered_options
import os
import re
import time
from typing import Any, Callable, Dict, List, Optional

from .middleware import BaseMiddleware, RunContext, HookResult

logger = logging.getLogger(__name__)

KEPA_PREFIX = "── KEPA 分析 ──"


# ════════════════════════════════════════════════════════════════
# ReActDepthMiddleware — ReAct 深度控制
# ════════════════════════════════════════════════════════════════

class ReActDepthMiddleware(BaseMiddleware):
    """追踪 ReAct 深度，防止无限循环 + 检测连续失败"""
    HOOKS = ("on_llm_invoke", "on_tool_end")

    MAX_DEPTH = 30

    async def on_llm_invoke(self, ctx: RunContext) -> None:
        max_depth = max(self.MAX_DEPTH, ctx.max_iterations)
        if ctx.react_depth > max_depth:
            ctx.interrupted = True
            logger.warning(f"ReAct 深度超过 {max_depth}，终止执行")

    async def on_tool_end(self, ctx: RunContext) -> None:
        if ctx.tool_results:
            last = ctx.tool_results[-1]
            tc = last.get("tool_call", {})
            name = tc.get("name", "")
            if name and not last.get("success"):
                ctx.consecutive_failures[name] = ctx.consecutive_failures.get(name, 0) + 1
            elif name:
                ctx.consecutive_failures[name] = 0


# ════════════════════════════════════════════════════════════════
# ReflectionMiddleware — 执行反思
# ════════════════════════════════════════════════════════════════

class ReflectionMiddleware(BaseMiddleware):
    """定期对执行结果进行反思，沉淀经验到 temp_memory"""
    HOOKS = ("on_tool_end",)

    REFLECTION_INTERVAL = 3  # 每 N 轮反思一次

    async def on_tool_end(self, ctx: RunContext) -> None:
        if ctx.iteration < 2:
            return
        if ctx.iteration % self.REFLECTION_INTERVAL != 0:
            return

        recent = ctx.tool_results[-self.REFLECTION_INTERVAL:]
        success = sum(1 for r in recent if r.get("success"))
        total = len(recent)

        reflection = {
            "iteration": ctx.iteration,
            "success_rate": success / total if total > 0 else 0,
            "total_calls": len(ctx.tool_results),
            "timestamp": time.time(),
        }
        ctx.reflection_history.append(reflection)

        if success == 0 and total > 0:
            logger.warning(f"反思: 连续 {total} 次工具调用全部失败")
            if self.agent:
                self.agent.temp_memory["reflection"] = {
                    "problem": f"连续 {total} 次工具调用全部失败",
                    "tools_used": [r.get("tool_call", {}).get("name", "?") for r in recent],
                    "suggestion": "换工具或直接回答",
                    "iteration": ctx.iteration,
                }


# ════════════════════════════════════════════════════════════════
# KEPAMiddleware — KEPA 闭环
# ════════════════════════════════════════════════════════════════

class KEPAMiddleware(BaseMiddleware):
    """KEPA 闭环 — 知识沉淀 + 跨 Agent 共享

    - on_tool_end: 从工具结果提取知识 → 存入 SharedBus 共享存储
    - on_llm_invoke: 查询 SharedBus 中的共享知识 → 注入到 LLM 提示词
    """
    HOOKS = ("on_llm_invoke", "on_tool_end", "on_finish")
    PROACTIVE_INTERVAL = 3  # 每 N 轮主动读一次 bus

    def __init__(self):
        super().__init__()
        self._injected_bus_keys: set = set()

    async def on_llm_invoke(self, ctx: RunContext) -> None:
        """注入 KEPA 分析（两种路径：异常触发 + 主动每 N 轮）"""
        if not ctx.profile.get("use_shared_bus"):
            return
        if not ctx.tool_results or ctx.iteration < 2:
            return

        total = len(ctx.tool_results)
        success = sum(1 for r in ctx.tool_results if r.get("success"))
        fail = total - success
        has_issues = fail >= 2 or (total >= 3 and success / total < 0.5)
        is_proactive = ctx.iteration % self.PROACTIVE_INTERVAL == 0

        if not has_issues and not ctx.last_error and not is_proactive:
            return

        try:
            shared, new_keys = await self._fetch_new_knowledge(ctx)
            evaluation_text = self._build_evaluation(ctx)
            planning_text = self._build_planning(ctx)

            lines = [f"\n{KEPA_PREFIX}"]
            if shared:
                lines.append(f"[跨Agent参考] {shared}")
            if has_issues or ctx.last_error:
                lines.append(f"评估: {evaluation_text}")
                lines.append(f"规划: {planning_text}")
            lines.append("──")
            kepa_text = "\n".join(lines)
            ctx.knowledge_context += kepa_text
            if len(ctx.knowledge_context) > 3000:
                ctx.knowledge_context = ctx.knowledge_context[-3000:]

            self._injected_bus_keys.update(new_keys)
        except Exception as e:
            logger.debug(f"KEPA 分析注入失败: {e}")

    async def _fetch_new_knowledge(self, ctx: RunContext):
        """从 SharedBus 获取新的（未被注入过的）知识
        
        Returns:
            (summary_text, new_keys_set)
        """
        try:
            from core.multi_agent_v2.infrastructure.shared_bus import get_shared_bus
            bus = get_shared_bus()

            relevant_tags = set()
            _flags = getattr(ctx, '_task_flags', None)
            if _flags:
                if _flags.get("search"):
                    relevant_tags.add("search")
                if _flags.get("code"):
                    relevant_tags.add("code")
                if _flags.get("report") or _flags.get("project_analysis"):
                    relevant_tags.add("analysis")
                if _flags.get("file_operation") or _flags.get("desktop_save") or _flags.get("edit"):
                    relevant_tags.add("file")
            else:
                desc_lower = ctx.task_description.lower()
                if any(kw in desc_lower for kw in ["搜索", "查询", "百度", "热搜", "search"]):
                    relevant_tags.add("search")
                if any(kw in desc_lower for kw in ["代码", "程序", "脚本", "code", "python"]):
                    relevant_tags.add("code")
                if any(kw in desc_lower for kw in ["数据", "分析", "统计", "data", "analysis"]):
                    relevant_tags.add("analysis")
                if any(kw in desc_lower for kw in ["文件", "写入", "保存", "file", "write"]):
                    relevant_tags.add("file")
            relevant_tags.add("kepa")

            if not relevant_tags:
                return "", set()

            snippets = []
            new_keys = set()
            for tag in relevant_tags:
                results = await bus.search_knowledge(tag)
                for key, entry in results.items():
                    if key in self._injected_bus_keys:
                        continue
                    meta = entry.get("meta", {})
                    summary = meta.get("summary", "")
                    source = meta.get("source", "")
                    if summary and len(str(summary)) > 10:
                        snippets.append(f"[{source}]: {summary[:200]}")
                        new_keys.add(key)
            if snippets:
                return " | ".join(snippets[:3]), new_keys
            return "", set()
        except Exception:
            return "", set()

    async def on_tool_end(self, ctx: RunContext) -> None:
        """工具执行后：提取知识 → 存入 SharedBus + temp_memory"""
        if not ctx.profile.get("use_shared_bus"):
            return
        if not ctx.tool_results:
            return

        try:
            from core.multi_agent_v2.infrastructure.shared_bus import get_shared_bus
            bus = get_shared_bus()

            for r in reversed(ctx.tool_results):
                if not r.get("success"):
                    continue
                tc = r.get("tool_call", {})
                name = tc.get("name", "")
                if not name:
                    continue

                result_str = str(r.get("result", ""))
                summary = result_str[:200]
                if len(summary) < 10:
                    continue

                tags = {"kepa"}
                if name in ("search", "fetch_url", "rag_search"):
                    tags.add("search")
                elif name in ("execute_python", "execute_shell"):
                    tags.add("code")
                elif name == "write_file":
                    tags.add("file")
                if "分析" in ctx.task_description or "analysis" in ctx.task_description:
                    tags.add("analysis")
                # 中文关键词 tag — 让 WorkAgent 用中文也能搜到
                import re
                cn_kw = set(re.findall(r'[一-鿟]{2,}', ctx.task_description)[:3])
                tags.update(cn_kw)

                key = f"kepa:{name}:{ctx.iteration}"
                source = ctx.profile.get("agent_id", "unknown")
                await bus.store_knowledge(key, {"result": summary, "tool": name},
                                          tags=tags, source=source, summary=summary)

                if self.agent:
                    self.agent.temp_memory["kepa_summary"] = {
                        "tool": name,
                        "summary": summary[:100],
                        "iteration": ctx.iteration,
                        "tags": list(tags),
                    }
                break
        except Exception as e:
            logger.debug(f"KEPA 知识沉淀失败: {e}")

    async def on_finish(self, ctx: RunContext) -> None:
        """执行完成：最终知识摘要到 SharedBus + 清理过期知识"""
        if not ctx.profile.get("use_shared_bus"):
            return
        if not ctx.final_answer:
            return
        try:
            from core.multi_agent_v2.infrastructure.shared_bus import get_shared_bus
            bus = get_shared_bus()
            source = ctx.profile.get("agent_id", "unknown")
            # B6 (T6): 这里是「可查询入口」的数据源 — 存界 (final 截 500 字控内存)
            # 保留, 但消费端不再把截断文本塞进下游 prompt (work_agent 注入块已改
            # 为 来源+知识键+query_peers 指针), 下游对等直连自取全量。
            await bus.store_knowledge(
                f"kepa:final:{source}",
                {"final": ctx.final_answer[:500]},
                tags={"kepa", "final"},
                source=source,
                summary=f"最终结果: {ctx.final_answer[:200]}",
            )
            # 任务结束，清理过期知识（默认30分钟）
            await bus.cleanup_old_knowledge()
        except Exception:
            pass

    def _build_evaluation(self, ctx: RunContext) -> str:
        if not ctx.tool_results:
            return "尚未开始执行，需要收集数据"
        success_rate = sum(1 for r in ctx.tool_results if r.get("success")) / max(len(ctx.tool_results), 1)
        if success_rate > 0.7:
            return "执行顺利，可继续当前策略"
        elif any(count >= 2 for count in ctx.consecutive_failures.values()):
            return "存在连续失败，建议切换方法"
        return "需要继续收集信息"

    def _build_planning(self, ctx: RunContext) -> str:
        if not ctx.tool_results:
            return "开始执行"
        fail_count = sum(1 for r in ctx.tool_results if not r.get("success"))
        if fail_count >= 3:
            return "连续失败，建议换用替代工具或直接输出结果"
        return "继续当前任务"


# ════════════════════════════════════════════════════════════════
# LoopDetectionMiddleware — 双层循环检测
# ════════════════════════════════════════════════════════════════

# 结果指纹去噪 (2026-10-24, Layer 1 进展锚定副产物)
#   "同一调用重复 N 次"要用结果判断有没有新信息, 但工具输出自带**自增计数器**
#   (`第 3 次读取` / `共 5 次调用` / 耗时 / 时间戳), 不剥掉会让"同一段反复读"
#   每次都算"新内容"→ 永远不判死。这里剥的只是元数据噪声, 不碰正文。
_DIGEST_NOISE_PATTERNS = (
    re.compile(r"第\s*\d+\s*次(?:读取|列出)"),
    re.compile(r"同一段第\s*\d+\s*次"),
    re.compile(r"[（(]已读\s*\d+\s*次[）)]"),
    re.compile(r"已读取\s*\d+\s*个不同文件[（(]共\s*\d+\s*次调用[）)]"),
    re.compile(r"共\s*\d+\s*次调用"),
    re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?"),
    re.compile(r"\b\d+\.\d+\s*s\b"),
)


def _digest_body(text: str) -> str:
    """剥掉自增/时间类噪声后的结果正文 (供"有没有新信息"比较)。"""
    out = str(text or "")
    for pat in _DIGEST_NOISE_PATTERNS:
        out = pat.sub("#", out)
    return out[:400]


# ═══ P0-2 进度感知失控兜底 (2026-11-29, ARC bench 14/15 根因 §3.4) 模块级单一来源 ═══
# 14/15 的 36 次 execute_python 大多各不相同 (改 solver / 换探针 = 合法迭代), 被
# 「累计 36 次纯计数墙」砍死。强停前看进度信号: ① 最近一个窗口内 ≥8 个 distinct
# 调用身份 (换着法试=推进) ② warn 基线以来有新文件写入。有进度 → 有界续期
# (最多 _CAP_MAX_EXTENSIONS 窗) + 续接指令; 真空转照旧强停。
_CAP_MAX_EXTENSIONS = 2
_PZ_WARN_RAISED_TOOLS = frozenset({"execute_python", "execute_shell"})
_PUZZLE_TASK_RE = re.compile(
    r"(?:谜题|puzzle|arc[-_ ]?agi|\bgrid\b|实验|experiment|探针|probe|试错|假设检验)",
    re.I,
)


def _total_cap_progress_enabled() -> bool:
    """P0-2 开关 (默认开; 0/off = 回滚纯计数旧行为)。每次判定读 env, 测试可切换。"""
    return os.environ.get("XIAOLEI_TOTAL_CAP_PROGRESS", "1") not in ("0", "off", "false", "no")


def _file_written_count(ctx) -> int:
    """ctx.task_progress 的 file_written 能力计数 (缺失/异常 = 0, 永不抛)。"""
    try:
        tp = getattr(ctx, "task_progress", None)
        caps = getattr(tp, "completed_capabilities", None) or []
        return sum(1 for c in caps if getattr(c, "kind", "") == "file_written")
    except Exception:
        return 0


class LoopDetectionMiddleware(BaseMiddleware):
    """多层循环检测：哈希 + 频率 + doom loop，防止工具调用死循环

    Layer 1: 滑动窗口内相同工具调用哈希重复检测 (参考 deerflow)
    Layer 2: 单工具累计调用频率检测（支持工具级阈值覆盖）
    Layer 3: Doom Loop 检测 — 同轮内相同工具重复 ≥3 次 (参考 opencode)
    Layer 4: MCP 错误结果重复检测
    Layer 5: 文件写入路径重复检测 — 2026-10-19 事实锚定: 只数"连续写同内容"
    Layer 6: 跨多轮工具调用模式循环检测 (6a 同文件读: 只数"连续无进展读";
             6b 目录语义循环: 目录输出无变化才累计)

    同时检测历史已执行工具（ctx.tool_results）和 LLM 刚生成待执行的工具
    （ctx._pending_tool_calls），避免晚一轮检测。
    """
    HOOKS = ("on_plan_check",)

    # 工具级频率阈值覆盖（参考 deerflow 的 per-tool config）
    TOOL_FREQ_LIMITS = {
        "read_file": {"warn": 30, "hard": 999},  # 不设硬上限
        "execute_shell": {"warn": 12, "hard": 25},
        "execute_python": {"warn": 6, "hard": 12},
        "web_search": {"warn": 8, "hard": 20},    # ponytail: 搜索分析类任务需要更多次
        "fetch_url": {"warn": 8, "hard": 20},
        # 2026-10-19 事实锚定重构: write_file 的真实循环判定已交给 Layer 5
        # ("连续写同内容"才计数)。Layer 2 的纯次数上限只保留为防失控兜底, 必须
        # 抬到"合法重写 (每次内容都在变)"之上 — 否则百度热搜任务里 LLM 逐段重写
        # 报告 (内容每次不同 = 有进展) 也会被"写 10 次"纯次数硬杀。阈值仍保留
        # 有限硬线, 与 read_file 的"Layer 6a 专管"分工一致。
        "write_file": {"warn": 12, "hard": 30},
        "edit_file": {"warn": 5, "hard": 10},
        "search_files": {"warn": 15, "hard": 30},
        "codegraph_explore": {"warn": 40, "hard": 80},
        "codegraph_files": {"warn": 40, "hard": 100},
    }

    def __init__(
        self,
        warn_threshold: int = 8,
        hard_limit: int = 20,
        tool_freq_warn: int = 8,
        tool_freq_hard_limit: int = 20,
        window_size: int = 50,
    ):
        self.warn_threshold = warn_threshold
        self.hard_limit = hard_limit
        self.tool_freq_warn = tool_freq_warn
        self.tool_freq_hard_limit = tool_freq_hard_limit
        self.window_size = window_size
        self._history: List[str] = []
        self._tool_freq: Dict[str, int] = {}
        # Layer 2 (2026-10-24): 按**调用身份**(工具名+归一化参数) 计数 —— 判"同一调用
        # 重复 N 次"而不是"同一工具被用 N 次"。后者会把"跑 25 条不同命令"误判成循环。
        self._call_freq: Dict[str, int] = {}
        self._warned_hashes: set = set()
        self._warned_tools: set = set()
        # Layer 4: error dedup — track error messages per tool
        self._tool_errors: Dict[str, List[str]] = {}
        self._warned_duplicate_errors: set = set()
        # Layer 6: 同文件 read 循环检测
        self._read_file_paths: Dict[str, int] = {}  # path → count
        self._warned_same_file: set = set()
        # B 修复 (2026-10-18): 记录"读失败/不存在"的文件路径 — 反复读一个不存在的
        # 文件 (或跨节点契约文件) 做存在性校验是合法探查, 不构成死循环, 撞 5 次阈值
        # 时降级为强制作结而非硬杀 (真死循环 = 反复读已存在的文件刷上下文)。
        self._read_fail_paths: set = set()  # paths whose read_file returned success=False
        # Layer 6b: 语义循环检测 — find+read 目录级追踪
        self._semantic_loop_states: Dict[str, Dict] = {}  # dir → {shell_count, read_count, last_read_files}
        self._warned_semantic_loops: set = set()  # dirs already warned
        # M6 压测修复(2026-09-23): 只统计"上次扫描后新增"的 tool_results,
        # 避免每轮 on_plan_check 重扫同一窗口 → 计数虚高 (M6: 7 个探查变体全被拦截)
        self._semantic_scan_offset = 0
        self._read_scan_offset = 0
        # 2026-10-19 事实锚定重构 (Layer 5): 写路径 → "连续无进展写" 计数
        # (只在结果含 "文件内容相同" 时 +1, 写成功且内容变化即清零)。
        self._write_no_progress: Dict[str, int] = {}
        self._warned_write_paths: set = set()
        self._write_scan_offset = 0
        # 2026-10-21 双计修复: pending 阶段的读先 +1 (让计数"早一轮可见"), 结果
        # 落账时必须先把这份暂记退回、再按结果判定, 否则**同一次读被记两次**
        # (pending +1 + 结果 +1) → 3 次无进展读就撞 hard@5 (真实事故:
        # config.yaml 无进展 count=5 → middleware_kill_plan 误杀分析型子代理)。
        self._pending_read_access: Dict[str, int] = {}
        # 历史被压缩/截断时 _read_scan_offset 会归零重扫, 用 id 去重防止同一条
        # 结果被二次入账 (字典对象仍挂在 ctx.tool_results 里, id 稳定不复用)。
        self._counted_read_result_ids: set = set()
        # 2026-10-24 进展锚定 (Layer 1): "同一调用重复 N 次"只有在**结果也没新信息**
        # 时才算死循环。同一个调用每次拿到不同内容 = 分段读大文件 / 翻页查询, 天然
        # 重复同一调用 —— 旧实现纯按次数硬杀, 正是"让我拆小段读"与"不许重复读"
        # 那条自相矛盾链的最后一环。
        self._call_result_digests: Dict[str, set] = {}
        self._digest_scan_offset = 0
        # P0-2 进度感知失控兜底 (2026-11-29, 14/15 决定性死因): 纯计数 36 墙强停前
        # 先看进度信号。三个新状态 (env XIAOLEI_TOTAL_CAP_PROGRESS=0 时整块旁路):
        self._cap_ext_count: Dict[str, int] = {}        # 工具名 → 已给续期窗数 (≤2)
        self._call_first_seen: Dict[str, Dict[str, int]] = {}  # 工具名 → {调用身份: 首现时总次数}
        self._cap_base_writes: Dict[str, int] = {}       # 工具名 → warn 时刻的 file_written 数
        self._puzzle_task_hit: Optional[bool] = None     # 任务文本是否命中谜题/实验类 (懒算一次)

    def _consume_provisional_read(self, path: str) -> None:
        """结果落账时退回 pending 阶段为同一路径暂记的那 1 次。"""
        n = self._pending_read_access.get(path, 0)
        if n <= 0:
            return
        if n == 1:
            self._pending_read_access.pop(path, None)
        else:
            self._pending_read_access[path] = n - 1
        cur = self._read_file_paths.get(path, 0)
        if cur > 0:
            self._read_file_paths[path] = cur - 1

    def reset_task_state(self):
        """任务开始时重置循环检测状态"""
        self._history = []
        self._tool_freq = {}
        self._call_freq = {}
        self._warned_hashes = set()
        self._warned_tools = set()
        self._tool_errors = {}
        self._warned_duplicate_errors = set()
        self._read_file_paths = {}
        self._warned_same_file = set()
        self._read_fail_paths = set()
        self._semantic_loop_states = {}
        self._warned_semantic_loops = set()
        self._semantic_scan_offset = 0
        self._read_scan_offset = 0
        self._write_no_progress = {}
        self._warned_write_paths = set()
        self._pending_read_access = {}
        self._counted_read_result_ids = set()
        self._call_result_digests = {}
        self._digest_scan_offset = 0
        self._write_scan_offset = 0

    # ── 进展锚定 (Layer 1): 同一调用重复时, 结果有没有新信息? ──────────────
    @staticmethod
    def _call_key(name: str, args) -> str:
        """(工具名, 规范化参数) → 调用身份键 (与 Layer 1 的哈希同粒度)。

        下划线开头的私有键 (`_session_id` 等执行期注入) 必须剔除: 它们只出现在
        已执行结果的参数里、不出现在 LLM 的 pending 参数里, 不剔就永远匹配不上。
        """
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except (json.JSONDecodeError, TypeError):
                pass
        if isinstance(args, dict):
            args = {k: v for k, v in args.items() if not str(k).startswith("_")}
        try:
            canon = json.dumps(args, sort_keys=True, ensure_ascii=False, default=str)
        except Exception:
            canon = str(args)
        return f"{name}\x00{canon}"

    @staticmethod
    def _read_path_key(name: str, args) -> str:
        """read_file 的"同文件"身份键 (忽略 offset/limit)。

        2026-10-25 真实会话根因: Layer 1 的哈希把 read_file 的行区间**分桶到 200 行**
        (见 _normalize_read_file_args), 于是"同一文件、不同 offset、同一 200 行块"的
        分段读会被算成**同一次调用**; 而 _repeats_had_new_info 却按**精确参数**查结果
        指纹 —— 新 offset 的 key 必然是空的 → 救不回来 → 第 5 段读被硬杀。
        现场: TASK.md/pipeline.py 各分 5 段读, 编辑一行都没发出去就被"相同工具调用
        重复 5 次"终止。分段读大文件正是这条 rescue 注释里要保护的场景。

        修法: 除精确 key 外, 再按 (工具, 绝对路径) 记一份指纹; 判定"有新信息"时看
        同路径是否出现过 >=2 种不同结果。同一次调用拿到同样结果仍只有 1 种 → 照杀。
        """
        if name != "read_file":
            return ""
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except (json.JSONDecodeError, TypeError):
                return ""
        if not isinstance(args, dict):
            return ""
        path = args.get("path") or args.get("filepath") or ""
        if not path:
            return ""
        try:
            path = os.path.abspath(os.path.expanduser(str(path)))
        except Exception:
            path = str(path)
        return f"{name}\x00path={path}"

    def _remember_digest(self, key: str, digest: str) -> None:
        """把一个结果指纹记进 key 桶 (有界: 512 身份 / 每桶 8 个)。"""
        if not key:
            return
        bucket = self._call_result_digests.get(key)
        if bucket is None:
            if len(self._call_result_digests) >= 512:
                self._call_result_digests.pop(next(iter(self._call_result_digests)), None)
            bucket = self._call_result_digests[key] = set()
        bucket.add(digest)
        while len(bucket) > 8:
            bucket.pop()

    def _record_call_digest(self, r: dict) -> None:
        """把一条已执行结果记到它对应调用身份键下 (只留少数不同结果用于判新信息)。"""
        tc = r.get("tool_call", {}) or {}
        name = tc.get("name", "")
        if not name:
            return
        args = tc.get("arguments", {})
        body = _digest_body(str(r.get("result", r.get("error", ""))))
        digest = hashlib.md5(body.encode("utf-8", "ignore")).hexdigest()
        self._remember_digest(self._call_key(name, args), digest)
        self._remember_digest(self._read_path_key(name, args), digest)

    def _repeats_had_new_info(self, pending_calls) -> bool:
        """本批重复调用里, 是否有"每次结果都不同"的 (有新信息 = 不是死循环)。"""
        for tc in pending_calls:
            fn = tc.get("function", {}) or {}
            name = fn.get("name", "")
            if not name:
                continue
            args = fn.get("arguments", "{}")
            for key in (self._call_key(name, args), self._read_path_key(name, args)):
                bucket = self._call_result_digests.get(key) if key else None
                if bucket and len(bucket) >= 2:
                    return True
        return False

    def _get_tool_limits(self, name: str) -> tuple:
        """获取工具级频率阈值（支持覆盖），参考 deerflow 的 per-tool config"""
        limits = self.TOOL_FREQ_LIMITS.get(name)
        if limits:
            return limits["warn"], limits["hard"]
        return self.tool_freq_warn, self.tool_freq_hard_limit

    # 单工具**总次数**的失控兜底倍数
    #   2026-10-24: Layer 2 的硬上限改为按"调用身份"(工具名+参数) 计数 (见 on_plan_check),
    #   于是"跑 25 条各不相同的命令"不再被误杀。但兜底不能因此消失: 参数每次都变、
    #   明显在空转的 (翻页/换写法) 仍要有有限上限 —— 定为同一调用阈值的 3 倍, 不是
    #   循环判定, 只是"别把 150 步总闸耗在一个工具上"的失控线。
    TOOL_FREQ_TOTAL_FACTOR = 3

    def _get_tool_total_hard(self, name: str) -> int:
        _warn, hard = self._get_tool_limits(name)
        return int(hard) * self.TOOL_FREQ_TOTAL_FACTOR

    # ── P0-2 进度感知失控兜底 (2026-11-29) ──
    def _cap_task_puzzle(self, ctx) -> bool:
        """任务文本是否命中谜题/实验类 (本实例懒算一次, 供 warn 抬档用)。"""
        if self._puzzle_task_hit is None:
            _t = str(getattr(ctx, "task_description", "") or "")[:500]
            self._puzzle_task_hit = bool(_PUZZLE_TASK_RE.search(_t))
        return self._puzzle_task_hit

    def _cap_distinct_recent(self, name: str, cur: int, total_hard: int) -> bool:
        """① 最近一个窗口 (total_hard 次) 内 ≥8 个 distinct 调用身份 → 换着法试 = 推进。"""
        firsts = self._call_first_seen.get(name) or {}
        if not firsts:
            return False
        _lo = cur - total_hard
        return sum(1 for _ff in firsts.values() if _ff > _lo) >= 8

    def _cap_writes_since_base(self, ctx, name: str) -> bool:
        """② warn 时刻基线以来出现新文件写入 (产出即推进)。基线未记 → False。"""
        _base = self._cap_base_writes.get(name)
        if _base is None:
            return False
        return _file_written_count(ctx) > _base

    def _cap_extend(self, name: str) -> bool:
        """有界续期: 最多 _CAP_MAX_EXTENSIONS 窗, 超了返 False (回硬停)。"""
        _ext = self._cap_ext_count.get(name, 0)
        if _ext >= _CAP_MAX_EXTENSIONS:
            return False
        self._cap_ext_count[name] = _ext + 1
        return True

    # 修复 #051: 删除 _PROFILE_THRESHOLDS / set_profile_thresholds
    # （完整实现但全仓零调用者，纯死代码。如需 profile 级阈值，
    #   在 spawn 时调用 LoopDetectionMiddleware.set_profile_thresholds() 即可——
    #   届时再恢复此表，不要保留无人调用的配置。）

    def _normalize_read_file_args(self, args: Dict) -> Dict:
        """read_file 参数归一化：将行区间分桶到 200 行块

        参考 deerflow 的 line-range bucketing
        """
        salient = {}
        for k, v in args.items():
            if k in ("path", "filepath"):
                salient[k] = v
            elif k in ("offset", "start_line", "end_line", "limit"):
                try:
                    val = int(v) if v else 0
                    bucket = (val // 200) * 200
                    salient[k] = f"{bucket}+"
                except (ValueError, TypeError):
                    salient[k] = v
        return salient

    def _hash_tool_calls(self, tool_calls: List[Dict]) -> str:
        """对一组工具调用取哈希，用于滑动窗口比较

        参考 deerflow：
        - read_file：行区间分桶到 200 行块，避免频繁换行误报
        - write_file/edit_file：完整参数哈希（含内容差异）
        - 其他工具：仅关键字段
        """
        items = []
        for tc in tool_calls:
            name = tc.get("function", {}).get("name", "")
            args_str = tc.get("function", {}).get("arguments", "{}")
            try:
                args = safe_parse_json(args_str) if isinstance(args_str, str) else args_str


            except (json.JSONDecodeError, TypeError):
                args = {}

            if name == "read_file":
                salient = self._normalize_read_file_args(args if isinstance(args, dict) else {})
            elif name in ("write_file", "edit_file"):
                salient = dict(args) if isinstance(args, dict) else {}
            else:
                salient = {
                    k: v
                    for k, v in (args if isinstance(args, dict) else {}).items()
                    if k in ("path", "url", "query", "command", "code")
                }

            items.append(
                f"{name}:{json.dumps(salient, sort_keys=True, default=str)}"
            )
        items.sort()
        blob = json.dumps(items, sort_keys=True)
        return hashlib.md5(blob.encode()).hexdigest()[:12]

    def _normalize_to_function_calls(self, ctx: RunContext) -> List[Dict]:
        """将历史已执行工具 + 本轮待执行工具归一化为统一格式"""
        calls = []

        # 1. 历史已执行工具（来自 tool_results）
        if ctx.tool_results:
            last_results = ctx.tool_results[-self.window_size:]
            for r in last_results:
                tc = r.get("tool_call", {})
                if tc.get("name"):
                    calls.append({
                        "function": {
                            "name": tc.get("name", ""),
                            "arguments": json.dumps(tc.get("arguments", {}), default=str),
                        }
                    })

        # 2. 本轮 LLM 刚生成但尚未执行的工具（来自 _pending_tool_calls）
        pending = getattr(ctx, '_pending_tool_calls', None)
        if pending:
            for tc in pending:
                fn = tc.get("function", {})
                name = fn.get("name", "")
                if name:
                    calls.append({
                        "function": {
                            "name": name,
                            "arguments": fn.get("arguments", "{}"),
                        }
                    })

        return calls

    async def on_plan_check(self, ctx: RunContext) -> None:
        tool_calls = self._normalize_to_function_calls(ctx)
        if not tool_calls:
            return

        # Layer 0: 检测 LLM 是否在重复写已完成步骤的文件
        if ctx.plan and any(s.status == "done" for s in ctx.plan):
            _pending = [s for s in ctx.plan if s.status == "pending"]
            if _pending:
                for tc in tool_calls:
                    name = tc.get("function", {}).get("name", "")
                    args_str = tc.get("function", {}).get("arguments", "{}")
                    try:
                        args = safe_parse_json(args_str) if isinstance(args_str, str) else args_str
                    except (json.JSONDecodeError, TypeError):
                        args = {}
                    _path = args.get("path", "")
                    if name == "write_file" and _path:
                        _pending_next = _pending[0]
                        _next_has_path = any(kw in (_pending_next.description or "").lower()
                                            for kw in _path.lower().split("/")[-1].replace(".", " ").split())
                        if not _next_has_path:
                            ctx.forced_instructions = (
                                f"⚠️ 不要写已完成步骤的文件！当前应该执行：{_pending_next.description}"
                            )
                            return HookResult(jump_to="retry",
                                reason=f"文件 {_path} 不属于当前步骤，请执行：{_pending_next.description}")
                    if name == "write_file" and _path:
                        # 检查这个路径在当前步骤已完成列表里
                        _done_paths = set()
                        for _tr in (ctx.tool_results or []):
                            _tc = _tr.get("tool_call", {})
                            if _tc.get("name") == "write_file" and _tr.get("success"):
                                _p = _tc.get("arguments", {}).get("path", "")
                                if _p:
                                    _done_paths.add(os.path.expanduser(_p))
                        _exp_path = os.path.expanduser(_path)
                        if _exp_path in _done_paths and _pending:
                            _pstep = _pending[0]
                            ctx.forced_instructions = (
                                f"⚠️ {_path} 已写入完成！立即执行下一步：{_pstep.description}"
                            )
                            return HookResult(jump_to="retry",
                                reason=f"{_path} 已经写完，请执行下一步：{_pstep.description}")

        # 结果指纹入账 (供 Layer 1 判"重复调用有没有带来新信息")
        _dig_all = ctx.tool_results or []
        if len(_dig_all) < self._digest_scan_offset:
            self._digest_scan_offset = 0  # 历史被截断/清空 → 重新扫
        for _r in _dig_all[self._digest_scan_offset:]:
            self._record_call_digest(_r)
        self._digest_scan_offset = len(_dig_all)

        # Layer 1: 哈希检测 — 只看**本轮新发出的 pending 调用**。
        # 2026-10-23 真实评测根因: 旧实现把"历史 tool_results + pending"整批哈希，
        # 当 LLM 进入纯文本总结轮 (pending 为空) 时，每轮都得到同一个"历史哈希"
        # → 连续 5 个文本轮就被判成"相同工具调用重复 5 次"硬杀。现场两个 analyze
        # 子代理各读完 9 个文件、正输出 3k+ 字报告，却被这条假循环检测打断。
        # 只对 pending 取哈希，文本轮天然不参与；真正的"同一批调用跨轮重复"仍会被抓。
        _pending_calls = list(getattr(ctx, '_pending_tool_calls', None) or [])
        if _pending_calls:
            call_hash = self._hash_tool_calls(_pending_calls)

            # 滑动窗口
            self._history.append(call_hash)
            if len(self._history) > self.window_size:
                self._history = self._history[-self.window_size :]

            count = self._history.count(call_hash)
            if count >= self.hard_limit:
                # 2026-10-24 进展锚定: 次数只说明"你重复了", 不说明"世界没变"。
                # 同一调用每次拿到**不同内容** = 分段读大文件 / 翻页查询 = 正常推进。
                # 这种情况不判死, 只重开计数 + 注入收尾指令 (与 Layer 5/6 同一哲学);
                # 结果一模一样 (世界没变) 才硬杀 —— 真死循环照旧拦住。
                if self._repeats_had_new_info(_pending_calls):
                    self._history = [h for h in self._history if h != call_hash]
                    _msg = (
                        f"[循环提示] 同一调用已重复 {count} 次，但每次结果都有新内容"
                        f"（分段/翻页读取）→ 不判死。请继续用不同 offset/参数推进，"
                        f"不要重复同一段；信息足够就立即 write_file 收尾。"
                    )
                    ctx.warnings.append(_msg)
                    ctx.forced_instructions = _msg
                    logger.info("Layer1 降级 (重复但有新信息): %s", call_hash[:48])
                    return HookResult(jump_to="continue", reason=_msg)
                ctx.interrupted = True
                ctx.needs_user_intervention = True
                ctx.interrupted_reason = (
                    f"循环检测：相同工具调用重复 {count} 次，强制停止"
                )
                ctx.last_error = (
                    f"循环检测：相同工具调用重复 {count} 次，强制停止"
                )
                return HookResult(jump_to="end", reason=ctx.last_error)

            if count >= self.warn_threshold and call_hash not in self._warned_hashes:
                self._warned_hashes.add(call_hash)
                ctx.warnings.append(
                    "[循环警告] 你正在重复相同的工具调用。请立即停止调用工具，输出最终答案。"
                )

        # Layer 2: 频率检测（支持工具级阈值，参考 deerflow）
        # M6 压测修复(2026-09-23): 只计"本轮 pending 调用" — 旧实现每次 on_plan_check
        # 把整段历史 (tool_calls = 历史+pending) 重新累加进 _tool_freq, 同一次调用被
        # 反复重计 (11 轮就撞 20 硬限, M6 实测探查变体被小数量拦截)。
        # 现在每个调用只在其 pending 时刻计一次 = 真实 per-task 调用次数。
        for tc in (getattr(ctx, '_pending_tool_calls', None) or []):
            name = tc.get("function", {}).get("name", "")
            if not name:
                continue
            self._tool_freq[name] = self._tool_freq.get(name, 0) + 1

            # ponytail: 同 URL 去重 — 同一页面反复抓取 >2 次直接拦截
            # （数据已拿过，继续抓只是烧轮次；引导产出而非硬杀整个任务）
            if name in ("fetch_url", "fetch_json"):
                _args_str = tc.get("function", {}).get("arguments", "{}")
                try:
                    _a = safe_parse_json(_args_str) if isinstance(_args_str, str) else _args_str
                except Exception:
                    _a = {}
                _url = str(_a.get("url", ""))[:200]
                if _url:
                    _key = f"url:{_url}"
                    self._tool_freq[_key] = self._tool_freq.get(_key, 0) + 1
                    if self._tool_freq[_key] > 2:
                        ctx.warnings.append(
                            f"[重复抓取] URL 已抓取 {self._tool_freq[_key]} 次：{_url[:100]}。"
                            "数据已足够，请立即 write_file 输出结果。"
                        )
                        ctx.forced_instructions = (
                            f"⚠️ {_url[:80]} 已抓取 {self._tool_freq[_key]} 次，数据已足够。"
                            "请立即调用 write_file 输出结果，不要再抓取。"
                        )

            _warn, _hard = self._get_tool_limits(name)
            # P0-2 顺手 (2026-11-29): 谜题/实验类任务的执行类工具 warn 抬一档 (6→12) —
            # 迭代型任务第 6 次就催「直接输出结果」是误伤; 非谜题类任务保持原值不放水。
            if name in _PZ_WARN_RAISED_TOOLS and self._cap_task_puzzle(ctx):
                _warn = max(_warn, 12)
            # 2026-10-24: 硬上限按**调用身份** (同工具 + 同参数) 计数 —— 判的是
            # "同一调用重复 N 次", 不是"同一工具被用 N 次"。旧实现按工具名计数,
            # 25 条各不相同的合法命令会被当循环杀掉 (工具名这个"标签"根本不携带
            # "是不是同一个动作"的信息)。
            _call_id = self._call_key(name, tc.get("function", {}).get("arguments", ""))
            self._call_freq[_call_id] = self._call_freq.get(_call_id, 0) + 1
            # P0-2: 记调用身份首现 (首现时的该工具总次数) — 进度信号①的窗口判据用。
            _firsts = self._call_first_seen.setdefault(name, {})
            if _call_id not in _firsts:
                _firsts[_call_id] = self._tool_freq[name]
            _total_hard = self._get_tool_total_hard(name)

            if self._call_freq[_call_id] >= _hard:
                _n = self._call_freq[_call_id]
                ctx.interrupted = True
                ctx.needs_user_intervention = True
                ctx.interrupted_reason = (
                    f"循环检测：同一调用（{name}）已调用 {_n} 次（阈值={_hard}），强制停止"
                )
                ctx.last_error = ctx.interrupted_reason
                return HookResult(jump_to="end", reason=ctx.last_error)

            # 失控兜底: 参数每次都变、明显在空转 (翻页/换写法) 时仍要收口,
            # 免得把 150 步总闸全耗在一个工具上。这不是循环判定, 是资源上限。
            # P0-2 进度感知 (2026-11-29, 14/15 根因 §3.4): 纯计数墙把「36 个各不相同的
            # 合法探针」当空转砍死。强停前先看进度信号 (① 最近窗口内 ≥8 distinct 调用
            # 身份 / ② warn 基线以来有新文件写入): 有进度 → 有界续期 (≤2 窗) + 续接
            # 指令; 真空转照旧强停。回滚 XIAOLEI_TOTAL_CAP_PROGRESS=0。
            _cap_line = _total_hard * (self._cap_ext_count.get(name, 0) + 1)
            if self._tool_freq[name] >= _cap_line:
                _n = self._tool_freq[name]
                _progress, _why = False, ""
                if _total_cap_progress_enabled():
                    if self._cap_distinct_recent(name, _n, _total_hard):
                        _progress, _why = True, (
                            f"最近 {_total_hard} 次内 ≥8 个不同调用身份 (换着法试 = 推进)")
                    elif self._cap_writes_since_base(ctx, name):
                        _progress, _why = True, "warn 点以来出现新文件写入"
                if _progress and self._cap_extend(name):
                    _ext = self._cap_ext_count[name]
                    _eff = _total_hard * (_ext + 1)
                    ctx.warnings.append(
                        f"[失控续期] 工具 {name} 已调用 {_n} 次 (原始阈值={_total_hard}), 但观察到进度 ({_why})"
                        f" → 上限延长 1 窗至 {_eff} 次。若准备收尾, 先输出部分结果与续接点。"
                    )
                    ctx.forced_instructions = (
                        f"⚠️ {name} 已调用 {_n} 次, 观察到进度 ({_why}), 上限已延长至 {_eff} 次; "
                        "若准备收尾, 先把部分结果与续接点写进交付物 (之后可用 -c 续接), "
                        "不要纯重复烧轮次。"
                    )
                    logger.info(
                        "P0-2 失控兜底进度感知续期: %s (%s) 窗口=%d 上限=%d",
                        name, _why, _ext, _eff)
                    continue
                _ext_used = self._cap_ext_count.get(name, 0)
                ctx.interrupted = True
                ctx.needs_user_intervention = True
                _extra = f" (已用尽 {_ext_used} 窗续期)" if _ext_used else ""
                ctx.interrupted_reason = (
                    f"循环检测：工具 {name} 累计调用 {_n} 次（失控兜底阈值={_cap_line}{_extra}），"
                    "强制停止"
                )
                ctx.last_error = ctx.interrupted_reason
                return HookResult(jump_to="end", reason=ctx.last_error)

            if (
                self._tool_freq[name] >= _warn
                and name not in self._warned_tools
            ):
                self._warned_tools.add(name)
                # P0-2: warn 时刻定格为进度信号②的基线 (此后新写入才算"推进")。
                self._cap_base_writes.setdefault(name, _file_written_count(ctx))
                ctx.warnings.append(
                    f"[循环警告] 工具 {name} 已调用 {self._tool_freq[name]} 次（阈值={_warn}）。"
                    "请考虑换用其他工具或直接输出结果。"
                )

        # Layer 3: Doom Loop 检测 — 同轮内相同**调用**(工具+参数) ≥3 次 (参考 opencode)
        # 2026-10-24: 旧实现只数工具名 → 一轮里并行读 3 个不同文件 (合法批处理,
        # ParallelBatchingMiddleware 还专门鼓励这么做) 会被误报。判"同一个动作"才算。
        _pending = getattr(ctx, '_pending_tool_calls', None)
        if _pending and len(_pending) >= 3:
            _call_counter: Dict[str, int] = {}
            _call_names: Dict[str, str] = {}
            for _tc in _pending:
                _fn = _tc.get("function", {}) or {}
                _n = _fn.get("name", "")
                if _n:
                    _cid = self._call_key(_n, _fn.get("arguments", ""))
                    _call_counter[_cid] = _call_counter.get(_cid, 0) + 1
                    _call_names[_cid] = _n
            for _cid, _c in _call_counter.items():
                if _c >= 3:
                    ctx.warnings.append(
                        f"[Doom Loop] 本轮内同一调用（{_call_names[_cid]}）被重复发起 "
                        f"{_c} 次。请立即停止，不要重复调用相同工具。"
                    )
                    break

        # Layer 4: 错误结果重复检测（MCP 工具返回相同错误 ≥2 次 → 强制切换策略）
        # 跳过环境限制错误（沙盒超时、GUI 库不支持等），这些不应触发重试警告
        if ctx.tool_results and len(ctx.tool_results) >= 2:
            _last = ctx.tool_results[-1]
            _prev = ctx.tool_results[-2]
            _last_name = _last.get("tool_call", {}).get("name", "")
            _prev_name = _prev.get("tool_call", {}).get("name", "")
            if not _last.get("success") and _last_name and _last_name == _prev_name:
                _last_err = str(_last.get("result", _last.get("error", "")))[:200]
                _prev_err = str(_prev.get("result", _prev.get("error", "")))[:200]
                # 跳过环境限制错误
                _is_env_error = "[环境限制]" in _last_err or "[环境限制]" in _prev_err
                if not _is_env_error and _last_err and _prev_err and _last_err == _prev_err:
                    _err_key = f"{_last_name}:{_last_err[:80]}"
                    if _err_key not in self._warned_duplicate_errors:
                        self._warned_duplicate_errors.add(_err_key)
                        ctx.warnings.append(
                            f"[重复错误] 工具 {_last_name} 连续返回相同错误。请换用其他工具或方法，不要再重试此工具。"
                        )

        # Layer 5: 文件写入路径检测 — 事实锚定 (2026-10-19 重构, 百度热搜事故)
        #
        # 旧实现: 按 write_file 对同一路径的"调用次数"计数 (==5 警告 / >=10 硬杀),
        # 不看"这次写有没有改变内容"。任务"搜索百度热搜"中 LLM 反复 write_file
        # 全量重写报告 (每次内容都在变 = 合法进展), 10 次写额度被烧穿 → 已填完的
        # 报告被硬杀, 用户拿到"备用画"。
        #
        # 新实现 (对齐 OpenCode: 拦的是"事实没变", 不是"你写了几次"): 只在
        # "写成功但内容没变" (工具层返回 "文件内容相同，无需写入") 时才累计该路径
        # 计数; 写成功且内容变化 = 有进展 → 该路径计数清零。
        #   · 阈值仍 warn@5 / hard@10, 但语义 = "连续 5 次写同内容"警告 /
        #     "连续 10 次写同内容"硬杀 (真死循环)。
        #   · "10 次内容在变的写文件" 天然零误伤。
        # 统计口径 = 已执行结果 (偏移指针只扫新增, 参考 Layer 6a), 不再扫 pending
        # 的"尝试次数"; 判定时把"本轮又要写同一路径"计作 streak 的下一次 (即
        # 已连续 N 次无进展 + 即将第 N+1 次重写 → 用 N+1 判阈值)。
        _all_results_5 = ctx.tool_results or []
        if len(_all_results_5) < self._write_scan_offset:
            self._write_scan_offset = 0  # 历史被截断/清空 → 重新扫
        for r in _all_results_5[self._write_scan_offset:]:
            _w5_name = r.get("tool_call", {}).get("name", "")
            if _w5_name not in ("write_file", "file"):
                continue
            if not r.get("success"):
                continue  # 写失败不产生"内容已存在"事实, 不计入无进展
            _w5_args = r.get("tool_call", {}).get("arguments", {})
            if isinstance(_w5_args, str):
                try:
                    _w5_args = json.loads(_w5_args)
                except (json.JSONDecodeError, TypeError):
                    _w5_args = {}
            _w5_path = _w5_args.get("path", _w5_args.get("filepath", ""))
            if not _w5_path:
                continue
            _w5_key = f"write:{os.path.abspath(os.path.expanduser(_w5_path))}"
            _w5_text = str(r.get("result", r.get("error", "")))
            if "文件内容相同" in _w5_text:
                # 无进展写 (重复刷同样内容) → 累计
                self._write_no_progress[_w5_key] = self._write_no_progress.get(_w5_key, 0) + 1
            else:
                # 有进展写 (内容有变化) → 清零该路径计数与警告标记
                self._write_no_progress.pop(_w5_key, None)
                self._warned_write_paths.discard(_w5_key)
        self._write_scan_offset = len(_all_results_5)

        # 本轮 pending 的 write_file 目标路径 (用于把"即将重写"计为 streak 下一次)
        _pending_write_paths = set()
        for _ptc in (getattr(ctx, '_pending_tool_calls', None) or []):
            if _ptc.get("function", {}).get("name", "") not in ("write_file", "file"):
                continue
            _pa_str = _ptc.get("function", {}).get("arguments", "{}")
            try:
                _pa = safe_parse_json(_pa_str) if isinstance(_pa_str, str) else _pa_str
            except (json.JSONDecodeError, TypeError):
                _pa = {}
            _pp = _pa.get("path", _pa.get("filepath", ""))
            if _pp:
                _pending_write_paths.add(os.path.abspath(os.path.expanduser(_pp)))

        for _w5_key, _w5_streak in list(self._write_no_progress.items()):
            _w5_path_abs = _w5_key[len("write:"):]
            # 已连续 N 次无进展; 若本轮还要再写同一路径, 视为第 N+1 次
            _w5_eff = _w5_streak + (1 if (_w5_streak > 0 and _w5_path_abs in _pending_write_paths) else 0)
            if _w5_eff == 5 and _w5_key not in self._warned_write_paths:
                self._warned_write_paths.add(_w5_key)
                ctx.warnings.append(
                    f"[循环警告] 文件 {_w5_path_abs} 已被 write_file 写入 {_w5_eff} 次"
                    "且内容始终未变（edit_file 填坑不计入）。"
                    "请改用 edit_file 增量修改，或换用其他文件名，或直接输出结果。"
                )
                return HookResult(jump_to="continue", reason="循环警告")
            if _w5_eff >= 10:
                ctx.interrupted = True
                ctx.interrupted_reason = (
                    f"循环检测：文件 {_w5_path_abs} 已被 write_file 写入 "
                    f"{_w5_eff} 次且内容始终未变（edit_file 不计入），"
                    "请停止重复全量重写，直接输出最终结果"
                )
                ctx.last_error = (
                    f"循环检测：文件 {_w5_path_abs} 已被 write_file 写入 "
                    f"{_w5_eff} 次且内容始终未变（edit_file 不计入），"
                    "请停止重复全量重写，直接输出最终结果"
                )
                return HookResult(jump_to="end", reason=ctx.last_error)

        # Layer 6a: 同文件 read 循环检测 — 事实锚定 (2026-10-19 重构)
        #
        # 旧实现: 按"读了几次"计数 (同一路径 3 次 → 警告, 5 次 → 硬杀), 不区分
        # "读到了新信息"还是"工具层告诉我内容未变"。claude-code 项目分析任务里
        # LLM 读 README 多次 (其中多次是工具层返回 "[已读] 占位"的重复读, 中间还
        # 读了别的文件) 被"读 5 次无写入"硬杀。
        #
        # 新实现 (对齐 OpenCode: 拦的是"知识过期/无新信息", 不是"你读得多"): 只数
        # "无进展读" —
        #   · 结果含 [已读] / [CACHED] (工具层判定内容未变/已在上下文) → 无进展 → +1
        #   · 结果含真实内容 或 [文件已变更] (最新全文) → 有进展 → 清零该路径计数与警告
        #   · 读失败 (文件不存在/无权限) → 无新信息, 计入 (保留下方 B 修复的探查豁免)
        #   · 成功 write_file/edit_file → 全清 (任务有产出, 旧 2026-10-17 进展锚定保留)
        #   · 本批跨 ≥2 文件 **且有进展读** (有人返回真实内容/最新全文) → 广度探索
        #     → 撞阈值时降级为强制作结而非硬杀
        #   · 本批跨 ≥2 文件 **但全部是无进展占位读** → 世界根本没变 → 不降级,
        #     照常累计硬杀 (2026-10-19 效果评估收窄: 两文件交替刷 [已读] 占位
        #     同样是真死循环, 不能被 distinct≥2 稀释)
        # 阈值 warn@3 / hard@5 不变, 但语义 = "连续 5 次读同一文件且每次都被工具层
        # 判定为内容未变占位" = 真死循环; "内容在变 / 穿插读到真东西" 天然零误伤。
        # M6 压测修复(2026-09-23): 已执行读取按偏移指针只计一次 (不重扫历史)。
        _all_results_6a = ctx.tool_results or []
        _rescan_6a = False
        if len(_all_results_6a) < self._read_scan_offset:
            self._read_scan_offset = 0  # 历史被截断/清空 → 重新扫
            _rescan_6a = True
        _new_read_paths = []
        _batch_has_progress_read = False  # 本批是否出现过"有进展读"
        for r in _all_results_6a[self._read_scan_offset:]:
            _rname = r.get("tool_call", {}).get("name", "")
            if _rname == "read_file":
                # 重扫去重: 仅在"历史被压缩/截断 → offset 归零"时按对象 id 去重,
                # 防止已入账结果被二次计数 (正常前向扫描每条都是新的, 不去重)。
                if _rescan_6a and id(r) in self._counted_read_result_ids:
                    continue
                self._counted_read_result_ids.add(id(r))
            if _rname in ("write_file", "edit_file") and r.get("success"):
                # 进展重置: 有产出 → 无进展读计数 / 警告标记 / 读失败记录全部清零
                # (B 修复 2026-10-18: 写成功后, 之前读失败的路径可能已被创建)
                self._read_file_paths.clear()
                self._warned_same_file.clear()
                self._read_fail_paths.clear()
                self._pending_read_access.clear()
                if getattr(self, "_reserved_full_text", None):
                    self._reserved_full_text.clear()
                continue
            if _rname != "read_file":
                continue
            _rargs = r.get("tool_call", {}).get("arguments", {})
            if isinstance(_rargs, str):
                try:
                    _rargs = json.loads(_rargs)
                except (json.JSONDecodeError, TypeError):
                    _rargs = {}
            _rp = os.path.abspath(os.path.expanduser(_rargs.get("path", _rargs.get("filepath", ""))))
            if not _rp:
                continue
            _new_read_paths.append(_rp)
            if not r.get("success"):
                # 读失败 (文件不存在/无权限): 无新信息 → 计入无进展读; 同时记入
                # _read_fail_paths — 反复读不存在的文件做存在性校验是探查而非死循环
                # (B 修复 2026-10-18), 撞 5 次阈值时降级为强制作结而非硬杀。
                self._read_fail_paths.add(_rp)
                self._consume_provisional_read(_rp)
                self._read_file_paths[_rp] = self._read_file_paths.get(_rp, 0) + 1
                continue
            _rtext = str(r.get("result", r.get("error", "")))
            _is_reserved_full = "已附全文" in _rtext
            if ("[已读]" in _rtext or "[CACHED]" in _rtext) and not _is_reserved_full:
                # 无进展读: 工具层只回了收据、**没给内容** (模型手里确实没货)
                self._consume_provisional_read(_rp)
                self._read_file_paths[_rp] = self._read_file_paths.get(_rp, 0) + 1
                logger.debug("读无新内容(收据) %s: %r", os.path.basename(_rp), _rtext[:80])
            else:
                # 有进展读: 真实内容 (含 [文件已变更] 最新全文 / 重复读附全文) → 清零
                _batch_has_progress_read = True
                self._consume_provisional_read(_rp)
                self._read_file_paths.pop(_rp, None)
                logger.debug("读有新内容, 无进展计数清零: %s (附全文=%s)",
                             os.path.basename(_rp), _is_reserved_full)
                self._warned_same_file.discard(_rp)
                self._read_fail_paths.discard(_rp)
                if _is_reserved_full:
                    # 2026-10-20 口径修正: 工具层"重复读也回全文"后, 上面的无进展
                    # 计数对本项几乎不触发 → 保留一个**软**护栏: 同一路径重复拿到
                    # 全文 5 次, 提醒一次"直接用结论", 但绝不当死循环硬杀
                    # (压缩把内容撕掉后重读是合法的, 硬杀会误伤分析型子代理)。
                    _rc = getattr(self, "_reserved_full_text", None)
                    if _rc is None:
                        _rc = self._reserved_full_text = {}
                    _rc[_rp] = _rc.get(_rp, 0) + 1
                    if _rc[_rp] == 5 and _rp not in self._warned_same_file:
                        self._warned_same_file.add(_rp)
                        ctx.forced_instructions = (
                            f"⚠️ '{os.path.basename(_rp)}' 的全文已重复提供 {_rc[_rp]} 次。"
                            "请直接基于现有内容推进或收尾，不要再读同一个文件。"
                        )
        self._read_scan_offset = len(_all_results_6a)
        # 本轮 pending 读取: 尚未执行, 记为一次"待验证的读"; 下轮结果落账后按进展
        # 判定修正 (占位 → 保持计数; 真实内容 → 已被上面的 pop 清零)。
        for tc in (getattr(ctx, '_pending_tool_calls', None) or []):
            if tc.get("function", {}).get("name", "") != "read_file":
                continue
            _pargs_str = tc.get("function", {}).get("arguments", "{}")
            try:
                _pargs = safe_parse_json(_pargs_str) if isinstance(_pargs_str, str) else _pargs_str
            except (json.JSONDecodeError, TypeError):
                _pargs = {}
            _rp = os.path.abspath(os.path.expanduser(_pargs.get("path", _pargs.get("filepath", ""))))
            if _rp:
                _new_read_paths.append(_rp)
                self._read_file_paths[_rp] = self._read_file_paths.get(_rp, 0) + 1
                self._pending_read_access[_rp] = self._pending_read_access.get(_rp, 0) + 1
                logger.debug("读暂记(待结果落账) %s (pending_access=%s)",
                             os.path.basename(_rp), self._pending_read_access[_rp])
        # 判定: 整批扫完后统一评估 (distinct 用本批全部路径 — 判定"广度探索"):
        # distinct 用本轮 _new_read_paths 去重 (非"遍历进度"的 _read_file_paths),
        # 否则 a.py 的 5 条排在 b/c 之前时, 计到第 5 次 b/c 还没并入 → distinct 误判为 1。
        _distinct_files_read = len(dict.fromkeys(_new_read_paths))
        for _rpath in dict.fromkeys(_new_read_paths):
            _cnt = self._read_file_paths.get(_rpath, 0)
            if _cnt == 0:
                continue
            logger.info(
                "LOOP_CHECK: read_file '%s' no-progress count=%s, paths=%s",
                os.path.basename(_rpath), _cnt, self._read_file_paths,
            )
            if _cnt == 3 and _rpath not in self._warned_same_file:
                self._warned_same_file.add(_rpath)
                ctx.warnings.append(
                    f"[同文件循环] {os.path.basename(_rpath)} 已被无进展读取 {_cnt} 次。"
                    "请基于已有内容执行 write_file/edit_file，不要再读同一个文件。"
                )
                ctx.forced_instructions = (
                    f"⚠️ 你已读了 {os.path.basename(_rpath)} {_cnt} 次，"
                    "内容已知。请立即 write_file 或 edit_file 推进任务，不要再 read_file。"
                )
            if _cnt >= 5:
                # 2026-10-19 事实锚定: 只有"连续无进展读"才能计到 5 —
                # 内容变化 / 读到真东西的合法探查在新口径下不会累计到此。
                # 保留的探查豁免 (旧语义下的误杀修正, 新语义下作兜底):
                #   ① 本会话写过的文件 (探查自己成果, 0011 修复)
                #   ② 读失败/不存在的文件 (存在性校验, B 修复)
                #   ③ 本批跨 ≥2 文件 **且有进展读** (真·广度探索, 非卡死单文件)
                #      — 2026-10-19 起不再限定子代理 (主代理穿插读到真东西同样是
                #      进展); 但"全占位"的跨文件重复读不收窄豁免 (效果评估:
                #      两文件交替刷 [已读] 占位 = 世界没变, 仍是真死循环, 硬杀)。
                _is_fail_read = _rpath in self._read_fail_paths
                _is_breadth_progress = (
                    _distinct_files_read >= 2 and _batch_has_progress_read
                )
                if (_rpath in getattr(ctx, "_written_file_paths", set())
                        or _is_fail_read
                        or _is_breadth_progress):
                    _basis = ("读失败/不存在" if _is_fail_read else
                              f"跨 {_distinct_files_read} 文件探查(本批有进展读)")
                    ctx.forced_instructions = (
                        f"⚠️ 你已反复无进展读 {os.path.basename(_rpath)} {_cnt} 次 ({_basis})。"
                        f"不再硬停 — 请立即基于已读信息 write_file 输出结论或总结, "
                        f"不要再重复读取。"
                    )
                    ctx.warnings.append(
                        f"[同文件循环] {os.path.basename(_rpath)} 已被无进展读 {_cnt} 次 ({_basis}), "
                        f"强制总结 (探查型任务, 不硬杀)"
                    )
                    return HookResult(jump_to="continue", reason=ctx.warnings[-1])
                ctx.interrupted = True
                # 2026-10-15 误杀修正: 标记 exit_reason=loop_check_force_stop —
                # 若 LLM 已产出答案且该文件本会话写入过 (探查自己成果), 出口层可降级。
                ctx.exit_reason = "loop_check_force_stop"
                ctx.interrupted_reason = (
                    f"循环检测：{os.path.basename(_rpath)} 已被读取 {_cnt} 次无写入，强制停止"
                )
                ctx.last_error = ctx.interrupted_reason
                return HookResult(jump_to="end", reason=ctx.last_error)

        # Layer 6b: 语义循环检测 — find目录+read_file模式追踪
        # M6 压测修复(2026-09-23):
        #   ① 偏移指针: 每轮只统计"上次扫描后新增"的 tool_results — 旧实现每次
        #      on_plan_check 重扫最近 20 条, 同一批命令被反复累加 (3 条 shell →
                #      第 2 次扫描就 6 → 直接硬杀, 实测 7 个探查变体全被拦截)
        #   ② 成功写入 write_file/edit_file 重置计数 — "已有产出"不是探查循环,
        #      防止"编辑→重新验证"的正常节奏被误判 (杀掉时"无产出"的说法才成立)
        #   ③ 目录归属只信 find/ls/tree 且参数是路径 — 撤掉"任意含绝对路径命令"
        #      的兜底归属 (跑脚本 python3 /abs/x.py 不等于探索该目录)
        # 2026-10-19 进展锚定 (Layer 6b): 同一目录的 shell 输出与上次【不同】
        #   (有新信息/有进展) → 清零该目录计数, 本次算新周期第 1 次; 输出【相同】
        #   (世界没变) 才累计。这样"同目录反复有变化的探查"不再被当死循环;
        #   只有"输出一模一样的重复 find/ls"才累计到硬杀线。
        _semantic_patience: int = 3  # 同一目录允许探索 N 次才触发
        import re as _re_mod
        _sem_all = ctx.tool_results or []
        if len(_sem_all) < self._semantic_scan_offset:
            self._semantic_scan_offset = 0  # 历史被截断/清空 → 重新扫
        for r in _sem_all[self._semantic_scan_offset:]:
            _tc = r.get("tool_call", {})
            _tname = _tc.get("name", "")
            _targs = _tc.get("arguments", {})
            if isinstance(_targs, str):
                try:
                    _targs = json.loads(_targs)
                except (json.JSONDecodeError, TypeError):
                    _targs = {}
            if _tname in ("write_file", "edit_file") and r.get("success"):
                # 产出后置: 探索计数清零, 下一轮探索算新周期
                self._semantic_loop_states.clear()
                self._warned_semantic_loops.clear()
            elif _tname == "execute_shell":
                _cmd = (_targs.get("command", "") or "").strip()
                _dir_match = _re_mod.search(r'\b(?:find|ls|tree)\b(?:\s+-[\w.-]+)*\s+([/\.][^\s]*)', _cmd)
                if _dir_match:
                    _dir = os.path.normpath(_dir_match.group(1))
                    if os.path.isdir(_dir):
                        if _dir not in self._semantic_loop_states:
                            self._semantic_loop_states[_dir] = {
                                "shell_count": 0, "read_count": 0,
                                "last_read_files": set(),
                                "last_shell_sig": None,
                            }
                        _state = self._semantic_loop_states[_dir]
                        # 目录输出签名 (digest, 控内存): 输出不同 = 有新信息 = 有进展
                        _out_sig = hashlib.md5(
                            str(r.get("result", r.get("error", "")))[:4000]
                            .encode("utf-8", "ignore")
                        ).hexdigest()
                        if (_state.get("last_shell_sig") is not None
                                and _out_sig != _state["last_shell_sig"]):
                            # 进展锚定: 目录内容有变 → 清零, 本次算新周期第 1 次
                            _state["shell_count"] = 1
                            _state["read_count"] = 0
                            _state["last_read_files"] = set()
                        else:
                            _state["shell_count"] += 1
                        _state["last_shell_sig"] = _out_sig
            elif _tname == "read_file":
                _fpath = os.path.normpath(_targs.get("path", _targs.get("filepath", "")))
                if _fpath and os.path.isfile(_fpath):
                    _fdir = os.path.dirname(_fpath)
                    # 检查是否属于已追踪的目录
                    for _tdir in list(self._semantic_loop_states.keys()):
                        if _fdir == _tdir or _fdir.startswith(_tdir + os.sep):
                            self._semantic_loop_states[_tdir]["read_count"] += 1
                            self._semantic_loop_states[_tdir]["last_read_files"].add(_fpath)
                            break
        self._semantic_scan_offset = len(_sem_all)

        # 检测语义循环：同一目录 shell_count≥3 且 read_count≥3 触发警告, shell_count≥6 硬杀
        #
        # 2026-10-19 修复 (预存结构缺陷): 旧实现把硬杀分支**嵌在"只告警一次"的门内**
        # (`_dir not in self._warned_semantic_loops`)。逐次递增的真实节奏下, 第 3 次探查
        # 先告警并把目录记入 _warned_semantic_loops, 第 6 次时门已关闭 → 硬杀分支永远
        # 进不去, 只能告警不能停 (只有"一批扫描跨过 3 和 6 两条线"时才碰巧杀得到)。
        # 现在把硬杀判定提到门**外**独立评估: 告警仍只发一次, 硬杀每次扫描都检查。
        for _dir, _state in self._semantic_loop_states.items():
            _shell_n = _state["shell_count"]
            _read_n = _state["read_count"]
            # 硬杀 (独立于"只告警一次"门, 逐次递增也能到达)
            if (_shell_n >= _semantic_patience * 2
                    and _read_n >= _semantic_patience):
                ctx.interrupted = True
                ctx.interrupted_reason = (
                    f"语义循环检测：目录 '{_dir}' 探索 {_shell_n} 次无产出，强制停止"
                )
                ctx.last_error = ctx.interrupted_reason
                return HookResult(jump_to="end", reason=ctx.last_error)
            if (_shell_n >= _semantic_patience
                    and _read_n >= _semantic_patience
                    and _dir not in self._warned_semantic_loops):
                self._warned_semantic_loops.add(_dir)
                _dir_basename = os.path.basename(_dir) or _dir
                _n_files = len(_state["last_read_files"])
                ctx.warnings.append(
                    f"[语义循环] 目录 '{_dir_basename}/' 已被探索 {_shell_n} 次，"
                    f"读了 {_read_n} 次共 {_n_files} 个文件，"
                    f"但未产生任何 file_written。已读完关键文件，请立即基于已有信息输出结论或 write_file。"
                )
                ctx.forced_instructions = (
                    f"⚠️ 你在 '{_dir_basename}/' 目录下已反复 find+read {_shell_n} 轮，"
                    f"读了 {_n_files} 个文件却未写入任何结果。"
                    f"请立即停止探索，基于已有信息总结并 write_file 输出分析报告。"
                )

        # 原有模式循环检测（精确调用序列重复）
        # 2026-10-24: 旧实现只比**工具名** → "按 offset 分段读同一个大文件" (行 1/201/401…)
        # 每步都被判成 "read_file → read_file 请跳出循环", 25 段刷 17 条 —— 与"拆小段读完"
        # 的指令直接打架 (模型读到一半就被告知自己在死循环)。现改用与 Layer 1 同粒度的
        # 调用身份键 (工具名 + 规范化参数): 同一段重读 / 同一条命令重跑仍是同一键 (照旧提示),
        # 不同段 / 不同目录 / 不同命令则不是重复模式。
        if len(ctx.tool_results) >= 8:
            recent = []
            for r in ctx.tool_results[-8:]:
                _tc = r.get("tool_call", {}) or {}
                _name = _tc.get("name", "")
                recent.append((_name, self._call_key(_name, _tc.get("arguments", {}))))
            for pattern_len in range(2, 5):
                if len(recent) >= pattern_len * 2:
                    pattern = recent[-pattern_len:]
                    prev = recent[-pattern_len*2:-pattern_len]
                    if prev == pattern and all(name for name, _ in pattern):
                        ctx.warnings.append(
                            f"[模式循环] 检测到工具重复模式: "
                            f"{' → '.join(name for name, _ in pattern)}。请跳出循环！"
                        )
                        break

# ════════════════════════════════════════════════════════════════
# ClarificationMiddleware — 澄清请求拦截
# ════════════════════════════════════════════════════════════════

class ClarificationMiddleware(BaseMiddleware):
    """拦截 LLM 输出中的澄清请求模式，中断执行等待用户确认

    在 on_plan_check 阶段检测 LLM 回复中是否包含结构化澄清请求
    （如 [CLARIFICATION] 标记或问号密集段落），若命中则中断并输出问题。
    2026-11-07: 第三触发源 — 方案呈示捕获: ≥2 可解析编号行 + 呈示语义
    (_OPTIONS_PRESENT_RE) + 2000 字门内 → 中断挂 clarification_options,
    CLI select_option 弹窗 (决策点契约下 LLM 自发给方案的主路径)。
    """
    HOOKS = ("on_plan_check",)

    # 匹配 LLM 可能输出的澄清请求模式
    CLARIFICATION_PATTERNS = [
        "[CLARIFICATION]",
        "[需要确认]",
        "[请确认]",
        "[clarification]",
    ]

    # 2026-11-07: 方案呈示语义（弹窗数据通道第三触发源, 见 on_plan_check 分支）—
    # 裸编号行 ≥2 个方案 + 任一带出这些呈示动词时 = 决策权交给用户
    # (decision_points 契约的「结尾确认句」形态)。保守: 动词必须带对象共现;
    # 「我选择/我打算采用」自决语与纯步骤列举（"1. 先读… 2. 再写…"）都不命中。
    _OPTIONS_PRESENT_RE = re.compile(
        r"挑一[条个]|挑哪[条个]|任选|选其一|请\s*选|帮我[挑选]|让我[挑选]|你来[挑选定]|由你定|拍板|定夺"
        r"|哪[个条](?:方案|路|路径)|以下\s*[一二三123]?\s*个?(?:可执行)?方案"
        r"|选\s*[0-9一二三]+\s*(?:还是|吗)"
    )
    # 与 DecisionPointMiddleware._AMBIGUITY_MAX_LEN 同口径 (2026-11-07 放宽至 2000):
    # >2000 字视为已展开的长文（不是决策点呈示）, 不拦截。
    _OPTIONS_MAX_LEN = 2000

    async def on_plan_check(self, ctx: RunContext) -> Optional[HookResult]:
        # ponytail: 快速路径 — 回复太短时跳过澄清检测
        reply_text = ctx.final_answer or getattr(ctx, '_pending_reply', '')
        if not reply_text or len(reply_text) < 50:
            return None
        # 检查 final_answer 或 _pending_reply（含工具调用场景的澄清）
        answer_lower = reply_text.lower()

        for pattern in self.CLARIFICATION_PATTERNS:
            if pattern.lower() in answer_lower:
                ctx.interrupted = True
                ctx._pending_tool_calls = None
                # 2026-11-30: 等待来源标记 — user_clarification = 用户确认/澄清（非 system_error）
                ctx.waiting_source = "user_clarification"
                # 2026-10-07 P1+P2: 中断前解析结构化选项挂到 ctx (core 零 UI, CLI 侧弹窗消费)
                _question, _options = parse_numbered_options(reply_text)
                if _options:
                    ctx.clarification_options = _options
                    ctx.clarification_question = _question
                ctx.final_answer = f"需要您的确认：\n\n{reply_text}"
                return HookResult(jump_to="end", reason="需要用户澄清")

        # 2026-11-07: 方案呈示捕获（弹窗数据通道）— LLM 按 decision_points 契约自发给出
        # ≥2 可解析编号行 + 呈示语义 + 2000 字门内 → 中断挂 clarification_options,
        # CLI select_option 弹窗。缺此分支时, 无显式标记的选项清单会直接流进答案卡
        # (2026-11-07 cli.py 实跑: LLM 停下给了三条路, 但屏幕无编号选项)。
        if len(reply_text) <= self._OPTIONS_MAX_LEN and self._OPTIONS_PRESENT_RE.search(reply_text):
            _q, _opts = parse_numbered_options(reply_text)
            if len(_opts) >= 2:
                ctx.interrupted = True
                ctx._pending_tool_calls = None
                # 2026-11-30: 等待来源标记 — user_clarification = 用户确认/澄清（非 system_error）
                ctx.waiting_source = "user_clarification"
                ctx.clarification_options = _opts
                ctx.clarification_question = _q
                ctx.final_answer = f"需要您的确认：\n\n{reply_text}"
                return HookResult(jump_to="end", reason="需要用户选择方案")

        if len(reply_text) < 500 and reply_text.count("?") + reply_text.count("？") >= 2:
            if ctx.tool_results and len(ctx.tool_results) > 1:
                ctx.interrupted = True
                ctx._pending_tool_calls = None
                # 2026-11-30: 等待来源标记 — user_clarification = 用户确认/澄清（非 system_error）
                ctx.waiting_source = "user_clarification"
                # 2026-10-07 P1+P2: 同上, 问号密集路径同样带出结构化选项
                _question, _options = parse_numbered_options(reply_text)
                if _options:
                    ctx.clarification_options = _options
                    ctx.clarification_question = _question
                ctx.final_answer = f"需要您的确认：\n\n{reply_text}"
                return HookResult(jump_to="end", reason="需要用户澄清")


# ════════════════════════════════════════════════════════════════
# DecisionPointMiddleware — 决策点「方案选择」指令注入 (2026-11-06)
# ════════════════════════════════════════════════════════════════

class DecisionPointMiddleware(BaseMiddleware):
    """决策点「方案选择」指令注入 (2026-11-06 首版, 2026-11-07 扩场景)。

    根因 (2026-11-06, 对标 OpenCode 多方案选择体验): LLM 遇决策点（工具连挂/
    任务歧义）习惯闷头硬试或反问开放问题（问号密集但无编号行）→
    parse_numbered_options 返回 [] → CLI 方案选择弹窗链路（ClarificationMiddleware
    → ctx.clarification_options → select_option）从不触发。用户体验 = 只有
    「允许/不允许」, 没有「给我几个方案让我挑」。

    2026-11-07 扩场景 (本轮): 原首版只覆盖「工具连续失败 ≥2」, LLM 闷头硬试
    但没失败（反复读同一文件、任务描述模糊）→ 无指令 → 无弹窗。本轮补 2 条触发:
      - 同参数重复调用 ≥2 (doom loop 类, 复用 LoopGuardMiddleware._call_key 粒度)
      - LLM 回复含犹豫词（或者/也可以/不确定/要不要）+ 回复 <2000 字（2026-11-07 由 500 放宽）+ 已有工具调用
        → 任务歧义信号, 注入「给 ≥2 个执行路径让用户挑」指令。

    设计（core 零 UI, 单挂点 on_tool_end）:
      - 数据源 = ctx.consecutive_failures（ReActDepthMiddleware.on_tool_end 维护,
        成功清零）— 同一工具连续失败 ≥ _DECISION_POINT_THRESHOLD 才注入;
      - 副作用只写 ctx.warnings（react_core 下一轮 LLM 调用前并入 <warnings> 块）;
        **不碰** ctx.interrupted / final_answer / needs_user_intervention —
        弹窗由既有澄清链路负责（LLM 读到指令后产出编号方案 → 纯文本收尾 →
        ClarificationMiddleware 解析 → CLI 弹窗）;
      - 单轮守卫: 每工具每 RunContext 只注入一次（_injected, 与
        TodoMiddleware.reset_task_state 同款跨 run 契约）;
      - 失败后成功 → 计数清零 → 新会话（reset_task_state 后）可再注入一次。
      - 指令措辞显式要求「1. 方案A / 2. 方案B / 3. 方案C」编号行格式,
        与 parse_numbered_options 正则 ^\\s*(\\d{1,2})[.、)]\\s*(\\S.*)$ 对齐,
        保证 LLM 产出可被解析 → 弹窗自动出现。
    """
    HOOKS = ("on_tool_end", "on_plan_check")

    _DECISION_POINT_THRESHOLD = 2
    # 2026-11-07 放宽 500→2000: 真 LLM 的决策/歧义性回复常见 500~1500 字, 旧 500 字门把
    # 该停下的「我打算采用方案A，因为…」形态全拦了 → 不注入指令 → 弹窗不出现;
    # >2000 字才视为已展开的长文 (非决策点)。犹豫词/决策词两分支共用, 一处放宽两处生效。
    _AMBIGUITY_MAX_LEN = 2000
    _AMBIGUITY_KEYWORDS = ("或者", "也可以", "不确定", "要不要", "还是", "取决于")
    # 2026-11-07 D: 决策性方案词 — LLM 面临真正的"选 A/B/C"路径抉择时,
    # 习惯自决闷头执行 (不反问、不编号、不犹豫) → 既有三个触发全不命中 →
    # 弹窗从不出现。本组词覆盖"我打算采用方案X / 我计划先X再Y"类自决语,
    # 命中即要求 LLM 停下让用户选 (on_plan_check 触发, 纯文本回复即弹)。
    _DECISION_KEYWORDS = (
        "我打算", "我计划", "我准备", "我选择", "我采用", "我推荐",
        "方案A", "方案B", "方案C", "第一种", "第二种", "第三种",
        "路径A", "路径B", "先读", "先写", "先实现", "先搜索",
    )

    _INSTRUCTION_TEMPLATE = (
        "[决策点] 工具 {name} 已连续失败 {n} 次。请停下来, 不要继续硬试同一方法。\n"
        "按 FAILURE RECOVERY 章节换方法：\n"
        "1. read_file 路径不存在 → 改用 search_files 定位正确路径；权限不足 → 改用 execute_shell cat/ls；参数错 → 修正 offset/limit 后重试\n"
        "2. write_file/edit_file 目录不存在 → 先 mkdir 再写；路径幻觉（写进仓库而非 ~/Desktop）→ 改为真实绝对路径\n"
        "3. execute_shell 超时 → 增大工具 timeout（≤600s）或拆成多段；退出码非 0 → 查 stderr 修正命令参数\n"
        "用编号列表给出 ≥2 个具体方案让用户选择（编号行必须写成 \"1. 方案…\" 形式，每条说明换什么工具/什么参数/什么路径）：\n"
        "1. 换工具/换参数继续（说明具体怎么换）\n"
        "2. 降级处理（基于已有结果继续交付，说明缺什么）\n"
        "3. 跳过本步骤（说明影响）\n"
        "结尾不要追加其它开放问句，把选择权交给用户。"
    )

    _AMBIGUITY_TEMPLATE = (
        "[决策点] 任务描述可能存在歧义, 当前执行路径不确定。请停下来,\n"
        "用编号列表给出 ≥2 个执行路径让用户选择（编号行必须写成 \"1. 方案…\" 形式）:\n"
        "1. 路径 A（说明做什么、怎么做）\n"
        "2. 路径 B（说明做什么、怎么做、与 A 的差异）\n"
        "结尾不要追加其它开放问句, 把选择权交给用户。"
    )

    _DECISION_TEMPLATE = (
        "[决策点] 你即将自决选择执行路径 (方案A/B/C)。请停下来,\n"
        "不要替用户做选择。用编号列表给出 ≥2 个可执行路径让用户选择\n"
        "（编号行必须写成 \"1. 方案…\" 形式, 且每条要说明做什么/怎么做/差异）:\n"
        "1. 路径 A（做什么 + 怎么做 + 优势/劣势）\n"
        "2. 路径 B（做什么 + 怎么做 + 优势/劣势 + 与 A 的差异）\n"
        "3. 路径 C（可选, 第三条备选）\n"
        "结尾不要追加其它开放问句, 把选择权交给用户。"
    )

    # 2026-12-03 Phase0: "砍需求"决策点 —— agent 以"先基础版/以后迭代"为由
    # 放弃任务书点名的功能(token)时，不许静默裁剪，必须交用户拍板。
    _SPEC_TRIM_TEMPLATE = (
        "[决策点] 你正在以「先做基础版 / 以后迭代」为由放弃任务书明确要求的 {names}。"
        "需求裁剪权在用户手里，不在你手里。请停下来，用编号列表给出 ≥2 个方案让用户选择\n"
        "（编号行写成 \"1. 方案…\" 形式）:\n"
        "1. 保留 {names}：现在就实现（做什么 + 怎么做）\n"
        "2. 暂缓 {names}：说明影响，请用户确认放弃\n"
        "结尾不要追加其它开放问句，把选择权交给用户。"
    )

    def __init__(self):
        # 已注入过指令的工具名 (每 RunContext 一次, reset_task_state 清)
        self._injected: set = set()
        # 2026-11-07: 犹豫词场景只注入一次（整 run, 不按工具名, 防刷屏）
        self._ambiguity_injected = False
        # 2026-11-07 D: 决策性方案词场景只注入一次（整 run, 防刷屏）
        self._decision_injected = False
        # 2026-12-03 Phase0: 需求裁剪场景只注入一次（整 run, 防刷屏）
        self._spec_trim_injected = False
        # 2026-11-07: 同参数重复调用计数（(工具名, 规范化参数) → 出现次数）
        self._call_seen: dict = {}

    def reset_task_state(self):
        """跨 run 契约（对齐 TodoMiddleware）: 新任务不继承旧注入标记。"""
        self._injected.clear()
        self._ambiguity_injected = False
        self._decision_injected = False
        self._spec_trim_injected = False
        self._call_seen.clear()

    def _make_call_key(self, name: str, args) -> str:
        """(工具名, 规范化参数) → 调用身份键 (与 LoopGuardMiddleware._call_key 同粒度)。

        下划线开头的私有键剔除; JSON 序列化 sort_keys 去顺序差异。
        """
        import json as _json
        if isinstance(args, str):
            try:
                args = _json.loads(args)
            except (_json.JSONDecodeError, TypeError):
                pass
        if isinstance(args, dict):
            args = {k: v for k, v in args.items() if not str(k).startswith("_")}
        try:
            canon = _json.dumps(args, sort_keys=True, ensure_ascii=False, default=str)
        except Exception:
            canon = str(args)
        return f"{name}:{canon}"

    async def on_tool_end(self, ctx: RunContext) -> None:
        streak = getattr(ctx, "consecutive_failures", None)
        if streak:
            for name, n in list(streak.items()):
                if n >= self._DECISION_POINT_THRESHOLD and name not in self._injected:
                    self._injected.add(name)
                    ctx.warnings.append(
                        self._INSTRUCTION_TEMPLATE.format(name=name, n=n)
                    )

        # 2026-11-07: 同参数重复调用 ≥2 次（doom loop 类, 不按工具名计数）
        # 数据源 = ctx._pending_tool_calls（本轮 pending, 含已执行的）;
        # 只在 on_tool_end 时统计, 避免中间件链早期调用误计。
        _pending = getattr(ctx, "_pending_tool_calls", None) or []
        for _tc in _pending:
            _fn = _tc.get("function", {}) or {}
            _n = _fn.get("name", "")
            if not _n:
                continue
            _key = self._make_call_key(_n, _fn.get("arguments", ""))
            self._call_seen[_key] = self._call_seen.get(_key, 0) + 1
            if self._call_seen[_key] >= 2 and _n not in self._injected:
                # 同参数重复 = 卡住信号, 按工具名去重（已注入过则跳过）
                self._injected.add(_n)
                ctx.warnings.append(
                    self._INSTRUCTION_TEMPLATE.format(name=_n, n=self._call_seen[_key])
                )

        # 2026-11-07: 任务歧义场景 — LLM 回复含犹豫词 + 短回复 + 已有工具调用
        # 三条件叠加降低误伤: 长回复（>2000 字, 2026-11-07 由 500 放宽）通常已展开说明, 不注入;
        # 无工具调用的首轮纯文本回复不注入（正常任务描述讨论）。
        if not self._ambiguity_injected:
            _reply = ctx.final_answer or getattr(ctx, "_pending_reply", "") or ""
            if _reply and len(_reply) < self._AMBIGUITY_MAX_LEN:
                _kw_hit = any(kw in _reply for kw in self._AMBIGUITY_KEYWORDS)
                _has_tools = bool(getattr(ctx, "tool_results", None))
                if _kw_hit and _has_tools:
                    self._ambiguity_injected = True
                    ctx.warnings.append(self._AMBIGUITY_TEMPLATE)

    async def on_plan_check(self, ctx: RunContext) -> None:
        """2026-11-07 D: 决策性方案词 — LLM 自决"选 A/B/C"时停下让用户挑。

        触发条件（叠加降低误伤）:
          - LLM 回复含 _DECISION_KEYWORDS（"我打算/我计划/我采用/方案A/先读…"）
          - 回复 <2000 字（2026-11-07 由 500 放宽; 长回复已展开, 不注入）
          - 每 run 只注入一次（_decision_injected 守卫, 防刷屏）
        副作用: 只写 ctx.warnings, 不碰 interrupted/final_answer（弹窗归澄清链路）。
        """
        if self._decision_injected:
            return
        _reply = ctx.final_answer or getattr(ctx, "_pending_reply", "") or ""
        if not _reply or len(_reply) > self._AMBIGUITY_MAX_LEN:
            return
        _kw_hit = any(kw in _reply for kw in self._DECISION_KEYWORDS)
        if _kw_hit:
            self._decision_injected = True
            ctx.warnings.append(self._DECISION_TEMPLATE)

        # 2026-12-03 Phase0: 需求裁剪决策点 —— 交付物/正文出现自我合理化措辞
        # 且对应的任务书 spec token 缺席 → 触发"要不要砍"弹窗，禁止静默裁剪。
        if not self._spec_trim_injected:
            _snap = getattr(ctx, "spec_snapshot", None)
            # criteria（P2 LLM 种子，此刻缺省）；dict 条目取 value
            if isinstance(_snap, dict):
                _spec_items = list(_snap.get("criteria") or _snap.get("items") or [])
            else:
                _spec_items = []

            def _spec_item_value(it: Any) -> str:
                if isinstance(it, dict):
                    return str(it.get("value", it))
                return str(it)

            _has_rationalization = bool(
                re.search(
                    r"先(?:出|做)?基础版|以后再?迭代|留待后续|基础版之外|最小核心|暂不实现",
                    _reply,
                )
            )
            if _has_rationalization and _spec_items:
                # 正文里点名的功能 token 缺席 → 认定正在裁剪
                _reply_l = str(_reply or "").lower()
                _missing = [
                    _spec_item_value(it)
                    for it in _spec_items
                    if _spec_item_value(it).lower() not in _reply_l
                ]
                if _missing:
                    self._spec_trim_injected = True
                    ctx.warnings.append(
                        self._SPEC_TRIM_TEMPLATE.format(
                            names="、".join(_missing[:3])
                        )
                    )


# ════════════════════════════════════════════════════════════════
# ReasoningMiddleware — 每轮先思考再调工具
# ════════════════════════════════════════════════════════════════

class ReasoningMiddleware(BaseMiddleware):
    """展示 LLM 思考过程，不强制"""
    HOOKS = ("on_plan_check",)

    async def on_plan_check(self, ctx: RunContext) -> Optional[HookResult]:
        pending = getattr(ctx, '_pending_tool_calls', None)
        if not pending:
            return None
        reply = getattr(ctx, '_pending_reply', '') or ''
        import re
        m = re.search(r'<thinking>(.*?)</thinking>', reply, re.DOTALL)
        if m:
            # 2026-12-20: 按用户要求, 思考链全文直接打到终端运行日志
            # (回退 11-13 的折叠展示)。全文仍归档 artifacts/reasoning.md (react_core P3)。
            _full = m.group(1).strip()
            print(f"    \033[2m💭 思考 · {len(_full)} 字\033[0m")
            for _ln in _full.splitlines():
                print(f"    \033[2m│ {_ln}\033[0m")
        return None


# ════════════════════════════════════════════════════════════════
# TodoMiddleware — 任务完整性保护
# ════════════════════════════════════════════════════════════════

class TodoMiddleware(BaseMiddleware):
    """防止 agent 在有未完成任务时过早退出

    当工具调用失败率过高且 agent 试图输出 final_answer 时，
    注入提醒并清除 final_answer，强制继续执行。

    修复 #054: 原挂 on_finish——主循环已结束，清 final_answer 无效
    （完全失效的死中间件）。改挂 on_tool_end：每轮工具结束后检查，
    此时 final_answer 刚出现，清掉它 LLM 才会继续下一轮。
    """
    HOOKS = ("on_tool_end",)

    _MAX_REMINDERS = 2

    def __init__(self):
        self._reminder_count = 0

    def reset_task_state(self):
        """任务开始时重置提醒计数"""
        self._reminder_count = 0

    async def on_tool_end(self, ctx: RunContext) -> None:
        # 仅在 agent 试图输出 final_answer 时检查
        if not ctx.final_answer:
            return

        if not ctx.tool_results:
            return

        total = len(ctx.tool_results)
        success = sum(1 for r in ctx.tool_results if r.get("success"))
        fail = total - success

        # 失败过半 + 至少 2 次失败 + 还有提醒额度 → 阻止过早退出
        if fail > success and fail >= 2 and self._reminder_count < self._MAX_REMINDERS:
            self._reminder_count += 1
            ctx.warnings.append(
                f"[任务未完成] 已执行 {total} 次工具调用，其中 {fail} 次失败。请检查失败原因并重试，不要过早结束。"
            )
            ctx.final_answer = ""
            ctx.interrupted = False  # 不中断，让 ReAct 继续循环


# ════════════════════════════════════════════════════════════════
# CompactionMiddleware — 智能上下文压缩（对标 Opencode compaction）
# ════════════════════════════════════════════════════════════════

class CompactionMiddleware(BaseMiddleware):
    """智能上下文压缩中间件 — 复用 ctx.context_budget，不覆盖"""
    HOOKS = ("on_llm_invoke",)

    async def on_llm_invoke(self, ctx: RunContext) -> None:
        """LLM 调用前检查上下文是否溢出，必要时压缩"""
        budget = getattr(ctx, 'context_budget', None)
        if budget is None:
            from .context_budget import ContextBudgetManager
            budget = ContextBudgetManager()
            ctx.context_budget = budget
        try:
            await budget.async_check_and_compact(ctx)
        except Exception:
            budget.check_and_compact(ctx)


# ════════════════════════════════════════════════════════════════
# PermissionMiddleware — 三级权限控制
# ════════════════════════════════════════════════════════════════

class ToolInterceptionMiddleware(BaseMiddleware):
    """工具拦截中间件 — 合并权限检查 + Shell 安全扫描 + Before/After/Error Hook

    单一洋葱层替代原 PermissionMiddleware + HookMiddleware 两层。
    执行顺序：
      1. 权限检查
      2. ShellGuard 安全扫描
      3. BeforeTool Hook（可 skip/abort）
    工具执行后：
      4. AfterTool / OnError Hook
    """
    HOOKS = ("on_wrap_tool_call", "on_tool_end")

    def __init__(self, config_path: Optional[str] = None, sandbox_mode: bool = False):
        from core.multi_agent_v2.tools.permission import get_permission_service
        from core.multi_agent_v2.tools.shell_guard import get_shell_guard
        from core.multi_agent_v2.tools.hooks import get_hook_manager
        self.permission_service = get_permission_service(config_path)
        self.shell_guard = get_shell_guard(sandbox_mode)
        self.hook_manager = get_hook_manager()

    async def on_wrap_tool_call(self, ctx: RunContext, next_mw: Callable) -> Any:
        """工具执行前：权限 + 安全扫描 + Before Hook（单一洋葱层）"""
        tool_name = getattr(ctx, '_current_tool_name', '')
        arguments = getattr(ctx, '_current_tool_arguments', {})

        if not tool_name:
            return await next_mw()

        # 1. 权限检查
        perm_result = self.permission_service.check(tool_name, arguments)

        if not perm_result.allowed:
            if perm_result.need_ask:
                return {
                    "success": False,
                    "result": {
                        "error": f"权限检查：需要您的确认\n\n工具: {tool_name}\n原因: {perm_result.reason}\n\n请回复 '允许' 或 '拒绝' 继续执行。"
                    },
                    "tool_call": {"name": tool_name, "arguments": arguments},
                }
            else:
                logger.warning(f"权限拒绝：{tool_name} - {perm_result.reason}")
                return {
                    "success": False,
                    "result": {
                        "error": f"权限拒绝：{tool_name}\n\n原因: {perm_result.reason}\n\n该操作已被安全策略禁止。"
                    },
                    "tool_call": {"name": tool_name, "arguments": arguments},
                }

        # 2. Shell 命令安全扫描
        if tool_name in ("execute_shell", "execute_command", "execute_script"):
            command = arguments.get("command", "") or arguments.get("code", "")
            if command:
                scan_result = self.shell_guard.scan(command)

                if not scan_result.safe:
                    high_risks = [r for r in scan_result.risks if r.level == "high"]
                    if high_risks:
                        # ShellGuard 只做风险探测与日志，不再一刀切静默拦截。
                        # 高危命令统一落到下方 check_tool_permission() → request_permission()，
                        # 由用户（有 TTY 时）决定 allow/deny；无人值守时由 unaskable_policy 裁决。
                        # 这样避免 grep -n "compile(" 这类被 ShellGuard 误匹配的命令
                        # 被直接拦死而不给用户确认机会（P0: shell_guard compile( 误匹配）。
                        risk_desc = "; ".join(sorted({r.description for r in high_risks}))
                        logger.warning(
                            f"ShellGuard 高危风险（交由权限闸裁决）：{tool_name} - {risk_desc}"
                        )
                        ctx.warnings.append(
                            f"[安全警告] ShellGuard 检测到高危模式: {risk_desc}，"
                            f"已提交权限确认，请留意弹窗。"
                        )

                    medium_risks = [r for r in scan_result.risks if r.level == "medium"]
                    if medium_risks:
                        risk_desc = "、".join([r.description for r in medium_risks])
                        ctx.warnings.append(
                            f"[安全警告] 检测到中危风险: {risk_desc}。请确保操作安全。"
                        )

        # 2.5 危险操作权限闸 (T2/T3/T4) — 叠加在 shell_guard 之后, 不改其边界
        from core.multi_agent_v2.tools.permission_gate import (
            check_tool_permission, denial_result,
        )
        gate = await check_tool_permission(tool_name, arguments, ctx)
        if not gate.allowed:
            logger.info(
                f"权限闸拦截 {tool_name}: tier={gate.tier} "
                f"canceled={gate.canceled} banned={gate.banned}"
            )
            return denial_result(tool_name, arguments, gate)

        # 3. BeforeTool Hook
        before_result = await self.hook_manager.run_before(tool_name, arguments)

        if before_result.skip:
            logger.info(f"BeforeTool 跳过 {tool_name}: {before_result.reason}")
            return {
                "success": False,
                "error": f"工具被跳过: {before_result.reason}",
                "result": {"error": f"工具被跳过: {before_result.reason}"},
                "tool_call": {"name": tool_name, "arguments": arguments},
            }

        if before_result.abort:
            logger.warning(f"BeforeTool 终止 {tool_name}: {before_result.abort_reason}")
            ctx.interrupted = True
            ctx.last_error = before_result.abort_reason
            return {
                "success": False,
                "error": f"执行终止: {before_result.abort_reason}",
                "result": {"error": f"执行终止: {before_result.abort_reason}"},
                "tool_call": {"name": tool_name, "arguments": arguments},
            }

        return await next_mw()

    async def on_tool_end(self, ctx: RunContext) -> HookResult:
        """工具执行后：AfterTool / OnError Hook"""
        if not ctx.tool_results:
            return HookResult()

        last_result = ctx.tool_results[-1]
        tool_call = last_result.get("tool_call", {})
        tool_name = tool_call.get("name", "")
        arguments = tool_call.get("arguments", {})

        if not tool_name:
            return HookResult()

        # AfterTool Hook（工具已成功执行）
        if last_result.get("success"):
            after_result = await self.hook_manager.run_after(tool_name, arguments, last_result.get("result"))

            if after_result.modify_result and after_result.result:
                last_result["result"] = after_result.result

        # OnError Hook（工具执行失败）
        if not last_result.get("success") and last_result.get("error"):
            error_msg = last_result.get("error", "")
            try:
                error = RuntimeError(error_msg)
            except Exception:
                error = Exception(error_msg)

            error_result = await self.hook_manager.run_error(tool_name, arguments, error)

            if error_result.retry:
                logger.info(f"Hook 请求重试: {tool_name}")
                return HookResult(jump_to="retry", reason=f"Hook 请求重试 {tool_name}")

        return HookResult()


# ════════════════════════════════════════════════════════════════
# ParallelBatchingMiddleware — 探查合批引导 (对标 OpenCode "fiber + prompt")
# ════════════════════════════════════════════════════════════════

class ParallelBatchingMiddleware(BaseMiddleware):
    """连续"一轮只发一个只读探查工具"→ 机制化注入合批指令。

    背景 (2026-10-20 oil-pipe 会话复盘): `prompts/system/base.txt` 早有"并发探查"
    的 MUST 约束, `project_analysis` 任务还会额外注入 `explore_discipline`, 但 LLM
    仍然 25 次串行 `execute_shell`(同一个 find 变体跑 3 次), 最后撞 25 次硬阈值被
    强制停止。结论: 静态提示在长上下文里会被稀释, 必须在循环内**按行为事实**介入。

    判定 (只读探查工具 = execute_shell / read_file / search_files / glob / grep):
      - 本轮只发 1 个只读探查调用 → streak + 1; 否则 streak 归零;
      - streak 达到阈值且本任务还没提示过 → 追加 forced_instructions, 只提示一次
        (防刷屏、防挤占上下文), 之后不再干预。

    只引导不拦截: 返回 None, 不 jump_to, 不改既有循环检测 / 频率阈值语义。
    """

    HOOKS = ("on_plan_check",)

    READONLY_PROBES = frozenset({
        "execute_shell", "read_file", "search_files", "glob", "grep",
    })
    STREAK_THRESHOLD = 3

    async def on_plan_check(self, ctx: RunContext) -> None:
        if getattr(ctx, "_parallel_hint_given", False):
            return
        pending = getattr(ctx, "_pending_tool_calls", None) or []
        if not pending:
            return

        names = [
            (tc.get("function") or {}).get("name", "")
            for tc in pending if isinstance(tc, dict)
        ]
        if len(pending) == 1 and names and names[0] in self.READONLY_PROBES:
            streak = getattr(ctx, "_serial_probe_streak", 0) + 1
        else:
            # 一轮发了多个工具(已在并行) 或 发的是非探查工具 → 不算串行探查
            streak = 0
        ctx._serial_probe_streak = streak

        if streak < self.STREAK_THRESHOLD:
            return

        ctx._parallel_hint_given = True
        ctx._serial_probe_streak = 0
        hint = (
            "⚡ 并行合批：你已连续 3 轮「一轮只发 1 个探查调用」。"
            "接下来相互独立的只读探查（不同目录 / 不同文件 / 不同子模块）"
            "必须在**同一轮**里合并发出（一次响应给多个 tool_calls），不要一轮一个。"
        )
        ctx.forced_instructions = (
            f"{ctx.forced_instructions}\n{hint}" if ctx.forced_instructions else hint
        )
        logger.info(
            "ParallelBatchingMiddleware: 连续 %d 轮单工具探查 → 注入并行合批指令",
            self.STREAK_THRESHOLD,
        )


# ════════════════════════════════════════════════════════════════
# QualityCheckMiddleware — AI 质检
# ════════════════════════════════════════════════════════════════

# 修复 #056: 删除 QualityCheckMiddleware
# （完整实现但 build_default_chain 从未 add 它——未上链的死中间件。
#   真实质检只有 react_core.py 里的 _ai_quality_check 在跑，不重复。
#   如未来需要中间件形态的质检，恢复此段并加进 build_default_chain。）
