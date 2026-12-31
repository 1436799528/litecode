"""Plugin: IoT hub — discovery, MQTT, Modbus, sensors, telemetry, GPIO.

Implements the agent side of ``iot/``: every tool lazy-imports its
backend so LiteCode startup stays fast, errors come back as text the
LLM can act on, and structured results are JSON. MQTT uses the pure
stdlib client in ``iot.mqtt_client`` (no paho required); serial uses
pyserial when installed; BLE uses bleak/bluetoothctl when available.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

_DEFAULT_DB = "iot_telemetry.db"


def _iot_config() -> dict:
    try:
        from core.llm_router import load_config
        cfg = load_config(_ROOT / "config.json")
        return cfg.get("iot", {}) if isinstance(cfg, dict) else {}
    except Exception:
        return {}


def _db_path(db_path: str) -> Path:
    p = Path(db_path or _iot_config().get("database", _DEFAULT_DB))
    return p if p.is_absolute() else Path.cwd() / p


def _rules_engine():
    from iot.rules import RulesEngine
    cfg = _iot_config()
    rules_path = Path(cfg.get("rules_file", "iot_rules.json"))
    if not rules_path.is_absolute():
        rules_path = _ROOT / rules_path
    if rules_path.is_file():
        try:
            return RulesEngine.load(rules_path)
        except Exception:
            return RulesEngine()
    return RulesEngine()


def _json(payload) -> str:
    return json.dumps(payload, indent=2, default=str)


# --------------------------------------------------------------------------
# Discovery
# --------------------------------------------------------------------------
def discover_devices(network: str = "127.0.0.1/24",
                     timeout_seconds: float = 0.7,
                     include_mdns: bool = False) -> str:
    """Scan a LAN CIDR for live IoT devices (concurrent port scan + ARP + DNS)."""
    try:
        from iot.discovery import discover_mdns, scan_network
        devices = scan_network(network, timeout=float(timeout_seconds))
        result = [d.to_dict() for d in devices]
        if include_mdns:
            result += [d.to_dict() for d in discover_mdns(timeout=1.5)]
        return _json({"network": network, "count": len(result), "devices": result})
    except Exception as exc:
        return f"ERROR: discovery failed: {type(exc).__name__}: {exc}"


def scan_ble_devices(timeout_seconds: float = 5.0) -> str:
    """Scan for nearby Bluetooth LE devices (needs bleak or bluetoothctl)."""
    try:
        from iot.ble import scan_ble_devices as _scan
        found = _scan(float(timeout_seconds))
        return _json({"count": len(found), "devices": found})
    except Exception as exc:
        return f"ERROR: BLE scan failed: {exc}"


# --------------------------------------------------------------------------
# MQTT
# --------------------------------------------------------------------------
def mqtt_publish(host: str, topic: str, message: str, port: int = 1883) -> str:
    """Publish one message to an MQTT broker (stdlib client, QoS 0)."""
    try:
        from iot.mqtt_client import mqtt_publish_once
        sent = mqtt_publish_once(host, topic, message, port=int(port))
        return f"Published {sent} bytes to {topic} on {host}:{port}."
    except Exception as exc:
        return f"ERROR: MQTT publish failed: {type(exc).__name__}: {exc}"


def mqtt_collect_messages(host: str, topic: str, duration_seconds: float = 5.0,
                          port: int = 1883) -> str:
    """Subscribe to an MQTT topic and collect messages for a few seconds."""
    try:
        from iot.mqtt_client import mqtt_collect
        msgs = mqtt_collect(host, topic, duration_seconds=float(duration_seconds),
                            port=int(port))
        return _json({"topic": topic, "count": len(msgs), "messages": msgs})
    except Exception as exc:
        return f"ERROR: MQTT collect failed: {type(exc).__name__}: {exc}"


# --------------------------------------------------------------------------
# Sensors: HTTP / Modbus / serial / virtual
# --------------------------------------------------------------------------
def poll_http_sensors(targets_json: str, timeout_seconds: float = 3.0) -> str:
    """Poll HTTP JSON sensors in parallel.

    targets_json example: [{"device":"esp32-1","url":"http://192.168.1.50/data"}]
    """
    try:
        targets = json.loads(targets_json)
        if not isinstance(targets, list) or not targets:
            return "ERROR: targets_json must be a non-empty JSON list of {device,url}."
        from iot.sensors import poll_http_targets
        results = poll_http_targets(targets, timeout=float(timeout_seconds))
        readings = [r for res in results for r in res["readings"]]
        errors = [{"device": r["device"], "url": r["url"], "error": r["error"]}
                  for r in results if not r["ok"]]
        return _json({"readings": readings, "errors": errors})
    except Exception as exc:
        return f"ERROR: poll_http_sensors failed: {type(exc).__name__}: {exc}"


def read_modbus_tcp(host: str, register: int, count: int = 1, port: int = 502,
                    unit_id: int = 1) -> str:
    """Read holding registers from a Modbus/TCP device (function 03)."""
    try:
        from iot.modbus import read_modbus_tcp as _read
        values = _read(host, int(register), count=int(count), port=int(port),
                       unit_id=int(unit_id))
        return _json({"host": host, "register": int(register),
                      "unit_id": int(unit_id), "values": values})
    except Exception as exc:
        return f"ERROR: Modbus read failed: {type(exc).__name__}: {exc}"


def list_serial_ports() -> str:
    """List serial/USB device ports (ESP32, Arduino, USB sensors…)."""
    try:
        from iot.sensors import list_serial_ports as _list
        ports = _list()
        return _json({"count": len(ports), "ports": ports})
    except Exception as exc:
        return f"ERROR: listing serial ports failed: {exc}"


def read_serial_sensor(port: str, baudrate: int = 115200,
                       timeout_seconds: float = 3.0) -> str:
    """Read one line from a serial sensor and parse JSON/float readings."""
    try:
        from iot.sensors import parse_sensor_payload, read_serial_lines
        lines = read_serial_lines(port, baudrate=int(baudrate),
                                  timeout=float(timeout_seconds), lines=1)
        readings = []
        for line in lines:
            readings.extend(parse_sensor_payload(line, port, source="serial"))
        return _json({"port": port, "lines": lines,
                      "readings": [r.to_dict() for r in readings]})
    except Exception as exc:
        return f"ERROR: serial read failed: {exc}"


def virtual_sensor_reading(sensor_type: str = "dht22",
                           device: str = "virtual-1") -> str:
    """Generate deterministic virtual sensor readings (no hardware needed)."""
    try:
        from iot.sensors import virtual_readings
        readings = virtual_readings(sensor_type, device)
        return _json({"readings": [r.to_dict() for r in readings]})
    except Exception as exc:
        return f"ERROR: virtual reading failed: {exc}"


# --------------------------------------------------------------------------
# Telemetry store + rules + GPIO
# --------------------------------------------------------------------------
def store_sensor_readings(readings_json: str, db_path: str = "") -> str:
    """Batch-store readings JSON to SQLite (WAL) and evaluate alert rules.

    readings_json: a list of {device, metric, value, unit?, ts?} objects —
    e.g. the readings returned by poll_http_sensors/virtual_sensor_reading.
    """
    try:
        readings = json.loads(readings_json)
        if isinstance(readings, dict):
            readings = readings.get("readings", [readings])
        if not isinstance(readings, list) or not readings:
            return "ERROR: readings_json must be a non-empty JSON list of readings."
        from iot.models import Reading
        from iot.storage import TelemetryStore
        parsed = [r if isinstance(r, Reading) else Reading.from_dict(r)
                  for r in readings]
        with TelemetryStore(_db_path(db_path)) as store:
            stored = store.add_readings(parsed)
        alerts = _rules_engine().evaluate_many(parsed, execute=True)
        return _json({"stored": stored, "db": str(_db_path(db_path)),
                      "alerts": [a.to_dict() for a in alerts]})
    except Exception as exc:
        return f"ERROR: storing readings failed: {type(exc).__name__}: {exc}"


def query_sensor_readings(device: str = "", metric: str = "", limit: int = 20,
                          db_path: str = "") -> str:
    """Query the latest stored sensor readings (optionally by device/metric)."""
    try:
        from iot.storage import TelemetryStore
        with TelemetryStore(_db_path(db_path)) as store:
            rows = store.latest(device=device, metric=metric, limit=int(limit))
            total = store.count(device=device, metric=metric)
        return _json({"count": len(rows), "total": total, "readings": rows})
    except Exception as exc:
        return f"ERROR: query failed: {type(exc).__name__}: {exc}"


def export_sensor_csv(output_path: str, db_path: str = "",
                      limit: int = 10000) -> str:
    """Export stored telemetry to CSV (oldest first)."""
    try:
        from iot.storage import TelemetryStore
        with TelemetryStore(_db_path(db_path)) as store:
            written = store.export_csv(output_path, limit=int(limit))
        return f"Exported {written} readings to {output_path}."
    except Exception as exc:
        return f"ERROR: CSV export failed: {type(exc).__name__}: {exc}"


def gpio_control(pin: int, action: str, value: int = 1) -> str:
    """control a GPIO pin: action=setup_out|setup_in|write|read (BCM numbering).

    On non-Pi hardware this uses the simulated backend — safe for logic tests.
    """
    try:
        from iot.gpio import get_gpio
        gpio = get_gpio()
        act = (action or "").lower()
        pin_i = int(pin)
        if act == "setup_out":
            gpio.setup(pin_i, "out")
        elif act == "setup_in":
            gpio.setup(pin_i, "in")
        elif act == "write":
            gpio.output(pin_i, 1 if int(value) else 0)
        elif act == "read":
            return _json({"pin": pin_i, "value": gpio.input(pin_i),
                          "backend": gpio.backend_name})
        else:
            return ("ERROR: unknown action; use setup_out, setup_in, write or read.")
        return _json({"pin": pin_i, "action": act, "value": int(value),
                      "backend": gpio.backend_name,
                      "state": gpio.state().get("values", {}).get(pin_i)})
    except Exception as exc:
        return f"ERROR: GPIO control failed: {type(exc).__name__}: {exc}"


def register_tools():
    return [discover_devices, scan_ble_devices, mqtt_publish,
            mqtt_collect_messages, poll_http_sensors, read_modbus_tcp,
            list_serial_ports, read_serial_sensor, virtual_sensor_reading,
            store_sensor_readings, query_sensor_readings, export_sensor_csv,
            gpio_control]
