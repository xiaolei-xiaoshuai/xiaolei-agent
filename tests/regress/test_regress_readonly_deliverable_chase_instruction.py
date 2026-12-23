"""回归守卫: 续轮逼交付物的指令对只读代理必须给"正文即交付物"版。

来源: 2026-10-29 07:49 真机 (会话 9c9154f5, /task 子代理模式):
主代理是"能写但没写、改为核实子代理产物"的场景。两处续轮门
(L5820 长版 goal-round / L5854 短版 P0-3) 照旧注入
"你刚声称任务完成，但无交付物证据。请立即用 write_file 写入交付物。"
—— 对**已核实过子代理产物**的主代理是死路指令（它没写不代表它没干活，
它刚 read_file 三段核实过），对**没笔**的只读代理更是死路。

修法: 两处注入统一走单一来源 `_deliverable_chase_line(ctx)` —
  · 能写 (有 write_file)  → 原 write_file 指令一字不变 (反向对照);
  · 只读 (无 write_file) → "把完整结论作为正文输出, 正文即交付物" (无死路)。
能写但已核实的场景由 `_has_real_deliverable` 放宽路径判断单独放行 (另一票),
本守卫只锁"续轮指令文案"这一面。
"""

from types import SimpleNamespace

from core.multi_agent_v2.agents.react_core import _deliverable_chase_line


def _ctx(**kw):
    base = dict(disallowed_tools=None, _filtered_tools=None, tool_defs=None)
    base.update(kw)
    return SimpleNamespace(**base)


def test_writable_agent_keeps_write_file_chase():
    """有笔的代理 → 原 write_file 指令不变 (不许被顺手放水)。"""
    line = _deliverable_chase_line(_ctx())
    assert "write_file" in line, "可写代理必须仍保留 write_file 指令"
    assert "edit_file" in line, "可写代理必须保留 edit_file 提示 (原话)"


def test_readonly_agent_gets_text_as_deliverable_chase():
    """没笔的代理 → 指挥它输出正文, 不许再喊 write_file。"""
    line = _deliverable_chase_line(_ctx(disallowed_tools=["write_file", "edit_file"]))
    assert "请立即用 write_file" not in line, "对只读代理仍是死路指令"
    assert "正文" in line, "必须告诉它正文即交付物"
    assert "update_goal" in line, "输出后仍走完成声明"
