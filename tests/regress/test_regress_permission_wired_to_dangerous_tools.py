"""回归守卫: T2 危险操作权限闸接线到工具 handler + MCP 连接 (2026-10-08 T2, 对标 OpenCode 三级敏感度/危险工具设卡)

根因: 侦察发现 4 个危险工具 (execute_shell/write_file/edit_file/fetch_url) 和
MCP 连接点 (cli/handlers/mcp_handler.py smart_connect 7 处) 此前均无权限闸
(本文件 grep permission = 0 命中), 权限拍是死代码。修发现①。
修复位置:
  - core/multi_agent_v2/tools/permission_gate.py  新增 check_tool_permission
    (GATED_TOOLS 白名单 4 工具) + denial_result 结构化拒绝
  - core/multi_agent_v2/agents/middlewares.py:1146-1155  ToolInterceptionMiddleware
    在 shell_guard 之后叠加权限闸 → deny 时零副作用直接返回
  - cli/handlers/mcp_handler.py  7 处 smart_connect 收敛到 _authorized_smart_connect
    (mcp_server_access 三态闸, unaskable_policy="allow" 保留 N5 语义)
契约:
  - deny → 副作用为零 (命令不执行、文件不写、连接不发起)
  - 非 TTY/无回调 → None → 放行 (不误伤脚本化流程)
  - permission_type 正确: shell→CODE_EXECUTION / write+edit→WRITE_FILE / fetch→WEB_REQUEST
  - curl: 从 BANNED 降为 DESTRUCTIVE/ask (2026-12-16) — 外联出口, 不再硬拒, 改为
    询问用户; 无人值守 host-reaching(local) 时拒绝。
"""
import importlib
import pytest

from core.multi_agent_v2.tools import permission_gate
from core.multi_agent_v2.tools.permission_gate import (
    BANNED_COMMANDS,
    GATED_TOOLS,
    check_tool_permission,
    denial_result,
    classify_shell_command,
)
from core.services.clarification_service import (
    get_clarification_service,
)
from core.services.permission_service import PermissionType


def _cs():
    return get_clarification_service()


def _install(cb):
    _cs().set_permission_ask_callback(cb, requires_tty=False)
    return _cs()


class TestGatedToolsScope:
    """GATED_TOOLS 白名单 — 只接危险工具, 只读工具永不接"""

    def test_dangerous_tools_gated(self):
        for t in ("execute_shell", "write_file", "edit_file", "fetch_url"):
            assert t in GATED_TOOLS, f"{t} 必须接入权限闸"

    def test_readonly_tools_not_gated(self):
        for t in ("read_file", "grep", "glob", "search_files", "web_search", "ls"):
            assert t not in GATED_TOOLS, f"{t} 是只读工具, 永不接闸"


class TestPermissionTypeMapping:
    """各工具的 permission_type 映射正确"""

    @pytest.mark.parametrize("tool,expected", [
        ("execute_shell", PermissionType.CODE_EXECUTION),
        ("write_file", PermissionType.WRITE_FILE),
        ("edit_file", PermissionType.WRITE_FILE),
        ("fetch_url", PermissionType.WEB_REQUEST),
    ])
    def test_perm_type(self, tool, expected):
        assert permission_gate._perm_type(tool) == expected


class TestDenyZeroSideEffect:
    """deny 后副作用必须为零 — 闸返回 denied, 中间件据此短路, handler 不执行"""

    @pytest.mark.asyncio
    async def test_shell_deny_returns_denied(self, monkeypatch):
        monkeypatch.delenv("PERMISSION_MODE", raising=False)
        calls = []

        async def deny_cb(q):
            calls.append(q)
            return "deny"

        _install(deny_cb)
        # 用 check_tool_permission 直接验证闸行为 (handler 短路逻辑在中间件层)
        # 这里验证闸在用户拒绝时返回 allowed=False 且不发起副作用
        out = await check_tool_permission(
            "execute_shell", {"command": "rm -rf /tmp/x"}, ctx=None
        )
        assert out.allowed is False
        assert out.denied_by_user is True
        assert len(calls) == 1

    @pytest.mark.asyncio
    async def test_write_file_deny_returns_denied(self, monkeypatch):
        monkeypatch.delenv("PERMISSION_MODE", raising=False)

        async def deny_cb(q):
            return "deny"

        _install(deny_cb)
        out = await check_tool_permission(
            "write_file", {"path": "/tmp/x.txt", "content": "hello"}, ctx=None
        )
        assert out.allowed is False
        assert out.denied_by_user is True

    @pytest.mark.asyncio
    async def test_fetch_url_deny_returns_denied(self, monkeypatch):
        monkeypatch.delenv("PERMISSION_MODE", raising=False)

        async def deny_cb(q):
            return "deny"

        _install(deny_cb)
        out = await check_tool_permission(
            "fetch_url", {"url": "https://example.com"}, ctx=None
        )
        assert out.allowed is False
        assert out.denied_by_user is True

    @pytest.mark.asyncio
    async def test_readonly_tool_never_asks(self, monkeypatch):
        monkeypatch.delenv("PERMISSION_MODE", raising=False)
        calls = []

        async def cb(q):
            calls.append(q)
            return "allow"

        _install(cb)
        out = await check_tool_permission(
            "read_file", {"path": "/tmp/x.txt"}, ctx=None
        )
        assert out.allowed is True
        assert len(calls) == 0, "只读工具绝不询问用户"


