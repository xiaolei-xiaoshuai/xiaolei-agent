"""模型真实上下文窗口知识库 — "按模型算窗口", 不靠人肉填数字。

## 为什么有这个模块

`context_budget.resolve_window_token_budget()` 原本只认 `config.llm.model_context_windows[model]`,
配置里没写就静默掉到 **12000** 兜底。2026-10-21 实测代价：

- Agnes 3.0 Flash 官方窗口 **512K**，我们按 12000 在跑 → 相当于 1/40；
- 每 ~10200 token 触发一次压缩（`xl_e2e4` 30 分钟 **23 次**），每次压缩烧一次 LLM 摘要调用；
- 摘要把刚读到的结论抹掉 → 子代理重读同一批文件 → 再压缩 → 600s 内永远收敛不到"写报告"。

根因不是"某个数字填错了"，而是**窗口来自配置而不是模型**：换一个模型 / 模型加个版本号，
窗口就又掉回 12000，而且没有任何告警。

## 设计

1. `KNOWN_MODEL_WINDOWS`：按**模型家族**（正则）登记厂商公布的上下文窗口。
   新模型只要家族命中就不必再改配置；模型名带版本尾巴（`-2026-01`、`:free`、
   `provider/model` 前缀）也能归一化命中。
2. `USABLE_RATIO`：常驻正文预算占真实窗口的比例（默认 0.8）。压缩触发线是
   `budget × 0.85`，所以实际占用 ≈ 真实窗口的 68%，余下 32% 留给输出（含 65K 输出的模型）。
3. `MAX_USABLE_TOKENS`：成本/延迟上限。窗口再大也不把常驻预算堆到天文数字。
4. 查不到家族 → 返回 None，由调用方走"全局配置 → 兜底 + **告警**"路径
   （绝不再静默）。

数据来源（2026-10 核对）：各厂商公开模型卡 / 文档。改这张表要写清出处，别凭感觉。
"""

from __future__ import annotations

import re
from typing import List, Optional, Pattern, Tuple

# 常驻上下文预算 = 真实窗口 × 该比例（其余留给输出 + 估算误差）
USABLE_RATIO = 0.8

# 成本/延迟上限：即使模型宣称 1M/2M 窗口，也不让常驻预算无限膨胀
MAX_USABLE_TOKENS = 400_000

# (正则, 厂商公布的上下文窗口 token, 家族标签)
# 顺序有意义：先匹配更具体的家族，再落到通用家族。
KNOWN_MODEL_WINDOWS: List[Tuple[Pattern[str], int, str]] = [
    # ── Agnes AI (官方: 512K context / 65K output) ──
    (re.compile(r"agnes[-_.]?3(\.\d+)?[-_.]?(flash|pro)"), 512_000, "agnes-3.x"),
    (re.compile(r"agnes[-_.]?2(\.\d+)?[-_.]?(flash|pro)"), 512_000, "agnes-2.x"),
    (re.compile(r"^agnes[-_.]"), 512_000, "agnes-generic"),
    # ── DeepSeek (V3.x/V4 为 128K) ──
    (re.compile(r"deepseek[-_.]?(chat|reasoner|coder|v3|v4|r1)"), 128_000, "deepseek"),
    # ── OpenAI ──
    (re.compile(r"gpt[-_.]?4\.1"), 1_000_000, "gpt-4.1"),
    (re.compile(r"gpt[-_.]?5"), 400_000, "gpt-5"),
    (re.compile(r"gpt[-_.]?4o"), 128_000, "gpt-4o"),
    (re.compile(r"^o[134](-|$)"), 200_000, "openai-o-series"),
    # ── Anthropic ──
    (re.compile(r"claude.*(opus|sonnet|haiku)"), 200_000, "claude-3/4"),
    # ── Google ──
    (re.compile(r"gemini[-_.]?(1\.5|2\.0|2\.5|3)"), 1_000_000, "gemini-1.5+"),
    # ── 国内 ──
    (re.compile(r"glm[-_.]?4"), 128_000, "glm-4"),
    (re.compile(r"qwen|qwq"), 128_000, "qwen"),
    (re.compile(r"kimi|moonshot"), 256_000, "kimi"),
    (re.compile(r"minimax"), 204_800, "minimax"),
    (re.compile(r"doubao|skylark"), 128_000, "doubao"),
    (re.compile(r"ernie"), 128_000, "ernie"),
    (re.compile(r"hunyuan"), 128_000, "hunyuan"),
    (re.compile(r"spark|iflytek"), 128_000, "spark"),
    (re.compile(r"^yi[-_.]"), 200_000, "yi"),
    (re.compile(r"step[-_.]?\d"), 128_000, "step"),
    # ── 其它 ──
    (re.compile(r"grok"), 256_000, "grok"),
    (re.compile(r"mistral|mixtral|codestral"), 128_000, "mistral"),
    (re.compile(r"llama[-_.]?3"), 128_000, "llama-3"),
    (re.compile(r"command[-_.]?[ra]"), 128_000, "cohere-command"),
]

