"""extensions.py — M3 扩展广场薄数据层（零副作用，异常一律优雅降级空表 + note）

5 个数据源，全部是**已有事实**（只读；不 activate 插件 / 不连 MCP / 不建 LLM 客户端）：

- plugins   = PluginManager.discover() 的 manifest（plugin.yaml 静态读取，不 import
  插件代码）+ get_enabled()（持久化 + 已激活并集）。能力面 = 静态扫插件入口
  `ctx.register_*` 调用（声明式，不执行）。
- tools     = get_tool_registry()._tools（V2 全表；**新进程空表是事实**——表由首个
  agent 回合 / MCP 热展开生成，路由如实给 note，不假装精确）。
- mcp       = 历史 config/mcp_servers.yml（只读兼容，不连接）∪ 插件注册的 MCP
  （McpServerRegistration），tool_count 取 ToolRegistry._mcp_registry（已展开才有的真值）。
- providers = provider_registry.list_profiles()（"import 即注册"是设计原语，不建客户端；
  可用性 = env_vars 至少一个非空，与 provider_base 语义一致）。
- dashboard = history 账本 JSONL（跨 user 目录, 近 24h 聚合）+ llm_latency.jsonl
  （24h / 10min 桶, 与 observability 同一份文件）。

路由挂在 api/routes/session_adapter.py 的 /api 前缀下：
  GET /api/extensions/{plugins,tools,mcp,providers,dashboard}
"""

from __future__ import annotations

import json
import os
import re
import statistics
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

_REPO_ROOT = Path(__file__).resolve().parents[1]

# ctx.register_* → 市场页能力面（6 可插拔面）
_FACET_MAP = {
    "tool": "tool",
    "mcp_server": "mcp",
    "skill_provider": "skill",
    "llm_provider": "llm",
    "memory_provider": "memory",
    "cli_command": "cli",
}
_REGISTER_RE = re.compile(r"ctx\.register_(\w+)")

_CHANNEL_MAP = {"bundled": "bundled", "user": "user", "entrypoint": "entry-point"}


def _scan_facets(location: str, entry: str) -> List[str]:
    """静态扫插件入口文件里声明的 register_* 面（不 exec 插件代码）。"""
    try:
        p = Path(location) / f"{entry}.py"
        text = p.read_text(encoding="utf-8")
    except OSError:
        return []
    facets = []
    for m in _REGISTER_RE.finditer(text):
        f = _FACET_MAP.get(m.group(1))
        if f and f not in facets:
            facets.append(f)
    return facets


def list_plugins() -> Dict[str, Any]:
    """插件市场（唯一来源 ~/.xiaolei/plugins/；bundled/entry-point 通道已退役）。"""
    try:
        from core.plugin_registry import get_plugin_manager
    except Exception as e:  # noqa: BLE001
        return {"plugins": [], "total": 0, "note": f"插件注册表不可用: {e}"}
    try:
        pm = get_plugin_manager()
        manifests = pm.discover()  # 缓存扫描, 不激活
        enabled = set(pm.get_enabled())
        rows: List[Dict[str, Any]] = []
        for name, m in sorted(manifests.items()):
            rows.append({
                "name": name,
                "description": m.description or "",
                "channel": _CHANNEL_MAP.get(m.source, "unknown"),
                "facets": _scan_facets(m.location, m.entry),
                "sandbox": bool(m.sandbox),
                "enabled": name in enabled,
                "version": m.version or "",
            })
        return {"plugins": rows, "total": len(rows)}
    except Exception as e:  # noqa: BLE001
        return {"plugins": [], "total": 0, "note": f"插件发现失败: {e}"}


