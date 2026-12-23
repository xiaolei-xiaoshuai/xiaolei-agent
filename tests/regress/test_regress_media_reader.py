"""回归守卫: 多模态读取 read_media 的独立可用性与优雅降级

覆盖 core/tools/media_reader.py 的契约：
  ① 图片（真 PNG）：kind=image，width/height/format 正确
  ② PDF（最小 PDF）：kind=pdf，pages/text；pypdf 缺失时优雅降级（不断言环境必有库）
  ③ 不存在 / 无权限 / 非文件：结构化 ok=False + error，不抛异常
  ④ 超大文件（>max_bytes）：结构化错误，不解码
  ⑤ 文本：kind=text，正文可读；二进制翻成 unsupported
  ⑥ 每个结果都带齐必备键 ok/kind/path/size_bytes
  ⑦ 可选依赖缺失时（monkeypatch）走降级分支，不抛异常

本测试只用 tmp_path，不写生产目录，不打外网。
"""
import base64
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.tools import media_reader as mr

REQUIRED_KEYS = {"ok", "kind", "path", "size_bytes"}


# 1×1 PNG（PIL 不可用时不生成图片，只用它测「缺 PIL 降级」分支的魔数识别）
_TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8DwHwAFAAH"
    "/q842iQAAAABJRU5ErkJggg=="
)


