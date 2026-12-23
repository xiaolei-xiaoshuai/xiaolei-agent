"""提供商自动发现注册表 — Hermes 插件目录模式

核心思路:
  启动时扫描 core/engine/providers/ 下所有子目录,
  每个子目录的 __init__.py 被 import 时会自动调用 register_provider()。

  新增提供商 = 在 providers/ 下新建一个文件夹, 扔一个 __init__.py。
  无需修改本文件或任何已有代码。

向后兼容:
  provider_profiles.py 仍是公共入口, 重新导出本模块全部 API。
"""

from __future__ import annotations

import importlib
import logging
import pkgutil
from pathlib import Path
from typing import Dict, List, Optional

from .provider_base import ProviderProfile, OMIT_TEMPERATURE  # noqa: F401

logger = logging.getLogger(__name__)


class _ProviderRegistry:
    """档案注册表 — hermes providers/__init__.py 的注册表核心"""

    def __init__(self) -> None:
        self._profiles: Dict[str, ProviderProfile] = {}
        self._order: List[str] = []
        self._aliases: Dict[str, str] = {}

    def register(self, profile: ProviderProfile) -> ProviderProfile:
        """注册/覆盖 (last-writer-wins, 同名后注册者赢 — hermes 同款)"""
        old = self._profiles.get(profile.name)
        if old is not None:
            for a in old.aliases:
                self._aliases.pop(a, None)
        self._profiles[profile.name] = profile
        if profile.name not in self._order:
            self._order.append(profile.name)
        for a in profile.aliases:
            self._aliases[a] = profile.name
        return profile

    def get(self, name: str) -> Optional[ProviderProfile]:
        name = name.lower()
        return self._profiles.get(self._aliases.get(name, name))

    def list(self) -> List[ProviderProfile]:
        return [self._profiles[n] for n in self._order if n in self._profiles]

    def available_profiles(self) -> List[ProviderProfile]:
        return [p for p in self.list() if p.available()]

    def clear(self) -> None:
        self._profiles.clear()
        self._order.clear()
        self._aliases.clear()


_registry = _ProviderRegistry()


def register_provider(profile: ProviderProfile) -> ProviderProfile:
    """外部模块 (插件等) 追加自定义提供商档案的入口"""
    return _registry.register(profile)


def get_profile(name: str) -> Optional[ProviderProfile]:
    return _registry.get(name)


def list_profiles() -> List[ProviderProfile]:
    return _registry.list()


def available_profiles() -> List[ProviderProfile]:
    return _registry.available_profiles()


def route(model: str = "") -> Optional[ProviderProfile]:
    """模型名 → 档案。

    规则 (对齐 llm_backend.get_active_provider 既有行为):
      0. 供应商 slug 形态 (含 '/', 如 "deepseek/deepseek-v4-flash") 是
         model_passthrough 档案 (OpenRouter) 的专属语法 → 优先路由到首个
         可用 passthrough 档案, 防关键字子串抢占 slug 到原生端点
      1. 已配置档案中, 模型名含 model_keyword 的命中 → 该档案
         (deepseek 仅靠此路径可达, 即使它 fallback_default=False)
      2. 无关键字命中 → 按注册顺序取第一个 fallback_default=True 的
         已配置档案 (默认兜底链 openrouter → agnes, 跳过 deepseek)
      3. 无已配置档案 → None (调用方走 mock)
    """
    avail = _registry.available_profiles()
    if not avail:
        return None
    m = (model or "").lower()
    if "/" in m:
        # 多个 passthrough 档案时，优先命中 model_keyword 的（如 local_qwen4
        # keyword="qwen4" 应优于 freellmapi keyword=""），再退回第一个 passthrough。
        for p in avail:
            if p.model_passthrough and p.model_keyword and p.model_keyword in m:
                return p
        for p in avail:
            if p.model_passthrough:
                return p
        # 无 passthrough 档案可用 (如 deepseek-only 配置) → 落入下方 keyword/fallback 链
    # 0.5 精确档案名/别名优先: 防先注册的短关键字 (agnes) 抢占后注册的长名 (agnes-new)。
    # model_passthrough=False 的档案发请求用 default_model_effective(), target 仅用于路由,
    # 故传 provider 名选中档案不会把该名误发给上游。
    for p in avail:
        if m == p.name.lower() or m in {str(a).lower() for a in (p.aliases or ())}:
            return p
    for p in avail:
        if p.model_keyword and p.model_keyword in m:
            return p
    for p in avail:
        if p.fallback_default:
            return p
    # 无 fallback_default 档案可达 (如 deepseek-only 配置 + 非 ds 模型) → None,
    # 精确对齐旧 get_active_provider 的 "none" (调用方走 mock)。
    return None


def display_name_for(profile_name: str) -> str:
    p = _registry.get(profile_name)
    return p.display() if p else profile_name


# ============================================================
# 自动发现: 扫描 core/engine/providers/ 下的行为型厂商 (仅 local)
# ============================================================
# 纯知识厂商 (agnes/deepseek/glm/openrouter) 已迁至 plugins/ 下 bundled 插件,
# 走 plugin_registry._bridge_llm_profiles 统一注册。本扫描只保留 local (子类化
# 行为覆写, 走不了纯声明插件门)。

def _discover_builtin_providers() -> int:
    """扫描 providers/ 子目录 (当前仅 local/) + 桥接 bundled LLM 插件档案。

    - 纯知识厂商 (agnes/deepseek/glm/openrouter) 已迁至 plugins/ 下 bundled 插件,
      经 plugin_registry._bridge_llm_profiles 映射进本注册表 — 保持"import 即注册"的
      旧契约, 测试与 llm_backend 零改动。
    - local/ 留内置 (子类化行为覆写, 走不了纯声明插件门), 扫描直接 import。

    Returns: 成功导入的插件数量 (local 目录命中数; bundled 插件经桥接额外注册, 不计入)。
    """
    providers_dir = Path(__file__).parent / "providers"
    if providers_dir.is_dir():
        for _finder, mod_name, _ispkg in sorted(pkgutil.iter_modules([str(providers_dir)])):
            if mod_name.startswith("_"):
                continue
            try:
                importlib.import_module(f".providers.{mod_name}", package=__package__)
                logger.info("加载内置提供商插件: %s", mod_name)
            except Exception as e:
                logger.warning("加载提供商插件 %s 失败: %s", mod_name, e)

    # 桥接 bundled LLM 插件档案 (agnes/deepseek/glm/openrouter) 进本注册表
    try:
        from core.plugin_registry import _bridge_bundled_llm_profiles
        _bridge_bundled_llm_profiles()
    except Exception as e:
        logger.warning("bundled LLM 插件桥接失败: %s", e)
    return 0


# 模块加载时自动发现 (先 local 扫描, 再 bundled 插件桥接)
_DISCOVERED_COUNT = _discover_builtin_providers()
logger.info("内置提供商插件: 注册 %d 个 (%s)", _DISCOVERED_COUNT,
            ", ".join(p.name for p in _registry.list()) or "无")


# ============================================================
# 重新导出全部 API (让 provider_profiles.py 变成薄兼容层)
# ============================================================

__all__ = [
    "ProviderProfile", "OMIT_TEMPERATURE",
    "register_provider", "get_profile", "list_profiles",
    "available_profiles", "route", "display_name_for",
]
