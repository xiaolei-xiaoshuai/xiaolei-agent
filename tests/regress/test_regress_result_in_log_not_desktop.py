"""回归守卫: 收尾默认把完整答复打进执行日志，不再落桌面 v2_result.txt (2026-12-13 用户拍板)。

## 现场 / 理由

`~/Desktop/v2_result.txt` 每轮收尾都覆盖写同一个文件 —— 外层循环 3 轮跑完
只剩最后一轮的，用户想回看「每一步的结果」根本不可能；主会话与 btw/编排
历史还互抢同一文件。用户拍板：改直接显示到 cli.py 执行日志上（每轮各占
一段，天然不互相覆盖），桌面文件默认不写。

## 语义

- 默认（未设 `XIAOLEI_DESKTOP_RESULT`）= 日志模式：不落任何桌面文件，
  完整答复经 `_print_final_answer_to_log` 打进 stdout（TUI 下走日志桥进日志区）；
  P0-1.C 拒收防线不变：raw JSON chunk 拒收 = 清 ctx.final_answer + WARN，
  日志模式下不再落 v2_result_rejected.txt。
- `XIAOLEI_DESKTOP_RESULT=1`（或 true/yes/on）= 回滚旧行为：写
  v2_result.txt / 拒收写 v2_result_rejected.txt。
- 既有跳过分支（子代理 / workflow 节点 / btw 会话 / 规划模式）先于模式
  判断，两种模式下都恒 ""。
- `chat_handler._clip_for_screen` 默认完全不截断（2026-12-13 用户拍板
  「截断了我还看啥」）；仅显式 limit>0 截断，其尾部提示语读同一开关。
"""

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from core.multi_agent_v2.agents.middleware import RunContext  # noqa: E402
from core.multi_agent_v2.agents import react_core  # noqa: E402

_ANSWER = "这是外层循环第 1 轮收尾的完整答复，足够长（>=50 字）以触发收尾处置。"


def _ctx(answer=_ANSWER):
    ctx = RunContext(task_description="收尾测试")
    ctx.final_answer = answer
    return ctx


def _clear_env(monkeypatch):
    monkeypatch.delenv("XIAOLEI_DESKTOP_RESULT", raising=False)


def test_default_is_log_mode_no_desktop_file(tmp_path, monkeypatch, capsys):
    _clear_env(monkeypatch)
    assert not react_core._desktop_result_file_enabled()
    ctx = _ctx()
    path = react_core._save_final_answer_to_desktop(ctx, desktop_dir=str(tmp_path))
    assert path == "", "日志模式不写文件，返回必须是空串"
    assert not (tmp_path / "v2_result.txt").exists()
    assert not (tmp_path / "v2_result_rejected.txt").exists()
    out = capsys.readouterr().out
    assert _ANSWER in out, "完整答复必须原样打进执行日志"
    assert "完整答复" in out


def test_log_mode_keeps_answer_on_ctx(tmp_path, monkeypatch, capsys):
    """日志模式只打印不清答案（区别于拒收路径）。"""
    _clear_env(monkeypatch)
    ctx = _ctx()
    react_core._save_final_answer_to_desktop(ctx, desktop_dir=str(tmp_path))
    assert ctx.final_answer == _ANSWER


def test_raw_json_chunk_rejected_in_log_mode_no_file(tmp_path, monkeypatch, capsys):
    """P0-1.C 拒收防线在日志模式下同样生效，且不再落桌面排障文件。"""
    _clear_env(monkeypatch)
    ctx = _ctx(answer=react_core._JSON_EMPTY_REPLY)
    path = react_core._save_final_answer_to_desktop(ctx, desktop_dir=str(tmp_path))
    assert path == ""
    assert not (tmp_path / "v2_result_rejected.txt").exists()
    assert ctx.final_answer == "", "拒收必须同步清掉 ctx.final_answer（防坏答案流入终端）"
    out = capsys.readouterr().out
    assert _ANSWER not in out and "完整答复（" not in out


