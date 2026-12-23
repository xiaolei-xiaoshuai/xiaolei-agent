"""devices.py — 跨设备/多服务器的网页端入口（2026-12-06 P0）。

把已落地的 S1/S2/S3 service（mDNS 宣告 / 配对码→token / bot 包导出导入）
接到 8001 的 HTTP 路由，让网页端能「添加服务器 / 管理设备 / 导包」。

设计边界：
- mDNS service 是 answer-only（只宣告、不浏览）→ 发现对端靠手填地址，
  本路由暴露本机 LAN 地址 + 宣告状态，手机/对端靠 mDNS 发现本机。
- 配对码 exchange 在「接收方」这台机器上做（输入对方给的码换 token）；
  「添加服务器」= 把对端 URL + 换到的 token 存进本地 servers.json。
- token 明文只用在内存中换取，持久化的 servers.json 只存 token_hash 前 8 位
  （展示用）+ 脱敏串；真实 token 交给上层安全存储（本阶段不落明文）。
"""
import hashlib
import json
import logging
import os
import time
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from core.services.pairing import PairingStore, default_devices_path
from core.services.bot_package import BotPackageManager

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/device", tags=["devices"])


def _state_dir_path():
    from core.paths import state_dir

    return state_dir()


def _servers_file():
    return os.path.join(os.path.expanduser("~/.xiaolei"), "servers.json")


def _pairing() -> PairingStore:
    return PairingStore()


def _load_servers() -> List[Dict[str, Any]]:
    try:
        with open(_servers_file(), encoding="utf-8") as fh:
            rows = json.load(fh)
        return rows if isinstance(rows, list) else []
    except (FileNotFoundError, json.JSONDecodeError):
        return []


def _save_servers(rows: List[Dict[str, Any]]) -> None:
    p = _servers_file()
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(rows, fh, ensure_ascii=False)
    os.replace(tmp, p)


# ── 本机信息与宣告 ────────────────────────────────────────────────────────

@router.get("/status")
def device_status():
    """本机 LAN 地址 + mDNS 宣告状态（手机同 WiFi 靠这个连）。"""
    from core.services.mdns_responder import lan_addresses, default_service

    addrs = lan_addresses()
    svc = default_service()
    return {
        "lan_addresses": addrs,
        "lan_url": f"http://{addrs[0]}:8801" if addrs else "",
        "service_name": svc.name,
        "service_type": svc.type,
        "advertise_available": bool(addrs),
    }


# ── 已添加服务器（远端） ──────────────────────────────────────────────────

@router.get("/servers")
def list_servers():
    rows = _load_servers()
    return [
        {
            "id": r.get("id", ""),
            "name": r.get("name", ""),
            "url": r.get("url", ""),
            "device_id": r.get("device_id", ""),
            "scope": r.get("scope", "client"),
            "token_redacted": r.get("token_redacted", ""),
            "added_at": r.get("added_at", 0),
        }
        for r in rows
    ]


class AddServerReq(BaseModel):
    name: str
    url: str
    code: str
    device_id: str
    scope: str = "client"


@router.post("/servers")
def add_server(req: AddServerReq):
    """用对端下发的一次性码换 token，并把对端登记为「已添加服务器」。

    code 由对端网页端点「下发配对码」得到；本端输入 code + device_id
    → exchange_code 换 token（一次性 + 60s 幂等）→ 存 servers.json。
    """
    name = req.name.strip()
    url = req.url.strip().rstrip("/")
    if not name or not url:
        raise HTTPException(400, "服务器名字和地址不能为空")
    if not url.startswith(("http://", "https://")):
        raise HTTPException(400, "地址必须以 http:// 或 https:// 开头")
    try:
        token = _pairing().exchange_code(req.code.strip(), req.device_id.strip(), req.scope)
    except Exception as exc:  # noqa: BLE001
        logger.warning("配对码换取失败", exc_info=True)
        raise HTTPException(400, f"配对码换取失败: {exc}")
    if not token:
        raise HTTPException(400, "配对码无效/过期，或对端 device_id 不匹配（连续失败会锁定 60s）")

    rows = _load_servers()
    sid = hashlib.sha256(f"{url}|{req.device_id}".encode()).hexdigest()[:12]
    row = {
        "id": sid,
        "name": name,
        "url": url,
        "device_id": req.device_id,
        "scope": req.scope,
        "token_hash": hashlib.sha256(token.encode()).hexdigest(),
        "token_redacted": token[:8] + "...",
        "added_at": time.time(),
    }
    rows = [r for r in rows if r.get("id") != sid] + [row]
    _save_servers(rows)
    # token 不落盘；回给前端仅供本次会话用（前端也不持久化）
    return {k: row[k] for k in ("id", "name", "url", "device_id", "scope", "token_redacted", "added_at")} | {"token": token}


@router.delete("/servers/{sid}")
def remove_server(sid: str):
    rows = _load_servers()
    next_rows = [r for r in rows if r.get("id") != sid]
    if len(next_rows) == len(rows):
        raise HTTPException(404, "服务器不存在")
    _save_servers(next_rows)
    return {"ok": True}


# ── 配对码（本端作为「被添加方」） ────────────────────────────────────────

class IssueCodeReq(BaseModel):
    device_id: str
    scope: str = "client"


@router.post("/pairing/code")
def issue_code(req: IssueCodeReq):
    """下发 8 位一次性码（30s TTL）。对端用它调用 add_server 建立信任。"""
    did = req.device_id.strip()
    if not did:
        raise HTTPException(400, "device_id 不能为空")
    return {"code": _pairing().issue_code(did, req.scope), "device_id": did, "ttl_s": 30}


@router.get("/devices")
def list_devices():
    """已配对设备（脱敏 token，无明文）。"""
    rows = list(_pairing().iter_sanitized_tokens())
    return {"devices": rows, "total": len(rows)}


class VerifyReq(BaseModel):
    token: str


@router.post("/pairing/verify")
def verify_token(req: VerifyReq):
    rec = _pairing().verify_token(req.token.strip())
    if rec is None:
        raise HTTPException(401, "token 无效或已过期")
    return rec


# ── bot 包导出/导入 ───────────────────────────────────────────────────────

@router.get("/package/devices")
def trusted_devices():
    mgr = BotPackageManager()
    return {"devices": mgr.trusted_devices()}


class ExportReq(BaseModel):
    output_path: str = ""
    source_device_id: str = ""
    source_scope: str = "client"


@router.post("/package/export")
def export_package(req: ExportReq):
    mgr = BotPackageManager()
    out = req.output_path.strip() or os.path.join(
        _state_dir_path(), f"bot-package-{int(time.time())}.tar.gz"
    )
    os.makedirs(os.path.dirname(out), exist_ok=True)
    path = mgr.export_package(
        _pairing().iter_sanitized_tokens(), out,
        req.source_device_id, req.source_scope,
    )
    return {"path": path, "size": os.path.getsize(path)}


class ImportReq(BaseModel):
    package_path: str


@router.post("/package/import")
def import_package(req: ImportReq):
    path = req.package_path.strip()
    if not os.path.isfile(path):
        raise HTTPException(400, "bot 包文件不存在")
    result = BotPackageManager().import_package(path)
    return {
        "imported": result.imported,
        "skipped": result.skipped,
        "errors": result.errors,
    }
