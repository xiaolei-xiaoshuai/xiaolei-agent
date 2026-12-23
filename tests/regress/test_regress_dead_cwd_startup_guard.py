# tests/regress/test_regress_dead_cwd_startup_guard.py
"""回归守卫: cwd 已失效时启动不再炸插件 (2026-11-11 现场)

现场 (用户 `xiaolei` 启动日志):
  2026-11-11 18:04:06,155 | ERROR | Plugin webserver_mcp 加载失败:
  FileNotFoundError: [Errno 2] No such file or directory
    File "~/.xiaolei/plugins/webserver_mcp/__init__.py", line 28, in register
      target_dir = os.environ.get("XIAOLEI_MCP_FS_DIR") or os.getcwd()

根因: shell 停在**已消失**的目录里 (目录被删 / 移动 / 外接盘重新挂载后留在旧
inode), 此时 `os.getcwd()` 抛 FileNotFoundError。xiaolei 本体靠 PATH + 绝对
路径仍能启动, 于是错误只在「相对路径 → 工作区」的推导处冒出:
  · webserver_mcp 插件注册失败 → filesystem MCP 静默缺席
  · 同一份 traceback 因 boot 有两条入口 (system_init + cli._prepare_runtime)
    而重复打印两遍

修复 (三层):
  1. core/paths.safe_cwd / ensure_usable_cwd — cwd 失效的单一兜底
  2. cli.main 第一步调 _guard_cwd — 把 cwd 切回可用目录并打一行人话
  3. 插件加载失败只在「同一插件同一错误」第一次打 ERROR (重试保留)
  4. 用户插件 webserver_mcp 用 _safe_cwd() 兜底 (不经 CLI 启动时也不炸)

守卫目标:
  · 健康 cwd 下 safe_cwd / ensure_usable_cwd 零副作用
  · 真实删掉 cwd 后 ensure_usable_cwd 真的切到可用目录
  · cli._guard_cwd 在失效时给出可解释的 WARNING, 且 main() 真的接线
  · 同一插件连续失败两次只打 1 条 ERROR, _load_errors 仍记录
  · 用户插件里不许再出现裸 `or os.getcwd()`
"""
import os
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]


# ── core/paths 兜底 ───────────────────────────────────────────────────

def test_safe_cwd_healthy_is_plain_getcwd():
    from core.paths import safe_cwd
    assert safe_cwd() == os.getcwd()


def test_safe_cwd_dead_cwd_falls_back_to_existing_dir(monkeypatch):
    from core.paths import safe_cwd

    def _boom():
        raise FileNotFoundError(2, "No such file or directory")

    monkeypatch.setattr(os, "getcwd", _boom)
    got = safe_cwd()
    assert got and os.path.isdir(got), f"回退目录必须存在: {got}"


def test_safe_cwd_honours_explicit_fallback(tmp_path, monkeypatch):
    from core.paths import safe_cwd

    def _boom():
        raise FileNotFoundError(2, "No such file or directory")

    monkeypatch.setattr(os, "getcwd", _boom)
    assert safe_cwd(str(tmp_path)) == str(tmp_path)


def test_ensure_usable_cwd_noop_when_healthy():
    from core.paths import ensure_usable_cwd
    before = os.getcwd()
    assert ensure_usable_cwd() == ""
    assert os.getcwd() == before


def test_ensure_usable_cwd_recovers_from_really_deleted_dir(tmp_path, monkeypatch):
    """真删目录 (不是 mock): 这正是用户现场的状态"""
    from core.paths import ensure_usable_cwd

    monkeypatch.chdir(tmp_path)          # teardown 兜底, 保证 pytest 能回到有效目录
    dead = tmp_path / "dead"
    dead.mkdir()
    os.chdir(str(dead))
    dead.rmdir()

    with pytest.raises(OSError):
        os.getcwd()                      # 现场根因复现

    fallback = tmp_path / "fallback"
    fallback.mkdir()
    new_dir = ensure_usable_cwd(str(fallback))
    assert new_dir == str(fallback)
    assert os.getcwd() == str(fallback), "cwd 必须真的被切走, 否则下游照样炸"


# ── CLI 启动守卫 ──────────────────────────────────────────────────────

