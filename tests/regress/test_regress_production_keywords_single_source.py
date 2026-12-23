"""回归: 产出型词表单源收敛 (决策点 A2)。

根因: react_core.py 四处内联产出型词表 (plan 步骤检查 / 续接 resume /
goal-round / deliverable observe) 与 _PRODUCTION_KEYWORDS 是多份手抄副本 —
副本缺 html 产物组, "加链接" 等词在副本间漂移, 检测口径不一致。
修复位置: core/multi_agent_v2/agents/react_core.py —
  1) _PRODUCTION_KEYWORDS 并入六词 (总结/整理/梳理/evaluate/summarize/organize)
  2) 四处内联表改引 _PRODUCTION_KEYWORDS (单源)

守卫目标:
  1) 六个并集词全部在 _PRODUCTION_KEYWORDS 中 (修复前 整理/evaluate 等缺失 → 红)
  2) "加链接" 在 react_core.py 源码中只出现 1 次 (常量单源; 修复前 3 处 → 红)
"""
from pathlib import Path

from core.multi_agent_v2.agents import react_core as rc

_SRC_PATH = Path("core/multi_agent_v2/agents/react_core.py")

_UNION_WORDS = ["总结", "整理", "梳理", "evaluate", "summarize", "organize"]


def test_union_words_present_in_constant():
    """六词并集必须进常量 — 内联副本里才有的词 (总结/整理/梳理/evaluate...) 不再漂移。"""
    for word in _UNION_WORDS:
        assert word in rc._PRODUCTION_KEYWORDS, (
            f"并集词缺失于 _PRODUCTION_KEYWORDS: {word!r} "
            "(原仅存在于内联副本, 未收敛进单源)"
        )


def test_jialianjie_single_source_count():
    """'加链接' 应只在常量出现 — 内联副本保留即检测口径漂移源。"""
    count = _SRC_PATH.read_text(encoding="utf-8").count("加链接")
    assert count == 1, (
        f"'加链接' 应仅 1 处 (常量单源), 实际 {count} 处 — 内联词表未收敛"
    )
