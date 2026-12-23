"""本地 Ollama / LM Studio 提供商插件 (OpenAI 兼容, http://127.0.0.1:1234)

模型示例: qwen/qwen3.5-9b (思考型, content 空时用 reasoning_content 兜底)。
本地端点无需真实凭据: 客户端构造时填占位 api_key。

**自动检测启用** (2026-10-01):
  默认不注册 — local 档案 model_passthrough=True + available() 恒 True,
  会抢走 "deepseek/..." 等 slug 路由的 keyword 命中, 污染全局 provider 语义
  (回归 test_provider_hermes_style 5 失败的根因)。

  现在: 启动时探一次 Ollama / LM Studio /models 端点 — 端点活着且加载了
  qwen 系列模型才注册本档案。端点没起 (绝大多数环境/CI/测试) → 不注册,
  零全局影响。用户跑起 LM Studio 后重启 agent 即自动带上本地模型。
"""

import json
import logging
import os
import time

from core.engine.provider_base import ProviderProfile
from core.engine.provider_registry import register_provider

logger = logging.getLogger(__name__)


def _ollama_has_qwen(base_url: str = "", timeout: float = 2.0) -> bool:
    """探 Ollama/LM Studio /models 端点, 有任一 qwen 模型 → True。

    失败 (端点没起 / 超时 / 无模型 / 解析错误) → False, 本档案不注册。
    """
    base = (base_url or "http://127.0.0.1:1234/v1").rstrip("/")
    try:
        import urllib.request
        req = urllib.request.Request(
            base + "/models", headers={"Accept": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode())
        items = data if isinstance(data, list) else data.get("data", [])
        names = [str(m.get("id", "")) for m in items if isinstance(m, dict)]
        # 有任一 qwen 模型 (LM Studio 装了 qwen3.5 系列) 才视为可用
        return any("qwen" in n.lower() for n in names)
    except Exception as e:
        logger.debug("本地 Ollama/LM Studio 检测: %s 不可达 (%s)", base, e)
        return False


# ponytail 2026-10-05: 放宽探测门 — 端点可达 + 有任意模型即注册 (非 qwen 限定)。
# 旧 _ollama_has_qwen 要求模型列表含 "qwen" 字样; 本地跑 llama/mistral 等非 qwen
# 模型时档案不进注册表 → 路由不到 → "连不上"。本函数不再限定 qwen。
# available() 加 TTL 缓存: 30s 内复用注册时的探测结果, 避免每次调用探 /models 2s 超时。
_TTL = 30.0
_probe_cache: dict = {"ts": 0.0, "ok": False, "url": ""}


def local_base_url_alive(base_url: str = "", timeout: float = 2.0, *,
                         use_cache: bool = True) -> bool:
    """探 Ollama/LM Studio /models 端点, 可达且返回任一模型 → True。

    use_cache=True 时 30s 内同 base_url 复用上次结果 (防运行时反复探超时)。
    失败 (端点没起 / 超时 / 无模型 / 解析错误) → False, 本档案不可用。
    """
    global _probe_cache
    base = (base_url or os.environ.get("OLLAMA_BASE_URL") or "http://127.0.0.1:1234/v1").rstrip("/")
    now = time.monotonic()
    if use_cache and _probe_cache["url"] == base and (now - _probe_cache["ts"]) < _TTL:
        return _probe_cache["ok"]
    try:
        import urllib.request
        req = urllib.request.Request(
            base + "/models", headers={"Accept": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode())
        items = data if isinstance(data, list) else data.get("data", [])
        ok = any(isinstance(m, dict) and str(m.get("id", "")).strip() for m in items)
        _probe_cache.update(ts=now, ok=ok, url=base)
        return ok
    except Exception as e:
        _probe_cache.update(ts=now, ok=False, url=base)
        logger.debug("本地 Ollama/LM Studio 检测: %s 不可达 (%s)", base, e)
        return False


class LocalOllamaProfile(ProviderProfile):
    """本地 Ollama — 覆写 available (可达才启用) 与 create_client (占位 key)。"""

    def available(self) -> bool:
        # ponytail 2026-10-05: 改用 TTL 缓存探测 (30s 内复用), 避免每次 LLM 调用
        # 都探 /models 2s 超时 — LM Studio 没起时表现为反复"连不上"。
        # 探测结果 ok 含"有任意模型"判定 (local_base_url_alive), 非 qwen 限定。
        return local_base_url_alive(self.base_url_effective())

    def create_client(self, **client_kwargs):
        # openai SDK 3.x 构造 AsyncOpenAI 必须有 api_key; Ollama 服务端不校验,
        # 填占位值让客户端构造通过。直接构造并返回, 不回落标准客户端路径。
        if not client_kwargs.get("api_key"):
            client_kwargs["api_key"] = "ollama"
        import openai
        return openai.AsyncOpenAI(**client_kwargs)


profile = LocalOllamaProfile(
    name="local",
    display_name="本地Ollama",
    description="本地 Ollama/LM Studio (OpenAI 兼容, 自动检测, 无需 API key)",
    aliases=("ollama", "local-llm"),
    env_vars=(),
    base_url_env="OLLAMA_BASE_URL",
    base_url="http://127.0.0.1:1234/v1",
    model_env="OLLAMA_MODEL",
    default_model="qwen/qwen3.5-9b",
    # ponytail 2026-10-05: model_keyword 放宽 — 旧值 "qwen" 太严, 本地非 qwen 模型
    # (llama/mistral...) 无法路由到本档案 → 用户"切本地模型失败"。
    # 改为 "local" 关键字: 模型名含 "local/" 前缀 (如 local/llama-3-8b) 即命中本档案;
    # model_passthrough=True 保留, Ollama 任意模型名透传 (qwen/llama/... 都能跑)。
    model_keyword="local",
    force_non_stream=True,  # 本地小模型非流式更稳
    client_attr="local_client",
    model_attr="local_model",
    use_flag_attr="_use_local_backend",
    model_passthrough=True,  # 请求透传调用方 model (本地多模型按需切换)
    fallback_default=False,  # 仅关键字可达, 不做默认兜底
    reasoning_fallback=True,  # 思考型: content 空时用 reasoning_content
    supports_health_check=True,
    default_max_tokens=4096,
    fallback_models=("qwen/qwen3.5-9b",),
)

# 仅当本地端点可达且加载了模型时才注册 — 端点没起 (CI/测试/多数环境) 时
# 本档案完全不进 provider 注册表, 零全局路由污染。
# ponytail 2026-10-05: 探测门放宽 — 旧 _ollama_has_qwen 要求端点活着**且**模型列表
# 含 "qwen" 字样才注册; 本地跑非 qwen 模型时档案不进注册表 → 路由不到 → "连不上"。
# 现在: 端点可达 + 有任意模型即注册 (local_base_url_alive)。测试宇宙
# conftest 设 LLM_LOCAL_DISABLED=1 (在 import 前生效), 永不注册。
_LLM_LOCAL_FORCE = os.environ.get("LLM_LOCAL_ENABLED", "") == "1"
_LLM_LOCAL_DISABLED = os.environ.get("LLM_LOCAL_DISABLED", "") == "1"
if not _LLM_LOCAL_DISABLED and (_LLM_LOCAL_FORCE or local_base_url_alive()):
    register_provider(profile)
