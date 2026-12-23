"""bots.py — 小雷web bot 档案家（2026-12-10 第 4 部分 P0，用户拍板同步 OMB bot 能力进 xlb）。

背景（Hermes 执行记录 2026-12-10-小雷web-bot档案能力同步方案.md）：
  xlb 网端的 bot 档案此前只存壳侧 localStorage（xlb-bots-v1），8801 执行层完全不读 ——
  「系统提示词 / 权限倾向 / 模型绑定」三行全「未设置（内置 · 只读）」。本模块把档案家后化：
  - 存储 = `state_dir()/bots/<id>.json`（core.paths.state_dir, XIAOLEI_STATE_DIR 可覆盖 → 测试 hermetic）
  - 每 bot 一份长期记忆 = `state_dir()/bots/<id>.memory.md`（用户拍板「BOT 里要有
    Memory.md 那种，刚好匹配它的系统提示词」—— 档案人设 + 记忆文件成对，执行层一起注入）
  - 云电脑面（用户拍板「这个 bot 云连接的是哪部分云电脑，信息弄进去」）：
    `computer`（local/cloud/vm/browser/off, OMB 同枚举）+ `cloudBackend`（box/vps）+ `machine`（机器名）
    —— 本机执行时 computer="local"、machine=主机名；档案如实记「连的是哪台」。
  - 内置小雷 id="xlb"：懒建、名字锁、不可归档。
  - 会话↔bot 映射照旧走 POST /sessions/{sid}/patch {bot}（不重造轮子）；
    执行层装配（soul + memory.md 注入回合、model 缺省继承）在 session_adapter。

红线：
  - 测试一律 XIAOLEI_STATE_DIR=tmp_path，禁写生产 ~/.xiaolei/（conftest 写保护会拦）。
  - 注入是**用户消息级追加块**，不碰 react_core 系统提示 / base.txt 硬规则（提示词质量 P0-P5 线红线）。
"""
from __future__ import annotations

import json
import logging
import os
import socket
import time
import uuid
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from core.paths import state_dir

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/bots", tags=["bots"])

_BUILTIN_ID = "xlb"
_BUILTIN_NAME = "小雷"

# 枚举对齐 OMB Bot 模型（store.tsx L325-326 / wire.ts L50），xlb 现只有本机执行面：
COMPUTER_VALUES = ("local", "cloud", "vm", "browser", "off")
CLOUD_BACKEND_VALUES = ("box", "vps")
PERMISSION_VALUES = ("ask", "auto", "full", "edits")  # OMB approvalMode 五态去 custom（xlb 无 codex 驱动）

SOUL_INJECT_CAP = 2000      # 执行层注入截断（session_adapter 侧消费, 单一来源放这里）
MEMORY_INJECT_CAP = 3000    # memory.md 注入截断


def _bots_dir() -> "os.PathLike":
    d = state_dir() / "bots"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _path(bot_id: str) -> "os.PathLike":
    return _bots_dir() / f"{bot_id}.json"


def _memory_path(bot_id: str) -> "os.PathLike":
    return _bots_dir() / f"{bot_id}.memory.md"


def _machine_label() -> str:
    """本机执行环境标签（computer=local 时的 machine 默认值）：主机名。"""
    try:
        return socket.gethostname() or "本机"
    except Exception:  # noqa: BLE001
        return "本机"


def _public_key(row: Dict[str, Any]) -> Dict[str, Any]:
    """档案行对外形状（GET/list 用）：执行层装配 + 前端档案面需要的全字段。"""
    mem_chars = 0
    mp = _memory_path(row["id"])
    if mp.exists():
        try:
            mem_chars = len(mp.read_text(encoding="utf-8"))
        except OSError:
            mem_chars = 0
    out = {
        "id": row["id"],
        "name": row.get("name", ""),
        "builtin": bool(row.get("builtin", False)),
        "archived": bool(row.get("archived", False)),
        "hue": row.get("hue", ""),
        "avatar": row.get("avatar", ""),
        "soul": row.get("soul", ""),
        "model": row.get("model", ""),
        "permission": row.get("permission", ""),
        "alwaysAllow": row.get("alwaysAllow", []),
        "mcpServers": row.get("mcpServers"),  # null = 全部（执行层不过滤）
        "computer": row.get("computer", "local"),
        "cloudBackend": row.get("cloudBackend", ""),
        "machine": row.get("machine", ""),
        "createdAt": row.get("createdAt", 0.0),
        "updatedAt": row.get("updatedAt", 0.0),
        "memoryChars": mem_chars,
    }
    return out


