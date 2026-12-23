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
        from api.observability import _parse_ts as _lat_ts
        from api.observability import latency_log_path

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
            row = {
                "tool": str(d.get("tool")),
                "ok": bool(ok) if ok is not None else None,
                "args_digest": str(d.get("args_digest") or "")[:120],
                "output_digest": str(d.get("output_digest") or "")[:200],
                "ts": d.get("ts") or "",
            }
            # 2026-10-26 耗时增强（additive）: started_ts/duration_ms 仅新行有, 旧行缺键不炸
            if d.get("started_ts") is not None:
                row["started_ts"] = d.get("started_ts")
            if d.get("duration_ms") is not None:
                row["duration_ms"] = d.get("duration_ms")
            rows.append(row)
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
    字段: {tool, ok, args_digest, output_digest, ts} + 可选 {started_ts, duration_ms}
    （2026-10-26 耗时增强, 仅①的新行有; ②ledger 回放行另带可选 ts_epoch 秒级定位）；
    保序 = 追加序（时间序）, 超 limit 取最近 limit 条。无记录 / 坏行 / 缺文件 → 静默跳过（返回 []）。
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
                    _ts = d.get("ts") or ""
                    step = {
                        "tool": str(d.get("tool") or "?"),
                        "ok": bool(ok) if ok is not None else None,
                        "args_digest": str(d.get("tool_args") or "")[:120],
                        "output_digest": str(d.get("content") or "")[:200],
                        "ts": _ts,  # 保持原始 ISO 字符串（秒级本地时间, 旧消费方无感）
                    }
                    # 2026-10-26 additive: 可选 ts_epoch（秒级近似定位; 解析失败则整键不带）
                    if isinstance(_ts, str) and _ts:
                        try:
                            step["ts_epoch"] = datetime.fromisoformat(_ts).timestamp()
                        except ValueError:
                            pass
                    steps.append(step)
    except Exception as e:  # noqa: BLE001
        print(f"[xlb] tool-steps 聚合失败: {e}", file=__import__("sys").stderr)
    return steps[-max(1, min(limit, 500)):]


# ── JS 编排运行快照（workflow_runs/, 2026-10-25 cc-haha 只读画布数据源）────────
def list_workflow_runs(limit: int = 5, bot: str = "") -> Dict[str, Any]:
    """JS 编排运行快照（B1 2026-10-30: 按 bot 工作区子目录读取）。

    bot="" → 扫全部 bot 子目录（含平铺存量文件迁移后的小雷桶），新→旧混合排序；
    bot=<name> → 只读该 bot 的目录。
    每条 payload 带 bot + path 字段（壳侧 WfView 分桶渲染）。

    快照 = js_workflow.persist_workflow_run 落的全量执行轨迹：agent_graph
    （nodes = Node 桥收集的真实 agent() 调用, edges = $dag 依赖边）+ script
    （agent 写的 JS 源码）+ phases + budget。UI 只读画布直接渲染 agent_graph,
    不解析 JS 文本。空目录 → has_data=False + note; 坏 json 静默跳过计入 note。
    """
    out: Dict[str, Any] = {"has_data": False, "runs": [], "note": "", "bot": bot}
    try:
        from core.multi_agent_v2.workflow.js_workflow import (
            _migrate_flat_snapshots,
            _safe_bot_key,
        )
        from core.paths import state_dir

        # 先做存量平铺迁移（幂等，无平铺文件时快速返回）
        try:
            _migrate_flat_snapshots()
        except Exception:  # noqa: BLE001
            pass

        base = state_dir() / "workflow_runs"
        if not base.is_dir():
            out["note"] = "还没有 JS 编排运行（跑一次 /orchestrate ad-hoc 模式即生成快照）"
            return out

        if bot:
            # 指定 bot 子目录
            d = base / _safe_bot_key(bot)
            scan_dirs = [d] if d.is_dir() else []
        else:
            # 扫所有子目录（含迁移后的 小雷/）
            scan_dirs = [p for p in base.iterdir() if p.is_dir()]

        cap = max(1, min(limit, 20))
        all_payloads: List[Dict[str, Any]] = []
        bad = 0
        for d in scan_dirs:
            for p in d.glob("*.json"):
                if not p.is_file():
                    continue
                try:
                    payload = json.loads(p.read_text(encoding="utf-8"))
                except Exception:  # noqa: BLE001
                    bad += 1
                    continue
                if not isinstance(payload, dict) or "agent_graph" not in payload:
                    bad += 1
                    continue
                # B1: payload 里的 bot 字段（旧快照无 bot 键 → 小雷）
                effective_bot = payload.get("bot", "") or "小雷"
                payload["bot"] = effective_bot
                payload["path"] = str(p)
                all_payloads.append(payload)

        # 新→旧排序（ts 降序；同 ts 看路径作二次键）
        all_payloads.sort(
            key=lambda x: (x.get("ts", 0), x.get("path", "")),
            reverse=True,
        )
        runs = all_payloads[:cap]
        out["runs"] = runs
        out["has_data"] = bool(runs)
        if bad:
            out["note"] = f"{bad} 份坏快照已静默跳过"
    except Exception as e:  # noqa: BLE001
        out["note"] = f"快照扫描失败: {e}"
    return out


