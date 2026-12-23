"""用户 LLM 提供商插件骨架生成 — "添加即能用" (千问场景)

写一个最小插件到用户插件目录 (~/.xiaolei/plugins/<name>/),
含 plugin.yaml + __init__.py (调 ctx.register_llm_provider)。
下次启动 boot_plugin_layer → _bridge_llm_profiles 自动并入 provider_registry,
模型选择器 / pp.route 即可见该提供商 (样例: ~/.xiaolei/plugins/agnes/, gemma/ 等)。

设计要点 (对齐 AGENTS.md 用户插件懒解析):
  - 不直接 import 模块 — 只写文件 (boot 时才 import, 避免收集期副作用)
  - 目标目录已存在同名插件 → 拒绝覆盖 (P0-2 同源: 内置/已注册同名保护)
  - 字段全部来自 LLMProviderProfile 窄接口 (plugin_registry.register_llm_provider)
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Dict, Optional


def _user_plugins_dir() -> Path:
    env = os.environ.get("XIAOLEI_USER_PLUGINS_DIR")
    if env:
        return Path(env)
    from core.paths import data_path
    return Path(data_path("plugins"))


def generate_provider_model_data(
    name: str,
    *,
    base_url: str = "",
    env_vars: str = "MY_API_KEY",
    display_name: str = "",
    model_keyword: str = "",
    default_model: str = "",
    fallback_models: str = "",
    model_env: str = "",
    base_url_env: str = "",
    model_passthrough: bool = False,
    context_windows: Optional[Dict[str, int]] = None,
    models_url: str = "",
    target_dir: Optional[Path] = None,
) -> Dict[str, str]:
    """生成**数据型**提供商文件 → ~/.xiaolei/plugins/models/<name>.json (纯数据, 不写 Python)。

    与 generate_provider_plugin (代码插件骨架) 并存: 数据通道更轻 — 放个 JSON 就行,
    启动 boot_plugin_layer → model_data_registry.bridge_model_data_providers 自动并入。
    重启后 /model 里即可见。

    fallback_models / env_vars 接受逗号分隔字符串。context_windows = {模型: 窗口token}
    (可选, 窗口 KB 查不到家族时按此推窗口, 治 freellmapi/auto 掉 12000 的同类问题)。
    """
    n = _slugify(name)
    fb = [v.strip() for v in (fallback_models or "").split(",") if v.strip()]
    ev = [v.strip() for v in (env_vars or "MY_API_KEY").split(",") if v.strip()]
    doc: Dict = {
        "name": n,
        "display_name": display_name.strip() or n.title(),
        "base_url": base_url.strip(),
        "env_vars": ev,
        "model_keyword": model_keyword.strip(),
        "model_passthrough": bool(model_passthrough),
        "fallback_default": True,
        "default_model": default_model.strip(),
        "fallback_models": fb,
    }
    if model_env.strip():
        doc["model_env"] = model_env.strip()
    if base_url_env.strip():
        doc["base_url_env"] = base_url_env.strip()
    if models_url.strip():
        doc["models_url"] = models_url.strip()
    if context_windows:
        doc["context_windows"] = {str(k): int(v) for k, v in context_windows.items() if int(v) > 0}

    base = Path(target_dir) if target_dir else _user_plugins_dir()
    models_dir = base / "models"
    models_dir.mkdir(parents=True, exist_ok=True)
    target = models_dir / f"{n}.json"

    target.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {
        "path": str(target),
        "name": n,
        "env_vars": ev,
        "message": (
            f"已生成数据型提供商 `{n}` → {target}\n"
            f"下一步:\n"
            f"  1. 设置凭据: /config set {ev[0]} <你的key>\n"
            f"  2. 重启 agent (boot 自动并入 models/ 数据通道, 无需写 Python)\n"
            f"  3. /model 里即可见 {doc['display_name']} 的模型"
        ),
    }




def _slugify(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "_", (name or "").lower()).strip("_")
    return s or "provider"


def _init_py_template(p: Dict[str, str]) -> str:
    """生成 register_llm_provider 调用 (字段按值类型拼, 空值省略)。"""
    env_vars = p.get("env_vars") or "MY_API_KEY"
    lines = [
        f'"""用户 LLM 提供商: {p.get("display_name") or p["name"]} (自动生成)"""',
        "",
        "def register(ctx):",
        "    ctx.register_llm_provider(",
        f'        name={p["name"]!r},',
    ]
    optional_fields = [
        ("display_name", p.get("display_name")),
        ("description", p.get("description")),
        ("base_url", p.get("base_url")),
        ("env_vars", None),  # 单独处理
        ("model_keyword", p.get("model_keyword")),
        ("default_model", p.get("default_model")),
        ("model_env", p.get("model_env")),
        ("base_url_env", p.get("base_url_env")),
        ("aliases", None),
    ]
    for key, val in optional_fields:
        if key == "env_vars":
            vals = [v.strip() for v in env_vars.split(",") if v.strip()]
            lines.append(f"        env_vars=({', '.join(repr(v) for v in vals)}),")
        elif key == "aliases":
            al = [v.strip() for v in (p.get("aliases") or "").split(",") if v.strip()]
            if al:
                lines.append(f"        aliases=({', '.join(repr(v) for v in al)}),")
        elif val:
            lines.append(f"        {key}={val!r},")
    lines += [
        "    )",
        "",
    ]
    return "\n".join(lines)


def _plugin_yaml(p: Dict[str, str]) -> str:
    return (
        f'name: {p["name"]}\n'
        f'version: "1.0"\n'
        f'description: "{p.get("display_name") or p["name"]} 提供商 (用户添加)"\n'
        "pip_dependencies: []\n"
        "hooks: []\n"
    )


def generate_provider_plugin(
    name: str,
    *,
    base_url: str = "",
    env_vars: str = "MY_API_KEY",
    display_name: str = "",
    model_keyword: str = "",
    default_model: str = "",
    model_env: str = "",
    base_url_env: str = "",
    aliases: str = "",
    target_dir: Optional[Path] = None,
) -> Dict[str, str]:
    """生成用户提供商插件骨架。

    返回 {"path": str, "name": str, "env_vars": str, "message": str}。
    同名插件已存在 → 返回 message 说明拒绝覆盖 (不抛异常, 调用方展示)。
    """
    p = {
        "name": _slugify(name),
        "base_url": base_url.strip(),
        "env_vars": env_vars,
        "display_name": display_name.strip() or _slugify(name).title(),
        "model_keyword": model_keyword.strip(),
        "default_model": default_model.strip(),
        "model_env": model_env.strip(),
        "base_url_env": base_url_env.strip(),
        "aliases": aliases,
    }

    base = Path(target_dir) if target_dir else _user_plugins_dir()
    plugin_dir = base / p["name"]
    init_path = plugin_dir / "__init__.py"

    if init_path.exists():
        return {
            "path": str(init_path),
            "name": p["name"],
            "env_vars": env_vars,
            "message": f"插件 `{p['name']}` 已存在 ({init_path}), 未覆盖。"
                       f"请先删除该目录或改用其它名字。",
        }

    plugin_dir.mkdir(parents=True, exist_ok=True)
    init_path.write_text(_init_py_template(p), encoding="utf-8")
    (plugin_dir / "plugin.yaml").write_text(_plugin_yaml(p), encoding="utf-8")

    return {
        "path": str(plugin_dir),
        "name": p["name"],
        "env_vars": env_vars,
        "message": (
            f"已生成用户提供商插件 `{p['name']}` → {plugin_dir}\n"
            f"下一步:\n"
            f"  1. 设置凭据: /config set {env_vars} <你的key>\n"
            f"  2. 重启 agent (boot_plugin_layer 自动 bridge)\n"
            f"  3. /model 里即可见 {p['display_name']} 的模型"
        ),
    }