def _row_or_none(bot_id: str) -> Optional[Dict[str, Any]]:
    p = _path(bot_id)
    if not p.exists():
        return None
    try:
        row = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(row, dict) or row.get("id") != bot_id:
        return None
    return row


def ensure_builtin() -> Dict[str, Any]:
    """内置小雷懒建（名字锁；已存在则原样返回）。首次落盘带 machine=主机名。"""
    row = _row_or_none(_BUILTIN_ID)
    if row is not None:
        return row
    now = time.time()
    row = {
        "id": _BUILTIN_ID,
        "name": _BUILTIN_NAME,
        "builtin": True,
        "archived": False,
        "hue": "",
        "avatar": "",
        "soul": "",
        "model": "",
        "permission": "",
        "alwaysAllow": [],
        "mcpServers": None,
        "computer": "local",
        "cloudBackend": "",
        "machine": _machine_label(),
        "createdAt": now,
        "updatedAt": now,
    }
    _path(_BUILTIN_ID).write_text(json.dumps(row, ensure_ascii=False, indent=2), encoding="utf-8")
    return row


def _list_rows() -> List[Dict[str, Any]]:
    rows = []
    for p in sorted(_bots_dir().glob("*.json")):
        if p.stem == _BUILTIN_ID:
            continue  # 内置走 ensure_builtin 懒建, 不重复计入扫描
        try:
            row = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(row, dict) and row.get("id") == p.stem:
            rows.append(row)
    return rows


# ── 端点 ───────────────────────────────────────────────────────────────


@router.get("")
def list_bots():
    ensure_builtin()
    rows = [ensure_builtin()] + _list_rows()
    out = [_public_key(r) for r in rows]
    return {"bots": out, "total": len(out)}


class BotCreateReq(BaseModel):
    name: str
    hue: str = ""
    avatar: str = ""
    soul: str = ""
    model: str = ""
    permission: str = ""
    alwaysAllow: List[str] = []
    mcpServers: Optional[List[str]] = None  # null = 全部
    computer: str = "local"
    cloudBackend: str = ""
    machine: str = ""
    memory: str = ""  # 建 bot 时即可带初始 MEMORY.md


@router.post("")
def create_bot(req: BotCreateReq):
    name = req.name.strip()
    if not name:
        raise HTTPException(400, "bot 名字不能为空")
    if name == _BUILTIN_NAME:
        raise HTTPException(409, "「小雷」是内置 bot 名字, 换一个")
    for r in _list_rows():
        if r.get("name", "").strip() == name:
            raise HTTPException(409, f"已有一个叫「{name}」的 bot")
    if req.computer not in COMPUTER_VALUES:
        raise HTTPException(400, f"computer 取值: {list(COMPUTER_VALUES)}")
    if req.cloudBackend and req.cloudBackend not in CLOUD_BACKEND_VALUES:
        raise HTTPException(400, f"cloudBackend 取值: {list(CLOUD_BACKEND_VALUES)}")
    if req.permission and req.permission not in PERMISSION_VALUES:
        raise HTTPException(400, f"permission 取值: {list(PERMISSION_VALUES)}")
    bid = uuid.uuid4().hex[:12]
    now = time.time()
    row = {
        "id": bid,
        "name": name,
        "builtin": False,
        "archived": False,
        "hue": req.hue,
        "avatar": req.avatar,
        "soul": req.soul.strip(),
        "model": req.model.strip(),
        "permission": req.permission,
        "alwaysAllow": [str(t).strip() for t in req.alwaysAllow if str(t).strip()],
        "mcpServers": req.mcpServers,
        "computer": req.computer,
        "cloudBackend": req.cloudBackend,
        "machine": req.machine.strip() or (_machine_label() if req.computer == "local" else ""),
        "createdAt": now,
        "updatedAt": now,
    }
    _path(bid).write_text(json.dumps(row, ensure_ascii=False, indent=2), encoding="utf-8")
    if req.memory.strip():
        _memory_path(bid).write_text(req.memory.strip(), encoding="utf-8")
    return _public_key(row)


