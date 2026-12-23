"""回归守卫: 工具 description 的承诺必须与 schema/实现一致（纯静态检查）。

## 背景（2026-12-21，对标 OpenCode/Claude Code 的 5 处口径漂移）

`prompts/tools/*.txt` 是注入给 LLM 的工具说明书。此前有 5 处描述与真实
schema/实现打架，会误导模型填错参数或误判能力边界：

1. `fetch_url` 的 `fields` 写成字符串 "comma-separated fields"，真实 schema 是
   `type: "array"`（JSON 字符串数组）；
2. `fetch_url` 的 `max_length` 被说成"不设则返回全部"，而实现缺省 80000 且会截断；
3. `edit_file` 用驼峰 `oldString/newString/replaceAll`，schema required 是
   `old_string/new_string`（外加 `replace_all`）；
4. `read_file` 承诺"Read image and PDF files (returns extracted text / image info)"，
   但 handler 对二进制/非常规文件直接拒绝，图片实际走 vision/multimodal 旁路；
5. `search_files` 缺 `case_sensitive` 参数说明（与新增实现对齐）。

本文件只做静态一致性断言：读文件内容比对文本，**不依赖运行时、不 import
tool_registry**（行为实现属另一条并行工作线，不在本守卫职责内）。这样即使实现
侧尚未落地，文档口径也不会回退成会误导 LLM 的旧措辞。
"""
from pathlib import Path

_TOOLS_DIR = Path(__file__).resolve().parents[2] / "prompts" / "tools"


def _desc(name: str) -> str:
    """读取指定工具的 description 文本（UTF-8）。"""
    return (_TOOLS_DIR / f"{name}.txt").read_text(encoding="utf-8")


def test_fetch_url_fields_is_array_not_comma_separated_string():
    text = _desc("fetch_url")
    low = text.lower()
    assert "comma-separated fields" not in low
    assert "array of strings" in low
    # 示例必须展示数组形式，而不是把字段塞进 URL query 的单个字符串。
    assert '["full_name"' in text


def test_fetch_url_max_length_does_not_promise_return_all():
    text = _desc("fetch_url")
    low = text.lower()
    assert "return all" not in low
    assert "80000" in text
    assert "truncat" in low


def test_edit_file_uses_snake_case_param_names():
    text = _desc("edit_file")
    assert "old_string" in text
    assert "new_string" in text
    assert "oldString" not in text
    assert "newString" not in text
    assert "replace_all" in text
    assert "replaceAll" not in text


def test_read_file_does_not_promise_image_pdf_text_extraction():
    text = _desc("read_file")
    low = text.lower()
    assert "read image and pdf files" not in low
    assert "extracted text" not in low
    assert "image info" not in low
    # 必须给出图片/二进制的真实通道，而不是承诺本工具能提取文本。
    assert "vision" in low


def test_search_files_documents_case_sensitive():
    text = _desc("search_files")
    assert "case_sensitive" in text
    assert "default true" in text.lower()
    # timeout 描述保持原样（由另一条工作线真正实现），本守卫只钉住没被误改。
    assert "default 60" in text
