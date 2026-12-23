"""mDNS / DNS-SD responder (RFC 6762/6763), answer-only: it neither browses
nor probes for name conflicts (§8.1).

P0 对标 OpenMausBot `companion/src/mdns.ts` + `listener.ts` + `advertise-watch.ts`
（2026-12-02 移植）。三个必须保留的工程细节：

- **answer-only + on-link 过滤**（§5.5/§11）：只回答与本机同网段（按 netmask 判定）
  的查询，防止成为别的网段的 UDP 反射器；
- **TTL 分层**：主机记录 120s、服务记录 4500s；下线发 **Goodbye**（TTL=0，
  250ms flush 上限，不让关机卡在已消失的网络上）；
- **IP 变化重宣告**（`AddressWatcher`）：30s 轮询本机 IP 集合，IP 没了 →
  撤宣告，IP 变了 → 重绑地址重宣告。

纯 stdlib（socket/threading/hashlib），无第三方依赖。

真机冒烟：
    python -m core.services.mdns_responder          # 宣告 _xiaolei._tcp:8801
    dns-sd -B _xiaolei._tcp.local                   # 另一台同 WiFi 设备发现
"""
from __future__ import annotations

import hashlib
import os
import re
import socket
import struct
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence

MDNS_ADDRESS = "224.0.0.251"
MDNS_PORT = 5353
# RFC 6762 §10: host records are short-lived, service records are not.
TTL_HOST = 120
TTL_SERVICE = 4500
# RFC 6762 §11 — multicast DNS must not be routed off the link.
MULTICAST_TTL = 255
GOODBYE_FLUSH_S = 0.25
# Networks change on the minutes scale; 30s is the upkeep cadence.
WATCH_INTERVAL_S = 30.0

TYPE = {"A": 1, "PTR": 12, "TXT": 16, "SRV": 33, "ANY": 255}
TYPE_A, TYPE_PTR, TYPE_TXT, TYPE_SRV, TYPE_ANY = 1, 12, 16, 33, 255
CLASS_IN = 1
# Top bit of a record's class: "this replaces whatever you cached."
FLUSH = 0x8000
# Top bit of a question's class: "answer me directly, not to the group."
QU = 0x8000
# The meta-query browsers use to enumerate service types on a network.
SERVICE_ENUMERATION = "_services._dns-sd._udp.local"


def to_ipv4(address: str) -> Optional[int]:
    """`224.0.0.251` → 3758692081; None if not a plain IPv4 dotted quad."""
    plain = re.sub(r"^::ffff:", "", address, flags=re.I).split("%")[0]
    parts = plain.split(".")
    if len(parts) != 4:
        return None
    out = 0
    for part in parts:
        if not part.isdigit() or len(part) > 3:
            return None
        octet = int(part)
        if octet > 255:
            return None
        out = out * 256 + octet
    return out


def _default_ifaces() -> List[Dict[str, str]]:
    """[{address, netmask}] for every IPv4 interface, from stdlib ifaddr."""
    out: List[Dict[str, str]] = []
    for iface in socket.ifaddr():
        for ip in iface.ips:
            if ip.family == socket.AF_INET:
                out.append({"address": ip.ip, "netmask": ip.netmask})
    return out


def is_on_link(source: str, ifaces: Optional[Sequence[Dict[str, str]]] = None) -> bool:
    """RFC 6762 §5.5: a responder answers link-local queries only; answering
    anyone makes it an off-link discovery service and a UDP reflector (§11).
    Judged by the interface netmasks; loopback passes."""
    src = to_ipv4(source)
    if src is None:
        return False
    entries = list(ifaces) if ifaces is not None else _default_ifaces()
    for entry in entries:
        address = to_ipv4(entry.get("address", ""))
        mask = to_ipv4(entry.get("netmask", ""))
        if address is None or mask is None:
            continue
        if ((src ^ address) & mask) == 0:
            return True
    return False


# ---------------------------------------------------------------------------
# wire format
# ---------------------------------------------------------------------------

@dataclass
class Question:
    name: str
    type: int
    unicast: bool = False


