"""标准 Session 状态机 + SQLite 持久化层 — 借鉴 hermes-agent 三层设计 (gateway/session_state.py + session_lifecycle.py + session_persistence.py)。

设计核心 (对照 hermes-agent)：
  - TurnState        : 单回合状态，每回合清 (agent/started_ts/lease)
  - ConversationState: 跨回合状态，会话边界清 (model_override/reasoning_override/service_tier)
  - PersistentState  : 独立生命周期，永不整体清 (approvals/run_generation)

持久化：SQLite 主库 (StandardSessionDB, 单写者 registry 参考 acquire())，
  + index.json 文件式 (legacy 镜像，对齐现有 session_manager.py 的目录结构)。
本层为"增强补丁"，不改动现有 session_manager.py 的方法契约 (create_session/
  record_round/record_artifact/finalize_session)，只在旁边提供标准状态机供比对。

────────────────────────────────────────────────────────────────────────────
记忆收敛：SQLite `messages` 写已停（C9, 2026-11-17）— 降级为老会话兜底 + 网桥专属源
────────────────────────────────────────────────────────────────────────────
会话的单一真相源是 JSONL 账本 `core/memory/conversation_ledger.py`
（append-only、全量保真 C1、按会话可整段还原）。演进到 C9 为止：

  - **读口已全翻 JSONL-first**：/switch (session_handler, C2)、-c 续接
    (task_continuation, C3)、ReAct 记忆注入 (C4)、五个 agent 流水读口
    （orchestrator 机械交代 / agent_peek / subagent_view / read_agent_history /
    export_from_store, C8）—— 都先读账本，**零账本条目的老会话**才落 SQLite
    兜底（老会话行为不变）。
  - **C9 停写（本文件语义翻转点）**：agent 流水的 `messages` 写缝全部拆除——
    react_core._sqlite_log_message 变 C9 墓碑（no-op）、chat_handler 短路问答
    只写账本、spawn M10 full_result 行退役（全文转 ~/.xiaolei/truncated/ 内容
    寻址存档 + 账本指针行）。agent 会话从此不再写 messages 表。
  - **`sessions` 元数据表（upsert）保留**：/switch 列表、子代理 focus、最近
    会话等仍读它；C9 不动元数据面。
  - **API 未删**：`safe_record_message` / `record_message` / `get_messages` 照旧
    可用 —— ① 兜底读口（C8）靠 `get_messages`；② web 桥 `ui_session_bridge`
    （56 处 `record_message`）仍是 messages 表的**唯一**写入方：web 会话流水
    尚未进账本，停它的写会让 web 会话在 /switch 消失，留后续波迁移后再停。
  - 老会话（C1 前只有 SQLite、没有账本）读口走「账本零条目 → SQLite 兜底」
    即可自洽；scripts/backfill_ledger_from_db.py 已于 C10 退役（不再回灌）。

────────────────────────────────────────────────────────────────────────────
记忆收敛 C10：SQLite 写全停（C10, 2026-11-18）— 本层降级为 web 桥 + 老会话兼容读面
────────────────────────────────────────────────────────────────────────────
  - **`sessions` upsert 停写（C10 语义翻转点）**：agent 流水不再写 sessions 表——
    react_core `_register_session_row`（主代理 running 登记 + 陈旧回收）变 C10 墓碑、
    spawn 五个 M7 块（子代理 running/终态 ×5）与 cancel_registry M9 终态回写退役。
  - **sessions-JSON 壳停写 + bootstrap 退役（C10）**：react_core `_save_history`
    no-op、`_load_session_history` 变 C10 墓碑（跨回合回放走 C4 账本侧注入
    `restore_session`）；壳文件只留作老会话兼容读口。
  - **`sessions` / `messages` 表保留**（仅数据面）：给 web 桥（`ui_session_bridge`
    仍是唯一写入方）和老会话兼容读口（/switch / -c 兜底）。
  - **API 未删**：`safe_record_message` / `record_message` / `get_messages` /
    `upsert` / `reclaim_stale_running` 照旧可用（回滚与 web 桥依赖）。
  - `StandardSessionDB` 本体退役留后续波（本层当前只作 web 桥 + 兼容读面）。
"""

import json
import logging
import os
import re
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

# ── 持久化路径 ────────────────────────────────────────────────────────────────
_PRODUCTION_DB_PATH = os.path.expanduser("~/.xiaolei/session_standard.db")
SESSION_DB_PATH = _PRODUCTION_DB_PATH
SESSION_ROOT = Path(os.path.expanduser("~/.xiaolei/sessions"))


def default_db_path() -> str:
    """默认会话库路径 — 测试沙盒下走 `XIAOLEI_STATE_DIR`, 生产下才是 `~/.xiaolei`。

    为什么要有这个函数 (2026-10-19): 之前默认路径就是 import 期求值的常量
    `SESSION_DB_PATH`(= `~/.xiaolei/session_standard.db`), 而 `tests/conftest.py`
    的"禁止写生产目录"保护只替换 `builtins.open` —— **sqlite3 的写走 C 层, 完全
    绕得过去**。实测: 每跑一轮 `scripts/run_tests.sh`, 生产库就多 ~29 条会话行 +
    ~160 条消息 (react_core 的 running 登记 / record_message), 用户翻会话列表时
    看到一堆测试残渣。

    规则 (故意收得很窄, 不动生产行为):
      - 常量被显式改过 (测试常用 `monkeypatch.setattr(sdb, "SESSION_DB_PATH", tmp)`)
        → 尊重那个路径, 本函数不管
      - `XIAOLEI_TEST_MODE=1` (conftest 每个测试都设) → 用 `XIAOLEI_STATE_DIR`
        沙盒里的库
      - 其余情况 → 原样返回 `SESSION_DB_PATH` (真实运行路径逐字不变)
    """
    if SESSION_DB_PATH != _PRODUCTION_DB_PATH:
        return SESSION_DB_PATH                     # 显式改过 → 尊重
    if os.environ.get("XIAOLEI_TEST_MODE", "") == "1":
        state = os.environ.get("XIAOLEI_STATE_DIR", "").strip()
        if state:
            return os.path.join(state, "session_standard.db")
    return SESSION_DB_PATH


