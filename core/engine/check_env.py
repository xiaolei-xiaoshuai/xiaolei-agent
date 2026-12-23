"""环境检查 — 验证 LLM API Key 等基础设施是否就绪

架构对齐 hermes: 读 provider_profiles 的 available_profiles()，
不再手动维护 env var 列表。
"""
import logging

logger = logging.getLogger(__name__)

# 导入必须在函数内（避免循环依赖）
def check_env() -> dict:
    """检查运行时环境，返回状态字典。

    返回:
        llm_ok: 是否有至少一个已配置的提供商
        providers: 已配置的提供商 display_name 列表
        profiles: 各提供商的 key 前缀 (脱敏)
    """
    from . import provider_profiles as pp

    avail = pp.available_profiles()
    result = {"llm_ok": len(avail) > 0, "providers": [], "profiles": {}}

    if avail:
        for p in avail:
            result["providers"].append(p.display())
            key = p.api_key()
            result["profiles"][p.display()] = key[:8] + "..." if len(key) > 8 else "<8>"
        logger.info("LLM 配置检测通过: %s", ", ".join(result["providers"]))
    else:
        logger.warning(
            "未找到 LLM API Key，请在 .env 中设置 AGNES_API_KEY / "
            "DEEPSEEK_API_KEY / OPENROUTER_API_KEY / ZHIPU_API_KEY"
        )

    return result
