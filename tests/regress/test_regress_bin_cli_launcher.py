"""Regression: xiaolei-agent exposes opencode-style bin launchers."""
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent


def _read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def _bin() -> str:
    return _read("bin/xiaolei")


def test_bin_launcher_exists_and_is_executable():
    wrapper = ROOT / "bin" / "xiaolei"
    assert wrapper.exists()
    assert os.access(wrapper, os.X_OK)
    assert (ROOT / "bin" / "xiaolei-agent").exists()


def test_bin_launcher_forwards_to_root_cli():
    wrapper = _bin()
    assert 'exec "$PY" "$ROOT/cli.py" "$@"' in wrapper


def test_pyproject_registers_console_scripts():
    pyproject = _read("pyproject.toml")
    assert "[project.scripts]" in pyproject
    assert "xiaolei" in pyproject
    assert "xiaolei-agent" in pyproject


def test_bin_launcher_falls_back_to_python3():
    wrapper = _bin()
    assert "command -v python3" in wrapper
