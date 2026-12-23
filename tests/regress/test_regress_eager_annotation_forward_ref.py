"""回归: 模块级注解不许引用**后面才定义**的名字（Python ≤3.13 会在 def 时立即求值）

## 现场（2026-11-05，跑全量 `scripts/run_tests.sh` 时暴露）

`core/multi_agent_v2/orchestration/orchestrator.py` 里：

```python
def _attach_three_way_diagnosis(ar: AgentResult) -> AgentResult:   # L396
    ...

@dataclass
class AgentResult:                                                 # L465
    ...
```

`AgentResult` 在函数之后定义。Python **3.14**（PEP 649 延迟求值注解）看不出问题，
但仓库 `.venv` 是 **3.13** —— import 那一刻就 `NameError: name 'AgentResult' is
not defined`，于是 `run_tests.sh` 里一次性 52 个测试文件全红，看上去像"改坏了半
个仓库"，实际只有一行注解。

## 本守卫

`typing.get_type_hints()` **无论哪个 Python 版本都会立即求值**注解（正是本 bug 的
判据）。对 orchestrator 模块里所有模块级函数跑一遍：任何一个注解里引用了尚未定义
的名字 → NameError/AttributeError → 测试红。

比"import 一下就行"强的地方：跑在 3.14 上也能抓到同类问题（提前排雷），不依赖
解释器版本的注解求值时机。
"""
from __future__ import annotations

import importlib
import inspect
import typing

import pytest

MODULES = [
    "core.multi_agent_v2.orchestration.orchestrator",
    "core.multi_agent_v2.orchestration.exec_context",
    "core.multi_agent_v2.workflow.js_workflow",
    "core.multi_agent_v2.agents.react_core",
]


@pytest.mark.parametrize("mod_name", MODULES)
def test_module_functions_have_resolvable_annotations(mod_name):
    """模块内每个函数的注解都必须能解析成真实类型（含前向引用）。"""
    mod = importlib.import_module(mod_name)
    broken = []
    for name, obj in vars(mod).items():
        if not inspect.isfunction(obj):
            continue
        if getattr(obj, "__module__", None) != mod_name:
            continue  # 只查本模块定义的（import 进来的不算）
        try:
            typing.get_type_hints(obj)
        except Exception as e:  # NameError / AttributeError / TypeError …
            broken.append(f"{name}: {type(e).__name__}: {e}")
    assert not broken, (
        f"{mod_name} 有注解无法解析（多半是引用了后面才定义的名字，"
        f"Python ≤3.13 会在 def 时立即求值 → import 就炸）:\n  "
        + "\n  ".join(broken)
    )


def test_attach_three_way_diagnosis_annotation_is_quoted():
    """定点守卫: 该函数注解必须写成字符串（AgentResult 定义在它之后）。"""
    mod = importlib.import_module(
        "core.multi_agent_v2.orchestration.orchestrator")
    fn = mod._attach_three_way_diagnosis
    ann = inspect.get_annotations(fn, eval_str=False)
    assert ann.get("ar") == "AgentResult", ann
    assert ann.get("return") == "AgentResult", ann
    # 解析得出来（说明名字最终存在）
    assert typing.get_type_hints(fn)["return"] is mod.AgentResult
