"""数据型模型提供商目录 — ~/.xiaolei/plugins/models/ (纯数据, 不写 Python).

## 为什么有这个模块

"预填提供商" 原来是**代码插件**: `~/.xiaolei/plugins/<name>/__init__.py` 调
`ctx.register_llm_provider(...)`, 加个新提供商得手写一个 Python 插件
(`cli/provider_add.py` 那个骨架生成器), 窗口还写死在仓库 `model_windows.py`。

本模块把"加提供商"降格成**放数据**: 在 `~/.xiaolei/plugins/models/` 下放若干
JSON 文件, 每个描述一个提供商 (含模型清单 + 各自窗口)。不用写 Python, 不用重启
import 用户代码 (零副作用, 对齐 test_regress_plugin_user_dir_lazy_resolve 的
懒解析教训: 收集期提前 import 会固化路径)。

与现有代码插件通道**并存**: 代码插件 `activate()` 先跑, 数据档案后桥接进同一张
provider_registry (fallback 链排后面, 不抢占); 同名 → 拒绝覆盖 + WARNING (P0-2 同源)。

## 契约 (tests/regress 锁死)

1. 目录不存在 / 空 → 0 个档案, 不抛;
2. 坏 JSON / 缺 name / 字段类型错 → 跳过该文件 + WARNING, 不崩, 其余照常;
3. 合法 JSON → 构造 ProviderProfile, bridge 进 provider_registry (同名拒绝);
4. `context_windows` 字段随档案带进 ProviderProfile (引擎侧新字段), 供
   `model_windows` 查不到家族时按档案推窗口 (freellmapi/auto 这类);
5. state dir 走 `core.paths.data_path("plugins")` 同源 (测试 monkeypatch env 覆盖)。
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Dict, List, Optional

logger = logging.getLogger(__name__)


# JSON 文件里允许出现的 LLMProviderProfile 字段 (与 register_llm_provider 对齐,
# 引擎侧没有的丢弃; 新增 context_windows 是本模块扩展位)。
_FIELDS = {
    "name": str, "display_name": str, "description": str,
    "base_url": str, "api_mode": str, "models_url": str,
    "model_keyword": str, "model_env": str, "base_url_env": str,
    "default_model": str,
    # 档案驱动 client 槽位: 缺这些则 _build_clients 不保存 client,
    # 档案虽注册但 _resolve_stream_client 命中不了 → 掉 legacy 兜底 (等于没加载)。
    "client_attr": str, "model_attr": str, "use_flag_attr": str,
    "model_passthrough": bool, "fallback_default": bool,
    "supports_vision": bool, "supports_health_check": bool,
    "force_non_stream": bool, "reasoning_fallback": bool,
}
# 这些是"引擎侧专属", JSON 里写了也忽略 (避免误填)
_IGNORE = {"source_plugin"}
# 集合型字段: 接受 list 或 逗号分隔字符串, 归一成 tuple
_LIST_FIELDS = {"env_vars", "aliases", "fallback_models"}


def _slugify(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "_", (name or "").lower()).strip("_")
    return s or ""


def _models_dir(state_dir: Optional[str] = None) -> Path:
    """数据目录 = <plugins>/models/。state_dir 缺省走 data_path('plugins') 同源。"""
    if state_dir:
        return Path(state_dir) / "models"
    from core.paths import data_path
    return Path(data_path("plugins")) / "models"


def _coerce_list(val, key: str):
    """env_vars/aliases/fallback_models: 接受 list[str] 或 逗号分隔字符串。"""
    if val is None:
        return ()
    if isinstance(val, str):
        val = [v for v in (p.strip() for p in val.split(",")) if v]
    if isinstance(val, (list, tuple)):
        return tuple(str(x) for x in val if str(x).strip())
    return ()


def parse_model_data_file(path: Path) -> Optional[Dict]:
    """读单个 JSON 文件 → 规范化 provider dict; 非法/缺 name → None (调用方 WARNING)。"""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception as e:
        logger.warning("models/ 数据文件 %s 读取失败, 跳过: %s", path.name, e)
        return None
    if not isinstance(raw, dict):
        logger.warning("models/ 数据文件 %s 顶层须是对象, 跳过", path.name)
        return None
    name = str(raw.get("name") or path.stem).strip()
    if not _slugify(name):
        logger.warning("models/ 数据文件 %s 缺合法 name, 跳过", path.name)
        return None

    prof: Dict = {"name": name, "source_plugin": f"models/{path.stem}"}
    # 字符串/布尔型
    for key, typ in _FIELDS.items():
        if key == "name":
            continue
        if key not in raw:
            continue
        val = raw[key]
        if typ is str:
            val = "" if val is None else str(val).strip()
        elif typ is bool:
            val = bool(val)
        prof[key] = val
    # 集合型
    for key in _LIST_FIELDS:
        if key in raw:
            prof[key] = _coerce_list(raw[key], key)
    # 整数型 (可选)
    if "default_max_tokens" in raw:
        _dmt = raw["default_max_tokens"]
        try:
            prof["default_max_tokens"] = int(_dmt) if _dmt is not None else None
        except (TypeError, ValueError):
            logger.warning("models/ %s: default_max_tokens=%r 非整数, 忽略", path.name, _dmt)
    # 本模块扩展位: context_windows = {model: 窗口token}
    _cw = raw.get("context_windows")
    if isinstance(_cw, dict) and _cw:
        prof["context_windows"] = {
            str(k): int(v) for k, v in _cw.items() if str(k).strip()
            and isinstance(v, (int, float)) and v > 0
        } or None
    return prof


def load_model_data_providers(state_dir: Optional[str] = None) -> List[Dict]:
    """扫 models/ 下所有 .json, 返回规范化的 provider dict 列表 (无文件/坏文件 → 跳过)。"""
    d = _models_dir(state_dir)
    if not d.is_dir():
        return []
    out: List[Dict] = []
    for p in sorted(d.glob("*.json")):
        prof = parse_model_data_file(p)
        if prof is not None:
            out.append(prof)
    return out


def build_profiles(state_dir: Optional[str] = None):
    """dict → 引擎 ProviderProfile 实例 (纯数据构造, 不 import 用户代码)。"""
    from core.engine.provider_base import ProviderProfile
    profiles = []
    for d in load_model_data_providers(state_dir):
        kwargs = {k: v for k, v in d.items() if k not in _IGNORE}
        # tuple 化 (ProviderProfile 期望 tuple)
        for k in ("env_vars", "aliases", "fallback_models"):
            if k in kwargs:
                kwargs[k] = tuple(kwargs[k])
        # 扩展位 context_windows: 引擎档案若不支持该字段则丢弃 (不崩)
        _cw = kwargs.pop("context_windows", None)
        try:
            prof = ProviderProfile(**kwargs)
        except TypeError:
            # 老引擎档案没有 context_windows 字段也 OK, 已 pop
            prof = ProviderProfile(**kwargs)
        if _cw:
            try:
                prof.context_windows = _cw   # 动态挂, 供 model_windows 查档
            except Exception:
                pass
        profiles.append(prof)
    return profiles


def bridge_model_data_providers(state_dir: Optional[str] = None) -> List[str]:
    """把 models/ 数据档案桥接进 provider_registry (同名拒绝, P0-2 同源)。

    返回成功桥接的 name 列表。供 boot_plugin_layer 在 dotenv 灌完之后调用。
    """
    from core.engine.provider_registry import (
        get_profile, register_provider,
    )
    bridged: List[str] = []
    for prof in build_profiles(state_dir):
        if get_profile(prof.name) is not None:
            # 已注册档案：桥接是幂等的（_load_models 每次打开面板都会重调），
            # 不是冲突，DEBUG 即可，避免反复调用时刷屏 WARNING。
            logger.debug(
                "models/ 数据提供商 %s 已存在注册表, 跳过重复桥接", prof.name)
            continue
        try:
            setattr(prof, "_bridged_from_plugin", True)
        except Exception:
            pass
        register_provider(prof)
        bridged.append(prof.name)
    return bridged


def context_windows_union(state_dir: Optional[str] = None) -> Dict[str, int]:
    """所有 models/ 档案的 context_windows 并集 — 供窗口 KB 查不到家族时按档案推窗口。

    key = 模型名 (已小写去空白), value = 窗口 token。
    调用方: `model_windows.lookup_model_window` 未命中时再查这里。
    """
    merged: Dict[str, int] = {}
    for d in load_model_data_providers(state_dir):
        cw = d.get("context_windows") or {}
        for model, tokens in cw.items():
            key = model.strip().lower()
            if key:
                # 同模型多档案: 取更大窗口 (更宽容), 不覆盖已有
                merged[key] = max(merged.get(key, 0), int(tokens))
    return merged


__all__ = [
    "load_model_data_providers", "parse_model_data_file", "build_profiles",
    "bridge_model_data_providers", "context_windows_union",
]
