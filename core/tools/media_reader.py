"""图片 / PDF / 文本多模态读取（独立可用模块，无副作用、不写盘）。

对标 OpenCode 的多模态读取能力：让 agent 除了纯文本之外，还能拿到
图片的尺寸/格式、PDF 的页数与正文文本。

设计契约（守卫见 tests/regress/test_regress_media_reader.py）：

* 公开 API 只有一个 ``read_media(path, max_bytes=20*1024*1024) -> dict``；
  任何结果都至少含 ``ok / kind / path / size_bytes`` 四个键。
* ``kind`` ∈ ``image`` / ``pdf`` / ``text`` / ``unsupported``。
* 所有外部库（Pillow / pypdf / PyPDF2）都是**可选依赖**，import 走 try/except，
  缺依赖时返回结构化的 ``ok=False`` + ``error``，**永不抛异常**。
* 路径不存在 / 无权限 / 非普通文件 / 超过 max_bytes / 二进制乱码，全部结构化失败。
* 纯函数风格：只读文件头 + 只读解析，不写任何盘、不改全局状态。

接线由主 Agent 完成（本模块不 import tool_registry，也不注册工具）。
"""

from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

# ── 可选依赖（全部走 try/except，缺失不影响 import 本模块）────────────────

try:  # Pillow：图片元信息
    from PIL import Image  # type: ignore

    _PIL_AVAILABLE = True
    _PIL_IMPORT_ERROR: Optional[str] = None
except Exception as exc:  # noqa: BLE001 - 可选依赖缺失/损坏都要优雅降级
    Image = None  # type: ignore
    _PIL_AVAILABLE = False
    _PIL_IMPORT_ERROR = repr(exc)

_pdf_lib = None  # type: ignore
_PDF_BACKEND: Optional[str] = None
_PDF_IMPORT_ERROR: Optional[str] = None
try:  # 优先 pypdf（PyPDF2 的继任者）
    import pypdf as _pdf_lib  # type: ignore

    _PDF_BACKEND = "pypdf"
except Exception as exc:  # noqa: BLE001
    _PDF_IMPORT_ERROR = repr(exc)
    try:  # 回退到老牌 PyPDF2
        import PyPDF2 as _pdf_lib  # type: ignore

        _PDF_BACKEND = "PyPDF2"
        _PDF_IMPORT_ERROR = None
    except Exception as exc2:  # noqa: BLE001
        _pdf_lib = None
        _PDF_BACKEND = None
        _PDF_IMPORT_ERROR = repr(exc) + " | " + repr(exc2)


# ── 常量（单一来源，测试可直接引用）────────────────────────────────────────

DEFAULT_MAX_BYTES = 20 * 1024 * 1024
MAX_TEXT_CHARS = 20_000          # 文本/PDF 正文截断长度
MAX_PDF_PAGES = 50               # 最多解析的 PDF 页数（防超大 PDF 吃 CPU）
SNIFF_BYTES = 32                 # 只读文件头这么多个字节做魔数嗅探

_IMAGE_EXTS = frozenset({
    ".png", ".jpg", ".jpeg", ".jpe", ".gif", ".bmp", ".webp",
    ".tif", ".tiff", ".ico", ".ppm", ".pgm", ".pbm",
})
_PDF_EXTS = frozenset({".pdf"})
_TEXT_EXTS = frozenset({
    ".txt", ".text", ".md", ".markdown", ".rst", ".log", ".csv", ".tsv",
    ".json", ".jsonl", ".ndjson", ".xml", ".yaml", ".yml", ".toml",
    ".ini", ".cfg", ".conf", ".env", ".py", ".js", ".jsx", ".ts", ".tsx",
    ".sh", ".bash", ".zsh", ".html", ".htm", ".css", ".sql", ".tex",
    ".gitignore", ".dockerfile",
})


# ── 内部小工具 ────────────────────────────────────────────────────────────

