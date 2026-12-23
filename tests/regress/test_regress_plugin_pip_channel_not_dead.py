# tests/regress/test_regress_plugin_pip_channel_not_dead.py
"""P1-2 回归守卫: pip 入口通道显式删除 (不留"接口在但跑不通"死代码)

根因(隐患诊断 V1 P1-2): plugin_registry.py discover() L258 调 self._entrypoints()
却丢弃返回值、从不写进 _manifests — pip 第三通道"接口留了、实际不可用"。
且 activate() 用 Path(manifest.location) 读文件, 与 entrypoint 的 module 路径
location ("entrypoint:<value>") 不兼容, 补不活。

修复: 显式删除 _entrypoints 方法本体与其 discover 调用点 (死代码), 注释标 P2 未实现。
  保留 _ENTRYPOINT_GROUP 常量供 P2 恢复时引用。

治本: 不留死代码 — pip 通道要么真实现, 要么显式标注 P2, 不让未来读者误以为可用。

验收:
  - core/plugin_registry.py 源码不再含 def _entrypoints (死代码已删)
  - discover() 不再调 self._entrypoints() (无孤儿调用)
  - _ENTRYPOINT_GROUP 常量仍在 (P2 恢复入口保留)
  - pm.get_state() 正常返回 (通道删除不破坏枚举)
"""
import inspect

import core.plugin_registry as pr
from core.plugin_registry import PluginManager, get_plugin_manager, reset_plugin_manager


class TestPipChannelNotDead:
    def test_entrypoints_method_removed(self):
        """死代码 _entrypoints 方法体已删除"""
        assert not hasattr(PluginManager, "_entrypoints"), "死代码 _entrypoints 应已删除"

    def test_discover_no_orphan_entrypoint_call(self):
        """discover 源码不再调 self._entrypoints() (无孤儿调用)"""
        src = inspect.getsource(PluginManager.discover)
        assert "self._entrypoints()" not in src, "discover 不应再调 _entrypoints"

    def test_entrypoint_group_constant_preserved(self):
        """_ENTRYPOINT_GROUP 常量保留 (P2 恢复入口)"""
        assert hasattr(pr, "_ENTRYPOINT_GROUP"), "P2 恢复入口 _ENTRYPOINT_GROUP 应保留"
        assert pr._ENTRYPOINT_GROUP == "xiaolei_agent.plugins"

    def test_discover_state_still_works(self, tmp_path, monkeypatch):
        """删除通道后, discover/get_state 仍正常 (两通道: bundled + user)"""
        monkeypatch.setattr(pr, "_BUNDLED_PLUGINS_DIR", tmp_path / "bundled")
        monkeypatch.setattr(pr, "_USER_PLUGINS_DIR", tmp_path / "no_user")
        reset_plugin_manager()
        pm = get_plugin_manager()
        st = pm.get_state()
        for key in ("total", "bundled", "user", "activated", "tools"):
            assert key in st, f"get_state 应含 {key}"
