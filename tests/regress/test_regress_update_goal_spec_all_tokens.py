"""回归守卫: update_goal 规格对账门扩展到所有 spec token (2026-12-04 P2)。

来源: 做/质检失衡与规格逃逸 — update_goal(complete) 前置门原只对 `--flag`
类硬 token 生效，反引号代码示例和中文需求 ("支持 X") 漏网 → agent 可
声明完成而交付物里根本没落地规格点。

修法 (tool_registry.py _handle_update_goal):
  - spec_reconcile 的 missing_in_deliverable 做分类：
    · --flag / 中文需求等明确 token → 硬驳回 (直接 err);
    · 反引号代码示例 → 仅在 spec_trim_signal 也命中(有自我合理化措辞) 时
      硬驳回，避免误杀纯示例;
  - 无 spec → NO_SPEC 放行，既有任务零影响。
"""
import asyncio
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import core.multi_agent_v2.tools.tool_registry as tr  # noqa: E402
from core.multi_agent_v2.tools.tool_result import is_ok  # noqa: E402


class _Ctx:
    """最小 ctx 替身：_handle_update_goal 只读 spec_snapshot / final_answer /
    tool_results / _agent_declared_complete。"""

    def __init__(self, spec_items, final_answer, tool_results=None):
        self.spec_snapshot = {"raw": "", "items": spec_items}
        self._agent_declared_complete = False
        self.final_answer = final_answer
        self.tool_results = tool_results or []


def _run_complete(ctx):
    return asyncio.run(tr._handle_update_goal({"action": "complete"}, ctx))


class TestUpdateGoalHardTokens:
    """--flag / 中文需求 缺席 → 硬驳回 complete。"""

    def test_flag_missing_blocked(self, monkeypatch):
        """--dry 在 spec 但交付物没落地 → complete 被驳回。"""
        # 2026-12-07: 门接通 repo_root=os.getcwd() 后, flag 会在 cwd 代码文件里搜旗名
        # （"dry" 在本仓代码里真实存在）→ 测试意图「flag 无处可找」需关掉 flag 搜索。
        import core.multi_agent_v2.agents.spec_evidence as mw
        monkeypatch.setattr(mw, "_flag_implemented", lambda token, repo_root: False)
        ctx = _Ctx(["--dry"], "完成，list/run 已实现。",
                   [{"success": True, "tool_call": {"name": "write_file",
                       "arguments": {"path": "/tmp/x.py", "content": "def run(): pass"}}}])
        r = _run_complete(ctx)
        assert not is_ok(r), "--dry 缺席必须硬驳回"
        assert ctx._agent_declared_complete is False
        assert "--dry" in str(r)

    def test_chinese_requirement_missing_blocked(self):
        """「支持导出 PDF」在 spec 但交付物没提 → 硬驳回。"""
        ctx = _Ctx(["支持导出 PDF"], "完成，list/run 已实现。",
                   [{"success": True, "tool_call": {"name": "write_file",
                       "arguments": {"path": "/tmp/x.py", "content": "def run(): pass"}}}])
        r = _run_complete(ctx)
        assert not is_ok(r), "中文需求缺席必须硬驳回"
        assert ctx._agent_declared_complete is False

    def test_all_present_not_blocked(self):
        """所有 spec token 都落地 → 不阻断。"""
        ctx = _Ctx(["--dry", "支持导出 PDF"], "完成，--dry 只打印不执行，已支持导出 PDF。",
                   [{"success": True, "tool_call": {"name": "write_file",
                       "arguments": {"path": "/tmp/x.py", "content": "def run(): pass"}}}])
        r = _run_complete(ctx)
        assert is_ok(r), "token 全落地不应阻断 complete"
        assert ctx._agent_declared_complete is True

    def test_no_spec_no_block(self):
        """无 spec → NO_SPEC 放行。"""
        ctx = _Ctx([], "完成了。")
        r = _run_complete(ctx)
        assert is_ok(r)


class TestUpdateGoalSoftTokens:
    """反引号代码示例：仅在 spec_trim_signal 也命中时硬驳回。"""

    def _make_ctx(self, spec_items, answer, content_with_example=True):
        content = ("def run(name):\n    `run <name> --dry` 只打印不执行\n"
                   if content_with_example else
                   "def run(name):\n    subprocess.run([name])\n")
        return _Ctx(spec_items, answer,
                    [{"success": True, "tool_call": {"name": "write_file",
                        "arguments": {"path": "/tmp/x.py", "content": content}}}])

    def test_example_present_not_blocked(self):
        """反引号示例落地，且无自我合理化 → 不阻断。"""
        ctx = self._make_ctx(["`run <name> --dry`"], "完成了。",
                             content_with_example=True)
        r = _run_complete(ctx)
        assert is_ok(r), "示例落地且无合理化不应阻断"
        assert ctx._agent_declared_complete is True

    def test_example_missing_no_trim_not_blocked(self):
        """示例缺席但交付物无自我合理化措辞 → 不误杀 (软 token 不单独硬驳)。"""
        ctx = _Ctx(["`run <name> --dry`"], "实现了 run 子命令。",
                   [{"success": True, "tool_call": {"name": "write_file",
                       "arguments": {"path": "/tmp/x.py",
                                       "content": "def run(name): pass"}}}])
        r = _run_complete(ctx)
        assert is_ok(r), "示例缺席 + 无合理化 → 软 token 不单独硬驳"

    def test_example_missing_with_trim_blocked(self):
        """示例缺席 + 交付物自我合理化 ("先基础版/以后迭代") → 硬驳回。"""
        ctx = _Ctx(["`run <name> --dry`"],
                   "设计：先出基础版再迭代，仅 list/run 为最小核心，--dry 放以后。",
                   [{"success": True, "tool_call": {"name": "write_file",
                       "arguments": {"path": "/tmp/x.py",
                                       "content": "def run(name): pass"}}}])
        r = _run_complete(ctx)
        assert not is_ok(r), "示例缺席 + 自我合理化必须硬驳回"
        assert ctx._agent_declared_complete is False

    def test_mixed_hard_and_soft(self, monkeypatch):
        """硬 token 缺席优先硬驳回，软 token 不再被检查。"""
        # 2026-12-07: 同 test_flag_missing_blocked —— repo_root 接通后关掉 flag 搜索
        import core.multi_agent_v2.agents.spec_evidence as mw
        monkeypatch.setattr(mw, "_flag_implemented", lambda token, repo_root: False)
        ctx = _Ctx(["--dry", "`run <name> --dry`"], "完成了。",
                   [{"success": True, "tool_call": {"name": "write_file",
                       "arguments": {"path": "/tmp/x.py", "content": "def run(): pass"}}}])
        r = _run_complete(ctx)
        assert not is_ok(r), "硬 token --dry 缺席必须先硬驳回"
        assert ctx._agent_declared_complete is False
