# tests/regress/test_regress_mcp_shadow_and_search_guard.py
"""回归守卫: MCP 影子工具抑制 + 通用重复调用拦截 + 搜索护栏

## 事故 (2026-10-20, deerflow 真实 CLI 复测)

现场日志 (xl_deerflow3.log) 三件事：

1. **子代理挑错工具** —— 明明有内置 `read_file`，它去调 MCP filesystem 的
   `read_text_file`，而且把**目录**当文件读：
       read_text_file({'path': '/Volumes/.../deerflow'})   ← 这是目录，必失败
   内置 `read_file` 的目录守卫 / `[已读]` 去重 / 循环检测全被绕过。

2. **同一条命令重复 49 次** —— `list_directory` 共 49 次，其中 32 次是
   **完全同一条**（同 path、结果一字不差），无人拦截，一路烧 429 配额。

3. **主代理扫全盘** —— 子代理全灭后调用
       search_files({path: '/Users', pattern: '**/deerflow/**'})
   旧实现是 `glob.glob(recursive=True)`，**同步阻塞**在 async 函数里 →
   单核 100% 跑 6 分钟，日志零刷新，另外两个子代理一起冻住；
   配的 `TOOL_TIMEOUTS["search_files"]=10` 完全无效（`asyncio.wait_for`
   只能取消"会让出控制权"的任务）。

## 修法

| # | 改动 | 位置 |
|---|---|---|
| ① | 内置有同义工具时，MCP 重复实现不进工具表（`read_text_file`/`read_multiple_files`） | `tool_registry.MCP_SHADOWED_BY_BUILTIN` + `get_tools_for_task` |
| ② | 与工具名无关的通用护栏：同参数 + 同结果连续 2 次 → 第 3 次直接挡回 | `tool_executor._identical_key/_record_identical` |
| ③ | 有界遍历（命中/扫描/墙钟三重上限）+ 宽路径拒绝 + 丢线程执行 | `tool_registry._glob_bounded/_broad_search_refusal` |

护栏只治"原地打转"，不限制正常使用：搜项目目录照旧秒回，搜家目录直接被挡。
"""
import asyncio
import glob as _glob
import json
import os
from types import SimpleNamespace

import pytest

import core.multi_agent_v2.tools.tool_registry as tr
from core.multi_agent_v2.agents.tool_executor import execute_tool_calls_parallel
from core.multi_agent_v2.tools.tool_registry import (
    MCP_SHADOWED_BY_BUILTIN,
    SERVER_BUILTIN,
    ToolDefinition,
    ToolRegistry,
    _broad_search_refusal,
    _glob_bounded,
)


# ═══════════════════════════════════════════════════════════════════
# ① MCP 影子工具抑制
# ═══════════════════════════════════════════════════════════════════

def _mk_registry(tools):
    reg = ToolRegistry()
    reg._initialized = True
    reg._mcp_registry = {}
    reg._tools = {t.name: t for t in tools}
    return reg


def _td(name, server):
    return ToolDefinition(name=name, description=f"{name} desc", parameters={}, server=server)


class TestMcpShadowSuppression:
    @pytest.mark.asyncio
    async def test_shadow_dropped_when_builtin_exists(self):
        reg = _mk_registry([
            _td("read_file", SERVER_BUILTIN),
            _td("read_text_file", "filesystem"),
            _td("read_multiple_files", "filesystem"),
            _td("list_directory", "filesystem"),
            _td("directory_tree", "filesystem"),      # 无内置同义 → 必须保留
            _td("list_allowed_directories", "filesystem"),
        ])
        names = {t.name for t in await reg.get_tools_for_task("x", max_tools=20)}
        assert "read_file" in names
        assert "read_text_file" not in names, "MCP 影子工具必须被抑制"
        assert "read_multiple_files" not in names
        assert "list_directory" not in names, "内置 read_file 传目录即列目录 → MCP 版必须让位"
        assert "directory_tree" in names, "补充能力不能被误杀"
        # 2026-10-22 迁移 (原断言: 保留): list_allowed_directories 只描述该 MCP
        # 自己的沙盒根, 模型看到 "/tmp" 会断言"整个会话没权限"而放弃任务 (mini5 实测),
        # 现无条件丢弃 —— 详见 MCP_DROP_ALWAYS。
        assert "list_allowed_directories" not in names

    @pytest.mark.asyncio
    async def test_mcp_kept_when_no_builtin(self):
        """纯 MCP 部署 (没有内置 read_file) 时不能把唯一的读工具删掉。"""
        reg = _mk_registry([
            _td("read_text_file", "filesystem"),
            _td("write_file", "filesystem"),
        ])
        names = {t.name for t in await reg.get_tools_for_task("x", max_tools=20)}
        assert "read_text_file" in names

    @pytest.mark.asyncio
    async def test_shadow_applies_even_with_allowed_whitelist(self):
        """allowed 白名单对 MCP 是无条件放行的 —— 影子抑制必须排在它前面。"""
        reg = _mk_registry([
            _td("read_file", SERVER_BUILTIN),
            _td("read_text_file", "filesystem"),
        ])
        names = {t.name for t in await reg.get_tools_for_task(
            "x", max_tools=20, allowed=["read_file"])}
        assert "read_text_file" not in names

    def test_shadow_map_targets_are_real_builtin_capabilities(self):
        assert MCP_SHADOWED_BY_BUILTIN["read_text_file"] == "read_file"


