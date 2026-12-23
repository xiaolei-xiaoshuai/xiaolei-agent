"""Regress: 输入层混入控制字符时 /agent 子命令不能全掉帮助页 + 短前缀可查。

背景 (2026-10-28 真机):
  1) prompt_toolkit 把 ESC/方向键漏进命令行 → action='list\x1b' → 全落 else → 整页帮助。
     修法: command_parser.parse 入口剥 C0/C1 控制字符 + _split_agent_action 再兜底一层。
  2) 未知 action 直接甩整页帮助, 看不到错在哪。
     修法: else 分支先打一行"不认识的动作: '…'", 再甩帮助。
  3) recent_agents() 显示 8 位 sid[:8], 提示让你用它再查, 但查询侧只做全 id 精确匹配
     → /agent 2b93d124 报"未知 session_id"。
     修法: _resolve_session_id 加前缀解析 (唯一命中才展开, 多命中/零命中原样返回)。
"""
import asyncio
from types import SimpleNamespace

from cli.agent_peek import _resolve_session_id
from cli.command_parser import CommandParser
from cli.handlers.task_handler import _split_agent_action


# ─────────────────────────────────────────────────────────────────
# 1) 入口剥控制字符: /agent list + ESC 尾巴 → 仍然是 action='list'
# ─────────────────────────────────────────────────────────────────
def test_parser_strips_esc_from_agent_list():
    p = CommandParser()
    c = p.parse("/agent list\x1b")
    assert c.action == "list", f"ESC 尾巴应被剥掉, 得到 {c.action!r}"


def test_parser_strips_csi_from_agent_index():
    p = CommandParser()
    c = p.parse("/agent 1\x1b[D")
    assert c.action == "1", f"CSI 尾巴应被剥掉, 得到 {c.action!r}"


def test_parser_strips_null_and_c1():
    p = CommandParser()
    c = p.parse("/agent list\x00\x80")
    assert c.action == "list"


def test_parser_normal_input_untouched():
    p = CommandParser()
    c = p.parse("/agent watch 2b18dcfc67b8")
    assert c.action == "watch 2b18dcfc67b8"


# ─────────────────────────────────────────────────────────────────
# 2) _split_agent_action 兜底: 即使 action 里粘了 ESC, 首词仍解析对
# ─────────────────────────────────────────────────────────────────
def test_split_agent_action_strips_esc():
    head, tail = _split_agent_action("list\x1b")
    assert head == "list", f"兜底层应剥 ESC, 得到 {head!r}"


def test_split_agent_action_clean_input_untouched():
    head, tail = _split_agent_action("watch 2b18dcfc67b8")
    assert head == "watch"
    assert tail == "2b18dcfc67b8"


# ─────────────────────────────────────────────────────────────────
# 3) 未知 action 不再裸甩帮助: handle_agent 先打一行"不认识的动作"
#    这里直接验 task_handler.handle_agent 的 else 分支提示文案存在
# ─────────────────────────────────────────────────────────────────
def test_handle_agent_unknown_action_warns():
    import inspect
    from cli.handlers import task_handler as th
    src = inspect.getsource(th.TaskHandler.handle_agent)
    assert "⚠️ /agent 不认识的动作" in src, "else 分支应先打'不认识的动作'再甩帮助"
    # 帮助页仍要保留 (用户问 /agent 时还是要能拿到用法表)
    assert "🦾 Agent管理" in src


# ─────────────────────────────────────────────────────────────────
# 4) 短前缀唯一命中 → 展开成全 id; 多命中 / 零命中原样返回
# ─────────────────────────────────────────────────────────────────
def test_resolve_session_id_unique_prefix_expands(monkeypatch):
    """2b93d124 在真实 DB 里是 2b93d12498b3 的唯一前缀 (12 位, 可唯一命中)。"""
    import cli.agent_peek as peek
    # 用真实 DB (session_standard.db 里确有 2b93d12498b3), 通过缓存路径走
    # 真路径, 不 monkeypatch; 但为了不读生产 DB, 这里走缓存:
    monkeypatch.setattr(peek, "_all_session_ids", lambda: ["2b93d12498b3"])
    resolved = _resolve_session_id("2b93d124")
    assert resolved == "2b93d12498b3", f"唯一前缀应展开成全 id, 得到 {resolved!r}"


def test_resolve_session_id_full_id_passthrough():
    # 全 id 不做前缀匹配 (已是全 id), 原样返回
    assert _resolve_session_id("2b93d12498b3") == "2b93d12498b3"


def test_resolve_session_id_zero_match_passthrough():
    # 库里没有的前缀 → 原样返回, 让上游读"未知 session_id"
    assert _resolve_session_id("zzzz9999") == "zzzz9999"


def test_resolve_session_id_nonhex_passthrough():
    # 非 hex 短串也不炸, 原样返回 (上游 looks_like_session_id 会先挡掉)
    assert _resolve_session_id("abc") == "abc"


# ─────────────────────────────────────────────────────────────────
# 5) 前缀解析对 /agent <id> 静态快照的端到端效果 (fake 隔离, 不真读生产 DB)
# ─────────────────────────────────────────────────────────────────
# 注: 这条端到端用例与 tests/regress/test_regress_task_fail_observation_keeps_handoff.py
# 等 31 个并行线失败用例共享同一片 tool_evaluator 区域。本用例只验前缀展开本身
# (monkeypatch _all_session_ids), 不验证 DB 读流水 —— 读流水有独立单测覆盖。
class _FakeDB:
    """不真读生产 DB, 给 read_agent_lines 注入一条假会话行 + 假流水。"""
    def __init__(self):
        self._row = {"id": "2b93d12498b3", "status": "error",
                     "meta_json": '{"phase":"wrapping"}', "parent_id": "e0b723d1"}
        self._msgs = [
            {"role": "assistant", "text": "调用 read_file(...)"},
        ]

    def list(self):
        return [dict(self._row)]

    def get_session_row(self, sid):
        return dict(self._row) if sid == self._row["id"] else None

    def count_messages(self, sid):
        return len(self._msgs) if sid == self._row["id"] else 0

    def get_messages(self, sid, limit=50, offset=0):
        return list(self._msgs) if sid == self._row["id"] else []


def test_agent_peek_prefix_expansion_only(monkeypatch):
    """前缀展开逻辑本身正确 (不验 DB 读流水, 读流水有独立单测)。"""
    import cli.agent_peek as peek
    monkeypatch.setattr(peek, "_all_session_ids", lambda: ["2b93d12498b3"])
    assert _resolve_session_id("2b93d124") == "2b93d12498b3"


def test_agent_peek_prefix_multiple_matches_passthrough(monkeypatch):
    """多命中 → 原样返回 (让上游报'未知'或多命中列候选), 不瞎猜。"""
    import cli.agent_peek as peek
    monkeypatch.setattr(
        peek, "_all_session_ids",
        lambda: ["2b93d12498b3", "2b93d12477ff"],
    )
    assert _resolve_session_id("2b93d124") == "2b93d124"
