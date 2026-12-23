"""回归守卫: Layer 2 write_file 纯次数阈值必须保持在 Layer 5 无进展阈值之上 (2026-10-19)。

## 为什么要有这条守卫

Layer 2 (单工具累计调用频率) 是"纯次数"守卫, 不看进展。2026-10-19 百度热搜事故里,
LLM 合法地反复 write_file 重写报告 (每次内容都在变 = 有进展), 被 Layer 2 的
`write_file: warn=5 / hard=10` 在**第 10 次写**硬杀 — 报告已填完, 用户却拿到"备用画"。

事实锚定重构后, write_file 的真实循环判定交给 Layer 5 ("连续写同内容" warn@5/hard@10);
Layer 2 只保留为"防彻底失控"的兜底硬线。**兜底硬线必须高于 Layer 5 的 hard 阈值**,
否则 Layer 2 会抢在 Layer 5 之前按纯次数误杀合法进展写 — 等于把刚修好的 bug 装回去。

## 用户拍板 (2026-10-19)

问: Layer 2 write_file 阈值 5/10 → 12/30 是否保留?
答: **保留**。理由: 真死循环由 Layer 5 (连续 10 次同内容) 负责; 回退到 5/10 等于
把误杀装回去。若将来有人想调低, 必须同时保证 `hard > Layer 5 hard (10)`, 否则
`test_layer2_hard_must_exceed_layer5_hard` 会转红。

守卫: 读类属性 (纯静态契约), 不驱动中间件 — 成本极低, 防的是"顺手改回去"。
"""
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.multi_agent_v2.agents.middlewares import LoopDetectionMiddleware  # noqa: E402


# Layer 5 的"连续无进展写"阈值 (源码中写死在 Layer 5 分支: warn@5 / hard@10)
LAYER5_NO_PROGRESS_WARN = 5
LAYER5_NO_PROGRESS_HARD = 10


def test_layer2_write_file_threshold_is_raised():
    """Layer 2 write_file 阈值必须是 12/30 (不是旧值 5/10)。"""
    limits = LoopDetectionMiddleware.TOOL_FREQ_LIMITS["write_file"]
    assert limits["warn"] == 12, (
        f"Layer 2 write_file warn 应保持 12 (用户 2026-10-19 拍板保留), "
        f"实际 {limits['warn']} — 改回 5 会让百度热搜误杀复活")
    assert limits["hard"] == 30, (
        f"Layer 2 write_file hard 应保持 30, 实际 {limits['hard']}")


def test_layer2_hard_must_exceed_layer5_hard():
    """Layer 2 纯次数硬线必须严格高于 Layer 5 无进展硬线, 否则抢跑误杀。

    这是本次重构的**核心不变式**:
      · Layer 5 在"连续 10 次写同内容"时硬杀 (真死循环);
      · Layer 2 在"同工具累计 30 次"时硬杀 (防失控兜底);
      · 若 Layer 2 hard ≤ 10, 那么"10 次内容都在变的合法重写"会先撞 Layer 2 被
        纯次数杀掉, Layer 5 的事实锚定就白做了。
    """
    limits = LoopDetectionMiddleware.TOOL_FREQ_LIMITS["write_file"]
    assert limits["hard"] > LAYER5_NO_PROGRESS_HARD, (
        f"Layer 2 hard ({limits['hard']}) 必须 > Layer 5 hard "
        f"({LAYER5_NO_PROGRESS_HARD}), 否则合法进展写会被纯次数抢跑硬杀")


def test_layer2_warn_must_not_be_below_layer5_warn():
    """Layer 2 警告线也不应低于 Layer 5 警告线, 避免同一现象重复告警误导。

    (仅要求 >=; 12 > 5 已满足。)
    """
    limits = LoopDetectionMiddleware.TOOL_FREQ_LIMITS["write_file"]
    assert limits["warn"] >= LAYER5_NO_PROGRESS_WARN, (
        f"Layer 2 warn ({limits['warn']}) 不应低于 Layer 5 warn "
        f"({LAYER5_NO_PROGRESS_WARN})")


@pytest.mark.parametrize("tool,expected", [
    ("read_file", (30, 999)),   # read 的循环判定交给 Layer 6a, Layer 2 不设硬上限
    ("edit_file", (5, 10)),     # edit 不参与 Layer 5 写桶, 保留原阈值
])
def test_other_tool_thresholds_unchanged(tool, expected):
    """其余工具阈值未被本次改动波及 (防顺手误改)。"""
    limits = LoopDetectionMiddleware.TOOL_FREQ_LIMITS[tool]
    assert (limits["warn"], limits["hard"]) == expected, (
        f"{tool} 阈值应保持 {expected}, 实际 {(limits['warn'], limits['hard'])}")