def list_tools() -> Dict[str, Any]:
    """V2 工具全表（内置 + 已展开 MCP + 插件工具）。"""
    note = ""
    try:
        from core.multi_agent_v2.tools.tool_registry import (
            SERVER_BUILTIN,
            get_tool_registry,
        )

        reg = get_tool_registry()
        tools: Dict[str, Any] = reg._tools
        builtin_count = 0
        mcp_count = 0
        rows: List[Dict[str, Any]] = []
        for name, td in sorted(tools.items(), key=lambda kv: kv[0].lower()):
            is_builtin = td.server == SERVER_BUILTIN
            if is_builtin:
                builtin_count += 1
            elif td.server:
                mcp_count += 1
            props = (td.parameters or {}).get("properties") or {}
            rows.append({
                "name": name,
                "description": (td.description or "")[:300],
                "source": "builtin" if is_builtin else ("mcp" if td.server else "plugin"),
                "server": "" if is_builtin else (td.server or ""),
                "param_keys": list(props.keys()),
            })
        if not rows:
            note = "工具表将在首个 agent 回合 / MCP 热展开后生成（本进程尚未初始化 V2 工具注册）"
        return {
            "tools": rows,
            "builtin_count": builtin_count,
            "mcp_count": mcp_count,
            "note": note,
            "total": len(rows),
        }
    except Exception as e:  # noqa: BLE001
        return {"tools": [], "builtin_count": 0, "mcp_count": 0,
                "note": f"工具注册表不可用: {e}", "total": 0}


def list_mcp() -> Dict[str, Any]:
    """已配置的 MCP server（历史 yml 只读兼容 ∪ 插件注册；只读，不连接）。"""
    rows: Dict[str, Dict[str, Any]] = {}
    # 1) config/mcp_servers.yml — 历史文件（启动不读它）；现行唯一来源是
    #    ~/.xiaolei/plugins/<name>/ 插件，下面第 2 段会并入；
    #    env XIAOLEI_MCP_SERVERS_YML 可覆盖（测试 hermetic 指向 tmp 文件）
    yml: Dict[str, Any] = {}
    try:
        import yaml

        yml_path = os.environ.get("XIAOLEI_MCP_SERVERS_YML")
        p = Path(yml_path) if yml_path else _REPO_ROOT / "config" / "mcp_servers.yml"
        if p.exists():
            data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
            yml = data.get("servers") or {}
    except Exception:  # noqa: BLE001
        yml = {}
    for name, conf in (yml.items() if isinstance(yml, dict) else []):
        conf = conf or {}
        transport = "http" if conf.get("url") else "stdio"
        cmd = conf.get("command") or ""
        rows[str(name)] = {
            "name": str(name),
            "transport": transport,
            "command": " ".join([cmd] + list(conf.get("args") or [])) if cmd else "",
            "url": conf.get("url") or "",
            "description": conf.get("description") or "",
            "source": "config",
            "tool_count": None,
            "connected": None,
        }
    # 2026-12-06 P0: 网页端添加的用户态 MCP（~/.xiaolei/mcp_web_servers.json）
    try:
        web_path = os.environ.get("XIAOLEI_MCP_WEB_FILE") or os.path.join(
            os.path.expanduser("~/.xiaolei"), "mcp_web_servers.json"
        )
        if os.path.isfile(web_path):
            web_rows = json.loads(open(web_path, encoding="utf-8").read()) or {}
            for name, conf in (web_rows.items() if isinstance(web_rows, dict) else []):
                conf = conf or {}
                rows[str(name)] = {
                    "name": str(name),
                    "transport": "http" if conf.get("transport") == "http" else "stdio",
                    "command": conf.get("command") or "",
                    "url": conf.get("url") or "",
                    "description": conf.get("description") or "",
                    "source": "web" if conf.get("enabled", True) else "web-disabled",
                    "tool_count": None,
                    "connected": None,
                }
    except Exception:  # noqa: BLE001
        pass
    # 2) 本进程已注册的 MCP（插件激活后才有；tool_count 取 V2 已展开真值）
    note = ""
    try:
        from core.plugin_registry import get_plugin_manager

        pm = get_plugin_manager()
        for name, reg in pm.get_mcp_servers().items():
            r = rows.setdefault(name, {
                "name": name, "transport": reg.transport or "stdio",
                "command": "", "url": "", "description": "",
                "source": "plugin", "tool_count": None, "connected": None,
            })
            r["source"] = f"plugin:{reg.source_plugin}" if reg.source_plugin else "plugin"
            if reg.command:
                r["command"] = reg.command
            if reg.url:
                r["url"] = reg.url
                r["transport"] = "http"
    except Exception:  # noqa: BLE001
        pass
    try:
        from core.multi_agent_v2.tools.tool_registry import get_tool_registry

        counts = getattr(get_tool_registry(), "_mcp_registry", None) or {}
        for name, c in counts.items():
            if name in rows:
                rows[name]["tool_count"] = int(c)
    except Exception:  # noqa: BLE001
        pass
    out = sorted(rows.values(), key=lambda r: str(r["name"]).lower())
    return {"servers": out, "total": len(out), "note": note}


