"""S1/P0 回归守卫：mDNS/DNS-SD 应答器（对标 OMB companion/mdns.ts，answer-only）。

P0 是**新增能力**，守卫钉三条工程红线（对照 OMB mdns.test.ts 的口径）：
① 畸形报文只回 None 永不抛（socket 线程不能崩）；
② flush 位策略：共享 PTR 与 legacy（非 5353 源端口）应答一律不带 0x8000（RFC 6762 §10.2/§6.7），
   QU 位单播应答保留（发问方在 5353 上有缓存，§5.4）；
③ IP 变化重宣告 / 撤宣告（Goodbye TTL=0，轮询只在过渡态动作，宣告失败按网络状态记录、不换网不重试）。

全部 hermetic：纯函数 + 假 socket（记录 pin/send ops，与 OMB FakeSocket 同口径），
不绑真组播、不写生产目录；仅 1 例真 socket 走 loopback 单播（ephemeral 端口）。
"""

import struct

import pytest

import core.services.mdns_responder as mod
from core.services.mdns_responder import (
    GOODBYE_FLUSH_S,
    MDNS_ADDRESS,
    MDNS_PORT,
    SERVICE_ENUMERATION,
    TTL_HOST,
    TTL_SERVICE,
    TYPE_A,
    TYPE_ANY,
    TYPE_PTR,
    TYPE_SRV,
    TYPE_TXT,
    AddressWatcher,
    MdnsResponder,
    Record,
    ServiceInfo,
    _decode_name,
    answers_for,
    announcement,
    clamp_bytes,
    decode_message,
    default_host_name,
    dns_label,
    encode_name,
    encode_response,
    is_on_link,
    lan_addresses,
    service_records,
    tailscale_address,
)

SERVICE = ServiceInfo(
    name="Admin's Mac",
    type="_xiaolei._tcp",
    port=8801,
    host="xiaolei-1a2b3c4d.local",
    addresses=["192.168.1.42"],
    txt=["v=1", "url=http://192.168.1.42:8801"],
)
INSTANCE = "Admin's Mac._xiaolei._tcp.local"
SERVICE_NAME = "_xiaolei._tcp.local"
HOMES = ["192.168.1.42", "10.0.0.7"]
PINNED_BURST = [op for a in HOMES for op in (("pin", a), ("send", MDNS_ADDRESS, MDNS_PORT))]


# ── 假 socket：与 OMB FakeSocket 同款 ops 记录口径 ─────────────────────────

class FakeSocket:
    def __init__(self):
        self.ops = []
        self.packets = []
        self.bound = None
        self.closed = False

    def settimeout(self, _t):
        pass

    def bind(self, addr):
        self.bound = addr

    def set_multicast_ttl(self, _ttl):
        pass

    def set_multicast_iface(self, address):
        self.ops.append(("pin", address))

    def join_multicast(self, _group, address=""):
        self.ops.append(("join", address))

    def sendto(self, data, dest):
        self.ops.append(("send", dest[0], dest[1]))
        self.packets.append(data)

    def close(self):
        self.closed = True


def make_query(name, qtype, ident=0, unicast=False):
    header = struct.pack(">HHHHHH", ident, 0, 1, 0, 0, 0)
    klass = 0x8001 if unicast else 1
    return header + encode_name(name) + struct.pack(">HH", qtype, klass)


def parse_records(buf):
    """对照报文格式本身，而不是自己的解码器：手工走头。"""
    qcount, acount, _, arcOUNT = struct.unpack_from(">HHHH", buf, 4)
    offset = 12
    for _ in range(qcount):
        _, offset = _decode_name(buf, offset)
        offset += 4
    records = []
    for _ in range(acount + arcOUNT):
        rname, offset = _decode_name(buf, offset)
        rtype, klass, ttl, rlen = struct.unpack_from(">HHIH", buf, offset)
        rdata = buf[offset + 10 : offset + 10 + rlen]
        offset += 10 + rlen
        records.append({"name": rname, "type": rtype, "klass": klass, "ttl": ttl, "rdata": rdata})
    return records