# ── DAG 协作状态机实时视图（2026-11-18, 第三期看板数据源）────────────────────
def dag_state_view() -> Dict[str, Any]:
    """DAG 协作状态机当前内部态（只读；实时优先, 磁盘快照兜底）。

    两级数据源:
      1. 本进程活动状态机（get_dag_state_machine）—— API 服务里 /orchestrate 与
         JS 编排同进程, 跑起来时这里就是**实时**内部态（含仲裁台账/预算视图/QUEUED）;
      2. 磁盘最新 dag_sm.json —— 进程重启后/未在跑时读最近一次落盘快照（静态）。

    source 字段如实标注 "live" / "snapshot", 不假装实时。
    门控 XIAOLEI_DAG_STATE_MACHINE 关时没有活动机 → 回落快照; 两者都无 → has_data=False。
    """
    out: Dict[str, Any] = {
        "has_data": False, "source": "", "note": "",
        "states": {}, "roles": {}, "ready": [], "queued": [],
        "tickets": {}, "arbitrations": {}, "budget_view": {},
        "transition_count": 0, "is_terminal": False, "run_id": "",
    }
    try:
        from core.multi_agent_v2.orchestration import state_machine as sm

        live = sm.get_dag_state_machine()
        if live is not None:
            out.update({
                "has_data": True, "source": "live",
                "states": live.states(), "roles": live.roles(),
                "ready": live.ready_nodes(), "queued": live.queued_nodes(),
                "tickets": live.tickets(), "arbitrations": live.arbitrations(),
                "budget_view": live.budget_view(),
                "transition_count": live.transition_count(),
                "is_terminal": live.is_terminal(),
                "dag": {
                    "nodes": list(live._nodes),
                    "up": {k: list(v) for k, v in live._up.items()},
                    "down": {k: list(v) for k, v in live._down.items()},
                },
            })
            try:
                from core.multi_agent_v2.orchestration import exec_context as _ec
                out["run_id"] = _ec.current_run_id() or ""
            except Exception:  # noqa: BLE001
                pass
            return out

        snap = _latest_dag_sm_snapshot()
        if snap is None:
            out["note"] = ("本进程没有活动状态机, 也没有历史快照"
                           "（跑一次 /orchestrate 并开 XIAOLEI_DAG_SM_SNAPSHOT=1 即生成）")
            return out

        obj = sm.DAGStateMachine.from_dict(snap["data"])
        out.update({
            "has_data": True, "source": "snapshot", "run_id": snap["run_id"],
            "states": obj.states(), "roles": obj.roles(),
            "ready": obj.ready_nodes(), "queued": obj.queued_nodes(),
            "tickets": obj.tickets(), "arbitrations": obj.arbitrations(),
            "budget_view": obj.budget_view(),
            "transition_count": obj.transition_count(),
            "is_terminal": obj.is_terminal(),
            "dag": snap["data"].get("dag", {}),
        })
        out["note"] = f"静态快照（落盘于 {snap['mtime']}）, 非实时"
    except Exception as e:  # noqa: BLE001
        out["note"] = f"状态机视图取数失败: {e}"
    return out


