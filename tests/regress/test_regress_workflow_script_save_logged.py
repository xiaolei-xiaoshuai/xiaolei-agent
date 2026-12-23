"""回归: /orchestrate 的 LLM 脚本必须真的存档（不是"日志里有字"就算）。

## 现场（2026-10-28 逐 pattern 真机扫描，D 类 bug 第二次翻车）

`_run_ad_hoc` 的存档段用了**从未 import 的** `_re`（模块只 `import re`）：

    _m = _re.search(r"name:\\s*['\\"]([^'\\"]+)", script)   # NameError!

→ 每次都抛 `NameError: name '_re' is not defined` → 被 `except Exception` 吞掉
→ 桌面永远没有 `{name}.js` / `_last_workflow.js`，而用户/维护者零感知。

**旧守卫（本文件上一版）为什么没抓住**：它只做两件事 ——
  ① 源码文本断言 "except 块里有 log_status(" ；
  ② 在测试里**自己复刻一遍**存档逻辑再断言能写文件。
两者都不执行被测代码，`_re` 未定义这种运行期错误天然漏网（"修好了"是自欺）。

## 现在的守卫

  · 直接调用真实方法 `ChatHandler._archive_workflow_script`（已从 `_run_ad_hoc`
    抽出，纯文件写入，无 router 依赖）；
  · 断言磁盘上**真有两个文件**且内容 == 脚本；
  · 同名二次存档 → `_1.js` 递增；
  · 写盘失败 → 返回空串且打日志（不静默、不抛）；
  · B1b 2026-10-30（遗留项 1）：有归属 bot 时存档目录改为
    $HOME/.xiaolei/workflows/{bot_key}/（与 _resolve_workflow_by_name 最优先
    搜索路径同目录）；无 bot / 回滚开关 XIAOLEI_WF_BOT_DIR=0 → 桌面旧行为不回归。
"""
import os
from unittest import mock

import pytest


@pytest.fixture
def handler(tmp_path, monkeypatch):
    from cli.handlers import chat_handler as ch

    h = ch.ChatHandler.__new__(ch.ChatHandler)
    h._forced_pattern = ""
    h._last_workflow_reject_reason = ""

    class _Cli:
        pass

    cli = _Cli()
    cli.session_bot = ""  # 默认无归属 bot → 桌面旧行为（测试可改写）
    h.cli = cli

    # 禁写真实 HOME：~/.xiaolei / ~/Desktop 都落到 tmp_path
    home = str(tmp_path)
    monkeypatch.setenv("HOME", home)

    real_expanduser = os.path.expanduser

    def _expand(p):
        if isinstance(p, str) and p.startswith("~"):
            return p.replace("~", home, 1)
        return real_expanduser(p)

    monkeypatch.setattr(os.path, "expanduser", _expand)
    # 清掉可能影响 bot 目录判定的 env
    monkeypatch.delenv("XIAOLEI_SESSION_BOT", raising=False)
    monkeypatch.delenv("XIAOLEI_WF_BOT_DIR", raising=False)
    return h


@pytest.fixture
def desktop(handler, tmp_path):
    """把 ~/Desktop 指到 tmp（禁写生产目录），并返回该目录。"""
    d = tmp_path / "Desktop"
    d.mkdir()
    return d


_SCRIPT = 'export const meta = { name: "save_probe", phases: [] }\nexport default async function(){ return 1 }\n'


def test_archive_actually_writes_both_files(handler, desktop):
    """存档必须真落盘（旧守卫复刻逻辑 → 漏掉 _re NameError）。"""
    path = handler._archive_workflow_script(_SCRIPT, "做个探针任务")

    assert path, "存档返回空串 —— 存盘失败（曾因 _re NameError 恒失败）"
    saved = desktop / "save_probe.js"
    last = desktop / "_last_workflow.js"
    assert saved.is_file(), f"没写出 {saved}"
    assert last.is_file(), "没写出 _last_workflow.js（快速查看最新脚本用）"
    assert saved.read_text(encoding="utf-8") == _SCRIPT
    assert last.read_text(encoding="utf-8") == _SCRIPT
    assert os.path.basename(path) == "save_probe.js"


def test_archive_name_falls_back_to_task_when_no_meta(handler, desktop):
    """脚本没有 meta.name → 用任务前 30 字做文件名（清洗非法字符）。"""
    path = handler._archive_workflow_script(
        "export default async function(){ return 1 }", "生成一份 CLI 分析报告"
    )
    assert path, "无名脚本也必须存档"
    assert os.path.basename(path).endswith(".js")
    assert os.path.isfile(path)


def test_archive_same_name_increments(handler, desktop):
    """同名脚本二次存档 → `_1.js`，不覆盖上一份。"""
    p1 = handler._archive_workflow_script(_SCRIPT, "t")
    p2 = handler._archive_workflow_script(_SCRIPT, "t")
    assert p1 != p2
    assert os.path.basename(p2) == "save_probe_1.js"
    assert os.path.isfile(p1) and os.path.isfile(p2)


