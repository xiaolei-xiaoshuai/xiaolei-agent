"""PluginManager + PluginContext — 小雷版可插拔架构核心 (对标 hermes PluginManager)

设计原则 (照搬 hermes plugins/AGENTS.md):
- 插件在自己的目录内工作, 不碰 core 文件
- 一个插件一个 `register(ctx)` 函数, 通过 ctx.register_* 声明所有扩展
- 三通道 discovery: bundled (内置) → user dir (later-wins) → pip entrypoint
- 枚举不 import (读 plugin.yaml) — 激活才 import (速度)
- 同名时 user 覆盖 bundled (later-wins), 但 discovery 时 bundled 优先 appear

P0 聚焦 6 个可插拔面 (用户要求的 3 项 + 3 个基础):
  register_tool / register_mcp_server / register_skill_provider /
  register_llm_provider / register_memory_provider / register_cli_command
其余 (platform/dashboard/approval/context_engine) 留接口不实现。
"""

from __future__ import annotations

import importlib
import logging
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

from core.paths import data_path

# ── 约定路径 ──
# 唯一插件来源: ~/.xiaolei/plugins (skill / mcp / 模型提供商 / tool / memory / cli 六面)。
# 仓库内 plugins/ 已于 2026-11-10 退役 (用户拍板), 目录不存在 → discover() 跳过;
# 属性保留是为了测试 monkeypatch 与将来恢复 bundled 通道。
_BUNDLED_PLUGINS_DIR = Path(__file__).resolve().parent.parent / "plugins"   # 已退役 (不存在)
# 用户插件目录: None = discover() 调用时懒解析 data_path("plugins")。
# 不在 import 期固化 (回归: test_regress_plugin_user_dir_lazy_resolve) —
# 模块在 pytest 收集期被提前 import 时 XIAOLEI_STATE_DIR 尚未进 env,
# 固化到真实家目录 → hermetic 测试 state 目录里的用户插件发现不到。
# 测试可 monkeypatch 该属性指向临时目录; 生产路径受 env 覆盖影响。
_USER_PLUGINS_DIR = None
_ENTRYPOINT_GROUP = "xiaolei_agent.plugins"                           # pip entry point 组名


# 插件.yaml 布尔解析 (yaml 包缺省时的手扫 fallback 给字符串, 统一在这归一)
def _truthy(v: Any) -> bool:
    if isinstance(v, bool):
        return v
    return str(v).strip().lower() in ("1", "true", "yes", "on")


# ════════════════════════════════════════════════════════════════
# Registration dataclasses (注册对象)
# ════════════════════════════════════════════════════════════════


@dataclass
class PluginManifest:
    """从 plugin.yaml 读出的清单 (静态, 不 import code)"""
    name: str
    version: str = "0.0.0"
    description: str = ""
    source: str = "bundled"          # bundled / user / entrypoint
    location: str = ""               # 插件目录
    pip_dependencies: List[str] = field(default_factory=list)
    hooks: List[str] = field(default_factory=list)
    entry: str = "__init__"          # import 模块名
    sandbox: bool = False            # P1-1②: true 时整插件走子进程沙盒 (core/plugin_sandbox.py)
    llm: bool = False                # llm 面标记: import 期桥接 (_bridge_bundled_llm_profiles) 只激活带此标记的 bundled 插件;
                                     # env 门控 MCP 等其它面插件必须留给 boot_plugin_layer (dotenv 已灌, 门控读得到值)


@dataclass
class ToolRegistration:
    """工具注册 (对标 registry.register 四件套)"""
    name: str
    handler: Callable
    schema: Dict[str, Any]
    toolset: str = "misc"
    check_fn: Optional[Callable] = None     # reachability 门控
    requires_env: Tuple[str, ...] = ()
    emoji: str = ""
    source_plugin: str = ""
    gate_pass: Optional[bool] = None  # P1-1②: 沙盒插件由子进程评好的门控结果 (None=未评, 走父进程逻辑)


@dataclass
class McpServerRegistration:
    """MCP server 定义 — 可插拔 (对标 hermes mcpServers)"""
    name: str
    command: str = ""                # stdio: 启动命令
    url: str = ""                    # http: URL
    transport: str = "stdio"         # stdio / http
    env: Dict[str, str] = field(default_factory=dict)
    health_check: bool = True
    source_plugin: str = ""


@dataclass
class SkillProviderRegistration:
    """SKILL 目录注册 — loader 自动发现"""
    dir_path: str
    trust: str = "user"              # user / builtin
    name: str = ""


@dataclass
class LLMProviderProfile:
    """LLM 配置可插拔 profile (精简 hermes ProviderProfile)"""
    name: str
    display_name: str = ""
    base_url: str = ""
    env_vars: Tuple[str, ...] = ()
    api_mode: str = "chat_completions"
    aliases: Tuple[str, ...] = ()
    description: str = ""
    supports_health_check: bool = True
    source_plugin: str = ""
    # 与内置 ProviderProfile 对齐的 5 个纯知识字段 (加宽插件门, 阶段 0)
    model_keyword: str = ""
    model_passthrough: bool = False
    fallback_default: bool = True
    supports_vision: bool = False
    fallback_models: Tuple[str, ...] = ()
    # 与内置 ProviderProfile 对齐的 6 个请求侧行为字段 (加宽插件门, 阶段 1)
    default_model: str = ""
    model_env: str = ""
    base_url_env: str = ""
    force_non_stream: bool = False
    reasoning_fallback: bool = False
    default_max_tokens: Optional[int] = None
    # 客户端属性名槽 (legacy 命名, llm_backend._init_client setattr 驱动;
    # 桥接进 ProviderProfile.client_attr, 空则 llm_backend 回落标准 OpenAI 客户端)
    client_attr: str = ""
    model_attr: str = ""
    use_flag_attr: str = ""
    # 该档案自带窗口 {model: token} (数据通道扩展位; 窗口 KB 未命中家族时按此推窗口)
    context_windows: Optional[Dict[str, int]] = None


# ════════════════════════════════════════════════════════════════
# PluginContext — 插件的窄面 (可调的 register_*)
# ════════════════════════════════════════════════════════════════


