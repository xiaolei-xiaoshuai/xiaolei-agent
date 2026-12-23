"""守卫: 派活 bot 规矩三条全接上（item ①, 2026-12-12 用户拍板 "三条全接上（含 permission=ask）"）。

根因（P1 `cf30fcd0` 遗留项①）: bot 档案的行为规矩（permission / alwaysAllow /
mcpServers）此前只在 B **自己 web 会话**（session_adapter 轻引擎 ApprovalGate/
_AllowlistGate 挂起 + POST /approve）强制；B 被 @ 派活 / coordinate_bots 派子代理时，
子代理只带身份块（soul/记忆/模型），规矩一条没接 —— strict B（permission=ask）
的派活子代理等于无人审批全放行。

修法（本文件钉死）:
  ① mcpServers → bots.run_bot_handoff 按 session_adapter._bot_mcp_disallowed 单一口径
     算被禁 MCP 工具名单塞进 bot_context["disallowed_mcp"] → spawn.task 并入既有
     disallowed_tools 通道（"## 可用工具" prompt 段 + ctx 双路）。API 侧算、core 侧消费
     （分层: core 不读档案）。
  ②③ permission=ask + alwaysAllow → spawn.task 建 bot_policy_gate（{"strict","bot","allow"}）
     随 run_react 落 ctx.bot_policy_gate → tool_executor 执行层门 bot_policy_exec_gate
     （headless fail-safe: 危险工具必须命中放行集, 未命中结构化拒绝 bot_policy_denied;
     只读/控制面照放; 非 strict B 门为 None 零回归）。放行集条目语义与 _AllowlistGate
     同源（工具名条目=全放行, shell 精确命令条目=仅该命令, 无前缀匹配, run_shell 别名归一）。

回滚口径: 非 bot 派活 / 非 strict B 时 ctx.bot_policy_gate 恒 None, 门直接放行,
行为与旧版逐字节一致（零回归面由 test 4/5 钉死）。
"""
from __future__ import annotations

import inspect
import re
from pathlib import Path
from types import SimpleNamespace

REPO = Path(__file__).resolve().parents[2]


def _src(rel: str) -> str:
    return (REPO / rel).read_text(encoding="utf-8")


class TestNormalizeAllowlist:
    """放行集归一: run_shell 别名 → execute_shell; strip; 空条目丢弃。"""

    def test_tool_alias_normalized(self):
        from core.multi_agent_v2.agents.bot_policy_gate import normalize_bot_allowlist
        out = normalize_bot_allowlist(["run_shell", "  write_file  ", ""])
        assert out == {"execute_shell", "write_file"}

    def test_command_entries_kept_verbatim(self):
        from core.multi_agent_v2.agents.bot_policy_gate import normalize_bot_allowlist
        out = normalize_bot_allowlist(["git status", "ls -la"])
        assert out == {"git status", "ls -la"}

    def test_none_and_empty(self):
        from core.multi_agent_v2.agents.bot_policy_gate import normalize_bot_allowlist
        assert normalize_bot_allowlist(None) == set()
        assert normalize_bot_allowlist([]) == set()


