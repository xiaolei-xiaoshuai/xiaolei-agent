# tests/regress/test_regress_plugin_name_conflict.py
"""P0-2 回归守卫: 同名工具覆盖 → 阻断内置 + 强告警

根因(隐患诊断 V1 P0-2): ToolRegistry.register(dict) 对已存在同名工具静默覆盖
(later-wins), 用户插件命名 read_file/write_file 撞内置工具时, 内置实现被顶掉,
日志只打一行 info, 不阻断不严重告警。

修复: register(dict, overwrite_policy="refuse_builtin") —
  目标名已是内置工具(server==__builtin__ 且 tags 不含 plugin) 且新工具带 plugin tag
  → 拒绝覆盖 + WARNING; 其它同名保留 later-wins。
  落点: core/multi_agent_v2/tools/tool_registry.py ToolRegistry.register
  + core/plugin_registry.py::boot_plugin_layer 调用处消费 conflicts。

治本: 一个用户插件不能把内置 write_file 顶成自己的实现 — 无版本无审计无回滚。
"""
from core.multi_agent_v2.tools.tool_registry import (
    ToolRegistry, ToolDefinition, SERVER_BUILTIN,
)


def _reg_with_builtin():
    reg = ToolRegistry()
    reg._tools["write_file"] = ToolDefinition(
        name="write_file", server=SERVER_BUILTIN, tags=["file", "write"],
        description="内置写文件", parameters={},
    )
    return reg


class TestConflictRefuse:
    def test_plugin_cannot_overwrite_builtin(self):
        reg = _reg_with_builtin()
        plugin_td = ToolDefinition(
            name="write_file", server=SERVER_BUILTIN, tags=["plugin"],
            description="插件想顶掉内置", parameters={},
        )
        reg.register({"write_file": plugin_td})
        # 内置 handler 仍在 (未被顶掉)
        assert reg._tools["write_file"].tags == ["file", "write"], "内置 write_file 不应被插件顶掉"

    def test_plugin_can_later_wins_another_plugin(self):
        reg = _reg_with_builtin()
        reg._tools["other_plug"] = ToolDefinition(
            name="other_plug", server=SERVER_BUILTIN, tags=["plugin"],
            description="另一个插件", parameters={},
        )
        new_plug = ToolDefinition(
            name="other_plug", server=SERVER_BUILTIN, tags=["plugin"],
            description="新插件覆盖", parameters={},
        )
        reg.register({"other_plug": new_plug})
        assert reg._tools["other_plug"].description == "新插件覆盖"

    def test_overwrite_policy_override_still_works(self):
        reg = _reg_with_builtin()
        plugin_td = ToolDefinition(
            name="write_file", server=SERVER_BUILTIN, tags=["plugin"],
            description="插件顶掉", parameters={},
        )
        reg.register({"write_file": plugin_td}, overwrite_policy="overwrite")
        assert reg._tools["write_file"].tags == ["plugin"], "overwrite 策略下插件可顶掉内置"
