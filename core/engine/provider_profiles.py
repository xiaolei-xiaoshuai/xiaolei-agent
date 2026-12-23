"""提供商声明式档案 — 薄兼容层

本模块现在是 provider_registry.py 的 re-export 壳。
所有导入 `from core.engine.provider_profiles import ...` 的写法继续有效。

新代码建议改用:
    from core.engine import provider_registry as pp
    from core.engine.provider_registry import register_provider, ProviderProfile
"""

# 全部从 provider_registry 重新导出 (零重复逻辑)
from .provider_registry import (          # noqa: F401
    OMIT_TEMPERATURE,
    ProviderProfile,
    register_provider,
    get_profile,
    list_profiles,
    available_profiles,
    route,
    display_name_for,
)

__all__ = [
    "OMIT_TEMPERATURE",
    "ProviderProfile",
    "register_provider",
    "get_profile",
    "list_profiles",
    "available_profiles",
    "route",
    "display_name_for",
]
