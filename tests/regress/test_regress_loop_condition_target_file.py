"""回归: ⑩ 条件点名的目标文件须盘上现读判定, 不靠 agent 自写正文 / LLM 橡皮图章。

根因 (goal/loop 极限实测 S3-a f077a80d / S3-b f3037184 假 all_done): 条件
「~/Desktop/loop-stress/user_confirm.md 的内容包含『已确认』」跑动时该文件还没
被用户写, agent 正确地「不创建不伪造、报缺失、需要您的确认」收尾 (success=True),
但外层条件核验旧口径只看 tool_results(agent 跑过的) + agent 答案正文, 且 LLM
验收审查 None 也放行 (`if review is not False`) → 从未盘上现读目标文件真身 →
误判 satisfied=True → 假 all_done。

修法 (cli/handlers/loop_handler.py): 条件点名的目标文件, 判定以该文件盘上现读为准
(_condition_target_file 抽路径 + _read_target_file 盘上读):
  - 目标文件不存在 → 确定性未满足 (不放行, 走修复机制等文件真写好);
  - 目标文件存在   → 真身并入审查内容, 且须 LLM 明确 PASS 才放行 (None/FAIL 不放行);
  - 非文件条件      → 维持旧口径 (None 放行, 不误伤)。
本守卫锁两个纯函数 (抽路径 + 盘上读) 的判定; 循环体行为由真机 S3 重跑坐实。

hermetic: 纯函数 + tmp_path 临时文件, 无真 LLM / 无外网 / 不写生产目录。
"""
import asyncio
import os
from types import SimpleNamespace

import pytest

from cli.handlers import loop_handler
from cli.handlers.loop_handler import (
    _condition_target_file,
    _read_target_file,
)
from core.memory import conversation_ledger as cl
from core.multi_agent_v2.agents.loop_manager import LoopManager


# ── _condition_target_file: 抽目标文件路径 token ──

def test_target_file_full_home_path():
    """~/… 完整路径 (S3 现场) 必须抽到整段。"""
    got = _condition_target_file(
        "~/Desktop/loop-stress/user_confirm.md 的内容包含『已确认』"
    )
    assert got == "~/Desktop/loop-stress/user_confirm.md", got


def test_target_file_absolute_path():
    got = _condition_target_file("/abs/proj/out.py 已写入")
    assert got == "/abs/proj/out.py", got


def test_target_file_deep_path_only_full_segment():
    """多级路径抽到整段 (不是只尾段)。"""
    got = _condition_target_file("确认 /a/b/c/d/report.md 生成了")
    assert got == "/a/b/c/d/report.md", got


def test_no_file_token_returns_none():
    """纯链接 / 质量类条件不指向具名文件 → None (维持旧口径, 不误伤)。"""
    assert _condition_target_file("交付的网页包含可访问链接") is None
    assert _condition_target_file("代码质量合格") is None
    assert _condition_target_file("") is None
    assert _condition_target_file(None) is None


def test_numbers_and_bare_relative_not_misread_as_files():
    """正文里的数字 / 百分比 / 裸相对路径 (无 / 或 ~ 前缀) 不误判成文件。"""
    assert _condition_target_file("误报率 3.14 以内") is None
    assert _condition_target_file("50% 用例通过") is None
    assert _condition_target_file("在 src/app.py 里改") is None


def test_markdown_not_truncated_to_markd():
    """.markdown (8 位扩展名) 不被 \\w{1,6} 截成 .markd 而误命中。"""
    assert _condition_target_file("~/docs/README.markdown 已生成") is None


# ── _read_target_file: 盘上现读 ──

def test_read_existing_file(tmp_path):
    p = tmp_path / "user_confirm.md"
    p.write_text("已确认", encoding="utf-8")
    content, exists = _read_target_file(str(p))
    assert exists is True
    assert content == "已确认"


def test_read_missing_file(tmp_path):
    content, exists = _read_target_file(str(tmp_path / "nope.md"))
    assert exists is False
    assert content is None


def test_read_directory_is_not_a_file(tmp_path):
    """目标 token 若实际是目录 → 当「盘上没有」(isfile 判否)。"""
    d = tmp_path / "some_dir.md"
    d.mkdir()
    content, exists = _read_target_file(str(d))
    assert exists is False
    assert content is None


def test_read_expanduser_tilde(tmp_path, monkeypatch):
    """~/ 路径经 expanduser 落到真实盘 (monkeypatch 指向 tmp 假 HOME, 隔离)。"""
    p = tmp_path / "user_confirm.md"
    p.write_text("ok", encoding="utf-8")

    def fake_expanduser(x):
        x = str(x)
        return (str(tmp_path) + x[1:]) if x.startswith("~") else x

    monkeypatch.setattr(os.path, "expanduser", fake_expanduser)
    content, exists = _read_target_file("~/user_confirm.md")
    assert exists is True
    assert content == "ok"


# ── 循环级集成：目标文件缺席/在场时 _run_loop_iterations 的判定（驱动真函数） ──

