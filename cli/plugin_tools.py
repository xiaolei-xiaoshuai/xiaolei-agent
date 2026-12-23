"""插件开发工具模块 —— `/plugin create` / `/plugin list` 的真实实现。

唯一来源 = `~/.xiaolei/plugins/<name>/`（`core.paths.data_path("plugins")`，与
PluginManager.discover() 同源）。生成物是**最小可跑**的三件套：

    plugin.yaml   清单（name 必填，其余可选）
    __init__.py   def register(ctx): 骨架（启动时 boot_plugin_layer 调用）
    README.md     怎么改、怎么生效

2026-11-14: 旧实现是空壳 —— `create` 只打印"创建成功"却一个文件都不写，`list`
硬编码 `["default","workflow","automate","mcp"]` 四个并不存在的插件。用户/agent
照它操作会得到假成功。本版改成真读写，路径口径对齐 mcp_config 系统提示词。
"""
from __future__ import annotations

import re
from pathlib import Path

from cli.colors import CliColors, print_color, print_error, print_info
from cli.colors import print_success, print_warning

_PLUGIN_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_\-]{0,63}$")


def _plugins_dir() -> Path:
    """用户插件目录（懒解析，测试可注入 base_dir）。"""
    from core.paths import data_path
    return Path(data_path("plugins"))


def _manifest(name: str) -> str:
    return (
        f"name: {name}\n"
        'version: "1.0.0"\n'
        f'description: "{name} 插件"\n'
        "pip_dependencies: []\n"
        "hooks: []\n"
    )


def _entry(name: str) -> str:
    return f'''"""{name} — PluginManager 插件入口。

register(ctx) 由启动时 boot_plugin_layer() 调用；ctx 是核心给的窄面，
一个插件所有能力都通过 ctx.register_* 声明（不 import core 内部模块）。

可用面：
  ctx.register_tool(name, handler, schema, toolset=, requires_env=)   纯 Python 工具
  ctx.register_mcp_server(name, command=/url=, transport="stdio"|"http", env=)  MCP server
  ctx.register_skill_provider(dir_path, trust="user")                 SKILL.md 目录
  ctx.register_cli_command(name, handler, description=)              斜杠命令
  ctx.register_llm_provider(...)                                     模型提供商

路径一律用 Path(__file__).resolve().parent 定位自带资源，别写死绝对路径。
"""
from pathlib import Path


def register(ctx):
    # 示例：注册一个最小工具；不需要就整段删掉，换成你要的面。
    def hello(who: str = "world") -> dict:
        return {{"message": f"hello, {{who}} (from {name})"}}

    ctx.register_tool(
        name="{name}_hello",
        handler=hello,
        schema={{
            "name": "{name}_hello",
            "description": "示例工具（{name} 插件）",
            "parameters": {{
                "type": "object",
                "properties": {{"who": {{"type": "string", "description": "名字"}}}},
            }},
        }},
        toolset="misc",
    )
'''


def _readme(name: str, location: Path) -> str:
    return f"""# {name} — 小雷版 Agent 插件

位置：`{location}`（唯一来源 `~/.xiaolei/plugins/`）

## 文件

- `plugin.yaml` — 清单：`name` 必填；`version` / `description` / `pip_dependencies` /
  `hooks` 可选；`entry: <模块名>`（默认 `__init__`）、`sandbox: true`、`llm: true` 可选。
- `__init__.py` — 必须实现 `def register(ctx):`，用 `ctx.register_*` 声明能力。
- `README.md` — 本文件。

## 生效

- 重启 `xiaolei`（`boot_plugin_layer()` 通电），或本会话执行 `/plugin reload`
  （重扫 + 增量加载 + MCP 重连，当场生效）。
- 验证：`/plugin list` 看到 `{name}`；`/mcp list` 看 MCP；`/plugin` 面板看启用状态。

## 注意

- `pip_dependencies` 只登记不自动安装，缺包自己 `pip install`。
- 密钥放 `~/.xiaolei/.env`（`KEY=value`），插件里用 `os.environ.get("KEY")`，不要明文写进来。
- 不要把绝对路径写进代码，用 `Path(__file__).resolve().parent`。
"""


