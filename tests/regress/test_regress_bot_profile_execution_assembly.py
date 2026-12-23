"""回归守卫：bot 档案家（~/.xiaolei/bots/）+ 执行层装配（第 4 部分 P0, 2026-12-10）。

修的场景（用户拍板「这些部分直接同步那个项目」+「BOT 里要有 Memory.md 那种，
刚好匹配它的系统提示词」+「这个 bot 云连接的是哪部分云电脑，信息弄进去」）：
  xlb 网端 bot 档案此前只存壳侧 localStorage，8801 执行层完全不读 →
  设置 tab 三项「未设置（内置 · 只读）」。现档案家后化到 state_dir()/bots/
  （<id>.json 档案 + <id>.memory.md 长期记忆 + computer/cloudBackend/machine 云电脑面），
  session_adapter 两引擎分派点装配注入（用户消息级追加块，不碰系统提示 / base.txt 硬规则）。

纪律：全程 XIAOLEI_STATE_DIR 沙盒（conftest _hermetic_environment 自动指 tmp），
不写生产 ~/.xiaolei/；直接调 api.routes.bots 的 sync 端点函数 + 源码结构守卫。
"""
from __future__ import annotations

import os
import re

import pytest


@pytest.fixture()
def bots():
    from api.routes import bots as bots_mod
    # conftest 已把 XIAOLEI_STATE_DIR 指到 tmp; state_dir() 每次调用读 env → 天然 hermetic
    return bots_mod


def test_builtin_lazy_created_name_lock(bots):
    row = bots.ensure_builtin()
    assert row["id"] == "xlb"
    assert row["name"] == "小雷"
    assert row["builtin"] is True
    assert row["computer"] == "local"
    assert row["machine"]  # 主机名非空（本机执行环境标签）
    # 名字锁：patch 改名 409
    from fastapi import HTTPException
    with pytest.raises(HTTPException):
        bots.patch_bot("xlb", bots.BotPatchReq(name="别的名字"))
    # 内置不可归档
    with pytest.raises(HTTPException):
        bots.archive_bot("xlb")
    # list 含内置
    lst = bots.list_bots()
    assert any(b["id"] == "xlb" and b["builtin"] for b in lst["bots"])


def test_create_user_bot_defaults_and_memory(bots):
    row = bots.create_bot(bots.BotCreateReq(
        name="测试甲", soul="你叫甲", permission="full",
        memory="记住：用户偏好简洁",
    ))
    assert row["builtin"] is False
    assert row["computer"] == "local"          # 缺省 = 本机
    assert row["machine"]                      # 缺省带主机名
    assert row["memoryChars"] > 0
    got = bots.get_bot_memory(row["id"])
    assert "用户偏好简洁" in got["content"]
    # 同名 409
    from fastapi import HTTPException
    with pytest.raises(HTTPException):
        bots.create_bot(bots.BotCreateReq(name="测试甲"))
    # 「小雷」保留名 409
    with pytest.raises(HTTPException):
        bots.create_bot(bots.BotCreateReq(name="小雷"))
    # 非法 computer 取值 400
    with pytest.raises(HTTPException):
        bots.create_bot(bots.BotCreateReq(name="乙", computer="mars"))


def test_cloud_computer_fields(bots):
    row = bots.create_bot(bots.BotCreateReq(
        name="云乙", computer="cloud", cloudBackend="box", machine="bx_demo",
    ))
    assert row["computer"] == "cloud"
    assert row["cloudBackend"] == "box"
    block = bots.compose_bot_profile_block(row["id"])
    assert "执行环境" in block and "cloud·box·bx_demo" in block
    # 非法 cloudBackend 400
    from fastapi import HTTPException
    with pytest.raises(HTTPException):
        bots.patch_bot(row["id"], bots.BotPatchReq(cloudBackend="k8s"))


def test_memory_put_get_roundtrip_and_archive(bots):
    row = bots.create_bot(bots.BotCreateReq(name="丙"))
    out = bots.set_bot_memory(row["id"], bots.MemoryReq(content="第一条记忆\n"))
    assert out["chars"] == len("第一条记忆\n")
    assert bots.get_bot_memory(row["id"])["content"] == "第一条记忆\n"
    a = bots.archive_bot(row["id"])
    assert a["archived"] is True
    r = bots.restore_bot(row["id"])
    assert r["archived"] is False
    # 未知 id：装配侧返回 None（不炸），HTTP 端点层 404
    assert bots.get_bot("no_such_bot") is None
    from fastapi import HTTPException
    with pytest.raises(HTTPException):
        bots.patch_bot("no_such_bot", bots.BotPatchReq(soul="x"))


