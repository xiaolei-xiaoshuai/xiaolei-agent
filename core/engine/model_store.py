"""用户级模型选择持久化 — 对齐 hermes ~/.hermes/auth.json 的"模型选择"职责。

根因 (2026-09-20 审计): model_picker 过去只写仓库内 config/app_config.json,
而运行时 LLM 后端根本不读该文件 (llm_backend 只认 MODEL 环境变量 + 内置 fallback),
导致"切换提供商/模型"对下一次运行不生效 — 用户态没有模型选择状态。

现在: 选择落在用户目录 ~/.xiaolei/model_selection.json (测试经 XIAOLEI_STATE_DIR 重定向):
    {"model": "deepseek-chat", "provider": "deepseek", "ts": 1234567890.0}

解析优先级 (llm_backend.DEFAULT_MODEL):
    1. model_selection.json (用户通过 picker 明确选择, 最新意图, 权威)
    2. MODEL 环境变量 (OS env 或仓库 .env)
    3. 内置 fallback 默认 (FallbackLLMConfig.default_model)
"""
from __future__ import annotations

import json
import time
from typing import Optional, Tuple

from core.paths import state_dir

SELECTION_NAME = "model_selection.json"


def selection_path():
    return state_dir() / SELECTION_NAME


def load_selection() -> Tuple[Optional[str], str]:
    """返回 (model, provider)；无选择/损坏 → (None, "")。永不抛异常。"""
    p = selection_path()
    if not p.exists():
        return None, ""
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(d, dict):
            m = d.get("model")
            prov = d.get("provider", "")
            return (str(m) if m else None), str(prov)
    except Exception:
        pass
    return None, ""


def save_selection(model: str, provider: str = ""):
    """持久化用户模型选择 (picker 调用)。返回落盘路径。"""
    p = selection_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(
        json.dumps({"model": model, "provider": provider, "ts": time.time()},
                   ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return p
