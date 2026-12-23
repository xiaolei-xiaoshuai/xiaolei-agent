"""回归守卫: P2-B 计划修订账本 + 归档 + 版本锚 (2026-12-05)。

A级（补全/小修）: write_todos 新增 discovered 步 → ledger kind="plan_revision" level="A",
  plan_generation 不变，无归档文件
B级（变更/大修）: 删项 / 把 done 改 failed → plan_generation +1，归档 <sid>.v<old>.json，
  ledger level="B" 带 reason
纯状态推进 (pending→done): 不产生 plan_revision 条目，plan_generation 不变
归档读回/列出版本/latest_generation
跨轮恢复: _restore_todos_on_run_start 从 archives 恢复 plan_generation (取 max)
hermetic: 全部落 XIAOLEI_STATE_DIR，绝不碰真实 ~/.xiaolei
A+B 同轮 → B 级为准
best-effort: 非法 sid / 目录不可写 → 不抛，write_todos 正常返回
"""

import asyncio
import json
import os
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import core.multi_agent_v2.tools.tool_registry as tr  # noqa: E402
from core.multi_agent_v2.tools.tool_result import is_ok  # noqa: E402
from core.multi_agent_v2.tools import plan_revision_store as prs  # noqa: E402

_STEP_IDX = 0


class _Step:
    """最小 PlanStep 替身：属性与 middleware.PlanStep 对齐（description/status/index/origin）。"""

    def __init__(self, index, description, status, origin="planned", discovered_at_round=0,
                 evidence=""):
        self.index = index
        self.description = description
        self.status = status
        self.origin = origin
        self.discovered_at_round = discovered_at_round
        self.evidence = evidence


class _Ctx:
    def __init__(self, sid, user_id, plan=None, active_todos=None, plan_generation=0,
                 tool_results=None, react_depth=0):
        self.session_id = sid
        self.user_id = user_id
        self.plan = list(plan or [])
        self.active_todos = list(active_todos or [])
        self.plan_generation = plan_generation
        self.tool_results = list(tool_results or [])
        self.react_depth = react_depth
        self._goal_progress_note = ""


def _run_wt(ctx, todos):
    return asyncio.run(tr._handle_write_todos({"todos": todos}, ctx))


def _hermetic(monkeypatch, tmp_path, sid="s-p2b", user_id="u-p2b"):
    """把状态目录重定向到 tmp_path（含 ledger HISTORY_ROOT），返回 ctx 替身。"""
    monkeypatch.setenv("XIAOLEI_STATE_DIR", str(tmp_path))
    import core.memory.conversation_ledger as cl  # noqa: WPS433
    cl.HISTORY_ROOT = tmp_path / "history"
    # 清去账本去重窗口，避免跨测试内容相同被吞
    cl._recent_writes.clear()
    return _Ctx(sid, user_id)


