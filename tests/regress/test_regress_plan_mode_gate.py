"""回归守卫: PLAN 模式 (plan-only) 双门 + 完成弹窗 (2026-11-20 设计落地)

设计 (照 /think 链路, 三层 + 弹窗):
  入口   /plan 开关 → ctx.plan_only_mode (cli/base.py + chat_handler.py 双入口)
  提示词 prompts/system/plan_only.txt 每轮注入 + 计划文件路径 (react_core)
  权限   双门 (core/multi_agent_v2/agents/plan_mode_gate.py):
           可见层 plan_mode_visibility_blocked() → LLM 工具表剔执行类内置
           执行层 plan_mode_exec_gate() → 越线调用结构化拒绝 (plan_mode_denied)
  唯一写通道 ~/.xiaolei/plans/<sid>.md (write_file 限死此目录, 写别处拒绝)
  完成弹窗 cli/plan_gate.run_plan_gate 三分支 (执行/不执行/补充循环≤5轮)

用户拍板: plan 模式仍要能用 MCP 工具和 Skill (只读/查询类, 否则规划能力太有限):
  - 只读动词 (search/query/get/read/list/status…) 放行;
  - 改世界动词 (create/delete/update/send/execute/run/commit…) 执行层拒绝;
  - skill / list_skills / readonly_shell 在只读白名单恒放行;
  - XIAOLEI_PLAN_STRICT=1 → 零工具纯文本, 只留 write_todos/update_goal/写计划文件。

红线 (本文件固化的语义):
  ① 执行类内置 (edit_file/execute_shell/execute_python/task/orchestrate) 不可见
     且执行层拒绝; write_file 可见但只许写 plans 目录 (唯一写通道);
  ② 只读内置 + 控制面 (write_todos/update_goal/skill…) 恒放行;
  ③ MCP 按首 token 动词启发式: 只读放行, 改世界拒绝;
  ④ strict: 只读也收, 只剩 write_todos/update_goal/计划文件写;
  ⑤ 弹窗: 执行→回带「已批准计划」文本; 不执行→("not_execute", None);
     补充→重跑≤5轮, 空补充不触发重跑, replan 失败→not_execute; 非交互→None;
  ⑥ L4 压缩重注入: plan_only_mode 时 forced_instructions 带 [规划模式仍在] +
     计划文件路径 (plan_file_path 喂进去, 死路径接通);
  ⑦ 接线源码守卫: react_core 可见层剔除 + plan_only 模块注入, tool_executor
     执行层门 + plan_mode_denied 出口, 两个 CLI 入口, command_parser 开关。

来源: 用户设计 brief (2026-11-20) — "照 /think 链路做, 三层 + 弹窗" +
"MCP工具和Skill还是要能用 (只读查询类)"。
"""
import asyncio
import os
import re
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from core.multi_agent_v2.agents.plan_mode_gate import (
    PLAN_ONLY_BLOCKED_BUILTIN,
    plan_dir,
    plan_file_path,
    plan_mode_exec_gate,
    plan_mode_visibility_blocked,
)


def _ctx(plan=True, sid="testsid") -> SimpleNamespace:
    return SimpleNamespace(plan_only_mode=plan, session_id=sid,
                           tool_results=[], forced_instructions=None)


# ──────────────────────────────────────────────────────────────────────────
# 可见层: get_tools_for_task 的 disallowed 追加名单
# ──────────────────────────────────────────────────────────────────────────

class TestVisibilityLayer:
    def test_builtin_blocked_list(self):
        assert set(plan_mode_visibility_blocked()) == set(PLAN_ONLY_BLOCKED_BUILTIN)
        assert set(PLAN_ONLY_BLOCKED_BUILTIN) == {
            "edit_file", "execute_shell", "execute_python", "task", "orchestrate"}

    def test_write_file_stays_visible(self):
        # 唯一写通道: write_file 必须可见 (执行层限死 plans 目录)
        assert "write_file" not in set(plan_mode_visibility_blocked())

    def test_control_plane_not_blocked(self):
        blocked = set(plan_mode_visibility_blocked())
        for t in ("write_todos", "update_goal", "read_file", "skill",
                  "list_skills", "web_search", "fetch_url", "readonly_shell"):
            assert t not in blocked

    def test_strict_expands_blocklist(self, monkeypatch):
        monkeypatch.setenv("XIAOLEI_PLAN_STRICT", "1")
        blocked = set(plan_mode_visibility_blocked())
        # 执行类 5 个仍在
        assert set(PLAN_ONLY_BLOCKED_BUILTIN) <= blocked
        # 只读/写类也收紧
        for t in ("write_file", "read_file", "search_files", "web_search",
                  "web_extract", "fetch_url", "readonly_shell"):
            assert t in blocked
        # 控制面保留
        assert "write_todos" not in blocked and "update_goal" not in blocked

    def test_normal_mode_unchanged_by_env(self, monkeypatch):
        monkeypatch.delenv("XIAOLEI_PLAN_STRICT", raising=False)
        assert set(plan_mode_visibility_blocked()) == set(PLAN_ONLY_BLOCKED_BUILTIN)


