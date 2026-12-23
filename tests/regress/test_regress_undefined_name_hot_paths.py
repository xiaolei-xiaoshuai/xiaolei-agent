"""回归守卫: 热路径里"引用了不存在的名字"会把优雅降级变成莫名其妙的中断。

2026-11-13 排查「执行到后面就不动了 / 没法用了」时, 用 ruff F821 扫全库抓到五处
真崩溃点 (平时都不是测试可见的: 被 except 吞掉, 或只在特定分支触发):

① `core/multi_agent_v2/agents/react_core.py` 的「空响应」防御:
       if not reply and not tool_calls:
   该分支所在的 `on_llm_invoke` 里, `tool_calls` 的赋值在**这行之后** →
   每次 LLM 返回空串 (429 风暴 / 超时 / 截断后常见) 就在此处抛
   `UnboundLocalError`(=NameError 子类), 被外层 `except Exception` 吞成
   `exit_reason=llm_error: name 'tool_calls' is not defined` 直接中断本轮 ——
   本该走 `llm_empty_response` 的优雅收尾变成"跑到一半没了"。
   修: `not getattr(reply, "tool_calls", None)`。

② `core/engine/llm_backend.py` 非流式 FORBID_MOCK 分支的 f-string 用未定义的 `_bn`
   (赋值在函数更后面): 一开 `XIAOLEI_LLM_FORBID_MOCK=1` 就 NameError。
   修: `_profile.display()`。（另一个函数里有合法的局部 `_bn`, 按分支判定别误伤。）

③ `core/engine/llm_backend.py` 流式缓存写入用未定义的 `_cache_key` → 整段被
   `except Exception: pass` 吞掉, 流式路径响应缓存**从来没写进去过**。
   修: 就地按非流式同款口径算 key。

④ `core/multi_agent_v2/tools/edit.py::_indentation_match` 写 `content_lines`
   (该函数只有 `lines`) → 缩进匹配策略一命中就 NameError, 这次编辑直接失败。

⑤ `core/memory/short_term_memory.py` 用了 `asyncio` 却没 import →
   `_llm_summarize` 每次都抛 NameError 被 except 吞掉, LLM 摘要从来没有真正跑过。
   同批还修了 `cli/ui_components.py::StatusBar` 的裸 `Layout`(模块别名是 RichLayout)
   与 `core/workflow/automation_workflow.py` 里早已不存在的 `get_mcp_agent()`。

红线: 只补名字/改调用点, 不改这些分支的判定语义与出口。
"""

import ast
import builtins
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

_BUILTIN_NAMES = set(dir(builtins))

REACT = REPO_ROOT / "core" / "multi_agent_v2" / "agents" / "react_core.py"
BACKEND = REPO_ROOT / "core" / "engine" / "llm_backend.py"


def _tree(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"))


def _loaded_names(node) -> set:
    return {n.id for n in ast.walk(node)
            if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)}


def _enclosing_funcs(tree, target) -> list:
    funcs = [n for n in ast.walk(tree)
             if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
             and n.lineno <= target.lineno <= (n.end_lineno or n.lineno)]
    return sorted(funcs, key=lambda n: n.lineno, reverse=True)


# ── ① 空响应防御不得引用尚未赋值的 tool_calls ────────────────────────────

def test_empty_reply_branch_does_not_use_bare_tool_calls():
    tree = _tree(REACT)
    found = False
    for node in ast.walk(tree):
        if not isinstance(node, ast.If):
            continue
        if "llm_empty_response" not in ast.unparse(node):
            continue
        found = True
        assert "tool_calls" not in _loaded_names(node.test), (
            "空响应分支的判定直接读了 tool_calls —— 该名字在此处尚未赋值, "
            "LLM 返回空串即 UnboundLocalError (修法: getattr(reply, 'tool_calls', None))")
        assert "getattr(reply" in ast.unparse(node.test), (
            "空响应判定应走 getattr(reply, ...) 的安全读取")
    assert found, "没找到 llm_empty_response 分支 (判定文本被改? 守卫需同步迁移)"


def test_empty_reply_condition_is_evaluable_without_tool_calls_name():
    """行为断言: 空 reply 时该条件必须能求值 (旧写法必抛 NameError/UnboundLocalError)。"""
    expr = 'not reply and not getattr(reply, "tool_calls", None)'
    assert eval(expr, {}, {"reply": ""}) is True        # noqa: S307 - 固定字符串
    assert eval(expr, {}, {"reply": "答案"}) is False   # noqa: S307


# ── ② FORBID_MOCK 分支不得引用未定义的 _bn ──────────────────────────────

def test_forbid_mock_branch_has_no_undefined_bn():
    tree = _tree(BACKEND)
    found = False
    for node in ast.walk(tree):
        if not isinstance(node, ast.If):
            continue
        body = ast.unparse(node)
        if "_llm_429_forbid_mock" not in ast.unparse(node.test) or "raise" not in body:
            continue
        found = True
        if "_bn" not in _loaded_names(node):
            continue
        # `_bn` 必须在**本函数内、且在这一行之前**被赋过值才算合法
        # (旧 bug 正是"函数后面才赋 _bn, 前面先用" → UnboundLocalError)
        funcs = _enclosing_funcs(tree, node)
        assert funcs, "FORBID_MOCK 分支不在函数里?"
        stores = [n.lineno for n in ast.walk(funcs[0])
                  if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)
                  and n.id == "_bn"]
        assert stores and min(stores) < node.lineno, (
            f"FORBID_MOCK 分支 (行 {node.lineno}) 读了此处尚未赋值的 _bn "
            f"(赋值行: {stores or '无'}) → 一开开关就 NameError "
            "(修法: _profile.display())")
    assert found, "没找到 FORBID_MOCK 分支 (守卫需同步迁移)"


