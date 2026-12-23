"""W2 (2026-10-11, 用户纠偏) skill 触发强制 + 项目级长任务委派纪律 回归守卫。

根因 (10-08 工单 W2):
  skill 只渐进披露 (system prompt 只给一行 description), LLM 不主动调 skill 工具
  就永远看不到 analyze 方法论 → 主代理下发 "单个子代理串行 read_file 全部文件"
  这种反模式死任务 → 首调 LLM 卡死 300s 白烧 (93067efc 实锤)。

纠偏 (用户 2026-10-11):
  不做 "命中关键词自动注入 skill 全文"。改为:
  1. system prompt (base.txt Working style) 强制 agent "动手前先查 skill" —
     接到大项目/分析/多目录任务先扫 <available_skills> 清单, 自己用 skill 工具
     查方法论再动手。skill 是方法论, 工具是手。
  2. 教会 agent 项目级长任务的正确模式: 并发探查 + 委派, 禁止串行廉价执行。

守卫点:
  - base.txt 含 "动手前先查 skill" 强制纪律
  - base.txt 含 "项目级长任务的正确姿势" / "并发探查 + 委派" / "禁止串行" 模式
  - base.txt 含 "task/orchestrate 派 3-8 个并行子代理" 委派触发条件
  - base.txt 含 "原地打转" 警示 (同文件反复读 → 停下换方向)
  - skill 元数据仍注入 (get_skill_metadata / <available_skills> 清单在 system_content)
"""
import os
import inspect

import core.multi_agent_v2.agents.react_core as react_core_mod


def _base_txt() -> str:
    _p = (
        os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(react_core_mod.__file__))))
    )
    # react_core.py 在 core/multi_agent_v2/agents/ → 上 3 级到仓库根
    _repo = os.path.abspath(os.path.join(os.path.dirname(react_core_mod.__file__), "..", "..", ".."))
    return open(os.path.join(_repo, "prompts", "system", "base.txt"), encoding="utf-8").read()


class TestSkillMandatoryBeforeAction:
    def test_base_txt_forces_skill_check_first(self):
        """base.txt 强制 '动手前先查 skill'。"""
        txt = _base_txt()
        assert "动手前先查 skill" in txt, "缺少 '动手前先查 skill' 强制纪律"

    def test_base_txt_forces_skill_tool_usage(self):
        """强制 agent 用 skill 工具自己查方法论, 而非凭直觉直接串行 read_file。"""
        txt = _base_txt()
        assert "skill" in txt.lower()
        assert "skill 工具" in txt or "`skill`" in txt


class TestProjectLevelTaskPattern:
    def test_base_txt_teaches_parallel_delegation(self):
        """教会项目级长任务 = 并发探查 + 委派, 禁止串行廉价执行。"""
        txt = _base_txt()
        assert "并发探查" in txt
        assert "委派" in txt
        assert "禁止串行" in txt

    def test_base_txt_delegate_trigger_conditions(self):
        """大项目触发 task/orchestrate 派 3-8 并行子代理的条件。"""
        txt = _base_txt()
        assert "task/orchestrate" in txt
        assert "3-8 个并行子代理" in txt

    def test_base_txt_stall_warning(self):
        """原地打转警示: 同文件反复读 ≥2 次没写入 → 停下换方向。"""
        txt = _base_txt()
        assert "原地打转" in txt


class TestSkillMetadataStillInjected:
    def test_react_core_injects_skill_metadata(self):
        """system prompt 仍注入 <available_skills> 清单 (渐进披露, 不自动注入全文)。"""
        src = inspect.getsource(react_core_mod)
        assert "get_skill_metadata" in src
        # 不自动注入全文 — 旧 match_autotrigger_skills 已删
        assert "match_autotrigger_skills" not in src
