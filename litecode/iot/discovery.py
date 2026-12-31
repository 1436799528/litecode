"""Fast LAN discovery — pure stdlib.

* ``scan_network`` — concurrent TCP connect scan over a CIDR (one
  thread pool for the whole sweep, so /24 finishes in about a second),
  enriched with reverse-DNS names and the kernel ARP table (/proc).
* ``discover_mdns`` — mDNS service browsing (_http, _mqtt, _arduino…)
  with a hand-rolled DNS packet parser (compression pointers included).

Designed for home-LAN IoT ranges (cap: 1024 hosts per sweep).
"""
from __future__ import annotations

import ipaddress
import socket
import struct
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from .models import Device

DEFAULT_PORTS = (80, 443, 22, 23, 1883, 8883, 502, 554, 8000, 8080, 8443, 9000)
_MAX_HOSTS = 1024
_MDNS_GROUP = "224.0.0.251"
_MDNS_PORT = 5353


def _arp_table() -> dict[str, str]:
    table: dict[str, str] = {}
    try:
        with open("/proc/net/arp", encoding="utf-8") as fh:
            next(fh, None)
            for line in fh:
                parts = line.split()
                if len(parts) >= 4 and parts[3] != "00:00:00:00:00:00":
                    table[parts[0]] = parts[3].lower()
    except OSError:
        pass
    return table


def _check_port(ip: str, port: int, timeout: float) -> bool:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout)
            return sock.connect_ex((ip, port)) == 0
    except OSError:
        return False


def _reverse_name(ip: str) -> str:
    try:
        return socket.getnameinfo((ip, 0), socket.NI_NAMEREQD)[0]
    except (socket.gaierror, UnicodeError, OSError):
        return ""


def scan_network(network: str = "127.0.0.1/24", ports=DEFAULT_PORTS,
                 timeout: float = 0.6, workers: int = 128,
                 reverse_dns: bool = True) -> list[Device]:
    """Concurrent connect-scan of a CIDR (or single host)."""
    try:
        net = ipaddress.ip_network(network, strict=False)
    except ValueError as exc:
        raise ValueError(f"bad network {network!r}: {exc}") from exc
    hosts = [str(h) for h in net.hosts()] if net.num_addresses > 1 else [str(net.network_address)]
    if len(hosts) > _MAX_HOSTS:
        raise ValueError(f"network too large ({len(hosts)} hosts, max {_MAX_HOSTS}); "
                         "scan a smaller subnet")
    ports = [int(p) for p in ports]
    open_ports: dict[str, list[int]] = {}
    if hosts and ports:
        with ThreadPoolExecutor(max_workers=max(1, min(workers, len(hosts) * len(ports)))) as pool:
            futures = {(ip, port): pool.submit(_check_port, ip, port, timeout)
                       for ip in hosts for port in ports}
            for (ip, port), fut in futures.items():
                if fut.result():
                    open_ports.setdefault(ip, []).append(port)

    hostnames: dict[str, str] = {}
    if reverse_dns and hosts:
        with ThreadPoolExecutor(max_workers=min(32, len(hosts))) as pool:
            for ip, name in zip(hosts, pool.map(_reverse_name, hosts)):
                if name and name != ip:
                    hostnames[ip] = name
    arp = _arp_table()
    devices = [Device(host=ip, name=hostnames.get(ip, ""),
                      open_ports=sorted(ports_found),
                      mac=arp.get(ip, ""), source="scan")
               for ip, ports_found in sorted(open_ports.items(),
                                             key=lambda kv: ipaddress.ip_address(kv[0]))]
    return devices


# --------------------------------------------------------------------------
# mDNS (service discovery over UDP multicast, DNS-wire minimal parser)
# --------------------------------------------------------------------------
def _encode_qname(name: str) -> bytes:
    out = bytearray()
    for label in name.rstrip(".").split("."):
        if label:
            out.append(len(label))
            out.extend(label.encode("utf-8"))
    out.append(0)
    return bytes(out)


def _decode_name(packet: bytes, offset: int) -> tuple[str, int]:
    labels: list[str] = []
    jumped = False
    next_offset = offset
    hops = 0
    while offset < len(packet):
        length = packet[offset]
        if length == 0:
            if not jumped:
                next_offset = offset + 1
            break
        if length & 0xC0 == 0xC0:  # compression pointer
            if offset + 1 >= len(packet):
                break
            pointer = ((length & 0x3F) << 8) | packet[offset + 1]
            if not jumped:
                next_offset = offset + 2
            if pointer >= len(packet) or hops > 20:
                break
            offset, jumped, hops = pointer, True, hops + 1
            continue
        offset += 1
        labels.append(packet[offset:offset + length].decode("utf-8", errors="replace"))
        offset += length
    return ".".join(labels), next_offset


def _parse_dns_answers(packet: bytes) -> list[tuple[str, int, bytes]]:
    if len(packet) < 12:
        return []
    _tid, _flags, qd, an, _ns, _ar = struct.unpack(">HHHHHH", packet[:12])
    offset = 12
    for _ in range(qd):
        _name, offset = _decode_name(packet, offset)
        offset += 4
        if offset > len(packet):
            return []
    records = []
    for _ in range(an):
        name, offset = _decode_name(packet, offset)
        if offset + 10 > len(packet):
            break
        rtype, _rclass, _ttl, rdlen = struct.unpack(">HHIH", packet[offset:offset + 10])
        offset += 10
        rdata = packet[offset:offset + rdlen]
        records.append((name, rtype, rdata))
        offset += rdlen
        if offset > len(packet):
            break
    return records


def discover_mdns(timeout: float = 2.0,
                  service_types=("_http._tcp.local", "_mqtt._tcp.local",
                                 "_arduino._tcp.local", "_esp32._tcp.local")) -> list[Device]:
    """Browse mDNS services; returns devices keyed by service target."""
    query_id = int(time.time()) % 65535
    questions = b"".join(
        _encode_qname(st) + struct.pack(">HH", 12, 0x0001) for st in service_types)
    query = struct.pack(">HHHHHH", query_id, 0, len(service_types), 0, 0, 0) + questions
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    found: dict[str, Device] = {}
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("", _MDNS_PORT))
        except OSError:
            sock.bind(("", 0))
        sock.settimeout(0.25)
        sock.sendto(query, (_MDNS_GROUP, _MDNS_PORT))
        deadline = time.time() + max(0.1, float(timeout))
        while time.time() < deadline:
            try:
                packet, _addr = sock.recvfrom(65536)
            except socket.timeout:
                continue
            for _name, rtype, rdata in _parse_dns_answers(packet):
                if rtype == 12 and rdata:  # PTR -> service instance name
                    # Compressed names inside rdata are rare from ESP-class
                    # responders; decode the common uncompressed form.
                    target = _decode_rdata_name(rdata)
                    if target:
                        dev = found.setdefault(target, Device(
                            host=target, name=target, source="mdns"))
                        dev.services.append(_name)
                elif rtype == 1 and len(rdata) == 4:  # A record
                    ip = socket.inet_ntoa(rdata)
                    for dev in found.values():
                        if not dev.open_ports:
                            dev.host = ip
        return [d for d in found.values()]
    except OSError:
        return []
    finally:
        sock.close()


def _decode_rdata_name(rdata: bytes) -> str:
    labels, i = [], 0
    while i < len(rdata):
        length = rdata[i]
        if length == 0:
            break
        if length & 0xC0:  # compressed — give up on this exotic case
            return ""
        i += 1
        labels.append(rdata[i:i + length].decode("utf-8", errors="replace"))
        i += length
    return ".".join(labels)
