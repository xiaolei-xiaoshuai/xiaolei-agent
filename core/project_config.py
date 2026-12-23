"""项目级配置覆盖（2026-12-20）。

同一个 agent 在不同项目里干活时，模型/参数应当能跟着项目走。本模块是配置
的**单一读取来源**：全局 ``config/app_config.json`` 为底，目标项目里的
``<cwd>/.xiaolei/config.json`` 深合并覆盖（只覆盖出现的键，其余继承全局）。

设计约束：
  · 不写 ``os.environ`` —— 覆盖只对走本模块的读点生效，绝不污染子进程 /
    第三方库；写操作（如 /model 切换）仍写全局 app_config.json，项目层只读。
  · 门控 ``XIAOLEI_PROJECT_CONFIG=0/off/false/no`` 回滚到旧行为（只读全局）。
  · ``XIAOLEI_PROJECT_CONFIG_FILE`` 可显式指定项目配置文件（绝对路径或 ~）。
  · 缺文件 / 坏 JSON 静默回退全局，不抛异常、不阻塞启动。
  · 配置在 import 期由各读点取一次（与全局配置既有行为一致）；同一进程内
    切换 cwd 不会重读，跨项目请各起一个进程（CLI 每个项目一个会话的常态）。
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict, Optional

from .paths import safe_cwd

_APP_CONFIG_PATH = Path(__file__).resolve().parent.parent / "config" / "app_config.json"


def _env_on(name: str, default: bool = True) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() not in ("0", "off", "false", "no")


def _read_json(path: Path) -> Dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def _deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    """递归合并：override 出现的键覆盖 base；两个都是 dict 时继续下钻。"""
    out = dict(base)
    for key, val in override.items():
        if isinstance(val, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], val)
        else:
            out[key] = val
    return out


def _resolve_cwd(cwd: Optional[str]) -> str:
    if cwd:
        try:
            return str(Path(os.path.expanduser(cwd)).resolve())
        except OSError:
            return cwd
    return safe_cwd()


def project_config_path(cwd: Optional[str] = None) -> Path:
    """项目配置文件路径：env 显式指定优先，否则 <cwd>/.xiaolei/config.json。"""
    raw = (os.environ.get("XIAOLEI_PROJECT_CONFIG_FILE") or "").strip()
    if raw:
        return Path(os.path.expanduser(raw))
    return Path(_resolve_cwd(cwd)) / ".xiaolei" / "config.json"


def load_app_config(cwd: Optional[str] = None) -> Dict[str, Any]:
    """单一来源：全局配置 + 项目覆盖（门控开时）深合并后的完整 dict。"""
    base = _read_json(_APP_CONFIG_PATH)
    if not _env_on("XIAOLEI_PROJECT_CONFIG"):
        return base
    return _deep_merge(base, _read_json(project_config_path(cwd)))


def load_app_config_llm(cwd: Optional[str] = None) -> Dict[str, Any]:
    """llm 段快捷入口（llm_backend / context_budget 等读点统一走这里）。"""
    llm = load_app_config(cwd).get("llm")
    return llm if isinstance(llm, dict) else {}


def get_config_value(key: str, default: Any = None, cwd: Optional[str] = None) -> Any:
    """点分隔键查询，如 ``llm.default_model``；缺键返回 default。"""
    cur: Any = load_app_config(cwd)
    for part in key.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return default
        cur = cur[part]
    return cur


def current_project_id(cwd: Optional[str] = None) -> str:
    """当前工作目录的项目标识 — 会话/记忆按项目隔离的公共锚点。

    复用 project_memory.project_id_for（slug + 路径 md5[:8]，稳定且防碰撞）。
    项目记忆与会话共用同一 id，切到同一目录能同时拿到两边的数据。
    """
    from .memory.project_memory import project_id_for
    return project_id_for(cwd)
