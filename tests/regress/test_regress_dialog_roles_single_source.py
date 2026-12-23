"""回归守卫: 对话角色白名单单一来源 (gap 6 收敛, 2026-11-19)。

背景: 三处各写一份角色白名单 —— ① `session_handler` C11 铺屏清洗的局部
`_DIALOG_ROLES` 字面量、② 账本 `_ROW_ROLES` (两处恰好同构的 3 类集), ③
`conversation_threads._HISTORY_ROLES` (2 类, **不同概念**: 模型上下文回灌
白名单, 工具流水是占位行故意不进 chat_history)。①②同构双写 → 改一处漏
另一处, 铺屏口径与账本行口径会静默分叉 (session C 核验报告 gap 6)。

收敛 (语义保持): 3 类集单一来源 = `core.memory.conversation_ledger
.DIALOG_ROLES`; ①②都消费它; ③原地保留并注明「不同概念勿收敛」。
本守卫双向固化: 单一来源的字面值 + 消费接线 + ③的独立语义。
"""
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]

import sys  # noqa: E402

sys.path.insert(0, str(_REPO))

from core import conversation_threads as threads  # noqa: E402
from core.memory import conversation_ledger as ledger  # noqa: E402


def _sample():
    return [
        {"role": "user", "content": "u"},
        {"role": "assistant", "content": "a"},
        {"role": "tool", "content": "t"},
        {"role": "llm_round", "content": "m"},
        {"role": "system", "content": "s"},
        {"role": "", "content": ""},
    ]


class TestDialogRolesSingleSource:
    def test_ledger_exports_three_role_source(self):
        assert tuple(ledger.DIALOG_ROLES) == ("user", "assistant", "tool")

    def test_filter_equivalence_with_old_literals(self):
        """单一来源的过滤效果必须与旧的两份字面量 (handler `_DIALOG_ROLES`
        集合 / 账本 `_ROW_ROLES` 元组) 逐条一致 — 语义迁移不改行为。"""
        old_sets = ({"user", "assistant", "tool"}, ("user", "assistant", "tool"))
        for old in old_sets:
            got = [e["role"] for e in _sample()
                   if str(e.get("role", "")) in ledger.DIALOG_ROLES]
            exp = [e["role"] for e in _sample()
                   if str(e.get("role", "")) in old]
            assert got == exp == ["user", "assistant", "tool"]

    def test_session_handler_consumes_single_source(self):
        src = (_REPO / "cli" / "handlers" / "session_handler.py").read_text(encoding="utf-8")
        m = src[src.index("_clean = [e for e in _entries"):]
        m = m[:m.index("_n_clean")]
        assert "DIALOG_ROLES" in m, "C11 清洗必须走账本单一来源"
        assert 'import DIALOG_ROLES, session_entries' in src, "import 接线不许丢"
        # gap 6 的第二份 3 类字面量不许回来 (账本侧同样)
        assert '{"user", "assistant", "tool"}' not in src
        lsrc = (_REPO / "core" / "memory" / "conversation_ledger.py").read_text(
            encoding="utf-8")
        assert "_ROW_ROLES" not in lsrc, "旧私有名已迁到 DIALOG_ROLES, 双写不许复活"

    def test_history_roles_stay_two_and_documented(self):
        """「模型回灌」白名单 = user/assistant (故意无 tool) —— 与 3 类集是
        不同概念, 留在 conversation_threads 并带「勿收敛」注释; 收敛进
        DIALOG_ROLES 会把 tool 行灌进模型上下文。"""
        assert tuple(threads._HISTORY_ROLES) == ("user", "assistant")
        assert threads._HISTORY_ROLES != tuple(ledger.DIALOG_ROLES)
        tsrc = (_REPO / "core" / "conversation_threads.py").read_text(encoding="utf-8")
        m = tsrc[tsrc.index("_HISTORY_ROLES = "):]
        m = m[:m.index("_MOCK_MARKER")]
        assert "勿收敛" in m, "不同概念必须注明, 防后人「顺手」统一"

    def test_history_filter_excludes_tool_rows(self):
        """行为对照: 回灌白名单过滤同一批样本, tool 行必须被剔除
        (与 DIALOG_ROLES 的结果恰好差一条) — 两集合分工的活证据。"""
        got = [e["role"] for e in _sample()
               if str(e.get("role", "")) in threads._HISTORY_ROLES]
        assert got == ["user", "assistant"]
        got3 = [e["role"] for e in _sample()
                if str(e.get("role", "")) in ledger.DIALOG_ROLES]
        assert got3 == ["user", "assistant", "tool"]
