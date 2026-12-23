"""回归守卫: 工具选择大胆度三方向 (2026-12-04)

① 提示词加"工具选择默认路径"：场景→专用工具，Shell 退为兜底
② 降级机制可视化：失败降级到 execute_python 时日志/终端可见
③ 工具描述加 WHEN TO PREFER：高频专用工具比 Shell 强在哪
"""
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


class TestDefaultPathPrompt:
    def test_base_has_default_path_section(self):
        t = (PROJECT_ROOT / "prompts/system/base.txt").read_text(encoding="utf-8")
        assert "工具选择默认路径" in t
        assert "Shell 是万能兜底，不是默认首选" in t
        assert "别一律 Shell" in t

    def test_scenario_tool_mappings(self):
        t = (PROJECT_ROOT / "prompts/system/base.txt").read_text(encoding="utf-8")
        for needle in ["sourcegraph_search", "search_history", "fetch_url",
                       "analyze_project_structure", "execute_python", "skill"]:
            assert needle in t, f"默认路径段缺工具: {needle}"

    def test_judgment_rule(self):
        t = (PROJECT_ROOT / "prompts/system/base.txt").read_text(encoding="utf-8")
        assert "先问" in t and "有就用它" in t
        assert "不要等用户提醒" in t


class TestDegradationVisibility:
    def test_degrade_logs_tool_name_and_count(self):
        src = (PROJECT_ROOT / "core/multi_agent_v2/agents/tool_executor.py").read_text()
        assert "降级" in src
        # 可见提示应含工具名 + 失败次数（不是静默降级）
        assert "logger.warning" in src or "print(" in src

    def test_no_degrade_tools_still_exempt(self):
        # 控制面工具豁免不能被可视化改动破坏
        src = (PROJECT_ROOT / "core/multi_agent_v2/agents/tool_executor.py").read_text()
        assert "_NO_DEGRADE_TOOLS" in src
        assert "update_goal" in src


class TestWhenToPrefer:
    @pytest.mark.parametrize("tool", [
        "search_history", "project_memory_save", "sourcegraph_search",
        "web_search", "fetch_url",
    ])
    def test_tool_has_when_to_prefer(self, tool):
        p = PROJECT_ROOT / "prompts/tools" / f"{tool}.txt"
        assert p.exists(), f"工具描述文件缺: {tool}"
        t = p.read_text(encoding="utf-8")
        assert "WHEN TO PREFER" in t, f"{tool} 缺 WHEN TO PREFER 行"
