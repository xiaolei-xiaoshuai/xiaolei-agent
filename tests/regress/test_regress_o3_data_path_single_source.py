"""回归守卫: 家目录归一 (O3 方案 A) — data_path 单一来源 + 迁移脚本

根因 (2026-09-20 深度分析):
  V1 数据层 (~/.小雷版小龙虾) 与 V2 状态层 (~/.xiaolei) 双目录并存,
  8 处生产代码硬编码 expanduser("~/.小雷版小龙虾/...")。
  归一后所有数据子目录走 core.paths.data_path() 单一解析:
  迁移前 → 旧位存在读旧位 (行为不变); 迁移后 (marker) → 一律新位。

修复位置:
  - core/paths.py            data_path / state_dir / legacy_data_dir
  - core/memory/{conversation_ledger,short_term_memory,user_profile,
    agent_notes,vector_memory}.py, core/skill_extractor.py,
    core/plugin_registry.py, core/search/rag_search_engine.py
  - scripts/migrate_home_dirs.py  迁移脚本 (移动 + 清单 + marker + 软链兜底)

守卫目标: 不得再有模块绕过 core.paths 硬编码旧目录名。
"""

import importlib.util
import json
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
from core.paths import data_path, is_migrated, legacy_data_dir, state_dir  # noqa: E402


def _env_dirs(monkeypatch, tmp_path):
    new_root = tmp_path / "state"
    old_root = tmp_path / "legacy"
    monkeypatch.setenv("XIAOLEI_STATE_DIR", str(new_root))
    monkeypatch.setenv("XIAOLEI_LEGACY_DATA_DIR", str(old_root))
    return new_root, old_root


class TestDataPathResolution:
    def test_fresh_env_returns_new_location(self, monkeypatch, tmp_path):
        new_root, old_root = _env_dirs(monkeypatch, tmp_path)
        (new_root / "history").mkdir(parents=True)
        assert data_path("history") == new_root / "history"

    def test_pre_migration_falls_back_to_legacy(self, monkeypatch, tmp_path):
        new_root, old_root = _env_dirs(monkeypatch, tmp_path)
        (old_root / "history").mkdir(parents=True)
        assert data_path("history") == old_root / "history"  # 旧位存在且未迁移 → 读旧位

    def test_migrated_marker_forces_new_location(self, monkeypatch, tmp_path):
        new_root, old_root = _env_dirs(monkeypatch, tmp_path)
        (old_root / "history").mkdir(parents=True)
        new_root.mkdir(parents=True)
        (new_root / ".migrated_from_legacy").touch()
        assert data_path("history") == new_root / "history"  # marker → 忽略旧位

    def test_neither_exists_defaults_new(self, monkeypatch, tmp_path):
        new_root, _ = _env_dirs(monkeypatch, tmp_path)
        assert data_path("vector_db") == new_root / "vector_db"


class TestNoHardcodedLegacyPaths:
    """core/ (除 paths.py 本身) 不得再出现旧目录的**可执行**路径硬编码

    只扫两种路径表达式模式 (docstring/注释提及旧目录名合法):
      expanduser("~/.小雷版小龙虾") 与 Path.home() / ".小雷版小龙虾"
    """
    PATTERNS = ('expanduser("~/.小雷版小龙虾"', "expanduser('~/.小雷版小龙虾'",
                'Path.home() / ".小雷版小龙虾"', "Path.home() / \".小雷版小龙虾\"")

    def test_no_executable_legacy_path_in_core(self):
        offenders = []
        for path in (REPO_ROOT / "core").rglob("*.py"):
            if "__pycache__" in path.parts or path.name == "paths.py":
                continue
            text = path.read_text(encoding="utf-8")
            for pat in self.PATTERNS:
                if pat in text:
                    offenders.append(f"{path.name}: {pat}")
        assert not offenders, "旧目录路径硬编码回潮: " + ", ".join(offenders)

    def test_six_legacy_consumers_use_data_path(self):
        markers = {
            "core/memory/conversation_ledger.py": 'data_path("history")',
            "core/memory/short_term_memory.py": 'data_path("memory")',
            "core/memory/user_profile.py": 'data_path("profiles")',
            "core/memory/agent_notes.py": 'data_path("notes")',
            "core/plugin_registry.py": 'data_path("plugins")',
            "core/search/rag_search_engine.py": 'data_path("knowledge_base")',
        }
        for rel, marker in markers.items():
            src = (REPO_ROOT / rel).read_text(encoding="utf-8")
            assert marker in src, f"{rel} 未走 data_path"


class TestMigrateScript:
    def _load_migrate(self):
        spec = importlib.util.spec_from_file_location(
            "migrate_home_dirs", REPO_ROOT / "scripts" / "migrate_home_dirs.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def test_dry_run_makes_no_changes(self, monkeypatch, tmp_path):
        new_root, old_root = _env_dirs(monkeypatch, tmp_path)
        (old_root / "history").mkdir(parents=True)
        (old_root / "history" / "a.jsonl").write_text("x")
        old = old_root / "history"
        rc = self._load_migrate().migrate(dry_run=True)
        assert rc == 0
        assert old.exists() and (old / "a.jsonl").exists()  # 原样
        assert not is_migrated()

    def test_real_migration_moves_and_marks(self, monkeypatch, tmp_path):
        new_root, old_root = _env_dirs(monkeypatch, tmp_path)
        for sub, fname in (("history", "a.jsonl"), ("vector_db", "chroma.sqlite3"),
                            ("skills", "s.md")):
            d = old_root / sub
            d.mkdir(parents=True)
            (d / fname).write_text("data")
        self._load_migrate().migrate(dry_run=False)

        assert is_migrated()
        manifest = json.loads((new_root / ".migration_manifest.json").read_text())
        assert sorted(manifest["moved"]) == ["history", "skills", "vector_db"]
        for sub, fname in (("history", "a.jsonl"), ("vector_db", "chroma.sqlite3"),
                            ("skills", "s.md")):
            assert (new_root / sub / fname).exists()
        # 归一后 data_path 一律指新位
        assert data_path("history") == new_root / "history"

    def test_collision_skipped_not_overwritten(self, monkeypatch, tmp_path):
        new_root, old_root = _env_dirs(monkeypatch, tmp_path)
        (new_root / "history").mkdir(parents=True)
        (new_root / "history" / "keep.jsonl").write_text("new")
        (old_root / "history").mkdir(parents=True)
        (old_root / "history" / "keep.jsonl").write_text("old")
        self._load_migrate().migrate(dry_run=False)
        # 已存在目标 → 不覆盖, 跳过
        assert (new_root / "history" / "keep.jsonl").read_text() == "new"
        manifest = json.loads((new_root / ".migration_manifest.json").read_text())
        assert "history" in manifest["skipped"]

    def test_collision_keeps_legacy_dir_not_symlink(self, monkeypatch, tmp_path):
        """目标已存在 → 条目跳过, 旧目录有残留 → 保留为真实目录不建软链 (保护数据)"""
        new_root, old_root = _env_dirs(monkeypatch, tmp_path)
        (new_root / "history").mkdir(parents=True)
        (old_root / "history").mkdir(parents=True)
        (old_root / "history" / "old.jsonl").write_text("old")
        self._load_migrate().migrate(dry_run=False)
        # 跳过的条目留在旧目录 → 旧目录腾空判断失败 → 不 rmdir/不软链
        assert old_root.is_dir()
        assert not old_root.is_symlink()
        assert (old_root / "history" / "old.jsonl").exists()