# ── ③ 流式缓存写入必须能算到 _cache_key ─────────────────────────────────

def test_stream_cache_write_has_cache_key_in_scope():
    tree = _tree(BACKEND)
    writes = [n for n in ast.walk(tree)
              if isinstance(n, ast.Assign)
              and "self._resp_cache[_cache_key]" in ast.unparse(n)]
    assert writes, "缓存写入点没了? 守卫需同步迁移"
    for w in writes:
        funcs = _enclosing_funcs(tree, w)
        assert funcs, f"{BACKEND.name}:{w.lineno} 缓存写入不在函数里?"
        assigned = any(
            isinstance(n, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == "_cache_key" for t in n.targets)
            for fn in funcs for n in ast.walk(fn)
        )
        assert assigned, (
            f"{BACKEND.name}:{w.lineno} 作用域链里没有计算 _cache_key → "
            "NameError 被 except 吞掉, 缓存永远写不进去")


# ── ④ 编辑工具缩进匹配不得用 content_lines ─────────────────────────────

def test_indentation_match_strategy_actually_works():
    """缩进匹配策略必须能真的改文件 (旧代码 content_lines 未定义 → 稳稳 NameError)。"""
    from core.multi_agent_v2.tools.edit import SmartEditor

    ed = SmartEditor()
    content = "def f():\n    a = 1\n    b = 2\n"
    res = ed._indentation_match(content, "    a = 1", "    a = 99")
    assert res.success is True, f"缩进匹配应成功, 实际: {getattr(res, 'error', '')}"
    assert "    a = 99" in ed.original_content, (
        f"缩进必须保留, 实际内容: {ed.original_content!r}")
    assert "def f():" in ed.original_content, "上下文不能被吃掉"


def test_edit_indentation_match_has_no_undefined_name():
    """按**作用域**判定: 只看 `_indentation_match` 自己的名字表 + 模块顶层名字。

    别整文件扫 —— 同类的其它方法 (如 context-line 匹配) 里 `content_lines`
    是合法局部变量, 整文件扫会误伤。
    """
    path = REPO_ROOT / "core" / "multi_agent_v2" / "tools" / "edit.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))

    fn_node = next(
        n for n in ast.walk(tree)
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
        and n.name == "_indentation_match"
    )
    module_names = set()
    for stmt in tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            module_names.add(stmt.name)
        elif isinstance(stmt, (ast.Import, ast.ImportFrom)):
            module_names |= {(a.asname or a.name).split(".")[0] for a in stmt.names}
        else:
            module_names |= {n.id for n in ast.walk(stmt)
                             if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}

    local = {n.id for n in ast.walk(fn_node)
             if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}
    local |= {a.arg for a in fn_node.args.args}
    loaded = {n.id for n in ast.walk(fn_node)
              if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)}

    missing = loaded - local - module_names - _BUILTIN_NAMES
    assert not missing, f"`_indentation_match` 引用了未定义名字: {sorted(missing)}"
    assert "content_lines" not in local, (
        "`_indentation_match` 自己定义了 content_lines? 该函数用的是 lines, "
        "旧 bug 是读了从未赋值的 content_lines")


# ── ⑤ 短时记忆 / 状态栏 / 自动化 MCP 步骤的未定义名 ─────────────────────

def test_short_term_memory_imports_asyncio():
    """`_llm_summarize` 用 asyncio; 没 import 就被 except 吞成"摘要从来不做"。"""
    src = (REPO_ROOT / "core" / "memory" / "short_term_memory.py").read_text(
        encoding="utf-8")
    assert "\nimport asyncio" in src, "short_term_memory 必须 import asyncio"


def test_status_bar_instantiates():
    """`StatusBar` 里写裸 `Layout` (模块别名是 RichLayout) → 一实例化就 NameError。"""
    from cli.ui_components import StatusBar

    bar = StatusBar()
    bar.update("ok")          # 旧代码走到这附近就炸


def test_automation_workflow_has_no_missing_mcp_agent():
    """MCP 步骤不许再调用早已不存在的 `get_mcp_agent`。

    用 AST 判"有没有真的调用", 不按字符串扫文件 —— 解释性注释里出现这个名字
    是允许的 (而且旧 import 已被注释掉, 字符串扫必然误报)。
    """
    path = REPO_ROOT / "core" / "workflow" / "automation_workflow.py"
    src = path.read_text(encoding="utf-8")
    tree = ast.parse(src)

    called = {
        n.func.id
        for n in ast.walk(tree)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
    }
    assert "get_mcp_agent" not in called, (
        "automation_workflow 仍调用早已不存在的 get_mcp_agent → MCP 步骤必 NameError")
    assert "get_mcp_client" in called, "应改走现行 MCP 客户端 (get_mcp_client)"
