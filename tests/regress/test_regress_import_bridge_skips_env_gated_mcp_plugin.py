"""回归守卫: import 期桥接只激活带 llm 面标记的插件, 不碰 env 门控 MCP 插件.

根因 (2026-11-07 github_mcp token 门控打通 · 第二现场「xiaolei-agent 能否使用」):
core.engine.provider_registry 模块加载时 `_discover_builtin_providers()` 调
`_bridge_bundled_llm_profiles()`, 旧实现「bundled 全部已通, 直接激活」—— 把
github_mcp 等 **env 门控的 MCP 插件**也一并激活了。那一刻 dotenv 尚未灌
GITHUB_PERSONAL_ACCESS_TOKEN, `register()` 门控读空 env → 跳过
register_mcp_server, 但 activate() 仍把 _activated[name]=True (幂等陷阱)。
之后 boot_plugin_layer / activate_all (dotenv 已灌 token) 因幂等直接 no-op →
**配好 token 重启 agent 也永远注册不上 github-mcp**, LLM 工具表里没有它。

修法: LLM 面插件 (调 register_llm_provider 的那批) plugin.yaml 加 `llm: true`
标记; PluginManifest 加 llm 字段; `_bridge_bundled_llm_profiles` 只激活带标记的
插件。别名/参数名里的 "bundled" 是历史命名, 判据早已不是 source。
env 门控 MCP 插件改只走 boot_plugin_layer 异步流程 (dotenv 已灌, 门控读得到值)。

2026-11-10 二次迁移 (用户拍板 `~/.xiaolei/plugins` 是唯一插件来源 + 仓库 plugins/
退役): 判据从 `source == "bundled"` 换成 `llm: true`, **通道无关** —— 否则
discover() 的 later-wins 把同名清单 source 改成 "user" 后, 4 个厂商 profile
一个都不注册 (现场: tests/v2/test_provider_hermes_style 17 failed)。标记的契约
语义由此明确为「纯知识声明, import 期激活安全」; 需要 env 的插件一律不带标记。

守卫目标:
  1. PluginManifest.llm 默认 False; yaml `llm: true` 解析 True;
     仓库 plugins/ 已退役, 不得复活 (复活必须先恢复标记面守卫);
  2. import 期桥接 (无 token): env 门控 MCP 插件**不被激活**(任何通道),
     灌 token 后 activate_all 能重新走 register() 成功注册 (RED→GREEN 核心断言,
     旧实现必红); 带 llm 标记的插件「import 即注册」契约不变 (通道无关)。
"""
import os
from pathlib import Path

import core.plugin_registry as pr
from core.plugin_registry import PluginManifest, PluginManager, reset_plugin_manager

_REPO = Path(__file__).resolve().parents[2]
_GH_TOKEN = "REGRESS_IB_GH_TOKEN"
_LLM_KEY = "REGRESS_IB_LLM_KEY"


def _read_llm_flag(yaml_path: Path, source: str = "bundled") -> bool:
    m = PluginManager()._read_manifest(yaml_path, source)
    assert m is not None, f"manifest 解析失败: {yaml_path}"
    return m.llm


def _mk_mcp_gated_plugin(base: Path, dir_name: str, token_env: str, marker: str = "") -> None:
    d = base / dir_name
    d.mkdir(parents=True, exist_ok=True)
    (d / "plugin.yaml").write_text(
        f"name: {dir_name}\nversion: 1.0.0\ndescription: import-bridge probe\n"
        f"{marker}"
        "pip_dependencies: []\nhooks: []\n", encoding="utf-8")
    (d / "__init__.py").write_text(f'''
import os

def register(ctx):
    token = os.environ.get("{token_env}", "").strip()
    if not token:
        return  # 门控: 无 token 不注册 (对齐 github_mcp 真实语义)
    ctx.register_mcp_server(
        name="{dir_name}-mcp",
        command="echo hermetic",
        transport="stdio",
        env={{"TOKEN": token}},
    )
''', encoding="utf-8")


def _mk_llm_plugin(base: Path, dir_name: str, provider: str) -> None:
    d = base / dir_name
    d.mkdir(parents=True, exist_ok=True)
    (d / "plugin.yaml").write_text(
        f"name: {dir_name}\nversion: 1.0.0\ndescription: import-bridge llm probe\n"
        "llm: true\npip_dependencies: []\nhooks: []\n", encoding="utf-8")
    (d / "__init__.py").write_text(f'''
def register(ctx):
    ctx.register_llm_provider(
        name="{provider}",
        base_url="http://hermetic.local",
        env_vars=("{_LLM_KEY}",),
        description="regress probe",
    )
''', encoding="utf-8")


def test_manifest_llm_flag_default_false():
    assert PluginManifest(name="x").llm is False


def test_manifest_yaml_llm_marker_parses(tmp_path):
    y = tmp_path / "plugin.yaml"
    y.write_text("name: a\nllm: true\n", encoding="utf-8")
    assert _read_llm_flag(y) is True
    y.write_text("name: b\n", encoding="utf-8")
    assert _read_llm_flag(y) is False
    y.write_text("name: c\nllm: false\n", encoding="utf-8")
    assert _read_llm_flag(y) is False


