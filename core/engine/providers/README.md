# 提供商目录 (行为型厂商 + bundled 插件桥接)

## 厂商注册的两条路 (2026-10-04 统一后)

| 厂商类型 | 注册入口 | 位置 | 说明 |
|---|---|---|---|
| **纯知识厂商** (agnes/deepseek/glm/openrouter) | `ctx.register_llm_provider` bundled 插件 | `plugins/<name>/` | 经 `provider_registry` import 期自动桥接, 走插件 LLM 门 (19 字段全透传) |
| **行为型厂商** (local) | `register_provider(ProviderProfile 子类)` 自动扫描 | `core/engine/providers/<name>/` | 子类化 `available()` / `create_client()`, 走不了纯声明插件门 |
| **用户自有厂商** | `ctx.register_llm_provider` 用户插件 | `~/.xiaolei/.../plugins/<name>/` | 走插件 LLM 门, 同名撞内置 → 拒绝覆盖 + WARNING |

加厂商 = 在 `plugins/<name>/` 建 `plugin.yaml` + `__init__.py` (纯知识) 或
`core/engine/providers/<name>/` 建 `__init__.py` (行为型, 需子类化)。

## local 目录 (当前仅 local)

`local/__init__.py` 的 `LocalOllamaProfile` 子类化了 `ProviderProfile` (覆写
`available()` 探测 Ollama/LM Studio /models 端点 + `create_client()` 填占位 key),
且条件注册 (端点活着且有 qwen 模型才注册), 故留内置不走插件门。

## 路由规则 (pp.route(model))

1. 模型名含 `/` → 优先路由到 `model_passthrough=True` 档案 (openrouter)
2. 含 `model_keyword` → 对应档案
3. 无命中 → 注册序第一个 `fallback_default=True` 的已配置档案 (agnes → openrouter)
4. 无可用档案 → None (走 mock)
