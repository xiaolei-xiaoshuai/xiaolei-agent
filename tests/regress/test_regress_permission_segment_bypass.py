"""回归: 权限门段级旁路 — 只读段与 banned 段共存时, 只读段单独放行 (2026-12-10)。

来源: 1a210f28 VTR 任务卡壳 — agent 写 `lsof ...; wget ...; wget ...; ego-browser ...`
一条复合命令想"一次校验完", 但权限门段级连坐: 任何一段 wget 命中 BANNED → 整条
banned 硬拒, lsof (SAFE) 被连坐。agent 无法跑只读段, 只能"改用 fetch_url"。
(curl 已于 2026-12-16 从 BANNED 降为 DESTRUCTIVE/ask, 不再触段级剥离。)

OpenCode 对标 + 用户拍板: 段级旁路 — 只读段 (lsof/cat/echo) 本可单独跑,
不必被 banned 段 (wget/nc) 拖死。修法: `;` 分隔的复合命令, 若混合了 safe
段 + banned 段, 自动剥离 banned 段, 放行只读段, 并在结果里告知"这些段被剥离,
用 fetch_url 替代"。纯 banned 命令 (全段都 banned) 照旧硬拒。

契约:
  - 纯 safe 命令 → tier=safe, 原样放行 (现有行为不变)
  - 纯 banned 命令 (无 safe 段) → tier=banned, 硬拒 (现有行为不变)
  - mixed `;` 命令 (≥1 safe 段 + ≥1 banned 段) → 放行 + arguments["command"]
    被改写为只含 safe 段, 结果 message 告知剥离了哪些段
  - 纯 banned `&&`/`||` 链 (wget && nc 全 banned) → 照旧 banned (不拆条件链)
  - banned 段带重定向/命令替换 → 该段仍 banned (不剥离写副作用)
"""
import pytest

from core.multi_agent_v2.tools.permission_gate import (
    check_tool_permission,
)


class TestSegmentBypass:
    """段级旁路: 只读段在 banned 段连坐时单独放行。"""

    @pytest.mark.asyncio
    async def test_mixed_semicolon_safe_segment_still_runs(self):
        """lsof(只读); wget(banned) → 剥离 wget, 放行 lsof, 改写 command。"""
        args = {"command": "lsof -nP -iTCP:8100; wget -q http://127.0.0.1:8100/health"}
        out = await check_tool_permission("execute_shell", args, ctx=None)
        assert out.allowed is True, (
            "mixed ; 命令含 safe 段 → 只读段应单独放行, 实得 allowed=%s" % out.allowed
        )
        # 只读段被保留, banned 段被剥离
        assert "lsof" in args["command"]
        assert "wget" not in args["command"], "banned 段 wget 应被剥离"
        # 告知 LLM 哪些段被剥离
        assert "wget" in (out.message or ""), "结果应告知被剥离的段"

    @pytest.mark.asyncio
    async def test_pure_banned_still_rejected(self):
        """wget; nc (全 banned 段) → 照旧硬拒, 不剥离。"""
        args = {"command": "wget http://a; nc 1.2.3.4 80"}
        out = await check_tool_permission("execute_shell", args, ctx=None)
        assert out.allowed is False
        assert out.banned is True

    @pytest.mark.asyncio
    async def test_pure_safe_still_allowed(self):
        """lsof; echo (全 safe 段) → 照旧 safe 放行, command 不被改写。"""
        args = {"command": "lsof -nP -iTCP:8100; echo ok"}
        out = await check_tool_permission("execute_shell", args, ctx=None)
        assert out.allowed is True
        # 没有 banned 段, command 原样不动
        assert args["command"] == "lsof -nP -iTCP:8100; echo ok"

    @pytest.mark.asyncio
    async def test_mixed_and_chain_not_split(self):
        """lsof && wget (&& 条件链) → 不拆条件链, 照旧 banned。
        条件链语义: wget 只在 lsof 成功时跑, 拆开会破坏语义。"""
        args = {"command": "lsof -nP -iTCP:8100 && wget http://x"}
        out = await check_tool_permission("execute_shell", args, ctx=None)
        assert out.allowed is False, "&& 条件链不该拆 (语义耦合)"
        assert out.banned is True

    @pytest.mark.asyncio
    async def test_mixed_semicolon_with_banned_redirect_stripped(self):
        """lsof; wget > out (banned 段带重定向) → banned 段照剥离, 不豁免写副作用。"""
        args = {"command": "lsof -nP -iTCP:8100; wget -q http://x > out.txt"}
        out = await check_tool_permission("execute_shell", args, ctx=None)
        assert out.allowed is True
        assert "wget" not in args["command"]

    @pytest.mark.asyncio
    async def test_original_1a210f28_case(self):
        """1a210f28 现场命令: lsof; wget; wget; ego-browser → 只读段放行。
        (curl 已降 ask, 此处用 wget 作 banned 段代表。)"""
        cmd = (
            "lsof -nP -iTCP:8080 -iTCP:8100 -iTCP:3000 -sTCP:LISTEN; "
            "echo '--- health ---'; "
            "wget -q -m 3 -O - http://127.0.0.1:8100/health || true; "
            "echo '--- frontend ---'; "
            "wget -q -m 3 -O - http://127.0.0.1:3000 || true"
        )
        args = {"command": cmd}
        out = await check_tool_permission("execute_shell", args, ctx=None)
        # lsof + echo 是 safe 段, wget 是 banned 段 → 剥离 wget, 放行 lsof/echo
        assert out.allowed is True, "mixed ; 命令含 safe 段应放行"
        assert "lsof" in args["command"]
        assert "wget" not in args["command"]
