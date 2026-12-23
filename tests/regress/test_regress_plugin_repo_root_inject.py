"""回归守卫: boot_plugin_layer 注入 XIAOLEI_REPO_ROOT (time_mcp cwd 依赖根因).

根因 (2026-09-20 插件审计):
  用户插件 time_mcp 在 **import 期**用
  `Path(os.environ.get("XIAOLEI_REPO_ROOT") or os.getcwd())` 定位
  mcp/time_mcp_server.py — 全仓无任何代码设置该 env。从非项目根 cwd 启动
  (python /path/to/cli.py / Web 端) → MCP 脚本路径指错 → time-mcp 静默失联。

修复位置:
  - core/plugin_registry.py boot_plugin_layer() 激活前
    os.environ.setdefault("XIAOLEI_REPO_ROOT", 仓库根) — 显式 env 永远优先。

守卫目标: 探针用户插件在 import 期捕获到的 XIAOLEI_REPO_ROOT 必须是仓库根,
与 cwd 无关; 显式设置时不被覆盖。
"""
import os
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]


def _make_probe_plugin(state_dir: Path, out_file: Path) -> Path:
    """造一个 import 期捕获 XIAOLEI_REPO_ROOT 的探针用户插件"""
    d = state_dir / "plugins" / "repo_probe"
    d.mkdir(parents=True, exist_ok=True)
    (d / "plugin.yaml").write_text(
        "name: repo-probe\nversion: 1.0.0\ndescription: probe\n"
        "pip_dependencies: []\nhooks: []\n", encoding="utf-8")
    (d / "__init__.py").write_text(f'''
import os

def register(ctx):
    with open({str(out_file)!r}, "w", encoding="utf-8") as _f:
        _f.write(os.environ.get("XIAOLEI_REPO_ROOT", "<unset>"))

def _noop():
    return "probe-ok"
''', encoding="utf-8")
    return d


@pytest.mark.asyncio
async def test_boot_injects_repo_root_independent_of_cwd(
        monkeypatch, tmp_path):
    """从任意 cwd 启动, 探针插件 import 期也必须拿到仓库根

    用户插件目录由 discover() 调用时懒解析 data_path("plugins") (2026-09-23 起,
    不再 import 期固化)。探针先建好再 boot: 新位 $XIAOLEI_STATE_DIR/plugins
    存在 → 解析到 hermetic state 目录。
    """
    state = Path(os.environ.get("XIAOLEI_STATE_DIR"))
    assert state is not None  # hermetic conftest 保证
    out = state / "probe_repo_root.txt"
    _make_probe_plugin(state, out)

    import core.plugin_registry as pr  # noqa: E402  (固化依赖上方先建探针)
    monkeypatch.delenv("XIAOLEI_REPO_ROOT", raising=False)
    monkeypatch.chdir(tmp_path)  # 模拟外部 cwd 启动

    await pr.boot_plugin_layer()

    assert out.exists(), "探针插件未被激活 (发现/加载链路异常)"
    captured = out.read_text(encoding="utf-8")
    assert captured == str(REPO_ROOT), (
        f"XIAOLEI_REPO_ROOT 注入失败: 捕获 {captured!r} != 仓库根 {REPO_ROOT!r}")


@pytest.mark.asyncio
async def test_explicit_env_wins_over_injection(monkeypatch, tmp_path):
    """显式 XIAOLEI_REPO_ROOT 必须优先于 setdefault 注入 (test1 已 import)"""
    import core.plugin_registry as pr  # noqa: E402
    monkeypatch.setenv("XIAOLEI_REPO_ROOT", "/custom/root")
    monkeypatch.chdir(tmp_path)
    await pr.boot_plugin_layer()
    assert os.environ["XIAOLEI_REPO_ROOT"] == "/custom/root"
