"""回归守卫: CLI readline 历史文件并入 ~/.xiaolei (O3 收尾).

根因 (2026-09-20 插件/家目录审计):
  cli/autocomplete.py 把 REPL 历史写到 ~/.xiaolei_history (第三家目录 straggler),
  不在 ~/.xiaolei 单一状态目录归一目标内。

修复位置:
  - cli/autocomplete.py: HISTORY_FILE → state_dir()/cli_history.txt
  - _migrate_legacy_history_file(): 旧位一次性迁移 (幂等, REPL 启动时调用)

守卫目标: 历史文件路径必须落在 XIAOLEI_STATE_DIR 下; 迁移幂等不覆盖新位数据。
"""
import os
from pathlib import Path


class TestHistoryFileLocation:
    def test_history_file_under_state_dir(self):
        import importlib
        import cli.autocomplete as ac
        # HISTORY_FILE 是模块级常量, 首次 import 时按当时的 XIAOLEI_STATE_DIR 求值并冻结;
        # 谁先 import 谁的值就被冻住 → 全量跑时早被别处 import 过, 常量指向旧 state dir,
        # 与当前测试的 state dir 串味 (O3 守卫在测试顺序下的假红).
        # 断言前 reload, 强制在当前 env 下重算, 彻底解耦 import 顺序 (生产代码不动).
        importlib.reload(ac)
        state = Path(os.environ.get("XIAOLEI_STATE_DIR"))
        assert state is not None  # hermetic conftest
        assert Path(ac.HISTORY_FILE) == state / "cli_history.txt"

    def test_migrate_legacy_moves_once(self, monkeypatch, tmp_path):
        """旧位有文件且新位无 → 迁移; 新位已有数据 → 跳过 (幂等不覆盖)"""
        fake_home = tmp_path / "home"
        fake_home.mkdir()
        monkeypatch.setenv("HOME", str(fake_home))

        import cli.autocomplete as ac
        import core.paths

        state = core.paths.state_dir()
        legacy = fake_home / ".xiaolei_history"
        legacy.write_text("/run 测试1\n", encoding="utf-8")

        new = Path(ac.HISTORY_FILE)
        new.unlink(missing_ok=True)
        ac._migrate_legacy_history_file()
        assert new.is_file()
        assert new.read_text(encoding="utf-8") == "/run 测试1\n"
        assert not legacy.exists()

        # 幂等: 新位已存在 → 旧位文件不被覆盖/不报错
        legacy.write_text("/run 新数据\n", encoding="utf-8")
        ac._migrate_legacy_history_file()
        assert legacy.exists()
        assert new.read_text(encoding="utf-8") == "/run 测试1\n"

    def test_no_legacy_noop(self, monkeypatch, tmp_path):
        fake_home = tmp_path / "home2"
        fake_home.mkdir()
        monkeypatch.setenv("HOME", str(fake_home))
        import cli.autocomplete as ac
        new = Path(ac.HISTORY_FILE)
        new.unlink(missing_ok=True)
        ac._migrate_legacy_history_file()  # 无旧文件 → 不抛异常, 无副作用
        assert not new.exists()