# 模型名里常见的"非身份"尾巴：provider 前缀 / 路由后缀 / 日期版本
_PROVIDER_PREFIX_RE = re.compile(r"^[a-z0-9_.\-]+/")
_ROUTING_SUFFIX_RE = re.compile(r"(:free|:beta|:online|:nitro|:extended|@\d+)$")
_DATE_SUFFIX_RE = re.compile(r"[-_.]20\d{2}[-_.]?\d{0,2}[-_.]?\d{0,2}$")


def normalize_model_name(model: str) -> str:
    """把 `provider/xxx:free@3`、`xxx-2026-01` 这类写法归一成家族可匹配的名字。"""
    name = (model or "").strip().lower()
    if not name:
        return ""
    # 去掉多段 provider 前缀（openrouter/anthropic/claude-...）
    while True:
        stripped = _PROVIDER_PREFIX_RE.sub("", name, count=1)
        if stripped == name:
            break
        name = stripped
    name = _ROUTING_SUFFIX_RE.sub("", name)
    name = _DATE_SUFFIX_RE.sub("", name)
    return name.strip()


def lookup_model_window(model: Optional[str]) -> Optional[Tuple[int, str]]:
    """按模型家族查真实窗口。

    Returns:
        (可用预算 token, 家族标签) 或 None（家族未知）。
    """
    if not model:
        return None
    name = normalize_model_name(model)
    if not name:
        return None
    # 原名也试一次（部分模型名带点/斜杠归一后反而对不上）
    for candidate in (name, (model or "").strip().lower()):
        for pattern, window, family in KNOWN_MODEL_WINDOWS:
            if pattern.search(candidate):
                usable = min(int(window * USABLE_RATIO), MAX_USABLE_TOKENS)
                return usable, family
    # 家族 KB 未命中 → 查数据通道档案自带的 context_windows (freellmapi/auto 这类)。
    # 动态查 provider_registry 已桥接档案 (避免 import 期固化; 测试 hermetic 里
    # 注册表可能为空 → 返回 None 照旧掉兜底)。
    try:
        from core.engine import provider_registry as _pp
        for cand in (name, (model or "").strip().lower()):
            for p in _pp.list_profiles():
                cw = getattr(p, "context_windows", None)
                if not cw:
                    continue
                hit = cw.get(cand)
                if hit and int(hit) > 0:
                    usable = min(int(hit) * USABLE_RATIO, MAX_USABLE_TOKENS)
                    return usable, f"profile_window[{p.name}]"
    except Exception:
        pass
    return None


def describe_family(model: Optional[str]) -> str:
    """给日志/报错用：命中家族及其真实窗口，未命中返回 '未登记'。"""
    hit = lookup_model_window(model)
    if not hit:
        return "未登记"
    usable, family = hit
    raw = -(-usable * 100 // int(USABLE_RATIO * 100))  # 反推真实窗口，仅用于文案
    return f"{family}（真实窗口≈{raw} token，可用预算={usable}）"