def test_profile_block_caps_and_empty(bots):
    # 空档案（无 soul/记忆）→ 只有本机执行环境段
    row = bots.create_bot(bots.BotCreateReq(name="丁"))
    block = bots.compose_bot_profile_block(row["id"])
    assert "【Bot 档案 · 丁】" not in block
    assert "执行环境" in block
    # soul/记忆截断注记
    bots.patch_bot(row["id"], bots.BotPatchReq(soul="甲" * 5000))
    bots.set_bot_memory(row["id"], bots.MemoryReq(content="忆" * 9000))
    block = bots.compose_bot_profile_block(row["id"])
    assert len(block) <= 2000 + 3000 + 300  # 两段各自截断 + 注记/分隔余量
    assert "原文 5000 字" in block
    assert "原文 9000 字" in block
    # 无 bot id → 空串（行为零变化）
    assert bots.compose_bot_profile_block("") == ""
    assert bots.compose_bot_profile_block("never_existed") == ""


def test_session_adapter_assembly_helper():
    """session_adapter._bot_assembly：无 bot=("",""→None); 档案 model 缺省继承; 故障不炸回合。
    2026-12-10 P1/P2 起第二元素 = 执行层策略面 {model, permission, mcpServers}（None=无 bot/归档/缺失）。"""
    from api.routes import session_adapter as sa
    assert sa._bot_assembly({}) == ("", None)
    assert sa._bot_assembly({"bot": ""}) == ("", None)
    # 档案不存在 → 不炸, 空装配
    block, pol = sa._bot_assembly({"bot": "ghost_bot_id"})
    assert block == "" and pol is None
    # 真档案
    import os as _os
    from api.routes import bots
    assert _os.environ.get("XIAOLEI_STATE_DIR")  # conftest 沙盒在场
    row = bots.create_bot(bots.BotCreateReq(name="装配戊", soul="戊的人设", model="Agnes"))
    block, pol = sa._bot_assembly({"bot": row["id"]})
    assert pol is not None and pol["model"] == "Agnes"
    assert "【Bot 档案 · 装配戊】" in block and "戊的人设" in block


def test_dispatch_wiring_uses_engine_message(tmp_path):
    """源码结构守卫：两分派点必须走装配后的引擎文本（_engine_message / task_text+_block），
    档案家故障时回落原文。防止有人改回裸 message 直接进引擎（档案注入静默失效）。"""
    src = open(
        os.path.join(os.path.dirname(__file__), "..", "..", "api", "routes", "session_adapter.py"),
        encoding="utf-8",
    ).read()
    # _run_agent: 装配在 slash 解析之后、引擎分派之前; 两引擎分支吃 _engine_message。
    # 2026-12-12 起 slash 与引擎分派之间多一段 @→bot 定向私回分支（parse_bot_mention 命中
    # 则走交接并 return, 未命中回落）, 窗口随之前扩; 守卫意图不变 = 引擎分派点仍用 _engine_message。
    m = re.search(
        r"_parsed_cmd = _parse_slash\(message\)[\s\S]{0,900}?"
        r"_run_light\(sid, s, model, _engine_message, q\)[\s\S]{0,200}?"
        r"_run_react_core\(sid, s, model, _engine_message, q\)",
        src,
    )
    assert m, "_run_agent 引擎分派点必须用 _engine_message（档案装配后文本）"
    # slash 命令走 _run_command 仍传原文 message（slash 解析在 _run_command 内再做一次, 不双注）
    assert "await _run_command(sid, s, message, q)" in src
    # _run_command 引擎分支: task_text 拼块 + 模型缺省
    c = re.search(
        r"if isinstance\(out, tuple\) and out and out\[0\] == \"__engine__\":[\s\S]{0,1000}?"
        r"task_text = task_text \+ \"\\n\\n\" \+ _block",
        src,
    )
    assert c, "_run_command 引擎分支必须把档案块拼进 task_text"
    assert 'if not model and _pol and _pol.get("model"):' in src  # 模型缺省继承（两处分派点同源判据, P1 策略面）
    # P2: 真核分派点必须把 per-bot MCP 过滤喂进 run_unified 既有 disallowed_tools 参数
    assert "disallowed_tools=_mcp_disallowed" in src
    assert "_bot_mcp_disallowed(bot_execution_policy" in src
    # P1: 建会话时按归属 bot 档案权限做严格缺省映射（ask → 严格模式）
    assert "bot_strict_mode(req.bot)" in src
    # 注入块不碰系统提示层：session_adapter 不得去改 prompts/system/base.txt
    assert "base.txt" not in src or "不碰 react_core 系统提示" in src


def test_main_registers_bots_router():
    src = open(os.path.join(os.path.dirname(__file__), "..", "..", "main.py"), encoding="utf-8").read()
    assert "from api.routes.bots import router as bots_router" in src
    assert "app.include_router(bots_router)" in src