class PluginContext:
    """插件作者拿到的窄面 — 一个插件全部通过 ctx.register_* 声明扩展
    (对标 hermes hermes_cli/plugins.py PluginManager)"""

    def __init__(self, manager: "PluginManager", plugin_name: str):
        self._manager = manager
        self._plugin_name = plugin_name

    def _stamp(self, kwargs: dict) -> dict:
        kwargs["source_plugin"] = self._plugin_name
        return kwargs

    # ── 1. 工具 (最常用) ──
    def register_tool(
        self, name: str, handler: Callable, schema: Dict[str, Any],
        toolset: str = "misc",
        check_fn: Optional[Callable] = None,
        requires_env: Tuple[str, ...] = (),
        emoji: str = "",
    ) -> ToolRegistration:
        reg = ToolRegistration(
            name=name, handler=handler, schema=schema or {},
            toolset=toolset, check_fn=check_fn,
            requires_env=tuple(requires_env), emoji=emoji,
            **{"source_plugin": self._plugin_name},
        )
        self._manager._register_tool(reg)
        return reg

    # ── 2. MCP server ──
    def register_mcp_server(
        self, name: str, command: str = "", url: str = "",
        transport: str = "stdio",
        env: Optional[Dict[str, str]] = None,
        health_check: bool = True,
    ) -> McpServerRegistration:
        if transport not in ("stdio", "http"):
            raise ValueError(f"transport 只支持 stdio|http, 得到 {transport!r}")
        if transport == "stdio" and not command:
            raise ValueError(f"MCP stdio server `{name}` 需要 command")
        if transport == "http" and not url:
            raise ValueError(f"MCP http server `{name}` 需要 url")

        reg = McpServerRegistration(
            name=name, command=command, url=url, transport=transport,
            env=dict(env or {}), health_check=health_check,
            source_plugin=self._plugin_name,
        )
        self._manager._register_mcp_server(reg)
        return reg

    # ── 3. SKILL 目录 ──
    def register_skill_provider(self, dir_path: str, trust: str = "user") -> SkillProviderRegistration:
        if trust not in ("user", "builtin"):
            raise ValueError(f"trust 必须 user/builtin, 得到 {trust!r}")
        reg = SkillProviderRegistration(
            dir_path=os.path.expanduser(str(dir_path)),
            trust=trust,
            name=self._plugin_name,
        )
        self._manager._register_skill_provider(reg)
        return reg

    # ── 4. LLM provider profile ──
    def register_llm_provider(
        self, name: str, base_url: str = "",
        display_name: str = "", env_vars: Tuple[str, ...] = (),
        api_mode: str = "chat_completions",
        aliases: Tuple[str, ...] = (),
        description: str = "",
        supports_health_check: bool = True,
        model_keyword: str = "",
        model_passthrough: bool = False,
        fallback_default: bool = True,
        supports_vision: bool = False,
        fallback_models: Tuple[str, ...] = (),
        default_model: str = "",
        model_env: str = "",
        base_url_env: str = "",
        force_non_stream: bool = False,
        reasoning_fallback: bool = False,
        default_max_tokens: Optional[int] = None,
        client_attr: str = "",
        model_attr: str = "",
        use_flag_attr: str = "",
        context_windows: Optional[Dict[str, int]] = None,
    ) -> LLMProviderProfile:
        prof = LLMProviderProfile(
            name=name, display_name=display_name, base_url=base_url,
            env_vars=tuple(env_vars), api_mode=api_mode, aliases=tuple(aliases),
            description=description,
            supports_health_check=supports_health_check,
            model_keyword=model_keyword,
            model_passthrough=model_passthrough,
            fallback_default=fallback_default,
            supports_vision=supports_vision,
            fallback_models=tuple(fallback_models),
            default_model=default_model,
            model_env=model_env,
            base_url_env=base_url_env,
            force_non_stream=force_non_stream,
            reasoning_fallback=reasoning_fallback,
            default_max_tokens=default_max_tokens,
            client_attr=client_attr,
            model_attr=model_attr,
            use_flag_attr=use_flag_attr,
            context_windows=dict(context_windows) if context_windows else None,
            source_plugin=self._plugin_name,
        )
        self._manager._register_llm_provider(prof)
        return prof

    # ── 5. Memory provider (接口, 接 goal_store 后期) ──
    def register_memory_provider(self, provider: Any) -> None:
        self._manager._register_memory_provider(provider)

    # ── 6. CLI 子命令 (只有激活 provider 才接线, 对标 hermes --help 干净) ──
    def register_cli_command(self, name: str, handler: Callable,
                             description: str = "") -> None:
        self._manager._register_cli_command(name, handler, description)

    # (留接口不实现 — 后期接平台/仪表盘审批等)
    def register_platform(self, *a, **kw) -> None:
        logger.debug(f"register_platform 未实现 (P0), 插件 {self._plugin_name} 想注册: {a[:2]}")

    def register_context_engine(self, engine: Any) -> None:
        logger.debug(f"register_context_engine 未实现, plugin={self._plugin_name}")


# ════════════════════════════════════════════════════════════════
# PluginManager — 三通道 discover / enumerate / activate
# ════════════════════════════════════════════════════════════════


