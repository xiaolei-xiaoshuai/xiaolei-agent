"""回归守卫: 任务接续从"快照匹配"改为"会话即状态" (2026-10-26, plan 已废)

对标 OpenCode V1 (会话即状态; 无 plan, 只有 todo + subagent): 小雷版 plan 那层
已撤销 (任务是临时决定, 不制定固定步骤), 接续只靠 会话全量 + 工具结果存档(spill)
+ todo(write_todos)。本守卫锁住:
  1. goal_store 快照降级为"会话指针" (session_id + spill_refs, 不再重抄任务全文);
  2. task_continuation 匹配放宽为"精确 + 项目路径回退" (不跑偏到别的项目);
  3. 续接块带 session 锚点 + "核对 durable state" 硬约束;
  4. _goal_completed: 分析型任务"停在提纲"(零交付) 也落断点。
"""
import json
import os
from pathlib import Path
import tempfile

import pytest

from core.memory import conversation_ledger as _cl_mod
from core.memory import task_continuation
from core.multi_agent_v2.agents.react_core import (
    RunContext,
    _goal_completed,
    _task_is_analytic,
)


@pytest.fixture(autouse=True)
def _hermetic_ledger(tmp_path, monkeypatch):
    """C10 翻转后 list_unfinished ① 源读账本（HISTORY_ROOT）+ runs/（XIAOLEI_STATE_DIR）。

    旧测试只 monkeypatch `_goals_dir`，账本侧没 patch → 生产 ~/.xiaolei/history
    被 ① 源捞进清单，`TestMultipleUnfinishedChoice` / `TestSessionTranscriptReplay`
    断言失败。
    """
    monkeypatch.setattr(_cl_mod, "HISTORY_ROOT", tmp_path / "history")


class TestGoalCompletedAnalytic:
    def test_analytic_task_is_detected(self):
        ctx = RunContext("分析这个项目并梳理出 5 个设计点")
        assert _task_is_analytic(ctx) is True

    def test_plain_query_not_analytic(self):
        ctx = RunContext("今天天气怎么样")
        assert _task_is_analytic(ctx) is False

    def test_analytic_zero_deliverable_incomplete(self, monkeypatch):
        """分析型 + idle_round_limit + 有正文 + 零交付 → 未完成 (落断点)。"""
        import core.multi_agent_v2.agents.react_core as rc

        def _fake_prod_gate(c):
            # 非产出型、无交付
            return (False, False, "q")
        monkeypatch.setattr(rc, "_production_gate", _fake_prod_gate)
        ctx = RunContext("分析这个项目并梳理出 5 个设计点")
        ctx.plan = []
        assert _goal_completed("idle_round_limit", "提纲: 1. 主循环...", ctx) is False

    def test_query_with_answer_completes(self, monkeypatch):
        """问答型 (非分析) + 有正文 → 完成 (不落断点)。"""
        import core.multi_agent_v2.agents.react_core as rc

        def _fake_prod_gate(c):
            return (False, False, "q")
        monkeypatch.setattr(rc, "_production_gate", _fake_prod_gate)
        ctx = RunContext("今天天气怎么样")
        ctx.plan = []
        assert _goal_completed("idle_round_limit", "今天 25 度", ctx) is True

    def test_production_zero_delivery_still_incomplete(self, monkeypatch):
        """产出型 + 零交付 → 仍未完成 (既有语义不回归)。"""
        import core.multi_agent_v2.agents.react_core as rc

        def _fake_prod_gate(c):
            return (True, False, "要文件")
        monkeypatch.setattr(rc, "_production_gate", _fake_prod_gate)
        ctx = RunContext("写一个报告")
        ctx.plan = []
        assert _goal_completed("idle_round_limit", "我打算写...", ctx) is False