# ═══════════════════════════════════════════════════════════════════
# ② 通用重复调用拦截
# ═══════════════════════════════════════════════════════════════════

def _tc(name, args):
    return {"id": "c1", "type": "function",
            "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}}


def _ctx():
    return SimpleNamespace(consecutive_failures={}, last_error="")


class TestIdenticalCallGuard:
    @pytest.mark.asyncio
    async def test_third_identical_call_blocked(self):
        """同参数 + 同结果: 第 1、2 次照跑, 第 3 次挡回。"""
        calls = []

        async def fake_exec(tc, ctx=None):
            calls.append(tc)
            return {"success": True, "result": "目录内容: a.py b.py"}

        ctx = _ctx()
        tc = _tc("list_directory", {"path": "/x/deerflow"})
        r1 = await execute_tool_calls_parallel([tc], ctx=ctx, execute_fn=fake_exec, max_concurrent=1)
        r2 = await execute_tool_calls_parallel([tc], ctx=ctx, execute_fn=fake_exec, max_concurrent=1)
        r3 = await execute_tool_calls_parallel([tc], ctx=ctx, execute_fn=fake_exec, max_concurrent=1)

        assert len(calls) == 2, "第 3 次不应真正执行"
        assert r1[0]["success"] and r2[0]["success"]
        assert r3[0]["success"] is False
        assert r3[0].get("_identical_blocked") is True
        assert "结果**完全相同**" in r3[0]["result"]["error"]

    @pytest.mark.asyncio
    async def test_changed_result_resets_counter(self):
        """结果变了 (例如写完文件再读) 就不算重复 — 不能误杀合法复读。"""
        n = {"i": 0}

        async def fake_exec(tc, ctx=None):
            n["i"] += 1
            return {"success": True, "result": f"第 {n['i']} 版内容"}

        ctx = _ctx()
        tc = _tc("read_file", {"path": "/x/a.py"})
        for _ in range(4):
            res = await execute_tool_calls_parallel([tc], ctx=ctx,
                                                    execute_fn=fake_exec, max_concurrent=1)
            assert res[0]["success"] is True
        assert n["i"] == 4

    @pytest.mark.asyncio
    async def test_different_args_not_blocked(self):
        async def fake_exec(tc, ctx=None):
            return {"success": True, "result": "ok"}

        ctx = _ctx()
        for p in ("/a", "/b", "/c"):
            res = await execute_tool_calls_parallel([_tc("list_directory", {"path": p})],
                                                    ctx=ctx, execute_fn=fake_exec, max_concurrent=1)
            assert res[0]["success"] is True

    @pytest.mark.asyncio
    async def test_failed_repeats_not_blocked_here(self):
        """失败重复交给 fail_count/降级链路, 通用护栏只挡"成功的废话"。"""
        async def fake_exec(tc, ctx=None):
            return {"success": False, "result": {"error": "same failure"}}

        ctx = _ctx()
        for _ in range(3):
            res = await execute_tool_calls_parallel([_tc("fetch_url", {"url": "http://x"})],
                                                    ctx=ctx, execute_fn=fake_exec, max_concurrent=1)
            assert res[0]["success"] is False
            assert res[0].get("_identical_blocked") is not True

    @pytest.mark.asyncio
    async def test_polling_tools_exempt(self):
        async def fake_exec(tc, ctx=None):
            return {"success": True, "result": "no update"}

        ctx = _ctx()
        for _ in range(4):
            res = await execute_tool_calls_parallel([_tc("wait_agent", {"session_id": "s1"})],
                                                    ctx=ctx, execute_fn=fake_exec, max_concurrent=1)
            assert res[0]["success"] is True


# ═══════════════════════════════════════════════════════════════════
# ③ 搜索护栏
# ═══════════════════════════════════════════════════════════════════

class TestBroadPathRefusal:
    def test_home_and_roots_rejected(self, monkeypatch):
        monkeypatch.delenv("XIAOLEI_ALLOW_BROAD_SEARCH", raising=False)
        for p in ("/", "/Users", os.path.expanduser("~")):
            assert _broad_search_refusal(p), f"{p} 应该被拒绝"

    def test_project_path_allowed(self, tmp_path):
        assert _broad_search_refusal(str(tmp_path)) == ""

    def test_escape_hatch(self, monkeypatch, tmp_path):
        monkeypatch.setenv("XIAOLEI_ALLOW_BROAD_SEARCH", "1")
        assert _broad_search_refusal("/Users") == ""

    @pytest.mark.asyncio
    async def test_handler_rejects_broad_path(self):
        res = await tr._handle_glob_search({"path": "/Users", "pattern": "**/x.py"})
        assert res["ok"] is False and "范围太宽" in res["error"]

    @pytest.mark.asyncio
    async def test_exact_incident_call_is_refused(self):
        """现场那条原始调用: search_files({path:'/Users', pattern:'**/deerflow/**'})

        旧实现下它会单核 100% 跑 6 分钟; 现在必须**立刻**返回拒绝说明。
        """
        import time
        t0 = time.monotonic()
        res = await tr._handle_search_files({"path": "/Users", "pattern": "**/deerflow/**"})
        elapsed = time.monotonic() - t0
        assert res["ok"] is False
        assert "范围太宽" in res["error"]
        assert elapsed < 1.0, f"拒绝必须是瞬时, 实际 {elapsed:.2f}s"

    @pytest.mark.asyncio
    async def test_grep_handler_rejects_broad_path(self):
        res = await tr._handle_grep_search({"path": "/Users", "pattern": "x"})
        assert res["ok"] is False and "范围太宽" in res["error"]


class TestBoundedGlob:
    def _tree(self, root):
        (root / "core").mkdir()
        (root / "core" / "a.py").write_text("x")
        (root / "core" / "b.md").write_text("x")
        (root / "core" / "sub").mkdir()
        (root / "core" / "sub" / "c.py").write_text("x")
        (root / "tests").mkdir()
        (root / "tests" / "test_a.py").write_text("x")
        (root / ".venv").mkdir()
        (root / ".venv" / "junk.py").write_text("x")
        (root / ".hidden").mkdir()
        (root / ".hidden" / "h.py").write_text("x")
        return root

    def test_matches_stdlib_glob_semantics(self, tmp_path):
        root = self._tree(tmp_path)
        for pat in ("core/*.py", "**/*.py", "core/**/*.py", "**/test_a.py"):
            ref = set(_glob.glob(os.path.join(str(root), pat), recursive=True))
            mine, _, truncated = _glob_bounded(str(root), pat, limit=1000)
            assert truncated is False
            assert set(mine) == ref, f"{pat} 语义不一致"

    def test_skips_dependency_dirs(self, tmp_path):
        root = self._tree(tmp_path)
        mine, _, _ = _glob_bounded(str(root), "**/*.py", limit=1000)
        assert not any(".venv" in m for m in mine), "依赖目录必须跳过 (否则预算被烧光)"
        assert not any("/.hidden/" in m for m in mine), "隐藏目录语义要与 glob 一致"

    def test_scan_budget_truncates(self, tmp_path, monkeypatch):
        root = self._tree(tmp_path)
        monkeypatch.setattr(tr, "_SEARCH_MAX_SCANNED", 3)
        _, scanned, truncated = _glob_bounded(str(root), "**/*.py", limit=1000)
        assert truncated is True
        assert scanned <= 3, f"扫描上限失效: {scanned}"

    def test_hit_budget_truncates(self, tmp_path):
        root = self._tree(tmp_path)
        mine, _, truncated = _glob_bounded(str(root), "**/*.py", limit=2)
        assert truncated is True
        assert len(mine) <= 2

    def test_missing_root_is_safe(self):
        mine, scanned, truncated = _glob_bounded("/definitely/not/here", "**/*.py")
        assert mine == [] and scanned == 0 and truncated is False

    @pytest.mark.asyncio
    async def test_search_does_not_block_event_loop(self, tmp_path, monkeypatch):
        """旧实现同步阻塞 → 事件循环停摆。现在必须丢线程, 期间其它任务照常跑。"""
        root = self._tree(tmp_path)
        ticks = {"n": 0}

        def slow_glob(*a, **kw):
            import time
            time.sleep(0.3)
            return ([], 0, False)

        monkeypatch.setattr(tr, "_glob_bounded", slow_glob)

        async def ticker():
            for _ in range(30):
                ticks["n"] += 1
                await asyncio.sleep(0.01)

        _task = asyncio.create_task(ticker())
        await tr._handle_glob_search({"path": str(root), "pattern": "**/*.py"})
        await _task
        assert ticks["n"] >= 20, f"搜索期间事件循环被阻塞 (只跑了 {ticks['n']} 次心跳)"