def _base(path_str: str, size_bytes: int = 0, kind: str = "unsupported") -> Dict[str, Any]:
    """每个结果的公共骨架——四个必备键永远在场。"""
    return {"ok": False, "kind": kind, "path": path_str, "size_bytes": size_bytes}


def _fail(base: Dict[str, Any], code: str, message: str, **extra: Any) -> Dict[str, Any]:
    out = dict(base)
    out["ok"] = False
    out["error"] = message
    out["error_code"] = code
    out.update(extra)
    return out


def _success(base: Dict[str, Any], **extra: Any) -> Dict[str, Any]:
    out = dict(base)
    out["ok"] = True
    out.pop("error", None)
    out.pop("error_code", None)
    out.update(extra)
    return out


def dependency_status() -> Dict[str, Any]:
    """返回可选依赖的可用性，供调用方/测试决定降级策略（纯查询，无副作用）。"""
    return {
        "pil": bool(_PIL_AVAILABLE and Image is not None),
        "pil_error": _PIL_IMPORT_ERROR,
        "pdf_backend": _PDF_BACKEND,
        "pdf_error": _PDF_IMPORT_ERROR,
    }


def _sniff_kind(header: bytes) -> Optional[str]:
    """按文件头魔数识别类型；识别不了返回 None。"""
    if not header:
        return None
    if header.startswith(b"\x89PNG\r\n\x1a\n") \
            or header.startswith(b"\xff\xd8\xff") \
            or header.startswith((b"GIF87a", b"GIF89a")) \
            or header.startswith(b"BM") \
            or (header[:4] == b"RIFF" and header[8:12] == b"WEBP") \
            or header.startswith((b"II*\x00", b"MM\x00*")):
        return "image"
    if header.startswith(b"%PDF-"):
        return "pdf"
    return None


def _detect_kind(path_str: str, header: bytes) -> str:
    """魔数优先，其次扩展名，最后把未知扩展名当文本候选（内容还是会验）。"""
    sniffed = _sniff_kind(header)
    if sniffed:
        return sniffed
    ext = Path(path_str).suffix.lower()
    if ext in _IMAGE_EXTS:
        return "image"
    if ext in _PDF_EXTS:
        return "pdf"
    if ext in _TEXT_EXTS:
        return "text"
    # 未知扩展名：当文本候选，真正读取时若含 NUL / 非 UTF-8 会翻成 unsupported
    return "text"


def _coerce_max_bytes(value: Any) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError):
        return DEFAULT_MAX_BYTES
    return max(0, n)


# ── 各类型的读取实现 ───────────────────────────────────────────────────────

def _read_image(path_str: str, size_bytes: int, base: Dict[str, Any]) -> Dict[str, Any]:
    if not _PIL_AVAILABLE or Image is None:
        return _fail(
            base, "missing_dependency",
            "缺少 Pillow（PIL），无法读取图片尺寸/格式；请安装 Pillow 后重试",
            dependency="Pillow",
        )
    try:
        with Image.open(path_str) as img:  # type: ignore[union-attr]
            width, height = img.size
            fmt = img.format
            mode = img.mode
    except Exception as exc:  # noqa: BLE001 - Pillow 的解码异常形态很多
        return _fail(base, "image_decode_failed", f"无法解析图片：{exc}")
    return _success(base, width=width, height=height, format=fmt, mode=mode)


def _read_pdf(path_str: str, size_bytes: int, base: Dict[str, Any]) -> Dict[str, Any]:
    if _pdf_lib is None:
        return _fail(
            base, "missing_dependency",
            "缺少 PDF 解析库（pypdf 或 PyPDF2），无法提取 PDF 文本；请安装 pypdf 后重试",
            dependency="pypdf/PyPDF2",
        )
    try:
        reader = _pdf_lib.PdfReader(path_str)  # type: ignore[union-attr]
        pages = len(reader.pages)
        parts: list = []
        consumed = 0
        hit_cap = False
        for i, page in enumerate(reader.pages):
            if i >= MAX_PDF_PAGES:
                hit_cap = True
                break
            try:
                text = page.extract_text() or ""
            except Exception:  # noqa: BLE001 - 单页提取失败不该毁掉整份 PDF
                text = ""
            if text:
                parts.append(text)
                consumed += len(text)
                if consumed >= MAX_TEXT_CHARS:
                    hit_cap = True
                    break
        text = "\n".join(parts)[:MAX_TEXT_CHARS]
    except Exception as exc:  # noqa: BLE001 - 加密/损坏 PDF 都要结构化失败
        return _fail(base, "pdf_parse_failed", f"无法解析 PDF：{exc}")
    return _success(
        base,
        pages=pages,
        text=text,
        text_truncated=bool(hit_cap),
        backend=_PDF_BACKEND,
    )


