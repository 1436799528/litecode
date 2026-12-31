"""Minimal, fast MQTT 3.1.1 client — Python stdlib only (socket).

Implements CONNECT/CONNACK, PUBLISH (QoS 0/1), SUBSCRIBE/SUBACK,
PINGREQ keepalive and DISCONNECT, `+`/`#` wildcard dispatch, a
background reader thread, and exponential-backoff auto-reconnect with
resubscription. ``TCP_NODELAY`` is set for low-latency sensor traffic.
No third-party package required (paho-mqtt works too, but isn't needed).
"""
from __future__ import annotations

import socket
import ssl
import struct
import threading
import time
import uuid


# --------------------------------------------------------------------------
# Packet codec
# --------------------------------------------------------------------------
def _encode_remaining_length(length: int) -> bytes:
    out = bytearray()
    while True:
        digit = length % 128
        length //= 128
        if length:
            digit |= 0x80
        out.append(digit)
        if not length:
            return bytes(out)


def _encode_string(text: str) -> bytes:
    raw = text.encode("utf-8")
    return struct.pack(">H", len(raw)) + raw


def _read_exact(stream, count: int) -> bytes:
    chunks, remaining = [], count
    while remaining:
        chunk = stream.read(remaining)
        if not chunk:
            raise ConnectionError("connection closed by broker")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _read_packet(stream) -> tuple[int, int, bytes]:
    """Read one MQTT packet -> (packet_type, flags, body)."""
    first = stream.read(1)
    if not first:
        raise ConnectionError("connection closed by broker")
    byte = first[0]
    multiplier = 1
    length = 0
    while True:
        digit_b = stream.read(1)
        if not digit_b:
            raise ConnectionError("connection closed by broker")
        digit = digit_b[0]
        length += (digit & 0x7F) * multiplier
        multiplier *= 128
        if not digit & 0x80:
            break
        if multiplier > 128 ** 3:
            raise ValueError("malformed MQTT remaining length")
    body = _read_exact(stream, length) if length else b""
    return byte >> 4, byte & 0x0F, body


def _encode_connect(client_id: str, keepalive: int,
                    username: str | None = None,
                    password: str | None = None) -> bytes:
    flags = 0x02  # clean session
    if username:
        flags |= 0x80
    if password:
        flags |= 0x40
    variable = (_encode_string("MQTT") + bytes([0x04, flags])
                + struct.pack(">H", int(keepalive)))
    payload = _encode_string(client_id)
    if username:
        payload += _encode_string(username)
    if password:
        payload += _encode_string(password)
    body = variable + payload
    return b"\x10" + _encode_remaining_length(len(body)) + body


def _parse_publish(flags: int, body: bytes) -> tuple[str, bytes, int | None]:
    (topic_len,) = struct.unpack_from(">H", body, 0)
    topic = body[2:2 + topic_len].decode("utf-8")
    offset = 2 + topic_len
    qos = (flags >> 1) & 0x03
    packet_id = None
    if qos:
        (packet_id,) = struct.unpack_from(">H", body, offset)
        offset += 2
    return topic, body[offset:], packet_id


def _encode_publish(topic: str, payload: bytes, qos: int = 0,
                    retain: bool = False, packet_id: int = 1) -> bytes:
    flags = (qos << 1) | (0x01 if retain else 0)
    body = _encode_string(topic)
    if qos:
        body += struct.pack(">H", packet_id)
    body += payload
    return bytes([0x30 | flags]) + _encode_remaining_length(len(body)) + body


def _encode_subscribe(topic: str, packet_id: int, qos: int = 0) -> bytes:
    body = struct.pack(">H", packet_id) + _encode_string(topic) + bytes([qos])
    return b"\x82" + _encode_remaining_length(len(body)) + body


def topic_matches(topic_filter: str, topic: str) -> bool:
    """MQTT wildcard matching (`+` single level, `#` multi level)."""
    f_parts = topic_filter.split("/")
    t_parts = topic.split("/")
    for i, part in enumerate(f_parts):
        if part == "#":
            return True
        if i >= len(t_parts):
            return False
        if part != "+" and part != t_parts[i]:
            return False
    return len(f_parts) == len(t_parts)


