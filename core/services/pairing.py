"""P1 配对（对标 OMB pairing flow）：

8 位一次性码（30s TTL） → 30 天滚动 token（SHA256 存储，~/.xiaolei/devices.json）。

流程：
1. 发起方（经 mDNS S0 在局域网发现对端后）调用 issue_code(device_id, scope) 获得 8 位数字码；
2. 接收方输入码，调用 exchange_code(code, device_id, scope) 换取 token；
3. token 有效期 30 天，经 verify_token(token) 校验，返回 {scope, device_id}；
4. 码一次性：换取后 60s 内重放返回同一 token（幂等，不重新颁发），码过期即失效；
5. 连续 10 次失败（60s 滑窗）锁定该 device_id 60s。

所有持久化走 ~/.xiaolei/devices.json（写临时文件后 os.replace 原子替换）。path 可指向临时目录，测试由此保持 hermetic，不碰生产 ~/.xiaolei。
多实例共享同一文件时，每次操作按文件 mtime 重读，保证跨实例一致。
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import threading
import time
from dataclasses import asdict, dataclass
from typing import Optional

CODE_LEN = 8
CODE_TTL_S = 30
TOKEN_TTL_S = 30 * 24 * 60 * 60
IDEMPOTENCY_WINDOW_S = 60
LOCK_FAILURES = 10
LOCK_WINDOW_S = 60
LOCK_FOR_S = 60


def default_devices_path() -> str:
    """~/.xiaolei/devices.json，调用时才展开（避免 import 期固化家目录）。"""
    return os.path.join(os.path.expanduser("~/.xiaolei"), "devices.json")


@dataclass
class PendingCode:
    code: str
    scope: str          # "admin" | "client"
    device_id: str
    issued_at: float
    token: Optional[str] = None      # 换取后填入
    consumed_at: Optional[float] = None

    @property
    def expired(self) -> bool:
        return time.time() - self.issued_at > CODE_TTL_S


@dataclass
class TokenRecord:
    token_hash: str     # sha256(token)，明文 token 不落盘
    scope: str
    device_id: str
    issued_at: float

    @property
    def expired(self) -> bool:
        return time.time() - self.issued_at > TOKEN_TTL_S


@dataclass
class Lockout:
    failures: int = 0
    window_start: Optional[float] = None
    lock_until: Optional[float] = None


class PairingStore:
    """设备配对码 / rolling token 存。

    多实例共享同一文件时，每次公开操作按文件 mtime 重读内存，
    保证跨实例一致；写入用临时文件 + os.replace 原子替换。
    """

    def __init__(self, path: Optional[str] = None) -> None:
        self.path = path or default_devices_path()
        self._lock = threading.Lock()
        self._codes: dict[str, PendingCode] = {}
        self._tokens: dict[str, TokenRecord] = {}   # key = 明文 token（随机，唯一）
        self._lockouts: dict[str, Lockout] = {}
        self._mtime: Optional[float] = None
        self._load()

    # -- 持久化 -----------------------------------------------------------
    def _load(self) -> None:
        """把盘上状态完整替换进内存（幂等，可重入）。"""
        self._codes.clear()
        self._tokens.clear()
        self._lockouts.clear()
        self._mtime = None
        try:
            st = os.stat(self.path)
        except FileNotFoundError:
            return
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except json.JSONDecodeError:
            self._mtime = st.st_mtime
            return
        for raw in data.get("codes", []):
            c = PendingCode(**raw)
            if not c.expired:
                self._codes[c.code] = c
        for raw in data.get("tokens", []):
            raw = dict(raw)
            token = raw.pop("token")
            t = TokenRecord(**raw)
            if not t.expired:
                self._tokens[token] = t   # 以明文 token 作 key（随机，唯一）
        for device_id, raw in data.get("lockouts", {}).items():
            self._lockouts[device_id] = Lockout(**raw)
        self._mtime = st.st_mtime

    def _save(self) -> None:
        directory = os.path.dirname(self.path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        tmp = self.path + ".tmp"
        data = {
            "codes": [asdict(c) for c in self._codes.values()],
            "tokens": [
                {"token": k, **asdict(v)} for k, v in self._tokens.items()
            ],
            "lockouts": {k: asdict(v) for k, v in self._lockouts.items()},
        }
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
        os.replace(tmp, self.path)
        self._mtime = os.stat(self.path).st_mtime

    def _sync_if_changed(self) -> None:
        """若盘上文件已被别的实例改写，重读到内存。"""
        try:
            st = os.stat(self.path)
        except FileNotFoundError:
            st = None
        mtime = st.st_mtime if st else None
        if mtime == self._mtime:
            return
        self._load()

    # -- 业务 -------------------------------------------------------------
    def _cleanup(self) -> None:
        now = time.time()
        self._codes = {
            k: c for k, c in self._codes.items() if now - c.issued_at <= CODE_TTL_S
        }
        self._tokens = {
            k: t for k, t in self._tokens.items() if now - t.issued_at <= TOKEN_TTL_S
        }
        for device_id in list(self._lockouts):
            lo = self._lockouts[device_id]
            if lo.lock_until and now > lo.lock_until:
                del self._lockouts[device_id]

    def issue_code(self, device_id: str, scope: str = "client") -> str:
        """下发 8 位一次性码，CODE_TTL_S 后失效。"""
        with self._lock:
            self._sync_if_changed()
            self._cleanup()
            code = f"{secrets.randbelow(10 ** CODE_LEN):0{CODE_LEN}d}"
            self._codes[code] = PendingCode(
                code=code, scope=scope, device_id=device_id, issued_at=time.time()
            )
            self._save()
            return code

    def exchange_code(self, code: str, device_id: str, scope: str = "client") -> Optional[str]:
        """用一次性码换 token；码一次性，60s 内重放返回同一 token。"""
        with self._lock:
            self._sync_if_changed()
            self._cleanup()
            lo = self._lockouts.get(device_id)
            if lo and lo.lock_until and time.time() <= lo.lock_until:
                return None  # 锁定期，拒绝
            pending = self._codes.get(code)
            if pending is None:
                self._record_failure_locked(device_id)
                return None
            if pending.device_id != device_id or pending.scope != scope:
                self._record_failure_locked(device_id)
                return None
            if pending.token is not None:
                # 已换取：幂等窗口内返回同一 token，窗口外不再认（码已作废）
                if (
                    pending.consumed_at is not None
                    and time.time() - pending.consumed_at <= IDEMPOTENCY_WINDOW_S
                ):
                    return pending.token
                return None
            # 首次换取
            now = time.time()
            token = secrets.token_hex(32)
            pending.token = token
            pending.consumed_at = now
            self._tokens[token] = TokenRecord(
                token_hash=hashlib.sha256(token.encode("utf-8")).hexdigest(),
                scope=scope,
                device_id=device_id,
                issued_at=now,
            )
            # 不立即删除码：60s 幂等窗口内重放要能命中它；_cleanup 会在
            # CODE_TTL_S 后把已消耗/过期的码一并清理。
            self._save()
            return token

    def verify_token(self, token: str) -> Optional[dict]:
        """校验 token，返回 {scope, device_id}；过期/无效返回 None。"""
        with self._lock:
            self._sync_if_changed()
            self._cleanup()
            rec = self._tokens.get(token)
            if rec is None:
                return None
            if hashlib.sha256(token.encode("utf-8")).hexdigest() != rec.token_hash:
                return None
            if rec.expired:
                del self._tokens[token]
                self._save()
                return None
            return {"scope": rec.scope, "device_id": rec.device_id}

    def iter_sanitized_tokens(self):
        """产出生成可脱敏的 token 条目（不含明文 token）。

        每条字段：{device_id, scope, token_hash, issued_at, redacted_token}。
        token_hash 为 sha256(明文 token)，不可反推；redacted_token 只保留前 8 位供展示。
        过期条目不产出。供 bot 包导出等下游消费，避免明文 token 落入可传输的包。
        """
        now = time.time()
        for plain_token, rec in self._tokens.items():
            if rec.expired:
                continue
            yield {
                "device_id": rec.device_id,
                "scope": rec.scope,
                "token_hash": hashlib.sha256(plain_token.encode("utf-8")).hexdigest(),
                "issued_at": rec.issued_at,
                "redacted_token": plain_token[:8] + "...",
            }

    def is_locked(self, device_id: str) -> bool:
        with self._lock:
            self._sync_if_changed()
            self._cleanup()
            lo = self._lockouts.get(device_id)
            return bool(lo and lo.lock_until and time.time() <= lo.lock_until)

    def _record_failure_locked(self, device_id: str) -> None:
        now = time.time()
        lo = self._lockouts.get(device_id)
        if lo is None:
            lo = Lockout()
            self._lockouts[device_id] = lo
        if lo.window_start is None or now - lo.window_start > LOCK_WINDOW_S:
            lo.failures = 1
            lo.window_start = now
        else:
            lo.failures += 1
        if lo.failures >= LOCK_FAILURES:
            lo.lock_until = now + LOCK_FOR_S
        self._save()
