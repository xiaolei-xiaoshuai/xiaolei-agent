"""
ContextBudgetManager — 上下文预算管理

在 ReAct 循环中主动检测上下文大小，当超出预算时压缩旧的
工具调用结果，保持 context 在可控范围内。

对标 Opencode compaction 系统：
  - Token 感知溢出检测（替代固定长度截断）
  - LLM 结构化摘要压缩（替代模板一句话）
  - tail_start 指针标记保留轮次
  - 上下文重排 [summary, tail, new]
  - 压缩后重放用户任务意图
  - 压缩结果持久化到 SQLite
"""

import json
import logging
import os
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .middleware import RunContext
from .text_utils import extract_fact_anchors
from ..prompts import get_builder

logger = logging.getLogger(__name__)

# ── LLM 摘要压缩提示词（对标 Opencode compaction agent prompt）──
_COMPACTION_SYSTEM_PROMPT = """You are a context summarization assistant for a coding agent.

Summarize the tool execution history below. Focus on:
1. Goal: what the user asked for
2. Progress: what tools were called, what was achieved/failed
3. Key findings: important data, errors, or decisions
4. Files: what files were created or modified
5. Next steps: what remains to be done

Output a concise structured summary. Use bullet points.
Do not mention the summarization process itself."""


# 方案⑥: 高价值 tool 分档 (含数据的 tool, 摘要预算提到 800, 16 条封顶优先保留)。
# 单一来源, 勿散字面量。普通 tool 维持 300。
_HIGH_VALUE_TOOLS = frozenset({
    "read_file", "fetch_url", "execute_shell", "web_search",
    "websearch", "webfetch", "bash", "shell", "execute_python",
})
_HIGH_VALUE_SUMMARY_BUDGET = 800   # 含数据 tool 摘要字符上限 (普通 300)
_HIGH_VALUE_DATA_SEGMENT = 300     # 模板摘要额外保留的结果正文前 N 字数据段
_NORMAL_SUMMARY_BUDGET = 300
# 数据 grounding 门证据: 完成门拒收循环依赖其存活的实抓数据源。仅保护 fetch_url
# (2026-09-21 GitHub 事故与 b1 守卫的直接证据工具); 其余 web_search 类保持可压缩,
# 避免与 test_compaction 既有"web_search 最旧可压"契约冲突 (区别于 read_file 可重放)。
_DATA_EVIDENCE_TOOLS = frozenset({"fetch_url"})


def estimate_tokens(text: str) -> int:
    """粗略 token 估算（中英文混合）"""
    if not text:
        return 0
    return int(len(text) / 3.5)


_DEFAULT_WINDOW_TOKEN_BUDGET = 12000

# 已播报过窗口解析结果的来源计数（每个来源最多打 3 次：防首个实例早于日志句柄挂载而丢失）
_WINDOW_LOGGED: Dict[str, int] = {}

# 最近一次压缩的快照，供 TUI 底栏等显示层读取（core 不 import cli，由 cli 层拉取。
# 保持单向依赖：cli.tui_chrome 在每 tick 读此处，context_budget 只写、不读 cli）。
_LAST_COMPRESSION: Dict[str, Any] = {
    "count": 0,
    "freed": 0,
    "ts": 0.0,
    "mode": "",
}
_COMPRESSION_TTL_SEC = 60  # 超过该秒数不再在底栏展示


def get_last_compression() -> Optional[str]:
    """返回最近一次压缩的底层显示文本（TTL 内有效），供 TUI 底栏读取。

    core 层不 import cli，由 cli 层主动拉取，保持单向依赖。返回 None 表示
    暂无可展示的压缩记录（未压缩过或已过 TTL）。
    """
    if _LAST_COMPRESSION["count"] <= 0:
        return None
    if time.time() - _LAST_COMPRESSION["ts"] > _COMPRESSION_TTL_SEC:
        return None
    return (
        f"📦 压缩 {_LAST_COMPRESSION['count']}条 → 释放 {_LAST_COMPRESSION['freed']}字符"
        f" ({_LAST_COMPRESSION['mode']})"
    )


def _load_window_config() -> Dict[str, Any]:
    """llm 窗口配置 — 单一来源 core.project_config（含项目级覆盖）。"""
    try:
        from core.project_config import load_app_config_llm
        return load_app_config_llm()
    except Exception:
        return {}


def _match_per_model_config(per: Dict[str, Any], model: str) -> Optional[int]:
    """per-model 配置匹配：先精确，再按"配置键是模型名前缀"最长匹配。

    例：配置键 `agnes-3.0-flash` 可命中 `agnes-3.0-flash-2026-01`。
    """
    if not per or not model:
        return None
    try:
        _v = int(per.get(model, 0) or 0)
        if _v > 0:
            return _v
    except (TypeError, ValueError):
        pass
    _norm = model.strip().lower()
    best_key, best_val, best_len = "", 0, -1
    for key, val in per.items():
        try:
            _iv = int(val or 0)
        except (TypeError, ValueError):
            continue
        if _iv <= 0 or not isinstance(key, str):
            continue
        _k = key.strip().lower()
        if not _k:
            continue
        if _norm == _k or _norm.startswith(_k) or _k.startswith(_norm):
            if len(_k) > best_len:
                best_key, best_val, best_len = _k, _iv, len(_k)
    return best_val or None


def _resolve_passthrough_window(model: Optional[str] = None) -> Optional[Tuple[int, str]]:
    """聚合网关型档案 (model_passthrough=True) 的窗口解析 — 走该档案的 fallback_models。

    freellmapi 的 `auto` 是**虚拟路由模型** (网关自己挑目标), 家族知识库当然
    查不到它; 但档案登记了 fallback_models = ("auto", "fusion", "claude-sonnet-4-5",
    "gpt-4o") 这类真实目标 — 用其中第一个能按家族推窗口的目标推, 标签注明来源。
    全部推不出 → None (调用方照旧掉 12000 兜底 + WARNING, 行为不变)。

    model 为 None 时先读 model_store 当前选择, 取 provider 名再查档案。
    """
    _model = (model or "").strip()
    _provider = ""
    if not _model:
        try:
            from core.engine.model_store import load_selection
            _sel, _provider = load_selection()
            _model = (_sel or "").strip()
        except Exception:
            pass
    if not _model:
        return None
    try:
        from core.engine.provider_registry import route
        _prof = route(_model)
    except Exception:
        _prof = None
    if _prof is None and _provider:
        try:
            from core.engine.provider_registry import get_profile
            _prof = get_profile(_provider)
        except Exception:
            _prof = None
    if _prof is None:
        return None
    try:
        from core.engine.model_windows import lookup_model_window
    except Exception:
        return None
    _cands = [m for m in (getattr(_prof, "fallback_models", None) or ()) if m]
    if not _cands:
        _dm = getattr(_prof, "default_model", "") or ""
        _cands = [_dm] if _dm else []
    for _c in _cands:
        _kb = lookup_model_window(_c)
        if _kb:
            return int(_kb[0]), f"passthrough[{_model}]→{_kb[1]}"
    return None


