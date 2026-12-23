"""回归守卫: 命令参数不能再丢 `remaining`（7 处）+ `/skill` 的 `target` 未赋值。

## 两个根因 (2026-10-19, 真 CLI 冒烟 + 全仓审计)

**B) 拼参只取 `action + params`，把 `remaining` 丢了。**
真解析器把**第一个 token** 放进 `action`、**其余**放进 `remaining`：

```
/profile edit 喜欢简洁回答  →  action='edit',      remaining='喜欢简洁回答'   ← 内容全丢
/ledger   修复 编辑        →  action='修复',      remaining='编辑'
/sessions 修复 编辑        →  action='修复',      remaining='编辑'
/recall   百度热搜 修复     →  action='百度热搜',  remaining='修复'
```

`session_handler.py` 里 7 处（compress / ledger / sessions / recall / profile /
skill / mode）都是这么拼的。最狠的是 `/profile edit <内容>`：正文全丢，只打印
"用法"，**偏好根本记不进去**。
修法：全部收敛到 `_joined_command_args()`（action + remaining + params）。
另：`/sessions <多词>` 的过滤从"整串子串匹配"改成"**每个词都要命中 (AND)**" ——
否则"修复 编辑"作为整串几乎匹配不到任何会话，比只搜第一个词还糟。

**B′) 顺带挖到的第二层：`/profile edit` 就算正文不丢也写不进去。**
`up.add_fact(body, kind="preference")` —— 真实签名是
`add_fact(content, category=...)`，**没有 `kind`** → `TypeError`；
而那句 `except Exception:` 把真错误吞成"当前 UserProfile 不支持写入"。
于是这条命令**从来没写成功过**，只是没人看得出来（正文丢了 → 走不到那一行）。
修法：走专门的 `add_preference(body)`，只在 `AttributeError`（旧版本无此方法）时
降级，**其它异常照实报**；返回值 `None`（被 `_is_trivial` 门控拦下）也不再谎报成功。

**C) `handle_skill` 里 `target` 从来没被赋值** → 裸 `/skill` 与 `/skill <名>` 必崩
（`NameError: name 'target' is not defined`；`/skill reload` 因提前 return 才幸免）。
根因与 B 不同（不是丢参数，是变量没赋值），只是同一轮审计里一起发现的。
"""

import pytest
from unittest.mock import MagicMock

from cli.command_parser import CommandParser
from cli.handlers.session_handler import SessionHandler


@pytest.fixture
def handler():
    cli = MagicMock()
    cli.session_id = ""
    cli.chat_history = []
    cli.user_id = "test_user"
    return SessionHandler(cli)


def _parse(s: str):
    """一律走真解析器 —— 手搓 ParsedCommand 正是当初漏掉这些 bug 的原因"""
    return CommandParser().parse(s)


# ── B) /profile edit <内容>: 正文不能再丢 ─────────────────────────────────────

def test_profile_edit_really_persists(handler, monkeypatch, tmp_path):
    """真链路: `/profile edit 喜欢简洁回答` 必须**落进 preferences** (不是只打印成功)

    这是本组的核心断言 —— 光断言"正文传到了 handler"不够: 原先正文没丢的话,
    下一层 `add_fact(body, kind="preference")` 也会因 `kind` 参数不存在而 TypeError,
    被裸 `except` 吞成"当前 UserProfile 不支持写入"。所以必须**走真实 UserProfile**。
    """
    from core.memory import user_profile as up_mod

    monkeypatch.setattr(up_mod, "data_path", lambda name: tmp_path / name)
    monkeypatch.setattr(up_mod, "_profiles", {})          # 清单例缓存, 免跨用例串味
    monkeypatch.setattr(handler.cli, "user_id", "regress_user")

    handler.handle_profile(_parse("/profile edit 喜欢简洁回答"))

    prof = up_mod.get_user_profile("regress_user")
    assert [p["content"] for p in prof.preferences] == ["喜欢简洁回答"]