def patch_link(monkeypatch, allowed):
    """handle 的 on-link 闸门走模块全局 is_on_link；钉死「问过且拒绝就不答」。"""
    monkeypatch.setattr(mod, "is_on_link", lambda src, *_a, **_k: src in allowed)


def _responder(fake, **kw):
    # announce_delays=()：不排定时器，手动调 _announce()，断言零竞态
    return MdnsResponder(
        port=0,
        multicast=kw.pop("multicast", True),
        socket_factory=lambda: fake,
        announce_delays=(),
        **kw,
    )


def _service_with(addresses):
    return ServiceInfo(**{**SERVICE.__dict__, "addresses": addresses})


# ── 线上格式：对照报文格式本身，而不是对照自己的解码器 ────────────────────

def test_encode_name_labels():
    assert encode_name("a.bc") == bytes([1, 0x61, 2, 0x62, 0x63, 0])
    assert encode_name("") == b"\x00"
    with pytest.raises(ValueError, match="63 bytes"):
        encode_name("x" * 64)


def test_decode_message_roundtrip_and_qu_bit():
    msg = decode_message(make_query(SERVICE_NAME, TYPE_PTR, ident=7))
    assert msg is not None and msg.id == 7 and not msg.response
    assert msg.questions[0].name == SERVICE_NAME and not msg.questions[0].unicast
    direct = decode_message(make_query(SERVICE_NAME, TYPE_PTR, unicast=True))
    assert direct.questions[0].unicast is True


def test_compression_pointer_followed_but_bounded():
    name = encode_name(SERVICE_NAME)
    header = struct.pack(">HHHHHH", 0, 0, 1, 0, 0, 0)
    suffix = struct.pack(">HH", TYPE_PTR, 1)
    pointer = struct.pack(">H", 0xC000 | (12 + 2 + 4))
    packet = header + pointer + suffix + name
    assert decode_message(packet).questions[0].name == SERVICE_NAME
    loop = header + struct.pack(">H", 0xC00C) + suffix  # points at itself
    assert decode_message(loop) is None


def test_malformed_packets_never_throw():
    assert decode_message(b"") is None
    assert decode_message(b"\x00" * 5) is None
    lier = struct.pack(">HHHHHH", 0, 0, 9, 0, 0, 0)  # 9 个问题、0 个问题的字节
    assert decode_message(lier) is None
    short_q = struct.pack(">HHHHHH", 0, 0, 1, 0, 0, 0) + b"@a"  # 64 字节的 label 截断
    assert decode_message(short_q) is None


def test_record_encoding_wire_format():
    parsed = parse_records(encode_response(announcement(SERVICE)))
    assert len(parsed) == 4
    ptr, srv, txt, a = parsed
    # 共享 PTR 禁带 flush 位（§10.2），独有记录带 0x8001
    assert ptr["klass"] == 0x0001
    assert ptr["ttl"] == TTL_SERVICE
    for rec in (srv, txt, a):
        assert rec["klass"] == 0x8001
    assert srv["ttl"] == TTL_HOST
    assert srv["rdata"][4:6] == struct.pack(">H", 8801)  # port（priority/weight 各 2 字节后）
    assert txt["rdata"][0] == 3 and txt["rdata"][1:4] == b"v=1"
    assert a["rdata"] == bytes([192, 168, 1, 42])


def test_goodbye_is_same_records_with_zero_ttl():
    parsed = parse_records(encode_response(announcement(SERVICE), [], ttl=0))
    assert len(parsed) == 4
    assert all(rec["ttl"] == 0 for rec in parsed)
    assert next(rec["klass"] for rec in parsed if rec["type"] == TYPE_PTR) == 0x0001


def test_legacy_reply_keeps_flush_off_everywhere_and_echoes_id():
    q = decode_message(make_query(SERVICE_NAME, TYPE_PTR, ident=42))
    parsed = parse_records(
        encode_response(
            [service_records(SERVICE)["ptr"]],
            [],
            ident=q.id,
            questions=q.questions,
            legacy=True,
        )
    )
    assert all(rec["klass"] == 0x0001 for rec in parsed)


