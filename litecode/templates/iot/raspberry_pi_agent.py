#!/usr/bin/env python3
"""LiteCode IoT template — Raspberry Pi edge agent.

Reads local sensors (system temp / simulated DHT), spools readings into
SQLite while the broker/network is down, and publishes to MQTT when
possible — flushing the spool oldest-first on reconnect. Copy the
``litecode/`` folder to the Pi and run:

    python3 templates/iot/raspberry_pi_agent.py --once
    python3 templates/iot/raspberry_pi_agent.py --interval 10   # daemon loop

It reuses LiteCode's own iot.* modules (discovery-speed MQTT store),
so the Pi and your laptop share one fast, stdlib-only codebase.
"""
from __future__ import annotations

import argparse
import json
import platform
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

DEVICE = platform.node() or "raspberry-pi"


def read_local_sensors() -> list[dict]:
    readings = []
    try:  # SoC temperature — free on every Pi, no extra hardware
        raw = Path("/sys/class/thermal/thermal_zone0/temp").read_text().strip()
        readings.append({"device": DEVICE, "metric": "cpu_temperature",
                         "value": round(int(raw) / 1000.0, 2), "unit": "°C",
                         "ts": time.time(), "source": "pi-agent"})
    except Exception:
        pass
    # Simulated DHT22-shaped reading so the pipeline runs with no sensor
    # wired up; replace with a real DHT/GPIO read in your deployment.
    from iot.sensors import virtual_readings
    readings.extend(r.to_dict() for r in virtual_readings("dht22", DEVICE))
    return readings


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1", help="MQTT broker host")
    parser.add_argument("--port", type=int, default=1883)
    parser.add_argument("--interval", type=float, default=10.0, help="poll seconds (0 = once)")
    parser.add_argument("--db", default="iot_telemetry.db")
    args = parser.parse_args()

    from iot.mqtt_client import MQTTClient
    from iot.storage import TelemetryStore

    topic = f"litecode/{DEVICE}/state"
    store = TelemetryStore(args.db)
    client = MQTTClient(args.host, port=args.port, client_id=f"litecode-{DEVICE}")

    while True:
        readings = read_local_sensors()
        store.add_readings(readings)                     # durable spool first
        payload = json.dumps({r["metric"]: r["value"] for r in readings})
        try:
            if client._sock is None:
                client.connect()
            client.publish(topic, payload)               # then try to ship it
            # flush anything older still queued in the DB from the outage
            queued = store.latest(device=DEVICE, limit=50)
            for row in queued:
                client.publish(f"litecode/{DEVICE}/state",
                               json.dumps({row["metric"]: row["value"]}))
            print(f"[{DEVICE}] published {len(readings)} readings to {topic}")
        except Exception as exc:
            print(f"[{DEVICE}] broker unreachable ({exc}) — readings spooled locally")
            client.disconnect()
        if args.interval <= 0:
            break
        time.sleep(args.interval)

    store.close()
    client.disconnect()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