class TestBotPolicyGateDecisions:
    """门判定（纯函数）: 危险工具未命中放行集 → 拒绝文本; 命中/只读 → 放行。"""

    def _ctx(self, gate):
        return SimpleNamespace(bot_policy_gate=gate)

    def test_no_gate_passes_everything(self):
        """非 bot 派活 / 非 strict B（门为 None）→ 全放行, 零回归。"""
        from core.multi_agent_v2.agents.bot_policy_gate import bot_policy_exec_gate
        ctx = self._ctx(None)
        assert bot_policy_exec_gate("execute_shell", {"command": "rm -rf /"}, ctx) is None
        assert bot_policy_exec_gate("write_file", {"path": "/x"}, ctx) is None

    def test_non_strict_gate_passes(self):
        from core.multi_agent_v2.agents.bot_policy_gate import bot_policy_exec_gate
        ctx = self._ctx({"strict": False, "bot": "B", "allow": set()})
        assert bot_policy_exec_gate("execute_shell", {"command": "rm -rf /"}, ctx) is None

    def test_strict_readonly_tools_pass(self):
        """危险判定只针对副作用工具 — 只读/控制面放行（bot 连起手都不行就误杀）。"""
        from core.multi_agent_v2.agents.bot_policy_gate import bot_policy_exec_gate
        ctx = self._ctx({"strict": True, "bot": "B", "allow": set()})
        for tool in ("read_file", "search_files", "fetch_url", "update_goal", "write_todos"):
            assert bot_policy_exec_gate(tool, {}, ctx) is None, tool

    def test_strict_shell_denied_without_allowlist(self):
        from core.multi_agent_v2.agents.bot_policy_gate import bot_policy_exec_gate
        ctx = self._ctx({"strict": True, "bot": "山岳", "allow": set()})
        rej = bot_policy_exec_gate("execute_shell", {"command": "rm -rf /tmp/x"}, ctx)
        assert rej and "山岳" in rej and "派活规矩拒绝" in rej

    def test_strict_exact_command_entry_passes(self):
        """条目 == shell 精确命令（strip 全等, 无前缀匹配）→ 仅该命令放行。"""
        from core.multi_agent_v2.agents.bot_policy_gate import bot_policy_exec_gate
        ctx = self._ctx({"strict": True, "bot": "B", "allow": {"git status"}})
        assert bot_policy_exec_gate("execute_shell", {"command": "git status"}, ctx) is None
        # 同一条命令加参数 ≠ 该条目（前缀不算命中, 与 _AllowlistGate 同口径）
        assert bot_policy_exec_gate("execute_shell", {"command": "git status -sb"}, ctx)

    def test_strict_tool_name_entry_passes_all_calls(self):
        """条目 == 工具名（run_shell 归一后）→ 该工具全部调用放行。"""
        from core.multi_agent_v2.agents.bot_policy_gate import bot_policy_exec_gate
        ctx = self._ctx({"strict": True, "bot": "B", "allow": {"execute_shell", "write_file"}})
        assert bot_policy_exec_gate("execute_shell", {"command": "随便什么"}, ctx) is None
        assert bot_policy_exec_gate("write_file", {"path": "/y"}, ctx) is None
        # edit_file 不在放行集 → 照拒
        assert bot_policy_exec_gate("edit_file", {"path": "/y"}, ctx)

    def test_strict_task_orchestrate_denied(self):
        from core.multi_agent_v2.agents.bot_policy_gate import bot_policy_exec_gate
        ctx = self._ctx({"strict": True, "bot": "B", "allow": set()})
        assert bot_policy_exec_gate("task", {"description": "x"}, ctx)
        assert bot_policy_exec_gate("orchestrate", {"nodes": []}, ctx)

    def test_strict_mcp_mutation_denied_read_passes(self):
        """MCP 改世界动词类拦（放行集可放）, 只读动词类放。"""
        from core.multi_agent_v2.agents.bot_policy_gate import bot_policy_exec_gate
        ctx = self._ctx({"strict": True, "bot": "B", "allow": set()})
        assert bot_policy_exec_gate("mcp__x__create_doc", {}, ctx)
        assert bot_policy_exec_gate("mcp__x__search_docs", {}, ctx) is None
        ctx2 = self._ctx({"strict": True, "bot": "B", "allow": {"mcp__x__create_doc"}})
        assert bot_policy_exec_gate("mcp__x__create_doc", {}, ctx2) is None


class TestChainWiring:
    """四条接线源码结构守卫（哪条断了哪条红）:
    spawn 并 disallowed_mcp / 建门 / 传门 → run_react 落 ctx → tool_executor 执行层门
    → bots 侧 mcp 名单单一来源。"""

    def test_spawn_merges_bot_mcp_disallowed(self):
        src = _src("core/multi_agent_v2/agents/subagent/spawn.py")
        assert re.search(
            r"bot_context.*\)\.get\(\"disallowed_mcp\"\)[\s\S]{0,200}?disallowed = sorted\(",
            src, re.M,
        ), "spawn.task 未把 bot_context['disallowed_mcp'] 并入 disallowed 通道"

    def test_spawn_builds_gate_only_for_permission_ask(self):
        src = _src("core/multi_agent_v2/agents/subagent/spawn.py")
        assert re.search(
            r"permission\"?\)\.strip\(\)\.lower\(\)\s*==\s*\"ask\"|permission.{0,30}==\s*[\"']ask[\"']",
            src,
        ), "spawn.task 未按 permission==ask 判定是否建门"
        assert "normalize_bot_allowlist" in src, "spawn 未用 normalize_bot_allowlist 归一放行集"
        assert re.search(r"bot_policy_gate\s*=\s*None", src), "spawn 未初始化 _bot_policy_gate"
        assert re.search(r"bot_policy_gate=_bot_policy_gate", src), "spawn 未把门传给 run_react_guarded"

    def test_run_react_plumbs_gate_to_ctx(self):
        sig = inspect.signature(_import_run_react())
        assert "bot_policy_gate" in sig.parameters, "run_react 签名缺 bot_policy_gate 参数"
        src = _src("core/multi_agent_v2/agents/react_core.py")
        assert re.search(r"ctx\.bot_policy_gate\s*=\s*bot_policy_gate", src), "run_react 未把门落到 ctx"

    def test_tool_executor_hooks_gate(self):
        src = _src("core/multi_agent_v2/agents/tool_executor.py")
        assert "bot_policy_exec_gate" in src, "tool_executor 未接 bot_policy_exec_gate"
        assert re.search(r"bot_policy_denied[\"']\s*:\s*True", src), "拒绝返回缺 bot_policy_denied 机器标记"
        assert re.search(r"getattr\(ctx, \"bot_policy_gate\", None\)", src), "门未读 ctx.bot_policy_gate"

    def test_bots_handoff_computes_mcp_disallowed_single_source(self):
        src = _src("api/routes/bots.py")
        assert re.search(
            r"from api\.routes\.session_adapter import _bot_mcp_disallowed", src,
        ), "bots 侧 mcp 名单未复用 session_adapter._bot_mcp_disallowed 单一来源"
        assert re.search(r"bot_context\[\"disallowed_mcp\"\]\s*=", src), "mcp 名单未塞进 bot_context"


def _import_run_react():
    from core.multi_agent_v2.agents import react_core
    return react_core.run_react