def project_scope_on() -> bool:
    """会话按项目隔离开关（2026-12-20）。0/off/false/no = 回滚到旧全局行为。"""
    raw = os.environ.get("XIAOLEI_SESSION_PROJECT_SCOPE", "1")
    return raw.strip().lower() not in ("0", "off", "false", "no")


# ── 生命周期状态（对齐 hermes classify_session_status + session_lifecycle）──
SESSION_STATUS_COMPLETE = "complete"
SESSION_STATUS_INTERRUPTED = "interrupted"
SESSION_STATUS_ERROR = "error"
SESSION_STATUS_EMPTY = "empty"
STATUS_PENDING = "running"  # 副本现有 running，保留兼容


def writes_production_db_in_test(db_path: Optional[str] = None) -> bool:
    """这个库路径在当前环境下是否 = **生产库** 且正跑测试 (自动写操作的熔断闸)。

    为什么需要 (2026-10-19 事故): `tests/conftest.py` 的"禁止写生产目录"保护是
    替换 `builtins.open` 实现的, 而 **sqlite3 的写走的是 C 层, 根本不经过它** ——
    所以"测试里顺手做的自动写"能安安静静改掉生产库。实测: react_core 启动时
    顺手回收陈旧 running, 跑完一轮测试后生产库有 371 行被从 running 改成
    interrupted。

    结论: 凡是**自动发生**的写 (启动回收、后台回写...), 都必须先问一句这里;
    用户显式敲的命令 (`/switch --prune`) 走同一个闸, 但测试里用的都是 tmp 库,
    所以照常能跑。
    """
    try:
        prod = Path(SESSION_DB_PATH).expanduser().resolve()
        mine = Path(db_path or SESSION_DB_PATH).expanduser().resolve()
    except (OSError, ValueError):
        return False
    if prod != mine:
        return False
    return os.environ.get("XIAOLEI_TEST_MODE", "") == "1"


def _new_session_id(now: Optional[datetime] = None) -> str:
    """会话 ID 生成：时间戳 + uuid 片段 (对齐 gateway/session_lifecycle.py._new_session_id)。"""
    import uuid
    now = now or datetime.now()
    return f"{now.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}"


def _slug(text: str, max_len: int = 30) -> str:
    safe = re.sub(r"[^\w\u4e00-\u9fff]+", "_", text.strip())[:max_len]
    return safe.strip("_") or "session"


def _json_dict(text: Any) -> Dict[str, Any]:
    """把 JSON 文本列解成 dict；坏值/非 dict 一律 {}（读侧不因一行坏数据崩）。"""
    if isinstance(text, dict):
        return dict(text)
    if not text:
        return {}
    try:
        val = json.loads(text)
    except (ValueError, TypeError):
        return {}
    return val if isinstance(val, dict) else {}


# ── 三层状态机 (dataclass, 对齐 gateway/session_state.py) ────────────────────
@dataclass
class TurnState:
    """单回合状态。结束回合时 clear()，但不触碰 persistent 字段。"""
    agent: Any = None          # 正在运行的 agent (None = idle)
    started_ts: float = 0.0    # 0.0 = 未运行
    lease: Any = None          # 跨进程 active-session 槽位租约
    busy_ack_ts: float = 0.0   # debounce；0.0 = 从未确认

    def clear(self) -> None:
        self.agent = self.lease = None
        self.started_ts = self.busy_ack_ts = 0.0


@dataclass
class ConversationState:
    """跨回合状态。会话边界 (/new, /resume, auto-reset) 时 clear()。"""
    model_override: Optional[Dict[str, Any]] = None      # /model 每会话覆盖
    reasoning_override: Optional[Dict[str, Any]] = None  # /reasoning 覆盖
    service_tier_override: Any = None                    # /fast priority
    last_resolved_model: str = ""
    queued_events: List[Any] = field(default_factory=list)
    ephemeral_pin: Optional[Any] = None

    def clear(self) -> None:
        """重置所有字段为默认，新字段自动被清。"""
        self.__dict__.update(ConversationState().__dict__)


@dataclass
class PersistentState:
    """独立生命周期状态：不被回合/边界整体清 (对齐 hermes PersistentState)。"""
    approvals: Optional[Dict[str, Any]] = None
    update_prompt_pending: bool = False
    run_generation: int = 0        # 单调递增，永不置0 (stale-run 检测依赖)
    native_image_paths: List[str] = field(default_factory=list)


# ── 单写者 registry (对齐 gateway/session_persistence.acquire) ────────────────
_registry: Dict[str, sqlite3.Connection] = {}
_registry_lock = threading.Lock()