def _ledger_plan_revisions(cl, user_id):
    """读回该 user 的全部 plan_revision 账本条目。"""
    out = []
    d = cl.HISTORY_ROOT / cl._safe_user_id(user_id)
    if not d.exists():
        return out
    for fp in sorted(d.glob("*.jsonl")):
        with open(fp, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    e = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if e.get("kind") == "plan_revision":
                    out.append(e)
    return out


# ── A级：补全（新增 discovered 步）──────────────────────────────────────────

class TestA级补全:
    def test_新增_discovered_步_留痕_A级_版本不变_无归档(self, tmp_path, monkeypatch):
        cl = __import__("core.memory.conversation_ledger", fromlist=["x"])
        ctx = _hermetic(monkeypatch, tmp_path)
        ctx.plan = [_Step(0, "写代码", "pending")]
        ctx.tool_results = [{
            "tool_call": {"name": "write_file", "arguments": {"path": "/tmp/写代码.py"}},
            "success": True,
            "result": {"content": [{"text": "ok"}]},
        }]
        r = _run_wt(ctx, [
            {"content": "写代码", "status": "completed"},
            {"content": "新发现的排查任务", "status": "pending"},
        ])
        assert is_ok(r)
        # 版本号不升（A级）
        assert ctx.plan_generation == 0
        # 无归档文件
        assert prs.list_plan_revisions(ctx.session_id) == []
        assert prs.latest_generation(ctx.session_id) == 0
        # ledger 有 level="A" 条目
        import core.memory.conversation_ledger as cl2
        cl2.HISTORY_ROOT = cl.HISTORY_ROOT
        entries = _ledger_plan_revisions(cl2, ctx.user_id)
        assert len(entries) == 1, f"期望 1 条 plan_revision，实得 {len(entries)}: {entries}"
        e = entries[0]
        assert e["meta"]["level"] == "A"
        assert "新发现的排查任务" in str(e["meta"].get("added", ""))

    def test_纯状态推进_无_plan_revision_条目(self, tmp_path, monkeypatch):
        cl = __import__("core.memory.conversation_ledger", fromlist=["x"])
        ctx = _hermetic(monkeypatch, tmp_path)
        ctx.plan = [_Step(0, "写代码", "pending")]
        ctx.tool_results = [{
            "tool_call": {"name": "write_file", "arguments": {"path": "/tmp/写代码.py"}},
            "success": True,
            "result": {"content": [{"text": "ok"}]},
        }]
        r = _run_wt(ctx, [{"content": "写代码", "status": "completed"}])
        assert is_ok(r)
        assert ctx.plan_generation == 0
        assert prs.latest_generation(ctx.session_id) == 0
        import core.memory.conversation_ledger as cl2
        cl2.HISTORY_ROOT = cl.HISTORY_ROOT
        assert _ledger_plan_revisions(cl2, ctx.user_id) == []


# ── B级：变更（删项 / 推翻 done）────────────────────────────────────────────

class TestB级变更:
    def test_删项_版本加1_归档_v0_留痕_B级(self, tmp_path, monkeypatch):
        cl = __import__("core.memory.conversation_ledger", fromlist=["x"])
        ctx = _hermetic(monkeypatch, tmp_path)
        ctx.plan = [_Step(0, "写代码", "pending"), _Step(1, "写文档", "done")]
        ctx.tool_results = [{
            "tool_call": {"name": "write_file", "arguments": {"path": "/tmp/写代码.py"}},
            "success": True,
            "result": {"content": [{"text": "ok"}]},
        }]
        # 本次只传 "写代码"，"写文档" 未出现 → 删项
        r = _run_wt(ctx, [{"content": "写代码", "status": "completed"}])
        assert is_ok(r)
        assert ctx.plan_generation == 1, f"期望 plan_generation=1, 实得 {ctx.plan_generation}"
        revs = prs.list_plan_revisions(ctx.session_id)
        assert len(revs) == 1 and revs[0][0] == 0, f"期望归档 v0, 实得 {revs}"
        snap = prs.load_plan_revision(ctx.session_id, 0)
        assert snap is not None
        assert snap["generation"] == 0
        assert "写文档" in str(snap.get("plan_steps", []))
        import core.memory.conversation_ledger as cl2
        cl2.HISTORY_ROOT = cl.HISTORY_ROOT
        entries = _ledger_plan_revisions(cl2, ctx.user_id)
        assert len(entries) == 1
        assert entries[0]["meta"]["level"] == "B"
        assert entries[0]["meta"]["generation"] == 1
        assert "删项" in entries[0]["meta"]["reason"]
        assert "写文档" in entries[0]["meta"].get("removed", [])

    def test_done_改_failed_推翻_版本加1_归档(self, tmp_path, monkeypatch):
        cl = __import__("core.memory.conversation_ledger", fromlist=["x"])
        ctx = _hermetic(monkeypatch, tmp_path)
        ctx.plan = [_Step(0, "写代码", "done")]
        r = _run_wt(ctx, [{"content": "写代码", "status": "failed"}])
        assert is_ok(r)
        assert ctx.plan_generation == 1
        assert prs.list_plan_revisions(ctx.session_id) == [(0, prs._plan_path(ctx.session_id, 0))]
        import core.memory.conversation_ledger as cl2
        cl2.HISTORY_ROOT = cl.HISTORY_ROOT
        entries = _ledger_plan_revisions(cl2, ctx.user_id)
        assert len(entries) == 1
        assert entries[0]["meta"]["level"] == "B"
        assert "撤销done" in entries[0]["meta"]["reason"] or "done" in entries[0]["meta"]["reason"]
        assert "写代码" in entries[0]["meta"].get("reverted", [])

    def test_A_plus_B_同轮_B级为准(self, tmp_path, monkeypatch):
        cl = __import__("core.memory.conversation_ledger", fromlist=["x"])
        ctx = _hermetic(monkeypatch, tmp_path)
        ctx.plan = [_Step(0, "写代码", "done"), _Step(1, "旧步骤", "pending")]
        # 同时：新增 discovered 步 + 把 done 改 failed + 删掉 "旧步骤" → B 级为准
        r = _run_wt(ctx, [
            {"content": "写代码", "status": "failed"},
            {"content": "新发现的任务", "status": "pending"},
        ])
        assert is_ok(r)
        assert ctx.plan_generation == 1  # B 级升版，不是保持 0
        revs = prs.list_plan_revisions(ctx.session_id)
        assert len(revs) == 1 and revs[0][0] == 0
        import core.memory.conversation_ledger as cl2
        cl2.HISTORY_ROOT = cl.HISTORY_ROOT
        entries = _ledger_plan_revisions(cl2, ctx.user_id)
        assert len(entries) == 1
        assert entries[0]["meta"]["level"] == "B"
        # B 级 meta 里也应带 added 信息
        assert "新发现的任务" in str(entries[0]["meta"].get("added", ""))


# ── 归档读取 / 列出版本 / latest_generation ─────────────────────────────────

class Test归档读取:
    def test_load_plan_revision_能读回_plan_active_todos_reason(self, tmp_path, monkeypatch):
        cl = __import__("core.memory.conversation_ledger", fromlist=["x"])
        ctx = _hermetic(monkeypatch, tmp_path)
        ctx.plan = [_Step(0, "写代码", "done")]
        ctx.active_todos = [{"content": "写代码", "status": "done"}]
        _run_wt(ctx, [{"content": "写代码", "status": "failed"}])
        snap = prs.load_plan_revision(ctx.session_id, 0)
        assert snap is not None
        assert snap["sid"] == ctx.session_id
        assert snap["generation"] == 0
        assert "reason" in snap and snap["reason"]
        assert len(snap["plan_steps"]) == 1
        assert snap["plan_steps"][0]["description"] == "写代码"
        assert len(snap["active_todos"]) == 1

    def test_list_plan_revisions_按_gen_升序(self, tmp_path, monkeypatch):
        cl = __import__("core.memory.conversation_ledger", fromlist=["x"])
        ctx = _hermetic(monkeypatch, tmp_path)
        # 两次 B 级修订 → gen 0 与 gen 1 归档
        ctx.plan = [_Step(0, "步骤A", "done")]
        _run_wt(ctx, [{"content": "步骤A", "status": "failed"}])
        assert ctx.plan_generation == 1
        ctx.plan = [_Step(0, "步骤A", "failed"), _Step(1, "步骤B", "pending")]
        _run_wt(ctx, [{"content": "步骤A", "status": "failed"}])  # 删 "步骤B"
        assert ctx.plan_generation == 2
        revs = prs.list_plan_revisions(ctx.session_id)
        assert [g for g, _ in revs] == [0, 1]
        assert all(p.endswith(".json") for _, p in revs)

    def test_latest_generation_无归档即_0_有归档即_最大(self, tmp_path, monkeypatch):
        cl = __import__("core.memory.conversation_ledger", fromlist=["x"])
        ctx = _hermetic(monkeypatch, tmp_path)
        assert prs.latest_generation(ctx.session_id) == 0
        ctx.plan = [_Step(0, "步骤A", "done")]
        _run_wt(ctx, [{"content": "步骤A", "status": "failed"}])
        assert prs.latest_generation(ctx.session_id) == 0  # 归档的是 v0，最新 gen 已是 1，但存档最大文件 gen 为 0
        # 注意：archive 写的是「修订前的旧 gen」，所以首次修订存档 v0；latest_generation 反映存档文件最大 gen


# ── 跨轮恢复 plan_generation ────────────────────────────────────────────────

class Test跨轮恢复:
    def test_restore_todos_on_run_start_从_archives_取_max(self, tmp_path, monkeypatch):
        cl = __import__("core.memory.conversation_ledger", fromlist=["x"])
        from core.multi_agent_v2.agents.react_core import _restore_todos_on_run_start
        ctx = _hermetic(monkeypatch, tmp_path, sid="s-restore")
        ctx.active_todos = None  # 触发恢复分支
        ctx.plan_generation = 0
        # 先人为制造两个存档（gen 0、gen 2，中间缺 gen 1 模拟历史）
        prs.archive_plan_revision("s-restore", 0, [], [], "旧存档0")
        prs.archive_plan_revision("s-restore", 2, [], [], "旧存档2")
        assert prs.latest_generation("s-restore") == 2
        _restore_todos_on_run_start(ctx)
        assert ctx.plan_generation == 2, f"期望恢复为 2，实得 {ctx.plan_generation}"


# ── hermetic / 边界 ─────────────────────────────────────────────────────────

class TestHermetic与边界:
    def test_非法_sid_不抛_写_todos正常(self, tmp_path, monkeypatch):
        cl = __import__("core.memory.conversation_ledger", fromlist=["x"])
        ctx = _Ctx("../evil", "u-x")  # 非法 sid
        ctx.tool_results = [{
            "tool_call": {"name": "write_file", "arguments": {"path": "/tmp/写代码.py"}},
            "success": True,
            "result": {"content": [{"text": "ok"}]},
        }]
        r = _run_wt(ctx, [{"content": "写代码", "status": "completed"}])
        assert is_ok(r)
        # 真实 ~/.xiaolei 应无写入：XIAOLEI_STATE_DIR 已指向 tmp_path，且 plan_revision_store
        # 对非法 sid 拒绝归档，ledger 被 patch 到 tmp_path

    def test_不写真实_家目录(self, tmp_path, monkeypatch):
        """XIAOLEI_STATE_DIR 重定向后，计划归档与 ledger 皆落 tmp_path。"""
        monkeypatch.setenv("XIAOLEI_STATE_DIR", str(tmp_path))
        import core.memory.conversation_ledger as cl
        cl.HISTORY_ROOT = tmp_path / "history"
        cl._recent_writes.clear()
        ctx = _Ctx("s-hermetic", "u-hermetic")
        ctx.plan = [_Step(0, "步骤A", "done")]
        _run_wt(ctx, [{"content": "步骤A", "status": "failed"}])
        # 归档文件必须在 tmp_path/plans 下，不在 ~/.xiaolei
        plans_dir = tmp_path / "plans"
        assert plans_dir.exists()
        assert any(plans_dir.iterdir())
        # 确认没碰真实家目录 ~/.xiaolei/plans
        real = Path(os.path.expanduser("~/.xiaolei/plans"))
        if real.exists():
            # 若恰好存在（环境残留），断言我们写的 sid 的归档不在其中
            real_sid = real / "s-hermetic.v0.json"
            assert not real_sid.exists()