def _load_root_cli():
    """按路径加载仓库根 cli.py — `import cli` 会命中 cli/ 包 (同名冲突)。"""
    import importlib.util
    import sys

    if "xiaolei_root_cli_test" in sys.modules:
        return sys.modules["xiaolei_root_cli_test"]
    spec = importlib.util.spec_from_file_location(
        "xiaolei_root_cli_test", str(REPO_ROOT / "cli.py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules["xiaolei_root_cli_test"] = mod
    spec.loader.exec_module(mod)
    return mod


def test_cli_guard_cwd_warns_when_switched(tmp_path, monkeypatch, capsys):
    cli = _load_root_cli()

    monkeypatch.setattr(
        "core.paths.ensure_usable_cwd", lambda *a, **k: str(tmp_path))
    assert cli._guard_cwd() == str(tmp_path)
    err = capsys.readouterr().err
    assert "已切换到" in err and str(tmp_path) in err
    assert "cd" in err                        # 告诉用户怎么回到原目录


def test_cli_guard_cwd_silent_when_healthy(monkeypatch, capsys):
    cli = _load_root_cli()

    monkeypatch.setattr("core.paths.ensure_usable_cwd", lambda *a, **k: "")
    assert cli._guard_cwd() == ""
    captured = capsys.readouterr()
    assert "已切换到" not in captured.err


def test_cli_main_wires_guard_before_other_side_effects():
    """main() 必须在参数解析/启动之前调 _guard_cwd (源码级接线断言)"""
    src = (REPO_ROOT / "cli.py").read_text(encoding="utf-8")
    head = src.split("def main():", 1)[1]
    body = head.split("\ndef ", 1)[0]
    assert "_guard_cwd()" in body
    assert body.index("_guard_cwd()") < body.index("argv = list(sys.argv[1:])")


# ── 插件加载失败不重复刷 ERROR ────────────────────────────────────────

class _LoggerStub:
    def __init__(self):
        self.errors = []
        self.debugs = []

    def error(self, msg, *a, **k):
        self.errors.append(msg % a if a else msg)

    def debug(self, msg, *a, **k):
        self.debugs.append(msg % a if a else msg)

    def info(self, msg, *a, **k):
        pass

    def warning(self, msg, *a, **k):
        pass


def _mk_failing_plugin(base: Path, slug: str) -> Path:
    d = base / slug
    d.mkdir(parents=True, exist_ok=True)
    (d / "plugin.yaml").write_text(
        f"name: {slug}\nversion: 1.0.0\ndescription: dead-cwd probe\n"
        "pip_dependencies: []\nhooks: []\n",
        encoding="utf-8",
    )
    (d / "__init__.py").write_text(
        "def register(ctx):\n"
        "    raise FileNotFoundError(2, 'No such file or directory')\n",
        encoding="utf-8",
    )
    return d


def test_plugin_repeated_failure_logs_error_once(monkeypatch):
    import core.plugin_registry as pr

    state = Path(os.environ.get("XIAOLEI_STATE_DIR"))
    _mk_failing_plugin(state / "plugins", "deadcwd_probe")

    pm = pr.PluginManager()
    pm.discover(force=True)
    stub = _LoggerStub()
    monkeypatch.setattr(pr, "logger", stub)

    assert pm.activate("deadcwd_probe") is False
    assert pm.activate("deadcwd_probe") is False        # 重试仍允许

    errs = [m for m in stub.errors if "加载失败" in m]
    assert len(errs) == 1, f"同一插件同一错误应只打一次 ERROR: {errs}"
    assert stub.debugs, "重试应降级成 DEBUG, 不能完全静默"
    assert "deadcwd_probe" in pm._load_errors, "错误仍要留在 _load_errors 供 /plugin 面板"


# ── 用户插件源: 不许裸 os.getcwd() ────────────────────────────────────

def test_user_webserver_plugin_has_cwd_fallback():
    plugin = Path(os.path.expanduser("~/.xiaolei/plugins/webserver_mcp/__init__.py"))
    if not plugin.is_file():
        pytest.skip("本机无 webserver_mcp 用户插件")
    src = plugin.read_text(encoding="utf-8")
    assert "_safe_cwd()" in src, "插件应走 _safe_cwd() 兜底"
    assert "or os.getcwd()" not in src, "裸 os.getcwd() 在 cwd 失效时会让插件整个加载失败"