@dataclass
class DnsMessage:
    id: int
    response: bool
    questions: List[Question]


@dataclass
class Record:
    name: str
    type: int
    data: Any  # A: "1.2.3.4" / PTR: name / TXT: [str] / SRV: {"port","target"}


def encode_name(name: str) -> bytes:
    chunks: List[bytes] = []
    for label in name.split("."):
        if not label:
            continue
        raw = label.encode("utf-8")
        if len(raw) > 63:
            raise ValueError(f"label longer than 63 bytes: {label}")
        chunks.append(bytes([len(raw)]))
        chunks.append(raw)
    chunks.append(b"\x00")
    return b"".join(chunks)


def _decode_name(buf: bytes, start: int):
    """Follows compression pointers; the returned offset is just past the name
    as written here, not where a followed pointer ended."""
    labels: List[str] = []
    pos = start
    end = start
    jumped = False
    hops = 0
    n = len(buf)
    while True:
        if pos >= n:
            raise ValueError("truncated name")
        length = buf[pos]
        if length == 0:
            if not jumped:
                end = pos + 1
            break
        if (length & 0xC0) == 0xC0:
            if pos + 1 >= n:
                raise ValueError("truncated pointer")
            target = ((length & 0x3F) << 8) | buf[pos + 1]
            if not jumped:
                end = pos + 2
            jumped = True
            # a packet is free to point at itself; we are not free to follow it
            hops += 1
            if hops > 16:
                raise ValueError("compression pointer loop")
            pos = target
            continue
        start_of_label = pos + 1
        if start_of_label + length > n:
            raise ValueError("truncated label")
        labels.append(buf[start_of_label : start_of_label + length].decode("utf-8", "replace"))
        pos = start_of_label + length
        if not jumped:
            end = pos
    return ".".join(labels), end


def decode_message(buf: bytes) -> Optional[DnsMessage]:
    """Every byte here is unauthenticated, so a malformed packet must be a
    `None`, never a throw into the socket handler."""
    try:
        if len(buf) < 12:
            return None
        ident, flags, qcount = struct.unpack_from(">HHH", buf, 0)
        questions: List[Question] = []
        offset = 12
        for _ in range(qcount):
            name, offset = _decode_name(buf, offset)
            if offset + 4 > len(buf):
                return None
            qtype, qclass = struct.unpack_from(">HH", buf, offset)
            offset += 4
            questions.append(Question(name, qtype, (qclass & QU) != 0))
        return DnsMessage(ident, (flags & 0x8000) != 0, questions)
    except Exception:
        return None


def _may_flush(record: Record, legacy: bool) -> bool:
    """The cache-flush bit (RFC 6762 §10.2) is forbidden on shared records (the
    service PTR and the enumeration PTR, which other machines answer too) and
    on legacy-unicast replies (§6.7)."""
    return not legacy and record.type != TYPE_PTR


def _encode_record(record: Record, ttl_override: Optional[int], flush: bool) -> bytes:
    if record.type == TYPE_A:
        octets = [int(x) for x in record.data.split(".")]
        if len(octets) != 4 or any(o < 0 or o > 255 for o in octets):
            raise ValueError(f"not an IPv4 address: {record.data}")
        rdata = bytes(octets)
        ttl = TTL_HOST
    elif record.type == TYPE_PTR:
        rdata = encode_name(record.data)
        ttl = TTL_SERVICE
    elif record.type == TYPE_TXT:
        parts = []
        for entry in record.data:
            raw = entry.encode("utf-8")
            if len(raw) > 255:
                raise ValueError(f"TXT entry longer than 255 bytes: {entry}")
            parts.append(bytes([len(raw)]) + raw)
        # an empty TXT record is one zero-length string, never zero bytes
        rdata = b"".join(parts) if parts else b"\x00"
        ttl = TTL_SERVICE
    elif record.type == TYPE_SRV:
        rdata = struct.pack(">HHH", 0, 0, record.data["port"]) + encode_name(
            record.data["target"]
        )
        ttl = TTL_HOST
    else:
        raise ValueError(f"unsupported record type {record.type}")

    header = struct.pack(
        ">HHIH",
        record.type,
        CLASS_IN | FLUSH if flush else CLASS_IN,
        ttl if ttl_override is None else ttl_override,
        len(rdata),
    )
    return encode_name(record.name) + header + rdata