def _minimal_pdf_bytes(text: str = "Hello Media Reader") -> bytes:
    """手写一个最小的一页 PDF（带正确 xref 偏移），不依赖任何 PDF 库。"""
    objs = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
    ]
    stream = f"BT /F1 18 Tf 72 700 Td ({text}) Tj ET\n".encode("ascii")
    objs.append(
        b"<< /Length " + str(len(stream)).encode("ascii") + b" >>\nstream\n"
        + stream + b"endstream"
    )
    objs.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")

    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for i, body in enumerate(objs, start=1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode("ascii") + body + b"\nendobj\n"

    xref_offset = len(out)
    out += b"xref\n0 " + str(len(objs) + 1).encode("ascii") + b"\n"
    out += b"0000000000 65535 f \n"
    for off in offsets[1:]:
        out += f"{off:010d} 00000 n \n".encode("ascii")
    out += b"trailer\n<< /Size " + str(len(objs) + 1).encode("ascii")
    out += b" /Root 1 0 R >>\nstartxref\n" + str(xref_offset).encode("ascii")
    out += b"\n%%EOF\n"
    return bytes(out)


# ── ① 图片 ────────────────────────────────────────────────────────────────

class TestImage:
    def test_real_png_dimensions(self, tmp_path):
        pytest.importorskip("PIL", reason="Pillow 未安装：跳过真图片读取测试")
        from PIL import Image  # noqa: WPS433 - 可选依赖，跳过后再 import

        path = tmp_path / "sample.png"
        Image.new("RGB", (13, 7), (200, 100, 50)).save(path)

        result = mr.read_media(str(path))
        assert REQUIRED_KEYS <= set(result)
        assert result["ok"] is True
        assert result["kind"] == "image"
        assert result["width"] == 13
        assert result["height"] == 7
        assert result["format"] == "PNG"
        assert result["size_bytes"] == path.stat().st_size

    def test_image_missing_pillow_degrades(self, tmp_path, monkeypatch):
        """即便环境装了 Pillow，强制关掉也应结构化降级而不是抛异常。"""
        path = tmp_path / "tiny.png"
        path.write_bytes(_TINY_PNG)
        monkeypatch.setattr(mr, "_PIL_AVAILABLE", False)

        result = mr.read_media(str(path))
        assert REQUIRED_KEYS <= set(result)
        assert result["kind"] == "image"
        assert result["ok"] is False
        assert "error" in result
        assert "Pillow" in result["error"] or "PIL" in result["error"]

    def test_oversized_image_is_structured_error(self, tmp_path):
        path = tmp_path / "tiny.png"
        path.write_bytes(_TINY_PNG)

        result = mr.read_media(str(path), max_bytes=10)
        assert REQUIRED_KEYS <= set(result)
        assert result["ok"] is False
        assert result["kind"] == "image"
        assert result["error_code"] == "file_too_large"
        assert "error" in result
        assert result["size_bytes"] > 10


# ── ② PDF ─────────────────────────────────────────────────────────────────

class TestPdf:
    def test_minimal_pdf_or_graceful_degradation(self, tmp_path):
        path = tmp_path / "doc.pdf"
        path.write_bytes(_minimal_pdf_bytes())

        result = mr.read_media(str(path))
        assert REQUIRED_KEYS <= set(result)
        assert result["kind"] == "pdf"

        if mr.dependency_status()["pdf_backend"]:
            assert result["ok"] is True
            assert result["pages"] >= 1
            assert "text" in result
            assert "Hello Media Reader" in result["text"]
        else:
            # 不假设环境必有 pypdf：无库时必须是明确的缺依赖错误，且不抛异常
            assert result["ok"] is False
            assert "error" in result
            assert "pypdf" in result["error"] or "PyPDF2" in result["error"]

    def test_pdf_missing_library_degrades(self, tmp_path, monkeypatch):
        path = tmp_path / "doc.pdf"
        path.write_bytes(_minimal_pdf_bytes())
        monkeypatch.setattr(mr, "_pdf_lib", None)

        result = mr.read_media(str(path))
        assert REQUIRED_KEYS <= set(result)
        assert result["kind"] == "pdf"
        assert result["ok"] is False
        assert result["error_code"] == "missing_dependency"
        assert "error" in result

    def test_corrupt_pdf_is_structured_error(self, tmp_path):
        path = tmp_path / "broken.pdf"
        path.write_bytes(b"%PDF-1.4\nthis is not a real pdf\n%%EOF\n")
        # 有解析库时才断言「解析失败」分支；无库时会先走缺依赖降级，同样不抛
        result = mr.read_media(str(path))
        assert REQUIRED_KEYS <= set(result)
        assert result["kind"] == "pdf"
        assert result["ok"] is False
        assert "error" in result


# ── ③ 不存在 / 无权限 / 非文件 ────────────────────────────────────────────

class TestBadPaths:
    def test_missing_file(self, tmp_path):
        result = mr.read_media(str(tmp_path / "nope.png"))
        assert REQUIRED_KEYS <= set(result)
        assert result["ok"] is False
        assert result["error_code"] == "not_found"
        assert "error" in result

    def test_directory_is_not_a_file(self, tmp_path):
        result = mr.read_media(str(tmp_path))
        assert REQUIRED_KEYS <= set(result)
        assert result["ok"] is False
        assert result["error_code"] == "not_a_file"
        assert "error" in result

    def test_permission_denied_is_structured(self, tmp_path, monkeypatch):
        path = tmp_path / "secret.txt"
        path.write_text("secret", encoding="utf-8")

        def deny(*args, **kwargs):
            raise PermissionError("permission denied by test")

        monkeypatch.setattr(mr, "open", deny, raising=False)
        result = mr.read_media(str(path))
        assert REQUIRED_KEYS <= set(result)
        assert result["ok"] is False
        assert result["error_code"] == "unreadable"
        assert "error" in result

    def test_invalid_path_object(self):
        result = mr.read_media(12345)  # type: ignore[arg-type]
        assert result["ok"] is False
        assert result["error_code"] == "invalid_path"
        assert "error" in result


# ── ④ 超大文件（通用）──────────────────────────────────────────────────────

class TestSizeCap:
    def test_oversized_text_placeholder(self, tmp_path):
        path = tmp_path / "big.txt"
        path.write_bytes(b"x" * 4096)  # 占位即可，不真的造 20MB

        result = mr.read_media(str(path), max_bytes=100)
        assert REQUIRED_KEYS <= set(result)
        assert result["ok"] is False
        assert result["error_code"] == "file_too_large"
        assert result["size_bytes"] == 4096
        assert result["max_bytes"] == 100

    def test_default_cap_constant(self):
        assert mr.DEFAULT_MAX_BYTES == 20 * 1024 * 1024
        assert mr.read_media.__defaults__ == (mr.DEFAULT_MAX_BYTES,)

    def test_invalid_max_bytes_falls_back(self, tmp_path):
        path = tmp_path / "a.txt"
        path.write_text("hello", encoding="utf-8")
        result = mr.read_media(str(path), max_bytes="not-a-number")
        assert result["ok"] is True
        assert result["kind"] == "text"


# ── ⑤ 文本 / 二进制 ────────────────────────────────────────────────────────

class TestText:
    def test_utf8_text(self, tmp_path):
        path = tmp_path / "note.md"
        path.write_text("你好，小雷版 Agent\nsecond line", encoding="utf-8")

        result = mr.read_media(str(path))
        assert REQUIRED_KEYS <= set(result)
        assert result["ok"] is True
        assert result["kind"] == "text"
        assert "你好" in result["text"]
        assert result["text_truncated"] is False

    def test_binary_becomes_unsupported(self, tmp_path):
        path = tmp_path / "blob.bin"
        path.write_bytes(b"\x00\x01\x02\x03not text")

        result = mr.read_media(str(path))
        assert REQUIRED_KEYS <= set(result)
        assert result["ok"] is False
        assert result["kind"] == "unsupported"
        assert result["error_code"] == "binary_content"

    def test_long_text_is_truncated(self, tmp_path):
        path = tmp_path / "long.txt"
        path.write_text("a" * (mr.MAX_TEXT_CHARS + 500), encoding="utf-8")

        result = mr.read_media(str(path))
        assert result["ok"] is True
        assert result["kind"] == "text"
        assert len(result["text"]) == mr.MAX_TEXT_CHARS
        assert result["text_truncated"] is True
