"""回归守卫: `/patches` 与 `/restore` 的 CLI 入口 (2026-10-19)。

## 背景

补丁机制此前**只写不读**: 没有任何列表/回滚入口。`core/patches.py` 补上了读侧
(见 `test_regress_patch_history_restore.py`), 本文件守 CLI 这一层:

  - `cli/handlers/patch_handler.py` 渲染列表 / 回滚结果;
  - `cli/repl.py` 在命令解析**之前**早拦截这两个命令。

## 为什么是"早拦截"而不是一等命令

注册成一等命令要改 `cli/command_parser.py`(CommandType + COMMAND_MAP +
COMMAND_HELP) 与 `cli/enhanced_cli.py`(去 smart_request 白名单 + handler_map),
而当时这两个文件正被 `/switch` 的未提交改动占着。所以先按仓库既有 `/feedback`
同款做法拦在 REPL 层。**升级路径**: 删掉 repl.py 里那两段拦截, 按注释里的 5 处
注册即可, 行为不变 —— 下面第 4 条守卫就是钉"拦截必须在解析之前"。
"""
from pathlib import Path

import pytest

from cli.handlers.patch_handler import handle_patches, handle_restore
from core import patches
from core.multi_agent_v2.tools.tool_registry import _handle_edit_file

REPO_ROOT = Path(__file__).resolve().parents[2]
REPL_PY = REPO_ROOT / "cli" / "repl.py"

async def _make_patch(tmp_path):
    f = tmp_path / "doc.md"
    f.write_text("v1\n", encoding="utf-8")
    await _handle_edit_file({"path": str(f), "old_string": "v1", "new_string": "v2",
                             "replace_all": False})
    return f


@pytest.mark.asyncio
async def test_handle_patches_lists_and_hints(tmp_path, capsys):
    """/patches → 打印补丁目录 + 列表 + 回滚提示"""
    await _make_patch(tmp_path)
    handle_patches("")
    out = capsys.readouterr().out
    assert "补丁目录" in out
    assert "doc.md" in out          # rich 会折长行, 用短片段断言
    assert "组可回滚" in out
    assert "/restore" in out


@pytest.mark.asyncio
async def test_handle_patches_accepts_filter(tmp_path, capsys):
    """`/patches <N> <路径片段>` → 只显示命中片段的记录"""
    await _make_patch(tmp_path)
    handle_patches(f"5 {tmp_path.name}")
    out = capsys.readouterr().out
    assert "doc.md" in out

    handle_patches("5 绝对不存在的片段")
    out2 = capsys.readouterr().out
    assert "没有匹配的记录" in out2


@pytest.mark.asyncio
async def test_handle_restore_rolls_back(tmp_path, capsys):
    """/restore → 回滚并把结果打给用户"""
    f = await _make_patch(tmp_path)
    assert f.read_text(encoding="utf-8") == "v2\n"

    handle_restore("latest")
    out = capsys.readouterr().out
    assert "✔" in out and "已回滚" in out
    assert f.read_text(encoding="utf-8") == "v1\n"


@pytest.mark.asyncio
async def test_handle_restore_force_flag_from_raw_args(tmp_path, capsys):
    """`--force` 从原始参数串里解析 (早拦截传的是字符串, 不是 ParsedCommand)"""
    import time
    f = await _make_patch(tmp_path)
    time.sleep(1.1)
    f.write_text("用户后来改的\n", encoding="utf-8")

    handle_restore("latest")
    out = capsys.readouterr().out
    assert "✘" in out and "又被改过" in out
    assert f.read_text(encoding="utf-8") == "用户后来改的\n"

    handle_restore("latest --force")
    out2 = capsys.readouterr().out
    assert "✔" in out2
    assert f.read_text(encoding="utf-8") == "v1\n"


def test_repl_intercepts_patch_commands_before_parse():
    """repl.py 必须在 command_parser.parse 之前拦下这两个命令 (早拦截契约)"""
    src = REPL_PY.read_text(encoding="utf-8")
    i_patches = src.find("handle_patches(")
    i_restore = src.find("handle_restore(")
    i_parse = src.rfind("parsed_cmd = self.cli.command_parser.parse(user_input)")

    assert i_patches != -1, "repl.py 没有拦 /patches — 命令会掉进 smart_request"
    assert i_restore != -1, "repl.py 没有拦 /restore — 命令会掉进 smart_request"
    assert i_parse != -1, "找不到 repl.py 的主命令解析行 (结构变了? 需同步本守卫)"
    assert i_patches < i_parse and i_restore < i_parse, (
        "拦截必须在命令解析之前, 否则 /patches 会被当自然语言丢给 LLM")


def test_patches_not_sent_to_llm_when_unregistered():
    """补丁命令不该被 command_parser 认成已知命令 (否则会走 smart_request 白名单)"""
    from cli.command_parser import CommandParser
    assert "/patches" not in CommandParser.COMMAND_MAP
    assert "/restore" not in CommandParser.COMMAND_MAP
    # 未注册 → 解析成"非命令", 由 repl 层拦截; 若将来注册成一等命令, 本断言要改
    assert patches.patch_dir()  # 顺带确保 core.patches 可用
