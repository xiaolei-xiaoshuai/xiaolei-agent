# tests/regress/test_regress_config_set_updates_os_environ.py
"""回归守卫: /config set 写完 ~/.xiaolei/.env 后必须立即灌 os.environ.

根因 (2026-11-20): save_env_value 只写文件不灌进程 env。env 门控插件
(github_mcp 等) 的 register() 读 os.environ —— 用户 /config set 配好 token
后 /plugin reload, reload 路径 (修复后) 会重跑 register(), 但 os.environ 里
没有新值 → 仍缺席。必须 /config set 当场灌 os.environ, 两步才闭环。

守卫目标:
  1. set_config 写完后 os.environ[key] == value (当场可见);
  2. 提示语不再误导 (旧文案「下次启动即生效」对新灌 os.environ 的 env 门控
     插件是错的; 新文案须提 /plugin reload)。
hermetic: XIAOLEI_STATE_DIR 指 tmp (conftest 默认), os.environ 用完 pop 还原。
"""
import os
import asyncio

_SENTINEL_KEY = "REGRESS_CONFIG_SET_GH_TOKEN"


def test_set_config_updates_os_environ(monkeypatch, tmp_path):
    """set_config 写完文件后 os.environ 必须当场有值 (旧实现必红)。"""
    import core.paths
    from cli import config_tools

    monkeypatch.delenv(_SENTINEL_KEY, raising=False)
    try:
        asyncio.run(config_tools.ConfigTools.set_config(_SENTINEL_KEY, "gh_test_value"))
        assert os.environ.get(_SENTINEL_KEY) == "gh_test_value", (
            "set_config 必须灌 os.environ (env 门控插件 /plugin reload 依赖)")
        # 文件也写对了 (路径在 hermetic state dir, 不碰 ~/.xiaolei)
        env_file = core.paths.state_dir() / ".env"
        assert env_file.is_file(), "save_env_value 须落到 hermetic state dir"
        assert _SENTINEL_KEY in env_file.read_text(encoding="utf-8")
    finally:
        os.environ.pop(_SENTINEL_KEY, None)


def test_set_config_hint_mentions_plugin_reload():
    """提示语须提 /plugin reload (旧「下次启动即生效」文案不许回来)。"""
    import inspect
    from cli.config_tools import ConfigTools
    src = inspect.getsource(ConfigTools.set_config)
    assert "/plugin reload" in src, "提示语须指导 env 门控插件走 /plugin reload"
    assert "下次启动即生效" not in src, "旧误导文案不许回来 (os.environ 已当场灌)"
