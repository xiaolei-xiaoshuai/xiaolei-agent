"""react_core 里每个 `from core.engine.llm_backend import X` 必须真实解析
(2026-11-14 f7a71410 feat tool_shelf 事故)。

现场: f7a71410 给 react_core 加了 `adjust_params_for_model` (3 处调用点)
和 `probe_capabilities` (L3963, try 块内) 的调用点, 但两个函数体从未落地
llm_backend →
① adjust_params: 主循环每次 LLM 调用在 import 处抛 ImportError, 被 except
   吞成 "LLM 调用失败: cannot import name ..." → 任务 1 轮 0 工具即
   interrupted (小雷考题 01 探针 0.87s 秒退, LLM 层零调用);
② probe_capabilities: ImportError 被 try 吞, <model_capabilities> 注入
   静默失效 (非致命降级)。

守卫两层:
① 源码级: 抽 react_core.py 全部 llm_backend import 名 → 运行时逐个 hasattr,
   任何"加了调用点忘了落地函数体"的同类变体都被拦 (本事故根因);
② 行为级: adjust_params_for_model 保守语义 (未知模型透传) +
   probe_capabilities 只报确定能力 (空表 → 空 dict, 不误报 vision 等)。
"""


import ast
from pathlib import Path


def _react_core_llm_backend_imports():
    """react_core.py 里所有 `from core.engine.llm_backend import <name>` 的名字。"""
    # 2026-11-14: 本测试在 tests/regress/ 下 → 仓根是 parents[2] (不是 parents[1]=tests)
    src = (Path(__file__).resolve().parents[2] /
           "core" / "multi_agent_v2" / "agents" / "react_core.py").read_text(encoding="utf-8")
    names = set()
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.ImportFrom) and node.module == "core.engine.llm_backend":
            for a in node.names:
                names.add(a.name)
    return names


def test_every_llm_backend_import_in_react_core_resolves():
    """事故复现门: 任何一个 import 名在 llm_backend 缺失 → 红。"""
    import core.engine.llm_backend as lb

    names = _react_core_llm_backend_imports()
    assert names, "react_core 里一个 llm_backend import 都没抽到 — 抽取逻辑坏了"
    missing = [n for n in sorted(names) if not hasattr(lb, n)]
    assert not missing, (
        f"react_core 引用了 llm_backend 不存在的名字 (f7a71410 同类事故): {missing}")


def test_adjust_params_unknown_model_passthrough():
    """未知模型 / 空模型名 → 原样透传 (不猜上限)。"""
    from core.engine.llm_backend import adjust_params_for_model

    assert adjust_params_for_model("agnes-3.0-flash", temperature=0.7, max_tokens=32768) == (0.7, 32768)
    assert adjust_params_for_model("", temperature=0.1, max_tokens=4096) == (0.1, 4096)


def test_adjust_params_return_shape_matches_call_site():
    """调用点解包 `t, m = adjust_params_for_model(...)` — 必须 2 元组 (float, int)。"""
    from core.engine.llm_backend import adjust_params_for_model

    t, m = adjust_params_for_model("glm", temperature=0.5, max_tokens=8192)
    assert isinstance(t, float)
    assert isinstance(m, int)


def test_probe_capabilities_returns_dict_and_never_fabricates():
    """无实测能力数据 → 空 dict (调用点注入段自然消失, 不误报 vision 等)。"""
    from core.engine.llm_backend import probe_capabilities

    caps = probe_capabilities("no-such-model-xyz")
    assert isinstance(caps, dict)
    assert "vision" not in caps
    assert "passthrough" not in caps