class TestTaskContinuationFallback:
    def _seed_goal(self, tmp, task="分析 X", sid="aaaa1111", extra=None):
        d = tmp / "goals"
        d.mkdir(exist_ok=True)
        g = {
            "task": task, "exit_reason": "idle_round_limit", "rounds_done": 3,
            "max_rounds": 10, "session_id": sid,
            "spill_refs": [],
            "files_written": [], "saved_at": "2026-10-26T10:00:00",
            "_task_id": "t1",
        }
        if extra:
            g.update(extra)
        (d / f"{g['_task_id']}.json").write_text(json.dumps(g, ensure_ascii=False), encoding="utf-8")
        return g

    def test_fallback_to_same_project(self, tmp_path, monkeypatch):
        """hint 匹配不上精确, 但项目路径相同 → 按项目回退 (不跑偏到别的项目)。"""
        self._seed_goal(tmp_path, task="/Volumes/x/projA 分析 X 项目", sid="aaaa1111")
        monkeypatch.setattr(task_continuation, "_goals_dir", lambda: tmp_path / "goals")
        g = task_continuation.find_session_to_resume("/Volumes/x/projA 换个说法继续")
        assert g is not None, "同项目应能回退接上"
        assert g["session_id"] == "aaaa1111"

    def test_no_fallback_across_projects(self, tmp_path, monkeypatch):
        """hint 与快照不同项目 → 仍 None (不跑偏, 守住 2026-10-20 修复)。"""
        self._seed_goal(tmp_path, task="/Volumes/x/projA 分析 X 项目", sid="aaaa1111")
        monkeypatch.setattr(task_continuation, "_goals_dir", lambda: tmp_path / "goals")
        g = task_continuation.find_session_to_resume("/Volumes/y/projB 做个别的事")
        assert g is None, "不同项目不能拿别人的断点顶上"

    def test_exact_match_wins(self, tmp_path, monkeypatch):
        self._seed_goal(tmp_path, task="分析 X 项目", sid="aaaa1111")
        monkeypatch.setattr(task_continuation, "_goals_dir", lambda: tmp_path / "goals")
        g = task_continuation.find_session_to_resume("分析 X 项目")
        assert g and g["session_id"] == "aaaa1111"

    def test_context_block_has_session_anchor(self, tmp_path, monkeypatch):
        """续接块含 session 锚点 + spill + '核对 durable state' (plan 已废, 不再有 plan_ref)。"""
        self._seed_goal(tmp_path, task="分析 X 项目", sid="bbbb2222",
                        extra={"spill_refs": ["/tmp/trunc/read_file_abc.txt"]})
        monkeypatch.setattr(task_continuation, "_goals_dir", lambda: tmp_path / "goals")
        block = task_continuation.build_continuation_context("分析 X 项目")
        assert block, "有未完成快照时应生成块"
        assert "bbbb2222" in block
        assert "任务接续" in block
        assert "read_file_abc.txt" in block, "spill 存档路径应在块里"
        assert "plan" not in block.lower(), "plan 已废, 续接块不该再提 plan"
        assert "durable state" in block

    def test_no_goals_returns_empty(self, tmp_path, monkeypatch):
        (tmp_path / "goals").mkdir(exist_ok=True)
        monkeypatch.setattr(task_continuation, "_goals_dir", lambda: tmp_path / "goals")
        assert task_continuation.build_continuation_context("任何任务") == ""