def test_repo_bundled_plugins_dir_retired():
    """仓库 plugins/ 已退役 (2026-11-10 用户拍板: `~/.xiaolei/plugins` 是唯一来源).

    语义迁移说明 (测试未删, 只换防):
      原守卫断言「4 个厂商插件带 llm: true、github_mcp 不带」—— 前提是这 5 个
      清单装在仓库里。清单迁走后仓库不再分发任何插件, 该断言的被检对象已不存在。
      取而代之, 这里守**退役这件事本身**: 仓库不得再长出 plugins/ 目录 ——
      否则 discover() 的 later-wins 会让同名清单 source='user', 把"谁是权威"
      重新搅浑 (正是 2026-11-10 四个厂商 profile 全不注册的现场根因)。
      历史版本的标记面断言见 git log 本文件; 将来若恢复 bundled 通道,
      必须同时恢复"llm: 面插件带标记 / env 门控 MCP 插件不带"的守卫。
    """
    assert not (_REPO / "plugins").exists(), (
        "仓库 plugins/ 已退役 (用户目录 ~/.xiaolei/plugins 是唯一插件来源)。"
        "若确要恢复 bundled 通道, 请同时恢复 llm: true 标记面守卫并说明理由。")


def test_import_bridge_skips_env_gated_mcp_plugin(monkeypatch, tmp_path):
    """核心陷阱守卫: 桥接期激活门控 MCP 插件 → _activated=True 幂等,
    灌 token 后 activate_all 是 no-op → 永不注册。修后: 桥接只激活**带 llm: 面标记**
    的插件, 门控插件留给 activate_all (此时 dotenv 已灌) 重新走 register()。

    2026-11-10 语义迁移: user 通道不再是"一律不碰"。用户目录是唯一插件来源后,
    带 llm: 标记的 user 插件也必须在 import 期桥接 (否则 4 厂商 profile 全不注册)。
    判据从 `source == "bundled"` 换成 `llm: true` —— 标记的契约语义是
    「纯知识声明, import 期激活安全」; env 门控 MCP 插件 (github_mcp 及用户自建)
    一律不带该标记, 照旧留给 boot。"""
    bundled = tmp_path / "bundled"
    user_dir = tmp_path / "user"
    (bundled / "fake_github_mcp").mkdir(parents=True)
    (user_dir / "user_mcp").mkdir(parents=True)
    _mk_mcp_gated_plugin(bundled, "fake_github_mcp", _GH_TOKEN)
    _mk_llm_plugin(bundled, "fake_llm", "regress-ib-llm")
    # user 通道: env 门控 MCP 插件 (无 llm 标记) —— import 期桥接仍不许碰
    _mk_mcp_gated_plugin(user_dir, "user_mcp", _GH_TOKEN)

    monkeypatch.setattr(pr, "_BUNDLED_PLUGINS_DIR", bundled)
    monkeypatch.setattr(pr, "_USER_PLUGINS_DIR", user_dir)
    monkeypatch.delenv(_GH_TOKEN, raising=False)
    monkeypatch.delenv(_LLM_KEY, raising=False)
    # 桥接末端会调 _bridge_llm_profiles (往真 provider_registry 写档案) —
    # 本守卫查的是「激活面」过滤, 末端桥接交给 test_regress_plugin_llm_bridge 查
    bridged = []
    monkeypatch.setattr(pr, "_bridge_llm_profiles", lambda pm: bridged.append(pm))
    monkeypatch.setattr(pr, "_bundled_bridge_done", False)
    reset_plugin_manager()
    pm = pr.get_plugin_manager()

    pr._bridge_bundled_llm_profiles()   # ← 模拟 provider_registry import 期调用 (无 token)

    # 门控插件: 桥接期 register() 因无 token 跳过注册 — 两种实现下都不在表里
    assert "fake_github_mcp-mcp" not in pm.get_mcp_servers()
    # 核心断言 (旧实现必红): 桥接不许把它标成已激活, 否则后续 activate_all 幂等 no-op
    assert pm._activated.get("fake_github_mcp") is not True, (
        "import 期桥接激活了 env 门控 MCP 插件 → 幂等陷阱复现: "
        "dotenv 灌 token 后 activate_all 不再重新 register()")
    # LLM 契约不变: 带标记的 LLM 插件 import 期即激活 (通道无关)
    assert pm._activated.get("fake_llm") is True, "llm 面插件必须在 import 期桥接"
    # env 门控 MCP 插件 (无 llm 标记) 任何通道都不许被 import 期桥接激活
    assert pm._activated.get("user_mcp") is not True, (
        "env 门控 MCP 插件 (不带 llm 标记) 不许被 import 期桥接激活 —— "
        "会被 _activated 幂等封死, 灌 token 后永不注册")
    assert len(bridged) == 1

    # 模拟 dotenv 灌 token (生产序: boot_plugin_layer 之前 load_credential_env)
    monkeypatch.setenv(_GH_TOKEN, "gh_pat_fake")
    pm.activate_all()
    reg = pm.get_mcp_servers().get("fake_github_mcp-mcp")
    assert reg is not None, "灌 token 后 activate_all 必须重新走 register() 注册 MCP"
    assert reg.env == {"TOKEN": "gh_pat_fake"}, "env 值必须烤在灌 token 之后"
    assert "fake_github_mcp-mcp" in pm.get_mcp_servers()