def test_empty_txt_is_one_zero_length_string():
    rec = Record(INSTANCE, TYPE_TXT, [])
    parsed = parse_records(encode_response([rec]))
    assert list(parsed[0]["rdata"]) == [0]


# ── answersFor ─────────────────────────────────────────────────────────────

def _ask(name, qtype):
    return answers_for(decode_message(make_query(name, qtype)), SERVICE)


def test_answers_for_browse_resolution_attached():
    answers, additionals = _ask(SERVICE_NAME, TYPE_PTR)
    assert len(answers) == 1 and answers[0].data == INSTANCE
    assert sorted(r.type for r in additionals) == sorted([TYPE_A, TYPE_TXT, TYPE_SRV])


def test_answers_for_resolve_and_address_lookup():
    answers, additionals = _ask(INSTANCE, TYPE_SRV)
    assert answers[0].data == {"port": 8801, "target": SERVICE.host}
    assert additionals[0].type == TYPE_A
    assert _ask(INSTANCE, TYPE_TXT)[0][0].type == TYPE_TXT
    host_answers, _ = _ask(SERVICE.host, TYPE_A)
    assert host_answers[0].data == "192.168.1.42"


def test_answers_for_any_never_twice_and_enumeration():
    answers, additionals = _ask(INSTANCE, TYPE_ANY)
    assert sorted(r.type for r in answers) == sorted([TYPE_TXT, TYPE_SRV])
    assert [r.type for r in additionals] == [TYPE_A]
    enum_answers, _ = _ask(SERVICE_ENUMERATION, TYPE_PTR)
    assert enum_answers[0].data == SERVICE_NAME


def test_answers_for_case_insensitive_and_silent_about_foreign():
    assert len(_ask(SERVICE_NAME.upper(), TYPE_PTR)[0]) == 1
    assert _ask("_ssh._tcp.local", TYPE_PTR)[0] == []
    assert _ask("someone-else.local", TYPE_A)[0] == []
    assert _ask(SERVICE.host, TYPE_SRV)[0] == []
    response = encode_response(announcement(SERVICE))
    assert answers_for(decode_message(response), SERVICE) == ([], [])


# ── 命名与地址 ─────────────────────────────────────────────────────────────

def test_dns_label_single_valid_label():
    assert dns_label("Dr. Smith's computer") == "Dr  Smith's computer"
    assert len(dns_label("x" * 200)) <= 63
    assert len(dns_label("é" * 60).encode("utf-8")) <= 63
    assert dns_label("") == "XiaoLei"
    assert dns_label("   ") == "XiaoLei"


def test_default_host_name_hashed_and_stable():
    import hashlib

    name = default_host_name("Milinds-MacBook-Pro")
    assert name == "xiaolei-" + hashlib.sha256(b"Milinds-MacBook-Pro").hexdigest()[:8] + ".local"
    assert default_host_name("Milinds-MacBook-Pro") == name
    assert default_host_name("another-machine") != name
    assert "Milinds-MacBook-Pro" not in name


class _FakeIP:
    def __init__(self, ip, family, internal=False):
        self.ip = ip
        self.family = family
        self.internal = internal


class _FakeIface:
    def __init__(self, name, ips):
        self.name = name
        self.ips = ips


def test_lan_addresses_ranking_and_filters():
    import socket as _s

    # 故意最差的排前面：插入顺序不许赢
    assert lan_addresses([
        _FakeIface("utun4", [_FakeIP("100.102.178.88", _s.AF_INET)]),
        _FakeIface("bridge100", [_FakeIP("192.168.64.1", _s.AF_INET)]),
        _FakeIface("vmnet1", [_FakeIP("192.168.105.1", _s.AF_INET)]),
        _FakeIface("en0", [_FakeIP("192.168.1.42", _s.AF_INET)]),
    ]) == ["192.168.1.42", "100.102.178.88", "192.168.64.1", "192.168.105.1"]
    # 不认识的实物网口（中文名）排在虚拟/桥接前面
    assert lan_addresses([
        _FakeIface("vEthernet (WSL)", [_FakeIP("172.19.96.1", _s.AF_INET)]),
        _FakeIface("以太网", [_FakeIP("192.168.0.9", _s.AF_INET)]),
    ]) == ["192.168.0.9", "172.19.96.1"]
    # loopback 与 169.254 丢弃
    assert lan_addresses([
        _FakeIface("lo0", [_FakeIP("127.0.0.1", _s.AF_INET, internal=True)]),
        _FakeIface("en0", [_FakeIP("169.254.7.7", _s.AF_INET)]),
    ]) == []


