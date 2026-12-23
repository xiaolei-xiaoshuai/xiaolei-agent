"""回归测试：cli/handlers/loop_handler.py 的 /goal 与 /goal add 处理器。

守护契约：
  1. /goal 「任务」「条件」 启动外层循环，创建 LoopManager 并挂 cli.loop_manager、persist
  2. /goal status [前缀] 输出循环详情/列表（任务/条件完成度、轮次、exit_reason）
     —— 2026-11-28 迁移：F9c-lite（ecd9ccbd）起 _show_loop_status 无参数时改为
     「列出全部循环」而非「只看内存中那一条」，本例旧断言（无参数 → 直接打
     当前 lm 详情）迁移为按前缀精确命中的详情路径；并新增无参数列表路径用例。
     若日后恢复「无参数 = 当前循环详情」语义，可把前缀断言改回无参数调用。
  3. /goal stop 强制终止，exit_reason="user_stopped"
  4. /goal add 「任务」 追加任务
  5. /goal add 「任务」 / 「条件」 追加任务与条件

全部用 MagicMock 模拟 cli 与 LoopManager，不依赖真 LLM、不写真账本、不联网。
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import cli.handlers.loop_handler as lh


def _make_cli():
    cli = MagicMock()
    cli.user_id = "test_user"
    cli.session_id = "test_session"
    cli.loop_manager = None
    return cli


def _parsed(action: str) -> SimpleNamespace:
    return SimpleNamespace(action=action)


# ---------------------------------------------------------------------------
# 1. /goal 启动并创建 LoopManager
# ---------------------------------------------------------------------------

def test_loop_start_creates_loop_manager_and_persists():
    """`/goal 「写报告」「文件存在」` 创建 LoopManager、start_loop、挂 cli、persist。"""
    cli = _make_cli()
    fake_lm = MagicMock()
    fake_lm.loop_id = "loop_abc12345"
    with patch.object(lh, "LoopManager", return_value=fake_lm) as lm_cls:
        asyncio.run(lh.handle_loop(_parsed("「写报告」「文件存在」"), cli))

    lm_cls.assert_called_once_with("test_user", "test_session")
    fake_lm.start_loop.assert_called_once_with(["写报告"], ["文件存在"])
    assert cli.loop_manager is fake_lm
    fake_lm.persist.assert_called_once()


# ---------------------------------------------------------------------------
# 2. /goal status 输出详情/列表
# ---------------------------------------------------------------------------

def test_loop_status_prefix_shows_detail(capsys):
    """`/goal status <前缀>` 唯一命中 → 打印该循环的任务/条件完成度、轮次。

    2026-11-28 迁移（原 test_loop_status_outputs_progress）：F9c-lite 起无参数
    不再直接打「当前 lm 详情」，详情改走前缀路径；本例保留原断言口径
    （任务/条件/轮次三行 + get_status 恰好取一次）。
    """
    cli = _make_cli()
    fake_lm = MagicMock()
    fake_lm.loop_id = "loop_abc12345"
    fake_lm.get_status.return_value = {
        "loop_id": "loop_abc12345",
        "iteration": 3,
        "max_iterations": 10,
        "tasks": [
            {"desc": "写报告", "done": True},
            {"desc": "交付", "done": False},
        ],
        "conditions": [{"desc": "文件存在", "satisfied": True}],
        "exit_reason": None,
        "done": False,
    }
    cli.loop_manager = fake_lm

    with patch.object(lh, "list_loops",
                     return_value=[{"loop_id": "loop_abc12345"}]):
        lh._show_loop_status(cli, loop_id_prefix="loop_abc")
    out = capsys.readouterr().out

    assert "任务: 1/2 已完成" in out
    assert "条件: 1/1 已满足" in out
    assert "轮次: 3 / 10" in out
    fake_lm.get_status.assert_called_once()


def test_loop_status_no_prefix_lists_all_loops(capsys):
    """`/goal status` 无参数 → 列出全部循环（按 saved_at 新→旧）+ 引导用前缀。"""
    cli = _make_cli()
    cli.loop_manager = None

    with patch.object(lh, "list_loops", return_value=[
        # list_loops 契约：saved_at 降序（新→旧），_show_loop_status 按此原样列
        {"loop_id": "loop_newest9", "iteration": 3, "max_iterations": 10,
         "done": True, "exit_reason": "all_done", "saved_at": "t2"},
        {"loop_id": "loop_older01", "iteration": 1, "max_iterations": 10,
         "done": False, "exit_reason": None, "saved_at": "t1"},
    ]):
        lh._show_loop_status(cli)
    out = capsys.readouterr().out

    assert "外层循环列表（共 2 个" in out
    assert "已完成" in out and "进行中" in out
    # 列表行只印 lid[:8]：新循环在前（saved_at 降序由 list_loops 保证）
    assert out.index("loop_new") < out.index("loop_ol")
    assert "使用 /goal status <loop_id 前缀>" in out


# ---------------------------------------------------------------------------
# 3. /goal stop 终止循环
# ---------------------------------------------------------------------------

def test_loop_stop_sets_user_stopped_and_persists():
    """`/goal stop` 调用 stop_loop（exit_reason="user_stopped"）并 persist。"""
    cli = _make_cli()
    fake_lm = MagicMock()
    fake_lm.loop_id = "loop_abc12345"
    fake_lm.stop_loop.return_value = "user_stopped"
    cli.loop_manager = fake_lm

    lh._stop_loop(cli)

    fake_lm.stop_loop.assert_called_once()
    fake_lm.persist.assert_called_once()


# ---------------------------------------------------------------------------
# 4. /goal add 追加任务
# ---------------------------------------------------------------------------

def test_add_task_only():
    """`/goal add 「写报告」` 只追加任务，不追加条件。"""
    cli = _make_cli()
    fake_lm = MagicMock()
    fake_lm.loop_id = "loop_abc12345"
    cli.loop_manager = fake_lm

    asyncio.run(lh.handle_add(_parsed("「写报告」"), cli))

    fake_lm.add_task.assert_called_once_with("写报告")
    fake_lm.add_condition.assert_not_called()
    fake_lm.persist.assert_called_once()


# ---------------------------------------------------------------------------
# 5. /goal add 追加条件（斜杠分隔，左右分别为任务与条件）
# ---------------------------------------------------------------------------

def test_add_task_and_condition_slash():
    """`/goal add 「写报告」 / 「文件存在」` 左任务右条件，两者均追加。"""
    cli = _make_cli()
    fake_lm = MagicMock()
    fake_lm.loop_id = "loop_abc12345"
    cli.loop_manager = fake_lm

    asyncio.run(lh.handle_add(_parsed("「写报告」 / 「文件存在」"), cli))

    fake_lm.add_task.assert_called_once_with("写报告")
    fake_lm.add_condition.assert_called_once_with("文件存在")
    fake_lm.persist.assert_called_once()


# ---------------------------------------------------------------------------
# 兜底：未启动循环时 /goal add 提示
# ---------------------------------------------------------------------------

def test_add_without_loop_warns(capsys):
    """未 start_loop 时 /goal add 提示先启动，不操作 LoopManager。"""
    cli = _make_cli()
    cli.loop_manager = None

    asyncio.run(lh.handle_add(_parsed("写报告"), cli))

    out = capsys.readouterr().out
    assert "未启动循环" in out
