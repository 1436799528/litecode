"""Shared IoT data models (stdlib dataclasses, zero import cost)."""
from __future__ import annotations

import math
import time
from dataclasses import dataclass, field


def _finite(value: float) -> float:
    value = float(value)
    if not math.isfinite(value):
        raise ValueError(f"sensor value must be finite, got {value!r}")
    return value


@dataclass
class Device:
    """A discovered (or known) IoT device/host."""

    host: str                       # IP address or hostname
    name: str = ""                  # friendly / mDNS / reverse-DNS name
    open_ports: list[int] = field(default_factory=list)
    services: list[str] = field(default_factory=list)
    mac: str = ""
    source: str = "scan"            # scan | mdns | manual | virtual

    def to_dict(self) -> dict:
        return {
            "host": self.host,
            "name": self.name or self.host,
            "open_ports": list(self.open_ports),
            "services": list(self.services),
            "mac": self.mac,
            "source": self.source,
        }


@dataclass
class Reading:
    """One sensor measurement."""

    device: str
    metric: str
    value: float
    unit: str = ""
    ts: float = field(default_factory=time.time)
    source: str = ""                # http | mqtt | serial | virtual | modbus …

    def __post_init__(self):
        if not self.device or not self.metric:
            raise ValueError("reading needs device and metric")
        self.value = _finite(self.value)

    def to_dict(self) -> dict:
        return {
            "device": self.device,
            "metric": self.metric,
            "value": self.value,
            "unit": self.unit,
            "ts": self.ts,
            "source": self.source,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Reading":
        return cls(
            device=str(data.get("device", "unknown")),
            metric=str(data.get("metric", "value")),
            value=float(data["value"]),
            unit=str(data.get("unit", "")),
            ts=float(data.get("ts", time.time())),
            source=str(data.get("source", "")),
        )