def acquire(db_path: str) -> sqlite3.Connection:
    """进程级单写者 registry：同一路径只开一个连接 (对齐 hermes acquire())。"""
    with _registry_lock:
        conn = _registry.get(db_path)
        if conn is None:
            conn = sqlite3.connect(db_path, check_same_thread=False)
            # 2026-10-27: 并发写等待而不是立刻 "database is locked" ——
            # run_state 每轮会 patch_meta 一次, 与网页端/另一终端并发概率上升。
            try:
                conn.execute("PRAGMA busy_timeout=5000")
            except Exception:
                pass
            conn.execute("""CREATE TABLE IF NOT EXISTS sessions (
                id TEXT PRIMARY KEY,
                parent_id TEXT,
                status TEXT,
                lifecycle_flags TEXT,   -- JSON: {end, reopen, archive, pin, hide, read}
                model_config TEXT,      -- JSON (对齐 hermes model_config)
                created_at TEXT,
                updated_at TEXT,
                meta_json TEXT
            )""")
            # 消息表（对齐 Hermes messages 表结构）
            conn.execute("""CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                seq INTEGER NOT NULL,
                role TEXT NOT NULL CHECK(role IN ('system', 'user', 'assistant', 'tool')),
                content TEXT,
                tool_data TEXT,         -- JSON: tool_call_id/name/success/args/result
                created_at TEXT,
                model TEXT,             -- 生成此消息的模型
                input_tokens INTEGER NOT NULL DEFAULT 0,  -- 该消息输入 token (计量)
                output_tokens INTEGER NOT NULL DEFAULT 0,  -- 该消息输出 token (计量)
                metadata TEXT           -- 其他扩展字段
            )""")
            # 迁移: 旧库可能缺 token 列 (CREATE TABLE IF NOT EXISTS 对已存在的表是 no-op)
            for _col in ("input_tokens", "output_tokens"):
                try:
                    conn.execute(f"ALTER TABLE messages ADD COLUMN {_col} INTEGER NOT NULL DEFAULT 0")
                except sqlite3.OperationalError:
                    pass  # 列已存在
            # FTS5 全文检索索引
            conn.execute("""CREATE VIRTUAL TABLE IF NOT EXISTS fts_messages USING fts5(
                role, content,
                content='messages',
                content_rowid='id',
                tokenize='trigram'
            )""")
            # 触发器：INSERT 时同步到 FTS
            conn.execute("""CREATE TRIGGER IF NOT EXISTS messages_ai AFTER INSERT ON messages
                BEGIN
                    INSERT INTO fts_messages(rowid, role, content) VALUES (new.id, new.role, new.content);
                END;""")
            # 触发器：DELETE 时移除 FTS 索引
            conn.execute("""CREATE TRIGGER IF NOT EXISTS messages_ad AFTER DELETE ON messages
                BEGIN
                    DELETE FROM fts_messages WHERE rowid = old.id;
                END;""")
            # 迁移: compaction 记录表 (P3-遗留3: tail_start_id 锚点)
            conn.execute("""CREATE TABLE IF NOT EXISTS compactions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                react_depth INTEGER NOT NULL,
                summary TEXT NOT NULL,
                tail_start INTEGER NOT NULL,   -- 压缩时的 tool_results 长度, 锚点
                created_at TEXT NOT NULL
            )""")
            # 迁移: 旧库可能缺索引
            try:
                conn.execute("""CREATE INDEX IF NOT EXISTS idx_compactions_session
                                ON compactions(session_id)""")
            except sqlite3.OperationalError:
                pass
            # P0-7 (2026-11-30 ARC14 取证): 逐轮思考记录表。
            # messages 表 C9 已停写 (no-op 缝), 且 role 有 CHECK 约束 (4 值),
            # 思考记录单独建表: 不进 messages FTS/UI 会话流, 只做事后取证。
            # content 列存 <thinking>…</thinking> 包裹的原文。
            conn.execute("""CREATE TABLE IF NOT EXISTS thinking (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                round INTEGER,
                model TEXT,
                content TEXT NOT NULL,
                created_at TEXT NOT NULL
            )""")
            try:
                conn.execute("""CREATE INDEX IF NOT EXISTS idx_thinking_session
                                ON thinking(session_id, round)""")
            except sqlite3.OperationalError:
                pass
            conn.commit()
            _registry[db_path] = conn
        return conn


