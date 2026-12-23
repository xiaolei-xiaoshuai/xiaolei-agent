#!/usr/bin/env python3
"""兼容入口：`python cli/cli.py` / `python -m cli.cli`。

2026-10-23: 两个 CLI 入口（仓库根 `cli.py` 与 `cli/cli.py`）长期各维护一份
`-c/--continue`、`--log-file`、插件启动逻辑，行为已经漂移。现在**唯一实现**
在仓库根 `cli.py`，本文件只做路径修正 + 转发，避免再出现"根入口能用、包入口
不能续接"这类双份代码 bug。

为什么用 importlib 按路径加载：仓库根同时存在 `cli.py` 和 `cli/` 包，Python
的 `import cli` 会命中 `cli/` 包而不是根入口文件；这里显式按文件路径加载。
"""
import importlib.util
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

_ENTRY = os.path.join(_ROOT, "cli.py")
_spec = importlib.util.spec_from_file_location("_xiaolei_root_cli", _ENTRY)
if _spec is None or _spec.loader is None:  # pragma: no cover - 防御性
    raise ImportError(f"无法加载 CLI 入口: {_ENTRY}")
_entry = importlib.util.module_from_spec(_spec)
sys.modules["_xiaolei_root_cli"] = _entry
_spec.loader.exec_module(_entry)


if __name__ == "__main__":
    raise SystemExit(_entry.main())
