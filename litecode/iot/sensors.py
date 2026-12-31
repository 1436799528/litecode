"""Sensor access: HTTP polling (parallel), serial lines, virtual sensors.

HTTP targets are polled concurrently (one thread pool for the whole
batch), which is the single biggest speed win when watching many
ESP32/REST sensors at once. Serial support uses pyserial when present
and degrades with clear guidance otherwise. Virtual sensors produce
deterministic readings so the whole pipeline can be developed and
tested with zero hardware.
"""
from __future__ import annotations

import glob
import json
import math
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

from .models import Reading

_MAX_BODY = 65_536


# --------------------------------------------------------------------------
# Payload parsing (shared by HTTP + serial + MQTT payloads)
# --------------------------------------------------------------------------
def parse_sensor_payload(payload, device: str, source: str = "") -> list[Reading]:
    """Turn a decoded payload into readings.

    Accepts: a JSON object of numbers (``{"temperature": 24.5}``), a
    JSON list of such objects / ``{metric, value, unit}`` dicts, a bare
    number, or a raw JSON string of any of those.
    """
    if isinstance(payload, (str, bytes)):
        text = payload.decode("utf-8", errors="replace") if isinstance(payload, bytes) else payload
        try:
            payload = json.loads(text)
        except ValueError:
            try:
                payload = float(text.strip())
            except ValueError:
                return []
    readings: list[Reading] = []
    ts = time.time()

    def add(metric, value, unit=""):
        try:
            v = float(value)
        except (TypeError, ValueError):
            return
        if math.isfinite(v):
            readings.append(Reading(device, str(metric), v, str(unit), ts, source))

    if isinstance(payload, dict):
        if "metric" in payload and "value" in payload:
            add(payload["metric"], payload["value"], payload.get("unit", ""))
        else:
            for key, val in payload.items():
                if isinstance(val, (int, float)) and not isinstance(val, bool):
                    add(key, val)
    elif isinstance(payload, list):
        for item in payload:
            readings.extend(parse_sensor_payload(item, device, source))
    elif isinstance(payload, (int, float)):
        add("value", payload)
    return readings


# --------------------------------------------------------------------------
# HTTP sensor polling (parallel)
# --------------------------------------------------------------------------
def _poll_one(target: dict, timeout: float) -> dict:
    device = str(target.get("device") or target.get("name") or "http-sensor")
    url = str(target.get("url", ""))
    try:
        req = urllib.request.Request(url, headers={
            "User-Agent": "LiteCode-IoT/1.0", "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            body = resp.read(_MAX_BODY)
        readings = parse_sensor_payload(body, device, source="http")
        return {"device": device, "url": url, "ok": True,
                "readings": [r.to_dict() for r in readings]}
    except Exception as exc:
        return {"device": device, "url": url, "ok": False,
                "error": f"{type(exc).__name__}: {exc}", "readings": []}


def poll_http_targets(targets: list[dict], timeout: float = 3.0,
                      workers: int = 32) -> list[dict]:
    """Poll many HTTP/JSON sensors concurrently (order preserved)."""
    if not targets:
        return []
    workers = max(1, min(int(workers), len(targets)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(lambda t: _poll_one(t, timeout), targets))


# --------------------------------------------------------------------------
# Serial devices
# --------------------------------------------------------------------------
def list_serial_ports() -> list[str]:
    """Enumerate likely serial ports (pyserial if present, else globs)."""
    try:
        import serial.tools.list_ports  # optional dependency (pyserial)
        ports = [p.device for p in serial.tools.list_ports.comports()]
        if ports:
            return sorted(ports)
    except Exception:
        pass
    found: list[str] = []
    for pattern in ("/dev/ttyUSB*", "/dev/ttyACM*", "/dev/ttyAMA*",
                    "/dev/serial/by-id/*", "/dev/cu.*"):
        found.extend(glob.glob(pattern))
    return sorted(found)


def read_serial_lines(port: str, baudrate: int = 115200, timeout: float = 3.0,
                      lines: int = 1) -> list[str]:
    """Read ``lines`` text lines from a serial sensor (requires pyserial)."""
    try:
        import serial  # optional dependency (pyserial)
    except ImportError as exc:
        raise RuntimeError(
            "pyserial is not installed — run: pip install pyserial") from exc
    out: list[str] = []
    with serial.Serial(port, int(baudrate), timeout=float(timeout)) as ser:
        for _ in range(int(lines)):
            raw = ser.readline()
            if not raw:
                break
            out.append(raw.decode("utf-8", errors="replace").strip())
    return out


# --------------------------------------------------------------------------
# Virtual sensors (offline development / testing, deterministic)
# --------------------------------------------------------------------------
def virtual_readings(sensor_type: str = "dht22", device: str = "virtual-1",
                     ts: float | None = None) -> list[Reading]:
    """Synthetic readings with smooth, deterministic curves (no hardware)."""
    t = time.time() if ts is None else float(ts)
    kind = (sensor_type or "dht22").lower()
    temp = 22.0 + 3.0 * math.sin(t / 300.0)          # slow daily-ish swing
    if kind in ("dht22", "dht11", "bme280", "temperature", "temp"):
        humidity = 45.0 + 10.0 * math.cos(t / 420.0)
        out = [Reading(device, "temperature", round(temp, 2), "°C", t, "virtual"),
               Reading(device, "humidity", round(humidity, 2), "%", t, "virtual")]
        if kind in ("bme280",):
            out.append(Reading(device, "pressure", round(1013.25 + math.sin(t / 900), 2),
                               "hPa", t, "virtual"))
        return out
    if kind in ("soil", "soil_moisture"):
        return [Reading(device, "soil_moisture", round(38 + 6 * math.sin(t / 600), 2),
                        "%", t, "virtual")]
    if kind in ("mq2", "gas", "air_quality"):
        return [Reading(device, "gas", round(120 + 40 * (1 + math.sin(t / 180)), 2),
                        "ppm", t, "virtual")]
    if kind in ("pir", "motion"):
        return [Reading(device, "motion", 1.0 if (int(t // 30) % 4 == 0) else 0.0,
                        "", t, "virtual")]
    if kind in ("light", "lux", "bh1750"):
        lux = max(0.0, 800.0 * (0.5 + 0.5 * math.sin(t / 1200.0)))
        return [Reading(device, "light", round(lux, 1), "lx", t, "virtual")]
    return [Reading(device, "temperature", round(temp, 2), "°C", t, "virtual")]
