"""回归守卫：task/orchestrate 工具描述含委托纪律（方案⑤，2026-10-01 优化方案）。

背景：
- `prompts/tools/task.txt` 原只写 "WHEN TO USE（强烈推荐）"，缺"何时不该派"约束，
  LLM 容易过度派子代理（codex multi_agents_spec.rs:706-714 的委托纪律对齐）。
- 本守卫断言工具描述（经 PromptBuilder 模板渲染后的最终 LLM 可见文本）同时含
  "WHEN TO USE" 与 "WHEN NOT TO USE" 两节，且纪律节含 4 条要点关键词（防将来被删）。
- orchestrate.txt 含"单任务用 task，多任务有依赖/并行才用 orchestrate"区分句。

为何断言渲染后结果而非原始文件：
  工具描述经 `PromptBuilder.load()` 解析 `@requires` 依赖 + `{{}}` 模板替换后，
  才进入 LLM system prompt（`tool_handler.py:164/219` 经
  `(_get_builder() or _NullBuilder()).get_tool_desc(...)`）。渲染后文本是 LLM
  真正看到的内容——若将来有人改动模板机制使纪律节被吞掉，直接读原始文件
  的守卫会漏报。`get_builder()` 本身是纯文件读取 + 字符串替换，无 LLM 调用，
  测试宇宙（conftest 封闭环境）下安全。
"""
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.multi_agent_v2.prompts import get_builder


def _rendered_tool_desc(name: str) -> str:
    """经 PromptBuilder 渲染后的工具描述（LLM 可见最终文本）。"""
    return get_builder().get_tool_desc(name)


class TestTaskPromptDelegationDiscipline:
    def test_task_desc_has_when_to_use_and_when_not_to_use_sections(self):
        desc = _rendered_tool_desc("task")
        assert "WHEN TO USE" in desc, "task 工具描述缺失 WHEN TO USE 节"
        assert "WHEN NOT TO USE" in desc, "task 工具描述缺失 WHEN NOT TO USE 委托纪律节"

    def test_task_discipline_section_has_four_keywords(self):
        """委托纪律 4 要点关键词（防将来被删/改写漂移）。"""
        desc = _rendered_tool_desc("task")
        # 取 WHEN NOT TO USE 之后的段落（到下一个大标题/Profile 选择指南前）
        start = desc.index("WHEN NOT TO USE")
        section = desc[start:]
        # 1) 形容词本身不构成授权
        assert "不构成" in section or "不构成派子代理的授权" in section, \
            "缺少『形容词不构成授权』纪律"
        # 2) 关键路径不上移
        assert "关键路径不上移" in section, "缺少『关键路径不上移』纪律"
        # 3) 太难 → 拆成多个独立子任务，并发派 task / orchestrate
        assert "拆成多个独立子任务" in section, "缺少『子任务太难 → 拆成多个独立子任务』纪律"
        # 4) 一次性小改动别派，直接做
        assert "直接做" in section or "一次性小改动" in section, \
            "缺少『一次性小改动别派』纪律"

    def test_task_desc_renders_via_builder(self):
        """渲染路径确认：get_tool_desc 返回非空且含 @requires 依赖注入的 agent 类型文本。"""
        desc = _rendered_tool_desc("task")
        assert desc.strip(), "task 工具描述渲染为空"
        # agent 类型经 {{agents/explore}} 等模板注入，渲染后应含 agent 说明而非裸 {{}}
        assert "{{agents/" not in desc, "task 工具描述存在未渲染的 {{}} 模板占位"


class TestOrchestratePromptSingleVsMulti:
    def test_orchestrate_desc_has_single_vs_multi_distinction(self):
        desc = _rendered_tool_desc("orchestrate")
        assert "单任务用 task，多任务有依赖/并行才用 orchestrate" in desc, \
            "orchestrate 工具描述缺失单/多任务区分句"

    def test_orchestrate_desc_renders_via_builder(self):
        desc = _rendered_tool_desc("orchestrate")
        assert desc.strip(), "orchestrate 工具描述渲染为空"
        assert "{{agents/" not in desc, "orchestrate 工具描述存在未渲染的 {{}} 模板占位"
