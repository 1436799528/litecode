"""GPIO abstraction: real Raspberry Pi when available, simulated otherwise.

The simulated backend keeps the same API (setup/output/input/pwm) so
agent logic, tests and laptops without a Pi all work identically;
``backend_name`` tells you which one you actually got. BCM pin numbers.
"""
from __future__ import annotations

import threading


class _SimulatedPWM:
    def __init__(self, gpio, pin: int, frequency: float):
        self._gpio, self.pin, self.frequency = gpio, pin, float(frequency)
        self.duty = 0.0

    def start(self, duty: float) -> None:
        self.duty = float(duty)

    def ChangeDutyCycle(self, duty: float) -> None:
        self.duty = float(duty)

    def stop(self) -> None:
        self.duty = 0.0


class SimulatedGPIO:
    """In-memory GPIO stand-in (also the fallback everywhere non-Pi)."""

    backend_name = "simulated"

    def __init__(self):
        self._lock = threading.Lock()
        self._modes: dict[int, str] = {}
        self._values: dict[int, int] = {}
        self._pwms: dict[int, _SimulatedPWM] = {}

    def setup(self, pin: int, mode: str) -> None:
        with self._lock:
            self._modes[int(pin)] = mode
            self._values.setdefault(int(pin), 0)

    def output(self, pin: int, value: int) -> None:
        with self._lock:
            self._values[int(pin)] = 1 if value else 0

    def input(self, pin: int) -> int:
        with self._lock:
            return int(self._values.get(int(pin), 0))

    def pwm(self, pin: int, frequency: float) -> _SimulatedPWM:
        pwm = _SimulatedPWM(self, int(pin), frequency)
        self._pwms[int(pin)] = pwm
        return pwm

    def state(self) -> dict:
        with self._lock:
            modes, values = dict(self._modes), dict(self._values)
        return {"backend": self.backend_name, "modes": modes, "values": values}


class _PiGPIO:
    """Thin adapter over RPi.GPIO with the SimulatedGPIO-shaped API."""

    backend_name = "RPi.GPIO"

    def __init__(self, module):
        self._m = module
        module.setwarnings(False)
        module.setmode(module.BCM)

    def setup(self, pin: int, mode: str) -> None:
        self._m.setup(pin, self._m.OUT if mode == "out" else self._m.IN)

    def output(self, pin: int, value: int) -> None:
        self._m.output(pin, self._m.HIGH if value else self._m.LOW)

    def input(self, pin: int) -> int:
        return int(self._m.input(pin))

    def pwm(self, pin: int, frequency: float):
        return self._m.PWM(pin, frequency)

    def state(self) -> dict:
        return {"backend": self.backend_name, "modes": {}, "values": {}}


_instance = None
_instance_lock = threading.Lock()


def get_gpio():
    """Return the (singleton) GPIO backend: RPi.GPIO if importable, else simulated."""
    global _instance
    if _instance is not None:
        return _instance
    with _instance_lock:
        if _instance is None:
            try:
                import RPi.GPIO as module  # only present on a real Pi
                _instance = _PiGPIO(module)
            except Exception:
                _instance = SimulatedGPIO()
    return _instance
