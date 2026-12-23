"""回归守卫 (goal_store 跨会话劫持收紧 A 路, TDD 2026-10-18)

来源: `Hermes执行记录/2026-10-17-goal_store跨会话劫持诊断.md` 三条剩余劫持面 —
  ① resume 词无校验捞最近 goal   ② ≥12 字符双向包含匹配   ③ 路径前缀兜底
用户拍板 A 路: 先写"新会话被旧 goal 劫持"复现红测试, 再收紧匹配规则。

收紧后的契约 (本文件三条 R 即验收标准; 三条 G 钉住不放丢的合法续跑):
  R1 ①"继续"带新话题 → 不得拉旧 goal ("继续写个贪吃蛇游戏" 不是续跑热搜分析)
  R2 ②纯询问旧任务 ("...有什么风险吗？") → 不得拉旧 goal (问风险 ≠ 重启重构)
  R3 ③同项目路径零产出兜底 → 要求新输入与旧任务存在非路径内容词重叠
     ("看看 X 目录" ≠ "重新分析 X 目录"; "重构 X 的接口" ≈ "完善 X 的接口" 放行)
  G1 裸 "继续" → 仍拉最近 goal (重启后的无 -c 续跑 UX, 不许断)
  G2 换措辞精确复述 (=归一后相等) → 仍续跑
  G3 同路径 + 内容词重叠 (接口/会话等) → 仍续跑
"""
import json
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.multi_agent_v2.agents import goal_store


@pytest.fixture
def goals_dir(tmp_path, monkeypatch):
    d = tmp_path / "goals"
    d.mkdir()
    monkeypatch.setattr(goal_store, "GOALS_DIR", str(d))
    return d


def _save(task: str, rounds: int = 3, files=None, exit_reason: str = "round_limit"):
    ok = goal_store.save_unfinished_goal({
        "task": task,
        "exit_reason": exit_reason,
        "rounds_done": rounds,
        "max_rounds": 10,
        "blocked_reason": "round_limit",
        "progress_note": "进行到一半",
        "plan_summary": "2/4 steps done",
        "files_written": files or [],
    })
    assert ok, f"goal 应保存成功: {task}"


def _load(td: str):
    return goal_store.load_unfinished_goal(td)


# ── R: 劫持面复现 (收紧前红) ──

class TestResumeWordWithNewTopic:
    def test_r1_resume_word_carrying_new_topic_not_hijacked(self, goals_dir):
        _save("分析百度热搜数据并在桌面生成完整分析报告文件")
        got = _load("继续写个贪吃蛇游戏")
        assert got is None, (
            f"'继续'带新话题不得拉旧 goal, 实际捞到: {str(got.get('task', ''))[:40] if got else ''}"
        )

    def test_r4_resume_word_bridge_by_generic_noun_not_hijacked(self, goals_dir):
        """R4 (2026-10-18 真机复盘新增): 超通用名词 (游戏/文件/报告…) 不得当内容词桥接。

        真机实测: 用户 goal 箱里有"将…合并为一个完整的HTML游戏文件…" (国际象棋),
        输入"继续写个贪吃蛇游戏"剥掉"继续"后残局"写个贪吃蛇游戏"与该 goal 共享
        2-gram"游戏" → 误认档。贪吃蛇≠国际象棋, 该拦。
        命中真实 goal 文件: d954d6e44c950b60.json (chess merge, exit=middleware_kill_plan)。
        """
        _save("将以下文件内容合并为一个完整的HTML游戏文件写入桌面 chess_engine_core")
        got = _load("继续写个贪吃蛇游戏")
        assert got is None, (
            f"只用'游戏'这类通用词桥接不得认档, 实际捞到: {str(got.get('task', ''))[:40] if got else ''}"
        )

    def test_g4_resume_same_core_still_resumes_despite_generic_nouns(self, goals_dir):
        """G4: 通用词被剥掉后, 有辨识度内容词仍重合 → 合法续跑不许丢。

        "继续完善游戏引擎" — '游戏'是通用词但'引擎/完善'与 goal 真重合 → 放行。
        """
        _save("完善游戏引擎的移动与碰撞逻辑设计")
        got = _load("继续完善游戏引擎")
        assert got is not None, (
            "通用词剥除后仍有辨识度内容词重合 (引擎/完善), 合法续跑不得丢"
        )