def test_tailscale_cgnat_detection():
    assert tailscale_address(["192.168.1.42", "100.102.178.88"]) == "100.102.178.88"
    assert tailscale_address(["100.63.255.255"]) is None
    assert tailscale_address(["100.128.0.1"]) is None
    assert tailscale_address([]) is None


def test_is_on_link_by_netmask():
    ifaces = [
        {"address": "127.0.0.1", "netmask": "255.0.0.0"},
        {"address": "192.168.1.42", "netmask": "255.255.255.0"},
        {"address": "100.102.178.88", "netmask": "255.192.0.0"},
    ]
    assert is_on_link("192.168.1.7", ifaces) is True
    assert is_on_link("127.0.0.1", ifaces) is True
    assert is_on_link("100.102.178.1", ifaces) is True
    assert is_on_link("::ffff:192.168.1.7", ifaces) is True  # udp4 的映射形式
    assert is_on_link("192.168.2.7", ifaces) is False
    assert is_on_link("8.8.8.8", ifaces) is False
    assert is_on_link("not-an-address", ifaces) is False


def test_clamp_bytes_utf8_aware():
    assert clamp_bytes("Ada's computer", 200) == "Ada's computer"
    cjk = "小熊" * 60  # 2 字 × 6 字节 × 60
    clamped = clamp_bytes(cjk, 200)
    assert 194 < len(clamped.encode("utf-8")) <= 200
    assert clamp_bytes("abc\U0001F600", 6) == "abc"
    assert clamp_bytes("\U0001F600", 4) == "\U0001F600"
    assert clamp_bytes("\U0001F600", 3) == ""


# ── MdnsResponder（假 socket 驱动）─────────────────────────────────────────

def test_announce_pins_each_interface_then_sends():
    fake = FakeSocket()
    resp = _responder(fake)
    assert resp.start(_service_with(HOMES)) is True
    fake.ops.clear()
    resp._announce()
    assert fake.ops == PINNED_BURST
    assert len(fake.packets) == len(HOMES)  # 每个接口各发一份（同一载荷）
    resp.stop()
    assert fake.closed is True


def test_stop_sends_goodbye_per_interface_in_same_pin_order():
    fake = FakeSocket()
    resp = _responder(fake)
    assert resp.start(_service_with(HOMES)) is True
    fake.ops.clear()
    fake.packets.clear()
    resp.stop()
    assert fake.ops == PINNED_BURST
    parsed = parse_records(fake.packets[0])
    assert all(rec["ttl"] == 0 for rec in parsed)


def test_goodbye_deadline_bounded(monkeypatch):
    """250ms flush 上限：第二块网卡 pin 前预算耗尽 → 只发第一块，不让关机卡在已消失的网络上。"""

    class _FakeClock:
        def __init__(self):
            self._seq = [0.0, 0.0, 10.0]
            self._i = 0

        def monotonic(self):
            value = self._seq[min(self._i, len(self._seq) - 1)]
            self._i += 1
            return value

    monkeypatch.setattr(mod, "time", _FakeClock())
    fake = FakeSocket()
    resp = _responder(fake)
    assert resp.start(_service_with(HOMES)) is True
    fake.ops.clear()
    resp.stop()
    assert fake.ops == [("pin", "192.168.1.42"), ("send", MDNS_ADDRESS, MDNS_PORT)]


def test_multicast_answer_pins_like_announcement(monkeypatch):
    patch_link(monkeypatch, {"192.168.1.7"})
    fake = FakeSocket()
    resp = _responder(fake)
    resp.start(_service_with(HOMES))
    fake.ops.clear()
    resp.handle(make_query(SERVICE_NAME, TYPE_PTR), "192.168.1.7", MDNS_PORT)
    assert fake.ops == PINNED_BURST
    resp.stop()