def _read_text(path_str: str, size_bytes: int, base: Dict[str, Any]) -> Dict[str, Any]:
    # 多读 4 倍字节，保证多字节 UTF-8 也能凑够 MAX_TEXT_CHARS 个字符
    to_read = MAX_TEXT_CHARS * 4 + 16
    try:
        with open(path_str, "rb") as f:
            raw = f.read(to_read + 1)
    except OSError as exc:
        return _fail(base, "unreadable", f"读取文本失败：{exc}")
    # 二进制内容（含 NUL）不算文本
    if b"\x00" in raw:
        return _fail(
            dict(base, kind="unsupported"),
            "binary_content", "文件看起来是二进制内容（含 NUL 字节），不是可读文本",
        )
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        return _fail(
            dict(base, kind="unsupported"),
            "not_utf8", f"文件不是有效的 UTF-8 文本：{exc}",
        )
    truncated = len(text) > MAX_TEXT_CHARS
    return _success(
        base, text=text[:MAX_TEXT_CHARS], text_truncated=truncated,
    )


# ── 公开 API ───────────────────────────────────────────────────────────────

def read_media(path: str, max_bytes: int = DEFAULT_MAX_BYTES) -> Dict[str, Any]:
    """读取图片 / PDF / 文本的多模态信息。

    返回 dict 至少含 ``ok / kind / path / size_bytes``；失败时额外带
    ``error``（人可读文案）+ ``error_code``（机器可读码）。**永不抛异常。**
    """
    try:
        path_str = os.fspath(path)
    except TypeError as exc:
        return _fail(_base("<invalid>"), "invalid_path", f"非法路径参数：{exc}")
    base = _base(path_str)

    # 1) 存在性 / 类型 / 大小：全部走 stat，不写盘
    try:
        st = os.stat(path_str)
    except FileNotFoundError:
        return _fail(base, "not_found", f"文件不存在：{path_str}")
    except (OSError, ValueError) as exc:
        return _fail(base, "stat_failed", f"无法访问文件：{exc}")
    if not stat.S_ISREG(st.st_mode):
        return _fail(base, "not_a_file", f"不是普通文件：{path_str}")

    size_bytes = st.st_size
    base = _base(path_str, size_bytes)

    # 2) 只读文件头做魔数嗅探（超大文件也只读 32 字节，很便宜）
    try:
        with open(path_str, "rb") as f:
            header = f.read(SNIFF_BYTES)
    except OSError as exc:
        return _fail(base, "unreadable", f"无法读取文件头：{exc}")

    kind = _detect_kind(path_str, header)
    base["kind"] = kind

    # 3) 大小上限：超限结构化失败，不尝试解码（防止大图/PDF 把内存吃爆）
    limit = _coerce_max_bytes(max_bytes)
    if size_bytes > limit:
        return _fail(
            base, "file_too_large",
            f"文件过大：{size_bytes} 字节，超过上限 {limit} 字节，已拒绝读取",
            max_bytes=limit,
        )

    # 4) 分派
    if kind == "image":
        return _read_image(path_str, size_bytes, base)
    if kind == "pdf":
        return _read_pdf(path_str, size_bytes, base)
    if kind == "text":
        return _read_text(path_str, size_bytes, base)
    return _fail(base, "unsupported_kind", f"不支持的文件类型：{kind}")