@pytest.fixture()
def ledger_env(tmp_path, monkeypatch):
    """账本根指到 tmp_path，绝不碰 ~/.xiaolei/。"""
    root = tmp_path / "history"
    monkeypatch.setattr(cl, "HISTORY_ROOT", root)
    return root


def test_absent_target_file_blocks_fake_all_done(ledger_env, tmp_path, monkeypatch):
    """⑩ 核心：目标文件盘上不存在 → 确定性未满足，绝不走 LLM 橡皮图章。

    旧 bug：S3-a 场景 user_confirm.md 还没被用户写，内层 agent 正确收尾
    「需要您的确认」，但外层只看 agent 自写正文 + None 放行 → 假 all_done。
    修后：抽到目标文件 token 但盘上没有 → 直接 continue（不满足），LLM 审查
    根本不该被调用（那正是旧的误放路径）。
    """
    target = tmp_path / "user_confirm.md"  # 故意不创建
    cond = f"{target} 的内容包含『已确认』"
    monkeypatch.setattr(loop_handler, "verification_issue", lambda ctx, ans: None)
    review_calls = []

    async def _review(desc, content):
        review_calls.append((desc, content))
        return True  # 即便 LLM 说好，缺席的目标文件也必须先短路

    monkeypatch.setattr(loop_handler, "_acceptance_review", _review)

    def fake_run_react(*args, **kwargs):
        return {"success": True, "answer": "需要您的确认", "tool_results": []}

    lm = LoopManager("u-absent", "s-absent")
    lm.start_loop(["读 " + str(target)], [cond], max_iterations=1)
    cli = SimpleNamespace(user_id="u-absent", session_id="s-absent")
    asyncio.run(loop_handler._run_loop_iterations(cli, lm, fake_run_react))

    assert review_calls == [], "目标文件不存在时绝不应走 LLM 验收审查（旧 bug 根源）"
    assert lm.exit_reason != "all_done", "缺席目标文件不得判 all_done（⑩ 假 all_done 根因）"


def test_present_target_file_all_done_and_review_sees_real_body(
    ledger_env, tmp_path, monkeypatch
):
    """⑩ 正例：目标文件在盘上且内容对 → 真身并入审查证据 → all_done。

    关键断言：审查拿到的 content 必须含盘上真身（『已确认』正文 + 📄 标记），
    不是只含 agent 自写答案 —— 这是「条件满足须以目标文件盘上现读为准」。
    """
    target = tmp_path / "user_confirm.md"
    target.write_text("# 用户确认\n已确认\n", encoding="utf-8")
    cond = f"{target} 的内容包含『已确认』"
    monkeypatch.setattr(loop_handler, "verification_issue", lambda ctx, ans: None)
    review_calls = []

    async def _review(desc, content):
        review_calls.append((desc, content))
        return True

    monkeypatch.setattr(loop_handler, "_acceptance_review", _review)

    def fake_run_react(*args, **kwargs):
        return {"success": True, "answer": "已确认", "tool_results": []}

    lm = LoopManager("u-present", "s-present")
    lm.start_loop(["读 " + str(target)], [cond], max_iterations=1)
    cli = SimpleNamespace(user_id="u-present", session_id="s-present")
    asyncio.run(loop_handler._run_loop_iterations(cli, lm, fake_run_react))

    assert len(review_calls) == 1, "目标文件在场时须恰好交 LLM 审查一次"
    _d, content = review_calls[0]
    assert "已确认" in content, "审查证据必须含目标文件盘上真身"
    assert "📄 目标文件" in content, "盘上现读标记必须在审查内容里"
    assert lm.done is True and lm.exit_reason == "all_done"


def test_present_target_file_review_fail_not_satisfied(ledger_env, tmp_path, monkeypatch):
    """⑩ 负例：目标文件在但 LLM 判 FAIL（内容不对）→ 不满足（不再橡皮图章放行）。

    文件条件是「须 LLM 明确 True 才放行」；None/FAIL 都保持未满足（⑩ 是误放
    方向，保守即不放行）。旧代码对文件/非文件条件 None 一律放行。
    """
    target = tmp_path / "user_confirm.md"
    target.write_text("未确认", encoding="utf-8")  # 内容确实没有「已确认」
    cond = f"{target} 的内容包含『已确认』"
    monkeypatch.setattr(loop_handler, "verification_issue", lambda ctx, ans: None)

    async def _review(desc, content):
        return False  # LLM 据盘上真身判：内容没「已确认」

    monkeypatch.setattr(loop_handler, "_acceptance_review", _review)

    def fake_run_react(*args, **kwargs):
        return {"success": True, "answer": "已确认", "tool_results": []}

    lm = LoopManager("u-fail", "s-fail")
    lm.start_loop(["读 " + str(target)], [cond], max_iterations=1)
    cli = SimpleNamespace(user_id="u-fail", session_id="s-fail")
    asyncio.run(loop_handler._run_loop_iterations(cli, lm, fake_run_react))

    assert lm.exit_reason != "all_done", "LLM 判 FAIL 的文件条件不得放行"


if __name__ == "__main__":
    import sys
    sys.exit(__import__("pytest").main([__file__, "-v"]))