# ── DAG 状态机 WebSocket 订阅（2026-11-18, Phase 2）──────────────────────
def dag_ws_subscribe(callback) -> None:
    """把 async 回调挂到状态机广播器，收到 DAGEvent 后推前端。

    供 WebSocket 端点调用；钩子默认关（XIAOLEI_DAG_STATE_MACHINE=1 才广播）。
    """
    from core.multi_agent_v2.orchestration.state_machine import broadcaster

    broadcaster.subscribe(callback)


def dag_ws_unsubscribe(callback) -> None:
    """撤销 dag_ws_subscribe 注册的回调（WebSocket 断连时调用）。"""
    from core.multi_agent_v2.orchestration.state_machine import broadcaster

    broadcaster.unsubscribe(callback)


def get_dag_state_snapshot() -> Dict[str, Any]:
    """DAG 状态机当前快照，供 WebSocket 首连推送全量。

    复用 dag_state_view() 逻辑（live 优先, 磁盘快照兜底），与侧栏看板同源。
    """
    return dag_state_view()


def _latest_dag_sm_snapshot() -> Optional[Dict[str, Any]]:
    """扫快照搜索目录（union, override 优先, 见 state_machine_snapshot.
    snapshot_search_dirs）里的 */dag_sm.json, 取 mtime 最新的一份。无/全坏 → None。"""
    try:
        from core.multi_agent_v2.orchestration.state_machine_snapshot import (
            snapshot_search_dirs,
        )

        seen: set = set()
        best: Optional[Dict[str, Any]] = None
        for base in snapshot_search_dirs():
            if not base.is_dir():
                continue
            for p in base.glob("*/dag_sm.json"):
                if p.parent.name in seen:
                    continue
                try:
                    data = json.loads(p.read_text(encoding="utf-8"))
                    if not isinstance(data, dict) or int(data.get("version", 0) or 0) != 1:
                        continue
                    mt = datetime.fromtimestamp(p.stat().st_mtime).isoformat(timespec="seconds")
                except Exception:  # noqa: BLE001
                    continue
                seen.add(p.parent.name)
                cand = {"run_id": p.parent.name, "mtime": mt,
                        "mtime_epoch": p.stat().st_mtime, "data": data}
                if best is None or cand["mtime_epoch"] > best["mtime_epoch"]:
                    best = cand
        return best
    except Exception:  # noqa: BLE001
        return None


# ── DAG 状态机快照列表 / 按 runId 查询（2026-11-19, T1: 独立 HTML 监控页后端）─
def list_dag_sm_snapshots() -> Dict[str, Any]:
    """列出所有历史 DAG 状态机快照（run_id 列表 + mtime），新→旧排序。

    供独立监控网页「历史运行」下拉使用；不依赖本进程活动状态机。
    搜索目录走 snapshot_search_dirs() union（override 空目录时回退默认目录,
    2026-12-06 修复）；同 run_id 两侧都有时 override 优先。
    """
    try:
        from core.multi_agent_v2.orchestration.state_machine_snapshot import (
            snapshot_search_dirs,
        )

        bases = [b for b in snapshot_search_dirs() if b.is_dir()]
        if not bases:
            return {"has_data": False, "snapshots": [],
                    "note": "还没有 DAG 状态机快照（跑一次 /orchestrate 并开启 XIAOLEI_DAG_SM_SNAPSHOT=1 即生成）"}
        snaps: List[Dict[str, Any]] = []
        seen: set = set()
        for base in bases:
            for p in base.glob("*/dag_sm.json"):
                if p.parent.name in seen:
                    continue
                try:
                    data = json.loads(p.read_text(encoding="utf-8"))
                    if not isinstance(data, dict) or int(data.get("version", 0) or 0) != 1:
                        continue
                    mt = datetime.fromtimestamp(p.stat().st_mtime).isoformat(timespec="seconds")
                except Exception:  # noqa: BLE001
                    continue
                seen.add(p.parent.name)
                snaps.append({
                    "run_id": p.parent.name,
                    "mtime": mt,
                    "mtime_epoch": p.stat().st_mtime,
                })
        snaps.sort(key=lambda x: x["mtime_epoch"], reverse=True)
        note = ""
        if len(bases) > 1:
            note = "XIAOLEI_DAG_SNAPSHOTS_DIR 覆盖目录为空, 已 union 默认目录"
        return {"has_data": bool(snaps), "snapshots": snaps, "note": note}
    except Exception as e:  # noqa: BLE001
        return {"has_data": False, "snapshots": [], "note": f"快照列表读取失败: {e}"}