# --------------------------------------------------------------------------
# Client
# --------------------------------------------------------------------------
class MQTTClient:
    def __init__(self, host: str, port: int = 1883, client_id: str | None = None,
                 username: str | None = None, password: str | None = None,
                 keepalive: int = 60, timeout: float = 5.0,
                 use_tls: bool = False):
        self.host, self.port = host, int(port)
        self.client_id = client_id or f"litecode-{uuid.uuid4().hex[:10]}"
        self.username, self.password = username, password
        self.keepalive = int(keepalive)
        self.timeout = float(timeout)
        self.use_tls = use_tls
        self._sock: socket.socket | None = None
        self._stream = None
        self._send_lock = threading.Lock()
        self._sub_lock = threading.Lock()
        self._subscriptions: dict[str, list] = {}   # filter -> callbacks
        self._next_id = 1
        self._thread: threading.Thread | None = None
        self._running = False
        self._auto_reconnect = True

    # -- connection -----------------------------------------------------
    def connect(self) -> None:
        raw = socket.create_connection((self.host, self.port), timeout=self.timeout)
        raw.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)  # low latency
        if self.use_tls:
            raw = ssl.create_default_context().wrap_socket(raw, server_hostname=self.host)
        self._sock = raw
        self._stream = raw.makefile("rb")
        with self._send_lock:
            raw.sendall(_encode_connect(self.client_id, self.keepalive,
                                        self.username, self.password))
        ptype, _flags, body = _read_packet(self._stream)
        if ptype != 2 or not body or body[1] != 0:
            code = body[1] if len(body) > 1 else "?"
            raise ConnectionError(f"broker refused connection (CONNACK rc={code})")

    def disconnect(self) -> None:
        self._running = False
        self._auto_reconnect = False
        if self._sock is not None:
            try:
                with self._send_lock:
                    self._sock.sendall(b"\xe0\x00")
            except OSError:
                pass
            try:
                self._sock.close()
            except OSError:
                pass
        self._sock = None
        self._stream = None

    def _send(self, packet: bytes) -> None:
        if self._sock is None:
            raise ConnectionError("not connected — call connect() first")
        with self._send_lock:
            self._sock.sendall(packet)

    def _packet_id(self) -> int:
        with self._sub_lock:
            pid, self._next_id = self._next_id, (self._next_id % 65535) + 1
            return pid

    # -- publish / subscribe -------------------------------------------
    def publish(self, topic: str, message: str | bytes, qos: int = 0,
                retain: bool = False) -> int:
        payload = message.encode("utf-8") if isinstance(message, str) else bytes(message)
        self._send(_encode_publish(topic, payload, qos=qos, retain=retain,
                                   packet_id=self._packet_id()))
        return len(payload)

    def subscribe(self, topic: str, callback=None, qos: int = 0) -> None:
        with self._sub_lock:
            if callback is not None:
                self._subscriptions.setdefault(topic, []).append(callback)
            else:
                self._subscriptions.setdefault(topic, [])
        self._send(_encode_subscribe(topic, self._packet_id(), qos=qos))

    # -- background loop -------------------------------------------------
    def start(self) -> None:
        """Start the reader thread (dispatch + keepalive + reconnect)."""
        if self._thread and self._thread.is_alive():
            return
        self._running = True
        self._auto_reconnect = True
        self._thread = threading.Thread(target=self._loop, daemon=True,
                                        name="litecode-mqtt")
        self._thread.start()

    def _loop(self) -> None:
        backoff = 0.5
        while self._running:
            try:
                if self._stream is None:
                    self.connect()
                    for topic in list(self._subscriptions):  # resubscribe
                        self._send(_encode_subscribe(topic, self._packet_id()))
                    backoff = 0.5
                ptype, flags, body = _read_packet(self._stream)
                if ptype == 3:  # PUBLISH
                    topic, payload, pid = _parse_publish(flags, body)
                    self._dispatch(topic, payload)
                    if pid is not None:
                        try:
                            self._send(b"\x40" + _encode_remaining_length(2)
                                       + struct.pack(">H", pid))
                        except OSError:
                            pass
                elif ptype == 13:  # PINGRESP — nothing to do
                    pass
                # PINGREQ from broker (9): answer inline
                elif ptype == 9:
                    self._send(b"\xc0\x00")
            except (ConnectionError, OSError, ValueError):
                self._stream = None
                if self._sock is not None:
                    try:
                        self._sock.close()
                    except OSError:
                        pass
                    self._sock = None
                if not (self._running and self._auto_reconnect):
                    return
                time.sleep(backoff)
                backoff = min(backoff * 2, 30.0)

    def _dispatch(self, topic: str, payload: bytes) -> None:
        with self._sub_lock:
            callbacks = [cb for f, cbs in self._subscriptions.items()
                         if topic_matches(f, topic) for cb in cbs]
        for cb in callbacks:
            try:
                cb(topic, payload)
            except Exception:
                pass  # a bad callback must not kill the reader thread

    def collect(self, topic: str, duration_seconds: float = 5.0) -> list[dict]:
        """Subscribe, gather messages for a while, disconnect."""
        if self._sock is None:
            self.connect()
        received: list[dict] = []
        self.subscribe(topic, lambda t, p: received.append(
            {"topic": t, "message": p.decode("utf-8", errors="replace"),
             "ts": time.time()}))
        was_running = self._thread is not None and self._thread.is_alive()
        if not was_running:
            self.start()
        try:
            time.sleep(max(0.0, float(duration_seconds)))
        finally:
            self.disconnect()
        return received

    def __enter__(self):
        self.connect()
        return self

    def __exit__(self, *exc):
        self.disconnect()


# --------------------------------------------------------------------------
# One-shot helpers (what the agent tools / CLI use)
# --------------------------------------------------------------------------
def mqtt_publish_once(host: str, topic: str, message: str, port: int = 1883,
                      username: str | None = None, password: str | None = None,
                      use_tls: bool = False, timeout: float = 5.0) -> int:
    client = MQTTClient(host, port=port, username=username, password=password,
                        use_tls=use_tls, timeout=timeout)
    try:
        client.connect()
        return client.publish(topic, message)
    finally:
        client.disconnect()


def mqtt_collect(host: str, topic: str, duration_seconds: float = 5.0,
                 port: int = 1883, username: str | None = None,
                 password: str | None = None, use_tls: bool = False) -> list[dict]:
    client = MQTTClient(host, port=port, username=username, password=password,
                        use_tls=use_tls)
    return client.collect(topic, duration_seconds=duration_seconds)
