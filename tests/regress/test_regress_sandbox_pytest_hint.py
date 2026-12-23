"""回归守卫: 沙盒里撞 "No module named pytest" 时直接给出路
(2026-11-10, 小雷考题真跑 3c4e3872 现场)

现场: 小雷在沙盒里 `python3 -m pytest` → `No module named pytest`，
然后花了两步去 `python3 -m ensurepip` / `python3 -m pip install pytest`
（沙盒 HOME 是重定向的，装了也不进本机 sys.path），轮次被烧掉。
沙盒解释器本来就没有 pytest —— 正确出路是 mode='local'（批改脚本也是这么跑）。

修法（tool_registry）:
  _sandbox_pytest_hint(text) → 沙盒失败分支里拼一句"别在沙盒 pip install，
  跑测试用 mode='local'"。只在输出真的命中 No module named pytest 时出现，
  其它沙盒失败（路径不存在 / 缺 numpy）不受影响。
"""
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.multi_agent_v2.tools.tool_registry import _sandbox_pytest_hint


class TestSandboxPytestHint:
    def test_no_module_pytest_hint(self):
        hint = _sandbox_pytest_hint("/usr/bin/python3: No module named pytest")
        assert hint, "沙盒缺 pytest 必须给出路"
        assert "mode='local'" in hint or "mode=\\'local\\'" in hint
        assert "pip install" in hint

    def test_modulenotfound_variant(self):
        assert _sandbox_pytest_hint("ModuleNotFoundError: No module named 'pytest'")

    def test_other_missing_module_no_hint(self):
        # 缺 numpy 不是 pytest 环境问题，别乱指路
        assert _sandbox_pytest_hint("No module named numpy") == ""

    def test_success_output_no_hint(self):
        assert _sandbox_pytest_hint("collected 1 item\n1 passed in 0.02s") == ""

    def test_empty_no_hint(self):
        assert _sandbox_pytest_hint("") == ""
        assert _sandbox_pytest_hint(None) == ""


class TestHintWiredIntoFailureBranch:
    """接线守卫：失败分支必须真的把 hint 拼进返回文本。"""

    def test_source_wires_pytest_hint(self):
        import inspect
        from core.multi_agent_v2.tools import tool_registry as tr

        src = inspect.getsource(tr)
        assert "_pytest_hint = _sandbox_pytest_hint(" in src, "hint 必须被调用"
        assert "f\"{_pytest_hint}\"" in src, "hint 必须拼进失败文案"