class TestQuestionAboutOldTask:
    def test_r2_question_about_old_task_not_hijacked(self, goals_dir):
        _save("重构core层会话管理模块的接口设计")
        got = _load("重构core层会话管理模块的接口设计有什么风险吗？")
        assert got is None, (
            f"纯询问旧任务的现状/风险不得触发续跑, 实际: {str(got.get('task', ''))[:40] if got else ''}"
        )


class TestPathPrefixFallback:
    def test_r3_same_path_new_intent_no_overlap_not_hijacked(self, goals_dir):
        _save("/Users/x/Desktop/proj目录的架构重新分析", rounds=3, files=[])
        got = _load("/Users/x/Desktop/proj这个目录看看")
        assert got is None, (
            f"同路径但意图全新 (看看 vs 分析) 且零内容词重叠, 不得续跑旧 goal, "
            f"实际: {str(got.get('task', ''))[:40] if got else ''}"
        )

    def test_g3_same_path_with_content_overlap_still_resumes(self, goals_dir):
        _save("/Users/x/Desktop/proj的接口层完善设计", rounds=2, files=[])
        got = _load("/Users/x/Desktop/proj的接口重构")
        assert got is not None, (
            "同路径且共享内容词 (接口) 的续措辞应仍命中路径兜底"
        )


# ── G: 合法续跑不许丢 ──

class TestLegitResumeStillWorks:
    def test_g1_bare_resume_word_picks_latest(self, goals_dir):
        _save("分析百度热搜数据并在桌面生成完整分析报告文件")
        _save("重构core层会话管理模块的接口")
        got = _load("继续")
        assert got is not None and "重构core层会话管理模块" in str(got.get("task", "")), (
            "裸 '继续' 必须仍拉最近 goal (重启后无 -c 的续跑 UX)"
        )

    def test_g2_rephrase_equal_still_resumes(self, goals_dir):
        _save("分析百度热搜数据并在桌面生成完整分析报告文件")
        got = _load("分析百度热搜数据 并在桌面 生成完整分析报告文件")
        assert got is not None, "归一后相等的换措辞复述必须仍命中包含匹配"

    def test_g2b_short_input_still_refused(self, goals_dir):
        """既有防线不回归: ≤6 字短输入不做包含匹配"""
        _save("分析百度热搜数据并在桌面生成完整分析报告文件")
        assert _load("你好") is None


# ── 2026-12-09: task 全量落盘（旧 [:300] 截断把折叠块截成无闭合残片）────────

def test_task_saved_full_not_truncated_at_300(goals_dir):
    """goal store 的 task 不许截 300 字 — 多行折叠块/任务书存全量。

    现场 goal 14cef7081: task 被截成 298 字无闭合 </之前的对话> 残片，
    续跑重注入残片 → 弹窗 label 显示成 <之前的对话（已折叠...）> 标记行。"""
    task = (
        "<之前的对话（已折叠，旧任务降级为事实描述）>\n"
        "# 本回合摘要（turn_summary）\n\n"
        "## 任务: 使用Ego浏览器审查vtr-class前端设计\n"
        "- 状态: ❌ 未完成 (exit=quality_check_failed)\n"
        "- 摘要: 对 vtr-class 完成静态代码对照分析，已落盘两份报告：\n"
        "  - /Users/Admin/Desktop/vtr-class/docs/report.md\n"
        "  - /Users/Admin/Desktop/vtr-class/docs/component-matrix.md\n"
        "</之前的对话>\n"
        "（以上 <之前的对话> 已按摘要点折叠。）\n"
        "**开工前强制: 先看本会话的历史记录, 只走下面这一条路 "
        "(不要两边都翻, 也不要跳过):** RUN 目录记录不完整 — 用 search_history 找断点。"
    )
    assert len(task) > 300, "fixture 必须长于旧 300 字截断线才有效"
    _save(task)
    st = goal_store.load_unfinished_goal(task)
    assert st, "同串 task 应能 load 回"
    assert st.get("task") == task, f"task 被截断: {len(st.get('task',''))} 字"