# ── 2026-12-10 第二轮 P1/P2 + 归档停注入 ─────────────────────────────


def test_execution_policy_and_strict_mode(bots):
    """P1 策略面: bot_execution_policy 单一来源（model/permission/mcpServers）;
    bot_strict_mode 仅 permission=='ask' 为 True（edits 降级 auto 定死 → False）。"""
    row = bots.create_bot(bots.BotCreateReq(name="策己", model="Agnes", permission="ask"))
    pol = bots.bot_execution_policy(row["id"])
    assert pol == {"model": "Agnes", "permission": "ask", "mcpServers": None, "alwaysAllow": []}
    assert bots.bot_strict_mode(row["id"]) is True
    # full / edits / 未设置 → 非严格（信任缺省不变）
    bots.patch_bot(row["id"], bots.BotPatchReq(permission="full"))
    assert bots.bot_strict_mode(row["id"]) is False
    bots.patch_bot(row["id"], bots.BotPatchReq(permission="edits"))
    assert bots.bot_strict_mode(row["id"]) is False
    # 无档案 / 未知 id → None / False（零变化）
    assert bots.bot_execution_policy("never_existed") is None
    assert bots.bot_strict_mode("never_existed") is False


def test_archived_bot_stops_injection(bots):
    """归档即停注入: 档案块 + 策略面（model/permission/MCP 过滤）全停, 恢复后回活。"""
    row = bots.create_bot(bots.BotCreateReq(
        name="庚", soul="庚的人设", model="Agnes", permission="ask", mcpServers=[],
    ))
    assert bots.bot_strict_mode(row["id"]) is True
    bots.archive_bot(row["id"])
    assert bots.compose_bot_profile_block(row["id"]) == ""
    assert bots.bot_execution_policy(row["id"]) is None
    assert bots.bot_strict_mode(row["id"]) is False
    bots.restore_bot(row["id"])
    assert "【Bot 档案 · 庚】" in bots.compose_bot_profile_block(row["id"])
    assert bots.bot_strict_mode(row["id"]) is True


def test_create_session_strict_mapping(bots):
    """P1 建会话缺省映射: 归属严格 bot（permission=ask）→ 新会话 auto_approve=False;
    信任 bot / 无 bot / 归档严格 bot → 保持前端缺省 True。"""
    from api.routes import session_adapter as sa

    strict = bots.create_bot(bots.BotCreateReq(name="严辛", permission="ask"))
    trust = bots.create_bot(bots.BotCreateReq(name="放壬", permission="full"))
    bots.archive_bot(strict["id"])
    r1 = sa.create_session(sa.SessionReq(bot=strict["id"], auto_approve=True))
    assert r1["auto_approve"] is True  # 已归档 → 映射停（同归档停注入口径）
    bots.restore_bot(strict["id"])
    r2 = sa.create_session(sa.SessionReq(bot=strict["id"], auto_approve=True))
    assert r2["auto_approve"] is False  # ask → 缺省严格模式
    r3 = sa.create_session(sa.SessionReq(bot=trust["id"]))
    assert r3["auto_approve"] is True
    r4 = sa.create_session(sa.SessionReq())
    assert r4["auto_approve"] is True  # 无 bot 零变化
    # 用户显式 patch 仍优先（patch 直写, 回合装配不覆盖）
    out = sa.patch_session(r2["id"], sa.PatchReq(auto_approve=True))
    assert out["auto_approve"] is True


def test_bot_mcp_disallowed_filter(bots, monkeypatch):
    """P2 per-bot MCP 过滤: mcpServers → 真核 disallowed_tools 名单。
    None/无策略 = 不过滤; [] = 禁全部 MCP; [..] = 禁名单外 server 工具; stub/内置永不算。"""
    import core.multi_agent_v2.tools.tool_registry as tr_mod
    from types import SimpleNamespace
    from api.routes import session_adapter as sa

    def _td(name, server, tags=("mcp",)):
        return SimpleNamespace(name=name, server=server, tags=list(tags))

    fake_reg = SimpleNamespace(_tools={
        "read_file": _td("read_file", ""),  # 内置（server 空）永不进禁单
        "github_search": _td("github_search", "github"),
        "remotion_render": _td("remotion_render", "remotion"),
        "github__stub": _td("github__stub", "github", ("mcp", "stub")),  # stub 不算
    })
    monkeypatch.setattr(tr_mod, "_registry", fake_reg)
    base = {"model": "", "permission": "", "mcpServers": None}
    # 无策略 / mcpServers None → 不过滤（旧行为）
    assert sa._bot_mcp_disallowed(None) is None
    assert sa._bot_mcp_disallowed(base) is None
    # 显式清空 → 禁全部 MCP 工具
    assert sorted(sa._bot_mcp_disallowed({**base, "mcpServers": []})) == [
        "github_search", "remotion_render",
    ]
    # 只放行 github → 禁 remotion 侧
    assert sa._bot_mcp_disallowed({**base, "mcpServers": ["github"]}) == ["remotion_render"]
    # 全放行 → 空禁单（非 None, 语义=只算不拦, 名单内 0 个）
    assert sa._bot_mcp_disallowed({**base, "mcpServers": ["github", "remotion"]}) == []