class BotPatchReq(BaseModel):
    name: Optional[str] = None
    hue: Optional[str] = None
    avatar: Optional[str] = None
    soul: Optional[str] = None
    model: Optional[str] = None
    permission: Optional[str] = None
    alwaysAllow: Optional[List[str]] = None
    mcpServers: Optional[List[str]] = None  # None=不改动; []=清空成 null 语义由前端传 null
    computer: Optional[str] = None
    cloudBackend: Optional[str] = None
    machine: Optional[str] = None


def _patch_common(row: Dict[str, Any], req: BotPatchReq) -> None:
    """字段校验 + 写入（create/patch 共用单一来源）。"""
    if req.name is not None:
        nm = req.name.strip()
        if not nm:
            raise HTTPException(400, "bot 名字不能为空")
        if row.get("builtin") and nm != _BUILTIN_NAME:
            raise HTTPException(409, "内置小雷名字锁, 不可改")
        for other in [r for r in _list_rows() if r.get("id") != row["id"]] + ([ensure_builtin()] if not row.get("builtin") else []):
            if other.get("name", "").strip() == nm:
                raise HTTPException(409, f"已有一个叫「{nm}」的 bot")
        row["name"] = nm
    if req.hue is not None:
        row["hue"] = req.hue
    if req.avatar is not None:
        row["avatar"] = req.avatar
    if req.soul is not None:
        row["soul"] = req.soul.strip()
    if req.model is not None:
        row["model"] = req.model.strip()
    if req.permission is not None:
        if req.permission and req.permission not in PERMISSION_VALUES:
            raise HTTPException(400, f"permission 取值: {list(PERMISSION_VALUES)}")
        row["permission"] = req.permission
    if req.alwaysAllow is not None:
        row["alwaysAllow"] = [str(t).strip() for t in req.alwaysAllow if str(t).strip()]
    if req.mcpServers is not None:
        row["mcpServers"] = req.mcpServers
    if req.computer is not None:
        if req.computer not in COMPUTER_VALUES:
            raise HTTPException(400, f"computer 取值: {list(COMPUTER_VALUES)}")
        row["computer"] = req.computer
        if req.computer == "local" and not req.machine:
            row["machine"] = _machine_label()
    if req.cloudBackend is not None:
        if req.cloudBackend and req.cloudBackend not in CLOUD_BACKEND_VALUES:
            raise HTTPException(400, f"cloudBackend 取值: {list(CLOUD_BACKEND_VALUES)}")
        row["cloudBackend"] = req.cloudBackend
    if req.machine is not None:
        row["machine"] = req.machine.strip()


@router.patch("/{bid}")
def patch_bot(bid: str, req: BotPatchReq):
    row = _row_or_none(bid)
    if row is None:
        raise HTTPException(404, "bot 不存在")
    _patch_common(row, req)
    row["updatedAt"] = time.time()
    _path(bid).write_text(json.dumps(row, ensure_ascii=False, indent=2), encoding="utf-8")
    return _public_key(row)


class MemoryReq(BaseModel):
    content: str = ""


