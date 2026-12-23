"""澄清服务 — 展示层薄壳 (O2: 真实现已统一至 core/services/clarification_service.py)

此前 cli/ 与 core/services/ 各存一份 1001 行的双拷贝 (仅 1 行 import 差异),
现收敛为单一实现; 保留本模块只为既有 import 路径不破。
"""
from core.services.clarification_service import *  # noqa: F401,F403
from core.services.clarification_service import (  # noqa: F401
    get_clarification_service,
)