def test_allowlist_gate_autopass(bots):
    """P1+ (2026-12-11): 严格会话审批门 × bot alwaysAllow 放行集（_AllowlistGate）:
    命中（工具名条目 / run_shell 精确命令）→ 已解析 future(allow), 不进内层 pending;
    未命中（含前缀陷阱 git ≠ git push）→ 内层真挂起, decide 真解析; 超时上界透传;
    归档 bot → 放行集空（策略 None 同停口径）。"""
    import asyncio

    from web_app.engine import ApprovalGate
    from api.routes import session_adapter as sa

    row = bots.create_bot(bots.BotCreateReq(
        name="辛", permission="ask",
        alwaysAllow=["run_shell", "git status --short"],
    ))
    pol = bots.bot_execution_policy(row["id"])
    assert pol["alwaysAllow"] == ["run_shell", "git status --short"]

    async def drive(gate, cases):
        out = []
        for tc_id, name, args in cases:
            fut = gate.request(tc_id, name, args)
            out.append((fut is not None and fut.done(), fut.result() if fut.done() else None,
                        len(gate._inner._pending)))
        return out

    gate = sa._AllowlistGate(ApprovalGate(timeout=120), pol["alwaysAllow"])
    res = asyncio.run(drive(gate, [
        ("t1", "run_shell", {"command": "ls -la"}),          # 工具名条目 → 全放行
        ("t2", "run_shell", {"command": "  git status --short "}),  # 精确命令（去空白全等）
        ("t3", "write_file", {"path": "x"}),                  # 未命中 → 内层挂起
    ]))
    assert res[0] == (True, True, 0)      # 命中: 已解析 allow, 内层 0 pending
    assert res[1] == (True, True, 0)
    assert res[2] == (False, None, 1)     # 未命中: 未解析, 内层 1 pending

    # 未命中项走内层 decide 真解析（旧审批卡链路不变）
    assert gate.decide("t3", "allow") is True
    assert gate._timeout == 120

    # 前缀陷阱: 只放「git」不得放过「git push」（条目=精确命令, 无 startswith 语义）
    strict = sa._AllowlistGate(ApprovalGate(timeout=120), ["git status --short"])
    res2 = asyncio.run(drive(strict, [
        ("u1", "run_shell", {"command": "git push"}),
        ("u2", "run_shell", {"command": "git status --short"}),
    ]))
    assert res2[0][2] == 1   # git push 挂起
    assert res2[1] == (True, True, 1)  # 精确命令放行（内层仍有 u1 pending）

    # 归档 → 策略 None → 放行集空（同停口径）
    bots.archive_bot(row["id"])
    pol_arch = bots.bot_execution_policy(row["id"])
    empty = sa._AllowlistGate(ApprovalGate(timeout=120), (pol_arch or {}).get("alwaysAllow"))
    res3 = asyncio.run(drive(empty, [("v1", "run_shell", {"command": "ls"})]))
    assert res3[0] == (False, None, 1)  # 全挂起, 无一自动放行


def test_allowlist_wiring_in_run_light():
    """源码结构守卫: _run_light 必须把档案 alwaysAllow 包进审批门（防有人改回裸 ApprovalGate）:
    门 = _AllowlistGate(ApprovalGate(...), 档案放行集); 档案家故障 → 空集回落旧行为。"""
    src = open(
        os.path.join(os.path.dirname(__file__), "..", "..", "api", "routes", "session_adapter.py"),
        encoding="utf-8",
    ).read()
    assert "class _AllowlistGate" in src
    assert "gate = _AllowlistGate(ApprovalGate(timeout=120), _allow)" in src
    assert '(_pol or {}).get("alwaysAllow")' in src
    # 放行集提取必须带异常回落（档案家故障不炸严格回合）
    m = re.search(r"def _run_light[\s\S]{0,900}?except Exception:  # noqa: BLE001\s+_allow = \[\]", src)
    assert m, "_run_light 放行集提取缺异常回落"
    # 前缀匹配红线: 命中判定只许全等（工具名 / 精确命令）
    g = re.search(r"class _AllowlistGate[\s\S]{0,1500}?def decide", src).group(0)
    assert "startswith" not in g and "in self._allow" in g
