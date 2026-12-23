# tests/regress/test_regress_sqlite_messages_is_cache.py
"""C6 / JSONL 单一真相源 — SQLite 降级为派生缓存 回归守卫

C6 把「谁拿 SQLite messages 当权威」翻过来：读口一律 JSONL-first，SQLite 只作
派生缓存 + 兜底 + 未迁移三方（/agent watch seq 游标 / /save / 子代理流式）数据源。
本波**保留双写**（不删行、不改写入行为），只改文档 + 读口顺序。

本守卫（纯源级断言，零 IO）钉住三处语义，防回退：
  ① session_db_standard.py 头部注释写明「SQLite messages 是派生缓存、
     单一真相源是 JSONL 账本、本波保留双写」。
  ② session_handler.py 的 /switch 读口 JSONL-first：
     `load_session_view(` 调用点行号 **早于** `load_thread_messages(` 调用点行号。
  ③ react_core 的 sessions-JSON 壳注记：不是要收敛的第 4 个存储，权威读走账本。

C10 (2026-11-18) 迁移注记（守卫永不删除, 逐条注明原断言）：
  C6 的「保留双写」口径已被 C9（agent 流水 messages 写停）/ C10（SQLite 写全停）
  翻转 —— ① ③ 两个源级断言迁移为 C10「web 桥 + 老会话兼容读面」口径（原名注明）；
  ② /switch 的 JSONL-first 顺序不变量 C10 未动, 照旧守。
"""
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]


def _first_call_line(src: str, name: str) -> int:
    """返回 `name(` 调用点的首个行号（import 行的裸名不带括号，天然排除）。"""
    for i, line in enumerate(src.splitlines(), start=1):
        if f"{name}(" in line:
            return i
    return -1


class TestSqliteIsCacheDoc:
    def test_c10_documented_web_bridge_and_legacy_read_plane(self):
        """原 test_session_db_documents_derived_cache（C10 迁移, 2026-11-18）：
        旧断言「派生缓存 + 保留双写」随 C10 写全停翻转 —— 本层现为
        web 桥（ui_session_bridge 唯一写入方）+ 老会话兼容读面。"""
        src = (_ROOT / "core" / "memory" / "session_db_standard.py").read_text(encoding="utf-8")
        head = src[:4000]
        assert "单一真相源" in head and "conversation_ledger" in head, \
            "必须点明单一真相源是 JSONL 账本"
        assert "C10" in head, "C10 写全停翻转点必须写明（防误判成仍保留双写）"
        assert "web 桥" in head and "老会话兼容" in head, \
            "必须声明 sessions/messages 表保留给 web 桥 + 老会话兼容"


class TestSwitchJsonlFirstOrder:
    def test_load_session_view_precedes_sqlite_fallback(self):
        src = (_ROOT / "cli" / "handlers" / "session_handler.py").read_text(encoding="utf-8")
        jsonl_line = _first_call_line(src, "load_session_view")
        sqlite_line = _first_call_line(src, "load_thread_messages")
        assert jsonl_line != -1, "/switch 读口必须 JSONL-first（调 load_session_view）"
        assert sqlite_line != -1, "SQLite 兜底 load_thread_messages 必须还在"
        assert jsonl_line < sqlite_line, \
            f"JSONL 必须先行: load_session_view(L{jsonl_line}) 早于 " \
            f"load_thread_messages(L{sqlite_line})"


class TestSessionsShellNote:
    def test_c10_shell_bootstrap_retired_noted(self):
        """原 test_shell_documented_as_runtime_cache（C10 迁移, 2026-11-18）：
        C6 注记「不是要收敛的第 4 个存储」的不变量（壳不是真相源, 权威读走账本）
        由 C10 墓碑强化 —— 壳 bootstrap 整体退役（no-op）, 旧 C6 注记保留在
        react_core 调用点注释里。"""
        src = (_ROOT / "core" / "multi_agent_v2" / "agents" / "react_core.py").read_text(
            encoding="utf-8")
        assert "C10 墓碑 (2026-11-18): sessions-JSON 壳 bootstrap 退役" in src, \
            "壳 bootstrap 退役墓碑必须标注 C10（壳不再是第 4 个存储, 也不再被读）"
        assert "此壳原是运行时内存历史的 bootstrap, C10 起整体退役" in src, \
            "旧 C6 注记（壳 = 运行时 bootstrap）须保留在调用点注释"
