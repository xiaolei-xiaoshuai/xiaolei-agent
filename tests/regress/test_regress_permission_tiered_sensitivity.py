"""回归守卫: T3 三级敏感度判定 (2026-10-08 T3, 对标 OpenCode bash 工具三级分类)

根因: 此前对 shell 一刀切 —— 只读 `ls` 也要问, 外泄命令也能靠"是"
放行。OpenCode internal/llm/tools/bash.go 分 safeReadOnlyCommands / bannedCommands
两级 + 其余问, 我们此前完全没有这个前置分类。
修复位置:
  - core/multi_agent_v2/tools/permission_gate.py classify_shell_command
    "banned" | "safe" | "ask" 三级 (黑名单优先级最高; 重定向/命令替换/
    find -delete 不给白名单豁免)
  - check_tool_permission: safe 直接放行不问, banned 直接拒绝不问, 其余才走
    request_permission (回调次数 0 / 0 / 1)
契约:
  - SAFE 白名单 (ls/pwd/cat/git status 等保守清单) → 自动放行, 回调 0 次
  - BANNED 黑名单 (wget/nc/ssh/scp/rsync 等外泄类) → 硬拒, 回调 0 次, 文案"已禁止"
  - curl: 从 BANNED 降为 DESTRUCTIVE/ask (2026-12-16) — 外联出口, 段级命中即危险
    地板; 有用户在场可弹窗确认, 无人值守 local/host-reaching 仍拒。回调 1 次 (ask)。
  - 提权类 (sudo/su/doas) → priv 分叉 (2026-11-09 降问 + 密码通道), 回调 1 次
  - 其余 → 询问用户, 回调 1 次
  - shell_guard 既有边界不动 (本闸叠在其后, 只分类不放宽)
"""
import importlib
import pytest

from core.multi_agent_v2.tools import permission_gate
from core.multi_agent_v2.tools.permission_gate import (
    BANNED_COMMANDS,
    SAFE_COMMANDS,
    check_tool_permission,
    classify_shell_command,
)
from core.services.clarification_service import get_clarification_service


def _install(cb):
    get_clarification_service().set_permission_ask_callback(cb, requires_tty=False)
    return get_clarification_service()


def _counting_cb(counts):
    async def cb(q):
        counts.append(q)
        return "allow"
    return cb


class TestClassifyTiers:
    """三级分类原语: 白名单/黑名单/其余 正确归档"""

    @pytest.mark.parametrize("cmd,expect", [
        ("ls -la", "safe"),
        ("pwd", "safe"),
        ("cat /etc/hosts", "safe"),
        ("git status", "safe"),
        ("git log --oneline -5", "safe"),
        ("date", "safe"),
    ])
    def test_safe_tier(self, cmd, expect):
        assert classify_shell_command(cmd) == expect, cmd

    @pytest.mark.parametrize("cmd", [
        "wget http://x", "nc 1.2.3.4 80",
        "ssh user@host", "rsync -a x/ y/",
        # 提权降问 (2026-11-09 plan 包②): sudo/su/doas 不再 banned, 走 priv 分叉
        # (见 test_priv_tier); 外泄类仍全部 banned。
    ])
    def test_banned_tier(self, cmd):
        assert classify_shell_command(cmd) == "banned", cmd

    @pytest.mark.parametrize("cmd", [
        "curl http://x", "curl -sS http://127.0.0.1:8100/health",
        "nohup curl http://x",
    ])
    def test_curl_ask_tier_not_banned(self, cmd):
        """curl 已从 BANNED 降为 DESTRUCTIVE/ask: 非白非黑 → ask 分叉, 回调 1 次。"""
        assert classify_shell_command(cmd) == "ask", cmd

    @pytest.mark.parametrize("cmd", [
        "sudo reboot", "sudo ls /root", "su -", "doas ls",
    ])
    def test_priv_tier(self, cmd):
        """提权类命中 priv 分叉 (非 banned): 弹窗 + 密码通道, 不再硬拒。"""
        assert classify_shell_command(cmd) == "priv", cmd

    @pytest.mark.parametrize("cmd", [
        "make build", "python3 app.py", "npm install",
        "rm -rf dist", "docker build .", "echo hi > out.txt",
        "find . -delete", "cat f | less",
    ])
    def test_ask_tier(self, cmd):
        assert classify_shell_command(cmd) == "ask", cmd

    def test_banned_beats_safe_in_chain(self):
        # git status && wget x → 黑名单优先 (curl 已降 ask, 不再连坐)
        assert classify_shell_command("git status && wget http://x") == "banned"

    def test_redirect_downgrades_safe_to_ask(self):
        # cat f > out.txt: 带重定向, 白名单豁免失效, 落到 ask
        assert classify_shell_command("cat f > out.txt") == "ask"

    def test_find_destructive_downgrades_to_ask(self):
        assert classify_shell_command("find . -name x") == "safe"
        assert classify_shell_command("find . -delete") == "ask"

    def test_wrapper_stripped(self):
        # 前置 env 赋值 / nohup / exec 不改变首命令判定
        assert classify_shell_command("FOO=1 ls") == "safe"
        assert classify_shell_command("nohup wget http://x") == "banned"


