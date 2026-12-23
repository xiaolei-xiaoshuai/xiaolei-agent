# tests/regress/test_regress_plugin_tool_builtlike_e2e.py
"""回归: 插件工具与内置工具并存进 LLM 可见集 (像内置工具一样被识别使用)

行为契约 (2026-10-02 验证):
  - 新系统插件 (PluginManager) 经 boot_plugin_layer 通电后, 其 register_tool
    声明的工具并入 V2 ToolRegistry;
  - ReAct 取工具走 discover_all() (内置工具懒加载进 _tools), 此时 LLM 实际
    看到的全量集合里, 内置工具与插件工具并存 (greet 样例插件);
  - 插件工具可像内置工具一样直接 handler() 调出结果。

为何单独守卫: P1-5 只验证了 boot 路径的 later-wins 写入; 本测试补
"通电→discover_all→并存→可调用" 这条端到端链路, 防止后续有人把
内置工具与插件工具拆开 (如插件工具只在 boot 时写入而 discover_all
不清理/不保留), 导致 LLM 看不到插件工具 → "插件没被真正识别"回归。
"""
import asyncio
from typing import List

import pytest


@pytest.fixture(autouse=True)
def _hermetic_greet_plugin(tmp_path, monkeypatch):
    """2026-11-10: 仓库 plugins/ 退役 → 原 bundled sample_greeting 不再随仓库分发。
    本文件守"通电→discover_all→并存→可调用"链路, 不守具体插件, 故在 tmp 用户
    目录造等价 greet 插件。"""
    import core.plugin_registry as pr
    bundled = tmp_path / "_bundled"
    user = tmp_path / "_user"
    bundled.mkdir(parents=True, exist_ok=True)
    d = user / "sample_greeting"
    d.mkdir(parents=True, exist_ok=True)
    (d / "plugin.yaml").write_text(
        'name: sample_greeting\nversion: 1.0.0\n'
        'description: "示例插件: 注册一个问候工具"\n'
        'pip_dependencies: []\nhooks: []\n', encoding="utf-8")
    (d / "__init__.py").write_text('''
def _greet(*args, **kwargs):
    payload = dict(kwargs)
    if args and isinstance(args[0], dict):
        payload.update(args[0])
    name = payload.get("name") or "朋友"
    greeting = payload.get("greeting") or "你好"
    return {"greeting": f"{greeting}, {name}!"}


def register(ctx):
    ctx.register_tool(
        name="greet",
        handler=_greet,
        schema={"description": "向指定的人打招呼",
                "parameters": {"type": "object",
                               "properties": {"name": {"type": "string"}}}},
        toolset="misc",
    )
''', encoding="utf-8")
    monkeypatch.setattr(pr, "_BUNDLED_PLUGINS_DIR", bundled)
    monkeypatch.setattr(pr, "_USER_PLUGINS_DIR", user)
    pr.reset_plugin_manager()
    yield
    pr.reset_plugin_manager()


def _fresh_v2reg():
    from core.multi_agent_v2.tools.tool_registry import ToolRegistry
    return ToolRegistry()


def test_booted_plugin_tool_coexists_with_builtin_for_llm():
    """通电插件工具 + discover_all → 内置与插件工具并存进 LLM 可见集。"""
    import core.plugin_registry as pr

    v2reg = _fresh_v2reg()

    async def _run():
        out = await pr.boot_plugin_layer(v2reg)
        # sample_greeting 是 bundled 插件, 注册 greet 工具
        assert "greet" in out.get("tools", {}), "greet 未被 boot 通电"
        # ReAct 取工具路径: discover_all (内置工具懒加载)
        tools = await v2reg.discover_all()
        return tools, out

    tools, out = asyncio.new_event_loop().run_until_complete(_run())
    names = [t.name for t in tools]

    # 1) 插件工具在 LLM 可见集里
    assert "greet" in names, "greet 未进 discover_all 全量集, LLM 看不到插件工具"
    # 2) 内置工具也在 (并存, 不是互斥)
    n_builtin = sum(1 for t in tools if t.server == "__builtin__" and "plugin" not in (t.tags or []))
    n_plugin = sum(1 for t in tools if "plugin" in (t.tags or []))
    assert n_builtin > 0, "内置工具应懒加载进来"
    assert n_plugin >= 1, "插件工具应与内置工具并存"


def test_plugin_tool_callable_like_builtin():
    """插件工具 handler 与内置工具一样可直接调出结果。"""
    import core.plugin_registry as pr

    v2reg = _fresh_v2reg()

    async def _run():
        return await pr.boot_plugin_layer(v2reg)

    out = asyncio.new_event_loop().run_until_complete(_run())
    assert "greet" in out.get("tools", {}), "greet 未注册"
    # 对同一个 v2reg 调 — boot 已把 greet 写进它的 _tools (与内置工具同桶)
    assert "greet" in v2reg._tools, "greet 未写入 registry._tools"
    td = v2reg._tools["greet"]
    res = td.handler(name="小雷", greeting="嗨")
    assert "小雷" in str(res), f"greet handler 结果未含目标: {res}"
