# tests/regress/test_regress_devices_routes.py
"""回归守卫（2026-12-06 P0）：跨设备 service 经 HTTP 暴露给网页端。

S1/S2/S3 service 已存在但长期只有 Python 层 + 测试，网页端无入口。
本守卫锁死 /api/device 路由契约：本机状态、配对码换取、服务器增删、
bot 包导出导入，且 token 明文不落盘。
"""
import json
import os

import pytest

from api.routes import devices


@pytest.fixture
def isolated(monkeypatch, tmp_path):
    """把配对 store / servers.json / bot_trust 都指向 tmp，绝不碰生产 ~/.xiaolei。"""
    from core.services.bot_package import BotPackageManager as RealBotPackageManager
    from core.services.pairing import PairingStore as RealPairingStore

    monkeypatch.setattr(devices, "_servers_file", lambda: str(tmp_path / "servers.json"))
    monkeypatch.setattr(devices, "_pairing", lambda: RealPairingStore(path=str(tmp_path / "devices.json")))
    monkeypatch.setattr(devices, "BotPackageManager", lambda: RealBotPackageManager(trust_path=str(tmp_path / "bot_trust.json")))
    monkeypatch.setattr(devices, "_state_dir_path", lambda: str(tmp_path))
    return tmp_path


def test_device_status_exposes_lan_addresses(isolated, monkeypatch):
    monkeypatch.setattr(
        "core.services.mdns_responder.lan_addresses",
        lambda: ["192.168.1.10"],
    )
    st = devices.device_status()
    assert st["lan_addresses"] == ["192.168.1.10"]
    assert st["lan_url"] == "http://192.168.1.10:8801"
    assert st["advertise_available"] is True
    assert st["service_type"] == "_xiaolei._tcp"


def test_issue_code_and_add_server_flow(isolated):
    """下发码 → 对端换 token → 登记服务器；token 明文只在返回体，不落 servers.json。"""
    code_resp = devices.issue_code(devices.IssueCodeReq(device_id="phone-A"))
    code = code_resp["code"]
    assert len(code) == 8 and code.isdigit()

    added = devices.add_server(devices.AddServerReq(
        name="我的手机", url="http://192.168.1.10:8801/",
        code=code, device_id="phone-A",
    ))
    assert added["url"] == "http://192.168.1.10:8801"  # 尾斜杠去掉
    assert added["token"].startswith(added["token_redacted"][:8])
    assert "token" not in devices.list_servers()[0], "servers.json 视图不得含明文 token"

    raw = json.loads((isolated / "servers.json").read_text(encoding="utf-8"))
    assert "token" not in raw[0]
    assert raw[0]["token_hash"]

    # 同码重放（60s 幂等窗口）仍可换同一 token
    again = devices.add_server(devices.AddServerReq(
        name="我的手机", url="http://192.168.1.10:8801",
        code=code, device_id="phone-A",
    ))
    assert again["token"] == added["token"]


def test_add_server_rejects_bad_code_or_url(isolated):
    with pytest.raises(Exception):
        devices.add_server(devices.AddServerReq(
            name="x", url="not-a-url", code="12345678", device_id="d1",
        ))
    with pytest.raises(Exception):
        devices.add_server(devices.AddServerReq(
            name="x", url="http://1.2.3.4:8801", code="00000000", device_id="d1",
        ))


def test_remove_server(isolated):
    code = devices.issue_code(devices.IssueCodeReq(device_id="d2"))["code"]
    added = devices.add_server(devices.AddServerReq(
        name="d2", url="http://1.2.3.4:8801", code=code, device_id="d2",
    ))
    assert len(devices.list_servers()) == 1
    devices.remove_server(added["id"])
    assert devices.list_servers() == []


def test_devices_list_is_sanitized(isolated):
    code = devices.issue_code(devices.IssueCodeReq(device_id="d3"))["code"]
    devices.add_server(devices.AddServerReq(
        name="d3", url="http://1.2.3.5:8801", code=code, device_id="d3",
    ))
    rows = devices.list_devices()["devices"]
    assert rows and all("token" not in r for r in rows)
    assert all(r["redacted_token"].endswith("...") for r in rows)


def test_bot_package_export_import(isolated):
    code = devices.issue_code(devices.IssueCodeReq(device_id="d4"))["code"]
    devices.add_server(devices.AddServerReq(
        name="d4", url="http://1.2.3.6:8801", code=code, device_id="d4",
    ))
    out = devices.export_package(devices.ExportReq(output_path=str(isolated / "pkg.tar.gz")))
    assert os.path.getsize(out["path"]) > 0
    res = devices.import_package(devices.ImportReq(package_path=out["path"]))
    assert res["imported"] >= 1 or res["skipped"] >= 1
