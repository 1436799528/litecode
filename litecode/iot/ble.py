"""Bluetooth LE scanning: bleak when installed, bluetoothctl otherwise.

Returns a list of ``{"address", "name", "rssi"}`` dicts. Raises
``RuntimeError`` with an actionable message when neither backend is
available (typical on a laptop without Bluetooth or in a container).
"""
from __future__ import annotations

import asyncio
import re
import shutil
import subprocess


def _scan_bleak(timeout: float) -> list[dict]:
    from bleak import BleakScanner  # optional dependency

    async def _run():
        devices = await BleakScanner.discover(timeout=timeout)
        return [{"address": d.address, "name": d.name or "",
                 "rssi": getattr(d, "rssi", None)} for d in devices]

    return asyncio.run(_run())


_MAC_RE = re.compile(r"([0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5})\s*(.*)")


def _scan_bluetoothctl(timeout: float) -> list[dict]:
    exe = shutil.which("bluetoothctl")
    if not exe:
        raise RuntimeError("bluetoothctl not found")
    proc = subprocess.run(
        [exe, "--timeout", str(max(1, int(timeout))), "scan", "on"],
        capture_output=True, text=True, timeout=float(timeout) + 10)
    devices: dict[str, dict] = {}
    for line in (proc.stdout + proc.stderr).splitlines():
        match = _MAC_RE.search(line)
        if match and ("Device" in line or "NEW" in line or "CHG" in line):
            address, name = match.group(1), match.group(2).strip()
            # bluetoothctl lines look like: [NEW] Device AA:BB:... MySensor
            if name.startswith("Device "):
                name = name[len("Device "):].strip()
            entry = devices.setdefault(address.upper(),
                                       {"address": address.upper(), "name": "",
                                        "rssi": None})
            if name and not name.startswith(("AA", "0")):
                entry["name"] = name
            elif name and entry["name"] == "":
                entry["name"] = name
    return list(devices.values())


def scan_ble_devices(timeout_seconds: float = 5.0) -> list[dict]:
    """Scan for nearby BLE devices (bleak preferred, bluetoothctl fallback)."""
    errors: list[str] = []
    try:
        return _scan_bleak(float(timeout_seconds))
    except ImportError:
        errors.append("bleak not installed (pip install bleak)")
    except Exception as exc:  # no adapter / no dbus etc. — try the CLI next
        errors.append(f"bleak failed: {exc}")
    try:
        found = _scan_bluetoothctl(float(timeout_seconds))
        if found:
            return found
        errors.append("bluetoothctl found no devices (adapter on? permissions?)")
    except Exception as exc:
        errors.append(f"bluetoothctl unavailable: {exc}")
    raise RuntimeError("BLE scan unavailable: " + "; ".join(errors))
