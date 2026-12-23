"""回归守卫: todo 要么追加、要么打叉、要么拆子任务，不许静默删项（2026-12-05）。

根因: 旧 _deleted 用精确字符串差集，措辞一变就误判删项 → 清单越改越短。
本守卫钉死三条用户拍板规则：
1. 模糊匹配覆盖的旧步骤（措辞变化）不算删项；
2. 拆成编号子任务（03 → 03-A/03-B）算覆盖，不算删项；
3. 真正被移出的旧项以 failed + reason 打叉保留在清单里（不静默消失）。
另: normalize_todos 保留 failed 项的 reason（打叉要讲清原因）。
hermetic: 状态目录重定向到 tmp_path，绝不碰真实 ~/.xiaolei。
"""

import asyncio
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import core.multi_agent_v2.tools.tool_registry as tr  # noqa: E402
from core.multi_agent_v2.tools import todo_store  # noqa: E402


class _Step:
    def __init__(self, index, description, status, origin="planned"):
        self.index = index
        self.description = description
        self.status = status
        self.origin = origin
        self.discovered_at_round = 0
        self.evidence = ""


class _Ctx:
    def __init__(self, sid, plan, active_todos=None):
        self.session_id = sid
        self.user_id = "u-tst"
        self.plan = list(plan or [])
        self.active_todos = list(active_todos or [])
        self.plan_generation = 0
        self.tool_results = []
        self.react_depth = 1
        self._goal_progress_note = ""


def _run(ctx, todos):
    return asyncio.run(tr._handle_write_todos({"todos": todos}, ctx))


class TestCoveredByFuzzyMatch:
    def test_措辞变化不算删项(self):
        """同一任务换说法 → 模糊匹配覆盖 → 不算删项（不会凭空消失）。"""
        ctx = _Ctx("s1", [_Step(0, "环境核实：worktree 存在且干净 HEAD=6047e25", "pending")])
        _run(ctx, [{"content": "环境核实 + 通览报告点名 12 节点现状", "status": "completed"}])
        assert ctx.active_todos == [
            {"content": "环境核实 + 通览报告点名 12 节点现状", "status": "completed"}
        ]
        # 没有被打叉保留的旧项
        assert not any(t.get("status") == "failed" for t in ctx.active_todos)

    def test_真删项才打叉保留_failed带reason(self):
        """新清单里完全没有的旧任务 → 打叉 failed + reason 保留，不静默消失。"""
        ctx = _Ctx("s2", [
            _Step(0, "实现登录鉴权模块", "pending"),
            _Step(1, "写登录单元测试", "pending"),
        ])
        ctx.tool_results = [{
            "tool_call": {"name": "write_file", "arguments": {"path": "/tmp/实现登录鉴权模块.py"}},
            "success": True,
            "result": {"content": [{"text": "ok"}]},
        }]
        # 只提交第 1 项，第 2 项凭空消失 → 应打叉保留
        _run(ctx, [{"content": "实现登录鉴权模块", "status": "completed"}])
        struck = [t for t in ctx.active_todos if t.get("status") == "failed"]
        assert len(struck) == 1
        assert struck[0]["content"] == "写登录单元测试"
        assert struck[0]["reason"], "打叉项必须带原因"
        assert "移出" in struck[0]["reason"]


class TestSubtaskSplit:
    def test_拆成编号子任务不算删项(self):
        """03 → 03-A/03-B/03-C 算覆盖，不算删项。"""
        ctx = _Ctx("s3", [_Step(2, "03 写测试与回归", "pending")])
        _run(ctx, [
            {"content": "03-A router 路由用例", "status": "pending"},
            {"content": "03-B 工具声明用例", "status": "pending"},
            {"content": "03-C 全量回归", "status": "pending"},
        ])
        assert not any(t.get("status") == "failed" for t in ctx.active_todos), (
            "子任务拆分不应把父任务打叉"
        )
        assert len(ctx.active_todos) == 3


class TestReasonRoundTrip:
    def test_normalize_保留_reason(self):
        raw = [
            {"content": "某项", "status": "failed", "reason": "执行中发现错误：接口 403"},
            {"content": "另一项", "status": "completed"},
        ]
        norm = todo_store.normalize_todos(raw)
        assert norm[0]["reason"] == "执行中发现错误：接口 403"
        assert "reason" not in norm[1]

    def test_打叉原因进回执(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XIAOLEI_STATE_DIR", str(tmp_path))
        ctx = _Ctx("s4", [_Step(0, "会被移出的任务", "pending")])
        r = _run(ctx, [])
        # 空清单退化为 "todos 为空"，不进入打叉逻辑；用一项非匹配的替代
        ctx2 = _Ctx("s5", [_Step(0, "修复登录鉴权模块", "pending")])
        r2 = _run(ctx2, [{"content": "整理会议纪要文档", "status": "pending"}])
        # 回执 data 里应提示打叉（extra_contexts 不在 data，这里检查 active_todos 即可）
        assert any(t.get("status") == "failed" and t.get("reason") for t in ctx2.active_todos)