def resolve_window_budget_with_source(
    model: Optional[str] = None,
) -> Tuple[int, str]:
    """窗口预算 + 来源（供日志/诊断，**永不静默**）。

    优先级（高→低）:
      1. env XIAOLEI_WINDOW_TOKEN_BUDGET（真实验证/应急覆盖）
      2. config llm.model_context_windows[model]（含前缀匹配：agnes-3.0-flash 命中 -2026-01）
      3. **模型家族知识库** `core.engine.model_windows`（按厂商公布窗口 × 0.8，封顶 40 万）
      4. config llm.window_token_budget（**仅作未登记模型的兜底**，0/缺省=不启用）
      5. 12000 保守兜底，并打 WARNING（旧实现是静默的，于是 12000 跟了 3 个月没人发现）

    model 缺省时读 model_store 当前选择；任一环节失败都静默降级，永不抛。
    """
    _env = os.environ.get("XIAOLEI_WINDOW_TOKEN_BUDGET", "").strip()
    if _env.isdigit() and int(_env) > 0:
        return int(_env), "env:XIAOLEI_WINDOW_TOKEN_BUDGET"
    _cfg: Dict[str, Any] = {}
    try:
        if model is None:
            try:
                from core.engine.model_store import load_selection
                model, _provider = load_selection()
            except Exception:
                model = None
        _cfg = _load_window_config()
        # 用户没显式选过模型 → 用配置里的默认模型（别因为"没选过"就掉回 12000）
        if not model:
            _dm = _cfg.get("default_model")
            if isinstance(_dm, str) and _dm.strip():
                model = _dm.strip()
        # 2026-11-27: 聚合网关型档案 (model_passthrough=True, 如 freellmapi 的
        # "auto" 虚拟模型) 的默认模型本身无法按家族推窗口 → 用该档案的
        # fallback_models 里第一个**可推窗口**的模型推 (网关实际路由到的目标),
        # 而不是直接掉回 12000。全部推不出 → 照旧掉 12000 + WARNING。
        if model:
            _hit = _match_per_model_config(
                _cfg.get("model_context_windows") or {}, model)
            if not _hit:
                try:
                    from core.engine.model_windows import lookup_model_window
                    _kb = lookup_model_window(model)
                except Exception:
                    _kb = None
                if not _kb:
                    _kb = _resolve_passthrough_window(model)
            if _hit:
                return _hit, f"config.model_context_windows[{model}]"
            if _kb:
                return int(_kb[0]), f"model_window_kb:{_kb[1]}"
        # model 缺失 → 也尝试 passthrough 档案 (model_store 选中的 provider 兜底)
        if not model:
            _kb = _resolve_passthrough_window()
            if _kb:
                return int(_kb[0]), f"model_window_kb:{_kb[1]}"
    except Exception:
        pass
    try:
        _g = int(_cfg.get("window_token_budget", 0) or 0)
        if _g > 0:
            return _g, "config.window_token_budget(兜底)"
    except (TypeError, ValueError):
        pass
    logger.warning(
        "窗口预算落到 12000 兜底：模型 %r 无法从配置或家族知识库解析（"
        "→ 请确认 config.llm.model_context_windows 或 core/engine/model_windows.py 是否覆盖该模型；"
        "该兜底会让压缩异常频繁）", model)
    return _DEFAULT_WINDOW_TOKEN_BUDGET, "fallback:12000"


def resolve_window_token_budget(model: Optional[str] = None) -> int:
    """窗口预算单一来源 — 锚定模型真实上下文 (P1.5, 2026-10-06)。

    只返回数值；来源走 `resolve_window_budget_with_source()`。
    解析顺序见该函数 docstring（env > per-model config > 家族知识库 > 全局兜底 > 12000+告警）。
    """
    return resolve_window_budget_with_source(model)[0]


class BudgetStats:
    """压缩统计"""
    def __init__(self):
        self.total_compactions = 0
        self.total_compacted_entries = 0
        self.total_saved_chars = 0

    def record(self, entries_count: int, saved_chars: int):
        self.total_compactions += 1
        self.total_compacted_entries += entries_count
        self.total_saved_chars += saved_chars

    def summary(self) -> str:
        if self.total_compactions == 0:
            return "未发生压缩"
        return (
            f"压缩{self.total_compactions}次, "
            f"共压缩{self.total_compacted_entries}条, "
            f"节省约{self.total_saved_chars}字符"
        )


# 全局单例
_budget_stats = BudgetStats()


def get_budget_stats() -> BudgetStats:
    return _budget_stats


