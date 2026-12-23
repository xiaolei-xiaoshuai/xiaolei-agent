"""守卫: 最终答复里的路径纠偏 — 脑补的 /Users/… 不能把用户带偏 (2026-10-21 真机)。

## 真实事故

模型交的最终答复把真实路径 `/var/folders/.../tmp.*/xl_demo2/hello.md`
说成 `/Users/…/xl_demo2/hello.md` — 按"macOS 家目录长这样"脑补的开头。
用户照着找必然落空。

## 守卫面 (单源 core/multi_agent_v2/agents/path_truth.py)

只修"可查证"的: token 本机不存在 + basename 与本会话真实写过文件同名
→ 原位换成真实绝对路径。存在的真路径不动; 账目里没同名的不动不噪;
URL/裸 ~/非本机前缀不碰。
"""

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from core.multi_agent_v2.agents.path_truth import fix_hallucinated_paths  # noqa: E402


def _ctx(written):
    from types import SimpleNamespace
    return SimpleNamespace(_written_files=written, tool_results=[],
                           task_progress=None)


def test_fabricated_user_path_replaced_with_real(tmp_path):
    real = tmp_path / "xl_demo2" / "hello.md"
    real.parent.mkdir(parents=True)
    real.write_text("待办", encoding="utf-8")
    reply = f"✅ 完成。\n- 文件：/Users/Admin/xl_demo2/hello.md（~/xl_demo2 下）\n"
    out = fix_hallucinated_paths(reply, _ctx([str(real)]))
    assert str(real) in out, f"应替换成真实路径: {out}"
    assert "/Users/" not in out, f"脑补路径应被清掉: {out}"


def test_real_existing_path_left_alone(tmp_path):
    real = tmp_path / "doc.txt"
    real.write_text("真文件", encoding="utf-8")
    reply = f"读取自 {real}。"
    out = fix_hallucinated_paths(reply, _ctx([str(real)]))
    assert out == reply, "说的就是真路径时不许动"


def test_unknown_nonexistent_path_not_touched():
    """账目里没有同名文件 → 不确证是幻觉, 不动也不标注 (不噪)。"""
    reply = "报表在 /Users/x/ imply/报表.md 和 /home/y/data.csv。"
    out = fix_hallucinated_paths(reply, _ctx([]))
    assert out == reply


def test_basename_mismatch_not_touched(tmp_path):
    real = tmp_path / "other_name.md"
    real.write_text("x", encoding="utf-8")
    reply = "文件在 /Users/Admin/completely_different.md"
    out = fix_hallucinated_paths(reply, _ctx([str(real)]))
    assert out == reply, "不同名的未知路径不许瞎换"


def test_urls_and_tilde_paths_untouched(tmp_path):
    real = tmp_path / "hello.md"
    real.write_text("x", encoding="utf-8")
    reply = ("详见 https://example.com/Users/abc 与 ~/hello.md 与"
             "/home/user/note.md。")
    out = fix_hallucinated_paths(reply, _ctx([str(real)]))
    assert "https://example.com/Users/abc" in out, "路径前缀正则不许碰 URL"
    assert "~/hello.md" in out, "裸 ~ 引用不算幻觉"


def test_tool_results_fallback_for_written_paths(tmp_path):
    """_written_files 为空 → 降级扫 tool_results 里成功过的 write_file。"""
    real = tmp_path / "hello.md"
    real.write_text("x", encoding="utf-8")
    ctx = _ctx([])
    ctx.tool_results = [{"tool_call": {"name": "write_file",
                                       "arguments": {"path": str(real)}},
                         "result": {"success": True}}]
    reply = "已写入 /Users/Admin/hello.md"
    out = fix_hallucinated_paths(reply, ctx)
    assert str(real) in out