class TestCliContinuationHint:
    """`cli.py -c` 的 hint 匹配 (2026-10-26 实测暴露的两个缺口)。

    现场: `cli.py -c "继续"` 打印"没有与当前任务匹配的未完成断点，按新任务执行"
    —— 最常见的续接用法反而接不上。原因:
      ① 「继续/接着做/continue」这类纯口令被当成"有内容的 hint", 精确匹配必失败,
         又无项目路径可回退 → None (其实语义就是 `-c` 无参数: 接最新未完成);
      ② hint 有内容但没写路径 (「继续把 multi_agent_v2 分析做完」), 明明同一件事,
         旧逻辑只认 hint 里自带的路径 → 接不上。
    修法: 纯口令 → 等价空 hint; 有内容无路径 → 仅当"当前工作目录就是断点项目"且
    "与断点任务有实质词重叠"才接。仍不无脑接最近, 守住 2026-10-20 的"不跑偏"。
    """

    PROJ_A = "/Volumes/x/projA"
    PROJ_B = "/Volumes/y/projB"

    def _seed(self, tmp, name, task, sid, saved="2026-10-26T10:00:00", reason="round_limit"):
        d = tmp / "goals"
        d.mkdir(exist_ok=True)
        g = {
            "task": task, "exit_reason": reason, "rounds_done": 2, "max_rounds": 15,
            "session_id": sid, "spill_refs": [], "files_written": [],
            "saved_at": saved, "_task_id": name,
        }
        (d / f"{name}.json").write_text(json.dumps(g, ensure_ascii=False), encoding="utf-8")
        return g

    @pytest.mark.parametrize("hint", ["继续", "继续吧", "接着做吧", "continue", "resume", ""])
    def test_pure_continuation_hint_resumes_latest(self, tmp_path, monkeypatch, hint):
        """纯续接口令 = 空 hint 语义 → 取全局最新未完成。"""
        self._seed(tmp_path, "a1", f"{self.PROJ_A} 分析 X 项目", "aaaa1111")
        monkeypatch.setattr(task_continuation, "_goals_dir", lambda: tmp_path / "goals")
        g = task_continuation.find_session_to_resume(hint)
        assert g and g["session_id"] == "aaaa1111", f"纯口令 {hint!r} 应接上最新断点"

    def test_pure_continuation_picks_newest_not_oldest(self, tmp_path, monkeypatch):
        """纯口令取"最新", 不是随便一个。"""
        self._seed(tmp_path, "old", f"{self.PROJ_A} 旧任务", "old11111",
                   saved="2026-10-20T10:00:00")
        self._seed(tmp_path, "new", f"{self.PROJ_B} 新任务", "new22222",
                   saved="2026-10-26T10:00:00")
        monkeypatch.setattr(task_continuation, "_goals_dir", lambda: tmp_path / "goals")
        g = task_continuation.find_session_to_resume("继续")
        assert g and g["session_id"] == "new22222"

    def test_hint_without_path_same_cwd_and_token_overlap(self, tmp_path, monkeypatch):
        """hint 没写路径, 但 cwd 就是断点项目 + 有词重叠 → 接上 (不从头重做)。"""
        self._seed(tmp_path, "a1",
                   f"深入分析 {self.PROJ_A}/core/multi_agent_v2: 读 react_core.py, 写报告",
                   "aaaa1111")
        monkeypatch.setattr(task_continuation, "_goals_dir", lambda: tmp_path / "goals")
        monkeypatch.setattr(task_continuation.os, "getcwd", lambda: self.PROJ_A)
        g = task_continuation.find_session_to_resume("继续把 multi_agent_v2 分析做完")
        assert g and g["session_id"] == "aaaa1111"

    def test_cwd_fallback_requires_token_overlap(self, tmp_path, monkeypatch):
        """cwd 相同但提的是另一件事 (无词重叠) → 不接, 免得跑偏。"""
        self._seed(tmp_path, "a1",
                   f"深入分析 {self.PROJ_A}/core/multi_agent_v2: 读 react_core.py, 写报告",
                   "aaaa1111")
        monkeypatch.setattr(task_continuation, "_goals_dir", lambda: tmp_path / "goals")
        monkeypatch.setattr(task_continuation.os, "getcwd", lambda: self.PROJ_A)
        g = task_continuation.find_session_to_resume("继续把数据库迁移脚本写好")
        assert g is None

    def test_no_hijack_when_cwd_is_other_project(self, tmp_path, monkeypatch):
        """站在 B 项目里说继续, 不能拿 A 的断点顶上 (守住 2026-10-20)。"""
        self._seed(tmp_path, "a1",
                   f"深入分析 {self.PROJ_A}/core/multi_agent_v2: 读 react_core.py",
                   "aaaa1111")
        monkeypatch.setattr(task_continuation, "_goals_dir", lambda: tmp_path / "goals")
        monkeypatch.setattr(task_continuation.os, "getcwd", lambda: self.PROJ_B)
        g = task_continuation.find_session_to_resume("继续把 multi_agent_v2 分析做完")
        assert g is None, "跨项目不能靠词重叠劫持别人的断点"

    def test_explicit_other_project_path_still_none(self, tmp_path, monkeypatch):
        """hint 明确指向别的项目 → 即使 cwd 在 A 也不接 A 的断点。"""
        self._seed(tmp_path, "a1", f"{self.PROJ_A} 分析 X 项目", "aaaa1111")
        monkeypatch.setattr(task_continuation, "_goals_dir", lambda: tmp_path / "goals")
        monkeypatch.setattr(task_continuation.os, "getcwd", lambda: self.PROJ_A)
        g = task_continuation.find_session_to_resume(f"继续 {self.PROJ_B} 分析 X 项目")
        assert g is None

    def test_filler_strip_keeps_identifiers(self):
        """剥口令不能把 `multi_agent_v2` 拆成 `multiagentv2` (词重叠会失效)。"""
        assert "multi_agent_v2" in task_continuation._strip_continuation_filler(
            "继续把 multi_agent_v2 分析做完"
        )

    def test_completed_goal_never_resumed_with_pure_hint(self, tmp_path, monkeypatch):
        """纯口令也只能接"未完成"; 完成类收尾的断点不接。"""
        self._seed(tmp_path, "done", f"{self.PROJ_A} 已完成任务", "done1111",
                   reason="deliverable_complete")
        monkeypatch.setattr(task_continuation, "_goals_dir", lambda: tmp_path / "goals")
        assert task_continuation.find_session_to_resume("继续") is None


