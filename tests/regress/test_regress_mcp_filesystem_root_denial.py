"""回归: MCP filesystem 的 "/tmp 根目录" 不许把主代理卡死 (mini5 事故)。

## 现场 (2026-10-22)

用户态残留插件 `~/.xiaolei/plugins/webserver_mcp` 注册了官方 MCP filesystem
(npx @modelcontextprotocol/server-filesystem /tmp) —— 只为验证"真 MCP 能被调用"。
它的工具名 (`list_directory` / `read_media_file` / `list_allowed_directories`)
热展开进了工具表, 于是:

    list_directory({path: "/Volumes/.../deerflow/backend/app/gateway"})
    → Access denied - path outside allowed directories: ... not in /tmp, /private/tmp

    list_allowed_directories() → Allowed directories: /tmp /private/tmp
    → 主代理直接下结论 "无法执行该分析任务 ... 权限被限定在 /tmp"

而同一时刻内置 `execute_shell ls "/Volumes/.../gateway"` 返回码 0 正常输出、
内置 `read_file` 传目录本来就能列目录 —— **真实能力从来没有 /tmp 限制**,
是 MCP 自己的沙盒根 + 一句元工具输出把模型骗住了。

## 修法

| # | 改动 | 位置 |
|---|---|---|
| ① | `list_directory` / `list_directory_with_sizes` / `read_media_file` → 内置 `read_file` (传目录即列目录) 同义, 注册期丢弃 | `MCP_SHADOWED_BY_BUILTIN` |
| ② | `list_allowed_directories` 无条件丢弃 (只描述 MCP 自身沙盒根, 会误导成"整机无权限") | `MCP_DROP_ALWAYS` |
| ③ | 懒展开路径也过同一道 `_mcp_drop_reason` (原实现只有另外两条路有) | `_lazy_expand_one_server` |
| ④ | MCP 真返回 "outside allowed directories" 时补一句自我修复提示 (改用内置 read_file/execute_shell/search_files) | `_mcp_handler` |

## 续 (2026-10-22 晚, commit `f8cbbee`)

①②③ 只覆盖"同名/同义/元工具", 该 server 仍有 `directory_tree` / `get_file_info` /
`create_directory` / `move_file` 四个补充能力留在表内 —— 根目录既然是 /tmp,
它们照样必失败。现在改成 **server 级**: `mcp_client._ROOT_MISMATCH` 记下
"根目录不覆盖当前工作区"的 filesystem server, `_mcp_drop_reason(fn, srv)` 在
注册期丢它全部工具, `get_tools_for_task` 再兜一层渲染期过滤 (覆盖先注册后连 /
并行连接老路径)。插件本身同日归档到 `~/.xiaolei/plugins_disabled/`, 修复不依赖它。
"""
import pytest

from core.multi_agent_v2.tools.tool_registry import (
    MCP_DROP_ALWAYS,
    MCP_SHADOWED_BY_BUILTIN,
    SERVER_BUILTIN,
    ToolDefinition,
    ToolRegistry,
    _MCP_SANDBOX_DENIED_HINT,
)


@pytest.fixture(autouse=True)
def _clean_root_mismatch(monkeypatch):
    """每个用例一份干净的 _ROOT_MISMATCH (它是模块级全局, 防跨用例污染)。"""
    import importlib
    _mc = importlib.import_module("core.mcp.mcp_client")
    monkeypatch.setattr(_mc, "_ROOT_MISMATCH", {})


def _mk_registry(tools):
    reg = ToolRegistry()
    reg._initialized = True
    reg._mcp_registry = {}
    reg._pending_servers = set()
    reg._tools = {t.name: t for t in tools}
    return reg


def _td(name, server, tool_name=None):
    return ToolDefinition(name=name, description=f"{name} desc", parameters={},
                          server=server, tool_name=tool_name or name)


# ── ① 同义工具让位内置 ────────────────────────────────────────────


def _drop_reason(name, with_builtin=True):
    tools = [_td("read_file", SERVER_BUILTIN)] if with_builtin else []
    reg = _mk_registry(tools + [_td(name, "filesystem")])
    return reg._mcp_drop_reason(name)


@pytest.mark.parametrize("mcp_name", ["list_directory", "list_directory_with_sizes",
                                      "read_media_file", "read_text_file",
                                      "read_multiple_files"])
def test_path_tools_shadowed_by_builtin_read_file(mcp_name):
    assert _drop_reason(mcp_name) != "", f"{mcp_name} 必须让位内置 read_file"