def test_profile_edit_calls_real_api_with_full_body(handler, monkeypatch, capsys):
    """钉住真实 API 形状: 必须调 `add_preference(<整句>)`。

    不许再出现 `add_fact(body, kind=...)` —— 真实签名是
    `add_fact(content, category=...)`, 没有 `kind` (这就是当初静默失败的根因)。
    """
    calls = []

    class _FakeProfile:
        def add_preference(self, content):
            calls.append(content)
            return "fid"

    monkeypatch.setattr("core.memory.user_profile.get_user_profile",
                        lambda uid: _FakeProfile())

    handler.handle_profile(_parse("/profile edit 喜欢简洁回答"))
    out = capsys.readouterr().out

    assert "用法" not in out, "正文被吞了 → 只打印了用法提示"
    assert calls == ["喜欢简洁回答"]
    assert "已记录偏好" in out


def test_profile_edit_gate_rejected_is_not_claimed_as_saved(handler, monkeypatch, capsys):
    """写入门控拦下 (返回 None) 时**不能**谎报成功 (老代码只看有没有抛异常)"""
    monkeypatch.setattr("core.memory.user_profile.get_user_profile",
                        lambda uid: MagicMock(add_preference=lambda body: None))

    handler.handle_profile(_parse("/profile edit 帮我查一下天气"))
    out = capsys.readouterr().out

    assert "已记录偏好" not in out, "被门控拦了却报告'已记录偏好'"
    assert "未记录" in out


def test_profile_edit_write_error_is_surfaced_not_swallowed(handler, monkeypatch, capsys):
    """真异常必须报出来 —— 裸 `except Exception` 吞错误正是这个 bug 藏这么久的原因"""
    def _boom(body):
        raise TypeError("add_preference() got an unexpected keyword argument")

    monkeypatch.setattr("core.memory.user_profile.get_user_profile",
                        lambda uid: MagicMock(add_preference=_boom))

    handler.handle_profile(_parse("/profile edit 喜欢简洁回答"))
    out = capsys.readouterr().out

    assert "已记录偏好" not in out
    assert "TypeError" in out, "真错误被吞了 (又回到裸 except?)"


def test_profile_edit_without_body_still_prints_usage(handler, monkeypatch, capsys):
    """`/profile edit` 没有正文时依旧提示用法 (别把空正文当真写进去)"""
    monkeypatch.setattr("core.memory.user_profile.get_user_profile",
                        lambda uid: MagicMock())
    handler.handle_profile(_parse("/profile edit"))
    assert "用法" in capsys.readouterr().out


# ── B) /recall <多词>: 整句都要进检索 ───────────────────────────────────────

def test_recall_passes_full_query_from_real_parser(handler, monkeypatch, capsys):
    """`/recall 百度热搜 修复` → 检索用的是整句, 不是只有第一个词"""
    queries = []

    class _FakeIndex:
        def search(self, q, top_k=5):
            queries.append(q)
            return []

    monkeypatch.setattr("core.memory.session_vector_index.get_session_index",
                        lambda: _FakeIndex())

    handler.handle_recall(_parse("/recall 百度热搜 修复"))
    capsys.readouterr()

    assert queries == ["百度热搜 修复"], f"检索词被截断: {queries!r}"


# ── B) /sessions <多词>: 每个词都要命中 (AND) ────────────────────────────────

def test_sessions_multiterm_filter_is_and(tmp_path, capsys):
    """`/sessions 修复 编辑` → 同时含"修复"和"编辑"的才留下

    (2026-10-19 迁移) `/sessions` 已从 `sessions/index.json` 老账本统一到
    sessions 表 (与 `/switch` 同源), 所以这里改成**造真会话行**, 而不是
    monkeypatch `get_recent_sessions` 喂假 dict —— 那条路已经拦不到数据了
    (假数据永远为空 → 断言会"假绿")。
    """
    from core.conversation_threads import ConversationThreadManager
    from core.memory.session_db_standard import StandardSessionDB

    db = StandardSessionDB(db_path=str(tmp_path / "s.db"))
    for sid, title in (("sess1aaa", "修复编辑工具"),      # 两词都有 → 留
                       ("sess2bbb", "只修复了别的东西"),   # 缺"编辑" → 去
                       ("sess3ccc", "编辑了一下文档")):    # 缺"修复" → 去
        db.upsert(sid, status="complete", meta={"task": title})
        db.record_message(sid, "user", title)
        db.record_message(sid, "assistant", "好")

    cli = MagicMock()
    cli.session_id = ""
    cli.chat_history = []
    cli.user_id = "test_user"
    cli.thread_manager = ConversationThreadManager(db=db)
    handler = SessionHandler(cli)

    handler.handle_sessions(_parse("/sessions 修复 编辑"))
    out = capsys.readouterr().out

    assert "sess1aaa" in out
    assert "sess2bbb" not in out and "sess3ccc" not in out, "多词没按 AND 过滤 (第二个词丢了?)"