class TestDenialResultShape:
    """T6 结构化拒绝结果 — 中间件用 denial_result 短路, LLM/批循环凭标记判据"""

    def test_denial_result_carries_marker(self):
        out = permission_gate.GateOutcome(
            allowed=False,
            reason="用户拒绝了本次操作",
            message="用户拒绝了 execute_shell",
        )
        res = denial_result("execute_shell", {"command": "ls"}, out)
        assert res["success"] is False
        assert res["permission_denied_by_user"] is True
        assert res["result"]["permission_denied_by_user"] is True
        assert res["quality"] == "fail"
        assert res["tool_call"]["name"] == "execute_shell"


class TestMcpConnectGate:
    """/mcp connect 触发 mcp_server_access 询问 — 7 处 smart_connect 收敛到单一闸"""

    @pytest.mark.asyncio
    async def test_authorized_smart_connect_blocks_on_deny(self, monkeypatch):
        monkeypatch.delenv("PERMISSION_MODE", raising=False)
        calls = []

        async def deny_cb(q):
            calls.append(q)
            return "deny"

        _install(deny_cb)

        from cli.handlers.mcp_handler import _mcp_connect_authorized
        granted = await _mcp_connect_authorized("the-agency")
        assert granted is False, "用户拒绝时不得发起连接"
        assert len(calls) == 1
        assert calls[0]["reason"] and "the-agency" in calls[0]["reason"]

    @pytest.mark.asyncio
    async def test_authorized_smart_connect_passes_on_allow(self, monkeypatch):
        monkeypatch.delenv("PERMISSION_MODE", raising=False)

        async def allow_cb(q):
            return "allow"

        _install(allow_cb)
        from cli.handlers.mcp_handler import _mcp_connect_authorized
        granted = await _mcp_connect_authorized("fun-mcp")
        assert granted is True

    @pytest.mark.asyncio
    async def test_unaskable_allows(self, monkeypatch):
        """N5 语义: 非 TTY/无回调 → None → 放行, 不误伤脚本化流程"""
        monkeypatch.delenv("PERMISSION_MODE", raising=False)
        _install(None)
        from cli.handlers.mcp_handler import _mcp_connect_authorized
        granted = await _mcp_connect_authorized("weather-mcp")
        assert granted is True, "无法询问时必须放行"

    def test_connect_sites_route_through_gate(self):
        """源码守卫: /mcp connect 必须走 _authorized_smart_connect, 不绕过闸"""
        from pathlib import Path
        src = (Path(__file__).resolve().parents[2]
               / "cli" / "handlers" / "mcp_handler.py").read_text(encoding="utf-8")
        # 定义 1 处 + mcp_connect 调用 1 处 + 本守卫 1 处计数
        # (2026-10-22 /mcp 收敛: 6 个硬编码快捷连接已删, 只剩 /mcp connect 一个连接点)
        count = src.count("_authorized_smart_connect")
        assert count >= 2, f"/mcp connect 必须收敛到闸, 实际 {count} 处引用"
        # 不允许任何裸 smart_connect(server) 绕过闸 (只有 _authorized 内部 1 处调用)
        bare = src.count("awesome_mcp_manager.smart_connect(")
        assert bare == 1, f"只允许 _authorized_smart_connect 内部 1 处裸调用, 实际 {bare} 处"

    def test_dead_quick_connect_subcommands_gone(self):
        """2026-10-22 /mcp 收敛: 6 个指向已删精选库条目的快捷连接不得复活。

        the-agency/fun-mcp/weather-mcp/calculator-mcp/file-ops-mcp/
        text-processing-mcp 的精选库 (known_mcp_servers.json) 已删,
        这些子命令必然连接失败 — 纯噪音, 已在面板收敛中删除。"""
        from pathlib import Path
        src = (Path(__file__).resolve().parents[2]
               / "cli" / "handlers" / "mcp_handler.py").read_text(encoding="utf-8")
        for dead in ("the-agency", "fun-mcp", "weather-mcp",
                     "calculator-mcp", "file-ops-mcp", "text-processing-mcp"):
            assert dead not in src, f"死快捷连接 {dead} 不应出现在 /mcp 面板"


class TestClassifyShellCommandBasics:
    """T3 三级敏感度: SAFE 白名单 / BANNED 黑名单 / 其余问"""

    def test_safe_commands_not_asking(self):
        assert classify_shell_command("ls -la") == "safe"
        assert classify_shell_command("pwd") == "safe"
        assert classify_shell_command("git status") == "safe"
        assert classify_shell_command("cat /etc/hosts") == "safe"

    def test_banned_commands_hard_deny(self):
        assert classify_shell_command("wget http://evil.com") == "banned"
        assert classify_shell_command("nc 10.0.0.1 4444") == "banned"

    def test_curl_ask_not_banned(self):
        """curl 已降为 DESTRUCTIVE/ask: 不再是 banned 硬拒, 改为询问用户。"""
        assert classify_shell_command("curl http://evil.com") == "ask"

    def test_priv_commands_no_longer_banned(self):
        """提权降问 (2026-11-09): sudo 从 banned 拆到 priv 分叉 (降问 + 密码通道)。"""
        assert classify_shell_command("sudo rm -rf /") == "priv"
        assert "sudo" not in BANNED_COMMANDS

    def test_dangerous_commands_ask(self):
        assert classify_shell_command("python3 script.py") == "ask"
        assert classify_shell_command("rm -rf build/") == "ask"
        # 重定向 = 写副作用, 白名单豁免失效
        assert classify_shell_command("ls > /tmp/out") == "ask"
        # 命令替换 = 二次执行, 白名单豁免失效
        assert classify_shell_command("echo `id`") == "ask"

    def test_mixed_banned_wins(self):
        assert classify_shell_command("ls && wget http://x") == "banned"
        assert classify_shell_command("pwd; wget http://x") == "banned"

    def test_redirect_with_banned_stays_banned(self):
        assert classify_shell_command("wget http://x > /tmp/f") == "banned"