class PluginManager:
    """核心可插拔管理器
    - enumerate_plugins(): 枚举 manifests, 不 import (快)
    - activate(name): import 并调 register(ctx) (慢一次)
    - get_*: 拿注册出的 tool/mcp/skill_provider/llm 供各子系统消费
    """

    def __init__(self):
        self._manifests: Dict[str, PluginManifest] = {}
        self._activated: Dict[str, bool] = {}
        self._load_errors: Dict[str, str] = {}
        # 已打过 ERROR 的失败 (插件名 → 错误串): boot 有两条入口
        # (system_init + cli._prepare_runtime), 失败插件会被重试 →
        # 同一份 traceback 刷两遍 (2026-11-11 现场: webserver_mcp 的
        # FileNotFoundError 重复出现)。重试保留, 只让日志说一遍。
        self._logged_load_errors: Dict[str, str] = {}
        self._sandbox_workers: Dict[str, Any] = {}   # P1-1②: 插件名 → SandboxPluginWorker
        try:
            import atexit
            atexit.register(self.shutdown_sandboxes)
        except Exception:
            pass

        # 四个消费面
        self._tools: Dict[str, ToolRegistration] = {}
        self._mcp_servers: Dict[str, McpServerRegistration] = {}
        self._skill_providers: List[SkillProviderRegistration] = []
        self._llm_profiles: Dict[str, LLMProviderProfile] = {}
        self._memory_providers: List[Any] = []
        self._cli_commands: Dict[str, Callable] = {}
        self._cli_command_descs: Dict[str, str] = {}   # P0-1 CLI 补全: /help + Tab 描述

    # ════════════════════════════════════════════════════════════
    # Enumerate (不 import)
    # ════════════════════════════════════════════════════════════

    def discover(self, force: bool = False) -> Dict[str, PluginManifest]:
        """三通道 enumerate — 只读 plugin.yaml 清单, 不 import 代码。
        规则: bundled-first 列表顺序, user 后来覆盖同名的 source (later-wins)"""
        if self._manifests and not force:
            return self._manifests

        self._manifests = {}

        for source_name, base_dir, source_tag in [
            ("bundled", _BUNDLED_PLUGINS_DIR, "bundled"),
            ("user", _USER_PLUGINS_DIR if _USER_PLUGINS_DIR is not None
                     else data_path("plugins"), "user"),
        ]:
            base_dir = Path(base_dir)  # 测试 monkeypatch 全局常量之后 (PathOr str 兼容)
            if not base_dir or not base_dir.is_dir():
                logger.debug(f"plugin dir 不存在 ({source_name}): {base_dir}")
                continue
            for child in sorted(base_dir.iterdir()):
                manifest_path = child / "plugin.yaml"
                if not manifest_path.is_file():
                    logger.debug(f"plugin `{child.name}` 缺 plugin.yaml, 跳过")
                    continue
                manifest = self._read_manifest(manifest_path, source_tag)
                if manifest:
                    # later-wins: user 同名覆盖 bundled
                    self._manifests[manifest.name] = manifest

        # P1-2: pip entrypoint 通道死代码已删 (原 discover 调 _entrypoints 却丢弃返回值,
        # 从不并入 _manifests; 且 activate() 用 Path(location) 读文件, 与 entrypoint 的
        # module 路径 location 不兼容)。pip 插件通道留作 P2, 当前"接口在但跑不通"会骗未来读者,
        # 故显式删除 _entrypoints 调用与其方法本体, 避免半死状态。
        # ponytail: P2 恢复时, 需重写 activate() 支持 entrypoint 的 module import 语义, 不能只拼路径。

        logger.info(
            f"PluginManager.discover: {len(self._manifests)} manifests "
            f"(bundled {sum(1 for m in self._manifests.values() if m.source == 'bundled')}, "
            f"user {sum(1 for m in self._manifests.values() if m.source == 'user')})"
        )
        return self._manifests

    def _read_manifest(self, manifest_path: Path, source: str) -> Optional[PluginManifest]:
        """解析 plugin.yaml (带 fallback: yaml 缺包走 key:value 手扫)"""
        try:
            content = manifest_path.read_text(encoding="utf-8").removeprefix("\ufeff")
        except Exception:
            return None
        try:
            import yaml
            parsed = yaml.safe_load(content)
        except ImportError:
            parsed = {}
            in_deps = False
            for line in content.splitlines():
                stripped = line.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                if stripped == "pip_dependencies:":
                    in_deps = True
                    parsed.setdefault("pip_dependencies", [])
                    continue
                if in_deps and stripped.startswith("- "):
                    parsed["pip_dependencies"].append(stripped[2:].strip())
                    continue
                in_deps = False
                if ":" in stripped:
                    k, v = stripped.split(":", 1)
                    parsed[k.strip()] = v.strip().strip('"').strip("'")

        if not isinstance(parsed, dict) or not parsed.get("name"):
            return None
        try:
            return PluginManifest(
                name=str(parsed.get("name")),
                version=str(parsed.get("version", "0.0.0")),
                description=str(parsed.get("description", "")),
                source=source,
                location=str(manifest_path.parent),
                pip_dependencies=list(parsed.get("pip_dependencies") or []),
                hooks=list(parsed.get("hooks") or []),
                entry=str(parsed.get("entry", "__init__")),
                sandbox=_truthy(parsed.get("sandbox", False)),
                llm=_truthy(parsed.get("llm", False)),
            )
        except (TypeError, ValueError):
            return None

    # P1-2: _entrypoints 方法已删除 (死代码, discover 丢弃其返回值且 activate 不兼容 entrypoint 路径)。
    # 原方法体: 枚举 importlib.metadata entry_points(group="xiaolei_agent.plugins") →
    #   建 PluginManifest(name, source="entrypoint", location="entrypoint:<value>")。
    # 保留 _ENTRYPOINT_GROUP 常量供 P2 恢复时引用。

    # ════════════════════════════════════════════════════════════
    # Activate — 真正 import + 调 register(ctx)
    # ════════════════════════════════════════════════════════════

    def activate(self, name: str) -> bool:
        """import + 调 register(ctx)。失败记录错误但**不 raise** (降级运行)。
        ponytail: 失败时 sys.path 回滚 — 不让坏插件路径污染后续插件"""
        manifests = self.discover()
        manifest = manifests.get(name)
        if not manifest:
            logger.warning(f"PluginManager.activate: 插件 {name} 未发现")
            return False
        if self._activated.get(name):
            return True
        if self._want_sandbox(manifest):
            return self._activate_sandboxed(name, manifest)

        _sys_inserted = False
        try:
            # ponytail: 跨插件 import 冲突防御 — 插件都叫 `__init__.py`, sys.modules 同 key.
            # 解决: unique key (`xiaolei_plugin_<name>`) 直接按文件路径 load, 不走 sys.modules["__init__"].
            import importlib.util as _ilu
            mod_path = Path(manifest.location) / f"{manifest.entry}.py"
            if not mod_path.is_file():
                mod_path = Path(manifest.location) / manifest.entry / "__init__.py"
            spec = _ilu.spec_from_file_location(f"xiaolei_plugin_{name}", str(mod_path))
            mod = _ilu.module_from_spec(spec)
            sys.modules[f"xiaolei_plugin_{name}"] = mod   # 防多次 activate 重入
            if spec and spec.loader:
                spec.loader.exec_module(mod)
            register_fn = getattr(mod, "register", None)
            if not callable(register_fn):
                logger.warning(f"Plugin {name} 无 register(ctx) 函数, 视为空插件")
                self._activated[name] = True
                return True
            ctx = PluginContext(self, name)
            register_fn(ctx)
            self._activated[name] = True
            self._load_errors.pop(name, None)
            self._logged_load_errors.pop(name, None)
            logger.info(
                f"PluginManager.activate: {name} v{manifest.version} "
                f"(source={manifest.source}, tools={len(self._tools)}, "
                f"mcp={len(self._mcp_servers)}, skills={len(self._skill_providers)})"
            )
            return True
        except Exception as e:
            _err = f"{type(e).__name__}: {e}"
            self._load_errors[name] = _err
            # 同一插件同一错误只打一次 ERROR (重试保留, 见 __init__ 注释)
            if self._logged_load_errors.get(name) != _err:
                self._logged_load_errors[name] = _err
                logger.error(f"Plugin {name} 加载失败: {_err}", exc_info=True)
            else:
                logger.debug(
                    f"Plugin {name} 加载失败 (重试, 同一错误不再刷 ERROR): {_err}")
            # sys.path 保留插入成功的也无妨（失败插件不改其他路径）
            # 但清 module cache 使同名模块重复 activate 时可重试
            # P2 加固: 实际注册名是 xiaolei_plugin_<name> (:372), 不是 manifest.entry
            # (entry 常为 "__init__", 按它清永远清不到, 失败重试残留脏模块)
            sys.modules.pop(f"xiaolei_plugin_{name}", None)
            return False

    def activate_all(self) -> Dict[str, bool]:
        """按顺序激活所有枚举到的插件（bundled → user）"""
        return {name: self.activate(name) for name in list(self.discover())}

    def deactivate(self, name: str) -> bool:
        """撤出已激活插件的全部注册面 (tools/mcp/skill providers/llm/cli/memory)。

        幂等: 未激活时静默成功 (开关 diff 里 removed 集可能含未激活名)。
        撤除范围:
          - tools: 仅删该插件自己的工具 (不碰撞名的内置/其它插件工具)
          - mcp_servers: 撤本插件注册的 server; 若其它插件同名单独占
            (later-wins 被覆盖) → 写回被覆盖项 (旧系统"保留其它插件"语义的
            活单例近似版; server 连接由 toggle 的活单例同步断开)
          - llm_profiles / cli_commands / memory_providers: 删该插件的
          - sandbox worker: 终止子进程
        返回是否实际执行了撤出 (首次撤出 True; 未激活 False)。
        """
        if not self._activated.get(name):
            return False
        self._tools = {n: r for n, r in self._tools.items()
                       if r.source_plugin != name}
        _mine = [m for m in self._mcp_servers.values() if m.source_plugin == name]
        _keep = {n: r for n, r in self._mcp_servers.items()
                 if r.source_plugin != name}
        for m in _mine:
            if m.name not in _keep:   # 其它插件同名单独占 → 写回
                _keep[m.name] = m
        self._mcp_servers = _keep
        self._skill_providers = [s for s in self._skill_providers
                                 if getattr(s, "name", "") != name]
        self._llm_profiles = {n: p for n, p in self._llm_profiles.items()
                              if p.source_plugin != name}
        self._memory_providers = [p for p in self._memory_providers
                                 if getattr(p, "source_plugin", None) != name]
        self._cli_commands = {n: h for n, h in self._cli_commands.items()
                              if getattr(h, "__module__", "").startswith(f"xiaolei_plugin_{name}")}
        self._cli_command_descs = {n: d for n, d in self._cli_command_descs.items()
                                  if n in self._cli_commands}
        self._load_errors.pop(name, None)
        self._logged_load_errors.pop(name, None)
        _worker = self._sandbox_workers.pop(name, None)
        if _worker is not None:
            try:
                _worker.close()
            except Exception:
                pass
        self._activated[name] = False
        logger.info(f"PluginManager.deactivate: {name} 已撤出 "
                    f"(tools={len(self._tools)}, mcp={len(self._mcp_servers)})")
        return True

    def toggle(self, name: str, enabled: bool) -> bool:
        """增量开关: enabled=True 走 activate, False 走 deactivate。
        返回目标状态是否达成 (activate 失败 → False)。"""
        if enabled:
            return self.activate(name)
        self.deactivate(name)
        return True

    def set_enabled(self, names: List[str], v2reg=None) -> Dict[str, Any]:
        """把已激活插件集合设为 names (增量 diff, 不重跑全量 activate_all)。

        返回 {"activated": [...], "deactivated": [...], "failed": [...],
               "unknown": [...], "mcp_connected": [...], "mcp_failed": [...]}
        副作用: 活单例同步 — tools 撤出/并入 V2 ToolRegistry, MCP 断/连。
        """
        _manifests = self.discover()
        _unknown = [n for n in names if n not in _manifests]
        if _unknown:
            logger.warning(f"PluginManager.set_enabled: 新系统未知插件名 (已跳过): {_unknown}")
        _target = [n for n in names if n in _manifests]
        _to_act = [n for n in _target if not self._activated.get(n)]
        _to_deact = [n for n in list(self._activated)
                     if self._activated.get(n) and n not in _target]
        _failed = []
        for _n in _to_act:
            if not self.toggle(_n, True):
                _failed.append(_n)
        for _n in _to_deact:
            self.toggle(_n, False)
        _out = {
            "activated": _to_act,
            "deactivated": _to_deact,
            "failed": _failed,
            "unknown": _unknown,
            "mcp_connected": [],
            "mcp_failed": [],
        }
        if v2reg is not None:
            self._sync_tools_to_v2(v2reg)
            out_mcp = self._sync_mcp()
            _out["mcp_connected"] = out_mcp["connected"]
            _out["mcp_failed"] = out_mcp["failed"]
        return _out

    # ════════════════════════════════════════════════════════════
    # 开关面活单例同步 (tools → V2 ToolRegistry, MCP → mcp_client 连接池)
    # ════════════════════════════════════════════════════════════

    def _sync_tools_to_v2(self, v2reg) -> None:
        """toggle 后把工具撤出/加入 V2 ToolRegistry (boot 的 toolset 分组语义)"""
        from core.multi_agent_v2.tools.tool_registry import ToolDefinition
        _tools: Dict[str, Any] = getattr(v2reg, "_tools", None) or {}
        # 撤出: V2 里带 plugin tag 但 source 插件已不活跃 (toggle 掉) 的工具
        _reg = {n: r for n, r in self.get_tools().items()
                if _run_plugin_gate(r)}
        _mine = {r.name for r in _reg.values()}
        _drop = [n for n, td in _tools.items()
                 if "plugin" in (td.tags or [])
                 and td.server == "__builtin__"
                 and n not in _mine]
        if _drop:
            v2reg.unregister(_drop)
            logger.info("插件工具撤出 V2 ToolRegistry: %s", _drop)
        if not _reg:
            return
        # 加入: 与 boot_plugin_layer 同语义 — 撞内置拒绝, 撞其它插件 later-wins
        _td_map, _over_map, _skipped = {}, {}, []
        for _name, _r in _reg.items():
            _td = ToolDefinition(
                name=_name,
                server="__builtin__",
                tags=["plugin"],
                description=_r.schema.get("description", _name),
                parameters=_r.schema.get("parameters",
                                         {"type": "object", "properties": {}}),
                handler=_r.handler,
            )
            _existing = _tools.get(_name)
            if _existing is not None:
                _is_builtin = (
                    _existing.server == "__builtin__"
                    and "plugin" not in (_existing.tags or [])
                )
                if _is_builtin:
                    _skipped.append(_name)
                    logger.warning(
                        "插件工具 %s 与内置工具同名, 已拒绝覆盖内置 (来源插件: %s)",
                        _name, _r.source_plugin,
                    )
                    continue
                logger.warning("插件工具 %s 与已有插件工具同名, later-wins 覆盖", _name)
                _over_map[_name] = _td
                continue
            _td_map[_name] = _td
        if _td_map:
            v2reg.register(_td_map, overwrite_policy="refuse_builtin")
        if _over_map:
            v2reg.register(_over_map, overwrite_policy="overwrite")

    def _sync_mcp(self) -> Dict[str, List[str]]:
        """活单例 MCP 断/连: 撤出插件的 server 断, 现集合的 server 配置在册。

        返回 {"connected": [...], "failed": [...]} (仅本次动作, 尽力而为)。
        活事件循环内 (CLI /plugin 路径) 不能 asyncio.run, 挂后台任务由
        调用方 loop 收尾 (撤出语义由 _sync_tools 同步保证, MCP 连接降级
        为后台 best-effort, 连接失败不影响工具撤出)。
        """
        import asyncio as _aio
        import shlex
        from core.mcp.mcp_client import mcp_client

        async def _run() -> Dict[str, List[str]]:
            _res = {"connected": [], "failed": []}
            _mine = [r for r in self._mcp_servers.values()
                     if self._activated.get(r.source_plugin)]
            _live = {r.name for r in _mine}
            _live = {n for n in _live if self._mcp_servers.get(n)}
            try:
                _configured = set(await mcp_client.list_servers())
            except Exception:
                _res["failed"].append("(list_servers)")
                return _res
            # 撤出/未知插件的 server → 断 (不碰其它来源的配置)
            for _n in sorted(_configured - _live):
                try:
                    await mcp_client.disconnect_server(_n)
                    _res["connected"].append(_n)
                except Exception as e:
                    _res["failed"].append(_n)
                    logger.warning("插件 MCP 断开 %s 失败: %s", _n, e)
            # 现集合的 server → 保证配置在册 (connect_server 幂等, 活连接保留)
            for _r in _mine:
                try:
                    if _r.transport == "http" and _r.url:
                        await mcp_client.connect_server(
                            name=_r.name, command="", args=[],
                            http_url=_r.url, env=_r.env or None,
                        )
                    else:
                        _cmd, _args = _r.command, []
                        if not _cmd and _r.url:
                            continue
                        _parts = shlex.split(_cmd)
                        if _parts:
                            _cmd, _args = _parts[0], _parts[1:]
                        await mcp_client.connect_server(
                            name=_r.name, command=_cmd, args=_args,
                            env=_r.env or None,
                        )
                    _res["connected"].append(_r.name)
                except Exception as e:
                    _res["failed"].append(_r.name)
                    logger.warning("插件 MCP 连接 %s 失败: %s", _r.name, e)
            return _res

        try:
            _loop = _aio.get_running_loop()
        except RuntimeError:
            _loop = None
        if _loop is not None and _loop.is_running():
            _res = {"connected": [], "failed": []}
            _aio.create_task(_run())   # 后台 best-effort, 调用方 loop 收尾
            return _res
        return _aio.run(_run())

    # ════════════════════════════════════════════════════════════
    # P1-1② 子进程沙盒 (插件 __init__.py exec + handler 执行隔离)
    # ════════════════════════════════════════════════════════════

    def _want_sandbox(self, manifest: "PluginManifest") -> bool:
        """manifest 声明 sandbox: true, 或 env XIAOLEI_PLUGIN_SANDBOX=1 强制全沙盒"""
        if manifest.sandbox:
            return True
        return os.environ.get("XIAOLEI_PLUGIN_SANDBOX", "").lower() in ("1", "true", "yes")

    def _activate_sandboxed(self, name: str, manifest: "PluginManifest") -> bool:
        """在子进程里 exec 插件并回传可序列化元数据; 失败降级 (不 raise)"""
        from core import plugin_sandbox
        mod_path = Path(manifest.location) / f"{manifest.entry}.py"
        if not mod_path.is_file():
            mod_path = Path(manifest.location) / manifest.entry / "__init__.py"
        if not mod_path.is_file():
            self._load_errors[name] = f"sandbox: 找不到模块 {manifest.entry}"
            return False
        descriptor = {
            "plugin_name": name,
            "module_path": str(mod_path),
            "repo_root": str(Path(__file__).resolve().parent.parent),
            "call_timeout": 120,
        }
        ok, ready, worker = plugin_sandbox.start_sandbox(descriptor)
        if not ok:
            self._load_errors[name] = f"sandbox: {ready.get('load_error', 'worker died')}"
            logger.error(f"Plugin {name} 沙盒加载失败: {self._load_errors[name]}")
            return False

        for _tname, _meta in ready.get("tools", {}).items():
            self._register_tool(ToolRegistration(
                name=_tname,
                handler=plugin_sandbox.make_sandbox_handler(worker, _tname),
                schema=_meta.get("schema", {}),
                toolset=_meta.get("toolset", "misc"),
                check_fn=None,                       # 子进程已评, 父进程不再持有
                requires_env=tuple(_meta.get("requires_env") or ()),
                emoji=_meta.get("emoji", ""),
                source_plugin=name,
                gate_pass=_meta.get("gate_pass"),     # 子进程评好的门控结果
            ))
        for _mname, _mmeta in ready.get("mcp_servers", {}).items():
            self._register_mcp_server(McpServerRegistration(
                name=_mname,
                command=_mmeta.get("command", ""),
                url=_mmeta.get("url", ""),
                source_plugin=name,
            ))
        _uns = ready.get("unsupported") or []
        self._sandbox_workers[name] = worker
        self._activated[name] = True
        logger.info(
            f"PluginManager.activate(sandbox): {name} v{manifest.version} "
            f"tools={len(ready.get('tools', {}))} unsupported={_uns}"
        )
        return True

    def shutdown_sandboxes(self) -> None:
        """收尾 (atexit + 测试用): 终止所有沙盒子进程"""
        for _w in list(self._sandbox_workers.values()):
            try:
                _w.close()
            except Exception:
                pass
        self._sandbox_workers.clear()

    # ════════════════════════════════════════════════════════════
    # 子系统消费面 (供 tool_registry / MCP / skill_loader 读)
    # ════════════════════════════════════════════════════════════

    def _register_tool(self, reg: ToolRegistration) -> None:
        self._tools[reg.name] = reg
    def _register_mcp_server(self, reg: McpServerRegistration) -> None:
        self._mcp_servers[reg.name] = reg
    def _unregister_mcp_server(self, name: str) -> bool:
        return self._mcp_servers.pop(name, None) is not None
    def _register_skill_provider(self, reg: SkillProviderRegistration) -> None:
        self._skill_providers.append(reg)
    def _register_llm_provider(self, prof: LLMProviderProfile) -> None:
        self._llm_profiles[prof.name] = prof
    def _register_memory_provider(self, provider: Any) -> None:
        self._memory_providers.append(provider)
    def _register_cli_command(self, name: str, handler: Callable,
                              description: str = "") -> None:
        self._cli_commands[name] = handler
        if description:
            self._cli_command_descs[name] = description

    # 读接口
    def get_tools(self) -> Dict[str, ToolRegistration]:
        return dict(self._tools)
    def get_cli_command_help(self) -> Dict[str, str]:
        """P0-1 CLI 补全: 插件 cli 子命令的 {name: 描述}, 供 /help + Tab 补全展示"""
        return dict(self._cli_command_descs)
    def get_mcp_servers(self) -> Dict[str, McpServerRegistration]:
        return dict(self._mcp_servers)
    def get_skill_providers(self) -> List[SkillProviderRegistration]:
        return list(self._skill_providers)
    def get_llm_profiles(self) -> Dict[str, LLMProviderProfile]:
        return dict(self._llm_profiles)
    def get_memory_providers(self) -> List[Any]:
        return list(self._memory_providers)
    def get_cli_commands(self) -> Dict[str, Callable]:
        return dict(self._cli_commands)

    def get_state(self) -> Dict[str, Any]:
        """observability — 启动 log / AGENTS.md 都读这个"""
        self.discover()
        return {
            "total": len(self._manifests),
            "bundled": sum(1 for m in self._manifests.values() if m.source == "bundled"),
            "user": sum(1 for m in self._manifests.values() if m.source == "user"),
            "activated": list(self._activated.keys()),
            "errors": dict(self._load_errors),
            "tools": len(self._tools),
            "mcp_servers": len(self._mcp_servers),
            "skill_providers": len(self._skill_providers),
            "llm_profiles": list(self._llm_profiles.keys()),
            "sandboxed": sorted(self._sandbox_workers.keys()),
            "enabled": self.get_enabled(),
        }

    # ════════════════════════════════════════════════════════════
    # 开关面状态持久化 (Step 2: 旧 data/plugin_state.json 的 enabled_plugins
    # 值迁进新系统 state, 旧文件保留不动; 旧文件里新系统不存在的名 WARNING)
    # ════════════════════════════════════════════════════════════

    def get_enabled(self) -> List[str]:
        """新系统已启用插件名 (持久化 + 当前活单例已激活的并集, 去重排序)。
        get_state()['enabled'] 由此生成。"""
        self.discover()
        _enabled = set(self._loaded_enabled if hasattr(self, "_loaded_enabled") else [])
        _enabled |= {n for n, a in self._activated.items() if a}
        return sorted(_enabled)

    def save_state(self, path: Optional[str] = None) -> None:
        """写开关状态到 JSON (默认 data/plugin_state.json, 与旧系统同文件,
        旧文件保留不动 — 本方法覆写 enabled_plugins 语义入新系统字段, 旧键不动)。"""
        if path is None:
            path = str(data_path("plugin_state.json"))
        _state = self.get_state()
        _data = {
            "enabled_plugins": _state["enabled"],
            "enabled": _state["enabled"],
        }
        try:
            import json
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            Path(path).write_text(
                json.dumps(_data, ensure_ascii=False, indent=2), encoding="utf-8",
            )
        except Exception as e:
            logger.warning(f"PluginManager.save_state 写失败 {path}: {e}")

    def load_state(self, path: Optional[str] = None,
                   v2reg=None) -> Dict[str, Any]:
        """从 JSON 读开关状态进活单例 (迁移旧 enabled_plugins → 新系统 enabled)。

        - 旧文件里新系统不存在的名 → WARNING 列出 (不静默吞)
        - 读到后调 set_enabled 增量 diff (tools 撤出/并入 V2, MCP 断/连)
        返回 set_enabled 的结果。

        **文件不存在 → 返回全空 (不做 set_enabled)** — 保 boot 的 activate_all
        全开语义 (无开关文件 = 全通电)。仅当文件里存在显式 enabled/enabled_plugins
        字段才按它撤出未启用项。
        """
        if path is None:
            path = str(data_path("plugin_state.json"))
        _p = Path(path)
        _res = {"activated": [], "deactivated": [], "failed": [], "unknown": [],
                "mcp_connected": [], "mcp_failed": []}
        if not _p.is_file():
            # 无开关文件 → 全通电 (boot activate_all 语义), 不撤出任何插件
            return _res
        _enabled: List[str] = []
        try:
            import json
            _raw = json.loads(_p.read_text(encoding="utf-8"))
            _enabled = list(_raw.get("enabled", []))
            # 兼容旧系统字段: 没有 "enabled" 但有 "enabled_plugins" → 迁移
            if not _enabled:
                _enabled = list(_raw.get("enabled_plugins", []))
        except Exception as e:
            logger.warning(f"PluginManager.load_state 读失败 {path}: {e}")
        _manifests = self.discover()
        _unknown = [n for n in _enabled if n not in _manifests]
        if _unknown:
            logger.warning(
                f"PluginManager.load_state: 旧 enabled_plugins 里新系统未知插件名 "
                f"(已跳过, 需迁入新系统 plugins/ 目录): {_unknown}",
            )
        _known = [n for n in _enabled if n in _manifests]
        _res = self.set_enabled(_known, v2reg=v2reg)
        _res["unknown"] = _unknown   # 旧名透传给调用方 (set_enabled 只处理 known)
        # 记录已读入的 enabled 供 get_enabled 并集 (幂等: 文件没有则空)
        self._loaded_enabled = set(_known)
        return _res

    def set_enabled_state(self, enabled: List[str], v2reg=None) -> Dict[str, Any]:
        """程序式设新系统 enabled 集合 (不落盘; 配合 save_state 持久化)"""
        _res = self.set_enabled(enabled, v2reg=v2reg)
        self._loaded_enabled = set(enabled) - set(_res.get("unknown", []))
        return _res


