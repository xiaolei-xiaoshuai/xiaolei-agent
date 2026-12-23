"""回归守卫: 主代理只读、核实过子代理产物 → 正文即交付物, 不许喊 write_file。

来源: 2026-10-29 07:49 真机 (会话 9c9154f5):
主代理 /task 子代理模式派子代理写 REPORT.md, 子代理写好被「读取完整性」校验门
误判 error, 主代理自己 read_file 三段核实后声明完成。但:
  · `_agent_cannot_write(ctx)` = False (主代理 L3 工具表里有 write_file, 它**有笔**);
  · 主代理 task_progress 里没有 `file_written` 能力 (是子代理写的) →
    `_has_real_deliverable` = False → 门判 `missing_deliverable` → 假横幅【没做】。

修法 (本守卫锁住的两层语义):
  1. `_has_real_deliverable` 放宽: 子代理 `did_write` 的路径经主代理核实后,
     记进 `ctx._verified_deliverable_paths`, 门放行 (路径本身仍在系统临时根 →
     不算, 防 scratch 当交付)。
  2. 续轮门两处 (L5820 长版 goal-round / L5854 短版 P0-3) 对**只读代理**喊
     `write_file` 是死路指令 — 改走单一来源 `_deliverable_chase_line(ctx)`:
     只读 → "正文即交付物, 输出完整结论"; 能写 → 原 write_file 指令一字不变。
"""

import os
import tempfile
from types import SimpleNamespace

from core.multi_agent_v2.agents.react_core import (
    _deliverable_chase_line,
    _has_real_deliverable,
    _record_delegated_deliverable,
)


def _ctx_no_write():
    """模拟只读代理: disallowed_tools 含 write_file。"""
    return SimpleNamespace(
        disallowed_tools=["write_file", "edit_file"],
        _filtered_tools=[],
        tool_defs=[],
    )


def _ctx_with_write():
    """模拟有笔的代理: 工具表含 write_file。"""
    return SimpleNamespace(
        disallowed_tools=None,
        _filtered_tools=[SimpleNamespace(name="write_file"), SimpleNamespace(name="read_file")],
        tool_defs=[],
    )


class _TP:
    """TaskProgress-like 最小桩。"""
    def __init__(self, verified_paths=None):
        self.completed_capabilities = []
        self.verified_deliverable_paths = list(verified_paths or [])


def test_readonly_agent_gets_text_as_deliverable_chase():
    """没笔的代理 → 指挥它输出正文, 不许再喊 write_file。"""
    line = _deliverable_chase_line(_ctx_no_write())
    assert "请立即用 write_file" not in line, "对只读代理仍是死路指令"
    assert "正文" in line, "必须告诉它正文即交付物"
    assert "update_goal" in line, "输出后仍走完成声明"


def test_writable_agent_keeps_write_file_chase():
    """有笔的代理 → 原 write_file 指令一字不变 (不许被顺手放水)。"""
    line = _deliverable_chase_line(_ctx_with_write())
    assert "write_file" in line, "可写代理必须保留 write_file 指令"
    assert "edit_file" in line, "可写代理必须保留 edit_file 提示 (原话)"


def test_delegated_verified_paths_count_as_deliverable():
    """主代理核实过子代理 did_write 的路径 → 算交付物, 门放行。"""
    ctx = SimpleNamespace(
        task_progress=None,
        _verified_deliverable_paths=["/some/project/out/REPORT.md"],
    )
    assert _has_real_deliverable(ctx) is True, "核实过的委派产物必须放行"


def test_delegated_verified_scratch_paths_do_not_count():
    """核实过的委派产物若落在系统临时根, 仍 skip (防 scratch 当交付)。"""
    ctx = SimpleNamespace(
        task_progress=None,
        _verified_deliverable_paths=["/tmp/scratch_out.md"],
    )
    assert _has_real_deliverable(ctx) is False


def test_delegated_read_back_is_recorded():
    """主代理 task 派子代理写 /proj/out/R.md, 然后自己 read_file 回读 → 入账。"""
    ctx = SimpleNamespace(
        task_progress=None,
        tool_results=[
            {"tool_call": {"name": "task", "arguments": {}},
             "result": '<task id="a" state="error"><did_write><did_write>/proj/out/R.md</did_write></did_write></task>'},
            {"tool_call": {"name": "read_file", "arguments": {"path": "/proj/out/R.md"}}, "result": "OK"},
        ],
    )
    _record_delegated_deliverable(ctx)
    assert "/proj/out/R.md" in (ctx._verified_deliverable_paths or []), "核实过的路径必须入账"
    assert _has_real_deliverable(ctx) is True, "入账后门必须放行"


def test_delegated_no_read_back_not_recorded():
    """子代理写了但主代理没回读 → 不入账 (防幻觉"子代理写了 X"但自己没看过)。"""
    ctx = SimpleNamespace(
        task_progress=None,
        tool_results=[
            {"tool_call": {"name": "task", "arguments": {}},
             "result": '<task id="a" state="error"><did_write><did_write>/proj/out/R.md</did_write></did_write></task>'},
        ],
    )
    _record_delegated_deliverable(ctx)
    assert not (ctx._verified_deliverable_paths or []), "没回读的不算核实"
    assert _has_real_deliverable(ctx) is False


def test_delegated_scratch_not_recorded():
    """回读路径落在系统临时根 → 不入账 (防 scratch 当交付)。"""
    tmp = os.path.join(tempfile.gettempdir(), "scratch_R.md")
    ctx = SimpleNamespace(
        task_progress=None,
        tool_results=[
            {"tool_call": {"name": "task", "arguments": {}},
             "result": f'<task id="a"><did_write><did_write>{tmp}</did_write></did_write></task>'},
            {"tool_call": {"name": "read_file", "arguments": {"path": tmp}}, "result": "OK"},
        ],
    )
    _record_delegated_deliverable(ctx)
    assert not (ctx._verified_deliverable_paths or []), "scratch 不入账"


def test_delegated_structured_did_write_field():
    """format_tool_result 返回结构化 dict (did_write=list) 也认。"""
    ctx = SimpleNamespace(
        task_progress=None,
        tool_results=[
            {"tool_call": {"name": "task", "arguments": {}},
             "result": {"success": False, "did_write": ["/proj/out/R2.md"]}},
            {"tool_call": {"name": "read_file", "arguments": {"path": "/proj/out/R2.md"}}, "result": "OK"},
        ],
    )
    _record_delegated_deliverable(ctx)
    assert "/proj/out/R2.md" in (ctx._verified_deliverable_paths or [])


def test_empty_tp_returns_false():
    """无 task_progress / 空 ctx → False (零回归)。"""
    assert _has_real_deliverable(None) is False
    assert _has_real_deliverable(SimpleNamespace(task_progress=None, _verified_deliverable_paths=[])) is False