@router.put("/{bid}/memory")
def set_bot_memory(bid: str, req: MemoryReq):
    """写该 bot 的长期记忆文件（MEMORY.md 语义：人设档案的持久记忆, 与 soul 成对注入执行层）。"""
    if _row_or_none(bid) is None:
        raise HTTPException(404, "bot 不存在")
    _memory_path(bid).write_text(req.content, encoding="utf-8")
    row = _row_or_none(bid)
    row["updatedAt"] = time.time()
    _path(bid).write_text(json.dumps(row, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"id": bid, "chars": len(req.content)}


@router.get("/{bid}/memory")
def get_bot_memory(bid: str):
    if _row_or_none(bid) is None:
        raise HTTPException(404, "bot 不存在")
    mp = _memory_path(bid)
    content = mp.read_text(encoding="utf-8") if mp.exists() else ""
    return {"id": bid, "content": content, "chars": len(content)}


@router.post("/{bid}/archive")
def archive_bot(bid: str):
    row = _row_or_none(bid)
    if row is None:
        raise HTTPException(404, "bot 不存在")
    if row.get("builtin"):
        raise HTTPException(409, "内置小雷不可归档")
    row["archived"] = True
    row["updatedAt"] = time.time()
    _path(bid).write_text(json.dumps(row, ensure_ascii=False, indent=2), encoding="utf-8")
    return _public_key(row)


@router.post("/{bid}/restore")
def restore_bot(bid: str):
    row = _row_or_none(bid)
    if row is None:
        raise HTTPException(404, "bot 不存在")
    row["archived"] = False
    row["updatedAt"] = time.time()
    _path(bid).write_text(json.dumps(row, ensure_ascii=False, indent=2), encoding="utf-8")
    return _public_key(row)


# ── 执行层装配（session_adapter 消费, 单一来源）────────────────────────


def get_bot(bot_id: str) -> Optional[Dict[str, Any]]:
    """按 id 取档案（内置懒建；无 = None）。"""
    if not bot_id:
        return None
    if bot_id == _BUILTIN_ID:
        return ensure_builtin()
    return _row_or_none(bot_id)


def read_bot_memory(bot_id: str) -> str:
    """该 bot 的 MEMORY.md 全文（无 = 空串；不截断 —— 截断在装配侧单源）。"""
    mp = _memory_path(bot_id)
    if not mp.exists():
        return ""
    try:
        return mp.read_text(encoding="utf-8")
    except OSError:
        return ""


def bot_execution_policy(bot_id: str) -> Optional[Dict[str, Any]]:
    """执行层策略面（P1/P2/P1+ 单一来源, session_adapter 消费）:
    {model, permission, mcpServers, alwaysAllow}。
    无 bot / 档案缺失 / **已归档** / 档案家故障 → None（行为零变化）。
    归档即停用: 档案块不注入（compose_bot_profile_block 同判）, 策略不生效。
    alwaysAllow（P1+）: 严格会话审批门放行集（session_adapter._AllowlistGate 消费）,
    条目 = 工具名或 run_shell 精确命令（保守口径, 无前缀匹配）。
    """
    row = get_bot(bot_id)
    if row is None or row.get("archived"):
        return None
    return {
        "model": str(row.get("model") or "").strip(),
        "permission": str(row.get("permission") or "").strip(),
        "mcpServers": row.get("mcpServers"),  # None = 全部（执行层不过滤）
        "alwaysAllow": list(row.get("alwaysAllow") or []),  # [] = 不过放（全挂卡）
    }


def bot_strict_mode(bot_id: str) -> bool:
    """P1 权限映射: 档案权限倾向「ask」（先问我）→ 该 bot 名下新会话缺省严格模式
    （auto_approve=False, 轻引擎 + 审批门）。full/auto/edits/未设置 → False（保持信任缺省）。
    edits 降级 auto 一条已定死（2026-12-10 执行报告二轮回填, 见方案文档 P1 遗留①）。
    归档/无档案 → False（零变化）。"""
    pol = bot_execution_policy(bot_id)
    return bool(pol and pol.get("permission") == "ask")


def compose_bot_profile_block(bot_id: str) -> str:
    """执行层注入块（用户消息级追加, 不碰系统提示 / base.txt 硬规则）。

    三段（各自有才进）:
      【Bot 档案 · 名字】    soul（截断 SOUL_INJECT_CAP）
      【Bot 长期记忆 · 名字】memory.md（截断 MEMORY_INJECT_CAP, 超长尾部注记）
      【执行环境】           computer/machine 如实（本机=local·主机名; 云=cloud·box/vps·机器名）
    bot_id 空 / 档案不存在 → ""（行为零变化）。
    """
    row = get_bot(bot_id)
    if row is None:
        return ""
    if row.get("archived"):  # 2026-12-10 P1: 归档即停注入（会话连续性让位于「归档=停用」语义）
        return ""
    name = row.get("name") or bot_id
    parts: List[str] = []
    soul = (row.get("soul") or "").strip()
    if soul:
        cut = soul[:SOUL_INJECT_CAP]
        if len(soul) > SOUL_INJECT_CAP:
            cut += f"…（档案 soul 超长已截, 原文 {len(soul)} 字）"
        parts.append(f"【Bot 档案 · {name}】\n{cut}")
    memory = read_bot_memory(bot_id).strip()
    if memory:
        cut = memory[:MEMORY_INJECT_CAP]
        if len(memory) > MEMORY_INJECT_CAP:
            cut += f"…（MEMORY.md 超长已截, 原文 {len(memory)} 字）"
        parts.append(f"【Bot 长期记忆 · {name}（MEMORY.md）】\n{cut}")
    computer = row.get("computer") or "local"
    machine = (row.get("machine") or "").strip()
    backend = (row.get("cloudBackend") or "").strip()
    if computer != "local":
        label = f"{computer}" + (f"·{backend}" if backend else "") + (f"·{machine}" if machine else "")
        parts.append(f"【执行环境】本 bot 档案记载连接: {label}（档案字段, 如实展示）")
    elif machine:
        parts.append(f"【执行环境】本机: {machine}")
    return "\n\n".join(parts)


# ---------------------------------------------------------------------------
# bot 间交接（coordinate_bots 语义的 MVP, 2026-12-11 用户拍板「全套: 交接工具 + 1对1@」
# 「定向私回发起方」）。核心原语 = 以目标 bot 档案身份(soul/记忆/模型) 派一个子代理干
# brief, 结果带 bot 溯源回给发起方 —— 让「B 以 B 本人身份接活、干完结果拿回来」成立。
# 严格/放行集/MCP 过滤是会话级门（session_adapter._AllowlistGate / _bot_mcp_disallowed）,
# 子代理路径暂只接 soul/记忆/模型（见残留项）; 本原语保持"档案身份 + 结果溯源"单一职责。
# ---------------------------------------------------------------------------

def handoff_bot_candidates() -> List[Dict[str, str]]:
    """可被 @ / 派活的 bot 候选（非归档、非内置）: [{"id","name"}]。

    内置小雷 = 主代理本体, 不是交接目标; 已归档 = 停用, 不派活。纯函数, 无副作用。
    """
    out: List[Dict[str, str]] = []
    for r in _list_rows():  # _list_rows 已排除内置
        if r.get("archived"):
            continue
        out.append({"id": r.get("id", ""), "name": (r.get("name") or r.get("id") or "").strip() or r.get("id", "")})
    return out


def parse_bot_mention(message: str) -> tuple:
    """@-mention → 可派活 bot 档案的解析（live web 路径 /api/sessions/{sid}/chat 与
    legacy /api/chat 同源, 单一来源防两套口径漂移）。

    只解析"另一个 bot 档案"（handoff_bot_candidates, 非内置/非归档）; @explore 等
    内置 profile / @<session> / @all 不在此列, 命中不了就 ([], 原文) 回落双引擎
    （零回归）。返回 (bot_ids, clean_text):
      - 命中 → bot_ids=[...], clean_text=把 @名字/@id 去掉后的任务正文;
      - 无 bot 提及 / 候选库故障 → ([], message)。纯函数, 无副作用。
    """
    m = str(message or "")
    try:
        from core.group.mentions import mentioned_targets
        cands = handoff_bot_candidates()
        if not cands or "@" not in m:
            return [], m
        hits = [t for t in mentioned_targets(m, cands) if t != "ALL"
                and any(c["id"] == t for c in cands)]
        if not hits:
            return [], m
        clean = m
        for c in cands:
            if c["id"] in hits:
                for tok in (c.get("name") or "", c.get("id") or ""):
                    if tok:
                        clean = clean.replace("@" + tok, " ")
        return hits, " ".join(clean.split())
    except Exception:  # noqa: BLE001  候选库故障 → 回落原文, 不炸回合
        return [], m


def resolve_bot_target(target: str) -> Dict[str, Any]:
    """把 coordinate_bots 的 target（bot id 或 bot 名字）解析成可派活 bot 的 id。

    单一来源（与 handoff_bot_candidates 同处）: id 精确匹配优先, 其次名字精确匹配。
    返回 {ok, bot_id, name, candidates(可派活 id 列表), error}。
    target 空 / 解析不到 → ok=False（发起方不得替不存在的 bot 认领）。
    """
    t = str(target or "").strip()
    cands = handoff_bot_candidates()
    if not t:
        return {"ok": False, "bot_id": "", "name": "", "candidates": [c["id"] for c in cands],
                "error": "target 为空（需 bot id 或 bot 名字）"}
    for c in cands:
        if c["id"] == t:
            return {"ok": True, "bot_id": c["id"], "name": c["name"],
                    "candidates": [x["id"] for x in cands]}
    for c in cands:
        if (c["name"] or "").strip() == t:
            return {"ok": True, "bot_id": c["id"], "name": c["name"],
                    "candidates": [x["id"] for x in cands]}
    names = ", ".join(f"{c['name']}({c['id']})" for c in cands) or "（无）"
    return {"ok": False, "bot_id": "", "name": "", "candidates": [x["id"] for x in cands],
            "error": f"找不到可派活 bot {t!r}。候选: {names}"}


def _kind_hint(kind: str) -> str:
    """coordinate_bots 三种活的提示词前缀（MVP 全部走"派活拿回", 只是口径不同）。"""
    k = (kind or "work").strip().lower()
    if k == "consult":
        return "【交接口径 · 咨询】只回答、基于你已知的信息给结论, 不要改动任何文件。\n"
    if k == "notify":
        return "【交接口径 · 知会】这是一条单向知会, 确认收到即可, 不必展开干活。\n"
    return "【交接口径 · 执行】按下面任务书实质完成并给出结果。\n"


def _extract_task_result(output: str) -> str:
    """从 task() 的 XML output 里抽 <task_result> 正文（与 chat.py @ 同口径, 防发起方拿到裸 XML）。"""
    import re as _re
    if not output:
        return ""
    if "<task_result>" in output and "</task_result>" in output:
        m = _re.search(r"<task_result>\s*(.*?)\s*</task_result>", output, _re.S)
        if m:
            body = m.group(1).strip()
            art = _re.search(r"<artifacts>\s*(.*?)\s*</artifacts>", output, _re.S)
            if art and art.group(1).strip():
                body = f"{body}\n\n【产物】{art.group(1).strip()}"
            return body
    return output


async def run_bot_handoff(
    brief: str,
    target_bot_id: str,
    kind: str = "work",
    reply: str = "resume",
    initiator_sid: str = "",
    user_id: str = "",
    model: str = "",
    timeout: Optional[int] = None,
) -> Dict[str, Any]:
    """bot 间交接核心原语: 以 target_bot 档案身份派子代理干 brief, 结果带溯源回给发起方。

    2026-12-12 起接 8 态交接状态机 + per-bot 忙排队（api.routes.bot_handoff, OMB 对照）:
    同一目标 bot 的并发交接串行（FIFO）, 第二条起 queued 等位、结果自动回流
    （「busy bots queue」+ wait chip 数据 queued_wait_s）。

    Args:
        brief: 自包含任务书（发起方把上下文带全, 目标 bot 不重读全量）
        target_bot_id: 目标 bot（B）档案 id
        kind: work / consult / notify（MVP 都走"派活拿回", 口径提示词不同）
        reply: resume / poll / none —— 由**调用方**决定结果如何回流, 本原语只跑 B 并返回结果
        initiator_sid: 发起方会话（B 子代理挂其下, parent_id）
        user_id / model / timeout: 透传 spawn.task

    Returns dict:
        {success, state, output(已抽 task_result), session_id, bot_id, bot_name,
         kind, reply, provenance, error,
         handoff_id(新增), handoff_state(新增, 状态机终态), queued_wait_s(新增, 排队等待秒)}
    目标归档/缺失 → success=False, provenance="target_unavailable"（发起方不得替 B 认领）。
    排队等位超上限 → provenance="queue_timeout"; 等位中被取消 → provenance="cancelled"。
    """
    from api.routes import bot_handoff as bh

    pol = bot_execution_policy(target_bot_id)
    row = get_bot(target_bot_id)
    name = (row or {}).get("name") or target_bot_id
    h = bh.new_handoff(initiator_sid=initiator_sid, target_bot_id=target_bot_id,
                       target_bot_name=name, kind=kind, brief=brief, reply=reply)

    def _fail(extra: Dict[str, Any]) -> Dict[str, Any]:
        d = {
            "success": False, "state": "error", "output": "", "session_id": "",
            "bot_id": target_bot_id, "bot_name": name,
            "kind": kind, "reply": reply,
            "handoff_id": h["id"], "handoff_state": h.get("state", ""),
            "queued_wait_s": float(h.get("queued_wait_s") or 0.0),
        }
        d.update(extra)
        return d

    if pol is None:
        bh.transition(h, bh.S_FAILED, provenance="target_unavailable",
                      error=f"bot {target_bot_id} 不可用（未创建或已归档）")
        return _fail({"provenance": "target_unavailable",
                      "error": f"bot {target_bot_id} 不可用（未创建或已归档）"})

    block = compose_bot_profile_block(target_bot_id)
    bot_context = {"block": block, "policy": pol, "id": target_bot_id, "name": name}
    # 2026-12-12 (item ①) mcpServers → 被禁 MCP 工具名单: API 侧算、core 侧消费
    # （spawn.task 并入 disallowed_tools 通道; 分层: core 不读档案, 名单在此装配）。
    # 单一来源 = session_adapter._bot_mcp_disallowed（B 自己 web 会话同一条口径, 防漂移）。
    try:
        from api.routes.session_adapter import _bot_mcp_disallowed
        _mcp_dis = _bot_mcp_disallowed(pol)
        if _mcp_dis:
            bot_context["disallowed_mcp"] = _mcp_dis
    except Exception:  # noqa: BLE001  装配失败 → 不带名单（= 不过滤, 旧行为兜底不炸派活）
        logger.warning("bot 派活 mcpServers 名单装配失败 (bot=%s):", target_bot_id, exc_info=True)

    # 「busy bots queue」: 先声明入队（source→queued, 等位期间记录可观测为 queued）,
    # 再取槽; 槽空闲时 queued→running 毫秒级跳过（queued_wait_s=0）。
    bh.transition(h, bh.S_QUEUED)
    status, waited = await bh.acquire_bot_slot(target_bot_id, handoff_id=h["id"])
    if status == "queue_cancelled":
        # cancel_handoff 已把记录推到 cancelled（此处再 transition 会被转移表拒绝, 幂等）
        bh.transition(h, bh.S_CANCELLED, provenance="cancelled")
        return _fail({"provenance": "cancelled", "error": "发起方取消了这条排队中的交接"})
    if status == "queue_timeout":
        bh.transition(h, bh.S_FAILED, provenance="queue_timeout",
                      error=f"「{name}」正忙, 排队等待超上限未轮到（调大 XIAOLEI_HANDOFF_QUEUE_WAIT 或稍后再派）")
        return _fail({"provenance": "queue_timeout",
                      "error": f"「{name}」正忙, 排队等待超上限未轮到（调大 XIAOLEI_HANDOFF_QUEUE_WAIT 或稍后再派）"})
    bh.transition(h, bh.S_RUNNING, queued_wait_s=round(waited, 2))

    full_brief = _kind_hint(kind) + "\n---\n" + (brief or "").strip()
    from core.multi_agent_v2.agents.subagent.spawn import task as spawn_task

    try:
        try:
            res = await spawn_task(
                description=full_brief,
                agent="general",
                parent_id=initiator_sid,
                user_id=user_id,
                model=model,
                timeout=timeout,
                bot_context=bot_context,
            )
        finally:
            bh.release_bot_slot(target_bot_id)
    except Exception as e:
        bh.transition(h, bh.S_FAILED, provenance="spawn_error",
                      error=f"派活给 bot {target_bot_id} 失败: {e}")
        return _fail({"provenance": "spawn_error",
                      "error": f"派活给 bot {target_bot_id} 失败: {e}"})

    ok = bool(res.get("success"))
    sess = str(res.get("session_id") or "")
    if ok:
        out = _extract_task_result(str(res.get("output") or ""))
        bh.transition(h, bh.S_WAITING, session_id=sess)
        bh.transition(h, bh.S_RESUME, result_ref=out[:300])
        bh.transition(h, bh.S_COMPLETED, provenance="bot_result", session_id=sess)
        return {
            "success": True,
            "state": res.get("state", "completed"),
            "output": out,
            "session_id": sess,
            "bot_id": target_bot_id,
            "bot_name": name,
            "kind": kind,
            "reply": reply,
            "provenance": "bot_result",
            "error": "",
            "handoff_id": h["id"],
            "handoff_state": h.get("state", ""),
            "queued_wait_s": float(h.get("queued_wait_s") or 0.0),
        }
    err = str(res.get("error") or "")
    bh.transition(h, bh.S_FAILED, provenance="bot_failed", error=err, session_id=sess)
    return _fail({"provenance": "bot_failed", "error": err, "session_id": sess,
                  "state": res.get("state", "error")})


# ---------- 交接状态机观测/控制端点（2026-12-12: 8 态记录 + 忙排队取消） ----------


@router.get("/handoffs")
def list_bot_handoffs(bot_id: str = "", limit: int = 50) -> Dict[str, Any]:
    """列出 bot 间交接记录（8 态状态机, 磁盘为真相源）。bot_id 过滤目标 bot。"""
    from api.routes import bot_handoff as bh
    return {"handoffs": bh.list_handoffs(bot_id=bot_id or None, limit=limit)}


@router.post("/handoffs/{hid}/cancel")
def cancel_bot_handoff(hid: str) -> Dict[str, Any]:
    """取消一条排队中（queued）的交接; 运行中的等自然结束, 终态幂等。"""
    from api.routes import bot_handoff as bh
    return bh.cancel_handoff(hid)