def encode_response(
    answers: Sequence[Record],
    additionals: Sequence[Record] = (),
    *,
    ident: int = 0,
    ttl: Optional[int] = None,
    questions: Sequence[Question] = (),
    legacy: bool = False,
) -> bytes:
    question_bytes = b"".join(
        encode_name(q.name) + struct.pack(">HH", q.type, CLASS_IN) for q in questions
    )
    records = [
        _encode_record(r, ttl, _may_flush(r, legacy)) for r in [*answers, *additionals]
    ]
    header = struct.pack(
        ">HHHHHH", ident, 0x8400, len(questions), len(answers), 0, len(additionals)
    )
    return header + question_bytes + b"".join(records)


# ---------------------------------------------------------------------------
# service records
# ---------------------------------------------------------------------------

@dataclass
class ServiceInfo:
    name: str  # what a picker on the phone shows
    type: str  # e.g. "_xiaolei._tcp"
    port: int
    host: str  # the name our A records claim, e.g. "xiaolei-1a2b3c4d.local"
    addresses: List[str] = field(default_factory=list)
    txt: List[str] = field(default_factory=list)


def service_records(service: ServiceInfo) -> Dict[str, Any]:
    service_name = f"{service.type}.local"
    instance = f"{service.name}.{service_name}"
    return {
        "serviceName": service_name,
        "instance": instance,
        "ptr": Record(service_name, TYPE_PTR, instance),
        "srv": Record(
            instance, TYPE_SRV, {"port": service.port, "target": service.host}
        ),
        "txt": Record(instance, TYPE_TXT, service.txt),
        "addresses": [Record(service.host, TYPE_A, a) for a in service.addresses],
    }


def announcement(service: ServiceInfo) -> List[Record]:
    recs = service_records(service)
    return [recs["ptr"], recs["srv"], recs["txt"], *recs["addresses"]]


def _record_key(record: Record) -> str:
    return f"{record.name.lower()}|{record.type}|{record.data!r}"


def _dedupe(records: Sequence[Record], exclude: Sequence[Record] = ()) -> List[Record]:
    seen = {_record_key(r) for r in exclude}
    out: List[Record] = []
    for record in records:
        key = _record_key(record)
        if key in seen:
            continue
        seen.add(key)
        out.append(record)
    return out


def answers_for(message: DnsMessage, service: ServiceInfo):
    """A PTR question is answered with SRV, TXT and A in the additional section
    (RFC 6763 §12), so browsing resolves in one round trip."""
    if message.response:
        return [], []
    recs = service_records(service)
    answers: List[Record] = []
    additionals: List[Record] = []
    for question in message.questions:
        name = question.name.lower()
        asks = lambda t: question.type == t or question.type == TYPE_ANY
        if name == SERVICE_ENUMERATION and asks(TYPE_PTR):
            answers.append(Record(SERVICE_ENUMERATION, TYPE_PTR, recs["serviceName"]))
        elif name == recs["serviceName"].lower() and asks(TYPE_PTR):
            answers.append(recs["ptr"])
            additionals.extend([recs["srv"], recs["txt"], *recs["addresses"]])
        elif name == recs["instance"].lower():
            if asks(TYPE_SRV):
                answers.append(recs["srv"])
                additionals.extend(recs["addresses"])
            if asks(TYPE_TXT):
                answers.append(recs["txt"])
        elif name == service.host.lower() and asks(TYPE_A):
            answers.extend(recs["addresses"])
    deduped = _dedupe(answers)
    return deduped, _dedupe(additionals, deduped)


# ---------------------------------------------------------------------------
# names & addresses (ported from OMB listener.ts)
# ---------------------------------------------------------------------------

