"""回归守卫: orchestrate 依赖边入账本 → DAG 面板可画边 (2026-10-24)。

事故链: 账本 tool 行旧提取只认 command/path/url/query/file_path/pattern 六个
通用键 → orchestrate 的 tasks (含 depends_on) 一律落空 → api/extensions.
list_orchestrate 拿到空 tool_args → edges 恒 [] → 前端面板永远单列铺、画不出
依赖边。修: react_core._orchestrate_ledger_args 生成紧凑 `tasks=<id><-<deps>;`
摘要入账本; extensions._parse_orch_edges 从 tool_args 真重建边。

本守卫锁两端: ① 提取格式 (含 JSON 二次编码容错); ② 解析闭环 (roundtrip +
截断残段容忍)。
"""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from core.multi_agent_v2.agents.react_core import _orchestrate_ledger_args
from api.extensions import _parse_orch_edges


class TestOrchestrateLedgerArgs(unittest.TestCase):
    def test_compact_format_with_deps(self):
        tasks = [
            {"id": "arch", "description": "x"},
            {"id": "impl", "depends_on": ["arch"]},
            {"id": "test", "depends_on": ["impl", "arch"]},
        ]
        self.assertEqual(
            _orchestrate_ledger_args({"tasks": tasks}),
            "tasks=arch;impl<-arch;test<-impl,arch",
        )

    def test_json_double_encoded_tasks(self):
        """模型把 tasks 传成 JSON 字符串 (tool_registry 自动还原前的形态) 也容忍"""
        tasks = [{"id": "a"}, {"id": "b", "depends_on": ["a"]}]
        got = _orchestrate_ledger_args({"tasks": json.dumps(tasks)})
        self.assertEqual(got, "tasks=a;b<-a")

    def test_empty_and_nonlist(self):
        self.assertEqual(_orchestrate_ledger_args({"tasks": []}), "")
        self.assertEqual(_orchestrate_ledger_args({"tasks": "not-json["}), "")
        self.assertEqual(_orchestrate_ledger_args({}), "")

    def test_roundtrip_to_edges(self):
        """提取 → 解析闭环: 边方向 to 依赖 from"""
        args = _orchestrate_ledger_args({
            "tasks": [
                {"id": "a"},
                {"id": "b", "depends_on": ["a"]},
                {"id": "c", "depends_on": ["a", "b"]},
            ]
        })
        edges = _parse_orch_edges(args)
        self.assertEqual(
            sorted((e["from"], e["to"]) for e in edges),
            [("a", "b"), ("a", "c"), ("b", "c")],
        )


class TestParseOrchEdges(unittest.TestCase):
    def test_truncated_tail_tolerated(self):
        """200 字封顶截断的残段 (如 'c3<-' 或 'c3<-') 不炸、跳过缺 dep 的段"""
        edges = _parse_orch_edges("tasks=a;b<-a;c3<-")
        self.assertEqual([ (e["from"], e["to"]) for e in edges ], [("a", "b")])

    def test_foreign_tool_args_ignored(self):
        """别的工具 (command=…) 的 tool_args 一律无边"""
        self.assertEqual(_parse_orch_edges("command=ls -la"), [])
        self.assertEqual(_parse_orch_edges(""), [])
        self.assertEqual(_parse_orch_edges(None), [])

    def test_dup_edges_deduped(self):
        edges = _parse_orch_edges("tasks=a;b<-a;b<-a")
        self.assertEqual(len(edges), 1)




class TestTaskBodySummaryCap(unittest.TestCase):
    """节点详情展开 (2026-10-24): _summarize_task_body 上限 4000 + 截断带 …"""

    def _body(self, text: str) -> str:
        import re

        m = re.search(r'<task id="x" state="completed">', text)
        assert m
        from api.extensions import _summarize_task_body

        return _summarize_task_body(text, m)

    def test_short_body_verbatim(self):
        self.assertEqual(self._body('<task id="x" state="completed">短文</task>'), "短文</task>")

    def test_long_body_truncated_with_mark(self):
        out = self._body('<task id="x" state="completed">' + "a" * 5000 + "</task>")
        self.assertEqual(len(out), 4001)  # 4000 + "…"
        self.assertTrue(out.endswith("…"))

    def test_at_cap_not_truncated(self):
        out = self._body('<task id="x" state="completed">' + "b" * 4000)
        self.assertEqual(len(out), 4000)
        self.assertFalse(out.endswith("…"))