# ──────────────────────────────────────────────────────────────────────────
# 执行层: dispatch 前结构化拒绝 (防 LLM 幻觉越线)
# verdict: None = 放行; str = 拒绝理由 (LLM 可读引导语)
# ──────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("tool", ["edit_file", "execute_shell", "execute_python",
                                  "task", "orchestrate"])
def test_exec_builtins_denied(tool):
    verdict = plan_mode_exec_gate(tool, {}, _ctx())
    assert isinstance(verdict, str)
    assert "规划模式" in verdict


def test_write_file_to_plan_path_allowed():
    assert plan_mode_exec_gate("write_file", {"path": plan_file_path("s1")},
                               _ctx(sid="s1")) is None


def test_write_file_elsewhere_denied():
    verdict = plan_mode_exec_gate("write_file", {"path": "/tmp/evil.py"}, _ctx())
    assert isinstance(verdict, str)
    assert "plans" in verdict or "计划文件" in verdict


@pytest.mark.parametrize("tool", ["read_file", "search_files", "web_search",
                                  "web_extract", "fetch_url", "skill",
                                  "list_skills", "readonly_shell",
                                  "search_history", "write_todos", "update_goal"])
def test_readonly_and_control_allowed(tool):
    assert plan_mode_exec_gate(tool, {}, _ctx()) is None


@pytest.mark.parametrize("tool", [
    "mcp__github__create_issue",      # create → 改世界
    "mcp__repo__delete_branch",       # delete → 改世界
    "mcp__shop__book_table",         # book → 改世界
    "mcp__ci__run_pipeline",         # run → 改世界
])
def test_mcp_mutation_verbs_denied(tool):
    verdict = plan_mode_exec_gate(tool, {}, _ctx())
    assert isinstance(verdict, str)
    assert "改世界" in verdict or "副作用" in verdict


@pytest.mark.parametrize("tool", [
    "mcp__browser__read_page",        # read → 只读
    "mcp__meituan-travel__query_flights",  # query → 只读 (用户点名场景)
    "mcp__gh__get_issue",             # get → 只读
    "mcp__docs__search_pages",        # search → 只读
    "mcp__obs__status_server",        # status → 只读
])
def test_mcp_readonly_verbs_allowed(tool, monkeypatch):
    # 只读动词不命中改世界启发式 → 落「注册表兜底」: 生产中这些 MCP 工具
    # 都在工具表里 → 放行。测试宇宙里注册表没有它们, monkeypatch 成
    # 「认识该工具」模拟生产状态 (防把放行语义测成幻觉拒绝)。
    import core.multi_agent_v2.tools.tool_registry as _reg_mod

    class _FakeReg:
        def get_tool(self, name):
            return object()  # 模拟「工具表里有它」

    monkeypatch.setattr(_reg_mod, "get_tool_registry", lambda: _FakeReg())
    assert plan_mode_exec_gate(tool, {}, _ctx()) is None


def test_mcp_unknown_name_denied_as_hallucination(monkeypatch):
    # 不在注册表且动词不认识的 MCP 名 → 幻觉拒绝 (结构化, 可读引导语)
    import core.multi_agent_v2.tools.tool_registry as _reg_mod

    class _EmptyReg:
        def get_tool(self, name):
            return None

    monkeypatch.setattr(_reg_mod, "get_tool_registry", lambda: _EmptyReg())
    verdict = plan_mode_exec_gate("mcp__ghost__frobnicate", {}, _ctx())
    assert isinstance(verdict, str)
    assert "幻觉" in verdict or "不在工具表" in verdict


def test_strict_zero_tool(monkeypatch):
    monkeypatch.setenv("XIAOLEI_PLAN_STRICT", "1")
    # 只读内置也拒
    assert plan_mode_exec_gate("read_file", {}, _ctx()) is not None
    # MCP 只读也拒 (strict 零工具)
    assert plan_mode_exec_gate("mcp__browser__read_page", {}, _ctx()) is not None
    # 控制面 + 计划文件写放行
    assert plan_mode_exec_gate("write_todos", {}, _ctx()) is None
    assert plan_mode_exec_gate("update_goal", {}, _ctx()) is None
    assert plan_mode_exec_gate("write_file", {"path": plan_file_path("s9")},
                               _ctx(sid="s9")) is None
    # 计划目录外写拒绝
    assert plan_mode_exec_gate("write_file", {"path": "/tmp/x"}, _ctx()) is not None


