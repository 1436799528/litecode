"""LiteCode IoT package — stdlib-first device discovery, MQTT, Modbus,
sensor polling, telemetry storage and rules.

Imports are lazy (PEP 562) so `import iot` costs almost nothing and
the agent's fast startup is preserved; submodules load on first use.
"""
from __future__ import annotations

__all__ = ["Device", "Reading", "TelemetryStore", "RulesEngine"]

_LAZY = {
    "Device": "models",
    "Reading": "models",
    "TelemetryStore": "storage",
    "RulesEngine": "rules",
}


def __getattr__(name: str):
    if name in _LAZY:
        import importlib
        module = importlib.import_module(f".{_LAZY[name]}", __name__)
        return getattr(module, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