def test_raw_json_chunk_rejected_in_legacy_mode_still_writes_file(tmp_path, monkeypatch):
    """回滚开关下 P0-1.C 旧行为不变：落 v2_result_rejected.txt 排障块。"""
    _clear_env(monkeypatch)
    monkeypatch.setenv("XIAOLEI_DESKTOP_RESULT", "1")
    ctx = _ctx(answer=react_core._JSON_EMPTY_REPLY)
    path = react_core._save_final_answer_to_desktop(ctx, desktop_dir=str(tmp_path))
    assert path == ""
    assert (tmp_path / "v2_result_rejected.txt").exists()
    assert ctx.final_answer == ""


def test_legacy_env_writes_file(tmp_path, monkeypatch, capsys):
    """XIAOLEI_DESKTOP_RESULT=1 回滚：写 v2_result.txt + 旧提示语。"""
    _clear_env(monkeypatch)
    monkeypatch.setenv("XIAOLEI_DESKTOP_RESULT", "1")
    assert react_core._desktop_result_file_enabled()
    ctx = _ctx()
    path = react_core._save_final_answer_to_desktop(ctx, desktop_dir=str(tmp_path))
    assert path == str(tmp_path / "v2_result.txt")
    assert _ANSWER in Path(path).read_text(encoding="utf-8")
    out = capsys.readouterr().out
    assert "Saved result to" in out


def test_skip_branches_precede_mode(tmp_path, monkeypatch, capsys):
    """子代理 / 规划模式跳过分支必须先于模式判断（两种模式都恒 ""）。"""
    _clear_env(monkeypatch)
    for enabled in ("", "1"):
        if enabled:
            monkeypatch.setenv("XIAOLEI_DESKTOP_RESULT", "1")
        else:
            monkeypatch.delenv("XIAOLEI_DESKTOP_RESULT", raising=False)
        ctx = _ctx()
        ctx._is_subagent = True
        assert react_core._save_final_answer_to_desktop(ctx, desktop_dir=str(tmp_path)) == ""

        ctx2 = _ctx()
        ctx2.plan_only_mode = True
        assert react_core._save_final_answer_to_desktop(ctx2, desktop_dir=str(tmp_path)) == ""
    assert not (tmp_path / "v2_result.txt").exists(), "跳过分支两种模式都不得落文件"


def test_clip_for_screen_default_full_explicit_limit_hint(monkeypatch):
    """2026-12-13 用户拍板：默认（limit=0）屏幕显示不截断、无提示语；
    调用方显式传 limit>0 才截断 + 自然断点 + 去向提示（提示语随
    XIAOLEI_DESKTOP_RESULT 开关，单一来源 react_core._desktop_result_file_enabled）。"""
    from cli.handlers import chat_handler

    long_text = "行\n" * 3000
    _clear_env(monkeypatch)
    out = chat_handler._clip_for_screen(long_text)
    assert out == long_text, "默认必须全量显示，不许截断"

    out2 = chat_handler._clip_for_screen(long_text, limit=200)
    assert len(out2) < len(long_text) and "已打进执行日志" in out2, "显式 limit 截断且默认提示指向日志"

    monkeypatch.setenv("XIAOLEI_DESKTOP_RESULT", "1")
    out3 = chat_handler._clip_for_screen(long_text, limit=200)
    assert "v2_result.txt" in out3, "回滚态显式 limit 提示指回桌面文件"


def test_source_guard_single_call_site():
    """接线结构守卫：收尾咽喉仍走 _save_final_answer_to_desktop 单一处置点，
    且处置前保留 50 字门槛 + 主代理限定。"""
    src = (REPO_ROOT / "core/multi_agent_v2/agents/react_core.py").read_text(
        encoding="utf-8")
    assert "_save_final_answer_to_desktop(ctx)" in src
    assert "ctx.final_answer and len(ctx.final_answer) >= 50 and not ctx._is_subagent" in src