# ── 全局单例 (对标 hermes get_llm_router 风格) ──
_manager: Optional[PluginManager] = None


def get_plugin_manager(force_new: bool = False) -> PluginManager:
    global _manager
    if _manager is None or force_new:
        _manager = PluginManager()
    return _manager


def reset_plugin_manager() -> None:
    """测试用 — 清 singleton"""
    global _manager
    _manager = None


# ════════════════════════════════════════════════════════════════
# 启动通电 — 共享函数 (web + CLI 都调, 消除 system_init 与 CLI 的重复)
# P0-1 修复: 新系统接进 CLI + 旧系统补启动自动通电
# ════════════════════════════════════════════════════════════════

# 模块级暂存: boot_plugin_layer 返回的 cli_commands, 供 CLI handle_command 查
_cli_plugin_commands: Dict[str, Callable] = {}
_cli_plugin_descriptions: Dict[str, str] = {}   # P0-1 CLI 补全: 插件 cli 命令 {name: 描述}


def _bridge_llm_profiles(pm: "PluginManager") -> List[str]:
    """P1-5: 插件 register_llm_profile → 引擎 provider_registry 桥接。

    LLMProviderProfile (精简档案) 映射成 ProviderProfile (缺省字段补默认)
    并入 core.engine.provider_registry — 给 llm 可插拔面装上真实消费者
    (此前 get_llm_profiles() 全仓无消费, 6 面实际通电 4.5)。

    语义 (对齐工具面):
      - 与已有档案 (内置或先注册插件) 同名 → 拒绝覆盖 + WARNING (P0-2 同源)
      - model_keyword 留空 → 不参与模型名关键字路由, 仅可经显式
        provider 配置 (llm.provider=<name>) 或别名直达; fallback 链按
        注册顺序排, 插件后注册 → 只在前面内置不可用时才兜底, 不抢占。
    """
    from core.engine.provider_registry import (
        ProviderProfile, get_profile, register_provider,
    )
    bridged: List[str] = []
    for prof in pm.get_llm_profiles().values():
        existing = get_profile(prof.name)
        if existing is not None:
            if getattr(existing, "_bridged_from_plugin", False):
                # 自家重桥：同名档案已由插件层桥过，幂等 no-op，静默
                logger.debug(
                    "插件 LLM 提供商 %s 已由插件层桥过，跳过重桥 (来源插件: %s)",
                    prof.name, prof.source_plugin,
                )
                continue
            # 真·内置冲突：引擎内置或未标记的同名档案，保留 WARNING
            logger.warning(
                "插件 LLM 提供商 %s 与已有档案同名, 已拒绝覆盖 (来源插件: %s)",
                prof.name, prof.source_plugin,
            )
            continue
        new_prof = ProviderProfile(
            name=prof.name,
            display_name=prof.display_name,
            description=prof.description,
            base_url=prof.base_url,
            env_vars=prof.env_vars,
            api_mode=prof.api_mode,
            aliases=prof.aliases,
            supports_health_check=prof.supports_health_check,
            model_keyword=prof.model_keyword,
            model_passthrough=prof.model_passthrough,
            fallback_default=prof.fallback_default,
            supports_vision=prof.supports_vision,
            fallback_models=prof.fallback_models,
            default_model=prof.default_model,
            model_env=prof.model_env,
            base_url_env=prof.base_url_env,
            force_non_stream=prof.force_non_stream,
            reasoning_fallback=prof.reasoning_fallback,
            default_max_tokens=prof.default_max_tokens,
            client_attr=prof.client_attr,
            model_attr=prof.model_attr,
            use_flag_attr=prof.use_flag_attr,
        )
        new_prof._bridged_from_plugin = True
        if prof.context_windows:
            new_prof.context_windows = prof.context_windows
        register_provider(new_prof)
        bridged.append(prof.name)
    return bridged