def dns_label(text: str, fallback: str = "XiaoLei") -> str:
    """No dots, no control characters, at most 63 bytes of UTF-8."""
    label = re.sub(r"[\x00-\x1f\x7f]", "", text).replace(".", " ").strip()
    while len(label.encode("utf-8")) > 63:
        label = label[:-1].rstrip()
    return label or fallback


def clamp_bytes(text: str, limit: int) -> str:
    """DNS-SD limits are bytes (63 per label, 255 per TXT entry), not code
    units; iterating keeps whole code points."""
    if len(text.encode("utf-8")) <= limit:
        return text
    out = ""
    size = 0
    for ch in text:
        width = len(ch.encode("utf-8"))
        if size + width > limit:
            break
        out += ch
        size += width
    return out


def default_host_name(machine: Optional[str] = None) -> str:
    """Not `<hostname>.local`: on macOS mDNSResponder owns and defends that
    name. Ownership rests on the hashed host name (§8.1 skipped on purpose)."""
    host = machine or socket.gethostname()
    digest = hashlib.sha256(host.encode()).hexdigest()[:8]
    return f"xiaolei-{digest}.local"


# Interfaces that tunnel, bridge, virtualize or mesh. Their addresses stay
# listed but never rank first.
_VIRTUAL_INTERFACE = re.compile(
    r"^(utun|tun|tap|bridge|br-|vmnet|vboxnet|virbr|veth|docker|cni|flannel|lxc|lxd|zt|wg|tailscale|awdl|llw|feth|anpi)"
    r"|vethernet|virtual|vmware|hyper-v|wsl|zerotier|vpn|loopback|bluetooth",
    re.I,
)
# The networks a phone is actually standing on: macOS en0/en1, Linux eth*/en*/wlan*.
_PHYSICAL_INTERFACE = re.compile(r"^(en|eth|wl)[a-z0-9]*$", re.I)


def _interface_rank(name: str) -> int:
    if _VIRTUAL_INTERFACE.search(name):
        return 2
    if _PHYSICAL_INTERFACE.match(name):
        return 0
    return 1


def lan_addresses(ifaces: Optional[Sequence[Any]] = None) -> List[str]:
    """Where this computer can be reached on the LAN. Binds nothing.

    `ifaces` may be injected for tests: same shape as `socket.ifaddr()` (name +
    ips[ip, family, is_link_local, internal, netmask]) — anything exposing
    `.name` and a list of entries with `.ip`/`.family`/`.netmask`/`.internal`.
    """
    found: List[Dict[str, Any]] = []
    entries: List[Any]
    if ifaces is None:
        try:
            entries = socket.ifaddr()  # type: ignore[attr-defined]
        except AttributeError:
            entries = _host_entries()
    else:
        entries = list(ifaces)
    for iface in entries:
        name = getattr(iface, "name", "")
        for ip in getattr(iface, "ips", ()):
            if getattr(ip, "family", 0) != socket.AF_INET or getattr(ip, "internal", False):
                continue
            addr = ip.ip
            if addr.startswith("169.254."):
                continue  # link-local: DHCP failed
            found.append({"rank": _interface_rank(name), "address": addr})
    found.sort(key=lambda e: e["rank"])
    return [e["address"] for e in found]


def _host_entries() -> List[Any]:
    """Fallback when ``socket.ifaddr()`` is unavailable (CPython has no such
    attribute): enumerate the host's own addresses via ``gethostbyname_ex``.
    Every address ranks as unknown — good enough to advertise on, ranking only
    re-orders which address goes into TXT first."""
    entries: List[Any] = []
    try:
        _, _, addrs = socket.gethostbyname_ex(socket.gethostname())
    except OSError:
        return entries

    class _IP:
        def __init__(self, ip: str) -> None:
            self.ip = ip
            self.family = socket.AF_INET
            self.internal = ip.startswith("127.")

    class _Iface:
        def __init__(self, addrs: Sequence[str]) -> None:
            self.name = "host"
            self.ips = [_IP(addr) for addr in addrs]

    entries.append(_Iface(addrs))
    return entries


