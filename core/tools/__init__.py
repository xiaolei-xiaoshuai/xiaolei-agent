"""Tools子系统 - 工具框架

包含：
- 沙盒执行器
- Shell执行器
- 语义文本匹配引擎
"""

import logging
logger = logging.getLogger(__name__)

# 新工具（零依赖，优先导入）
from .text_matcher import TextMatcher, MatchResult, MatchStrategy, DiffVisualizer

# 已有工具（包装 try/except，避免缺失依赖导致整个导入失败）
try:
    from .sandbox_executor import *  # noqa: F401, F403
except Exception as e:
    logger.debug(f"sandbox_executor 导入失败: {e}")

try:
    from .shell_executor import *  # noqa: F401, F403
except Exception as e:
    logger.debug(f"shell_executor 导入失败: {e}")