# 同步 import 期桥接 (provider_registry._discover_builtin_providers 调用, 保持"import 即注册"旧契约)
_bundled_bridge_done = False


def _bridge_bundled_llm_profiles() -> None:
    """同步激活带 llm 面标记的插件并桥接档案进 provider_registry (import 期一次性)。

    供 core.engine.provider_registry 模块加载时调用 — 保持纯知识厂商
    (agnes/deepseek/glm/openrouter) 的"import 即注册"契约, llm_backend 与测试零改动。
    激活条件只有一条: 带 llm 面标记 (plugin.yaml `llm: true`)。
    **不看 source** —— 用户目录 (~/.xiaolei/plugins) 是唯一插件来源, 但
    discover() 是 later-wins: 同名清单的 source 会被覆盖成 "user";
    旧实现 `source == "bundled"` 过滤于是把 4 个厂商全部跳过 → profile 一个不注册
    (2026-11-10 实测, 守卫 test_regress_llm_profile_from_user_channel)。
    llm 插件是纯声明档案, 无 env 门控, 不存在 dotenv 时序问题, 两个通道都该在此激活。

    **标记契约 (2026-11-10 明确)**: `llm: true` = 「纯知识声明, import 期激活安全」。
    需要 env 才能注册东西的插件 (env 门控 MCP, github_mcp 等) 一律**不带**该标记 →
    此处不碰: import 期 dotenv 尚未灌 env, 门控读到空值会跳注册且被 _activated
    幂等封死 (2026-11-07 github_mcp 现场: 配好 token 重启仍注册不上), 必须留给
    boot_plugin_layer (dotenv 之后) 走。
    幂等: _bundled_bridge_done 标记, 重复调用直接返回。
    """
    global _bundled_bridge_done
    if _bundled_bridge_done:
        return
    _bundled_bridge_done = True
    pm = get_plugin_manager(force_new=False)
    pm.discover()
    # 只激活带 llm 面标记的插件 (通道无关): 无 llm 标记的 env 门控插件留给
    # boot_plugin_layer 异步流程; activate 内部幂等, 二次调直接返回 True。
    for name, manifest in list(pm._manifests.items()):
        if not manifest.llm:
            continue
        pm.activate(name)
    _bridge_llm_profiles(pm)


