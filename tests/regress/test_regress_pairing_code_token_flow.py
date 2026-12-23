"""S2/P1 回归守卫：配对码 → rolling token（对标 OMB pairing flow）。

8 位一次性码（30s TTL）→ 30 天滚动 token（SHA256 存储），60s 重放幂等，
10 失败/60s 锁定 60s。全部指向 tmp_path 下的 devices.json（hermetic：
不写生产 ~/.xiaolei，不走外网）。
"""

import time

from core.services.pairing import (
    CODE_TTL_S,
    LOCK_FAILURES,
    LOCK_FOR_S,
    PairingStore,
    TOKEN_TTL_S,
)


def _store(tmp_path):
    return PairingStore(str(tmp_path / "devices.json"))


def test_issue_code_is_8_digits(tmp_path):
    code = _store(tmp_path).issue_code("dev-a", "client")
    assert len(code) == 8 and code.isdigit()


def test_code_expires_after_ttl(tmp_path, monkeypatch):
    store = _store(tmp_path)
    code = store.issue_code("dev-a", "client")
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now + CODE_TTL_S + 1)
    assert store.exchange_code(code, "dev-a", "client") is None


def test_exchange_returns_hex_token(tmp_path, monkeypatch):
    store = _store(tmp_path)
    code = store.issue_code("dev-a", "admin")
    token = store.exchange_code(code, "dev-a", "admin")
    assert token and len(token) == 64
    assert all(c in "0123456789abcdef" for c in token)
    # 60s 幂等窗口内重放返回同一 token，不重新颁发
    assert store.exchange_code(code, "dev-a", "admin") == token
    # 窗口外不再认（码已作废）
    later = time.time() + 61
    monkeypatch.setattr(time, "time", lambda: later)
    assert store.exchange_code(code, "dev-a", "admin") is None


def test_scope_or_device_mismatch_fails(tmp_path):
    store = _store(tmp_path)
    code = store.issue_code("dev-a", "admin")
    assert store.exchange_code(code, "dev-a", "client") is None
    assert store.exchange_code(code, "dev-b", "admin") is None


def test_ten_failures_lock_device_60s(tmp_path, monkeypatch):
    store = _store(tmp_path)
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    for _ in range(LOCK_FAILURES):
        assert store.exchange_code("00000000", "dev-a", "client") is None
    assert store.is_locked("dev-a")
    assert not store.is_locked("dev-b")  # 其他设备不受影响
    # 锁定期内继续失败不提前解锁
    store.exchange_code("00000000", "dev-a", "client")
    assert store.is_locked("dev-a")
    # 锁定 60s 后自动过期，记录清零
    monkeypatch.setattr(time, "time", lambda: now + LOCK_FOR_S + 1)
    assert not store.is_locked("dev-a")


def test_token_valid_30_days(tmp_path, monkeypatch):
    store = _store(tmp_path)
    code = store.issue_code("dev-a", "client")
    t0 = time.time()
    monkeypatch.setattr(time, "time", lambda: t0)
    token = store.exchange_code(code, "dev-a", "client")
    # 30 天内可校验
    monkeypatch.setattr(time, "time", lambda: t0 + TOKEN_TTL_S - 1)
    assert store.verify_token(token) == {"scope": "client", "device_id": "dev-a"}
    # 30 天过后失效
    monkeypatch.setattr(time, "time", lambda: t0 + TOKEN_TTL_S + 1)
    assert store.verify_token(token) is None


def test_unknown_token_rejected(tmp_path):
    assert _store(tmp_path).verify_token("deadbeef" * 8) is None


def test_store_persists_across_instances(tmp_path):
    path = str(tmp_path / "devices.json")
    store_a = PairingStore(path)
    code = store_a.issue_code("dev-a", "admin")
    token = store_a.exchange_code(code, "dev-a", "admin")
    store_b = PairingStore(path)
    assert store_b.verify_token(token) == {"scope": "admin", "device_id": "dev-a"}


def test_two_devices_real_flow(tmp_path, monkeypatch):
    """双「设备」真实场景：A 下发码，B 换取，token 在两端均可校验。"""
    monkeypatch.setattr("core.services.pairing.CODE_TTL_S", 2)
    monkeypatch.setattr("core.services.pairing.TOKEN_TTL_S", 3)
    path = str(tmp_path / "devices.json")
    device_a = PairingStore(path)  # 发起端
    device_b = PairingStore(path)  # 接收端，共享同一文件
    now = time.time()
    clock = {"t": now}
    monkeypatch.setattr(time, "time", lambda: clock["t"])

    code = device_a.issue_code("dev-a", "admin")  # A 下发 8 位码
    assert len(code) == 8

    token = device_b.exchange_code(code, "dev-a", "admin")  # B 换取
    assert token
    assert device_a.verify_token(token) == {"scope": "admin", "device_id": "dev-a"}
    assert device_b.verify_token(token) == {"scope": "admin", "device_id": "dev-a"}

    # CODE_TTL_S=2s 内重放，60s 幂等窗口命中 → 同一 token（不重新颁发）
    clock["t"] = now + 1
    assert device_a.exchange_code(code, "dev-a", "admin") == token
    assert device_b.exchange_code(code, "dev-a", "admin") == token

    # 窗口外不再认；token 3s 后也过期
    clock["t"] = now + 61
    assert device_b.exchange_code(code, "dev-a", "admin") is None
    clock["t"] = now + 4
    assert device_b.verify_token(token) is None
