"""P2 bot 包导出/导入（对标 OMB companion bot package）。

可移植的设备机器人身份包：将一台设备的配对/机器人身份打包成可传输的
tarball，供另一台设备导入建立信任关系。核心约束：

- 导出时对 secret 做脱敏：明文 token 不进 tarball，只保留 sha256 哈希 +
  脱敏展示（前 8 位 + "..."）；
- 导入时校验完整性（sha256 校验和 + 版本/格式），拒绝篡改/不支持版本；
- 多目录/多实例：store path 可指向 tmp_path，hermetic 测试不碰生产目录；
- 写入用 tmp + os.replace 原子替换；跨实例共享同一文件时按 mtime 重读。
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import tarfile
import threading
import time
from dataclasses import asdict, dataclass, field
from typing import Iterable, Optional

FORMAT = "omb-bot-package-v1"
VERSION = 1

PACKAGE_NAME = "manifest.json"
ENTRIES_NAME = "entries.json"


@dataclass
class TokenEntry:
    """脱敏后的 token 条目，可安全放入可传输包中。"""

    device_id: str
    scope: str                # "admin" | "client"
    token_hash: str           # sha256(明文 token)，不可反推，脱敏
    issued_at: float
    redacted_token: str       # 明文前 8 位 + "...", 仅用于展示，不可用于换取

    @property
    def expired(self) -> bool:
        return time.time() - self.issued_at > 30 * 24 * 60 * 60


@dataclass
class PackageManifest:
    version: int = VERSION
    format: str = FORMAT
    exported_at: float = 0.0
    source_device_id: str = ""
    source_scope: str = "client"
    entry_count: int = 0
    checksum: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class ImportResult:
    imported: int = 0
    skipped: int = 0
    errors: list[str] = field(default_factory=list)


class BotPackageManager:
    """bot 包导出/导入管理器。

    trust_path 指向信任注册表文件（如 ~/.xiaolei/bot_trust.json），测试时指向
    tmp_path 下的文件，保持 hermetic，不碰生产目录。
    """

    def __init__(self, trust_path: Optional[str] = None) -> None:
        self.trust_path = trust_path or os.path.join(
            os.path.expanduser("~/.xiaolei"), "bot_trust.json"
        )
        self._lock = threading.Lock()
        self._trusted: dict[str, list[TokenEntry]] = {}   # device_id -> token entries
        self._mtime: Optional[float] = None
        self._load()

    # -- 信任注册表持久化 ----------------------------------------------
    def _load(self) -> None:
        self._trusted.clear()
        self._mtime = None
        try:
            st = os.stat(self.trust_path)
        except FileNotFoundError:
            return
        try:
            with open(self.trust_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except json.JSONDecodeError:
            self._mtime = st.st_mtime
            return
        for device_id, entries in data.get("trusted", {}).items():
            self._trusted[device_id] = [TokenEntry(**e) for e in entries]
        self._mtime = st.st_mtime

    def _save(self) -> None:
        directory = os.path.dirname(self.trust_path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        tmp = self.trust_path + ".tmp"
        data = {
            "trusted": {
                device_id: [asdict(e) for e in entries]
                for device_id, entries in self._trusted.items()
            }
        }
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
        os.replace(tmp, self.trust_path)
        self._mtime = os.stat(self.trust_path).st_mtime

    def _sync_if_changed(self) -> None:
        try:
            st = os.stat(self.trust_path)
        except FileNotFoundError:
            st = None
        mtime = st.st_mtime if st else None
        if mtime == self._mtime:
            return
        self._load()

    # -- 导出 -----------------------------------------------------------
    def export_package(
        self,
        sanitized_tokens: Iterable[dict],
        output_path: str,
        source_device_id: str = "",
        source_scope: str = "client",
    ) -> str:
        """将脱敏 token 条目导出为 bot 包 tarball。

        明文 token 不进 tarball；每条只保留 token_hash + redacted_token。
        写入 tmp + os.replace 原子替换。
        """
        entries: list[TokenEntry] = []
        now = time.time()
        for raw in sanitized_tokens:
            try:
                entry = TokenEntry(
                    device_id=str(raw["device_id"]),
                    scope=str(raw["scope"]),
                    token_hash=str(raw["token_hash"]),
                    issued_at=float(raw["issued_at"]),
                    redacted_token=str(raw["redacted_token"]),
                )
            except (KeyError, TypeError, ValueError):
                continue
            if entry.expired:
                continue
            entries.append(entry)

        by_device: dict[str, list[TokenEntry]] = {}
        for e in entries:
            by_device.setdefault(e.device_id, []).append(e)

        entries_payload = {
            did: [asdict(e) for e in es] for did, es in by_device.items()
        }
        manifest = PackageManifest(
            exported_at=now,
            source_device_id=source_device_id,
            source_scope=source_scope,
            entry_count=len(entries),
        )
        # 校验和在 checksum 字段置空的 manifest 上计算，使导入端可复现
        manifest_bytes_nc = json.dumps(
            manifest.to_dict(), ensure_ascii=False, indent=1
        ).encode("utf-8")
        entries_bytes = json.dumps(
            {"entries": entries_payload}, ensure_ascii=False, indent=1
        ).encode("utf-8")
        manifest.checksum = hashlib.sha256(
            manifest_bytes_nc + entries_bytes
        ).hexdigest()
        manifest_bytes = json.dumps(
            manifest.to_dict(), ensure_ascii=False, indent=1
        ).encode("utf-8")

        directory = os.path.dirname(output_path) or "."
        os.makedirs(directory, exist_ok=True)
        tmp = output_path + ".tmp"
        with tarfile.open(tmp, "w:gz") as tar:
            self._add(tar, PACKAGE_NAME, manifest_bytes)
            self._add(tar, ENTRIES_NAME, entries_bytes)
        os.replace(tmp, output_path)
        return output_path

    @staticmethod
    def _add(tar: tarfile.TarFile, name: str, data: bytes) -> None:
        info = tarfile.TarInfo(name=name)
        info.size = len(data)
        info.mtime = time.time()
        tar.addfile(info, io.BytesIO(data))

    # -- 导入 -----------------------------------------------------------
    def import_package(self, package_path: str) -> ImportResult:
        """读取 bot 包 tarball，校验完整性，合并到本地信任注册表。

        只合并未过期、未重复的条目；明文 token 永不恢复（只保留哈希）。
        """
        result = ImportResult()
        try:
            with tarfile.open(package_path, "r:gz") as tar:
                manifest_file = tar.extractfile(PACKAGE_NAME)
                entries_file = tar.extractfile(ENTRIES_NAME)
                if manifest_file is None or entries_file is None:
                    result.errors.append("缺少 manifest.json 或 entries.json")
                    return result
                manifest_bytes = manifest_file.read()
                entries_bytes = entries_file.read()
        except (tarfile.TarError, FileNotFoundError, OSError) as exc:
            result.errors.append(f"无法打开包: {exc}")
            return result

        try:
            manifest = PackageManifest(**json.loads(manifest_bytes))
            entries_data = json.loads(entries_bytes)
        except (json.JSONDecodeError, TypeError) as exc:
            result.errors.append(f"包内容解析失败: {exc}")
            return result

        stored_checksum = manifest.checksum
        # 版本/格式优先校验：先拒不支持的包，再校验完整性
        if manifest.version != VERSION or manifest.format != FORMAT:
            result.errors.append(
                f"不支持的包版本/格式: v{manifest.version} {manifest.format}"
            )
            return result
        # 与导出端一致：在 checksum 字段置空的 manifest 上复现校验和
        manifest.checksum = ""
        manifest_bytes_nc = json.dumps(
            manifest.to_dict(), ensure_ascii=False, indent=1
        ).encode("utf-8")
        expected_checksum = hashlib.sha256(
            manifest_bytes_nc + entries_bytes
        ).hexdigest()
        if stored_checksum != expected_checksum:
            result.errors.append("包校验和不匹配（可能已被篡改）")
            return result

        now = time.time()
        with self._lock:
            self._sync_if_changed()
            for device_id, entries in entries_data.get("entries", {}).items():
                for raw in entries:
                    try:
                        entry = TokenEntry(**raw)
                    except TypeError:
                        result.skipped += 1
                        continue
                    if entry.expired:
                        result.skipped += 1
                        continue
                    existing = self._trusted.get(device_id, [])
                    if any(e.token_hash == entry.token_hash for e in existing):
                        result.skipped += 1
                        continue
                    self._trusted.setdefault(device_id, []).append(entry)
                    result.imported += 1
            self._save()
        return result

    # -- 查询 -----------------------------------------------------------
    def trusted_devices(self) -> list[str]:
        with self._lock:
            self._sync_if_changed()
            return sorted(self._trusted.keys())

    def entries_for(self, device_id: str) -> list[TokenEntry]:
        with self._lock:
            self._sync_if_changed()
            return list(self._trusted.get(device_id, []))