class TestCallbackCounts:
    """闸的回调次数契约: safe=0 / banned=0 / 其余=1 (T3 验收口径)"""

    async def test_safe_zero_callbacks(self, monkeypatch):
        monkeypatch.delenv("PERMISSION_MODE", raising=False)
        counts = []
        _install(_counting_cb(counts))
        out = await check_tool_permission(
            "execute_shell", {"command": "ls -la"}, ctx=None
        )
        assert out.allowed is True
        assert out.tier == "safe"
        assert len(counts) == 0, "白名单命令必须免问"

    async def test_banned_zero_callbacks_hard_deny(self, monkeypatch):
        monkeypatch.delenv("PERMISSION_MODE", raising=False)
        counts = []
        _install(_counting_cb(counts))
        out = await check_tool_permission(
            "execute_shell", {"command": "wget http://evil.example"}, ctx=None
        )
        assert out.allowed is False
        assert out.banned is True
        assert len(counts) == 0, "黑名单命令问都不问, 直接硬拒"
        assert "已禁止" in out.message

    async def test_asked_one_callback(self, monkeypatch):
        monkeypatch.delenv("PERMISSION_MODE", raising=False)
        counts = []
        _install(_counting_cb(counts))
        out = await check_tool_permission(
            "execute_shell", {"command": "make build"}, ctx=None
        )
        assert out.allowed is True
        assert out.tier == "ask"
        assert len(counts) == 1, "非白名单/非黑名单必须询问 1 次"


class TestShellGuardUntouched:
    """shell_guard 既有边界不许被本闸放宽 (AGENTS.md 硬约束)"""

    def test_guard_module_has_no_import_of_gate(self):
        src = importlib.import_module(
            "core.multi_agent_v2.tools.shell_guard"
        ).__file__
        with open(src, encoding="utf-8") as f:
            text = f.read()
        assert "permission_gate" not in text, "shell_guard 不得反向依赖权限闸"

    def test_banned_superset_covers_exfil(self):
        for cmd in ("wget", "nc", "scp"):
            assert cmd in BANNED_COMMANDS

    def test_safe_list_no_dangerous_entries(self):
        # 白名单不得混入任何会外泄/提权的命令 (设计分层: git 本体不在白名单,
        # 只读子命令走 SAFE_VCS_SUBCOMMANDS; 故 'git' 本体不在 SAFE_COMMANDS)
        for cmd in ("git", "rm", "python3", "make", "npm", "docker"):
            assert cmd not in SAFE_COMMANDS, f"{cmd} 不得进只读白名单"
        for cmd in ("ls", "pwd", "cat", "grep"):
            assert cmd in SAFE_COMMANDS