def tailscale_address(addresses: Optional[Sequence[str]] = None) -> Optional[str]:
    """Tailscale addresses sit in 100.64.0.0/10 (CGNAT, RFC 6598): unlike a
    LAN address it keeps working away from home."""
    for address in addresses if addresses is not None else lan_addresses():
        first, second = (int(x) for x in address.split(".")[:2])
        if first == 100 and 64 <= second <= 127:
            return address
    return None


# ---------------------------------------------------------------------------
# the responder
# ---------------------------------------------------------------------------

class MdnsResponder:
    """Answer-only DNS-SD responder.

    `socket_factory` injects a duck-typed UDP socket (real one binds
    0.0.0.0:5353; tests fake it). The expected interface mirrors OMB's
    ResponderSocket: setsockopt/join_multicast/set_multicast_iface/sendto/
    close, plus `bound_port` and optional `recvfrom`.
    """

    def __init__(
        self,
        port: int = MDNS_PORT,
        multicast: bool = True,
        socket_factory: Optional[Callable[[], Any]] = None,
        announce_delays: Sequence[float] = (0.0, 1.0, 3.0),
    ):
        self._port = port
        self._multicast = multicast
        self._announce_delays = tuple(announce_delays)
        self._socket_factory = socket_factory or self._real_socket
        self._socket: Optional[Any] = None
        self._service: Optional[ServiceInfo] = None
        self._timers: List[threading.Timer] = []
        self._send_lock = threading.Lock()
        self._stop_evt = threading.Event()
        self._reader: Optional[threading.Thread] = None
        self._running = False

    @staticmethod
    def _real_socket() -> socket.socket:
        class _RealSocket(socket.socket):
            """Subclass so instances carry a `__dict__` — a C `socket.socket`
            rejects attribute assignment, and the duck-typed adapter methods
            below need a home (fake test sockets are plain objects with one)."""

            def __init__(self) -> None:
                super().__init__(socket.AF_INET, socket.SOCK_DGRAM)

        sock = _RealSocket()
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        # The fake test socket speaks the same duck-typed names; the real one
        # maps them onto setsockopt.
        def _set_multicast_ttl(ttl: int) -> None:
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, bytes([ttl]))

        def _set_multicast_iface(address: str) -> None:
            sock.setsockopt(
                socket.IPPROTO_IP, socket.IP_MULTICAST_IFACE, socket.inet_aton(address)
            )

        sock.set_multicast_ttl = _set_multicast_ttl
        sock.set_multicast_iface = _set_multicast_iface
        return sock

    @property
    def advertising(self) -> bool:
        return self._socket is not None

    def bound_port(self) -> Optional[int]:
        try:
            return self._socket.getsockname()[1] if self._socket else None
        except OSError:
            return None

    def start(self, service: ServiceInfo) -> bool:
        """Resolve false when mDNS could not start — a condition, never fatal:
        pairing by typed address still works."""
        self.stop()
        if not service.addresses:
            return False
        sock = self._socket_factory()
        sock.settimeout(0.5)
        try:
            sock.bind(("0.0.0.0", self._port))
        except OSError:
            try:
                sock.close()
            except Exception:
                pass
            return False

        if self._multicast:
            try:
                sock.set_multicast_ttl(MULTICAST_TTL)
            except (OSError, AttributeError):
                pass
            # Join per interface: the default route is not necessarily the
            # phone's network.
            joined = False
            for address in service.addresses:
                try:
                    sock.join_multicast(MDNS_ADDRESS, address)
                    joined = True
                except (OSError, AttributeError, ValueError):
                    pass
            if not joined:
                try:
                    sock.join_multicast(MDNS_ADDRESS, "")
                except (OSError, AttributeError, ValueError):
                    pass

        self._socket = sock
        self._service = service
        self._running = True
        self._stop_evt.clear()
        for delay in self._announce_delays:
            timer = threading.Timer(delay, self._announce)
            timer.daemon = True
            timer.start()
            self._timers.append(timer)

        # Reader: the only recurring wakeup on a real socket; fake test
        # sockets have no recvfrom and drive `handle` directly.
        if getattr(sock, "recvfrom", None) is not None:
            self._reader = threading.Thread(target=self._read_loop, daemon=True)
            self._reader.start()
        return True

    def stop(self) -> None:
        for timer in self._timers:
            timer.cancel()
        self._timers = []
        sock, service = self._socket, self._service
        self._socket = None
        self._service = None
        self._running = False
        self._stop_evt.set()
        reader, self._reader = self._reader, None
        if reader is not None:
            reader.join(timeout=1.0)
        if sock is None:
            return
        if service is not None:
            # Send a goodbye so the records don't sit in caches for 75 minutes
            # (RFC 6762 §10.1). Bounded: shutdown cannot hang on a network
            # that is gone.
            self._send(sock, encode_response(announcement(service), [], ttl=0), service.addresses, deadline=GOODBYE_FLUSH_S)
        try:
            sock.close()
        except Exception:
            pass

    def _announce(self) -> None:
        sock, service = self._socket, self._service
        if sock is None or service is None:
            return
        try:
            self._send(sock, encode_response(announcement(service)), service.addresses)
        except Exception:
            pass

    def handle(self, buf: bytes, source: str, source_port: int) -> None:
        sock, service = self._socket, self._service
        if sock is None or service is None:
            return
        # RFC 6762 §5.5/§11: answer the local link only, or this socket is a
        # reflector for spoofed source addresses.
        if not is_on_link(source):
            return
        message = decode_message(buf)
        if message is None or message.response or not message.questions:
            return
        answers, additionals = answers_for(message, service)
        if not answers:
            return
        # §6.7: a query from a port other than 5353 is a legacy resolver;
        # reply to that port, echoing the id and the question.
        legacy = source_port != MDNS_PORT
        unicast = legacy or any(q.unicast for q in message.questions)
        packet = encode_response(
            answers,
            additionals,
            ident=message.id if legacy else 0,
            questions=message.questions if legacy else (),
            legacy=legacy,
        )
        try:
            # The kernel routes unicast replies; only group sends are pinned.
            if unicast:
                sock.sendto(packet, (source, source_port))
            else:
                self._send(sock, packet, service.addresses)
        except Exception:
            pass

    def _read_loop(self) -> None:
        sock = self._socket
        while self._running and not self._stop_evt.is_set():
            try:
                buf, (source, source_port) = sock.recvfrom(65535)
            except socket.timeout:
                continue
            except OSError:
                break
            except AttributeError:
                break
            if not self._running:
                break
            try:
                self.handle(buf, source, source_port)
            except Exception:
                pass

    def _send(
        self,
        sock: Any,
        packet: bytes,
        addresses: Sequence[str],
        deadline: Optional[float] = None,
    ) -> None:
        """Always to port 5353, once per advertised interface: a bare group
        send leaves on whichever interface the kernel routes 224.0.0.251 to,
        which with a VPN or VM bridge up may not be the phone's network.
        Serialized: set_multicast_iface redirects every subsequent send."""
        if not self._multicast:
            return
        with self._send_lock:
            started = time.monotonic()
            for address in addresses:
                if deadline is not None and time.monotonic() - started >= deadline:
                    break
                try:
                    sock.set_multicast_iface(address)
                except (OSError, AttributeError):
                    continue  # the interface vanished between enumeration and send
                try:
                    sock.sendto(packet, (MDNS_ADDRESS, MDNS_PORT))
                except (OSError, AttributeError):
                    pass


