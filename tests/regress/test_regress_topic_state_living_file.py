"""回归守卫: 主题活状态层 (topic_state) — 对齐 CC "状态 vs 日志" 哲学 P0 层.

现场/背景 (2026-11-16 → 2026-11-17): Hermes 执行记录是日期切片日志 (取证),
缺 CC 式的"一条主题线=一个原地更新的活状态文件"层 (交接)。topic_state 补齐:
  - 一条主题线 = 一个 state.md (8 分节: 当前真值/根因/已改文件/验证结果/
    遗留项/坑/可复用资产/显式纠错), 原地 upsert 不覆盖;
  - frontmatter 机器信封 (originSessionId 跨会话双向溯源 + modified 判新旧);
  - 薄索引 MEMORY.md 一行指针;
  - 显式纠错原语 (旧结论被推翻 → 原地标"原判定 → 修正 → 原因", 不毒化下游)。

本守卫钉死以上行为, 防止未来改动悄悄退化 (例如 upsert 变成覆盖写、
索引变胖回退成全文转储、纠错分节被吞)。
"""
from __future__ import annotations

import pytest

from core.memory import topic_state as ts


@pytest.fixture()
def topics_env(tmp_path, monkeypatch):
    """把主题层根目录指到 tmp (不写生产数据目录)."""
    root = tmp_path / "memory"
    monkeypatch.setattr(ts, "MEMORY_ROOT", root)
    monkeypatch.setattr(ts, "TOPICS_DIR", root / "topics")
    monkeypatch.setattr(ts, "INDEX_PATH", root / "MEMORY.md")
    return root


def test_set_creates_state_with_frontmatter(topics_env):
    t = ts.set_topic(
        "tui-spinner",
        name="TUI spinner 糊输入框",
        description="spinner 画 \r 帧糊进输入行",
        type_="bug",
        origin_session_id="896351f8",
        status="active",
        next_step="加回归守卫",
        sections={"## 当前真值": "已修 (2026-10-30)", "## 根因": "帧写当前光标行"},
    )
    sp = ts._state_path("tui-spinner")
    assert sp.exists()
    text = sp.read_text(encoding="utf-8")
    # frontmatter 机器信封四要素
    assert "name: TUI spinner 糊输入框" in text
    assert "originSessionId: 896351f8" in text
    assert "modified:" in text
    assert "next_step: 加回归守卫" in text
    # 分节内容落盘
    assert "## 当前真值" in text
    assert "已修 (2026-10-30)" in text
    assert t["originSessionId"] == "896351f8"


def test_get_roundtrip_all_sections(topics_env):
    ts.set_topic("t", name="t", sections={
        "## 当前真值": "done",
        "## 根因": "r",
        "## 已改文件": "a.py",
        "## 验证结果": "PASS",
        "## 遗留项": "x",
        "## 坑 (PITs)": "p",
        "## 可复用资产": "s",
        "## 显式纠错": "c",
    })
    got = ts.get_topic("t")
    assert got is not None
    for head, val in [
        ("## 当前真值", "done"), ("## 根因", "r"), ("## 已改文件", "a.py"),
        ("## 验证结果", "PASS"), ("## 遗留项", "x"), ("## 坑 (PITs)", "p"),
        ("## 可复用资产", "s"), ("## 显式纠错", "c"),
    ]:
        assert got["sections"].get(head, "").strip() == val, head


def test_merge_upsert_keeps_other_fields(topics_env):
    ts.set_topic("m", name="m", description="orig",
                 sections={"## 当前真值": "v1", "## 根因": "root"})
    # 只改 next_step + 当前真值 → 原 description/根因 必须还在 (原地更新语义)
    ts.set_topic("m", next_step="下一步",
                 sections={"## 当前真值": "v2"}, merge=True)
    got = ts.get_topic("m")
    assert got["description"] == "orig"
    assert got["next_step"] == "下一步"
    assert got["sections"]["## 当前真值"].strip() == "v2"
    assert got["sections"]["## 根因"].strip() == "root"


def test_full_rewrite_clears_old_sections(topics_env):
    ts.set_topic("w", name="w", sections={"## 当前真值": "v1"})
    ts.set_topic("w", name="w2", sections={"## 根因": "fresh"}, merge=False)
    got = ts.get_topic("w")
    assert got["name"] == "w2"
    assert got["sections"]["## 当前真值"] == ""      # 旧分节被清
    assert got["sections"]["## 根因"].strip() == "fresh"


def test_get_missing_returns_none(topics_env):
    assert ts.get_topic("no-such-topic") is None


def test_append_pit_accumulates(topics_env):
    ts.set_topic("p", name="p")
    ts.append_pit("p", "裸 ESC 挂起等 auto-flush")
    ts.append_pit("p", "别写固定 sleep, 要轮询状态谓词")
    pits = ts.get_topic("p")["sections"]["## 坑 (PITs)"]
    assert "裸 ESC 挂起等 auto-flush" in pits
    assert "别写固定 sleep, 要轮询状态谓词" in pits
    # 顺序保留 (后追加的在后面)
    assert pits.index("裸 ESC") < pits.index("别写固定")
    assert ts.append_pit("missing", "x") is None


def test_correct_writes_explicit_correction(topics_env):
    ts.set_topic("c", name="c", sections={"## 当前真值": "旧判定 A"})
    ts.correct("c", "A 是根因", "B 才是根因", "实测 A 路径从不走")
    corr = ts.get_topic("c")["sections"]["## 显式纠错"]
    assert "原判定: A 是根因" in corr
    assert "修正为: B 才是根因" in corr
    assert "原因: 实测 A 路径从不走" in corr
    assert ts.correct("missing", "o", "n", "r") is None


def test_list_topics_sorted_by_modified_desc(topics_env):
    ts.set_topic("aaa", name="aaa")
    import time
    time.sleep(1.1)   # 保证 modified 秒级可区分
    ts.set_topic("zzz", name="zzz")
    items = ts.list_topics()
    slugs = [t["slug"] for t in items]
    assert slugs[0] == "zzz"           # 最新在前
    assert "aaa" in slugs


def test_refresh_index_thin_pointer_line(topics_env):
    ts.set_topic("kb", name="知识蒸馏", next_step="补测试",
                 sections={"## 当前真值": "3 层齐了",
                           "## 根因": "非常长的细节" * 30})
    text = ts.refresh_index()
    assert (ts.INDEX_PATH).exists()
    assert "知识蒸馏" in text                     # 人类可读 name 进索引
    assert "kb" in text                          # slug 指针
    assert "补测试" in text                      # 一行指针带下一步
    assert "3 层齐了" in text                    # 一行现状允许 (这正是薄索引设计)
    assert "非常长的细节" not in text            # 叶子分节全文不许灌进索引


def test_slug_sanitized(topics_env):
    t = ts.set_topic("TUI/Spinner:糊输入框?", name="x")
    assert "/" not in t["slug"] and ":" not in t["slug"]
    assert ts.get_topic(t["slug"]) is not None