def test_unicast_answer_goes_straight_to_asker_never_pinned(monkeypatch):
    patch_link(monkeypatch, {"127.0.0.1"})
    fake = FakeSocket()
    resp = _responder(fake)
    resp.start(SERVICE)
    fake.ops.clear()
    # 非 5353 源端口 = legacy 解析器 → 单播回给发问方，kernel 路由，不 pin
    resp.handle(make_query(SERVICE_NAME, TYPE_PTR, ident=9), "127.0.0.1", 40404)
    assert fake.ops == [("send", "127.0.0.1", 40404)]
    resp.stop()


def test_qu_bit_alone_triggers_unicast_reply(monkeypatch):
    patch_link(monkeypatch, {"127.0.0.1"})
    fake = FakeSocket()
    resp = _responder(fake)
    resp.start(SERVICE)
    fake.ops.clear()
    resp.handle(make_query(INSTANCE, TYPE_SRV, ident=9, unicast=True), "127.0.0.1", MDNS_PORT)
    assert fake.ops == [("send", "127.0.0.1", MDNS_PORT)]
    parsed = parse_records(fake.packets[0])
    # QU 发问方在 5353 上有缓存（§5.4）→ flush 位保留
    assert parsed and all(rec["klass"] == 0x8001 for rec in parsed)
    resp.stop()


def test_same_qu_question_from_legacy_port_drops_flush_bit(monkeypatch):
    patch_link(monkeypatch, {"127.0.0.1"})
    fake = FakeSocket()
    resp = _responder(fake)
    resp.start(SERVICE)
    fake.ops.clear()
    resp.handle(make_query(INSTANCE, TYPE_SRV, ident=9, unicast=True), "127.0.0.1", 40404)
    parsed = parse_records(fake.packets[0])
    assert all(rec["klass"] == 0x0001 for rec in parsed)
    resp.stop()


def test_off_link_source_gets_no_answer(monkeypatch):
    patch_link(monkeypatch, {"192.168.1.7"})
    fake = FakeSocket()
    resp = _responder(fake)
    resp.start(SERVICE)
    fake.ops.clear()
    resp.handle(make_query(SERVICE_NAME, TYPE_PTR), "203.0.113.9", MDNS_PORT)
    assert fake.ops == []
    resp.stop()


def test_garbage_on_socket_ignored_and_refusal_semantics(monkeypatch):
    patch_link(monkeypatch, {"127.0.0.1"})
    fake = FakeSocket()
    resp = _responder(fake)
    resp.start(SERVICE)
    fake.ops.clear()
    for junk in (b"", b"hello", b"\xff" * 600, struct.pack(">HHHHHH", 0, 0, 3, 0, 0, 0)):
        resp.handle(junk, "127.0.0.1", MDNS_PORT)  # 永不抛、不发包
    assert fake.ops == []
    # 宣告失败是条件、不是异常：无地址拒收，有地址重新可启
    assert resp.start(_service_with([])) is False
    assert resp.advertising is False
    assert resp.start(SERVICE) is True
    assert resp.advertising is True
    resp.stop()
    assert resp.advertising is False
    assert resp.bound_port() is None


def test_vanishing_interface_skipped_not_fatal():
    class Vanishing(FakeSocket):
        def set_multicast_iface(self, address):
            if address == "10.0.0.7":
                raise OSError("EADDRNOTAVAIL")
            super().set_multicast_iface(address)

    fake = Vanishing()
    resp = _responder(fake)
    assert resp.start(_service_with(HOMES)) is True
    fake.ops.clear()
    resp._announce()
    assert fake.ops == [("pin", "192.168.1.42"), ("send", MDNS_ADDRESS, MDNS_PORT)]
    assert resp.advertising is True
    resp.stop()


# ── 真 socket 单播冒烟（ephemeral 端口 + 127.0.0.1，无组播路由的容器也能跑）