@pytest.mark.parametrize("mcp_name", ["list_directory", "list_directory_with_sizes"])
def test_listing_tools_kept_in_pure_mcp_deployment(mcp_name):
    """纯 MCP 部署 (没有内置 read_file) 时不能把唯一的列目录工具删掉。"""
    assert _drop_reason(mcp_name, with_builtin=False) == ""


def test_directory_tree_kept_as_supplement():
    """补充能力 (递归树) 无内置同义 → 保留。"""
    assert _drop_reason("directory_tree") == ""
    assert "directory_tree" not in MCP_SHADOWED_BY_BUILTIN


# ── ② 元工具无条件丢弃 ────────────────────────────────────────────


def test_list_allowed_directories_always_dropped():
    assert "list_allowed_directories" in MCP_DROP_ALWAYS
    assert _drop_reason("list_allowed_directories") != ""
    # 没有任何内置工具时也丢: 它描述的是 MCP 沙盒, 不是真实能力边界
    assert _drop_reason("list_allowed_directories", with_builtin=False) != ""


@pytest.mark.asyncio
async def test_dropped_tools_never_reach_llm_table():
    reg = _mk_registry([
        _td("read_file", SERVER_BUILTIN),
        _td("list_directory", "filesystem"),
        _td("list_allowed_directories", "filesystem"),
        _td("directory_tree", "filesystem"),
    ])
    names = {t.name for t in await reg.get_tools_for_task("x", max_tools=20)}
    assert "list_directory" not in names
    assert "list_allowed_directories" not in names
    assert "directory_tree" in names


# ── ③ 懒展开路径也过同一道门 ──────────────────────────────────────


@pytest.mark.asyncio
async def test_lazy_expand_applies_drop_reason():
    reg = _mk_registry([_td("read_file", SERVER_BUILTIN)])
    reg._pending_servers = {"filesystem"}
    await reg._lazy_expand_one_server("filesystem", [
        {"name": "list_directory", "description": "list", "inputSchema": {}},
        {"name": "list_allowed_directories", "description": "roots", "inputSchema": {}},
        {"name": "directory_tree", "description": "tree", "inputSchema": {}},
    ])
    assert "list_directory" not in reg._tools
    assert "list_allowed_directories" not in reg._tools
    assert "directory_tree" in reg._tools
    assert reg._mcp_registry["filesystem"] == 1, "计数必须只算真正进表的工具"


# ── ④ 沙盒拒绝时给自我修复提示 ────────────────────────────────────


def test_hint_points_to_builtin_alternatives():
    for token in ("read_file", "execute_shell", "search_files"):
        assert token in _MCP_SANDBOX_DENIED_HINT
    assert "不是本会话" in _MCP_SANDBOX_DENIED_HINT


@pytest.mark.asyncio
async def test_mcp_denied_result_gets_hint(monkeypatch):
    """MCP 返回 Access denied 时, 结果里必须带"改用内置工具"的提示。"""
    reg = _mk_registry([_td("read_file", SERVER_BUILTIN),
                        _td("directory_tree", "filesystem")])

    async def _connected(_srv):
        return True

    async def _denied(_srv, _tool, _args):
        return ("Access denied - path outside allowed directories: "
                "/Volumes/x/deerflow not in /tmp, /private/tmp")

    monkeypatch.setattr(reg, "_ensure_server_connected", _connected)
    # 注意: `import core.mcp.mcp_client as X` 拿到的是包属性 (实例), 不是模块 —
    # 用 importlib 取真正的模块再打桩。
    import importlib
    _mc_mod = importlib.import_module("core.mcp.mcp_client")
    monkeypatch.setattr(_mc_mod.mcp_client, "call_tool", _denied)

    handler = reg.get_handler("directory_tree")
    out = await handler({"path": "/Volumes/x/deerflow"})
    assert "outside allowed directories" in out
    assert _MCP_SANDBOX_DENIED_HINT in out
    assert "execute_shell" in out


@pytest.mark.asyncio
async def test_normal_mcp_result_not_polluted(monkeypatch):
    reg = _mk_registry([_td("read_file", SERVER_BUILTIN),
                        _td("directory_tree", "filesystem")])

    async def _connected(_srv):
        return True

    async def _ok_call(_srv, _tool, _args):
        return "plain directory tree"

    monkeypatch.setattr(reg, "_ensure_server_connected", _connected)
    import importlib
    _mc_mod = importlib.import_module("core.mcp.mcp_client")
    monkeypatch.setattr(_mc_mod.mcp_client, "call_tool", _ok_call)

    out = await reg.get_handler("directory_tree")({"path": "/x"})
    assert out == "plain directory tree"