class ContextBudgetManager:
    """上下文预算管理器（增强版 — 对标 Opencode compaction 系统）

    配置参数:
      max_context_chars:          最大上下文总字符数（默认按 token 窗口折算，见 __init__）
      safety_margin:              为输出预留的安全空间（默认 20000 字符）
      min_prune_chars:            单次最少释放量，防止频繁微调（默认 15000 字符）
      protected_recent_turns:     最近 N 轮保留不做 LLM 压缩（默认 3）
      min_rounds_before_compact:  至少 N 轮后才触发压缩（默认 4）
      history_token_budget:       _conversation_history 的 token 预算（默认 6000）
      use_llm_compaction:         是否启用 LLM 压缩（默认 True，回退到模板）
    """

    def __init__(
        self,
        max_context_chars: Optional[int] = None,
        safety_margin: int = 2000,
        min_prune_chars: int = 1500,
        protected_recent_turns: int = 2,
        min_rounds_before_compact: int = 2,
        history_token_budget: Optional[int] = None,
        use_llm_compaction: bool = True,
        use_v1_compaction: bool = True,
        window_token_budget: Optional[int] = None,
        compact_trigger_ratio: float = 0.85,
        sliding_window_turns: int = 16,
    ):
        self.safety_margin = safety_margin
        self.min_prune_chars = min_prune_chars
        self.protected_recent_turns = protected_recent_turns
        self.min_rounds_before_compact = min_rounds_before_compact
        self.use_llm_compaction = use_llm_compaction
        self.use_v1_compaction = use_v1_compaction
        # P1 (2026-10-05): 滑窗 + 85% 触发 — 对齐 opencode "按需压缩", 平时 0 压缩 0 LLM
        # P1.5 (2026-10-06): 窗口预算锚定模型真实上下文 (env > per-model config > global > 12000)
        self.window_token_budget_source = "explicit"
        if window_token_budget is not None:
            self.window_token_budget = window_token_budget
        else:
            # 2026-10-21: 记下来源并打一次 INFO —— 窗口是"按模型算"的，必须能看见
            # 它算成了多少、依据是什么（旧实现完全不吭声，12000 兜底跟了 3 个月）。
            self.window_token_budget, self.window_token_budget_source = (
                resolve_window_budget_with_source()
            )
            # 每个来源前 3 次都打（不是只打一次）：首次构造可能早于 --log-file
            # 句柄挂载，打一次就丢，e2e6 里就完全没看到这行。
            global _WINDOW_LOGGED
            _seen = _WINDOW_LOGGED.get(self.window_token_budget_source, 0)
            if _seen < 3:
                _WINDOW_LOGGED[self.window_token_budget_source] = _seen + 1
                logger.info(
                    "上下文窗口预算: %s token (来源: %s)",
                    self.window_token_budget, self.window_token_budget_source,
                )
        # 2026-10-21: 与窗口同比例 —— 固定 6000（截断线 12000 token）在 400K 窗口下
        # 会把滑窗该保留的对话过早丢掉；缺省取窗口的 5%（下限 6000，显式传值优先）。
        self.history_token_budget = (
            history_token_budget if history_token_budget is not None
            else max(6000, int(self.window_token_budget * 0.05))
        )
        # 2026-10-21: chars 口径默认值必须与 token 窗口**同量级**, 否则它会变成
        # 事实上的主触发线。旧默认 8000 chars (再减 2000 安全边 → 6000) 只有
        # 12000 token 窗口的 ~15% —— 真实运行里子代理每读一个 6.5KB 文件就触发
        # 一次压缩 (每步烧一次 LLM 摘要调用), 摘要又把正文抹掉 → 模型重读 →
        # 再压缩 → 429 风暴 + 上下文抖动 + 子代理超时 / 死循环
        # (probe_loopdiag.log 08:32 连续 4 次 "P1 压缩触发", 子代理 60s 超时)。
        # 现在缺省 = token 窗口 × 4 chars/token, 让 85% token 线先说话;
        # 显式传值 (测试/特殊场景) 一律尊重。
        if max_context_chars is None:
            self.max_context_chars = int(self.window_token_budget * 4)
        else:
            self.max_context_chars = max_context_chars
        self.compact_trigger_ratio = compact_trigger_ratio
        self.sliding_window_turns = sliding_window_turns

        self._total_compactions = 0
        self._session_id: str = ""
        self._store: Any = None
        self._cached_total_chars = -1
        self._cached_ctx_task = ""
        self._cached_ctx_depth = -1
        self._v1_compactor: Any = None  # lazy init

    # ────────────────────────────────────────────────
    # Token 估算
    # ────────────────────────────────────────────────

    def _invalidate_cache(self):
        """标记缓存失效"""
        self._cached_total_chars = -1

    def _compute_total_chars(self, ctx: RunContext) -> int:
        """全量计算（不缓存）"""
        total = 0
        for r in ctx.tool_results:
            total += len(str(r.get("result", "")))
            total += len(r.get("tool_call", {}).get("name", ""))
        for msg in getattr(ctx, '_conversation_history', []):
            total += len(str(msg.get('content', '')))
        total += len(ctx.knowledge_context)
        if ctx.plan:
            for step in ctx.plan:
                total += len(step.description)
        total += len(ctx.final_answer)
        if ctx.last_error:
            total += len(ctx.last_error)
        return total

    def get_total_chars(self, ctx: RunContext) -> int:
        """估算当前上下文总字符数"""
        return self._compute_total_chars(ctx)

    def _estimate_conversation_tokens(self, ctx: RunContext) -> int:
        """估算 _conversation_history 的 token 数"""
        total = 0
        for msg in getattr(ctx, '_conversation_history', []):
            total += estimate_tokens(str(msg.get('content', '')))
            if msg.get("tool_calls"):
                for tc in msg["tool_calls"]:
                    total += estimate_tokens(str(tc.get("function", {}).get("name", "")))
                    total += estimate_tokens(str(tc.get("function", {}).get("arguments", "")))
        return total

    def is_overflow(self, ctx: RunContext) -> bool:
        """判断是否超出预算（含 conversation_history）"""
        return self._get_overflow_excess(ctx) > 0

    def _get_overflow_excess(self, ctx: RunContext, total_chars: Optional[int] = None) -> int:
        """计算超出预算的字符数，支持传入已计算的总字符"""
        threshold = self.max_context_chars - self.safety_margin
        current = total_chars if total_chars is not None else self.get_total_chars(ctx)
        return max(0, current - threshold)

    # ────────────────────────────────────────────────
    # 选择要压缩的条目
    # ────────────────────────────────────────────────

    def _select_entries_to_compact(self, ctx: RunContext,
                                   excess: Optional[int] = None) -> int:
        """选择哪些旧条目要压缩，返回要压缩的数量

        P1: LLM 兜底 pass 保留最近 protected_recent_turns (默认 2) 作为核心,
        其余从最旧开始压缩。与滑窗裁剪 (保留 sliding_window_turns 默认 16) 分工:
        滑窗先白嫖裁到 16, 仍超 85% 才 LLM 把 16 再压到 2。
        """
        total = len(ctx.tool_results)
        protected = self.protected_recent_turns
        if total <= protected:
            return 0
        if total < self.min_rounds_before_compact:
            return 0

        compactable = total - protected
        if compactable <= 0:
            return 0

        if excess is None:
            excess = self._get_overflow_excess(ctx)
        if excess <= 0:
            return 0

        prune_target = max(excess + self.safety_margin, self.min_prune_chars)
        chars_freed = 0

        # 数据 grounding 门证据保护: 压缩前缀内出现成功 fetch_url (实抓数据, b1 守卫
        # L455 依赖其存活, 摘要掉后证据永久丢失) → 可压缩上限截到该条目前, 只压它之前
        # 的低价值条目; 前 0 条即证据时本 pass 不动, 交给滑窗裁剪保留。
        for i in range(compactable):
            e = ctx.tool_results[i]
            if e.get("success") and e.get("tool_call", {}).get("name", "") in _DATA_EVIDENCE_TOOLS:
                compactable = i
                break
        if compactable <= 0:
            return 0

        for i in range(compactable):
            entry = ctx.tool_results[i]
            chars_freed += len(str(entry.get("result", "")))
            if chars_freed >= prune_target:
                return i + 1

        return compactable

    # ────────────────────────────────────────────────
    # 模板摘要（回退方案，不改动）
    # ────────────────────────────────────────────────

    def generate_compaction_summary(self, entries: List[Dict],
                                    task_description: str = "") -> str:
        """增强模板摘要 — 提取文件路径 / 搜索查询 / 关键结果 / 错误

        阶段5(P0): 加锚点兜底(对标 hermes H12)——
        ① 置顶"当前未决任务"(task_description 逐字), THE SINGLE MOST IMPORTANT FIELD
        ② 已完成的动作 + 涉及文件 + 最近报错
        ③ 返回带 handoff 硬指令前缀(防 LLM 误重启旧任务/反问"你指哪个")
        LLM 摘要超时/失败时不再糊掉语义层。
        """
        if not entries:
            return task_description[:200] if task_description else ""

        from core.memory.session_memory_compaction import COMPACTION_HANDOFF_PREFIX

        tool_names: List[str] = []
        success_count = 0
        fail_count = 0
        files: List[str] = []
        queries: List[str] = []
        errors: List[str] = []
        results: List[str] = []
        data_segments: List[str] = []  # 方案⑥: 高价值 tool 的结果正文数据段 (非纯元信息)
        fact_anchors: List[str] = []   # T1a/V2: 高价值事实锚原文行 (坐标/结论), 保证压缩后仍可见

        for e in entries:
            tc = e.get("tool_call", {})
            name = tc.get("name", "")
            ok = e.get("success", False)
            args = tc.get("arguments", {})
            if name:
                tool_names.append(name)
            if ok:
                success_count += 1
            else:
                fail_count += 1

            if name in ("write_file", "edit_file"):
                p = args.get("path", "")
                if p:
                    files.append(p)
            elif name in ("web_search", "search"):
                q = args.get("query", "")
                if q and q not in queries:
                    queries.append(q[:60])
            elif name in ("fetch_url", "read_file"):
                u = args.get("url", "") or args.get("path", "")
                if u:
                    results.append(f"{name}: {u[:60]}")

            # 方案⑥: 高价值 tool (含数据) 额外保留结果正文前 300 字数据段,
            # 防"早期读到关键数据 → 摘要只有文件名没有内容 → LLM 回看不到 → 假完成"。
            if name in _HIGH_VALUE_TOOLS and ok:
                _res = e.get("result", {})
                if isinstance(_res, dict):
                    _body = str(_res.get("data", "") or _res.get("output", "") or _res.get("content", ""))
                elif isinstance(_res, str):
                    _body = _res
                else:
                    _body = str(_res)
                if _body.strip():
                    data_segments.append(_body[:_HIGH_VALUE_DATA_SEGMENT])

            # T1a/V2 (ARC-14 根因): 从**任意** tool 结果里按 value-priority 抽坐标/结论行,
            # 不受字符预算截断吞掉。事实锚必须进 summary 文本 (旧条目会被整体删除),
            # 否则压缩后坐标结构永久丢失 → 模型看不见自己的发现 → 从头重推。
            _res = e.get("result", {})
            if isinstance(_res, dict):
                _fact_body = str(_res.get("data", "") or _res.get("output", "") or _res.get("content", ""))
            elif isinstance(_res, str):
                _fact_body = _res
            else:
                _fact_body = str(_res)
            if _fact_body.strip():
                for _a in extract_fact_anchors(_fact_body):
                    if _a not in fact_anchors:
                        fact_anchors.append(_a)

            result_data = e.get("result", {})
            if isinstance(result_data, dict):
                if not ok:
                    err = str(result_data.get("error", "") or result_data.get("message", "") or "")
                    if err and err not in errors:
                        errors.append(err[:80])

        tools_unique = list(dict.fromkeys(tool_names))
        tools_summary = ", ".join(tools_unique[:6])
        if len(tools_unique) > 6:
            tools_summary += f" 等 {len(tools_unique)} 种工具"

        # ① 置顶: 当前未决任务(逐字, 最重要)
        parts = [COMPACTION_HANDOFF_PREFIX]
        if task_description:
            parts.append(f"## 当前未决任务(THE SINGLE MOST IMPORTANT — 继续完成别重启)\n{task_description[:300]}")
        # ② 已完成动作
        parts.append(
            f"[上下文压缩] 之前 {len(entries)} 轮：{tools_summary}，"
            f"✅{success_count} ❌{fail_count}"
        )
        # ③ 涉及文件 / 查询 / 结果 / 报错
        if files:
            files_str = "; ".join(files[:3])
            parts.append(f"📄 {files_str}")
        if queries:
            parts.append(f"🔍 {'; '.join(queries[:2])}")
        if results:
            parts.append(f"📍 {'; '.join(results[:2])}")
        if errors:
            err_str = errors[0]
            parts.append(f"⚠️ {err_str}")
        # 方案⑥: 高价值 tool 的关键数据段 (前 300 字, 最多 2 段) — 不只元信息
        if data_segments:
            parts.append(f"📊 数据段: " + " | ".join(data_segments[:2]))
        # T1a/V2: 事实锚原文行 (坐标/结论) — 直接引用不重推, 不受字符预算截断吞掉。
        if fact_anchors:
            parts.append("🧭 事实锚（原文保留，直接引用不重推）: " + " ⏐ ".join(fact_anchors))
        # 2026-10-10 先摘要再裁剪: 加"翻日志"指针 — 摘要只做结构化路标,
        # 旧条目原文在 conversation_ledger (append-only 全量账本), 需要时 search_history 翻回。
        parts.append(
            "📎 以上摘要仅保留结构化要点。被裁剪的旧工具调用原文仍在 conversation_ledger 账本, "
            "若需某一步细节, 用 search_history 按关键词/文件名翻回原文, 不必凭摘要猜。"
        )
        return "\n".join(parts)

    # ────────────────────────────────────────────────
    # LLM 摘要压缩
    # ────────────────────────────────────────────────

    async def _llm_summarize(self, entries: List[Dict],
                             task_description: str) -> str:
        """调用 LLM 对压缩的条目生成结构化摘要

        对标 Opencode 的 compaction agent：
        - 专用 system prompt
        - 结构化输出（Goal/Progress/Key Findings/Next Steps）
        - 失败时回退到模板摘要
        """
        try:
            from core.engine.llm_backend import get_llm_router
            router = get_llm_router()
            if not router or not router.is_available():
                return self.generate_compaction_summary(entries, task_description)

            # 构造历史文本（限制每条目 300 字，防超长 prompt 导致 LLM 截断）
            history_lines = [f"## User Task\n{task_description[:500]}\n"]
            for i, e in enumerate(entries[-20:]):  # ponytail: 最多取最近 20 条
                tc = e.get("tool_call", {})
                name = tc.get("name", "?")
                ok = "SUCCESS" if e.get("success") else "FAILED"
                args = tc.get("arguments", {})
                result = e.get("result", {})
                # 方案⑥: 摘要分档 — 高价值 tool (含数据) 800 字, 普通 300 字
                _budget = _HIGH_VALUE_SUMMARY_BUDGET if name in _HIGH_VALUE_TOOLS else _NORMAL_SUMMARY_BUDGET
                # T1a/V2: 先按 value-priority 抽事实锚原文行, 拼在 Result 前 —
                # Result 会被 _budget 字符预算截断, 坐标结构可能被吞; 事实锚单独保留。
                _fact_body = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False, default=str)
                _anchors = extract_fact_anchors(_fact_body)
                _anchor_line = ("\nFACT ANCHORS (preserve verbatim, do NOT re-derive): "
                                + " ⏐ ".join(_anchors)) if _anchors else ""
                history_lines.append(
                    f"### Call {i+1}: {name} ({ok})\n"
                    f"Args: {json.dumps(args, ensure_ascii=False, default=str)[:200]}\n"
                    f"Result: {json.dumps(result, ensure_ascii=False, default=str)[:_budget]}"
                    f"{_anchor_line}\n"
                )

            history_text = "\n".join(history_lines)

            messages = [
                {"role": "system", "content": _COMPACTION_SYSTEM_PROMPT},
                {"role": "user", "content": history_text},
            ]

            import asyncio
            # 响应性修复 (2026-10-07, 对标 Opencode): 走流式 + T4 看门狗, 而非
            # 非流式 + 单一总超时。旧实现 router.chat() 在思考期零 token 产出,
            # 外层 60s wait_for 把"还在想"和"没响应"混为一谈 → 必炸本地思考型模型。
            # 流式 chat_structured_stream 内置 _accumulate_stream 看门狗
            # (XIAOLEI_STREAM_STALL_TIMEOUT, 默认 30s 无新 chunk 即 abort), 与总
            # 时长解耦; 外层 300s 仅作上限保险丝。绕过 force_non_stream 门控
            # (它只在 chat_stream_compat 消费, 本路径直调流式方法)。
            response = await asyncio.wait_for(
                router.chat_structured_stream(
                    messages, temperature=0.3, max_tokens=2048),
                timeout=300,
            )
            if response and not getattr(response, "is_mock", False):
                text = response.content or ""
            else:
                text = ""
            if text and text.strip() and len(text) > 20:
                return text.strip()
        except asyncio.TimeoutError:
            logger.warning("LLM 压缩超时，使用模板摘要")
        except Exception as e:
            logger.warning(f"LLM 压缩失败: {e}，使用模板摘要")

        return self.generate_compaction_summary(entries, task_description)

    # ────────────────────────────────────────────────
    # 重建对话历史 + 重排
    # ────────────────────────────────────────────────

    def _rebuild_after_compaction(self, ctx: RunContext,
                                  compacted_count: int, summary: str) -> str:
        """压缩后重建上下文

        对标 Opencode 的 filterCompactedEffect + reorder：

        1. tool_results 重排为 [summary_note, tail..., new...]
        2. _conversation_history 重建：删除旧消息 + 插入摘要消息
        3. knowledge_context 追加摘要

        Returns:
            summary_note 的摘要文本
        """
        # 1. 替换 tool_results
        self._invalidate_cache()
        summary_note: Dict[str, Any] = {
            "compacted": True,
            "summary": summary,
            "count": compacted_count,
            # 形状统一: 摘要占位条目也带 tool_call/success/result, 直接索引
            # r["tool_call"]["name"] 的消费方不 KeyError; name 用专属标记,
            # 按工具名过滤的逻辑 (fetch_url 证据提取等) 天然跳过它。
            "tool_call": {"name": "context_compaction", "arguments": {}},
            "success": True,
            "result": f"[上下文已压缩] 之前 {compacted_count} 条工具结果摘要:\n{summary}",
        }
        ctx.tool_results = [summary_note] + ctx.tool_results[compacted_count:]

        # 2. 重建 _conversation_history
        # 每个压缩的 entry 对应 ~2 条消息（1 tool msg + 1 assistant msg）
        if getattr(ctx, '_conversation_history', None):
            n_remove = min(compacted_count * 2, len(ctx._conversation_history) - 1)
            ctx._conversation_history = ctx._conversation_history[n_remove:]
            ctx._conversation_history.insert(0, {
                "role": "system",
                "content": f"[上下文摘要] 以下是对之前 {compacted_count} 轮工具调用结果的结构化摘要：\n{summary}",
            })

            # P0-2A: task_description 不进摘要 — 压缩后以 system 消息保留原文全文。
            # 疑点整理/多文件提取类任务里 task 本身是工作清单，摘要会把"提取全部 15 份"
            # 的目标吞掉，模型只读完 1 份就认为"够了"提前收尾。压缩摘要只覆盖 tool 结果，
            # 任务全文作为独立 system 锚点永久保留（不受 n_remove 截断影响）。
            _task_full = (getattr(ctx, 'task_description', '') or '').strip()
            if _task_full:
                _anchor = {
                    "role": "system",
                    "content": (
                        "[任务锚点] 原始任务全文（未被摘要替代，始终有效）：\n"
                        f"{_task_full}\n"
                        "请完整执行上述任务的全部内容，不要因上下文压缩就只做完一部分。"
                    ),
                }
                # 去重：若已有相同任务锚点则不重复插入（多次压缩场景）
                _existing = [m for m in ctx._conversation_history
                             if m.get("role") == "system" and "[任务锚点]" in str(m.get("content", ""))]
                if not _existing:
                    # 插在摘要(index 0)之后，不抢占 index 0 —— 既有 test_compaction.py
                    # 断言压缩后 index 0 是 [上下文摘要]，锚点放 index 1 不破坏该约定。
                    ctx._conversation_history.insert(1, _anchor)

            # 截断到历史 token 预算（单次扫描决定保留范围）
            # P0-2 修复: 保留所有**连续 system 头消息**（[上下文摘要] + [任务锚点]），
            # 旧版 hist[:1] 只保 index 0，会在截断触发时把任务锚点（index 1）丢掉，
            # 导致压缩后任务目标再次丢失。
            budget_tokens = self.history_token_budget * 2
            hist = ctx._conversation_history
            if len(hist) > 2:
                # 连续 system 头消息数（摘要 + 任务锚点 + 其它 system），这些全保留
                _sys_head = 0
                for _m in hist:
                    if _m.get("role") == "system":
                        _sys_head += 1
                    else:
                        break
                _sys_head = max(_sys_head, 1)
                # 从尾部向前扫描，找到第一个使累积 ≤ budget 的位置（system 头永不切）
                accum = 0
                keep_from = len(hist) - 1
                for i in range(len(hist) - 1, _sys_head, -1):
                    accum += estimate_tokens(str(hist[i].get('content', '')))
                    if accum > budget_tokens:
                        keep_from = i + 1
                        break
                if keep_from > _sys_head:
                    ctx._conversation_history = hist[:_sys_head] + hist[keep_from:]
                    self._invalidate_cache()

        # 3. tool_results 总量封顶：保留摘要 + 最多 15 条
        # 方案⑥: 高价值 tool (read_file/fetch_url/execute_shell/web_search 等含数据 tool)
        # 优先保留 — 不再纯时间序 (早期 read/fetch 是 LLM 后续步回看的关键数据, 纯时间序会先挤掉)。
        # 排序规则: 尾 15 条里, 若某条是低价值 tool 且存在更早的高价值 tool 被挤掉,
        # 用该高价值 tool 替换 (总数保持 16 = 摘要 1 + 保留 15)。
        _MAX_TOOL_RESULTS = 16
        if len(ctx.tool_results) > _MAX_TOOL_RESULTS:
            _tail = ctx.tool_results[-(_MAX_TOOL_RESULTS - 1):]
            _head = ctx.tool_results[:1]  # 摘要 note
            _squeezed = ctx.tool_results[len(_head):len(ctx.tool_results) - len(_tail)]
            # 被挤掉条目里的高价值 tool, 按原顺序取, 替换尾部里的低价值 tool
            _high_squeezed = [
                e for e in _squeezed
                if e.get("tool_call", {}).get("name", "") in _HIGH_VALUE_TOOLS
            ]
            if _high_squeezed:
                _replace_slots = [
                    i for i, e in enumerate(_tail)
                    if e.get("tool_call", {}).get("name", "") not in _HIGH_VALUE_TOOLS
                ]
                for _slot, _high in zip(_replace_slots, _high_squeezed):
                    _tail[_slot] = _high
            ctx.tool_results = _head + _tail

        # 4. 追加到 knowledge_context
        if ctx.knowledge_context:
            ctx.knowledge_context = ctx.knowledge_context[-2000:] + "\n" + summary
        else:
            ctx.knowledge_context = summary

        return summary

    # ────────────────────────────────────────────────
    # 重放指令
    # ────────────────────────────────────────────────

    def _set_replay_instructions(self, ctx: RunContext, summary: str):
        """压缩后设置重放指令 + 同步 STM

        2026-11-13 (58ef4a58 用户拍板): 压缩保持自动机制 (不工具化 — 工具化则
        「永远可能不触发」且破坏直接压缩的流畅), 改为**让模型知道压缩过后该
        怎么处理** — 对标 OpenCode 压缩后 checkpoint 引导: 基于摘要续做, 重查
        重读素材是正常行为, 无需向用户提及压缩过程。旧尾句「不要再重复已经
        完成的工作」升级为「压缩后行为规范」三条, 取代已移除的刀5哨兵
        (哨兵按全程累计计数, 压缩后合法重查被误判「无进展」强制收尾)。
        """
        ctx.forced_instructions = get_builder().load("system/compaction").format(
            count=len(ctx.tool_results), summary=summary,
        ).rstrip("\n")

        # 2026-11-20 (plan-only): L4 压缩重注入 — 压缩会丢每轮 system 里的 plan_only
        # 模块, forced_instructions 是唯一每轮必见的位: 规划模式仍开 → 把计划文件
        # 路径 + 「继续写计划别从头」补进去 (plan_file_path 喂进去, 死路径接通)。
        if getattr(ctx, "plan_only_mode", False):
            try:
                from core.multi_agent_v2.agents.plan_mode_gate import (
                    plan_file_path as _pf, plan_mode_strict as _ps,
                )
                _note = (
                    f"\n\n[规划模式仍在] 本轮处于 plan-only: 唯一写通道 = 计划文件 "
                    f"{_pf(getattr(ctx, 'session_id', '') or '')} (write_file 限此路径)。"
                )
                if _ps():
                    _note += " strict 零工具: 只 write_todos / update_goal / 写计划文件。"
                _note += " 压缩后别从头重做, 已写的计划/探查继续; 完成后 update_goal(complete) 收尾。"
                ctx.forced_instructions += _note
            except Exception:
                pass

        # 同步 STM：将 ContextBudget 的摘要也写入 STM，保持两层压缩一致
        try:
            from core.memory.short_term_memory import get_memory_manager
            stm = get_memory_manager()
            # 修复(B3/N2): user_id 从 ctx 取（run_react #003 透传链路），
            # 不再写死 cli_user；role=system 表明这是压缩摘要，不是发言
            _uid = str(getattr(ctx, 'user_id', '') or '')
            stm.add(_uid or "default_user", "system",
                    f"[上下文压缩摘要] {summary[:500]}")
        except Exception:
            pass

    # ────────────────────────────────────────────────
    # 持久化
    # ────────────────────────────────────────────────

    def _persist_compaction(self, ctx: RunContext,
                            compacted_count: int, summary: str):
        """将压缩记录持久化到 SQLite"""
        if not self._session_id or not self._store:
            return
        try:
            tail_start = len(ctx.tool_results)
            self._store.save_compaction(
                self._session_id, ctx.react_depth,
                summary, tail_start,
            )
        except Exception as e:
            logger.debug(f"持久化压缩记录失败: {e}")

    def init_session(self, session_id: str, store: Any):
        """初始化会话绑定（由 run_react 调用）"""
        self._session_id = session_id
        self._store = store

    # ────────────────────────────────────────────────
    # P1 滑窗裁剪 (0 LLM, opencode 同款"按需裁剪"思想)
    # ────────────────────────────────────────────────

    def _sliding_window_prune(self, ctx: RunContext) -> bool:
        """P1: 0-LLM 滑窗裁剪 — 丢最旧 tool_results, 保留最近 sliding_window_turns 轮。

        opencode 思想: 上下文管理先裁剪(不烧 token), 裁完不够再升级 LLM 摘要。
        本方法只动 ctx.tool_results 和 ctx._conversation_history, 0 LLM 调用,
        把"每轮自动压缩"降级成"窗口紧张才动手 + 先白嫖裁剪"。

        Returns: True 表示裁完仍超 85% 窗口(需升级 LLM 摘要), False 表示已降到 85% 以下。
        """
        keep = self.sliding_window_turns
        total = len(ctx.tool_results)
        if total <= keep + 1:
            # tool_results 太少, 没法裁; 仍可能 _conversation_history 撑大
            pass
        else:
            # T1a/V2: 滑窗直接丢最旧条目, 零保护 → 丢弃前抽事实锚, 作为 system
            # 消息注入 _conversation_history (仿任务锚点做法, 不占 index 0)。
            _dropped = ctx.tool_results[:total - keep]
            _rescued: List[str] = []
            for _e in _dropped:
                _res = _e.get("result", {}) if isinstance(_e, dict) else {}
                if isinstance(_res, dict):
                    _fb = str(_res.get("data", "") or _res.get("output", "") or _res.get("content", ""))
                elif isinstance(_res, str):
                    _fb = _res
                else:
                    _fb = str(_res)
                for _a in extract_fact_anchors(_fb):
                    if _a not in _rescued:
                        _rescued.append(_a)
            if _rescued:
                _hist = getattr(ctx, '_conversation_history', None) or []
                _anchor_msg = {"role": "system",
                               "content": "🧭 事实锚（压缩前保留，直接引用不重推）: " + " ⏐ ".join(_rescued)}
                if not any("🧭 事实锚（压缩前保留" in str(m.get("content", "")) for m in _hist):
                    ctx._conversation_history = _hist[:1] + [_anchor_msg] + _hist[1:]

            # 保留最近 keep 条 tool_results (最旧 total-keep 条丢掉)
            ctx.tool_results = ctx.tool_results[-keep:]
            self._invalidate_cache()
        # _conversation_history 同步裁到最近 N 轮 + 连续 system 头 (摘要/锚点永保)
        hist = getattr(ctx, '_conversation_history', None) or []
        if len(hist) > keep:
            _sys_head = 0
            for _m in hist:
                if _m.get("role") == "system":
                    _sys_head += 1
                else:
                    break
            _sys_head = max(_sys_head, 1)
            _tail = hist[-keep:]
            ctx._conversation_history = hist[:_sys_head] + _tail
            self._invalidate_cache()

        # 重判 85%
        return self._over_compact_trigger(ctx)

    def _over_compact_trigger(self, ctx: RunContext) -> bool:
        """P1: 压缩触发线 — 85% token 窗口 OR 旧 chars 溢出 (双口径取或, 向后兼容)。

        - 主触发: 上下文 token 占窗口 85% (中文 token 密, 比 chars 准)
        - 兼容下限: 旧 max_context_chars 溢出 (test_e2e_truncation 等既有 chars 口径契约)
        平时 (双口径都未达) 0 压缩 0 LLM。
        """
        total_tokens = self._estimate_total_tokens(ctx)
        threshold = self.window_token_budget * self.compact_trigger_ratio
        if total_tokens > threshold:
            return True
        return self._get_overflow_excess(ctx) > 0

    def _estimate_total_tokens(self, ctx: RunContext) -> int:
        """估算整个 ctx 的 token 总量 (tool_results + _conversation_history + knowledge)。"""
        total = 0
        for r in ctx.tool_results:
            total += estimate_tokens(str(r.get("result", "")))
            total += estimate_tokens(str(r.get("tool_call", {}).get("name", "")))
        for msg in getattr(ctx, '_conversation_history', []):
            total += estimate_tokens(str(msg.get("content", "")))
        total += estimate_tokens(ctx.knowledge_context)
        if ctx.plan:
            for step in ctx.plan:
                total += estimate_tokens(str(step.description))
        total += estimate_tokens(ctx.final_answer)
        if ctx.last_error:
            total += estimate_tokens(ctx.last_error)
        return total

    # ────────────────────────────────────────────────
    # 主入口
    # ────────────────────────────────────────────────

    async def async_check_and_compact(self, ctx: RunContext) -> bool:
        """检查并执行压缩（V2 异步主入口）

        压缩分两步：
        1. 先调 V1 ContextCompactor 跑 8-layer pipeline（消息列表级压缩）— use_v1_compaction=True 时
        2. 再做 V2 自己的工具条目级压缩（结构化 LLM 摘要 + 上下文重排）

        P1 (2026-10-05) 触发条件改为「窗口 85% 才动手」(opencode 按需思想):
          - 平时 (<85%): 0 压缩 0 LLM, 直接返回 False
          - 触发 (≥85%): 先滑窗裁剪 (0 LLM, 丢最旧 tool_results 保留最近 16 轮)
          - 裁完仍 ≥85%: 才升级 LLM 摘要 (兜底, 走统一限流器+全局 429 冷却戳)

        关系说明（重要，避免后续维护者困惑）：
        - V1 8-layer 不是独立压缩系统，是 V2 主动调用的子模块
        - 删除 ContextCompactor 会让 V2 失去 L0/L1a/L1b/L1c/L2b 的精细压缩能力
        - V1 管 messages 数组改写，V2 管 tool_results 列表摘要 — **互补不重复**

        对标 Opencode 的 compaction.process()：

        Returns:
            True 表示执行了压缩
        """
        # P1: 85% 窗口触发线 — 平时 0 压缩 0 LLM
        if not self._over_compact_trigger(ctx):
            return False

        _trig_tokens = self._estimate_total_tokens(ctx)
        _trig_threshold = int(self.window_token_budget * self.compact_trigger_ratio)
        _trig_chars_excess = self._get_overflow_excess(ctx)
        logger.info(
            "P1 压缩触发: tokens=%d 窗口=%d 85%%线=%d token口径=%s chars_excess=%d",
            _trig_tokens, self.window_token_budget, _trig_threshold,
            _trig_tokens > _trig_threshold, _trig_chars_excess)

        # 2026-10-10 先摘要再裁剪 (用户拍板, 覆盖 P1 旧顺序):
        #   旧顺序: 先滑窗裁剪(0 LLM 丢最旧16轮) → 裁完还满才升级 LLM 摘要
        #   新顺序: 先摘要旧条目(结构化+翻日志指针) → 摘要完成后才滑窗裁剪收尾
        # 理由: 不摘要就裁剪, 旧条目原文没了, 后面要翻就翻不回。摘要把旧条目
        # 语义接管(带 search_history 翻日志指针), 裁剪裁掉的细节仍在
        # conversation_ledger 全量账本, 可翻回。
        #
        # 顺序: ① 选旧条目 + 摘要(LLM 失败回退模板, 429 中不死锁)
        #        ② _rebuild_after_compaction 把旧条目换成摘要占位
        #        ③ 摘要完成后滑窗裁剪收尾(裁的是"摘要占位之后的剩余"最旧条目)
        total_chars = self.get_total_chars(ctx)
        excess = self._get_overflow_excess(ctx, total_chars=total_chars)
        if excess <= 0:
            # chars 口径没超但 token 85% 超了 (中文 token 密) — 仍走摘要
            excess = 1

        if not ctx.tool_results:
            return False

        compacted_count = self._select_entries_to_compact(ctx, excess=excess)
        if compacted_count <= 0:
            # 无可摘要旧条目 (数据 grounding 证据保护 / 轮数不足) → 降级滑窗裁剪收尾
            _still_over = self._sliding_window_prune(ctx)
            if not _still_over:
                logger.info(
                    "无可摘要旧条目, 滑窗裁剪收尾: 保留最近 %d 轮, 降到 85%% 线以下",
                    self.sliding_window_turns)
                _budget_stats.record(0, 0)
                self._total_compactions += 1
            return True

        # ① 摘要旧条目 (LLM 结构化, 失败回退模板 — 429 退避中也会降级不卡死)
        entries_to_compact = ctx.tool_results[:compacted_count]
        if self.use_llm_compaction:
            summary = await self._llm_summarize(entries_to_compact, ctx.task_description)
        else:
            summary = self.generate_compaction_summary(entries_to_compact, ctx.task_description)

        # ② 重建: 旧条目 → 摘要占位 (摘要接管旧条目语义)
        self._rebuild_after_compaction(ctx, compacted_count, summary)

        # ③ 摘要完成后滑窗裁剪收尾 (裁剩余最旧条目, 保留最近 sliding_window_turns 轮)
        self._sliding_window_prune(ctx)

        # 设置重放指令 + 持久化
        self._set_replay_instructions(ctx, summary)
        self._persist_compaction(ctx, compacted_count, summary)

        self._total_compactions += 1
        _budget_stats.record(compacted_count,
                             sum(len(str(e.get("result", ""))) for e in entries_to_compact))

        # 记录最近一次压缩，供 TUI 底栏等显示层读取（core 不 import cli，由 cli 层拉取）
        _LAST_COMPRESSION["count"] = compacted_count
        _LAST_COMPRESSION["freed"] = sum(len(str(e.get("result", ""))) for e in entries_to_compact)
        _LAST_COMPRESSION["ts"] = time.time()
        _LAST_COMPRESSION["mode"] = "LLM" if self.use_llm_compaction else "模板"

        # 压缩发生时在终端直接显示一句简短提示（不受 console 日志级别影响）
        print(
            f"📦 正在压缩: {compacted_count} 条 → 释放 "
            f"{sum(len(str(e.get('result', ''))) for e in entries_to_compact)} 字符 "
            f"({_LAST_COMPRESSION['mode']})"
        )

        logger.info(
            f"先摘要再裁剪: {compacted_count} 条已摘要, 滑窗裁剪收尾, "
            f"剩余 {len(ctx.tool_results)} 条, "
            f"压缩方式: {'LLM' if self.use_llm_compaction else '模板'}"
        )
        return True

    # ────────────────────────────────────────────────
    # 同步兼容接口（保留原有 check_and_compact）
    # ────────────────────────────────────────────────

    def apply_compaction(self, ctx: RunContext) -> int:
        """同步压缩（保留向后兼容，使用模板）"""
        total = len(ctx.tool_results)
        if total <= self.protected_recent_turns + 1:
            return 0

        protected = self.protected_recent_turns
        compactable = total - protected
        if compactable <= 0:
            return 0

        excess = self._get_overflow_excess(ctx)
        if excess <= 0:
            return 0

        prune_target = max(excess + self.safety_margin, self.min_prune_chars)
        entries_to_compact: List[Dict] = []
        chars_freed = 0
        compact_count = 0

        for i in range(compactable):
            entry = ctx.tool_results[i]
            entry_chars = len(str(entry.get("result", "")))
            entries_to_compact.append(entry)
            chars_freed += entry_chars
            compact_count += 1
            if chars_freed >= prune_target:
                break

        if not entries_to_compact:
            return 0

        summary = self.generate_compaction_summary(entries_to_compact, ctx.task_description)
        self._rebuild_after_compaction(ctx, compact_count, summary)
        self._persist_compaction(ctx, compact_count, summary)

        _budget_stats.record(compact_count, chars_freed)

        # 记录最近一次压缩，供 TUI 底栏等显示层读取（core 不 import cli，由 cli 层拉取）
        _LAST_COMPRESSION["count"] = compact_count
        _LAST_COMPRESSION["freed"] = chars_freed
        _LAST_COMPRESSION["ts"] = time.time()
        _LAST_COMPRESSION["mode"] = "模板"

        # 压缩发生时在终端直接显示一句简短提示（不受 console 日志级别影响）
        print(f"📦 正在压缩: {compact_count} 条 → 释放 {chars_freed} 字符 (模板)")

        logger.info(f"模板压缩: {compact_count} 条被压缩, 释放 {chars_freed} 字符")
        return compact_count

    def check_and_compact(self, ctx: RunContext) -> bool:
        """同步压缩入口（向后兼容）"""
        if not ctx.tool_results:
            return False
        if not self.is_overflow(ctx):
            return False
        return self.apply_compaction(ctx) > 0