# ---------------------------------------------------------------------------
# address watcher (ported from OMB advertise-watch.ts)
# ---------------------------------------------------------------------------

class AddressWatcher:
    """Keeps the Bonjour record in step with the network. Polled: Python has
    no portable "interfaces changed" signal. Only the set of addresses matters,
    so re-announcing happens exactly on transitions."""

    def __init__(
        self,
        addresses: Callable[[], List[str]],
        advertise: Callable[[], bool],
        withdraw: Callable[[], None],
        log: Optional[Callable[[str], None]] = None,
        interval_s: float = WATCH_INTERVAL_S,
    ):
        self._addresses = addresses
        self._advertise = advertise
        self._withdraw = withdraw
        self._log = log or (lambda _line: None)
        self._interval_s = interval_s
        self._known: Optional[str] = None
        self._inflight = False
        self._thread: Optional[threading.Thread] = None
        self._stop_evt = threading.Event()

    def check(self) -> None:
        """One comparison of the address set against what was last acted on."""
        if self._inflight:
            return
        current = sorted(self._addresses())
        key = ",".join(current)
        if key == self._known:
            return
        self._inflight = True
        try:
            if not current:
                self._log("no LAN addresses — advertising paused until a network appears")
                self._withdraw()
            else:
                ok = self._advertise()
                self._log(
                    f"advertising on {', '.join(current)}"
                    if ok
                    else "could not advertise — pairing by typed address still works"
                )
            # Recorded even when advertising failed: the failure is tied to
            # this network state, so only the next change retries.
            self._known = key
        except Exception as exc:  # a throw is logged and not recorded; the watcher survives
            self._log(f"advertise failed: {exc}")
        finally:
            self._inflight = False

    def start(self, interval_s: Optional[float] = None) -> None:
        if self._thread is not None:
            return
        if interval_s is not None:
            self._interval_s = interval_s
        self._stop_evt.clear()

        def _loop() -> None:
            while not self._stop_evt.wait(self._interval_s):
                self.check()

        self._thread = threading.Thread(target=_loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_evt.set()
        thread, self._thread = self._thread, None
        if thread is not None:
            thread.join(timeout=1.0)


# ---------------------------------------------------------------------------
# 小雷版 service identity
# ---------------------------------------------------------------------------

def default_service(port: int = 8801, name: Optional[str] = None, txt: Optional[List[str]] = None) -> ServiceInfo:
    """The local 小雷版 agent's advertised service. 正统网端 = 127.0.0.1:8801
    (loopback only); the LAN service mirrors it so a phone on the same WiFi
    finds the machine without typing an IP."""
    addrs = lan_addresses()
    label = name or os.environ.get("XIAOLEI_LAN_NAME") or dns_label(socket.gethostname())
    if txt is None:
        head = addrs[0] if addrs else "127.0.0.1"
        txt = [f"url=http://{head}:{port}"]
    return ServiceInfo(
        name=label,
        type="_xiaolei._tcp",
        port=port,
        host=default_host_name(),
        addresses=addrs,
        txt=list(txt),
    )


def main() -> int:
    """真机冒烟入口：python -m core.services.mdns_responder"""
    state: Dict[str, int] = {"port": 8801}
    responder = MdnsResponder()

    def _advertise() -> bool:
        # Re-resolve on every tick: a network switch changes the addresses.
        service = default_service(port=state["port"])
        if not service.addresses:
            return False
        return responder.start(service)

    watcher = AddressWatcher(
        addresses=lan_addresses,
        advertise=_advertise,
        withdraw=responder.stop,
        log=print,
    )
    service = default_service(port=state["port"])
    if not service.addresses:
        print("没有可用的 LAN IPv4 地址，mDNS 宣告放弃（手填地址配对仍可用）")
        return 1
    if not responder.start(service):
        print("mDNS 宣告启动失败（5353 被占用或组播不可用）——非致命，配对走手填地址")
        return 1
    print(f"宣告中: {service.name}._xiaolei._tcp.local → {service.host} "
          f"({', '.join(service.addresses)}) :{service.port}")
    print("另一台同 WiFi 设备: dns-sd -B _xiaolei._tcp.local / 浏览器发现")
    watcher.start()
    print("30s 轮询 IP 变化；Ctrl-C 撤宣告（Goodbye）退出")
    try:
        while True:
            time.sleep(1)
            watcher.check()
    except KeyboardInterrupt:
        watcher.stop()
        responder.stop()
        print("已撤宣告（Goodbye 已发）")
    return 0


if __name__ == "__main__":
    import sys

    sys.exit(main())
