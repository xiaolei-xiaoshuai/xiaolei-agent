"""ProviderProfile 基类 — 从 provider_profiles.py 提取

每个 LLM 提供商的全部知识 (env 变量 / base_url / 默认模型 / 路由关键字 /
流式策略 / 请求扩展点) 集中在一个声明式 ProviderProfile 里。

本模块不含任何注册表逻辑 — 纯数据类 + 方法钩子。
注册与发现见 provider_registry.py。
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field
from typing import Any, Dict, Optional, Tuple

logger = logging.getLogger(__name__)

# Sentinel for "omit temperature entirely" (Kimi: server manages it)
OMIT_TEMPERATURE: object = object()


@dataclass
class ProviderProfile:
    """一个 LLM 提供商的完整档案 (声明式, 不持有客户端/凭据)"""

    name: str
    api_mode: str = "chat_completions"
    display_name: str = ""
    description: str = ""
    signup_url: str = ""
    aliases: tuple = ()
    # env 变量 (按序取第一个非空); 全空 = 该档案不可用
    env_vars: tuple = ()
    # base_url 的 env 覆盖 (空 = 固定用 base_url)
    base_url_env: str = ""
    base_url: str = ""
    # 模型列表端点覆盖 (空 = 用 base_url + "/models")
    models_url: str = ""
    # 默认模型的 env 覆盖 + 默认值
    model_env: str = ""
    default_model: str = ""
    # 模型名含该关键字 → 路由到本档案 (无命中时按注册顺序兜底)
    model_keyword: str = ""
    # 流式路径不可靠的提供商强制走非流式 (对齐 5fe2ee2: Agnes/DeepSeek)
    force_non_stream: bool = False
    # True = 请求透传调用方传的 model (聚合平台, 如 OpenRouter);
    # False = 请求用档案默认模型 (固定端点, 如 DeepSeek/Agnes)。
    model_passthrough: bool = False
    # 档案驱动的 GLMBackend 运行时属性名 (legacy 命名, 测试契约保留):
    client_attr: str = ""
    model_attr: Optional[str] = None
    use_flag_attr: str = ""
    # 无关键字命中时可否做兜底默认 (deepseek 仅靠关键字路由, 不做默认)。
    fallback_default: bool = True
    # content 为空时用 reasoning_content 兜底 (Agnes 思考模型特性)。
    reasoning_fallback: bool = False
    fallback_models: tuple = ()
    # ── External-process providers (auth_type="external_process") ──
    process_command: str = ""
    process_args: tuple = ()
    process_command_env_vars: tuple = ()
    process_args_env_var: str = ""
    # ── P0 新增 ───────────────────────────────────────────────
    # 支持健康检查 (False → doctor 跳过 /models 探测)
    supports_health_check: bool = True
    # 默认 max_tokens 上限 (可为 None = 不限制, 由调用方决定)
    default_max_tokens: int | None = None
    # ── P1 新增字段 (对标 Hermes) ─────────────────────────────
    # 认证类型: api_key | oauth_device_code | oauth_external | copilot | aws_sdk
    auth_type: str = "api_key"
    # 是否支持视觉模型 (tool-result 中的 image content)
    supports_vision: bool = False
    # 是否支持 tool messages 中的 list-type 视觉内容
    supports_vision_tool_messages: bool = True
    # 是否支持 prompt_cache_key (部分 OpenAI compat 端点)
    supports_prompt_cache_key: bool = False
    # base hostname (URL→provider 反查用); 空则从 base_url 派生
    hostname: str = ""
    # 默认请求头 (用于注入 UA 等; fetch_models 会转发)
    default_headers: dict[str, str] = field(default_factory=dict)
    # fixed_temperature: None = 用调用方默认; OMIT sentinal = 不发送
    # (小雷版暂不支持 omit，用 None 兼容)
    fixed_temperature: Any = None
    # 辅助任务便宜模型 (压缩/vision 等辅助调用)
    default_aux_model: str = ""
    # ── 数据通道扩展位 (model_data_registry) ──
    # 该档案自带窗口 {model: token} (JSON context_windows); 窗口 KB 未命中家族时
    # 按此推窗口 (freellmapi/auto 这类虚拟路由名)。动态挂属性, dataclass 不强制。
    # ── 插件桥接标记 ──
    # 插件层桥接进 provider_registry 的档案打此标记，自家重桥静默；
    # 引擎内置或未标记的同名档案冲突仍保留 WARNING（P0-2 保护语义）。
    _bridged_from_plugin: bool = False
    # ── P1 新增 hook ─────────────────────────────────────────
    def display(self) -> str:
        return self.display_name or self.name

    def api_key(self) -> str:
        """第一个非空 env 变量的值; 没有 = 档案不可用"""
        for var in self.env_vars:
            v = os.getenv(var, "")
            if v:
                return v
        return ""

    def base_url_effective(self) -> str:
        if self.base_url_env:
            return os.getenv(self.base_url_env, self.base_url) or self.base_url
        return self.base_url

    def default_model_effective(self) -> str:
        if self.model_env:
            return os.getenv(self.model_env, self.default_model) or self.default_model
        return self.default_model

    def available(self) -> bool:
        return bool(self.api_key())

    # ── P0: 动态模型发现 ──────────────────────────────────────
    def fetch_models(
        self, *, api_key: str | None = None, base_url: str | None = None,
        timeout: float = 8.0,
    ) -> list[str] | None:
        """从 /models 端点拉取实时模型列表。

        Resolution order (对齐 Hermes):
          1. caller 传的 custom base_url → {base_url}/models
          2. self.models_url (显式覆盖)
          3. self.base_url + "/models" (标准 OpenAI compat)

        Returns None on failure (caller falls back to fallback_models)。
        """
        caller_base = (base_url or "").strip()
        effective_base = caller_base or self.base_url
        custom_base = bool(caller_base) and (
            caller_base.rstrip("/") != (self.base_url or "").rstrip("/")
        )
        if custom_base:
            url = caller_base.rstrip("/") + "/models"
        else:
            url = (self.models_url or "").strip()
            if not url:
                if not effective_base:
                    return None
                url = effective_base.rstrip("/") + "/models"

        if not self.supports_health_check or not url:
            return None

        import urllib.error
        api_key_used = api_key or self.api_key()
        ua = "xiaolei-agent/1.0 (https://github.com/xiaolei/agent)"
        browser_ua = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                      "AppleWebKit/537.36 (KHTML, like Gecko) "
                      "Chrome/120.0.0.0 Safari/537.36")
        headers_list = [
            {"Authorization": f"Bearer {api_key_used}",
             "Accept": "application/json",
             "User-Agent": ua},
            {"Authorization": f"Bearer {api_key_used}",
             "Accept": "application/json",
             "User-Agent": browser_ua},
        ]
        for _h in headers_list:   # default_headers 对每个 UA 尝试都生效
            _h.update(self.default_headers)
        for headers in headers_list:
            try:
                req = urllib.request.Request(url, headers=headers)
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    data = resp.read()
                response = json.loads(data.decode())
                items = response if isinstance(response, list) else response.get("data", [])
                return [m["id"] for m in items
                        if isinstance(m, dict) and "id" in m]
            except urllib.error.HTTPError as exc:
                if exc.code == 403:
                    continue
                return None
            except Exception:
                return None
        return None

    # ── P1: 请求扩展点 ────────────────────────────────────────
    def prepare_messages(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """提供商特定消息预处理 (如工具格式调整)。默认 pass-through。"""
        return list(messages)

    def build_extra_body(
        self, *, session_id: str | None = None, **context: Any
    ) -> dict[str, Any]:
        """提供商特定 extra_body 字段 (如 OpenRouter 的 reasoning config)。

        XIAOLEI_THINKING_BUDGET env 若为正整数，注入 thinking_budget_tokens；
        空串/非数字 → 不注入（走服务端默认）。
        """
        extra: dict[str, Any] = {}
        budget = os.environ.get("XIAOLEI_THINKING_BUDGET", "").strip()
        if budget.isdigit():
            extra["thinking_budget_tokens"] = int(budget)
        return extra

    def build_api_kwargs_extras(
        self,
        *,
        reasoning_config: dict | None = None,
        **context: Any,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """提供商特定 kwargs 拆分: (extra_body_additions, top_level_kwargs)。

        某些提供商把 reasoning config 放 extra_body (OpenRouter),
        某些放顶层 api_kwargs (Kimi 的 reasoning_effort)。
        默认: ({}, {})。
        """
        return {}, {}

    def get_hostname(self) -> str:
        """返回 base hostname (URL→provider 反查用)。"""
        if self.hostname:
            return self.hostname
        if self.base_url:
            from urllib.parse import urlparse
            return urlparse(self.base_url).hostname or ""
        return ""

    def default_vision_model(self) -> str | None:
        """返回默认视觉模型 ID; None = 走 caller 默认。"""
        return None

    def resolve_aux_model(self, *, vision: bool = False) -> str:
        """返回辅助任务的便宜模型 ID; "" = 无可用。"""
        return self.default_aux_model or ""

    def create_client(self, **client_kwargs: Any) -> Any | None:
        """返回自定义客户端或 None (用标准 OpenAI 客户端)。"""
        return None  # type: ignore[return-value]

    def ensure_ready(self) -> bool:
        """调用前就绪门: 默认恒真; 需拉起本地服务的档案覆写为阻塞等待。

        调用方契约: 必须经 asyncio.to_thread 调用 (实现可能阻塞数分钟)。"""
        return True

    def get_max_tokens(self, model: str | None) -> int | None:
        """返回该模型的最大 token 限制。None = 不限制 (用调用方默认)。"""
        return self.default_max_tokens

    def supported_reasoning_efforts(self, model: str | None) -> tuple[str, ...] | None:
        """声明该提供商支持的 reasoning_effort 级别。

        三态语义:
          - None   = 未知/未声明, transport 保持默认词表
          - ()     = 明确不支持, transport 必须省略 reasoning 字段
          - tuple  = 明确的级别列表, transport 在此范围内 clamp
        """
        return None
