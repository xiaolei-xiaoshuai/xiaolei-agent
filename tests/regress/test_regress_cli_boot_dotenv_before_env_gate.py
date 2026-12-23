"""回归守卫: cli._prepare_runtime 必须在 env 门控插件 boot 前灌入凭据 dotenv.

根因 (2026-11-08 C05 github-mcp 0 次工具调用 · 现场「~/.xiaolei/plugins/github_mcp 缺
GITHUB_PERSONAL_ACCESS_TOKEN, 跳过注册」):
load_credential_env 此前只在 core.engine.llm_backend 被 import 时执行 (远晚于 boot)。
github_mcp 插件的 register() env 门控 (无 token 不注册) 在 boot_plugin_layer 期间读
os.environ — 那一刻项目根 .env (持有有效 token) 还没灌入 → 跳过注册 → LLM 工具表里
**根本没有** [github-mcp] 工具 → 模型无论如何都调不到 (0 调用)。
plugin_registry 注释承诺的「dotenv 已灌, 门控读得到值」在 cli 启动序列里从未落地。

修法: _prepare_runtime 在 boot_plugin_layer 之前显式
load_credential_env(project_env=<cli.py 根目录>/.env)
(用户级 ~/.xiaolei/.env override > .op.env > 项目 .env 补缺)。

守卫目标 (旧实现「无 dotenv 注入」必红):
  1. 顺序: load_credential_env 严格先于 boot_plugin_layer;
  2. project_env 指向 cli.py 根目录的 .env (非 None / 非用户目录);
  3. 灌入的凭据在 boot_plugin_layer 执行时**对门控可见** (哨兵 env 模拟 token)。
hermetic: 全程 monkeypatch 假的 load_credential_env, 不读真实 .env / 不碰 ~/.xiaolei。
"""
import asyncio
import os
from pathlib import Path


def _fake_load(rec, sentinel_key):
    def _load(project_env=None):
        rec.append(("load", project_env))
        os.environ[sentinel_key] = "regress_sentinel"
        return []
    return _load


def _load_root_cli():
    """按文件路径加载根目录 cli.py — 同目录有 cli/ 包 (__init__.py) 会遮蔽
    `import cli`, 直接 import 拿到的是包不是脚本 (Pyright 也报同样歧义)。"""
    import importlib.util
    root_cli = Path(__file__).resolve().parents[2] / "cli.py"
    spec = importlib.util.spec_from_file_location("_xiaolei_root_cli", str(root_cli))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_prepare_runtime_loads_dotenv_before_plugin_gate(monkeypatch):
    cli = _load_root_cli()
    import core.mcp.plugin_bridge as pbr
    import core.plugin_registry as pr

    SENTINEL = "REGRESS_BOOT_GH_SENTINEL"
    monkeypatch.delenv(SENTINEL, raising=False)
    rec = []
    # cli._prepare_runtime 内部是「函数体内惰性 import」→ patch 模块属性即生效,
    # 且真实 .env 全程不被读取。
    monkeypatch.setattr(
        "core.engine.dotenv_loader.load_credential_env",
        _fake_load(rec, SENTINEL))

    seen = {}

    async def fake_boot():
        rec.append(("boot", None))
        seen["sentinel_at_boot"] = os.environ.get(SENTINEL)

    async def fake_connect():
        rec.append(("connect", None))

    monkeypatch.setattr(pr, "boot_plugin_layer", fake_boot)
    monkeypatch.setattr(pbr, "connect_all_plugin_mcp_servers", fake_connect)

    asyncio.run(cli._prepare_runtime())

    # _prepare_runtime 的 try/except: pass 会吞掉一切异常 — 先证明确实执行到了两步,
    # 防止「异常被吞 → rec 为空 → 下面断言空转」。
    steps = [s for s, _ in rec]
    assert "boot" in steps and "connect" in steps, (
        f"boot/connect 未执行, _prepare_runtime 可能整体异常被吞: rec={rec}")

    # 核心顺序断言 (旧实现必红: rec 里没有 load)
    assert "load" in steps, (
        "_prepare_runtime 未灌凭据 dotenv → env 门控插件 (github_mcp 等) "
        "注册时读空 env 被跳过")
    assert steps.index("load") < steps.index("boot"), (
        "load_credential_env 必须严格先于 boot_plugin_layer, "
        "否则门控在注册时读到的还是空 env (2026-11-08 C05 github-mcp 0 调用现场)")

    # project_env 必须指向 cli.py 根目录的 .env
    load_env = rec[steps.index("load")][1]
    assert load_env is not None, "project_env 为 None → 项目根 .env 永远补不进来"
    assert Path(load_env).name == ".env"
    assert Path(load_env).resolve().parent == Path(cli.__file__).resolve().parent, (
        "project_env 必须指向 cli.py 所在根目录的 .env, 实际: %s" % load_env)

    # 灌入的凭据在 boot 时对门控可见
    assert seen["sentinel_at_boot"] == "regress_sentinel", (
        "load_credential_env 灌入的 token 在 boot_plugin_layer 执行时不可见")