# ── SQLite 持久化主库 ────────────────────────────────────────────────────────
class StandardSessionDB:
    """标准 Session SQLite 主库：upsert/inherit/lifecycle flags/list/count/delete。

    为不破坏现有 session_manager.py，本类只做"标准化增强"，不接管它的文件式路径。
    """

    def __init__(self, db_path: Optional[str] = None):
        self.db_path = db_path or default_db_path()
        self._conn = acquire(self.db_path)
        self._conn.row_factory = sqlite3.Row  # 按列名访问（生命周期的 _row 依赖）

    def upsert(
        self,
        sid: str,
        status: str = SESSION_STATUS_INTERRUPTED,
        parent_id: Optional[str] = None,
        lifecycle_flags: Optional[Dict[str, Any]] = None,
        model_config: Optional[Dict[str, Any]] = None,
        meta: Optional[Dict[str, Any]] = None,
        *,
        created_at: Optional[str] = None,
        updated_at: Optional[str] = None,
    ) -> None:
        """插入/更新一条会话行。

        created_at / updated_at (2026-10-26): 可选**保留历史时间**。网页端会话
        补进 CLI 会话库时要带原会话时间，否则 10/24 的老对话会全部显示成"刚刚"，
        把真正最近的 CLI 会话挤出 /switch 的最近 15 条。默认仍取当前时间，
        既有调用方语义不变。
        """
        now = datetime.now().isoformat(timespec="seconds")
        created = created_at or now
        updated = updated_at or now
        # 2026-12-20: 新会话自动打项目锚点（已带 project_id 的尊重调用方显式值）。
        # 只在 meta 里加一个 key，不改表结构；老会话无标记 → 视为"全项目可见"。
        meta = dict(meta or {})
        if project_scope_on() and "project_id" not in meta:
            try:
                from ..project_config import current_project_id
                meta["project_id"] = current_project_id()
            except Exception:  # noqa: BLE001 - 打标失败不影响会话写入
                pass
        self._conn.execute(
            """INSERT INTO sessions (id, parent_id, status, lifecycle_flags, model_config,
                                     created_at, updated_at, meta_json)
               VALUES (?,?,?,?,?,?,?,?)
               ON CONFLICT(id) DO UPDATE SET
                 status=excluded.status,
                 lifecycle_flags=excluded.lifecycle_flags,
                 model_config=excluded.model_config,
                 updated_at=excluded.updated_at,
                 meta_json=excluded.meta_json""",
            (sid, parent_id, status,
             json.dumps(lifecycle_flags or {}),
             json.dumps(model_config or {}),
             created, updated, json.dumps(meta)),
        )
        self._conn.commit()

    def record_result(
        self,
        session_id: str,
        content: str,
        model: str = "",
        input_tokens: int = 0,
        output_tokens: int = 0,
        tool_data: Optional[Dict[str, Any]] = None,
    ) -> Optional[int]:
        """P1 (2026-10-18 体检): LLM 解析后"结果行"落库 — 补 model/usage 回填。

        根因: record_message 在 LLM 原始响应层落账 (choices JSON / "done"),
        52% assistant 行丢 LLM 原文, model 全空 / input_tokens 全 0, 成本归因断档。
        本方法在 LLM 响应解析后 (text 为解析后的最终文本, 非 JSON dump) 再落一条
        role=assistant 结果行, tool_data 带 model + input_tokens (真实 usage),
        不动既有流水行 (append-only 纪律)。

        - seq 单调递增 (取当前 session MAX(seq)+1, 与 record_message 同契约)
        - content 截 65535 (同 record_message)
        - 永不抛: 异常返回 None (调用方 best-effort, 不阻塞主流程)
        - 返回落库行 id (lastrowid), 失败 None
        """
        text = str(content or "")
        if not text.strip():
            return None
        try:
            now = datetime.now().isoformat(timespec="seconds")
            row = self._conn.execute(
                "SELECT COALESCE(MAX(seq), 0) FROM messages WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            seq = (int(row[0]) if row and row[0] else 0) + 1
            td = dict(tool_data or {})
            td.setdefault("result_row", True)   # 标记: 解析后结果行 (非原始流水)
            if model:
                td["model"] = model
            td["input_tokens"] = int(input_tokens or 0)
            td["output_tokens"] = int(output_tokens or 0)
            cur = self._conn.execute(
                """INSERT INTO messages (session_id, role, content, tool_data, created_at, seq,
                                         input_tokens, output_tokens)
                   VALUES (?, 'assistant', ?, ?, ?, ?, ?, ?)""",
                (session_id, text[:65535], json.dumps(td, ensure_ascii=False),
                 now, seq, int(input_tokens or 0), int(output_tokens or 0)),
            )
            self._conn.commit()
            return int(cur.lastrowid)
        except Exception as e:
            logger.debug(f"record_result skipped: {e}")
            return None

    def record_thinking(
        self,
        session_id: str,
        round_no: int,
        model: str,
        content: str,
        *,
        created_at: Optional[str] = None,
    ) -> Optional[int]:
        """P0-7 (2026-11-30): 写一条逐轮思考记录到 thinking 表，返回行 ID。

        content 由调用方按 <thinking>…</thinking> 包裹 (调用方统一口径)。
        best-effort: 失败静默返 None (思考落盘绝不能挡主循环)。
        """
        try:
            now = created_at or datetime.now().isoformat(timespec="seconds")
            cur = self._conn.execute(
                """INSERT INTO thinking (session_id, round, model, content, created_at)
                   VALUES (?, ?, ?, ?, ?)""",
                (session_id, int(round_no or 0), model or "",
                 content[:65535], now),
            )
            self._conn.commit()
            return int(cur.lastrowid)
        except Exception as e:
            logger.debug(f"record_thinking skipped: {e}")
            return None

    def get_thinking(
        self,
        session_id: str,
        *,
        limit: int = 200,
    ) -> List[Dict[str, Any]]:
        """P0-7: 读回某会话的逐轮思考 (取证/复盘用)，按 round 升序。"""
        try:
            rows = self._conn.execute(
                "SELECT round, model, content, created_at FROM thinking "
                "WHERE session_id = ? ORDER BY round, id LIMIT ?",
                (session_id, int(limit)),
            ).fetchall()
            return [dict(r) for r in rows]
        except Exception as e:
            logger.debug(f"get_thinking skipped: {e}")
            return []

    def save_compaction(
        self,
        session_id: str,
        react_depth: int,
        summary: str,
        tail_start: int,
    ) -> Optional[int]:
        """P3-遗留3: 保存压缩记录，返回插入行 ID。

        tail_start: 压缩时刻的 tool_results 长度，作为重放/归档的锚点。
        """
        try:
            now = datetime.now().isoformat(timespec="seconds")
            cur = self._conn.execute(
                """INSERT INTO compactions (session_id, react_depth, summary, tail_start, created_at)
                   VALUES (?, ?, ?, ?, ?)""",
                (session_id, react_depth, summary, tail_start, now),
            )
            self._conn.commit()
            return int(cur.lastrowid)
        except Exception as e:
            logger.debug(f"save_compaction skipped: {e}")
            return None

    def record_message(
        self,
        session_id: str,
        role: str,
        content: str,
        tool_data: Optional[Dict[str, Any]] = None,
        input_tokens: int = 0,
        output_tokens: int = 0,
        *,
        created_at: Optional[str] = None,
    ) -> int:
        """写入一条消息到 messages 表，返回自增 ID。

        role 取值: system / user / assistant / tool
        tool_data 是可选的 JSON dict，含 tool_call_id/name/success/args 等。
        input_tokens / output_tokens: 传入则用真值; 都缺省时按内容估算
          (assistant 记 output, 其余记 input), 保证每条消息都有 token 计量。
        created_at (2026-10-26): 可选保留原消息时间（网页端会话补账用），
          缺省仍是当前时间，既有调用方语义不变。
        触发器会自动同步进 fts_messages 做全文检索。
        """
        now = created_at or datetime.now().isoformat(timespec="seconds")
        # 取当前 session 的最大 seq + 1
        row = self._conn.execute(
            "SELECT COALESCE(MAX(seq), 0) FROM messages WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        seq = (int(row[0]) if row and row[0] else 0) + 1
        td = json.dumps(tool_data, ensure_ascii=False) if tool_data else None
        # Token 计量缺省兜底: 没传真值就按内容估算 (治"无任何 token 使用记录")
        if not input_tokens and not output_tokens:
            try:
                from core.memory.token_counter import estimate_tokens
                _est = estimate_tokens(content or "")
                if role == "assistant":
                    output_tokens = _est
                else:
                    input_tokens = _est
            except Exception:
                pass
        cur = self._conn.execute(
            """INSERT INTO messages (session_id, role, content, tool_data, created_at, seq,
                                     input_tokens, output_tokens)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (session_id, role, content[:65535], td, now, seq,
             int(input_tokens or 0), int(output_tokens or 0)),
        )
        self._conn.commit()
        return int(cur.lastrowid)

    def get_messages(self, session_id: str, *, limit: int = 50,
                     offset: int = 0) -> List[Dict[str, Any]]:
        """按 seq 升序读某会话的消息行 → [{seq, role, content, tool_data, created_at}]。

        M8 写入侧的读回接口 (read_agent_history 用)。tool_data 落库是 JSON 文本,
        这里 best-effort 解码成 dict — 解析失败保留原文字符串, 不抛给调用方。
        """
        rows = self._conn.execute(
            "SELECT seq, role, content, tool_data, created_at FROM messages "
            "WHERE session_id = ? ORDER BY seq LIMIT ? OFFSET ?",
            (session_id, int(limit), int(offset)),
        ).fetchall()
        out: List[Dict[str, Any]] = []
        for r in rows:
            td = r["tool_data"]
            if isinstance(td, str) and td:
                try:
                    td = json.loads(td)
                except (ValueError, TypeError):
                    pass  # 坏 JSON → 保留原文字符串, 流水照显示
            out.append({
                "seq": r["seq"],
                "role": r["role"],
                "content": r["content"],
                "tool_data": td,
                "created_at": r["created_at"],
            })
        return out

    def count_messages(self, session_id: str) -> int:
        """某会话消息总数 — 读侧"共 N 条"尾注用。"""
        row = self._conn.execute(
            "SELECT COUNT(*) FROM messages WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        return int(row[0] or 0) if row else 0

    def count_turns(self, session_id: str) -> int:
        """某会话的**对话轮数** — 只数 role='user' 的行 (一次用户输入 = 一轮)。

        与 count_messages 的区别 (2026-10-19): count_messages 数的是**全部行**,
        每次工具调用都会落一条 role='tool' 行, 于是一轮对话在库里能膨胀成十几行 ——
        拿它当"N 条消息"显示, 用户看到的数字和心里的"轮数"不是一个量纲。
        """
        row = self._conn.execute(
            "SELECT COUNT(*) FROM messages WHERE session_id = ? AND role = 'user'",
            (session_id,),
        ).fetchone()
        return int(row[0] or 0) if row else 0

    def get_session_row(self, sid: str) -> Optional[Dict[str, Any]]:
        """读一条 sessions 行 (dict) — 只读; 不存在返回 None。

        与私有 _row 的差别: 返回普通 dict, 供工具层直接取 status/parent_id,
        不把 sqlite3.Row / JSON 文本列的解码细节漏出去。
        """
        row = self._row(sid)
        return dict(row) if row else None

    def set_status(self, sid: str, status: str) -> None:
        """只改状态列（不动 meta/flags）——收尾用。

        为什么不复用 upsert: upsert 的 `meta=excluded.meta_json` 是**整体覆盖**,
        收尾时经常只带 `{"task": ...}`, 会把 run_state 写进 meta 的
        rounds/files/exit_reason 一起冲掉（2026-10-27 真机: 中断会话的 meta
        最后只剩 task）。这里只写状态, meta 交给 patch_meta 合并。
        best-effort, 永不抛。
        """
        if not sid:
            return
        try:
            self._conn.execute(
                "UPDATE sessions SET status=?, updated_at=? WHERE id=?",
                (status, datetime.now().isoformat(timespec="seconds"), sid),
            )
            self._conn.commit()
        except Exception as e:
            logger.debug(f"set_status skipped: {e}")

    def patch_meta(self, sid: str, **kv: Any) -> None:
        """读-改-写 meta_json（合并，不整体覆盖）。best-effort, 永不抛。

        `None` 值被忽略（"没测到"不等于"要清空"）。
        """
        if not sid or not kv:
            return
        try:
            row = self._row(sid)
            meta: Dict[str, Any] = {}
            if row:
                try:
                    meta = json.loads(row["meta_json"] or "{}") or {}
                except (ValueError, TypeError):
                    meta = {}
                if not isinstance(meta, dict):
                    meta = {}
            meta.update({k: v for k, v in kv.items() if v is not None})
            self._conn.execute(
                "UPDATE sessions SET meta_json=?, updated_at=? WHERE id=?",
                (json.dumps(meta, ensure_ascii=False),
                 datetime.now().isoformat(timespec="seconds"), sid),
            )
            self._conn.commit()
        except Exception as e:
            logger.debug(f"patch_meta skipped: {e}")

    def unfinished_candidates(
        self, days: int = 14, limit: int = 50,
        project_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """未收尾会话候选（只做主代理 + 时间窗 + 有消息的粗筛）。

        判定"未完成"的语义留给调用方（run_state/task_continuation 用
        exit_reason 集合裁决）——这里只负责把范围缩小，避免跨层塞规则。

        返回 [{id,status,created_at,updated_at,meta,flags,n_msgs}]，
        meta/flags 已解码成 dict（坏 JSON → {}）。失败返回 []。
        """
        cutoff = (datetime.now() - timedelta(days=int(days))).isoformat(timespec="seconds")
        where = "s.parent_id IS NULL AND s.updated_at >= ?"
        params: list = [cutoff]
        if project_id:
            where += (" AND (json_extract(s.meta_json,'$.project_id') IS NULL "
                      "OR json_extract(s.meta_json,'$.project_id')=?)")
            params.append(project_id)
        try:
            rows = self._conn.execute(
                "SELECT s.id, s.status, s.created_at, s.updated_at, s.meta_json, "
                "       s.lifecycle_flags, "
                "       (SELECT COUNT(*) FROM messages m WHERE m.session_id = s.id) AS n_msgs "
                "FROM sessions s WHERE " + where +
                " ORDER BY s.updated_at DESC LIMIT ?",
                (*params, int(limit)),
            ).fetchall()
        except Exception as e:
            logger.debug(f"unfinished_candidates skipped: {e}")
            return []

        out: List[Dict[str, Any]] = []
        for r in rows:
            out.append({
                "id": r["id"],
                "status": r["status"],
                "created_at": r["created_at"],
                "updated_at": r["updated_at"],
                "meta": _json_dict(r["meta_json"]),
                "flags": _json_dict(r["lifecycle_flags"]),
                "n_msgs": int(r["n_msgs"] or 0),
            })
        return out

    def token_usage(self, session_id: Optional[str] = None) -> Dict[str, int]:
        """聚合 token 计量: 按 session (或全库) 汇总 input/output/total。"""
        if session_id:
            row = self._conn.execute(
                "SELECT COALESCE(SUM(input_tokens),0), COALESCE(SUM(output_tokens),0) "
                "FROM messages WHERE session_id = ?", (session_id,)).fetchone()
        else:
            row = self._conn.execute(
                "SELECT COALESCE(SUM(input_tokens),0), COALESCE(SUM(output_tokens),0) "
                "FROM messages").fetchone()
        i = int(row[0] or 0) if row else 0
        o = int(row[1] or 0) if row else 0
        return {"input_tokens": i, "output_tokens": o, "total_tokens": i + o}

    def lifecycle(self, sid: str, *, end: Optional[bool] = None,
                  reopen: Optional[bool] = None, archive: Optional[bool] = None,
                  hide: Optional[bool] = None, read: Optional[bool] = None) -> None:
        """生命周期标记 (对齐 session_lifecycle lifecycle flags)。

        **三态语义 (2026-10-19 改)**: 每个形参 `None` = 不动, `True` = 置位,
        `False` = **清除**。

        为什么改: 原先形参是 `bool = False` 且实现只在 True 时置位 —— 于是
        `lifecycle(sid, archive=False)` 是个**静默空操作**, "取消归档"这个诉求
        根本没法表达 (当时只能用 upsert 手工清 meta/flags)。而直接把默认值改成
        "False 就清除"更糟: 默认值就是 False, 每次 `lifecycle(sid, end=True)`
        都会顺手清掉已有的 archive 标记。
        三态下 `None`(默认) 与旧行为**逐字等价**: 不指定 = 不动。
        """
        flags = self.get_lifecycle_flags(sid) or {}
        for key, val in (("end", end), ("reopen", reopen), ("archive", archive),
                         ("hide", hide), ("read", read)):
            if val is None:
                continue                      # 不指定 → 不动 (旧的"默认 False"语义)
            if val:
                flags[key] = True
            else:
                flags.pop(key, None)          # 显式 False → 清除
        row = self._row(sid)
        status = "complete" if (row and row["status"] == SESSION_STATUS_COMPLETE) else (row["status"] if row else SESSION_STATUS_INTERRUPTED)
        self.upsert(sid, status=status, lifecycle_flags=flags,
                    parent_id=row["parent_id"] if row else None,
                    meta=json.loads(row["meta_json"]) if row and row["meta_json"] else None)

    def get_lifecycle_flags(self, sid: str) -> Optional[Dict[str, Any]]:
        row = self._row(sid)
        return json.loads(row["lifecycle_flags"]) if row and row["lifecycle_flags"] else None

    def _row(self, sid: str) -> Optional[sqlite3.Row]:
        cur = self._conn.execute("SELECT * FROM sessions WHERE id=?", (sid,))
        return cur.fetchone()

    def list(self, *, include_archived: bool = True, status: Optional[str] = None,
             project_id: Optional[str] = None) -> List[Dict[str, Any]]:
        # meta_json 一并取出 (2026-10-19): 会话列表要显示 meta 里的任务原文
        # (display_name / task_summary / task), 不再为每一行再查一次 DB。
        # 老调用方 (如 ConversationThreadManager.list_threads) 只读 id, 不受影响。
        sql = "SELECT id, status, parent_id, lifecycle_flags, created_at, updated_at, meta_json FROM sessions"
        clauses, params = [], []
        if not include_archived:
            clauses.append("(lifecycle_flags IS NULL OR json_extract(lifecycle_flags,'$.archive') IS NOT 1)")
        if status:
            clauses.append("status=?")
            params.append(status)
        if project_id:
            # 老会话无 project_id 标记 → 仍全项目可见（不丢历史数据）
            clauses.append("(json_extract(meta_json,'$.project_id') IS NULL "
                           "OR json_extract(meta_json,'$.project_id')=?)")
            params.append(project_id)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY updated_at DESC"
        return [dict(r) for r in self._conn.execute(sql, params)]

    def count(self, *, status: Optional[str] = None) -> int:
        sql = "SELECT COUNT(*) FROM sessions"
        params = []
        if status:
            sql += " WHERE status=?"
            params.append(status)
        return self._conn.execute(sql, params).fetchone()[0]

    def message_stats(self) -> Dict[str, tuple]:
        """一次算出每个会话的 (消息行数, 对话轮数, 最后一条消息时间) — 会话列表用。

        为什么要有批量版 (2026-10-19): 列出 15 条会话要显示 "N 轮 / M 行", 而
        `count_messages` / `count_turns` 是**单会话**查询 → 15 条 = 30 次查询。
        这里一条 GROUP BY 出全库映射, 列表侧 O(1) 取。

        为什么要带 `MAX(created_at)` (2026-10-19 二次修正): 判断"这条会话还活着吗"
        必须看**消息时间**, 因为 `record_message` **不写** `sessions.updated_at`
        (那列只在 upsert 时刷) —— 只看它会把跑了半小时、一直在写消息的长任务
        误判成僵尸。同一次全表扫顺带取出来, 零额外成本。

        ⚠️ 别改成"对每个会话做相关子查询"的写法: 生产库 9368 条会话 + 3.4 万行
        消息, 相关子查询版实测 >2 分钟跑不完, 而本 GROUP BY 版是毫秒级。
        """
        rows = self._conn.execute(
            "SELECT session_id, COUNT(*) AS n,"
            " SUM(CASE WHEN role='user' THEN 1 ELSE 0 END) AS turns,"
            " MAX(created_at) AS last_msg"
            " FROM messages GROUP BY session_id"
        ).fetchall()
        return {r[0]: (int(r[1] or 0), int(r[2] or 0), str(r[3] or "")) for r in rows}

    def session_activity(self) -> Dict[str, str]:
        """{会话 id: 最后活动时间} —— `max(updated_at, 最后一条消息时间)`。

        单一来源 (2026-10-19): 会话列表的**排序**与**僵尸判定**都读这里, 免得
        两处各算一遍、语义漂移 (一处只看 updated_at 就会误判长任务)。
        """
        stats = self.message_stats()
        rows = self._conn.execute("SELECT id, updated_at FROM sessions").fetchall()
        out: Dict[str, str] = {}
        for sid, upd in rows:
            last_msg = (stats.get(sid) or ("", "", ""))[2]
            out[sid] = max(str(upd or "")[:19], str(last_msg or "")[:19])
        return out

    # ── 陈旧 running 的认定与回收 (2026-10-19) ────────────────────────────────
    #
    # 根因: 会话行被标 `running` 之后, 终态回写写在 try 块之后 / except Exception
    # 里, 而进程被硬杀、硬超时打断、Ctrl-C 走的是 asyncio.CancelledError —— 它是
    # BaseException, `except Exception` 拦不住 → 行**永远**停在 running。
    # 生产库实测: 376 条 running 里有相当比例是这种僵尸 (如 17:50 的四条
    # file-search 子代理, 到 20:54 仍是 running)。
    #
    # 处理策略: **读者侧只标不藏** (会话列表标"疑似已断"), 写者侧提供
    # `reclaim_stale_running()` 幂等回收; 新会话启动时顺手自动回收一次。

    def stale_running_sessions(self, idle_minutes: int = 15) -> List[str]:
        """status=running 且"最近活动"早于 idle_minutes 的会话 id (最近活动靠前的在前)。

        阈值取 15 分钟的依据: 子代理超时上限是 300s 量级, 真在跑的会话每写一条
        消息就会刷新"最后活动", 所以 15 分钟没动静基本就是僵尸。
        """
        cutoff = (datetime.now() - timedelta(minutes=int(idle_minutes))).isoformat(timespec="seconds")
        activity = self.session_activity()
        rows = self._conn.execute(
            "SELECT id FROM sessions WHERE status=?", (STATUS_PENDING,)
        ).fetchall()
        stale = [(sid, activity.get(sid) or "") for (sid,) in rows]
        # 时间戳坏掉 (空串) → 视为陈旧 (行在, 但没有任何活动痕迹)
        return [sid for sid, last in sorted(stale, key=lambda x: x[1], reverse=True)
                if not last or last < cutoff]

    def reclaim_stale_running(self, idle_minutes: int = 15,
                              status: str = SESSION_STATUS_INTERRUPTED) -> int:
        """把"陈旧 running"回写为终态 (默认 interrupted), 返回回收条数。

        幂等 + 竞态安全: UPDATE 带 `AND status=running` 条件, 所以"刚好真跑完并
        写了 completed"的行不会被覆盖。回收痕迹记在 lifecycle_flags 里
        (不动 updated_at —— 那会让僵尸在列表里假装"刚活跃过")。
        """
        # 安全闸 (2026-10-19 事故后加): 测试环境下**绝不允许**自动写生产库。
        # 成因: conftest 的写保护只替换 builtins.open, sqlite3 的写走 C 层,
        # 完全绕得过去 —— 于是 react_core 启动时的"顺手回收"在跑测试时把生产库
        # 371 行由 running 改成了 interrupted (实测)。
        if writes_production_db_in_test(self.db_path):
            logger.warning("测试环境跳过陈旧 running 自动回收 (不写生产库)")
            return 0

        ids = self.stale_running_sessions(idle_minutes)
        if not ids:
            return 0
        now = datetime.now().isoformat(timespec="seconds")
        n = 0
        for sid in ids:
            row = self._row(sid)
            if not row:
                continue
            try:
                flags = json.loads(row["lifecycle_flags"] or "{}") or {}
            except (ValueError, TypeError):
                flags = {}
            flags["reclaimed_stale_running_at"] = now
            cur = self._conn.execute(
                "UPDATE sessions SET status=?, lifecycle_flags=? WHERE id=? AND status=?",
                (status, json.dumps(flags, ensure_ascii=False), sid, STATUS_PENDING),
            )
            n += max(cur.rowcount, 0)
        self._conn.commit()
        if n:
            logger.info(f"回收陈旧 running 会话: {n} 条 → {status} (空闲 >{idle_minutes} 分钟)")
        return n

    def status_counts(self) -> Dict[str, int]:
        """{status: 条数} — 概览头用 (一条轻查询, 只扫 sessions 表)。"""
        rows = self._conn.execute(
            "SELECT status, COUNT(*) FROM sessions GROUP BY status"
        ).fetchall()
        return {r[0] or "": int(r[1] or 0) for r in rows}

    def find_session_ids(self, prefix: str, limit: int = 10, *,
                         substring: bool = False) -> List[str]:
        """按 id **前缀**找会话 (最近更新的在前)。

        为什么要 (2026-10-19): 列表提示一直写"用 /switch <id 前 4 位>", 但
        `get_session_row` 只做**精确**匹配 → 前 4 位根本切不过去 (提示是空头支票)。
        前缀扫用 LIKE, 通配符 `%`/`_` 需转义 (会话 id 里确实会出现 `_`,
        如 `sess_test123`), 所以带 ESCAPE 子句。

        substring=True (2026-10-20): 兜底**子串**匹配。用途只有一个 —— 列表里对
        ISO 时间戳 id (`2026-10-19T12:38:41`) 显示的是时间部分 `12:38:41`,
        它不是 id 前缀, 前缀扫不到; 子串扫才命中。唯一性仍由调用方
        (`resolve_session_id`) 保证, 不唯一就返回候选让用户写长一点, 绝不猜。
        """
        p = (prefix or "").strip()
        if not p:
            return []
        escaped = p.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        pattern = f"%{escaped}%" if substring else f"{escaped}%"
        rows = self._conn.execute(
            "SELECT id FROM sessions WHERE id LIKE ? ESCAPE '\\'"
            " ORDER BY updated_at DESC LIMIT ?",
            (pattern, limit),
        ).fetchall()
        return [r[0] for r in rows]

    def delete(self, sid: str, cascade_children: bool = False) -> None:
        self._conn.execute("DELETE FROM sessions WHERE id=?", (sid,))
        if cascade_children:
            self._conn.execute("DELETE FROM sessions WHERE parent_id=?", (sid,))
        self._conn.commit()

    def delete_messages(self, session_id: str) -> int:
        """删掉某会话的**全部消息行**, 返回删了几条。

        (2026-10-19, 真 CLI 冒烟发现) 为什么必须单列一个方法: 上面 `delete()` 的
        cascade 形参只管**子会话** (parent_id), 完全不管 messages 表 —— 而
        `ConversationThreadManager.delete_thread` 把它的 `cascade_messages` 参数
        直接传给了 `delete()`, **参数名张冠李戴**。后果: `/switch --delete <id>`
        让对话线从列表消失 (session 行删了), 消息行却永远留在库里 —— 再没有任何
        CLI 路径能读到它们, 是纯孤儿 (实测: 删完仍剩 14 行)。
        """
        cur = self._conn.execute("DELETE FROM messages WHERE session_id = ?", (session_id,))
        self._conn.commit()
        return int(cur.rowcount or 0)


def safe_record_message(
    session_id: str,
    role: str,
    content: str,
    tool_data: Optional[Dict[str, Any]] = None,
    input_tokens: int = 0,
    output_tokens: int = 0,
) -> bool:
    """M8: append-only 消息落库的 best-effort 入口 — 永不抛出、永不阻塞调用方。

    子代理消息在轮次热路径上流式写入: 打开库失败 / 目录只读 / role 违反
    CHECK 约束 / 内容不可序列化 — 一律降级为 False + debug 日志, 主流程照跑。
    只 INSERT 新行, 不 UPDATE/DELETE 既有行 (中断/崩溃保留已落的部分上下文)。
    """
    if not session_id or not str(content or "").strip():
        return False
    try:
        StandardSessionDB().record_message(
            session_id, role, str(content), tool_data,
            input_tokens=input_tokens, output_tokens=output_tokens,
        )
        return True
    except Exception as e:
        logger.debug(f"safe_record_message skipped ({role}@{session_id}): {e}")
        return False


# ── 生命周期辅助 (对齐 session_lifecycle auto_continue_freshness_window) ──────
def auto_continue_freshness_window() -> float:
    """自动续聊新鲜度窗口：默认 1 小时。环境变量 HERMES_AUTO_CONTINUE_FRESHNESS 覆盖。"""
    raw = os.environ.get("HERMES_AUTO_CONTINUE_FRESHNESS")
    try:
        return float(raw) if raw else 60 * 60
    except (TypeError, ValueError):
        return 60 * 60
