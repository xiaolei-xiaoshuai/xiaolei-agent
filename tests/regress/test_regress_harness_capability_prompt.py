"""回归守卫: Harness 能力清单提示词 (2026-11-16, 对齐 OpenCode "# Harness")。

根因: 项目有一堆自动机制(验证器证据门/完成契约/数据grounding/覆盖门/子代理核实/
后台收口/dead_tool降级/上下文压缩/决策弹窗), 但 <model_capabilities> 只注入底层
模型参数(vision/reasoning/max_tokens), 完全不告诉模型这些 harness 能力 → 模型
"不知道自己的能力在哪", 遇到拦截只会盲目重试或假完成。

守卫:
  1. system/harness.txt 存在、含能力清单与"问题→机制→配合"映射;
  2. react_core 常驻接线 modules.append("harness") 在任务分支之后;
  3. 关键机制都点名(验证门/压缩/dead_tool/后台/弹窗/续接);
  4. 不含误导性指令(不教绕过验收器、不教假装通过)。
"""
import re
from pathlib import Path

import core.multi_agent_v2.agents.react_core as rc

_ROOT = Path(__file__).resolve().parents[2]


def _harness() -> str:
    return (_ROOT / "prompts" / "system" / "harness.txt").read_text(encoding="utf-8")


class TestHarnessModule:
    def test_module_exists_nonempty(self):
        txt = _harness()
        assert len(txt.strip()) > 200, "harness 提示词不能是空壳"

    def test_lists_key_mechanisms(self):
        txt = _harness()
        for kw in ("验证器证据门", "上下文压缩", "完成契约",
                   "数据 grounding", "覆盖门", "子代理结论核实", "后台子代理",
                   "编号方案", "任务续接"):
            assert kw in txt, f"能力清单缺机制 {kw!r}"
        # OpenCode 风格 (2026-12-10): 工具失败不再"从工具表摘掉"物理夺走,
        # 改为"失败结果喂回 LLM 自纠 + stall guard 兜底"。新表述: 换参数/工具/路径重试。
        assert "喂回" in txt and ("换参数" in txt or "换工具" in txt)

    def test_no_physical_tool_removal_wording(self):
        """OpenCode 死工具清理 (2026-12-10): harness 不能再教"工具被摘掉就别再调"
        的旧 dead_tool 语义 — 那是"物理夺走工具", 已删。"""
        txt = _harness()
        assert "从工具表摘掉" not in txt, "旧 dead_tool 摘除表述应已删 (改为喂回 LLM 自纠)"
        assert "dead_tool" not in txt, "旧 dead_tool 机制名应已从能力清单移除"

    def test_has_problem_to_mechanism_mapping(self):
        txt = _harness()
        # 问题→机制→配合三段式映射表（表头为精简措辞）
        assert "情况" in txt and "系统在做" in txt and "你配合" in txt
        assert "被拦" in txt and "验证" in txt

    def test_teaches_cooperation_not_bypass(self):
        txt = _harness()
        assert "别改验收器" in txt or "不改验收器" in txt
        assert "假装通过" in txt or "假装已完成" in txt
        assert "当线索" in txt or "它指哪" in txt


class TestHarnessWiring:
    def test_appended_to_system_modules(self):
        src = Path(rc.__file__).read_text(encoding="utf-8")
        assert re.search(r'modules\.append\(\s*"harness"\s*\)', src), \
            "harness 未接进 react_core 模块表"
        # 常驻: 在 mcp_config 之后(同在任务分支之后的共享区)
        assert src.index('"harness"') > src.index('"mcp_config"')
