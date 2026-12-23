"""回归测试：cli/handlers/loop_handler.py 验收证据面两个盲区（F2+F3）。

守护契约：
  F3 · `_extract_written_files` 必须能提取 edit_file 的「编辑完成」路径
      （旧实现只认 write_file 的「已写入文件:」文案，纯 edit_file 任务
      验收审查拿不到任何文件正文）：
        - 新形状 {"success": True, "result": {"ok": True, "data": "✅ 编辑完成: <path>（+N 行）"}}
        - 旧形状 {"ok": True, "data": "✅ 编辑完成: <path>"}
        - 全角（）与半角() 括号、空格边界
        - write_file 既有「已写入文件:」匹配不回退
        - 同一文件 write + edit 去重
  F2 · `_read_deliverable_content` 单文件超额度时必须保留「首段 + 尾段」
      （缺陷常在后半，头部硬截断会把尾部切掉），仍受总 cap 约束；
      短于额度的文件原样保留。
"""

import cli.handlers.loop_handler as lh


def _new_shape(data: str, success=True, ok=True) -> dict:
    return {"success": success, "result": {"ok": ok, "data": data}}


# ---------------------------------------------------------------------------
# F3 · edit_file 路径提取
# ---------------------------------------------------------------------------

def test_edit_file_new_shape_extracts_path():
    """新形状 tool_result 里 edit_file「编辑完成」文案能提取出路径。"""
    results = [_new_shape("✅ 编辑完成: /tmp/x.html（+12 行）")]
    assert lh._extract_written_files(results) == ["/tmp/x.html"]


def test_edit_file_old_shape_extracts_path():
    """旧形状（直接挂在条目顶层的 ok/data）也能提取。"""
    results = [{"ok": True, "data": "✅ 编辑完成: p"}]
    assert lh._extract_written_files(results) == ["p"]


def test_edit_file_halfwidth_paren_boundary():
    """半角括号边界：路径在 '(' 前截断。"""
    results = [_new_shape("✅ 编辑完成: /tmp/a.js (+3 行)")]
    assert lh._extract_written_files(results) == ["/tmp/a.js"]


def test_write_file_still_extracted():
    """write_file 既有「已写入文件:」匹配不回退。"""
    results = [_new_shape("✅ 已写入文件: /tmp/w.html (1234 字节)")]
    assert lh._extract_written_files(results) == ["/tmp/w.html"]


def test_write_and_edit_same_file_dedup():
    """同一文件被 write 又 edit 时去重，保持首次出现顺序。"""
    results = [
        _new_shape("✅ 已写入文件: /tmp/x.html (999 字节)"),
        _new_shape("✅ 编辑完成: /tmp/x.html（+12 行）"),
    ]
    assert lh._extract_written_files(results) == ["/tmp/x.html"]


def test_unsuccessful_results_excluded():
    """未成功的条目不提取。"""
    results = [
        _new_shape("❌ 编辑失败: /tmp/none.html", success=False, ok=False),
        {"ok": False, "data": "✅ 编辑完成: /tmp/should-not.md"},
    ]
    assert lh._extract_written_files(results) == []


def test_mixed_tools_all_extracted():
    """write + edit 混合（不同文件）全部提取。"""
    results = [
        _new_shape("✅ 已写入文件: /tmp/w.md (10 字节)"),
        _new_shape("✅ 编辑完成: /tmp/e.md（+1 行）"),
    ]
    assert lh._extract_written_files(results) == ["/tmp/w.md", "/tmp/e.md"]


# ---------------------------------------------------------------------------
# F2 · 交付物内容截断保留首尾
# ---------------------------------------------------------------------------

def test_long_file_keeps_tail_marker(tmp_path):
    """8000 字符文件、缺陷标记在尾部 → 输出仍包含尾部标记，且总长 ≤ cap。"""
    marker = "DEFECT_MARKER_AT_TAIL"  # 19 字，位于文件末尾（最后 1000 字内）
    text = "A" * (8000 - len(marker)) + marker
    assert len(text) == 8000
    p = tmp_path / "long.html"
    p.write_text(text, encoding="utf-8")

    out = lh._read_deliverable_content([str(p)], "")
    assert marker in out, "尾部缺陷标记被头部硬截断切掉"
    assert len(out) <= lh._ACCEPTANCE_CONTENT_CAP
    # 首段也保留（首尾双段）
    assert out.index("A") < out.index(marker)
    # 中段省略标记存在（说明不是全文）
    assert "中段省略" in out


def test_short_file_kept_whole(tmp_path):
    """短于额度的文件原样保留，不截断。"""
    text = "B" * 1000
    p = tmp_path / "short.html"
    p.write_text(text, encoding="utf-8")

    out = lh._read_deliverable_content([str(p)], "")
    assert text in out
    assert "中段省略" not in out


def test_total_length_bounded_even_with_many_files(tmp_path):
    """多个超长文件：总长仍 ≤ cap（不撑爆 prompt）。"""
    p1 = tmp_path / "one.txt"
    p1.write_text("C" * 9000, encoding="utf-8")
    p2 = tmp_path / "two.txt"
    p2.write_text("D" * 9000, encoding="utf-8")

    out = lh._read_deliverable_content([str(p1), str(p2)], "final answer text")
    assert len(out) <= lh._ACCEPTANCE_CONTENT_CAP


def test_final_answer_still_included_when_files_short(tmp_path):
    """文件短时最终答复照常拼接进来。"""
    p = tmp_path / "tiny.txt"
    p.write_text("x", encoding="utf-8")
    out = lh._read_deliverable_content([str(p)], "hello final")
    assert "hello final" in out
