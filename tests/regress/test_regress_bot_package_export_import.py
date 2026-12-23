"""S3/P2 回归守卫：bot 包导出/导入（tarball + secret 脱敏）。

全部指向 tmp_path 下的文件（hermetic：不写生产 ~/.xiaolei，不走外网）。
"""

import hashlib
import io
import json
import os
import tarfile
import time

from core.services.bot_package import (
    FORMAT,
    VERSION,
    BotPackageManager,
    TokenEntry,
)
from core.services.pairing import PairingStore


def _pairing_store(tmp_path):
    return PairingStore(str(tmp_path / "devices.json"))


def _bot_manager(tmp_path):
    return BotPackageManager(str(tmp_path / "bot_trust.json"))


def _repack(tmp_path, manifest_bytes, entries_bytes, name="pkg.tar.gz"):
    path = str(tmp_path / name)
    with tarfile.open(path, "w:gz") as tar:
        info = tarfile.TarInfo(name="manifest.json")
        info.size = len(manifest_bytes)
        info.mtime = time.time()
        tar.addfile(info, io.BytesIO(manifest_bytes))
        info = tarfile.TarInfo(name="entries.json")
        info.size = len(entries_bytes)
        info.mtime = time.time()
        tar.addfile(info, io.BytesIO(entries_bytes))
    return path


def _tarball_files(path):
    with tarfile.open(path, "r:gz") as tar:
        return {m.name: tar.extractfile(m).read() for m in tar.getmembers()}


def test_export_contains_manifest_and_entries(tmp_path):
    store = _pairing_store(tmp_path)
    code = store.issue_code("dev-a", "admin")
    store.exchange_code(code, "dev-a", "admin")
    mgr = _bot_manager(tmp_path)
    pkg = str(tmp_path / "bot.tar.gz")
    mgr.export_package(store.iter_sanitized_tokens(), pkg, "dev-a", "admin")
    assert os.path.exists(pkg)
    files = _tarball_files(pkg)
    assert "manifest.json" in files
    assert "entries.json" in files
    manifest = json.loads(files["manifest.json"])
    assert manifest["format"] == FORMAT
    assert manifest["version"] == VERSION
    assert manifest["source_device_id"] == "dev-a"
    assert manifest["entry_count"] >= 1


def test_export_secret_sanitized_no_plaintext(tmp_path):
    store = _pairing_store(tmp_path)
    code = store.issue_code("dev-a", "admin")
    token = store.exchange_code(code, "dev-a", "admin")
    assert token  # 64 位明文
    mgr = _bot_manager(tmp_path)
    pkg = str(tmp_path / "bot.tar.gz")
    mgr.export_package(store.iter_sanitized_tokens(), pkg, "dev-a", "admin")
    files = _tarball_files(pkg)
    blob = b"".join(files.values())
    assert token.encode("utf-8") not in blob  # 明文 token 不进包


def test_export_redacted_token_format(tmp_path):
    store = _pairing_store(tmp_path)
    code = store.issue_code("dev-a", "client")
    store.exchange_code(code, "dev-a", "client")
    mgr = _bot_manager(tmp_path)
    pkg = str(tmp_path / "bot.tar.gz")
    mgr.export_package(store.iter_sanitized_tokens(), pkg, "dev-a", "client")
    entries = json.loads(_tarball_files(pkg)["entries.json"])["entries"]
    found = False
    for did, es in entries.items():
        for e in es:
            assert e["redacted_token"].endswith("...")
            assert len(e["redacted_token"]) <= 12  # 8 位 + "..."
            assert e["token_hash"] and len(e["token_hash"]) == 64
            found = True
    assert found


def test_export_entry_count_matches(tmp_path):
    store = _pairing_store(tmp_path)
    code = store.issue_code("dev-a", "admin")
    store.exchange_code(code, "dev-a", "admin")
    mgr = _bot_manager(tmp_path)
    pkg = str(tmp_path / "bot.tar.gz")
    mgr.export_package(store.iter_sanitized_tokens(), pkg, "dev-a", "admin")
    manifest = json.loads(_tarball_files(pkg)["manifest.json"])
    entries = json.loads(_tarball_files(pkg)["entries.json"])["entries"]
    total = sum(len(es) for es in entries.values())
    assert manifest["entry_count"] == total


def test_export_skips_expired_tokens(tmp_path, monkeypatch):
    store = _pairing_store(tmp_path)
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    code = store.issue_code("dev-a", "client")
    store.exchange_code(code, "dev-a", "client")
    # 时钟推过 TOKEN_TTL_S（30 天） → token 过期，导出应跳过
    monkeypatch.setattr(time, "time", lambda: now + 30 * 24 * 3600 + 1)
    mgr = _bot_manager(tmp_path)
    pkg = str(tmp_path / "bot.tar.gz")
    mgr.export_package(store.iter_sanitized_tokens(), pkg, "dev-a", "client")
    manifest = json.loads(_tarball_files(pkg)["manifest.json"])
    assert manifest["entry_count"] == 0