def test_archive_failure_is_logged_not_raised(handler, desktop):
    """写盘失败: 返回空串 + 打日志，绝不抛出（存档失败不该毁掉整次编排）。"""
    logged = []

    with mock.patch("builtins.open", side_effect=OSError("disk full")):
        with mock.patch(
            "cli.colors.log_status",
            side_effect=lambda msg, **kw: logged.append(msg),
        ):
            out = handler._archive_workflow_script(_SCRIPT, "t")

    assert out == "", "失败必须返回空串（调用方据此判断存档结果）"
    assert logged and "存档" in logged[0], f"失败必须打日志，实际: {logged}"


# ── B1b 2026-10-30（遗留项 1）: bot 感知存档 ──
# 有归属 bot 时存档进 $HOME/.xiaolei/workflows/{bot_key}/（与
# _resolve_workflow_by_name 最优先搜索路径同目录）；无 bot / 回滚开关 → 桌面。
# HOME 感知口径：_archive_workflow_script 用 $HOME 组 bot 目录（测试可重定向
# 到 tmp_path，不写真实 HOME 的 .xiaolei/）；_resolve_workflow_by_name 保持
# expanduser("~") 生产口径。两口径在真实环境指向同一目录。


def test_archive_bot_dir_when_session_bot_set(handler, tmp_path):
    """cli.session_bot 非空 → 存档进 $HOME/.xiaolei/workflows/{bot_key}/。"""
    handler.cli.session_bot = "agent-alpha"
    path = handler._archive_workflow_script(_SCRIPT, "t")

    assert path, "bot 会话存档必须成功"
    wf_dir = tmp_path / ".xiaolei" / "workflows" / "agent-alpha"
    assert os.path.dirname(path) == str(wf_dir), f"存档目录错: {path}"
    assert (wf_dir / "save_probe.js").is_file()
    assert (wf_dir / "_last_workflow.js").is_file()
    assert (wf_dir / "save_probe.js").read_text(encoding="utf-8") == _SCRIPT
    # 桌面不应有本次存档
    assert not (tmp_path / "Desktop" / "save_probe.js").exists()


def test_archive_env_session_bot_fallback(tmp_path, monkeypatch):
    """cli.session_bot 未设但子进程 env XIAOLEI_SESSION_BOT 在（tool_executor
    注入口径）→ 同样走 bot 目录。"""
    from cli.handlers import chat_handler as ch

    h = ch.ChatHandler.__new__(ch.ChatHandler)
    h._forced_pattern = ""
    h._last_workflow_reject_reason = ""

    class _Cli:
        pass

    h.cli = _Cli()  # 无 session_bot 属性 → getattr(cli, "session_bot", "") → ""
    monkeypatch.setattr(h.cli, "session_bot", None, raising=False)
    home = str(tmp_path)
    monkeypatch.setenv("HOME", home)
    real_expanduser = os.path.expanduser

    def _expand(p):
        if isinstance(p, str) and p.startswith("~"):
            return p.replace("~", home, 1)
        return real_expanduser(p)

    monkeypatch.setattr(os.path, "expanduser", _expand)
    monkeypatch.delenv("XIAOLEI_WF_BOT_DIR", raising=False)
    monkeypatch.setenv("XIAOLEI_SESSION_BOT", "env-bot")

    path = h._archive_workflow_script(_SCRIPT, "t")
    assert path
    wf_dir = tmp_path / ".xiaolei" / "workflows" / "env-bot"
    assert os.path.dirname(path) == str(wf_dir)


def test_archive_bot_dir_rollback_switch(tmp_path, monkeypatch):
    """回滚开关 XIAOLEI_WF_BOT_DIR=0 → 有 bot 也回桌面旧行为。"""
    monkeypatch.setenv("XIAOLEI_WF_BOT_DIR", "0")
    from cli.handlers import chat_handler as ch

    h = ch.ChatHandler.__new__(ch.ChatHandler)
    h._forced_pattern = ""
    h._last_workflow_reject_reason = ""

    class _Cli:
        pass

    cli = _Cli()
    cli.session_bot = "agent-alpha"
    h.cli = cli
    home = str(tmp_path)
    monkeypatch.setenv("HOME", home)
    real_expanduser = os.path.expanduser

    def _expand(p):
        if isinstance(p, str) and p.startswith("~"):
            return p.replace("~", home, 1)
        return real_expanduser(p)

    monkeypatch.setattr(os.path, "expanduser", _expand)
    monkeypatch.setenv("XIAOLEI_SESSION_BOT", "agent-alpha")
    (tmp_path / "Desktop").mkdir(exist_ok=True)

    path = h._archive_workflow_script(_SCRIPT, "t")
    assert path
    assert os.path.dirname(path) == str(tmp_path / "Desktop"), "回滚后必须回桌面"
    assert not (tmp_path / ".xiaolei" / "workflows" / "agent-alpha").exists()
