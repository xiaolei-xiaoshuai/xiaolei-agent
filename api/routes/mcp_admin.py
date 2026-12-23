"""mcp_admin.py — 网页端 MCP 服务器管理（2026-12-06 P0）。

现状：MCP 唯一运行时来源是 ~/.xiaolei/plugins/ 插件；config/mcp_servers.yml
只是历史只读展示。网页端此前只有 McpView 只读列表（42 行），不能加/删/启停。

本路由提供：
- 用户态 MCP 配置 ~/.xiaolei/mcp_web_servers.json 的 CRUD（stdio / http）
- 运行时 connect/disconnect（MCPClientManager.connect_server，真生效）
- 把用户态配置并入 extensions.list_mcp() 的展示（见 extensions.py 改动）

安全：新增 server 需显式 command/url；不执行任意 shell 字符串（command 拆为
程序 + args，由 asyncio.create_subprocess_exec 走，不走 shell=True）。
"""
import asyncio
import json
import logging
import os
import shlex
import time
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/mcp-admin", tags=["mcp-admin"])


def _config_file() -> str:
    return os.path.join(os.path.expanduser("~/.xiaolei"), "mcp_web_servers.json")


def _load() -> Dict[str, Dict[str, Any]]:
    try:
        with open(_config_file(), encoding="utf-8") as fh:
            rows = json.load(fh)
        return rows if isinstance(rows, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _save(rows: Dict[str, Dict[str, Any]]) -> None:
    p = _config_file()
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(rows, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, p)


def _manager():
    from core.mcp.mcp_client import MCPClientManager

    return MCPClientManager()


class McpServerReq(BaseModel):
    name: str
    transport: str = "stdio"          # stdio | http
    command: str = ""                 # stdio: "python3 path/to/server.py"
    url: str = ""                     # http: http://host:port/mcp
    description: str = ""
    enabled: bool = True


@router.get("/servers")
def list_servers():
    rows = _load()
    return {
        "servers": [
            {
                "name": name,
                **{k: v for k, v in row.items() if k != "env"},
            }
            for name, row in rows.items()
        ],
        "total": len(rows),
    }


@router.post("/servers")
def add_server(req: McpServerReq):
    name = req.name.strip()
    if not name:
        raise HTTPException(400, "MCP 服务器名字不能为空")
    if req.transport not in ("stdio", "http"):
        raise HTTPException(400, "transport 只能是 stdio 或 http")
    if req.transport == "stdio":
        if not req.command.strip():
            raise HTTPException(400, "stdio 服务器必须提供 command")
        try:
            parts = shlex.split(req.command)
        except ValueError as exc:
            raise HTTPException(400, f"command 解析失败: {exc}")
        if not parts:
            raise HTTPException(400, "command 不能为空")
    else:
        if not req.url.startswith(("http://", "https://")):
            raise HTTPException(400, "http 服务器地址必须以 http:// 或 https:// 开头")

    rows = _load()
    rows[name] = {
        "transport": req.transport,
        "command": req.command.strip(),
        "url": req.url.strip(),
        "description": req.description.strip(),
        "enabled": req.enabled,
        "added_at": time.time(),
    }
    _save(rows)
    return {"name": name, **rows[name]}


class McpPatchReq(BaseModel):
    command: Optional[str] = None
    url: Optional[str] = None
    description: Optional[str] = None
    enabled: Optional[bool] = None


@router.post("/servers/{name}/patch")
def patch_server(name: str, req: McpPatchReq):
    rows = _load()
    if name not in rows:
        raise HTTPException(404, "MCP 服务器不存在")
    row = rows[name]
    for field in ("command", "url", "description"):
        value = getattr(req, field)
        if value is not None:
            row[field] = value.strip()
    if req.enabled is not None:
        row["enabled"] = bool(req.enabled)
    row["updated_at"] = time.time()
    _save(rows)
    return {"name": name, **row}


@router.delete("/servers/{name}")
def remove_server(name: str):
    rows = _load()
    if name not in rows:
        raise HTTPException(404, "MCP 服务器不存在")
    del rows[name]
    _save(rows)
    return {"ok": True}


@router.post("/servers/{name}/connect")
async def connect(name: str):
    """运行时连接：真生效（工具进连接池），不是只改配置。"""
    rows = _load()
    row = rows.get(name)
    if not row or not row.get("enabled", True):
        raise HTTPException(404, "MCP 服务器不存在或已停用")
    mgr = _manager()
    try:
        if row["transport"] == "stdio":
            parts = shlex.split(row["command"])
            ok = await mgr.connect_server(name=name, command=parts[0], args=parts[1:])
        else:
            ok = await mgr.connect_server(name=name, url=row["url"], transport="http")
    except Exception as exc:  # noqa: BLE001
        logger.warning("MCP 连接失败: %s", name, exc_info=True)
        raise HTTPException(400, f"连接失败: {exc}")
    if not ok:
        raise HTTPException(400, "连接失败（对端未响应或命令启动失败）")
    return {"name": name, "connected": True}


@router.post("/servers/{name}/disconnect")
async def disconnect(name: str):
    mgr = _manager()
    try:
        await mgr.disconnect_server(name)
    except Exception as exc:  # noqa: BLE001
        logger.warning("MCP 断开失败: %s", name, exc_info=True)
    return {"name": name, "connected": False}