class TestMultipleUnfinishedChoice:
    """多个未完成时**让用户选**, 不许闷头挑最新 (2026-10-26 用户反馈)。

    现场: 桌上同时躺着好几件没干完的活儿, `-c 继续` 直接挑最新那个就跑;
    用户要的是"列出所有没做完的, 我来选哪个接"。
    """

    def _seed(self, tmp, name, task, sid, saved, reason="round_limit"):
        d = tmp / "goals"
        d.mkdir(exist_ok=True)
        (d / f"{name}.json").write_text(json.dumps({
            "task": task, "exit_reason": reason, "rounds_done": 2, "max_rounds": 15,
            "session_id": sid, "saved_at": saved, "progress_note": "",
            "files_written": [], "spill_refs": [],
        }, ensure_ascii=False), encoding="utf-8")

    def _three(self, tmp):
        self._seed(tmp, "c", "分析 C 项目: 读 a.py, 写报告", "cccc3333", "2026-10-26T09:00:00")
        self._seed(tmp, "b", "爬 B 站评论做情感分析, 出图表", "bbbb2222", "2026-10-26T20:00:00")
        self._seed(tmp, "a", "深入分析 multi_agent_v2 主循环, 写报告", "aaaa1111",
                   "2026-10-26T21:30:00", reason="llm_error")

    def test_menu_lists_all_newest_first(self, tmp_path, monkeypatch):
        self._three(tmp_path)
        monkeypatch.setattr(task_continuation, "_goals_dir", lambda: tmp_path / "goals")
        goals = task_continuation.list_unfinished()
        assert [g["session_id"] for g in goals] == ["aaaa1111", "bbbb2222", "cccc3333"]
        menu = task_continuation.format_unfinished_menu(goals)
        assert "发现 3 个没做完的任务" in menu
        for sid in ("aaaa1111", "bbbb2222", "cccc3333"):
            assert sid in menu, "菜单要能看出每条是哪个会话"
        for i in ("1)", "2)", "3)"):
            assert i in menu, "菜单要带编号, 用户才能选"
        # 编号顺序 = 新→旧, 且把"中断原因"说清楚
        assert menu.index("1)") < menu.index("2)") < menu.index("3)")
        assert "llm_error" in menu and "round_limit" in menu

    @pytest.mark.parametrize("args", [["继续"], ["接着做吧"], []])
    def test_needs_choice_for_pure_hint_with_multiple(self, tmp_path, monkeypatch, args):
        self._three(tmp_path)
        monkeypatch.setattr(task_continuation, "_goals_dir", lambda: tmp_path / "goals")
        assert task_continuation.needs_choice(args) is True

    @pytest.mark.parametrize("args", [["2"], ["继续把 multi_agent_v2 分析做完"]])
    def test_no_choice_when_target_is_clear(self, tmp_path, monkeypatch, args):
        self._three(tmp_path)
        monkeypatch.setattr(task_continuation, "_goals_dir", lambda: tmp_path / "goals")
        assert task_continuation.needs_choice(args) is False

    def test_single_unfinished_needs_no_choice(self, tmp_path, monkeypatch):
        self._seed(tmp_path, "a", "分析 X", "aaaa1111", "2026-10-26T21:30:00")
        monkeypatch.setattr(task_continuation, "_goals_dir", lambda: tmp_path / "goals")
        assert task_continuation.needs_choice(["继续"]) is False

    def test_multiple_without_chooser_does_not_guess(self, tmp_path, monkeypatch):
        """非交互(无 chooser) + 多个 + 纯口令 → found=False, 由 CLI 打印菜单。"""
        self._three(tmp_path)
        monkeypatch.setattr(task_continuation, "_goals_dir", lambda: tmp_path / "goals")
        cmd, found = task_continuation.resolve_cli_continuation(["继续"])
        assert found is False
        assert "<任务接续>" not in cmd, "不许偷偷挑一个塞进去"

    def test_chooser_selection_is_honored(self, tmp_path, monkeypatch):
        self._three(tmp_path)
        monkeypatch.setattr(task_continuation, "_goals_dir", lambda: tmp_path / "goals")
        picked = task_continuation.list_unfinished()[1]      # 用户选第 2 个
        cmd, found = task_continuation.resolve_cli_continuation(
            ["继续"], chooser=lambda gs: gs[1])
        assert found is True
        assert picked["session_id"] in cmd, "接的必须是用户选的那条"
        assert "bbbb2222" in cmd
        assert "爬 B 站评论" in cmd
        assert "aaaa1111" not in cmd, "不能顺手把最新的那条也带上"

    def test_chooser_cancel_returns_not_found(self, tmp_path, monkeypatch):
        self._three(tmp_path)
        monkeypatch.setattr(task_continuation, "_goals_dir", lambda: tmp_path / "goals")
        cmd, found = task_continuation.resolve_cli_continuation(
            ["继续"], chooser=lambda gs: None)
        assert found is False

    def test_numeric_arg_selects_index(self, tmp_path, monkeypatch):
        self._three(tmp_path)
        monkeypatch.setattr(task_continuation, "_goals_dir", lambda: tmp_path / "goals")
        cmd, found = task_continuation.resolve_cli_continuation(["2"])
        assert found is True
        assert "bbbb2222" in cmd
        assert "爬 B 站评论" in cmd

    def test_numeric_out_of_range_is_not_found(self, tmp_path, monkeypatch):
        self._three(tmp_path)
        monkeypatch.setattr(task_continuation, "_goals_dir", lambda: tmp_path / "goals")
        _, found = task_continuation.resolve_cli_continuation(["9"])
        assert found is False

    def test_single_unfinished_still_auto_resumes(self, tmp_path, monkeypatch):
        """只有一个时保持原样: 直接接, 不烦用户。"""
        self._seed(tmp_path, "a", "分析 X 项目", "aaaa1111", "2026-10-26T21:30:00")
        monkeypatch.setattr(task_continuation, "_goals_dir", lambda: tmp_path / "goals")
        cmd, found = task_continuation.resolve_cli_continuation(["继续"])
        assert found is True and "aaaa1111" in cmd

    def test_cli_wires_the_menu(self):
        """CLI 必须真的接线: TTY 里提供 chooser, 非 TTY 打印菜单让用户用编号。"""
        src = (Path(__file__).resolve().parents[2] / "cli.py").read_text(encoding="utf-8")
        assert "_pick_unfinished" in src, "缺少菜单选择器"
        assert "needs_choice(_extra_args)" in src, "需要按需给出菜单, 不能无条件弹"
        assert "_print_choice_required" in src, "非交互要打印菜单 + 提示用编号"
        assert "`-c <编号>`" in src


