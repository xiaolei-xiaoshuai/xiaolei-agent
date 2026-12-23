"""Console-script shim for xiaolei/xiaolei-agent bin entrypoints.

Why a shim: 仓库根同时存在 `cli.py`（唯一实现）和 `cli/` 包。
`import cli` 命中 `cli/` 包，拿不到根 `cli.py` 的 `main()`。
这里按文件路径显式加载，保证 `pip install -e .` 生成的
console script 和 `python cli.py` 行为完全一致。
"""
import importlib.util
import os
import sys

_ROOT = os.path.dirname(os.path.abspath(__file__))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

_ENTRY = os.path.join(_ROOT, "cli.py")
_spec = importlib.util.spec_from_file_location("_xiaolei_console_cli", _ENTRY)
if _spec is None or _spec.loader is None:  # pragma: no cover - 防御性
    raise ImportError(f"无法加载 CLI 入口: {_ENTRY}")
_entry = importlib.util.module_from_spec(_spec)
sys.modules["_xiaolei_console_cli"] = _entry
_spec.loader.exec_module(_entry)


def main() -> int:
    """Run the repo CLI without importing the `cli` package."""
    return _entry.main()


if __name__ == "__main__":
    raise SystemExit(main())