def test_import_round_trip_from_pairing_store(tmp_path):
    store_a = _pairing_store(tmp_path)
    code = store_a.issue_code("dev-a", "admin")
    store_a.exchange_code(code, "dev-a", "admin")
    mgr_a = _bot_manager(tmp_path)
    pkg = str(tmp_path / "bot.tar.gz")
    mgr_a.export_package(
        store_a.iter_sanitized_tokens(), pkg, "dev-a", "admin"
    )
    # 另一套管理器（模拟另一台设备）导入
    mgr_b = BotPackageManager(str(tmp_path / "device_b_trust.json"))
    result = mgr_b.import_package(pkg)
    assert result.imported >= 1
    assert result.errors == []
    assert "dev-a" in mgr_b.trusted_devices()
    entries = mgr_b.entries_for("dev-a")
    assert len(entries) >= 1
    assert entries[0].token_hash  # 保留哈希


def test_import_tampered_checksum_rejected(tmp_path):
    store = _pairing_store(tmp_path)
    code = store.issue_code("dev-a", "admin")
    store.exchange_code(code, "dev-a", "admin")
    mgr = _bot_manager(tmp_path)
    pkg = str(tmp_path / "bot.tar.gz")
    mgr.export_package(store.iter_sanitized_tokens(), pkg, "dev-a", "admin")
    files = _tarball_files(pkg)
    # 改写 entries.json 后重新打包，校验和应不匹配
    entries = json.loads(files["entries.json"])
    entries["entries"]["dev-a"][0]["token_hash"] = "0" * 64
    tampered = _repack(
        tmp_path,
        files["manifest.json"],
        json.dumps(entries, ensure_ascii=False).encode("utf-8"),
        "tampered.tar.gz",
    )
    mgr_b = BotPackageManager(str(tmp_path / "device_b_trust.json"))
    result = mgr_b.import_package(tampered)
    assert result.imported == 0
    assert any("校验和" in e for e in result.errors)


def test_import_unsupported_version_rejected(tmp_path):
    store = _pairing_store(tmp_path)
    code = store.issue_code("dev-a", "admin")
    store.exchange_code(code, "dev-a", "admin")
    mgr = _bot_manager(tmp_path)
    pkg = str(tmp_path / "bot.tar.gz")
    mgr.export_package(store.iter_sanitized_tokens(), pkg, "dev-a", "admin")
    files = _tarball_files(pkg)
    manifest = json.loads(files["manifest.json"])
    manifest["version"] = 99
    bad = _repack(
        tmp_path,
        json.dumps(manifest, ensure_ascii=False).encode("utf-8"),
        files["entries.json"],
        "badver.tar.gz",
    )
    mgr_b = BotPackageManager(str(tmp_path / "device_b_trust.json"))
    result = mgr_b.import_package(bad)
    assert result.imported == 0
    assert any("不支持" in e for e in result.errors)


def test_import_skips_duplicates(tmp_path):
    store = _pairing_store(tmp_path)
    code = store.issue_code("dev-a", "admin")
    store.exchange_code(code, "dev-a", "admin")
    mgr_a = _bot_manager(tmp_path)
    pkg = str(tmp_path / "bot.tar.gz")
    mgr_a.export_package(store.iter_sanitized_tokens(), pkg, "dev-a", "admin")
    mgr_b = BotPackageManager(str(tmp_path / "device_b_trust.json"))
    r1 = mgr_b.import_package(pkg)
    r2 = mgr_b.import_package(pkg)  # 再次导入相同包
    assert r1.imported >= 1
    assert r2.imported == 0
    assert r2.skipped >= 1


def test_two_directory_real_scenario(tmp_path):
    """双「设备」真实场景：A 导出 bot 包，B 在独立目录导入建立信任。"""
    dir_a = tmp_path / "device_a"
    dir_b = tmp_path / "device_b"
    dir_a.mkdir()
    dir_b.mkdir()
    store_a = PairingStore(str(dir_a / "devices.json"))
    code = store_a.issue_code("dev-a", "admin")
    store_a.exchange_code(code, "dev-a", "admin")
    mgr_a = BotPackageManager(str(dir_a / "bot_trust.json"))
    pkg = str(dir_a / "device_a_bot.tar.gz")
    mgr_a.export_package(
        store_a.iter_sanitized_tokens(), pkg, "dev-a", "admin"
    )
    # B 在完全独立的目录导入 A 的包
    mgr_b = BotPackageManager(str(dir_b / "bot_trust.json"))
    result = mgr_b.import_package(pkg)
    assert result.imported >= 1
    assert result.errors == []
    assert "dev-a" in mgr_b.trusted_devices()
    # B 只能看到脱敏哈希，拿不到明文 token
    assert mgr_b.entries_for("dev-a")[0].token_hash


def test_trusted_devices_and_entries_for(tmp_path):
    mgr = _bot_manager(tmp_path)
    assert mgr.trusted_devices() == []
    assert mgr.entries_for("unknown") == []
    # 手动注入一条后可查询
    mgr._trusted["dev-x"] = [
        TokenEntry("dev-x", "client", "a" * 64, time.time(), "aaaaaaaa...")
    ]
    assert "dev-x" in mgr.trusted_devices()
    assert len(mgr.entries_for("dev-x")) == 1