def test_real_socket_answers_legacy_unicast_query(monkeypatch):
    import socket as _s

    patch_link(monkeypatch, {"127.0.0.1"})
    resp = MdnsResponder(port=0, multicast=False, announce_delays=(0.0,))
    assert resp.start(SERVICE) is True
    try:
        port = resp.bound_port()
        client = _s.socket(_s.AF_INET, _s.SOCK_DGRAM)
        client.settimeout(3.0)
        client.bind(("127.0.0.1", 0))
        client.sendto(make_query(SERVICE_NAME, TYPE_PTR, ident=42), ("127.0.0.1", port))
        buf, _ = client.recvfrom(65535)
        client.close()
        assert struct.unpack(">H", buf[:2])[0] == 42  # legacy 应答回显 id
        parsed = parse_records(buf)
        assert parsed[0]["type"] == TYPE_PTR and parsed[0]["name"] == SERVICE_NAME
        assert any(rec["type"] == TYPE_SRV for rec in parsed)
        for rec in parsed:
            assert rec["klass"] == 0x0001  # legacy：全报文无 flush 位
    finally:
        resp.stop()


# ── AddressWatcher：IP 变化重宣告 / 撤宣告 ────────────────────────────────

def test_watcher_act_only_on_transitions():
    state = {"addrs": ["192.168.1.42"]}
    events = []
    watcher = AddressWatcher(
        addresses=lambda: state["addrs"],
        advertise=lambda: (events.append("adv:" + ",".join(state["addrs"])) or True),
        withdraw=lambda: events.append("withdraw"),
        log=lambda _l: None,
    )
    watcher.check()
    assert events == ["adv:192.168.1.42"]
    watcher.check()  # 无变化 → 不动作
    assert events == ["adv:192.168.1.42"]
    state["addrs"] = ["192.168.1.42", "10.0.0.7"]
    watcher.check()
    assert events[-1] == "adv:192.168.1.42,10.0.0.7"
    state["addrs"] = []
    watcher.check()
    assert events[-1] == "withdraw"


def test_watcher_failed_advertise_recorded_no_retry_until_change():
    state = {"addrs": ["10.0.0.7"], "ok": False}
    calls = []

    def advertise():
        calls.append(1)
        return state["ok"]

    watcher = AddressWatcher(
        addresses=lambda: state["addrs"],
        advertise=advertise,
        withdraw=lambda: calls.append("w"),
        log=lambda _l: None,
    )
    watcher.check()
    assert calls == [1]
    watcher.check()  # 同一网络状态宣告失败 → 不重试（失败归属这个网）
    assert calls == [1]
    state["ok"] = True
    state["addrs"] = ["10.0.0.7", "192.168.1.42"]  # 换网才再试
    watcher.check()
    assert calls == [1, 1]


def test_watcher_survives_advertise_throwing():
    state = {"addrs": ["10.0.0.7"]}
    lines = []
    watcher = AddressWatcher(
        addresses=lambda: state["addrs"],
        advertise=lambda: (_ for _ in ()).throw(RuntimeError("boom")),
        withdraw=lambda: None,
        log=lines.append,
    )
    watcher.check()
    assert any("advertise failed" in l for l in lines)
    state["addrs"] = []  # 异常不记录 → 过渡态照走撤宣告
    watcher.check()
    assert lines[-1] == "no LAN addresses — advertising paused until a network appears"


def test_watch_interval_and_flush_constants():
    assert mod.WATCH_INTERVAL_S == 30.0
    assert GOODBYE_FLUSH_S == 0.25


def test_lan_addresses_fallback_filters_loopback_and_link_local(monkeypatch):
    """socket.ifattr 不存在时（本环境即如此），lan_addresses 退化到
    gethostbyname_ex 枚举：丢掉 loopback/169.254，其余按发现顺序保留。"""
    import socket as _s

    fake_addrs = ["192.168.1.42", "127.0.0.1", "169.254.7.7", "10.0.0.7"]
    monkeypatch.setattr(_s, "gethostbyname_ex", lambda h: ("x", [], list(fake_addrs)))
    assert lan_addresses() == ["192.168.1.42", "10.0.0.7"]