def get_dag_sm_snapshot(run_id: str) -> Optional[Dict[str, Any]]:
    """按 runId 获取特定 DAG 状态机快照（磁盘读取，不依赖本进程活动机）。

    返回 {"run_id", "mtime", "data"}；不存在/损坏 → None。
    搜索目录走 snapshot_search_dirs() union（override 空目录时回退默认目录,
    2026-12-06 修复）。
    """
    try:
        from core.multi_agent_v2.orchestration.state_machine_snapshot import (
            find_snapshot,
        )

        p = find_snapshot(str(run_id))
        if p is None or not p.exists():
            return None
        data = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or int(data.get("version", 0) or 0) != 1:
            return None
        mt = datetime.fromtimestamp(p.stat().st_mtime).isoformat(timespec="seconds")
        return {"run_id": str(run_id), "mtime": mt, "data": data}
    except Exception:  # noqa: BLE001
        return None


def bot_context(user_id: str = "default_user") -> Dict[str, Any]:
    """bot 面板「详情」三项（系统提示词 / 技能 / 记忆）的真实数据摘要。

    2026-11-24: 替换前端「暂未开放 / 后端未接」占位——这三项后端早有数据源，
    只是没接出来。只读、零副作用、异常逐项降级（单项坏了不影响其它项）。

    - system_prompt: prompts/system/base.txt 的大小/行数/存在性（不回全文，避免体积与泄露）
    - skills: list_plugins() 里 facets 含 skill 的插件数 + 名字
    - memory: user_profile facts/preferences 计数 + 最近几条摘要（截断）
    """
    # ① 系统提示词
    sp: Dict[str, Any] = {"available": False, "chars": 0, "lines": 0, "path": ""}
    try:
        p = _REPO_ROOT / "prompts" / "system" / "base.txt"
        if p.exists():
            text = p.read_text(encoding="utf-8")
            sp = {"available": True, "chars": len(text), "lines": len(text.splitlines()),
                  "path": "prompts/system/base.txt"}
    except Exception as e:  # noqa: BLE001
        sp = {"available": False, "note": f"读取失败: {type(e).__name__}"}

    # ② 技能（插件市场里声明 register_skill_provider 的）
    skills: Dict[str, Any] = {"total": 0, "names": []}
    try:
        plugins = list_plugins().get("plugins", []) or []
        skill_rows = [p for p in plugins if "skill" in (p.get("facets") or [])]
        skills = {"total": len(skill_rows),
                  "names": [str(p.get("name", ""))[:60] for p in skill_rows[:8]]}
    except Exception as e:  # noqa: BLE001
        skills = {"total": 0, "note": f"扫描失败: {type(e).__name__}"}

    # ③ 记忆（用户画像 facts/preferences）
    memory: Dict[str, Any] = {"facts": 0, "preferences": 0, "recent": []}
    try:
        from core.memory.user_profile import get_user_profile

        up = get_user_profile(user_id or "default_user")
        data = getattr(up, "_data", None)
        facts = (data or {}).get("facts") if isinstance(data, dict) else getattr(up, "facts", [])
        prefs = (data or {}).get("preferences") if isinstance(data, dict) else getattr(up, "preferences", [])
        facts, prefs = facts or [], prefs or []

        def _digest(x: Any) -> str:
            # facts/preferences 条目是 dict（{'content': ..., 'category': ...}），
            # 取 content 给人看，避免把 Python dict 原文塞进 UI。
            if isinstance(x, dict):
                return str(x.get("content") or x.get("text") or "")[:90]
            return str(x)[:90]

        recent = [_digest(x) for x in (list(facts) + list(prefs))[-5:]]
        recent = [r for r in recent if r]
        memory = {"facts": len(facts), "preferences": len(prefs), "recent": recent}
    except Exception as e:  # noqa: BLE001
        memory = {"facts": 0, "preferences": 0, "note": f"读取失败: {type(e).__name__}"}

    return {"system_prompt": sp, "skills": skills, "memory": memory}