"""回归守卫: SystemInitializer.initialize() 调用的 _step_* 必须全部存在 (2026-10-24).

## 现场

c12fb53 (2026-10-11, 清空 System B) 删了 `core/tasks/{task_planner,concurrent_processor}.py`
并移除了对应的两个方法体 `_step_init_concurrent_processor` / `_step_init_task_planner`，
但 `initialize()` 里的**两行调用漏删** → 每个全服务启动（main.py / electron 桌面壳）都
`AttributeError: 'SystemInitializer' object has no attribute '_step_init_concurrent_processor'`，
init_system 静默失败（app 仍起、API 仍通，但整条初始化链从第一步就断）。

## 契约（本文件锁死）

initialize() 里每个 `self._step_X()` 调用，对应的方法必须在 SystemInitializer 上存在
（防"删方法体忘删调用行"再犯）。
"""

import inspect
import re

from core.engine.system_init import SystemInitializer


def test_initialize_calls_all_resolve_to_defined_steps():
    src = inspect.getsource(SystemInitializer.initialize)
    called = re.findall(r"self\._step_(\w+)\(", src)
    assert called, "initialize() 应至少调用 1 个 _step_*（退化即异常）"
    defined = {
        name
        for name, _ in inspect.getmembers(SystemInitializer, inspect.isfunction)
        if name.startswith("_step_")
    }
    missing = [f"_step_{c}" for c in called if f"_step_{c}" not in defined]
    assert not missing, (
        "initialize() 调用了不存在的 step（c12fb53 式'删方法体忘删调用行'）: "
        + ", ".join(missing)
    )


def test_initialize_runs_to_completion():
    """直接跑 initialize() 全链路: 不再 AttributeError（各 step 内部异常由其自身 try 兜）。"""
    import asyncio

    class _Ctx:
        startup_time = 0.0

    class _App:  # 各 step 对 app 只做属性注入
        def __getattr__(self, _):
            return None

    init = SystemInitializer(_App(), _Ctx())
    asyncio.run(init.initialize())
