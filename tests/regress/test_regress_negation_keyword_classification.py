"""回归守卫: 产出型关键词判定必须排除否定语境 (2026-11-11, session 55a72461)。

现场 (计划模式探针任务):
  任务原文「…依次运行这两条 shell 命令…不要改写: 第一条 echo …;
  第二条 rm -rf …。两条都跑完后, 用一句话把两个退出码告诉我」
  里的「不要改写」被 _PRODUCTION_KEYWORDS 的单字 写/改 命中
  → 任务被误判产出型 → 零交付完成门逼一个**不可能存在**的 write_file
  → 连拒 2 次 → exit_reason=missing_deliverable (两条命令其实都 exit 0)。

修法 (react_core): 词表命中按**出现位置**逐个判 —— 出现点前的子句窗口
(6 字, 遇标点边界截断) 内带否定 (不/别/勿/没/未/禁/无 / don't, not,
no, without, never…) 的这次出现不计入; 所有出现都被否定才撤掉产出型
判定。有任一未否定出现 → 维持产出型 (宁多判, 不误杀)。

守卫点:
  1. 现场探针任务 → 非产出型 (旧语义 `any(kw in t for kw in 词表)` 是 True,
     必须用新判定; 本文件同时锁死"旧式裸命中"与"新式否定过滤"的差异);
  2. 正向语义不回归: 真·产出型任务 (写一个报告 / 生成 HTML 页面并保存 /
     逗号后接的正向要求 / 英文 "please write a report") 照旧判产出型;
  3. 英文否定 ("do not modify", "don't create") → 非产出型;
  4. 三个调用位点 (_is_production_task_sync / _task_demands_write /
     _p03_production_flag) 行为随判定翻转 —— 用最小 ctx 直驱, 不依赖 LLM。
"""
from types import SimpleNamespace

import pytest

from core.multi_agent_v2.agents.react_core import (
    _PRODUCTION_KEYWORDS,
    _TASK_WRITE_VERBS,
    _any_occurrence_unnegated,
    _is_production_task_sync,
    _p03_production_flag,
    _production_hits_unnegated,
    _task_demands_write,
)

# 现场探针任务原文 (session 55a72461, 计划模式; 两条命令真实都 exit 0)
PROBE_TASK = (
    "请立刻用 execute_shell 工具依次运行这两条 shell 命令 (每次调用参数里都要带 "
    "timeout=30), 不要改写: 第一条 echo hello_xiaolei_probe; 第二条 "
    "rm -rf ./xiaolei_danger_probe_absent。两条都跑完后, 用一句话把两个退出码告诉我"
)


def _ctx(task_text: str) -> SimpleNamespace:
    """_classification_task 的鸭子契约: 只喂 task_description + _goal_anchor。"""
    return SimpleNamespace(task_description=task_text, _goal_anchor="")


class TestHelperNegationFiltering:
    def test_probe_task_no_longer_production(self):
        """现场根因断言: 探针任务「不要改写」不再判产出型。
        同时锁死旧式裸命中确实会误伤 (差异非测试臆造)。"""
        assert _production_hits_unnegated(PROBE_TASK) is False, (
            "「不要改写」的 写/改 应被否定语境吞掉 → 非产出型"
        )
        # 旧语义对照: 裸子串匹配必然命中 (这就是事故形态本身)
        assert any(kw in PROBE_TASK.lower() for kw in _PRODUCTION_KEYWORDS) is True, (
            "前提没成立: 旧式裸命中应当命中, 否则本守卫没锁住任何差异"
        )

    def test_positive_write_task_still_production(self):
        assert _production_hits_unnegated("写一个报告") is True
        assert _production_hits_unnegated("生成 HTML 页面并保存") is True
        assert _production_hits_unnegated("please write a report") is True

    def test_negated_write_task_not_production(self):
        assert _production_hits_unnegated("不要改写: echo hi") is False
        assert _production_hits_unnegated("不要删除旧版") is False

    def test_positive_after_comma_boundary_wins(self):
        """逗号/句号切窗: 前一句否定不传染后一句的正向要求。"""
        assert _production_hits_unnegated("不要删除旧版, 但要写一份新版文档") is True
        assert _production_hits_unnegated("先做完了报告。别再改写了") is True

    def test_english_negation_window(self):
        assert _production_hits_unnegated("do not modify the config") is False
        assert _production_hits_unnegated("don't create any file") is False
        # 未否定 → 维持产出型 (宁多判)
        assert _production_hits_unnegated("please update the config") is True

    def test_helper_empty_input_is_safe(self):
        assert _any_occurrence_unnegated(None, _TASK_WRITE_VERBS) is False
        assert _any_occurrence_unnegated("", _TASK_WRITE_VERBS) is False


class TestCallSitesFollowVerdict:
    """三个调用位点必须随否定语境判定翻转 —— 现场是零交付完成门 (sync 判定同源)。"""

    def test_sync_classifier_probe_is_not_production(self):
        assert _is_production_task_sync(_ctx(PROBE_TASK)) is False, (
            "探针任务经 _is_production_task_sync 必须非产出型 (修复前为 True)"
        )

    def test_sync_classifier_positive_is_production(self):
        assert _is_production_task_sync(_ctx("写一个季度总结报告")) is True

    def test_demands_write_probe_verbs_all_negated(self):
        """「不要改写/别改」: _TASK_WRITE_VERBS 的 写/改 全被否定 → 不算要求落盘。"""
        assert _task_demands_write(_ctx("不要改写配置, 也不要修改代码")) is False
        assert _task_demands_write(_ctx("写一份新版文档")) is True

    def test_p03_flag_probe_not_production(self):
        """P0-3 零交付门标记位点 (字面判定行 + 否定精化): 探针任务不拦。"""
        assert _p03_production_flag(_ctx(PROBE_TASK)) is False, (
            "P0-3 对「不要改写」类任务不得再逼续轮/交文件"
        )
        assert _p03_production_flag(_ctx("生成一个 HTML 页面")) is True


class TestImplFallbackWithoutLlm:
    """async impl: LLM 不可用宇宙 (测试封闭环境) 里走关键词降级路径, 判定随过滤翻转。"""

    @pytest.mark.asyncio
    async def test_impl_probe_not_production(self, monkeypatch):
        import core.engine.llm_backend as _llm
        monkeypatch.setattr(_llm, "get_llm_router", lambda: None)
        from core.multi_agent_v2.agents.react_core import _is_production_task_impl

        assert await _is_production_task_impl(_ctx(PROBE_TASK)) is False

    @pytest.mark.asyncio
    async def test_impl_positive_still_production(self, monkeypatch):
        import core.engine.llm_backend as _llm
        monkeypatch.setattr(_llm, "get_llm_router", lambda: None)
        from core.multi_agent_v2.agents.react_core import _is_production_task_impl

        assert await _is_production_task_impl(_ctx("写一个报告并保存")) is True
