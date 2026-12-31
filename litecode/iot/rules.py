"""Threshold rules / alerts over sensor readings.

Evaluation is pure arithmetic against precompiled operator functions
with per-rule cooldowns, so it costs microseconds per reading — run it
on every ingested batch. Actions: ``log`` (default, returned to the
caller), ``webhook`` (HTTP POST, opt-in via ``execute=True``), and an
optional Python callback (GPIO/mqtt hooks, tests).
"""
from __future__ import annotations

import json
import operator
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from .models import Reading

_OPS = {
    ">": operator.gt, ">=": operator.ge,
    "<": operator.lt, "<=": operator.le,
    "==": operator.eq, "!=": operator.ne,
}


@dataclass
class Rule:
    name: str
    metric: str
    operator: str = ">"
    threshold: float = 0.0
    device: str = "*"               # "*" matches every device
    action: str = "log"             # log | webhook
    action_target: str = ""         # webhook URL when action == "webhook"
    cooldown_seconds: float = 60.0
    _fn = None                      # compiled comparison (set in __post_init__)

    def __post_init__(self):
        if self.operator not in _OPS:
            raise ValueError(f"rule {self.name!r}: bad operator {self.operator!r} "
                             f"(use one of {sorted(_OPS)})")
        self._fn = _OPS[self.operator]
        self.threshold = float(self.threshold)

    def matches(self, reading: Reading) -> bool:
        if self.metric != reading.metric:
            return False
        if self.device != "*" and self.device != reading.device:
            return False
        return bool(self._fn(reading.value, self.threshold))

    @classmethod
    def from_dict(cls, data: dict) -> "Rule":
        return cls(
            name=str(data.get("name") or data.get("metric") or "rule"),
            metric=str(data["metric"]),
            operator=str(data.get("operator", ">")),
            threshold=float(data.get("threshold", 0)),
            device=str(data.get("device", "*")),
            action=str(data.get("action", "log")),
            action_target=str(data.get("action_target", "")),
            cooldown_seconds=float(data.get("cooldown_seconds", 60)),
        )


@dataclass
class Alert:
    rule: str
    message: str
    reading: dict
    action: str = "log"

    def to_dict(self) -> dict:
        return {"rule": self.rule, "message": self.message,
                "reading": self.reading, "action": self.action}


class RulesEngine:
    def __init__(self, rules: list[Rule] | None = None, on_alert=None):
        self.rules = list(rules or [])
        self.on_alert = on_alert    # callable(Alert) or None
        self._last_fired: dict[str, float] = {}

    @classmethod
    def load(cls, path: str | Path, on_alert=None) -> "RulesEngine":
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        items = data.get("rules", data) if isinstance(data, dict) else data
        return cls([Rule.from_dict(i) for i in items], on_alert=on_alert)

    def evaluate(self, reading: Reading | dict, *, execute: bool = False,
                 now: float | None = None) -> list[Alert]:
        r = reading if isinstance(reading, Reading) else Reading.from_dict(reading)
        now = time.monotonic() if now is None else now
        alerts: list[Alert] = []
        for rule in self.rules:
            if not rule.matches(r):
                continue
            last = self._last_fired.get(rule.name, float("-inf"))
            if now - last < rule.cooldown_seconds:
                continue  # still cooling down — don't spam
            self._last_fired[rule.name] = now
            unit = f" {r.unit}" if r.unit else ""
            alert = Alert(
                rule=rule.name,
                message=(f"{rule.name}: {r.device} {r.metric}={r.value:g}{unit} "
                         f"{rule.operator} {rule.threshold:g}"),
                reading=r.to_dict(), action=rule.action)
            alerts.append(alert)
            if self.on_alert is not None:
                self.on_alert(alert)
            if execute and rule.action == "webhook" and rule.action_target:
                self._post_webhook(rule.action_target, alert)
        return alerts

    def evaluate_many(self, readings, *, execute: bool = False) -> list[Alert]:
        out: list[Alert] = []
        for reading in readings:
            out.extend(self.evaluate(reading, execute=execute))
        return out

    @staticmethod
    def _post_webhook(url: str, alert: Alert) -> None:
        try:
            req = urllib.request.Request(
                url, data=json.dumps(alert.to_dict()).encode("utf-8"),
                headers={"Content-Type": "application/json"}, method="POST")
            urllib.request.urlopen(req, timeout=3).close()  # noqa: S310
        except Exception:
            pass  # an alert endpoint being down must never break ingestion