def test_gate_caller_gated_by_ctx_flag():
    # 门本身不看 ctx.plan_only_mode (由 tool_executor 在 plan 模式才调用);
    # 非 plan 模式 tool_executor 不过门 → 执行类工具正常放行。
    # 此例固化「门是纯函数, 调用方负责门控」的契约: 传 False 的 ctx 也照判。
    verdict = plan_mode_exec_gate("execute_shell", {}, _ctx(plan=False))
    assert isinstance(verdict, str)  # 门无脑判, 不读 plan_only_mode


# ──────────────────────────────────────────────────────────────────────────
# 计划文件路径: 唯一写通道 + 防穿越
# ──────────────────────────────────────────────────────────────────────────

class TestPlanFilePath:
    def test_normal_sid(self):
        assert plan_file_path("abc123") == str(Path(plan_dir()) / "abc123.md")

    def test_empty_sid(self):
        assert plan_file_path("").endswith("default.md")

    def test_traversal_neutralized(self):
        p = plan_file_path("../../etc/passwd")
        base = Path(p)
        assert base.parent == Path(plan_dir())      # 不出 plans 目录
        # / 被中和成 _ , ".." 变成普通字符不再是路径分量 (无穿越可能)
        assert base.name == ".._.._etc_passwd.md"
        assert os.sep not in base.name


# ──────────────────────────────────────────────────────────────────────────
# 完成弹窗三分支 (cli/plan_gate.run_plan_gate)
# ──────────────────────────────────────────────────────────────────────────

class _PopState:
    """弹窗脚本: picks 依次喂给 _pick_three_options, extras 喂给 _free_input。"""

    def __init__(self):
        self.picks: list = []
        self.extras: list = []
        self.replans: int = 0
        self.replan_texts: list = []

    async def pick(self, summary):
        return self.picks.pop(0) if self.picks else None

    async def ask(self, prompt):
        return self.extras.pop(0) if self.extras else None

    async def replan(self, text):
        self.replans += 1
        self.replan_texts.append(text)
        return {"success": True}

    async def replan_fail(self, text):
        self.replans += 1
        return {"success": False}

    async def execute(self, text):
        return {"success": True}


@pytest.fixture()
def pg(monkeypatch):
    import cli.plan_gate as plan_gate
    st = _PopState()
    monkeypatch.setattr(plan_gate, "_plan_text",
                        lambda sid: "步骤 1: 建文件\n步骤 2: 验证")
    monkeypatch.setattr(plan_gate, "_pick_three_options", st.pick)
    monkeypatch.setattr(plan_gate, "_free_input", st.ask)
    monkeypatch.setattr(plan_gate, "_print_notice", lambda m: None)
    return st, plan_gate


def _gate(pg, st, replan=None):
    _, plan_gate = pg
    return asyncio.run(plan_gate.run_plan_gate(
        "做个网站", {"success": True}, st.execute,
        replan or st.replan, session_id="sid"))


class TestPlanGatePopup:
    def test_execute_branch(self, pg):
        st, _ = pg
        st.picks.append("✅ 执行计划")
        out = _gate(pg, st)
        assert out is not None and out[0] == "execute"
        assert "已批准计划" in out[1]
        assert "步骤 1: 建文件" in out[1]

    def test_not_execute_branch(self, pg):
        st, _ = pg
        st.picks.append("✋ 不执行")
        assert _gate(pg, st) == ("not_execute", None)

    def test_supplement_then_execute(self, pg):
        st, _ = pg
        st.picks.extend(["✏️ 补充并重规划", "✅ 执行计划"])
        st.extras.append("还要考虑性能")
        out = _gate(pg, st)
        assert out[0] == "execute"
        assert st.replans == 1
        assert "[用户补充]" in st.replan_texts[0]
        assert "还要考虑性能" in st.replan_texts[0]

    def test_empty_supplement_skips_replan(self, pg):
        st, _ = pg
        st.picks.extend(["✏️ 补充并重规划", "✋ 不执行"])
        st.extras.append("")            # 回车跳过 → 不触发重跑, 回三分支
        assert _gate(pg, st) == ("not_execute", None)
        assert st.replans == 0

    def test_supplement_cap_five_rounds(self, pg):
        st, _ = pg
        for i in range(6):
            st.picks.append("✏️ 补充并重规划")
            st.extras.append(f"补充 {i}")
        assert _gate(pg, st) == ("not_execute", None)
        assert st.replans == 5          # 第 5 轮后不再重规划

    def test_replan_failure_stops(self, pg):
        st, _ = pg
        st.picks.append("✏️ 补充并重规划")
        st.extras.append("x")
        assert _gate(pg, st, st.replan_fail) == ("not_execute", None)
        assert st.replans == 1

    def test_non_interactive_returns_none(self, pg):
        st, _ = pg
        # 无弹窗选择 (None) → 不阻塞, 计划照存盘, gate 返回 None
        assert _gate(pg, st) is None
        assert st.replans == 0


