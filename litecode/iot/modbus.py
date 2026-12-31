"""Modbus client — TCP and RTU, pure Python (stdlib sockets / pyserial).

Covers the workhorse function codes used by sensors and PLCs:
03 Read Holding Registers, 04 Read Input Registers, 01 Read Coils,
02 Read Discrete Inputs. TCP connections are persistent and reused;
RTU runs over a pyserial port when installed (CRC-16/MODBUS included).
"""
from __future__ import annotations

import socket
import struct
import threading

_READ_FUNCS = {1: "coils", 2: "discrete_inputs",
               3: "holding_registers", 4: "input_registers"}


def crc16_modbus(data: bytes) -> int:
    """CRC-16/MODBUS (poly 0xA001, init 0xFFFF). Wire order: low byte first."""
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc


def _recv_exact(sock: socket.socket, count: int) -> bytes:
    chunks, remaining = [], count
    while remaining:
        chunk = sock.recv(remaining)
        if not chunk:
            raise ConnectionError("modbus device closed the connection")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


class ModbusTCPClient:
    """Persistent-connection Modbus/TCP client (fast for polling loops)."""

    def __init__(self, host: str, port: int = 502, unit_id: int = 1,
                 timeout: float = 3.0):
        self.host, self.port = host, int(port)
        self.unit_id = int(unit_id)
        self.timeout = float(timeout)
        self._sock: socket.socket | None = None
        self._tid = 0
        self._lock = threading.Lock()

    def _connect(self) -> socket.socket:
        if self._sock is None:
            sock = socket.create_connection((self.host, self.port),
                                            timeout=self.timeout)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self._sock = sock
        return self._sock

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None

    def _request(self, function: int, address: int, count: int) -> bytes:
        with self._lock:
            self._tid = (self._tid + 1) % 65536
            pdu = struct.pack(">BHH", function, int(address), int(count))
            frame = (struct.pack(">HHHB", self._tid, 0, len(pdu) + 1, self.unit_id)
                     + pdu)
            try:
                sock = self._connect()
                sock.sendall(frame)
                header = _recv_exact(sock, 7)  # tid+proto+length+unit id
                tid, _proto, length = struct.unpack(">HHH", header[:6])
                rest = _recv_exact(sock, length - 1)  # PDU only (unit was in header)
            except OSError:
                self.close()  # drop stale persistent connection, next call redials
                raise
            if tid != self._tid:
                raise ConnectionError(f"modbus transaction mismatch: {tid} != {self._tid}")
            return rest  # PDU (function byte + payload)

    # -- public reads ----------------------------------------------------
    def read_registers(self, address: int, count: int = 1,
                       function: int = 3) -> list[int]:
        """Read holding (03, default) or input (04) registers as ints."""
        if function not in (3, 4):
            raise ValueError("read_registers uses function 03 (holding) or 04 (input)")
        pdu = self._request(function, address, count)
        if len(pdu) < 2:
            raise ConnectionError("short modbus response")
        if pdu[0] != function:
            raise ConnectionError(f"modbus exception/error response: {pdu.hex()}")
        byte_count = pdu[1]
        values = struct.unpack(f">{byte_count // 2}H", pdu[2:2 + byte_count])
        return list(values)

    def read_bits(self, address: int, count: int = 1,
                  function: int = 1) -> list[bool]:
        """Read coils (01, default) or discrete inputs (02) as bools."""
        pdu = self._request(function, address, count)
        if len(pdu) < 2 or pdu[0] != function:
            raise ConnectionError(f"modbus exception/error response: {pdu.hex()}")
        byte_count = pdu[1]
        bits = []
        for i in range(int(count)):
            byte = pdu[2 + i // 8]
            bits.append(bool(byte >> (i % 8) & 1))
        return bits

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def read_modbus_tcp(host: str, address: int, count: int = 1, port: int = 502,
                    unit_id: int = 1, function: int = 3,
                    timeout: float = 3.0) -> list:
    """One-shot Modbus/TCP read (new connection per call)."""
    with ModbusTCPClient(host, port=port, unit_id=unit_id, timeout=timeout) as c:
        if function in (3, 4):
            return c.read_registers(address, count, function)
        return c.read_bits(address, count, function)


# --------------------------------------------------------------------------
# RTU over serial (transport-injectable for testing)
# --------------------------------------------------------------------------
def build_rtu_request(unit_id: int, function: int, address: int, count: int) -> bytes:
    body = bytes([unit_id, function]) + struct.pack(">HH", address, count)
    crc = crc16_modbus(body)
    return body + struct.pack("<H", crc)  # CRC transmitted low byte first


def parse_rtu_response(frame: bytes, function: int, count: int) -> list:
    if len(frame) < 5:
        raise ValueError("short RTU response")
    body, crc_bytes = frame[:-2], frame[-2:]
    (expected,) = struct.unpack("<H", crc_bytes)
    if crc16_modbus(body) != expected:
        raise ValueError("RTU CRC mismatch")
    if body[1] != function:
        raise ValueError(f"unexpected RTU function {body[1]} (wanted {function})")
    if function in (3, 4):
        byte_count = body[2]
        return list(struct.unpack(f">{byte_count // 2}H", body[3:3 + byte_count]))
    byte_count = body[2]
    return [bool(body[3 + i // 8] >> (i % 8) & 1) for i in range(count)]


class _SerialTransport:
    """pyserial-backed transport (imported lazily — optional dependency)."""

    def __init__(self, port: str, baudrate: int, timeout: float):
        self.port, self.baudrate, self.timeout = port, int(baudrate), float(timeout)
        self._ser = None

    def __enter__(self):
        import serial  # optional dependency (pyserial)
        self._ser = serial.Serial(self.port, self.baudrate, timeout=self.timeout)
        return self

    def write(self, data: bytes) -> None:
        self._ser.write(data)

    def read_exact(self, count: int) -> bytes:
        data = self._ser.read(count)
        if len(data) < count:
            raise ConnectionError(f"serial read timed out ({len(data)}/{count} bytes)")
        return data

    def __exit__(self, *exc):
        if self._ser is not None:
            self._ser.close()


class ModbusRTUClient:
    """Modbus RTU client over any transport with write()/read_exact(n)."""

    def __init__(self, transport, unit_id: int = 1):
        self.transport = transport
        self.unit_id = int(unit_id)

    def read(self, function: int, address: int, count: int) -> list:
        self.transport.write(build_rtu_request(self.unit_id, function, address, count))
        # Response: unit(1) func(1) bytecount(1) data(n) crc(2)
        head = self.transport.read_exact(3)
        byte_count = head[2]
        frame = head + self.transport.read_exact(byte_count + 2)
        return parse_rtu_response(frame, function, count)


def read_modbus_rtu(port: str, address: int, count: int = 1, baudrate: int = 9600,
                    unit_id: int = 1, function: int = 3,
                    timeout: float = 3.0) -> list:
    """One-shot Modbus RTU read over a serial port (requires pyserial)."""
    with _SerialTransport(port, baudrate, timeout) as transport:
        return ModbusRTUClient(transport, unit_id=unit_id).read(function, address, count)
