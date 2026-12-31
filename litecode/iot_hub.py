#!/usr/bin/env python3
"""LiteCode IoT CLI — fast, token-free device work (no LLM round-trip).

Examples:
    python iot_hub.py discover --network 192.168.1.0/24
    python iot_hub.py discover --network 192.168.1.0/24 --mdns
    python iot_hub.py publish  --host 192.168.1.10 --topic sensors/temp --message "24.5"
    python iot_hub.py collect  --host 192.168.1.10 --topic "sensors/#" --seconds 5
    python iot_hub.py poll     --url esp32-1=http://192.168.1.50/data --store
    python iot_hub.py virtual  --type dht22 --store
    python iot_hub.py query    --device esp32-1 --limit 10
    python iot_hub.py modbus   --host 192.168.1.60 --register 0 --count 4
    python iot_hub.py ble      --seconds 5
    python iot_hub.py serial-list
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from plugins import iot_hub as hub  # noqa: E402


def _store_if_requested(payload_json: str, db_path: str, enabled: bool) -> str:
    if not enabled:
        return ""
    try:
        data = json.loads(payload_json)
        readings = data.get("readings", [])
    except Exception:
        return ""
    if not readings:
        return ""
    return "\nstored: " + hub.store_sensor_readings(json.dumps(readings), db_path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="iot_hub", description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("discover", help="scan LAN for devices")
    p.add_argument("--network", default="192.168.1.0/24")
    p.add_argument("--timeout", type=float, default=0.7, help="per-port seconds")
    p.add_argument("--mdns", action="store_true", help="also browse mDNS")

    p = sub.add_parser("publish", help="publish one MQTT message")
    p.add_argument("--host", required=True)
    p.add_argument("--port", type=int, default=1883)
    p.add_argument("--topic", required=True)
    p.add_argument("--message", required=True)

    p = sub.add_parser("collect", help="collect MQTT messages for a while")
    p.add_argument("--host", required=True)
    p.add_argument("--port", type=int, default=1883)
    p.add_argument("--topic", required=True)
    p.add_argument("--seconds", type=float, default=5.0)

    p = sub.add_parser("poll", help="poll HTTP JSON sensors in parallel")
    p.add_argument("--url", action="append", required=True,
                   metavar="NAME=URL", help="repeatable: --url esp32=http://…/data")
    p.add_argument("--timeout", type=float, default=3.0)
    p.add_argument("--store", action="store_true", help="save readings to SQLite")
    p.add_argument("--db", default="")

    p = sub.add_parser("virtual", help="print a virtual sensor reading")
    p.add_argument("--type", default="dht22")
    p.add_argument("--device", default="virtual-1")
    p.add_argument("--store", action="store_true")
    p.add_argument("--db", default="")

    p = sub.add_parser("modbus", help="read Modbus/TCP holding registers")
    p.add_argument("--host", required=True)
    p.add_argument("--port", type=int, default=502)
    p.add_argument("--register", type=int, required=True)
    p.add_argument("--count", type=int, default=1)
    p.add_argument("--unit", type=int, default=1)

    p = sub.add_parser("ble", help="scan Bluetooth LE devices")
    p.add_argument("--seconds", type=float, default=5.0)

    sub.add_parser("serial-list", help="list serial/USB ports")

    p = sub.add_parser("serial-read", help="read one line from a serial sensor")
    p.add_argument("--port", required=True)
    p.add_argument("--baudrate", type=int, default=115200)
    p.add_argument("--timeout", type=float, default=3.0)

    p = sub.add_parser("query", help="query stored telemetry")
    p.add_argument("--device", default="")
    p.add_argument("--metric", default="")
    p.add_argument("--limit", type=int, default=20)
    p.add_argument("--db", default="")

    p = sub.add_parser("export", help="export telemetry to CSV")
    p.add_argument("--output", required=True)
    p.add_argument("--db", default="")
    p.add_argument("--limit", type=int, default=10000)

    args = parser.parse_args(argv)
    cmd = args.cmd

    if cmd == "discover":
        print(hub.discover_devices(args.network, args.timeout, args.mdns))
    elif cmd == "publish":
        print(hub.mqtt_publish(args.host, args.topic, args.message, args.port))
    elif cmd == "collect":
        print(hub.mqtt_collect_messages(args.host, args.topic, args.seconds, args.port))
    elif cmd == "poll":
        targets = []
        for item in args.url:
            name, _, url = item.partition("=")
            if not url:
                print(f"bad --url {item!r} (want NAME=URL)", file=sys.stderr)
                return 2
            targets.append({"device": name, "url": url})
        out = hub.poll_http_sensors(json.dumps(targets), args.timeout)
        print(out + _store_if_requested(out, args.db, args.store))
    elif cmd == "virtual":
        out = hub.virtual_sensor_reading(args.type, args.device)
        print(out + _store_if_requested(out, args.db, args.store))
    elif cmd == "modbus":
        print(hub.read_modbus_tcp(args.host, args.register, args.count,
                                  args.port, args.unit))
    elif cmd == "ble":
        print(hub.scan_ble_devices(args.seconds))
    elif cmd == "serial-list":
        print(hub.list_serial_ports())
    elif cmd == "serial-read":
        print(hub.read_serial_sensor(args.port, args.baudrate, args.timeout))
    elif cmd == "query":
        print(hub.query_sensor_readings(args.device, args.metric,
                                        args.limit, args.db))
    elif cmd == "export":
        print(hub.export_sensor_csv(args.output, args.db, args.limit))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
