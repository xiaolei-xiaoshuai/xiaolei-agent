"""回归守卫: 子代理**成功**路径也要带 did_read/did_write（2026-10-30 实跑根因）。

根因（f61afd533c44 真跑，百度热搜报告补全任务）:
  - 子代理实际 read_file×4 + edit_file×2 全部成功, 文件 89 行 → 113 行;
  - `subagent_sessions/f61afd533c44.json` 的 `metadata.files_touched_split`
    明明有 did_read/did_write 各 1 条;
  - 但主代理收到的返回 dict 是 `did_read: [] / did_write: []`,
    `handoff.known` 还给出一句**错误结论**:
    「无任何读/写记录(止于 state=completed), 没有可交接的实质结论。」

根因定位:
  spawn.py `spawn_subagent` 的 return dict 只有
  `"partial": session.metadata.get("partial")` —— 而 `partial` 只在
  失败/idle/suspended 路径被赋值（`_merged_partial is not None` 分支）。
  成功路径 → partial=None → task() 里 `_did_read/_did_write` 恒为 []。

修法:
  1. 新增纯函数 `_resolve_handoff_files(result, session_metadata)` 做单一来源:
     result 顶层字段 > partial > session.metadata.files_touched_split > 扁平 files_touched。
  2. `spawn_subagent` return dict 加 did_read/did_write/files_touched_split。
  3. `task()` 的 `_did_read/_did_write` 改走该函数。

守卫 (TDD 先红后绿):
  1. 纯函数: 成功路径 (partial=None) 从 session_metadata 取到读/写清单。
  2. 纯函数: 失败路径 partial 优先（不因 metadata 有空值而丢）。
  3. 纯函数: 只有扁平 files_touched 时, 归入 did_read（保守, 不谎称写过）。
  4. 纯函数: 全空 → 两个空列表（诚实回落, 不抛）。
  5. 接线: spawn_subagent return dict 含 did_read/did_write 键。
  6. 接线: task() 用 _resolve_handoff_files, 不再直接读 partial。
  7. 端到端形状: 机械兜底 known 不再出现「无任何读/写记录」当读/写非空时。
"""
from __future__ import annotations

import inspect


class TestResolveHandoffFiles:
    """纯函数行为 —— 四种输入形状。"""

    def test_success_path_reads_session_metadata(self):
        """成功路径 partial=None → 从 session.metadata.files_touched_split 取。"""
        from core.multi_agent_v2.agents.subagent.spawn import _resolve_handoff_files

        result = {"success": True, "partial": None, "state": "completed"}
        md = {
            "files_touched": ["/tmp/report.html"],
            "files_touched_split": {
                "did_read": ["/tmp/report.html"],
                "did_write": ["/tmp/report.html"],
            },
        }
        dr, dw = _resolve_handoff_files(result, md)
        assert dr == ["/tmp/report.html"], f"成功路径 did_read 丢了: {dr!r}"
        assert dw == ["/tmp/report.html"], f"成功路径 did_write 丢了: {dw!r}"

    def test_failure_path_partial_wins(self):
        """失败路径 partial 里的清单优先（metadata 可能已过期/被压缩擦掉）。"""
        from core.multi_agent_v2.agents.subagent.spawn import _resolve_handoff_files

        result = {
            "success": False,
            "partial": {"did_read": ["/tmp/from_partial.py"], "did_write": []},
        }
        md = {"files_touched_split": {"did_read": ["/tmp/stale.py"], "did_write": ["/tmp/stale.py"]}}
        dr, dw = _resolve_handoff_files(result, md)
        assert dr == ["/tmp/from_partial.py"], f"partial 未优先: {dr!r}"
        assert dw == [], f"partial 的空 did_write 应保留 (不回落 stale): {dw!r}"

    def test_flat_files_touched_goes_to_did_read(self):
        """老数据只有扁平 files_touched → 归 did_read（保守: 不谎称写过）。"""
        from core.multi_agent_v2.agents.subagent.spawn import _resolve_handoff_files

        result = {"success": True, "partial": None}
        md = {"files_touched": ["/tmp/a.py", "/tmp/b.py"]}
        dr, dw = _resolve_handoff_files(result, md)
        assert dr == ["/tmp/a.py", "/tmp/b.py"], f"扁平清单未回落 did_read: {dr!r}"
        assert dw == [], f"扁平清单不得被当成 did_write: {dw!r}"

    def test_all_empty_is_honest(self):
        """全空 → 两个空列表, 不抛。"""
        from core.multi_agent_v2.agents.subagent.spawn import _resolve_handoff_files

        dr, dw = _resolve_handoff_files({"success": True}, {})
        assert dr == [] and dw == [], f"全空应诚实回落: {dr!r} {dw!r}"

    def test_tolerates_garbage(self):
        """坏输入（None/非 dict/非 str 元素）不得抛。"""
        from core.multi_agent_v2.agents.subagent.spawn import _resolve_handoff_files

        dr, dw = _resolve_handoff_files(None, None)
        assert dr == [] and dw == []
        dr, dw = _resolve_handoff_files(
            {"partial": {"did_read": ["  ", None, "/tmp/x.py"]}},
            {"files_touched_split": {"did_read": "notalist"}},
        )
        assert "/tmp/x.py" in dr, f"应过滤空白并保留有效路径: {dr!r}"


class TestWiring:
    """接线断言 —— 保证修的是生产路径, 不是只有纯函数好看。"""

    def test_spawn_subagent_returns_did_fields(self):
        """spawn_subagent 的 return dict 必须带 did_read/did_write。"""
        from core.multi_agent_v2.agents.subagent import spawn

        src = inspect.getsource(spawn.spawn_subagent)
        # return dict 段（函数末尾）必须含这两个键
        assert '"did_read"' in src, "spawn_subagent 没把 did_read 放进返回 dict"
        assert '"did_write"' in src, "spawn_subagent 没把 did_write 放进返回 dict"

    def test_task_uses_resolver_not_partial_only(self):
        """task() 必须走 _resolve_handoff_files, 不能只读 partial。"""
        from core.multi_agent_v2.agents.subagent import spawn

        src = inspect.getsource(spawn.task)
        assert "_resolve_handoff_files" in src, (
            "task() 仍只从 _partial 取读/写清单 —— 成功路径必然为空"
        )

    def test_resolver_is_public_in_module(self):
        from core.multi_agent_v2.agents.subagent import spawn

        assert hasattr(spawn, "_resolve_handoff_files")


class TestMechanicalHandoffNotLying:
    """机械兜底不得在已知读/写非空时声称「无任何读/写记录」。"""

    def test_known_not_empty_claim_when_files_present(self):
        from core.multi_agent_v2.agents.subagent.spawn import _mechanical_handoff_v2

        h = _mechanical_handoff_v2(
            "completed", "f61afd533c44",
            ["/tmp/report.html"], ["/tmp/report.html"],
            "补完 HTML 报告", "",
        )
        known = " ".join(h.get("known") or [])
        assert "无任何读/写记录" not in known, f"读/写非空却声称无记录: {known!r}"
        assert "report.html" in known, f"known 应点名产出文件: {known!r}"
