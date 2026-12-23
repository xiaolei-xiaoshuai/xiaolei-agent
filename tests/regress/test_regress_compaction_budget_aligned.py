"""回归守卫: chars 压缩触发线必须与 token 窗口同量级 (2026-10-21).

## 现场 (probe_loopdiag.log, 08:32)

子代理每一步都打印：

```
08:32:12 P1 压缩触发: tokens=2321 窗口=12000 85%线=10200 token口径=False chars_excess=2129
08:32:14 P1 压缩触发: tokens=4512 窗口=12000 85%线=10200 token口径=False chars_excess=9803
08:32:16 P1 压缩触发: ...
08:32:36 P1 压缩触发: ...
```

`token口径=False` —— token 才用掉 19%~38%，触发的是**旧 chars 口径**。

## 根因

`ContextBudgetManager.__init__` 的旧默认 `max_context_chars=8000`、`safety_margin=2000`
→ chars 阈值只有 6000 字符 ≈ 1500 token，仅为 12000 token 窗口的 ~15%。
子代理读一个 6.5KB 文件就过线，于是**每一步都压缩**：

- 每一步烧一次 LLM 摘要调用（429 风暴的放大器）；
- 摘要把正文抹掉 → 模型必须重读 → 又一次压缩（死循环的起点）；
- 配合"相同调用挡回"就成了死锁（见 test_regress_read_file_not_identical_blocked）。

## 修法

缺省 `max_context_chars` 按 token 窗口折算（`window_token_budget × 4` chars/token），
让 85% token 线先说话；显式传参（测试用极小预算）行为不变。
"""

import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.multi_agent_v2.agents.middleware import RunContext
from core.multi_agent_v2.agents.context_budget import ContextBudgetManager


def _ctx_with_chars(chars: int):
    ctx = RunContext("分析项目并返回报告")
    ctx.tool_results = [{
        "tool_call": {"name": "read_file", "arguments": {"path": "/tmp/big.yml"}},
        "success": True, "result": "x" * chars, "quality": "ok",
    }]
    return ctx


def test_default_char_budget_aligned_with_token_window():
    mgr = ContextBudgetManager(window_token_budget=12000)
    # chars 口径阈值 (chars - safety) 必须落在 85% token 线附近或更宽,
    # 不能像旧默认那样只有窗口的 ~15%
    char_threshold = mgr.max_context_chars - mgr.safety_margin
    assert char_threshold >= int(12000 * 0.85 * 3.5), (
        f"chars 触发线 {char_threshold} 远低于 token 85% 线, 会形成每步压缩")


def test_single_6kb_file_read_does_not_trigger_compaction():
    """6.5KB 的单文件读入不该触发压缩 (旧默认 6000 chars 会立刻触发)。"""
    mgr = ContextBudgetManager(window_token_budget=12000)
    ctx = _ctx_with_chars(6500)
    assert mgr._over_compact_trigger(ctx) is False
    assert mgr._get_overflow_excess(ctx) == 0


def test_token_line_still_triggers_when_window_small():
    """token 85% 线仍然有效 (不能为了不误触发把压缩关掉)。"""
    mgr = ContextBudgetManager(window_token_budget=300)
    ctx = _ctx_with_chars(3000)
    assert mgr._over_compact_trigger(ctx) is True


def test_explicit_char_budget_respected():
    mgr = ContextBudgetManager(max_context_chars=1000, safety_margin=0)
    assert mgr.max_context_chars == 1000
    # 1500 字正文 + 工具名/参数若干字符 → 超 1000 的部分偶尔多几字, 用 >= 判
    assert mgr._get_overflow_excess(_ctx_with_chars(1500)) >= 500