# ──────────────────────────────────────────────────────────────────────────
# L4 压缩重注入: plan 模式 forced_instructions 带 [规划模式仍在] + 计划路径
# ──────────────────────────────────────────────────────────────────────────

class TestL4Reinjection:
    def _manager(self):
        from core.multi_agent_v2.agents.context_budget import ContextBudgetManager
        return ContextBudgetManager()

    def test_plan_mode_reinjects_plan_path(self):
        m = self._manager()
        ctx = _ctx(plan=True, sid="l4sid")
        m._set_replay_instructions(ctx, "摘要…")
        assert "规划模式仍在" in ctx.forced_instructions
        assert plan_file_path("l4sid") in ctx.forced_instructions
        assert "别从头重做" in ctx.forced_instructions

    def test_normal_mode_no_plan_note(self):
        m = self._manager()
        ctx = _ctx(plan=False, sid="l4sid")
        m._set_replay_instructions(ctx, "摘要…")
        assert "规划模式仍在" not in ctx.forced_instructions


# ──────────────────────────────────────────────────────────────────────────
# 接线源码守卫 (防止回归把门摘掉)
# ──────────────────────────────────────────────────────────────────────────

def _src(rel):
    return (REPO_ROOT / rel).read_text(encoding="utf-8")


class TestWiringGuards:
    def test_react_core_visibility_gate(self):
        s = _src("core/multi_agent_v2/agents/react_core.py")
        assert "plan_mode_visibility_blocked" in s, "可见层门接线被摘"
        assert '"plan_only"' in s, "plan_only 模块注入被摘"
        assert "plan_mode_strict" in s, "strict 提示注入被摘"

    def test_tool_executor_exec_gate_wired(self):
        s = _src("core/multi_agent_v2/agents/tool_executor.py")
        assert "plan_mode_exec_gate" in s, "执行层门接线被摘"
        assert "plan_mode_denied" in s, "结构化拒绝出口被摘"

    def test_unified_agent_plan_only_param(self):
        assert "plan_only_mode" in _src("core/multi_agent_v2/agents/unified_agent.py")

    def test_work_agent_context_wiring(self):
        assert "plan_only_mode" in _src("core/multi_agent_v2/agents/base/work_agent.py")

    def test_base_entry_wired(self):
        s = _src("cli/base.py")
        assert "run_plan_gate" in s and "plan_mode" in s

    def test_chat_handler_entry_wired(self):
        s = _src("cli/handlers/chat_handler.py")
        assert "plan_only_mode" in s and "run_plan_gate" in s

    def test_handle_smart_request_plan_wiring(self):
        # 回归守卫 (2026-11-20): 纯文本任务路径 handle_smart_request 必须把 /plan 开关
        # 接进 task.context["plan_only_mode"] (前置) 并在成功后调 run_plan_gate (后置)。
        # 此前只有 handle_smart_request_with_history 接线, 本路径漏接 → /plan 只亮横幅
        # 不进门 (活测: 写 Desktop / execute_shell 照走, ~/.xiaolei/plans/ 从未创建)。
        s = _src("cli/handlers/chat_handler.py")
        m = re.search(
            r"    async def handle_smart_request\(self, request: str\):\n(.*?)(?=\n    (?:async )?def |\nclass |\Z)",
            s, re.DOTALL)
        assert m is not None, "handle_smart_request 方法未找到"
        body = m.group(1)
        assert 'task.context["plan_only_mode"]' in body, "前置 plan_only_mode flag 漏接"
        assert "run_plan_gate" in body, "后置完成弹窗 run_plan_gate 漏接"
        assert "command_parser" in body and "plan_mode" in body, "/plan 开关读取漏接"

    def test_command_parser_plan_toggle(self):
        s = _src("cli/command_parser.py")
        assert "plan_mode" in s and "toggle_plan" in s

    def test_prompt_module_exists(self):
        p = REPO_ROOT / "prompts" / "system" / "plan_only.txt"
        assert p.exists(), "plan_only 提示词模块缺失"
        text = p.read_text(encoding="utf-8")
        # 2026-12-14: Removed update_goal/write_todos per official ReAct pattern
        # Plan mode now completes by outputting final answer, not control plane tools
        assert "直接输出最终答案" in text
        assert "验证点" in text and "风险" in text
