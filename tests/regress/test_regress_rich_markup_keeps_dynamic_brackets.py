r"""回归守卫: 动态文本里的方括号不能被 rich 当成样式标记吃掉 (2026-10-19)。

## 怎么发现的

做"`/sessions` 与 `/switch` 统一"时跑真 CLI 冒烟, 发现 `/sessions --index` 打出的
状态标签**整个不见了**:

    · 2026-10-17_000355_你好    你好        ← 本该是 `· ... [completed] 你好`

复现实验 (print_info 里的 markup):

    [1] [12] [ 1] [1/3] [2] [255] [未完成] [名称]   → 原样保留
    [completed] [error] [ok] [info] [empty]          → **被静默删掉**
    [preference] [fact] [running] [active] [done]    → **被静默删掉**

规律: rich 把 `[小写单词]` 当**样式名**, 认不出来就丢掉 (中文/数字开头不算样式,
所以 `[未完成]` `[2]` 侥幸没事)。于是 `print_info` 里凡是 `[{动态}]` 或正文可能
带方括号的地方, 都可能**静默吞字** —— 用户看到的是残缺信息, 还没有报错。

## 修法

动态内容一律过 `rich.markup.escape()` (实测 `escape("[completed]")` →
`\[completed]` → 渲染出 `[completed]`)。静态中文标签 (`[未完成]`) 本来就没问题。

## 影响面 (本轮排查)

- `cli/handlers/session_handler.py`: 会话列表 / `--index` / `/recall` / `/profile`
- 其它打印点要么是**颜色常量** (`[{BOLD}]`), 要么是**数字** (`[1/3]`, `[{i:>2}]`)
  —— 这两类不受影响, 不动
- `cli/smart_agent_v2.py` 的 `[{mode}]` (mode=parallel/pipeline, 全小写) 同样会中招,
  但该模块**全仓库无人引用** (演示残留), 本轮不动, 记录在案
"""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from rich.markup import escape

from cli.colors import print_info
from cli.command_parser import CommandParser
from cli.handlers.session_handler import SessionHandler
from core.conversation_threads import ConversationThreadManager
from core.memory.session_db_standard import StandardSessionDB


def _parse(s: str):
    return CommandParser().parse(s)


@pytest.fixture
def db(tmp_path):
    return StandardSessionDB(db_path=str(tmp_path / "s.db"))


@pytest.fixture
def cli(db):
    c = MagicMock()
    c.session_id = ""
    c.chat_history = []
    c.user_id = "test_user"
    c.thread_manager = ConversationThreadManager(db=db)
    return c


@pytest.fixture
def handler(cli):
    return SessionHandler(cli)


# ── 0) 先钉住"bug 本身": 不 escape 会被吃掉 ─────────────────────────────────

def test_rich_eats_bare_lowercase_word_tag(capsys):
    """这是**前提**, 不是要修的东西 —— 证明 escape() 有必要。"""
    print_info("  X [completed] Y")
    assert "completed" not in capsys.readouterr().out, \
        "rich 不吃 [小写单词] 了? 那本守卫的前提变了, 重新评估 escape 是否还需要"

    print_info("  X " + escape("[completed]") + " Y")
    assert "[completed]" in capsys.readouterr().out, "escape() 没保住方括号"


# ── 1) /sessions --index: 状态标签要看得见 ──────────────────────────────────

def test_legacy_index_status_tag_visible(handler, monkeypatch, tmp_path, capsys):
    import json

    import core.memory.session_manager as sm

    root = tmp_path / "sessions"
    root.mkdir()
    (root / "index.json").write_text(json.dumps({
        "2026-10-16_235024_echo": {
            "session_id": "2026-10-16_235024_echo",
            "task": "打个招呼",
            "status": "completed",          # ← 全小写, 不加 escape 会被吞
            "created_at": "2026-10-16T23:50:24",
        }
    }, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(sm, "session_root", lambda: root)

    handler.handle_sessions(_parse("/sessions --index"))
    out = capsys.readouterr().out

    assert "[completed]" in out, "老账本的状态标签又被 rich 吃了"


# ── 2) 会话列表: 任务名里的方括号 (数据相关, 最阴) ──────────────────────────

def test_session_title_with_brackets_is_not_eaten(handler, db, capsys):
    """任务名 "修复 [bug] 闪退" —— 不加 escape 的话 `[bug]` 会凭空消失。"""
    db.upsert("brk11111", status="interrupted", meta={"task": "修复 [bug] 闪退"})
    db.record_message("brk11111", "user", "修复 [bug] 闪退")

    handler.handle_switch(_parse("/switch --list"))
    out = capsys.readouterr().out

    assert "[bug]" in out, "任务名里的方括号被 rich 吃了"


def test_switch_not_found_candidate_keeps_label(handler, db, capsys):
    """/switch <不存在的 id> 会列最近 5 条, 那行的状态标签也要看得见。"""
    db.upsert("abc11111", status="complete", meta={"task": "干完的活"})
    db.record_message("abc11111", "user", "干完的活")

    handler.handle_switch(_parse("/switch 完全不存在"))
    out = capsys.readouterr().out

    assert "[已完成]" in out


# ── 3) /recall: 分数标签 + 标题里的方括号 ───────────────────────────────────

def test_recall_keeps_score_tag_and_title_brackets(handler, monkeypatch, capsys):
    class _FakeIndex:
        def search(self, q, top_k=5):
            return [{"session_id": "sess9999", "score": 0.812, "title": "修 [linter] 报错"}]

    monkeypatch.setattr("core.memory.session_vector_index.get_session_index",
                        lambda: _FakeIndex())

    handler.handle_recall(_parse("/recall linter"))
    out = capsys.readouterr().out

    assert "[0.812]" in out, "相似度标签没了"
    assert "[linter]" in out, "标题里的方括号被吃了"


# ── 4) /profile: kind 标签 (preference/fact 都是全小写单词) ─────────────────

def test_profile_keeps_kind_tag(handler, monkeypatch, capsys):
    fake = SimpleNamespace(_data={
        "facts": [{"text": "用户偏好简洁回答", "kind": "preference"}],
        "preferences": [],
    })
    monkeypatch.setattr("core.memory.user_profile.get_user_profile", lambda uid: fake)

    handler.handle_profile(_parse("/profile"))
    out = capsys.readouterr().out

    assert "[preference]" in out, "画像的 kind 标签被 rich 吃了"
