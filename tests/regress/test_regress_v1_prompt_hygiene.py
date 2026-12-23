# tests/regress/test_regress_v1_prompt_hygiene.py
"""V1-F6 回归守卫 — 提示词模板缺口扫描 + goal_anchor 复注生效

两块自动审计 (对齐 AGENTS.md 铁律 9 + P0-2B 补丁锁死):

1. 工具/代理描述模板缺口: 遍历 prompts/tools/*.txt + prompts/agents/*.txt,
   经 builder 完整解析 (@requires 依赖展开) 后, 不允许残留:
     - {{...}} 未解析的依赖标记 (builder 漏替换)
     - "XX" / "{X}" 单字母占位符 (描述写一半)
   喂给 LLM 的工具描述有模板缺口 = 菜谱只有标题没步骤 → 乱用/不用/用错参数
2. goal_anchor 复注链路 (P0-2B 补丁的静态守卫): 子代理上下文压缩后任务
   目标不随摘要丢失, 靠 spawn → run_react(goal_anchor=task_description)
   → 每轮 system 块【当前任务目标】复注。链路断一环目标就丢, 本测试锁死。
"""
import re
from pathlib import Path

import core.multi_agent_v2.agents.react_core as react_mod
import core.multi_agent_v2.agents.subagent.spawn as spawn_mod


def _prompt_root() -> Path:
    return Path(__file__).resolve().parents[2] / "prompts"


class TestPromptTemplateHygiene:
    def test_no_unresolved_markers_or_placeholders(self):
        from core.multi_agent_v2.prompts import get_builder
        builder = get_builder()
        for subdir in ("tools", "agents"):
            files = sorted((_prompt_root() / subdir).glob("*.txt"))
            assert files, f"prompts/{subdir}/ 目录为空? 审计失去意义"
            for f in files:
                name = f"{subdir}/{f.stem}"
                text = builder.load(name)  # @requires 依赖已展开
                m = re.search(r"\{\{[^}]*\}\}", text)
                assert not m, f"{name}: 未解析依赖标记 {m.group(0)!r} (builder 漏替换)"
                m2 = re.search(r"(?<![A-Za-z0-9])XX(?![A-Za-z0-9])", text)
                assert not m2, f"{name}: 'XX' 模板占位符未填实 — 工具描述有缺口"
                m3 = re.search(r"\{[Xx]\}", text)
                assert not m3, f"{name}: '{m3.group(0)}' 单字母占位符 — 工具描述有缺口"


class TestGoalAnchorReinjection:
    """P0-2B 复注链路静态守卫: spawn 传锚 → run_react 存 ctx → 每轮 system 块复注"""

    def test_run_react_signature_has_goal_anchor(self):
        src = Path(react_mod.__file__).read_text(encoding="utf-8")
        assert "goal_anchor: str = \"\"" in src, \
            "run_react 快捷入口必须暴露 goal_anchor 参数 (P0-2B)"
        assert "ctx._goal_anchor = goal_anchor" in src, \
            "goal_anchor 必须落到 ctx._goal_anchor"

    def test_per_round_system_pin_reads_anchor(self):
        """每轮 system 块必须优先复注 _goal_anchor 原文 (非 full_task 拼接体)"""
        src = Path(react_mod.__file__).read_text(encoding="utf-8")
        assert ("getattr(ctx, '_goal_anchor', '')" in src
                and "【当前任务目标】" in src), \
            "system 块复注点丢失 — 压缩后子代理目标会随摘要丢 (2026-09 已踩过)"

    def test_spawn_anchors_task_description_verbatim(self):
        src = Path(spawn_mod.__file__).read_text(encoding="utf-8")
        assert "goal_anchor=task_description" in src, \
            "spawn 必须锚定 task_description 原文 (P0-2B), 不得传压缩拼接体"
