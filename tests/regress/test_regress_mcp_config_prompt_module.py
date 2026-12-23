"""守卫: prompts/system/mcp_config.txt 配置知识模块 (D7, 2026-11-14 重写).

治 2026-11-08 现场 (session bcebf3c5): LLM 给「怎么给自己配 GitHub MCP」的答案时
把配置位置猜成了 **Claude Code 的** `~/.agents/mcp.json` (该路径在本项目里不存在)。

2026-11-14 第二次现场 (session c1d37ae9): 旧版模块把入口写成
`plugins/` + `~/.小雷版小龙虾/plugins/` —— 仓库 `plugins/` 已退役不存在, 旧数据目录
也已迁走; LLM 照旧答「config/mcp_servers.yml / plugins/ / .env」三个都不是现行入口,
随后为找配置去 `ls ~`、`find ~ -name mcp_servers.yml`、猜 `~/Desktop/小雷版小龙虾`。
本版把**唯一来源 `~/.xiaolei/plugins/<name>/`** 与 `register(ctx)` 真实接口写死,
并明令禁止翻家目录/猜路径。

依赖事实 (写死前均已读码核对, 改文案前请复核):
  core/plugin_registry.py   PluginContext 八面注册 + plugin.yaml 字段 + activate()
  cli/handlers/mcp_handler.py  /mcp register 生成插件目录 / unregister 删目录
  core/multi_agent_v2/skills/skill_loader.py  SKILL.md frontmatter (name 必填)
  core/engine/dotenv_loader.py  用户级凭据 = ~/.xiaolei/.env (override=True)
"""
import re

from core.multi_agent_v2.prompts import get_builder

_BUILDER = get_builder()


def _content() -> str:
    return _BUILDER.load("system/mcp_config")


def test_mcp_config_module_file_exists():
    content = _content()
    assert content and content.strip(), "mcp_config.txt 必须存在且非空"


def test_mcp_config_module_names_single_source_of_truth():
    content = _content()
    # 唯一来源必须是用户插件目录 (data_path("plugins") → ~/.xiaolei/plugins)
    assert "~/.xiaolei/plugins" in content, "缺唯一来源目录 ~/.xiaolei/plugins/<name>/"
    assert "plugin.yaml" in content, "缺 plugin.yaml 清单"
    assert "def register(ctx)" in content, "缺 register(ctx) 入口"


def test_mcp_config_module_forbids_home_dir_hunting():
    content = _content()
    # 2026-11-14 现场: agent 用 ls ~ / find ~ 找配置 → 必须被明令禁止
    assert "find ~" in content, "缺「禁止 find 家目录」的禁令"
    assert "ls ~/.xiaolei/plugins/" in content, "缺唯一的核对命令 (只 ls 插件目录)"


def test_mcp_config_module_retired_paths_are_not_entrypoints():
    content = _content()
    # 退役/历史通道可以提, 但必须标明不是入口, 不能当配置方法教
    assert "已退役" in content, "仓库 plugins/ 应标注已退役"
    assert "config/mcp_servers.yml" in content, "应显式点名历史 yml 并说明启动不读"


def test_mcp_config_module_covers_mcp_registration_paths():
    content = _content()
    # A 路: /mcp register 一条命令生成插件
    assert "/mcp register" in content, "缺 /mcp register 快捷路"
    # B 路: 手写 register_mcp_server (stdio/http)
    assert "register_mcp_server" in content, "缺 ctx.register_mcp_server"
    assert "transport" in content and "stdio" in content and "http" in content, \
        "缺 transport=stdio|http 两种接法"


def test_mcp_config_module_covers_skill_provider():
    content = _content()
    assert "register_skill_provider" in content, "缺 ctx.register_skill_provider"
    assert "SKILL.md" in content, "缺 SKILL.md 产物"
    # 最省事路径: 外置 skill 目录（2026-11-14 才接进扫描根, 必须教这个）
    assert "~/.xiaolei/skills/" in content, "缺最省事的 ~/.xiaolei/skills/<name>/SKILL.md"
    assert "<available_skills>" in content, "缺「装好后进 available_skills」的验收口径"
    # frontmatter 必填项
    assert "name" in content and "description" in content, "缺 frontmatter 必填字段"


def test_mcp_config_module_says_restart_required():
    content = _content()
    assert "重启" in content and "boot_plugin_layer" in content, \
        "缺「配完需重启 CLI / boot_plugin_layer 通电」的时序说明"
    # 热重载后门也要给, 否则用户每次都要重启
    assert "/plugin reload" in content, "缺 /plugin reload 热重载口令"


def test_mcp_config_module_plugin_commands_match_implementation():
    """2026-11-14: /plugin create|list 原来只是空壳, 已实现成真读写,
    提示词不许再教「别用」; 三个口令必须都在且指向外部插件目录。"""
    content = _content()
    assert "/plugin create" in content, "缺 /plugin create（现已是真骨架生成）"
    assert "/plugin list" in content, "缺 /plugin list（现已是真清单）"
    assert "空壳" not in content, "create/list 已实现, 不许再写「空壳/别用」"


def test_mcp_config_module_token_goes_to_user_env():
    content = _content()
    assert "GITHUB_PERSONAL_ACCESS_TOKEN" in content, "缺 GitHub token env 名"
    assert "~/.xiaolei/.env" in content, "缺用户级凭据文件 ~/.xiaolei/.env"
    assert "禁止" in content and "密钥" in content, "缺「禁止明文写密钥 / 读别人 .env」"


def test_mcp_config_module_assembled_into_system():
    # 接线: react_core 的 on_llm_invoke 模块表必须带 mcp_config
    src = open(
        "core/multi_agent_v2/agents/react_core.py", encoding="utf-8"
    ).read()
    m = re.search(r'modules\.append\(\s*"mcp_config"\s*\)', src)
    assert m, "react_core.py 未把 mcp_config 加入 system 模块表"
    # 常驻: 必须在 if/else 任务分支之外 (两个分支都带)
    assert "decision_points" in src, "对照锚点 decision_points 还在"
    marker = src.index('"mcp_config"')
    branch = src.index("modules = [\"base\"]")
    assert marker > branch, "mcp_config 必须追加在任务分支之后 (常驻)"


def test_mcp_config_module_size_guard():
    # 体量护栏: 配置知识模块每轮都进 system, 不许无限膨胀。
    # 2026-11-14: 50 → 80 —— 重写成完整可抄的插件作者手册 (骨架/两条路/时序/验收),
    # 实测 ~60 行; 再涨就该拆独立模块, 而不是继续放宽。
    lines = [ln for ln in _content().splitlines() if ln.strip()]
    assert len(lines) <= 80, f"mcp_config 模块 {len(lines)} 行超护栏 80"