def _run_plugin_gate(reg: "ToolRegistration") -> bool:
    """P1-1 门控: check_fn / requires_env 任一不过 → 该工具不进 LLM 工具列表"""
    # P1-1②: 沙盒插件的门控结果在子进程评好 (env 同源, check_fn 不可跨进程)
    if reg.gate_pass is not None:
        return reg.gate_pass
    if reg.check_fn is not None:
        try:
            if not reg.check_fn():
                logger.info("插件工具 %s check_fn 未通过, 跳过注册", reg.name)
                return False
        except Exception as e:
            logger.warning("插件工具 %s check_fn 异常: %s, 跳过注册", reg.name, e)
            return False
    if reg.requires_env:
        missing = [v for v in reg.requires_env if not os.environ.get(v)]
        if missing:
            logger.info("插件工具 %s 缺环境变量 %s, 跳过注册", reg.name, missing)
            return False
    return True


async def boot_plugin_layer(v2reg=None) -> Dict[str, Any]:
    """新系统 (PluginManager) 启动通电。

    抽自 system_init.py:82-115, web 与 CLI 共用。失败静默不阻塞启动
    (对齐账本兜底哲学: 插件是增强不是地基)。

    P0-1 病根 A: 新系统整条没进 CLI — 本函数让 CLI 启动时也调 activate_all。
    旧系统 (PluginLoader) 启动自动通电 B 路径已于 2026-10-02 退役 Step 3-D 删除
    (core/plugin_loader.py 已删), 全部扩展统一经本函数 activate_all 通电。
    P0-2 冲突处理: 同名已存在时, 看原有工具是内置还是插件:
      - 内置工具 (server==__builtin__ 且 tags 不含 plugin) → 拒绝覆盖, WARNING
      - 其它插件 (tags 含 plugin) → later-wins 覆盖, WARNING
    P1-1 门控: check_fn / requires_env 任一不过 → 该工具不注册。

    Args:
        v2reg: V2 ToolRegistry 实例; None 时内部拿 get_tool_registry()

    Returns:
        {"activated": {name: bool}, "tools": {name: ToolDefinition},
         "conflicts": [name, ...], "cli_commands": {name: handler},
         "legacy_loaded": [name, ...], "legacy_mcp_failed": [name, ...]}
    """
    global _cli_plugin_commands, _cli_plugin_descriptions
    out: Dict[str, Any] = {
        "activated": {},
        "tools": {},
        "conflicts": [],
        "cli_commands": {},
        "llm_profiles": [],
        "legacy_loaded": [],
        "legacy_mcp_failed": [],
    }
    try:
        # 插件模块 import 期读取 XIAOLEI_REPO_ROOT 定位仓库内资源 (如 time_mcp
        # 的 mcp 脚本路径); 未显式设置时注入仓库根, 防 cwd 依赖导致静默失联。
        # setdefault: 显式 env 永远优先。
        os.environ.setdefault(
            "XIAOLEI_REPO_ROOT", str(Path(__file__).resolve().parents[1]))
        pm = get_plugin_manager()
        # 通电 = 重扫: 全局单例的 discover 缓存可能先于本次启动创建 (测试跨
        # 用例 / 运行期新增用户插件), force 保证本次 boot 看到最新目录内容。
        pm.discover(force=True)
        results = pm.activate_all()
        out["activated"] = results
        # Step 2 开关面合一: 读 data/plugin_state.json 的 enabled_plugins
        # (旧系统已写入的开关值) 迁入新系统 enabled 语义, 撤出未启用的插件
        # (tools 撤出 V2 ToolRegistry, MCP 断)。旧文件保留不动 (只读)。
        # 旧 enabled_plugins 里新系统不存在的名 → WARNING 列出。
        try:
            _boot_state = pm.load_state(v2reg=v2reg)
            out["enabled"] = _boot_state.get("activated", [])
            out["enabled_deactivated"] = _boot_state.get("deactivated", [])
            if _boot_state.get("unknown"):
                out["enabled_unknown"] = _boot_state["unknown"]
        except Exception as _e:
            logger.warning("插件开关状态读取失败（非致命）: %s", _e)
        state = pm.get_state()

        # P1-1 门控: check_fn / requires_env 不过的工具不注册
        _tools = {n: r for n, r in pm.get_tools().items() if _run_plugin_gate(r)}
        if _tools:
            from core.multi_agent_v2.tools.tool_registry import (
                ToolDefinition, SERVER_BUILTIN,
            )
            if v2reg is None:
                from core.multi_agent_v2.tools.tool_registry import get_tool_registry
                v2reg = get_tool_registry()

            _over = []
            _skipped = []
            _td_map: Dict[str, Any] = {}
            _over_map: Dict[str, Any] = {}
            for _name, _reg in _tools.items():
                _td = ToolDefinition(
                    name=_name,
                    server=SERVER_BUILTIN,
                    tags=["plugin"],
                    description=_reg.schema.get("description", _name),
                    parameters=_reg.schema.get("parameters", {"type": "object", "properties": {}}),
                    handler=_reg.handler,
                )
                _existing = v2reg._tools.get(_name)
                if _existing is not None:
                    _is_builtin = (
                        _existing.server == SERVER_BUILTIN
                        and "plugin" not in (_existing.tags or [])
                    )
                    if _is_builtin:
                        # P0-2: 拒绝覆盖内置工具 — 不进 register 任何 dict
                        _skipped.append(_name)
                        logger.warning(
                            "插件工具 %s 与内置工具同名, 已拒绝覆盖内置 (来源插件: %s)",
                            _name, _reg.source_plugin,
                        )
                        continue
                    else:
                        # 其它插件 → later-wins 但打 WARNING (可审计);
                        # ponytail P1-5: 走 register(overwrite_policy="overwrite")
                        # 保证插件间 later-wins 语义 (refuse_builtin 会拒绝非内置覆盖)
                        logger.warning(
                            "插件工具 %s 与已有插件工具同名, later-wins 覆盖", _name,
                        )
                        _over.append(_name)
                        _over_map[_name] = _td
                        continue
                _td_map[_name] = _td
            # P1-5: 统一走 ToolRegistry.register，冲突判定单一来源
            #   - 无冲突 + 非内置插件项: refuse_builtin (与 register 路径一致, 双保险)
            #   - 已有同名插件项 (_over): overwrite (later-wins 语义, 必须实际写入)
            v2reg.register(_td_map, overwrite_policy="refuse_builtin")
            if _over_map:
                v2reg.register(_over_map, overwrite_policy="overwrite")
            for _name, _td in _td_map.items():
                out["tools"][_name] = _td
            for _name, _td in _over_map.items():
                out["tools"][_name] = _td
            if _skipped:
                out["conflicts"] = list(_skipped)
                logger.warning("插件工具冲突, 已拒绝覆盖内置: %s", _skipped)
            if _over:
                logger.info("插件工具 later-wins 覆盖: %s", _over)
            state["conflicts"] = list(_skipped)

        out["cli_commands"] = pm.get_cli_commands()
        _cli_plugin_commands.clear()
        _cli_plugin_commands.update(out["cli_commands"])
        _cli_plugin_descriptions.clear()
        _cli_plugin_descriptions.update(pm.get_cli_command_help())

        state["tools"] = len(_tools)
        logger.info(
            "PluginRegistry: %d/%d activated, tools=%d (门控后), mcp=%d skills=%d, 冲突=%s",
            sum(1 for v in results.values() if v), len(results), len(_tools),
            len(pm.get_mcp_servers()), len(pm.get_skill_providers()),
            out["conflicts"] or "无",
        )
        # P1-5: 插件 LLM 提供商档案桥接进引擎 provider registry (独立降级, 不阻塞后续)
        try:
            _bridged = _bridge_llm_profiles(pm)
            out["llm_profiles"] = _bridged
            if _bridged:
                logger.info("插件 LLM 提供商并入 provider registry: %s", _bridged)
        except Exception as e:
            logger.warning("插件 LLM 提供商桥接失败（非致命）: %s", e)

        # 数据通道: ~/.xiaolei/plugins/models/*.json 数据型提供商 (纯数据, 后桥接,
        # 不抢占代码插件)。独立降级, 不阻塞启动。
        try:
            from core.engine.model_data_registry import bridge_model_data_providers
            _bridged_data = bridge_model_data_providers()
            out["llm_data_profiles"] = _bridged_data
            if _bridged_data:
                logger.info("models/ 数据型提供商并入 provider registry: %s", _bridged_data)
        except Exception as e:
            logger.warning("models/ 数据型提供商桥接失败（非致命）: %s", e)

        out["_state"] = state
    except Exception as e:
        logger.warning("PluginRegistry 激活失败（非致命）: %s", e)

    return out


def get_cli_plugin_commands() -> Dict[str, Callable]:
    """读 boot_plugin_layer 暂存的 CLI 子命令 (handle_command unknown 时查)"""
    return dict(_cli_plugin_commands)


def get_cli_plugin_command_help() -> Dict[str, str]:
    """P0-1 CLI 补全: 插件 cli 子命令 {name: 描述} (无描述的命令不出现在 help 里)"""
    return dict(_cli_plugin_descriptions)