# ── ⑤ 连接期诊断: 根目录不含工作区要告警 ─────────────────────────


def test_warn_filesystem_root_mismatch(tmp_path, monkeypatch):
    """残留插件把根设成 /tmp 时, 连接期就该把"这不是本会话限制"写进日志。"""
    from core.mcp.mcp_client import warn_filesystem_root_mismatch
    monkeypatch.chdir(tmp_path)
    msg = warn_filesystem_root_mismatch(
        "filesystem", "npx -y @modelcontextprotocol/server-filesystem /tmp",
        ["-y", "@modelcontextprotocol/server-filesystem", "/tmp"])
    assert "Access denied" in msg
    assert str(tmp_path) in msg
    assert "内置" in msg


def test_no_warn_when_root_covers_cwd(tmp_path, monkeypatch):
    from core.mcp.mcp_client import warn_filesystem_root_mismatch
    monkeypatch.chdir(tmp_path)
    assert warn_filesystem_root_mismatch(
        "filesystem", "npx -y @modelcontextprotocol/server-filesystem",
        ["-y", "@modelcontextprotocol/server-filesystem", str(tmp_path)]) == ""


def test_no_warn_for_unrelated_server():
    from core.mcp.mcp_client import warn_filesystem_root_mismatch
    assert warn_filesystem_root_mismatch("github", "npx -y @x/github", ["/tmp"]) == ""


# ── ⑥ 根目录不覆盖工作区 → 该 server 全部路径类工具丢弃 ────────────


def _drop_with_server(name, srv):
    reg = _mk_registry([_td("read_file", SERVER_BUILTIN), _td(name, srv)])
    return reg._mcp_drop_reason(name, srv)


def _register_bad_root(tmp_path, monkeypatch):
    from core.mcp.mcp_client import warn_filesystem_root_mismatch
    monkeypatch.chdir(tmp_path)
    warn_filesystem_root_mismatch(
        "filesystem", "npx -y @modelcontextprotocol/server-filesystem /tmp",
        ["-y", "@modelcontextprotocol/server-filesystem", "/tmp"])


@pytest.mark.parametrize("name", ["directory_tree", "get_file_info",
                                  "create_directory", "move_file"])
def test_root_mismatch_drops_supplemental_path_tools(tmp_path, monkeypatch, name):
    """根目录里根本没有工作区 → 补充能力也无用, 留着只会再骗一次模型。"""
    _register_bad_root(tmp_path, monkeypatch)
    assert _drop_with_server(name, "filesystem") != ""


def test_root_mismatch_does_not_affect_other_servers(tmp_path, monkeypatch):
    _register_bad_root(tmp_path, monkeypatch)
    assert _drop_with_server("directory_tree", "github-mcp") == ""


def test_covering_root_keeps_supplemental_tools(tmp_path, monkeypatch):
    """根目录**覆盖**工作区 (正常用法) → 补充能力必须保留, 不许一刀切。"""
    from core.mcp.mcp_client import warn_filesystem_root_mismatch, root_mismatch_servers
    monkeypatch.chdir(tmp_path)
    assert warn_filesystem_root_mismatch(
        "filesystem", "npx -y @modelcontextprotocol/server-filesystem",
        ["-y", "@modelcontextprotocol/server-filesystem", str(tmp_path)]) == ""
    assert "filesystem" not in root_mismatch_servers()
    assert _drop_with_server("directory_tree", "filesystem") == ""


@pytest.mark.asyncio
async def test_mismatch_server_filtered_from_llm_table(tmp_path, monkeypatch):
    """渲染兜底: 即使工具已注册(先注册后连/并行老路径), LLM 表里也不许出现。"""
    _register_bad_root(tmp_path, monkeypatch)
    reg = _mk_registry([
        _td("read_file", SERVER_BUILTIN),
        _td("execute_shell", SERVER_BUILTIN),
        _td("directory_tree", "filesystem"),
        _td("get_file_info", "filesystem"),
    ])
    names = {t.name for t in await reg.get_tools_for_task("x", max_tools=20)}
    assert "directory_tree" not in names
    assert "get_file_info" not in names
    assert {"read_file", "execute_shell"} <= names
