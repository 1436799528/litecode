#!/usr/bin/env python3
"""LiteCode speed benchmark — run:  python benchmark_litecode.py [--quick]

Measures (lower ms = faster): module import, agent construction
(skills+plugins), list/search, safety checks, MQTT packet encoding,
Modbus CRC, SQLite telemetry batch inserts, virtual sensors, rules,
and a localhost discovery scan. Prints ops/sec where it matters.
Everything runs offline (mock/localhost) — no API keys, no network.
"""
from __future__ import annotations

import argparse
import json
import struct
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))


def bench(label: str, fn, repeat: int = 1) -> float:
    best = float("inf")
    for _ in range(repeat):
        start = time.perf_counter()
        fn()
        best = min(best, time.perf_counter() - start)
    ms = best * 1000
    print(f"  {label:<46} {ms:9.2f} ms" + (f"  ({repeat / best:,.0f}/s)" if best > 0 else ""))
    return best


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--quick", action="store_true", help="fewer repetitions")
    args = parser.parse_args(argv)
    reps = 1 if args.quick else 3
    print("LiteCode benchmark (best of %d)\n" % reps)

    from core import safety_guard
    from core.llm_router import LLMRouter
    from tools import filesystem

    def _agent():
        import litecode
        litecode.Agent(ROOT, mock=True)

    bench("import litecode.Agent + construct (skills+plugins)", _agent, reps)
    bench("list_files(litecode root)", lambda: filesystem.list_files(str(ROOT)), reps)
    bench("search_code('LiteCode', litecode/)",
          lambda: filesystem.search_code("LiteCode", str(ROOT)), reps)
    bench("search_code cached (repeat)", lambda: filesystem.search_code("LiteCode", str(ROOT)), reps)
    bench("safety_guard.has_gpu (cached)", lambda: safety_guard.has_gpu(), 100)
    bench("safety_guard.check heavy cmd",
          lambda: safety_guard.check("npx remotion render a b c.mp4"), 100)
    bench("LLMRouter(mock) chat x1",
          lambda: LLMRouter(provider="mock").chat(
              [{"role": "user", "content": "benchmark"}]), reps)

    from iot.mqtt_client import _encode_publish
    bench("MQTT _encode_publish x1000",
          lambda: [_encode_publish("sensors/temp", b"24.5") for _ in range(1000)], reps)
    from iot.modbus import crc16_modbus
    bench("Modbus crc16 x1000",
          lambda: [crc16_modbus(b"\x01\x03\x00\x00\x00\x0a") for _ in range(1000)], reps)
    from iot.sensors import virtual_readings
    bench("virtual_readings(dht22) x1000",
          lambda: [virtual_readings("dht22", "bench") for _ in range(1000)], reps)
    from iot.rules import Rule, RulesEngine
    engine = RulesEngine([Rule("hot", "temperature", ">", 35)])
    bench("rules evaluate x1000",
          lambda: [engine.evaluate({"device": "d", "metric": "temperature",
                                    "value": 40.0}) for _ in range(1000)], reps)

    from iot.models import Reading
    from iot.storage import TelemetryStore
    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp) / "bench.db"

        def _batch():
            with TelemetryStore(db) as store:
                store.add_readings([Reading("bench", "temperature", 24.0)
                                    for _ in range(2000)])
        bench("SQLite WAL insert 2000 readings (fresh db)", _batch, reps)

        def _latest():
            with TelemetryStore(db) as store:
                store.latest(device="bench", limit=50)
        bench("SQLite latest(50) indexed query", _latest, reps)

    from iot.discovery import scan_network
    def _scan():
        scan_network("127.0.0.1/32", ports=(1, 9, 80, 1883), timeout=0.2,
                     workers=16, reverse_dns=False)
    bench("discovery scan 127.0.0.1/32 (4 ports)", _scan, reps)

    print("\nLocal GLB fixture + JSON sanity:")
    gltf = {"asset": {"version": "2.0"}, "meshes": [{}], "accessors": []}
    js = json.dumps(gltf).encode(); js += b" " * ((4 - len(js) % 4) % 4)
    glb = (b"glTF" + struct.pack("<I", 20 + len(js)) + struct.pack("<I", 2)
           + struct.pack("<I", len(js)) + struct.pack("<I", 0x4E4F534A) + js)
    from iot.discovery import _parse_dns_answers  # noqa: F401  (import sanity)
    from plugins.blender_roblox import inspect_glb
    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp) / "b.glb"; p.write_bytes(glb)
        print(" ", inspect_glb(p))
    print("\nDone. On your laptop, the numbers that matter most: agent construct,")
    print("search, and SQLite batch — all should stay in the low-ms range.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