class TestGetOrchestrateRun(unittest.TestCase):
    """per-run 全文端点 (2026-10-24 节点详情「查看全文」): 命中 / ts 容错 / session 失配 / ts 失配 / 50000 上限。"""

    TS = "2026-10-24T12:00:00"

    def _row(self, **over):
        r = {
            "role": "tool", "tool": "orchestrate", "ts": self.TS, "session_id": "s1",
            "content": '<orchestration-results><task id="A" state="completed">短正文</task></orchestration-results>',
            "tool_args": "tasks=A;B<-A", "tool_success": True, "task": "demo",
        }
        r.update(over)
        return r

    def test_hit_returns_content_verbatim(self):
        import os, tempfile
        import core.memory.conversation_ledger as cl
        from api.extensions import get_orchestrate_run
        old = cl.HISTORY_ROOT
        with tempfile.TemporaryDirectory() as root:
            u = os.path.join(root, "uid1")
            os.makedirs(u)
            with open(os.path.join(u, "2026-10-24.jsonl"), "w", encoding="utf-8") as f:
                f.write(json.dumps(self._row(), ensure_ascii=False) + "\n")
            cl.HISTORY_ROOT = __import__("pathlib").Path(root)
            try:
                out = get_orchestrate_run(self.TS, "s1")
            finally:
                cl.HISTORY_ROOT = old
        self.assertTrue(out["found"])
        self.assertIn('<task id="A" state="completed">短正文</task>', out["content"])
        self.assertTrue(out["success"])
        self.assertFalse(out["truncated_full"])
        self.assertEqual(out["tool_args"], "tasks=A;B<-A")

    def test_ts_only_tolerates_missing_session(self):
        """ts 容错 (2026-10-24): 只给 ts、session_id 留空 → 按 ts 命中（实现 `if ts and …` 空参守卫）。"""
        import os, tempfile
        import core.memory.conversation_ledger as cl
        from api.extensions import get_orchestrate_run
        old = cl.HISTORY_ROOT
        with tempfile.TemporaryDirectory() as root:
            u = os.path.join(root, "uid1")
            os.makedirs(u)
            with open(os.path.join(u, "2026-10-24.jsonl"), "w", encoding="utf-8") as f:
                f.write(json.dumps(self._row(), ensure_ascii=False) + "\n")
            cl.HISTORY_ROOT = __import__("pathlib").Path(root)
            try:
                out = get_orchestrate_run(self.TS, "")
            finally:
                cl.HISTORY_ROOT = old
        self.assertTrue(out["found"])
        self.assertEqual(out["session_id"], "")  # 原样回传空串
        self.assertIn("<task id=", out["content"])

    def test_unknown_ts_not_found(self):
        """ts 不匹配 → found=False + note 指路（不抛异常）。"""
        import os, tempfile
        import core.memory.conversation_ledger as cl
        from api.extensions import get_orchestrate_run
        old = cl.HISTORY_ROOT
        with tempfile.TemporaryDirectory() as root:
            u = os.path.join(root, "uid1")
            os.makedirs(u)
            with open(os.path.join(u, "2026-10-24.jsonl"), "w", encoding="utf-8") as f:
                f.write(json.dumps(self._row(), ensure_ascii=False) + "\n")
            cl.HISTORY_ROOT = __import__("pathlib").Path(root)
            try:
                out = get_orchestrate_run("2000-01-01T00:00:00", "s1")
            finally:
                cl.HISTORY_ROOT = old
        self.assertFalse(out["found"])
        self.assertIn("找不到", out.get("note", ""))

    def test_session_mismatch_not_found(self):
        import os, tempfile
        import core.memory.conversation_ledger as cl
        from api.extensions import get_orchestrate_run
        old = cl.HISTORY_ROOT
        with tempfile.TemporaryDirectory() as root:
            u = os.path.join(root, "uid1")
            os.makedirs(u)
            with open(os.path.join(u, "2026-10-24.jsonl"), "w", encoding="utf-8") as f:
                f.write(json.dumps(self._row(), ensure_ascii=False) + "\n")
            cl.HISTORY_ROOT = __import__("pathlib").Path(root)
            try:
                out = get_orchestrate_run(self.TS, "OTHER")
            finally:
                cl.HISTORY_ROOT = old
        self.assertFalse(out["found"])
        self.assertIn("找不到", out.get("note", ""))

    def test_full_cap_truncates_at_50000(self):
        import os, tempfile
        import core.memory.conversation_ledger as cl
        from api.extensions import get_orchestrate_run
        old = cl.HISTORY_ROOT
        big = "x" * 60_000
        with tempfile.TemporaryDirectory() as root:
            u = os.path.join(root, "uid1")
            os.makedirs(u)
            with open(os.path.join(u, "2026-10-24.jsonl"), "w", encoding="utf-8") as f:
                f.write(json.dumps(self._row(content="<orchestration-results>" + big), ensure_ascii=False) + "\n")
            cl.HISTORY_ROOT = __import__("pathlib").Path(root)
            try:
                out = get_orchestrate_run(self.TS, "s1")
            finally:
                cl.HISTORY_ROOT = old
        self.assertTrue(out["found"])
        self.assertEqual(len(out["content"]), 50_000)
        self.assertTrue(out["truncated_full"])

if __name__ == "__main__":
    unittest.main(verbosity=2)
