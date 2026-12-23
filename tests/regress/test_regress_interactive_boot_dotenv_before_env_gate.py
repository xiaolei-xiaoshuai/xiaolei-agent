# tests/regress/test_regress_interactive_boot_dotenv_before_env_gate.py
"""回归守卫: 交互路径 enhanced_cli.main 必须在 env 门控插件 boot 前灌凭据 dotenv.

根因 (2026-11-18 10:32 用户现场: 让 agent 查 GitHub 项目, 它没用 GitHub MCP):
- 非交互路径 (根 cli.py::_prepare_runtime) 一直是 "先 load_credential_env 再
  boot_plugin_layer"; 交互路径 (_run_interactive → enhanced_cli.main) **漏了这一步**
  直接 boot。github_mcp 插件 register() 读 GITHUB_PERSONAL_ACCESS_TOKEN 门控,
  boot 那一刻 shell 没导出 token、llm_backend import 期的 dotenv 加载又晚于 boot
  (首次 LLM 调用才发生) → 插件判"缺 token 跳过注册" → LLM 工具表里没有
  [github-mcp] 一整类工具, agent 只能退化成 web_search/fetch_url/shell。
- 实测对照: 灌 dotenv 后 boot → mcp_servers 出现 github-mcp (12 工具);
  不灌 → mcp_servers 无 github-mcp (github_mcp 模块仍 activated=True, 静默跳过)。
- 附带: _prepare_runtime 的 `except Exception: pass` 全静默 → 同类故障查无痕迹,
  改成 stderr 留一句人话 (env 门控插件缺席的最常见根因)。

守卫目标 (旧实现必红):
  1. 顺序: enhanced_cli.main 里 load_credential_env 严格先于 boot_plugin_layer,
     且 project_env 指向项目根 .env (parents[1], 非用户目录);
  2. dotenv 失败不再静默: main 的 except 必须 log (log_warning, 含"env 门控"字样);
  3. 根 cli.py::_prepare_runtime 的 except 不再裸 pass (留 stderr 痕迹, 含 github_mcp);
  4. 语义复刻: 门控假插件 (缺哨兵 token 不注册) 在 "先灌 dotenv 再 boot" 序下
     注册成功, 缺这一步则缺席 (与 github_mcp 同款门控形状)。
hermetic: 假插件写进 XIAOLEI_STATE_DIR (conftest 每测试指 tmp), 不碰 ~/.xiaolei,
不读真实 .env (load_credential_env 被 monkeypatch 成哨兵注入)。
"""
import os
from pathlib import Path

import core.engine.dotenv_loader as dotenv_loader
import core.plugin_registry as pr


def _load_root_cli():
    """按文件路径加载根目录 cli.py (同目录 cli/ 包会遮蔽 `import cli`)。"""
    import importlib.util
    root_cli = Path(__file__).resolve().parents[2] / "cli.py"
    spec = importlib.util.spec_from_file_location("_xiaolei_root_cli_g2", str(root_cli))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _enhanced_cli_main_source() -> str:
    src = Path(__file__).resolve().parents[2] / "cli" / "enhanced_cli.py"
    text = src.read_text(encoding="utf-8")
    start = text.index("async def main(")
    # 到下一个模块级 def/class 为止（按字符偏移切，不是行号）
    rest = text[start:]
    lines = rest.splitlines(keepends=True)
    end = len(rest)
    offset = len(lines[0])
    for line in lines[1:]:
        if line.startswith(("def ", "class ")):
            end = offset
            break
        offset += len(line)
    return rest[:end]


def test_main_loads_dotenv_strictly_before_boot():
    src = _enhanced_cli_main_source()
    i_load = src.find("load_credential_env")
    i_boot = src.find("boot_plugin_layer")
    assert i_load > 0, "enhanced_cli.main 缺 load_credential_env 调用 (10:32 根因)"
    assert i_boot > 0, "enhanced_cli.main 缺 boot_plugin_layer (回归)"
    assert i_load < i_boot, "dotenv 必须严格先于 boot (门控在 register() 读 env)"
    assert "parents[1]" in src[i_load:i_boot], "project_env 须指项目根 .env (parents[1])"


def test_main_dotenv_failure_not_silent():
    src = _enhanced_cli_main_source()
    i_load = src.find("load_credential_env")
    block = src[i_load:i_load + 800]
    assert "log_warning" in block, "dotenv 加载失败必须留痕 (log_warning), 不许静默"
    assert "env 门控插件" in block, "留痕文案要说清后果 (env 门控插件可能缺席)"


def test_root_prepare_runtime_no_silent_except():
    cli = _load_root_cli()
    import inspect
    src = inspect.getsource(cli._prepare_runtime)
    assert "except Exception:\n        pass" not in src, "_prepare_runtime 不许再全静默 except"
    assert "github_mcp" in src, "留痕须点名最常见的 env 门控插件 (github_mcp)"


_SENTINEL = "REGRESS_INTERACTIVE_BOOT_TOKEN"


def test_gated_plugin_registers_only_when_dotenv_loaded(monkeypatch, tmp_path):
    """语义复刻: 假门控插件 (缺哨兵不注册) — 先灌 dotenv 再 boot 才通电。"""
    import core.paths
    monkeypatch.delenv(_SENTINEL, raising=False)
    # 假插件落进 hermetic state dir (conftest 已把 XIAOLEI_STATE_DIR 指 tmp)
    plug = core.paths.state_dir() / "plugins" / "sentinel_mcp"
    plug.mkdir(parents=True, exist_ok=True)
    (plug / "plugin.yaml").write_text("name: sentinel_mcp\nversion: '1.0'\n", encoding="utf-8")
    (plug / "__init__.py").write_text(
        "import os\n"
        "def register(ctx):\n"
        f'    if not os.environ.get("{_SENTINEL}", "").strip():\n'
        "        return\n"
        '    ctx.register_mcp_server(name="sentinel-mcp", command="echo", transport="stdio")\n',
        encoding="utf-8",
    )

    # 假 dotenv: 模拟项目 .env 持有哨兵 token (不读真实 .env)
    def _fake_load(project_env=None):
        os.environ[_SENTINEL] = "sentinel_on"
        return [Path("fake-project.env")]
    monkeypatch.setattr(dotenv_loader, "load_credential_env", _fake_load)

    # ── 旧序 (无 dotenv 步骤, 直接 boot): 门控缺席 ──
    pm0 = pr.get_plugin_manager(force_new=True)
    pm0.discover(force=True)
    pm0.activate_all()
    assert "sentinel-mcp" not in pm0._mcp_servers, "缺 token 时门控插件必须不注册 (同 github_mcp)"

    # ── 新序 (main() 现状: 先灌 dotenv 再 boot): 门控通电 ──
    dotenv_loader.load_credential_env(project_env=Path("fake"))
    pm1 = pr.get_plugin_manager(force_new=True)
    pm1.discover(force=True)
    pm1.activate_all()
    assert "sentinel-mcp" in pm1._mcp_servers, "灌完 dotenv 后 boot, 门控插件必须注册"