# ── B) /ledger <多词> ───────────────────────────────────────────────────────

def test_ledger_keyword_keeps_all_words(handler, monkeypatch, capsys):
    """`/ledger 修复 编辑` → 搜索关键词是整句"""
    keywords = []
    monkeypatch.setattr("core.memory.conversation_ledger.search",
                        lambda kw, user_id="", limit=0: keywords.append(kw) or [])

    handler.handle_ledger(_parse("/ledger 修复 编辑"))
    capsys.readouterr()

    assert keywords == ["修复 编辑"], f"关键词被截断: {keywords!r}"


def test_ledger_write_verb_still_works(handler, monkeypatch, capsys):
    """回归: `/ledger write` 仍然走"工具写类流水"那一支"""
    keywords = []
    monkeypatch.setattr("core.memory.conversation_ledger.search",
                        lambda kw, user_id="", limit=0: keywords.append(kw) or [])

    handler.handle_ledger(_parse("/ledger write"))
    out = capsys.readouterr().out

    assert keywords and keywords[0] == "write_file"
    assert "工具写类流水" in out


# ── C) /skill 不能再崩 ──────────────────────────────────────────────────────

def test_skill_bare_does_not_crash(handler, monkeypatch, capsys):
    """裸 `/skill`(列全部) 原先 NameError —— 现在必须能列出"""
    monkeypatch.setattr("core.multi_agent_v2.skills.skill_loader.discover_skills",
                        lambda *a, **k: {"analyze": MagicMock(description="d", location="l")})
    handler.handle_skill(_parse("/skill"))
    out = capsys.readouterr().out
    assert "Skill" in out


def test_skill_named_does_not_crash(handler, monkeypatch, capsys):
    """`/skill <名>`(看单个) 原先 NameError —— 现在必须能显示该 skill"""
    info = MagicMock(description="分析代码库", location="/tmp/SKILL.md")
    monkeypatch.setattr("core.multi_agent_v2.skills.skill_loader.discover_skills",
                        lambda *a, **k: {"analyze": info})

    handler.handle_skill(_parse("/skill analyze"))
    out = capsys.readouterr().out

    assert "analyze" in out
    assert "分析代码库" in out


def test_skill_unknown_name_reports_not_found(handler, monkeypatch, capsys):
    monkeypatch.setattr("core.multi_agent_v2.skills.skill_loader.discover_skills",
                        lambda *a, **k: {"analyze": MagicMock()})
    handler.handle_skill(_parse("/skill 不存在"))
    assert "未找到 Skill" in capsys.readouterr().out


def test_skill_list_alias_lists_all(handler, monkeypatch, capsys):
    """2026-11-14: 帮助里写了 `/skill list`，旧实现把它当"叫 list 的 Skill"查 →
    永远"未找到"。list/ls 必须等价于裸 /skill。"""
    monkeypatch.setattr("core.multi_agent_v2.skills.skill_loader.discover_skills",
                        lambda *a, **k: {"analyze": MagicMock(description="分析", location="l")})
    handler.handle_skill(_parse("/skill list"))
    out = capsys.readouterr().out
    assert "未找到" not in out
    assert "analyze" in out


def test_skill_listing_points_at_external_dir(handler, monkeypatch, capsys):
    """列 Skill 时必须告诉用户新装放哪（外置 ~/.xiaolei/skills）。"""
    monkeypatch.setattr("core.multi_agent_v2.skills.skill_loader.discover_skills",
                        lambda *a, **k: {"analyze": MagicMock(description="分析", location="l")})
    handler.handle_skill(_parse("/skill"))
    assert "~/.xiaolei/skills" in capsys.readouterr().out