class PluginTools:
    @staticmethod
    async def create_plugin(name: str, base_dir: str | Path | None = None) -> Path | None:
        """在用户插件目录生成最小可跑插件；成功返回目录，失败返回 None。"""
        name = (name or "").strip()
        if not name:
            print_error("请指定插件名称，如 /plugin create my-plugin")
            return None
        if not _PLUGIN_NAME_RE.match(name):
            print_error(
                f"插件名不合法: {name!r}（只允许小写字母/数字/_/-，且以字母或数字开头）")
            return None

        root = Path(base_dir) if base_dir else _plugins_dir()
        plugin_dir = root / name
        if (plugin_dir / "plugin.yaml").exists():
            print_error(f"插件已存在: {plugin_dir}（先改那个，或换个名字）")
            return None

        try:
            plugin_dir.mkdir(parents=True, exist_ok=True)
            (plugin_dir / "plugin.yaml").write_text(_manifest(name), encoding="utf-8")
            (plugin_dir / "__init__.py").write_text(_entry(name), encoding="utf-8")
            (plugin_dir / "README.md").write_text(
                _readme(name, plugin_dir), encoding="utf-8")
        except Exception as e:
            print_error(f"创建插件失败: {e}")
            return None

        print_success(f"✅ 已创建插件: {name}")
        print_color(f"   位置: {plugin_dir}", CliColors.GRAY)
        print_color("   ├─ plugin.yaml   清单", CliColors.GRAY)
        print_color("   ├─ __init__.py   register(ctx) 骨架（示例工具可删）", CliColors.GRAY)
        print_color("   └─ README.md     用法说明", CliColors.GRAY)
        print_info("改完生效: 重启 xiaolei，或当前会话执行 /plugin reload")
        return plugin_dir

    @staticmethod
    def reload_plugins(v2reg=None) -> dict:
        """重扫插件目录并把**全部在册插件**载入活单例（不重启当场生效）。

        2026-11-14: 旧实现（在 CLI handler 内联）把 get_enabled() 原样回写 ——
        新建的插件目录虽被 discover 到，但"从未启用过"所以不在 enabled 列表里，
        reload 完新插件仍不出现。reload 语义 = 重扫 + 载入全部在册；停用走 /plugin 面板。

        2026-11-20: env 门控插件 (github_mcp 等) 的「配好 token reload 不生效」修复 ——
        register() 缺 env 时静默跳过 MCP 注册, 但模块 import 成功 → _activated=True,
        set_enabled 增量 diff 看它"已激活"不再调 activate() → token 灌进 os.environ
        后也永远读不到 (2026-11-07 github_mcp 现场的同型坑, 只修了启动路径)。
        修法: reload 前强制 deactivate 所有"活跃且非 llm 面"插件 (清 _activated 标记
        + 撤工具 + 断 MCP), 再 set_enabled 全量 → register() 重新执行, 新灌的 env 可读。
        llm 面插件 (纯知识档案, _bridge_llm_profiles 管激活) 不 deactivate ——
        无副作用面, 撤了反丢 profile; 它们也不受 env 门控, 无需重跑。
        代价: 非 llm 插件的 MCP server 重连一次 (best-effort, 可接受)。

        Returns: {"total": 在册数, "activated": [...], "deactivated": [...],
                  "failed": [...], "mcp_connected": [...], "mcp_failed": [...]}
        """
        from core.plugin_registry import get_plugin_manager
        pm = get_plugin_manager()
        pm.discover(force=True)
        _all = sorted(pm.discover().keys())
        # env 门控修复: 强制重跑 register() — 见 docstring 2026-11-20 段
        _manifests = pm.discover()
        for _name in list(pm._activated):
            if not pm._activated.get(_name):
                continue
            _m = _manifests.get(_name)
            if getattr(_m, "llm", False):
                continue  # llm 面纯档案, 不撤
            pm.deactivate(_name)
        res = pm.set_enabled(_all, v2reg=v2reg)
        pm.save_state()
        return {"total": len(pm.discover()), **res}

    @staticmethod
    async def list_plugins(base_dir: str | Path | None = None) -> list:
        """列出真实插件（PluginManager 发现的 manifest），返回 manifest 列表。"""
        try:
            from core.plugin_registry import get_plugin_manager
            pm = get_plugin_manager()
            pm.discover(force=True)
            manifests = pm.discover()
        except Exception as e:
            print_error(f"读取插件清单失败: {e}")
            return []

        if base_dir is not None:
            _root = Path(base_dir).resolve()
            manifests = {
                n: m for n, m in manifests.items()
                if Path(getattr(m, "location", "")).resolve().is_relative_to(_root)
            }

        if not manifests:
            print_warning("  暂无插件（/plugin create <name> 新建，或 /mcp register 加 MCP）")
            return []

        enabled = set()
        try:
            enabled = set(pm.get_enabled())
        except Exception:
            pass
        errors = dict(getattr(pm, "_load_errors", {}) or {})

        print_color(
            f"\n🔌 插件 {len(manifests)} 个（来源 {Path(base_dir) if base_dir else _plugins_dir()}）:",
            CliColors.CYAN,
        )
        print_color("────────────────", CliColors.GRAY)
        for name in sorted(manifests):
            m = manifests[name]
            ver = getattr(m, "version", "") or "?"
            source = getattr(m, "source", "") or "user"
            state = "已启用" if name in enabled else "未启用"
            color = CliColors.GREEN if name in enabled else CliColors.GRAY
            print_color(f"  • {name} v{ver} · {source} · {state}", color)
            desc = (getattr(m, "description", "") or "").strip()
            if desc:
                print_color(f"      {desc[:100]}", CliColors.GRAY)
            if name in errors:
                print_color(f"      ⚠ 加载失败: {errors[name]}", CliColors.YELLOW)
        print_color(
            "\n  启用/停用: /plugin（面板）   热重载: /plugin reload   新建: /plugin create <name>",
            CliColors.GRAY,
        )
        return [manifests[n] for n in sorted(manifests)]