class TestSessionTranscriptReplay:
    """续接要真把上次会话的对话灌进来, 不能只递"文件在哪"的纸条 (2026-10-26)。

    现场: 新会话是空的, 块里只写 `会话 id: xxx（全文: sessions/xxx.json）`,
    模型得自己去读那个 JSON 才真知道之前干了啥 —— 多数时候不会读, 于是从头重做。
    """

    SID = "aaaa1111"

    def _seed(self, tmp, messages=None, with_session=True):
        d = tmp / "goals"
        d.mkdir(exist_ok=True)
        (d / "a.json").write_text(json.dumps({
            "task": "深入分析 multi_agent_v2 主循环, 写报告", "exit_reason": "round_limit",
            "rounds_done": 2, "max_rounds": 15, "session_id": self.SID,
            "saved_at": "2026-10-26T21:30:00", "files_written": [], "spill_refs": [],
        }, ensure_ascii=False), encoding="utf-8")
        sdir = tmp / "sessions"
        sdir.mkdir(exist_ok=True)
        if with_session:
            (sdir / f"{self.SID}.json").write_text(
                json.dumps(messages if messages is not None else [
                    {"role": "user", "content": "深入分析 multi_agent_v2 主循环, 写报告"},
                    {"role": "assistant", "content": "", "tool_calls": [
                        {"id": "1", "type": "function",
                         "function": {"name": "read_file", "arguments": "{}"}}]},
                    {"role": "tool", "name": "read_file", "tool_call_id": "1",
                     "content": "react_core.py 5979 行"},
                    {"role": "assistant", "content": "已读完 middlewares.py 六层循环检测，下一步读 tool_registry。"},
                ], ensure_ascii=False), encoding="utf-8")

    def _patch(self, monkeypatch, tmp):
        monkeypatch.setattr(task_continuation, "_goals_dir", lambda: tmp / "goals")
        monkeypatch.setattr(task_continuation, "_sessions_dir", lambda: tmp / "sessions")

    def test_transcript_block_replays_real_turns(self, tmp_path, monkeypatch):
        self._seed(tmp_path)
        self._patch(monkeypatch, tmp_path)
        block = task_continuation.build_continuation_context("继续")
        assert "<任务接续>" in block, "原指针块必须保留"
        assert "<上次会话记录" in block, "必须带真实对话回放"
        assert "已读完 middlewares.py 六层循环检测" in block, "上次助手的结论要能看到"
        assert "react_core.py 5979 行" in block, "上次工具拿到的结果要能看到"
        assert "[用户]" in block and "[工具:read_file]" in block

    def test_transcript_drops_system_prompts(self, tmp_path, monkeypatch):
        self._seed(tmp_path, messages=[
            {"role": "system", "content": "你是小雷版 Agent，机密系统提示"},
            {"role": "user", "content": "干活"},
            {"role": "assistant", "content": "好的"},
        ])
        self._patch(monkeypatch, tmp_path)
        block = task_continuation.build_continuation_context("继续")
        assert "机密系统提示" not in block, "旧系统提示不该回放 (新会话有自己的)"

    def test_transcript_truncates_long_tool_output(self, tmp_path, monkeypatch):
        self._seed(tmp_path, messages=[
            {"role": "user", "content": "读大文件"},
            {"role": "tool", "name": "read_file", "content": "X" * 5000},
        ])
        self._patch(monkeypatch, tmp_path)
        block = task_continuation.build_continuation_context("继续")
        assert "…(截断)" in block, "超长工具输出必须截断, 否则撑爆上下文"
        assert "X" * 1000 not in block

    def test_transcript_respects_total_budget(self, tmp_path, monkeypatch):
        msgs = [{"role": "user", "content": "任务"}] + [
            {"role": "assistant", "content": f"第{i}步 " + "字" * 380} for i in range(80)
        ]
        self._seed(tmp_path, messages=msgs)
        self._patch(monkeypatch, tmp_path)
        block = task_continuation.build_continuation_context("继续")
        body = block.split("<上次会话记录")[1]
        assert len(body) < task_continuation._TRANSCRIPT_MAX_CHARS + 800
        assert "更早的" in body, "超预算要说明省略了多少条"

    def test_missing_session_file_still_returns_pointer_block(self, tmp_path, monkeypatch):
        self._seed(tmp_path, with_session=False)
        self._patch(monkeypatch, tmp_path)
        block = task_continuation.build_continuation_context("继续")
        assert "<任务接续>" in block, "会话文件不在也要给指针块"
        assert "<上次会话记录" not in block

    def test_dict_shaped_session_file_supported(self, tmp_path, monkeypatch):
        """兼容 {"messages": [...]} 落盘格式 (HistoryIndex 那种)。"""
        self._seed(tmp_path, with_session=False)
        (tmp_path / "sessions" / f"{self.SID}.json").write_text(
            json.dumps({"sid": self.SID, "messages": [
                {"role": "assistant", "content": "字典格式也能读"}]}, ensure_ascii=False),
            encoding="utf-8")
        self._patch(monkeypatch, tmp_path)
        block = task_continuation.build_continuation_context("继续")
        assert "字典格式也能读" in block

    def test_explicit_session_id_beats_hint_matching(self, tmp_path, monkeypatch):
        """菜单选中某条后, 即使 hint 对不上也要接那一条。"""
        self._seed(tmp_path)
        d = tmp_path / "goals"
        (d / "b.json").write_text(json.dumps({
            "task": "另一件事: 爬评论", "exit_reason": "round_limit", "rounds_done": 1,
            "max_rounds": 15, "session_id": "bbbb2222",
            "saved_at": "2026-10-26T22:00:00", "files_written": [], "spill_refs": [],
        }, ensure_ascii=False), encoding="utf-8")
        self._patch(monkeypatch, tmp_path)
        block = task_continuation.build_continuation_context(
            "完全对不上的说法", session_id="aaaa1111")
        assert "aaaa1111" in block
        assert "bbbb2222" not in block