def list_providers() -> Dict[str, Any]:
    """LLM provider 档案（内置 + 插件桥接；可用性 = env 凭据在位）。"""
    try:
        from core.engine import provider_registry
        from core.engine.provider_base import ProviderProfile

        profiles = provider_registry.list_profiles()
    except Exception as e:  # noqa: BLE001
        return {"providers": [], "total": 0, "note": f"provider 注册表不可用: {e}"}
    rows: List[Dict[str, Any]] = []
    for p in profiles:
        envs: tuple = p.env_vars or ()
        available = any(os.environ.get(v) for v in envs) if envs else False
        rows.append({
            "name": p.name,
            "display_name": p.display_name or p.name,
            "available": available,
            "default_model": p.default_model or "",
            "model_keyword": p.model_keyword or "",
            "auth_type": getattr(p, "auth_type", "api_key") or "api_key",
            "supports_vision": bool(getattr(p, "supports_vision", False)),
            "force_non_stream": bool(getattr(p, "force_non_stream", False)),
            "model_passthrough": bool(getattr(p, "model_passthrough", False)),
        })
    return {"providers": rows, "total": len(rows)}


def dashboard(now: Optional[float] = None) -> Dict[str, Any]:
    """会话账本（近 24h）+ LLM 延迟曲线（24h / 10min 桶）+ 会话计数。"""
    out: Dict[str, Any] = {
        "sessions_today": 0,
        "sessions_total": 0,
        "tool_calls_24h": 0,
        "llm_calls_24h": {"ok": 0, "fail": 0},
        "latency_bars": [],
        "ts": time.time(),
    }
    try:
        from core.memory.conversation_ledger import HISTORY_ROOT

        now = now if now is not None else time.time()
        day_start = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        cutoff = now - 86_400
        total_ids: set = set()
        today_ids: set = set()
        tool_calls = 0
        for user_dir in (HISTORY_ROOT.iterdir() if HISTORY_ROOT.exists() else []):
            if not user_dir.is_dir():
                continue
            files = sorted(user_dir.glob("*.jsonl"))[-2:]  # 近两个月足够 24h
            for f in files:
                try:
                    lines = f.read_text(encoding="utf-8").splitlines()
                except OSError:
                    continue
                for raw in lines:
                    try:
                        d = json.loads(raw)
                    except (json.JSONDecodeError, ValueError):
                        continue
                    ts = _parse_ts(d.get("ts"))
                    if ts is None:
                        continue
                    total_ids.add(d.get("session_id"))
                    if ts >= day_start:
                        today_ids.add(d.get("session_id"))
                    if ts >= cutoff and d.get("role") == "tool":
                        tool_calls += 1
        out["sessions_today"] = len(today_ids)
        out["sessions_total"] = len(total_ids)  # 口径 = 近 2 个月账本文件内的去重会话数（前端 sub 文案已如实标注）
        out["tool_calls_24h"] = tool_calls
    except Exception as e:  # noqa: BLE001
        out["note"] = f"账本聚合失败: {e}"

    # LLM 延迟：24h / 10min 桶（同一份 llm_latency.jsonl，observability 同口径）
    try:
        from api.observability import _parse_ts as _lat_ts, latency_log_path

        p = latency_log_path()
        if p.exists():
            lines = p.read_text(encoding="utf-8").splitlines()[-5000:]
            buckets: Dict[int, Dict[str, Any]] = {}
            ok_n = fail_n = 0
            now = out.get("_now") or time.time()
            for raw in lines:
                try:
                    d = json.loads(raw)
                except (json.JSONDecodeError, ValueError):
                    continue
                ts = _lat_ts(d)
                if ts is None or now - ts > 86_400:
                    continue
                b = buckets.setdefault(int(ts // 600) * 600, {"ok": 0, "fail": 0, "lat": []})
                if d.get("outcome") == "ok":
                    b["ok"] += 1
                    ok_n += 1
                    try:
                        b["lat"].append(float(d.get("latency_s", 0.0)))
                    except (TypeError, ValueError):
                        pass
                else:
                    b["fail"] += 1
                    fail_n += 1
            out["llm_calls_24h"] = {"ok": ok_n, "fail": fail_n}
            bars = []
            for ts in sorted(buckets):
                b = buckets[ts]
                lat = b.pop("lat")
                bars.append({
                    "ts": ts,
                    "ok": b["ok"],
                    "fail": b["fail"],
                    "median_ms": round(statistics.median(lat) * 1000) if lat else 0,
                })
            out["latency_bars"] = bars
    except Exception as e:  # noqa: BLE001
        out.setdefault("note", f"延迟聚合失败: {e}")
    return out


def _parse_ts(raw: Any) -> Optional[float]:
    """ledger 的 ts = datetime.now().isoformat()（naive 本地时间）。"""
    if not isinstance(raw, str):
        return None
    try:
        return datetime.fromisoformat(raw).timestamp()
    except ValueError:
        return None


# orchestrate 结果块: <orchestration-results> 里每任务一段 <task id="X" state="Y">正文</task>
_ORCH_TASK_RE = re.compile(r'<task id="([^"]*)" state="([^"]*)">')
_ORCH_SUMMARY_MAX = 4000  # 节点详情展开上限（2026-10-24 由 200 提上来, 前端点节点看近全文; 截断带 …）
_ORCH_FULL_CAP = 50_000  # per-run 全文端点上限（账本行原样返回, 超此截断 + truncated_full 标）


def _parse_orch_edges(tool_args: str) -> List[Dict[str, str]]:
    """tool_args='tasks=c1;c2<-c1;c3<-c1' → 依赖边 [{from, to}]（to 依赖 from）。

    提取格式由 react_core._orchestrate_ledger_args 生成（每段 <id><-<deps…>）；
    缺 tool_args / 非 tasks= 前缀 / 截断残段 → 逐段容忍，解析不出的段跳过，
    全段不可解析才给空（前端按无边单列铺，不崩）。
    """
    if not tool_args or not tool_args.startswith("tasks="):
        return []
    edges: List[Dict[str, str]] = []
    seen: set = set()
    for part in tool_args[len("tasks="):].split(";"):
        part = part.strip()
        if not part:
            continue
        if "<-" in part:
            tid, deps_s = part.split("<-", 1)
            deps = [d.strip() for d in deps_s.split(",") if d.strip()]
        else:
            tid, deps = part, []
        tid = tid.strip()
        if not tid:
            continue
        for dep in deps:
            if dep and (dep, tid) not in seen:
                seen.add((dep, tid))
                edges.append({"from": dep, "to": tid})
    return edges


def _parse_orch_declared(tool_args: str) -> List[str]:
    """tool_args='tasks=A;B<-A' → 声明的 task id 列表 ['A','B']（保序去重）。

    2026-10-25 全链路复验缺口: 模型没传 deps（边不可考）时, 被编排门拦截
    未执行的 task（B 因 A 失败没排上）在账本里既无执行行也无边引用 →
    前端图里彻底不可见。声明集来自 tool_args 本身, 让前端能把
    "声明了但没执行"补位成幽灵节点。无 tool_args / 非 tasks= 前缀 → []。
    """
    if not tool_args or not tool_args.startswith("tasks="):
        return []
    out: List[str] = []
    seen: set = set()
    for part in tool_args[len("tasks="):].split(";"):
        part = part.strip()
        if not part:
            continue
        tid = part.split("<-", 1)[0].strip()
        if tid and tid not in seen:
            seen.add(tid)
            out.append(tid)
    return out


def _summarize_task_body(content: str, m: "re.Match") -> str:
    """<task> 开标签之后到下一个 <task 标签/结尾的正文 → 压空白，截到 _ORCH_SUMMARY_MAX。

    截断时尾部带 "…"（前端据末尾 "…" 判"已截断"文案；正文恰以省略号结尾的假阳性可接受）。
    """
    start = m.end()
    nxt = content.find("<task id=", start)
    body = content[start: nxt if nxt > start else len(content)]
    # 账本 content 是 dict 的 repr：正文里 \n 以两字符 "\n" 出现 → 一并清掉
    body = body.replace("\\n", " ").replace("\\t", " ")
    body = re.sub(r"\s+", " ", body).strip()
    if len(body) > _ORCH_SUMMARY_MAX:
        body = body[:_ORCH_SUMMARY_MAX].rstrip() + "…"
    return body


def list_orchestrate(limit: int = 3) -> Dict[str, Any]:
    """最近 N 次 orchestrate 的真实 DAG（账本 role=tool 且 tool=orchestrate 行重建）。

    账本 tool 行不带 tool_args → **边不可考**（edges=[]，前端按单列铺节点、
    只按 state 着色）；节点 = 结果块里的 `<task id=".." state="..">` 段。
    坏行/缺文件静默跳过；没有记录 → has_data=False（前端回退样例拓扑）。
    """
    out: Dict[str, Any] = {"has_data": False, "runs": [], "ts": time.time()}
    try:
        from core.memory.conversation_ledger import HISTORY_ROOT

        runs: List[Dict[str, Any]] = []
        for user_dir in (HISTORY_ROOT.iterdir() if HISTORY_ROOT.exists() else []):
            if not user_dir.is_dir():
                continue
            for f in sorted(user_dir.glob("*.jsonl"))[-2:]:  # 近两个月, 同 dashboard 口径
                try:
                    raws = f.read_text(encoding="utf-8").splitlines()
                except OSError:
                    continue
                for raw in raws:
                    if "orchestrate" not in raw:  # 廉价预筛, 大文件不整体 parse
                        continue
                    try:
                        d = json.loads(raw)
                    except (json.JSONDecodeError, ValueError):
                        continue
                    if d.get("role") != "tool" or d.get("tool") != "orchestrate":
                        continue
                    content = str(d.get("content") or "")
                    tasks = []
                    for m in _ORCH_TASK_RE.finditer(content):
                        tid, state = m.group(1), m.group(2)
                        # 原样保留 state（前端 unknown → waiting 兜底）; 未知值不猜
                        tasks.append({
                            "id": tid,
                            "state": state,
                            "summary": _summarize_task_body(content, m),
                        })
                    ta = str(d.get("tool_args") or "")
                    runs.append({
                        "ts": d.get("ts") or "",
                        "session_id": str(d.get("session_id") or ""),
                        "task": str(d.get("task") or "")[:200],
                        "success": bool(d.get("tool_success")),
                        "tasks": tasks,
                        # 2026-10-24: tool_args 落 depends_on 后真重建; 旧账本无 → []（前端单列铺）
                        "edges": _parse_orch_edges(ta),
                        "deps_known": bool(_parse_orch_edges(ta)),
                        # 2026-10-25: 声明集（tool_args tasks= 段 id）—— 补位"声明但未执行"
                        "declared": _parse_orch_declared(ta),
                    })
        runs.sort(key=lambda r: r["ts"], reverse=True)
        runs = runs[:limit]
        # 无结果块的失败行（参数校验失败等）没有 tasks → 保留 run 头, 前端显"0 节点"
        out["runs"] = runs
        out["has_data"] = bool(runs)
        if not runs:
            out["note"] = "账本里还没有 orchestrate 记录（跑过一次 /orchestrate 后此处即有真实 DAG）"
    except Exception as e:  # noqa: BLE001
        out["note"] = f"编排记录聚合失败: {e}"
    return out


def get_orchestrate_run(ts: str, session_id: str) -> Dict[str, Any]:
    """单次 orchestrate run 的账本行全文（节点详情「查看全文」端点, 2026-10-24）。

    run 唯一键 = (ts, session_id)（list_orchestrate 同两字段, 前端原样回传,
    无时间格式换算）。content = 账本行原样（保留 \\n, 含 <orchestration-results>
    全任务正文）, 超 _ORCH_FULL_CAP 截断 + truncated_full=True。
    未找到 → found=False + note（ts 不匹配 / session 不在近两个月账本窗口）。
    """
    out: Dict[str, Any] = {
        "found": False, "ts": ts, "session_id": session_id,
        "content": "", "truncated_full": False,
    }
    try:
        from core.memory.conversation_ledger import HISTORY_ROOT

        for user_dir in (HISTORY_ROOT.iterdir() if HISTORY_ROOT.exists() else []):
            if not user_dir.is_dir():
                continue
            for f in sorted(user_dir.glob("*.jsonl"))[-2:]:  # 同 list_orchestrate 窗口
                try:
                    raws = f.read_text(encoding="utf-8").splitlines()
                except OSError:
                    continue
                for raw in raws:
                    if "orchestrate" not in raw or ts not in raw:  # 廉价预筛
                        continue
                    try:
                        d = json.loads(raw)
                    except (json.JSONDecodeError, ValueError):
                        continue
                    if d.get("role") != "tool" or d.get("tool") != "orchestrate":
                        continue
                    if ts and d.get("ts") != ts:
                        continue
                    if session_id and str(d.get("session_id") or "") != session_id:
                        continue
                    content = str(d.get("content") or "")
                    out["found"] = True
                    out["content"] = content[:_ORCH_FULL_CAP]
                    out["truncated_full"] = len(content) > _ORCH_FULL_CAP
                    out["task"] = str(d.get("task") or "")[:200]
                    out["success"] = bool(d.get("tool_success"))
                    out["tool_args"] = str(d.get("tool_args") or "")
                    return out
        out["note"] = "账本里找不到该 run（ts/session_id 不匹配, 或账本文件已滚出近两月窗口）"
    except Exception as e:  # noqa: BLE001
        out["note"] = f"账本行读取失败: {e}"
    return out


def _ui_tool_steps_file(session_id: str):
    """UI 轻引擎会话步骤落盘文件 state_dir()/ui_tool_steps/{sid}.jsonl。

    轻引擎（web_app.engine）不写 core 账本 → /tool-steps 只能靠 live SSE；
    SSE 静默断连后 live 步骤全丢。session_adapter 在 tool_result 时把完成步
    追加到此文件，live 丢步后仍可按会话回放。state_dir 懒解析（同 ui_sessions）。
    """
    from core.paths import state_dir

    return state_dir() / "ui_tool_steps" / f"{session_id}.jsonl"


def _read_ui_tool_steps_rows(session_id: str) -> List[Dict[str, Any]]:
    """读 UI 会话步骤库（缺文件/坏行静默 → []）。行 = {tool, ok, args_digest, output_digest, ts}。"""
    rows: List[Dict[str, Any]] = []
    try:
        p = _ui_tool_steps_file(session_id)
        if not p.exists():
            return []
        for raw in p.read_text(encoding="utf-8").splitlines():
            raw = raw.strip()
            if not raw:
                continue
            try:
                d = json.loads(raw)
            except (json.JSONDecodeError, ValueError):
                continue
            if not isinstance(d, dict) or not d.get("tool"):
                continue
            ok = d.get("ok")
            rows.append({
                "tool": str(d.get("tool")),
                "ok": bool(ok) if ok is not None else None,
                "args_digest": str(d.get("args_digest") or "")[:120],
                "output_digest": str(d.get("output_digest") or "")[:200],
                "ts": d.get("ts") or "",
            })
    except Exception:  # noqa: BLE001
        return rows
    return rows


def list_tool_steps(session_id: str, limit: int = 200) -> List[Dict[str, Any]]:
    """单次会话的工具运行步骤（2026-10-25 任务#2 兜底）。

    两个来源（互斥, 取其一）：
    ① UI 轻引擎会话步库 state_dir()/ui_tool_steps/{sid}.jsonl（session_adapter
       在 tool_result 时落盘）—— 轻引擎不写 core 账本, 这是 UI 会话的权威步骤源;
       live SSE 断连丢步后仍可按会话回放。
    ② core 账本 role=tool 行按 session_id 过滤重建 —— 信任模式 run_unified
       零事件流 / 历史散目录（web_user/ui_e2e* 等）的回放。
    有 ① 用 ①（直接、无跨目录扫描）; 无 ① 才退 ②。
    字段: {tool, ok, args_digest, output_digest, ts}；保序 = 追加序（时间序）,
    超 limit 取最近 limit 条。无记录 / 坏行 / 缺文件 → 静默跳过（返回 []）。
    """
    cap = max(1, min(limit, 500))
    # ① UI 轻引擎会话步库（优先）
    store_rows = _read_ui_tool_steps_rows(session_id)
    if store_rows:
        return store_rows[-cap:]

    # ② core 账本 role=tool 行（信任模式 / 历史散目录）
    steps: List[Dict[str, Any]] = []
    try:
        from core.memory.conversation_ledger import HISTORY_ROOT

        for user_dir in (HISTORY_ROOT.iterdir() if HISTORY_ROOT.exists() else []):
            if not user_dir.is_dir():
                continue
            for f in sorted(user_dir.glob("*.jsonl"))[-2:]:  # 近两个月, 同 dashboard 口径
                try:
                    raws = f.read_text(encoding="utf-8").splitlines()
                except OSError:
                    continue
                for raw in raws:
                    if "tool" not in raw:  # 廉价预筛（与 list_orchestrate 同法）
                        continue
                    try:
                        d = json.loads(raw)
                    except (json.JSONDecodeError, ValueError):
                        continue
                    if d.get("role") != "tool" or str(d.get("session_id") or "") != session_id:
                        continue
                    ok = d.get("tool_success")
                    steps.append({
                        "tool": str(d.get("tool") or "?"),
                        "ok": bool(ok) if ok is not None else None,
                        "args_digest": str(d.get("tool_args") or "")[:120],
                        "output_digest": str(d.get("content") or "")[:200],
                        "ts": d.get("ts") or "",
                    })
    except Exception as e:  # noqa: BLE001
        print(f"[xlb] tool-steps 聚合失败: {e}", file=__import__("sys").stderr)
    return steps[-max(1, min(limit, 500)):]


# ── JS 编排运行快照（workflow_runs/, 2026-10-25 cc-haha 只读画布数据源）────────
def list_workflow_runs(limit: int = 5) -> Dict[str, Any]:
    """最近 N 次 JS 编排运行快照（state_dir()/workflow_runs/*.json, 新→旧）。

    快照 = js_workflow.persist_workflow_run 落的全量执行轨迹：agent_graph
    （nodes = Node 桥收集的真实 agent() 调用, edges = $dag 依赖边）+ script
    （agent 写的 JS 源码）+ phases + budget。UI 只读画布直接渲染 agent_graph,
    不解析 JS 文本。空目录 → has_data=False + note; 坏 json 静默跳过计入 note。
    """
    out: Dict[str, Any] = {"has_data": False, "runs": [], "note": ""}
    try:
        from core.paths import state_dir

        d = state_dir() / "workflow_runs"
        if not d.is_dir():
            out["note"] = "还没有 JS 编排运行（跑一次 /orchestrate ad-hoc 模式即生成快照）"
            return out
        files = [p for p in d.glob("*.json") if p.is_file()]
        # 文件名 {ts}_{safe_label}.json, 前缀 ts 数字即可排序（新→旧）
        files.sort(
            key=lambda p: int(p.name.split("_", 1)[0]) if p.name.split("_", 1)[0].isdigit() else 0,
            reverse=True,
        )
        cap = max(1, min(limit, 20))
        runs: List[Dict[str, Any]] = []
        bad = 0
        for p in files[:cap]:
            try:
                payload = json.loads(p.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                bad += 1
                continue
            if not isinstance(payload, dict) or "agent_graph" not in payload:
                bad += 1
                continue
            payload["path"] = str(p)
            runs.append(payload)
        out["runs"] = runs
        out["has_data"] = bool(runs)
        if bad:
            out["note"] = f"{bad} 份坏快照已静默跳过"
    except Exception as e:  # noqa: BLE001
        out["note"] = f"快照扫描失败: {e}"
    return out
