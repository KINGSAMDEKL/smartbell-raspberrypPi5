"""Status LED indicator configuration."""
from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass
class LedConfig:
    base_url: str        # SmartBell backend (bell-monitor WebSocket)
    led_gpio: int        # BCM pin of the status LED (+ series resistor → GND)
    ring_seconds: float  # how long to show RINGING for a one-shot ring
    mode: str            # "auto" | "real" | "simulate"

    @property
    def ws_url(self) -> str:
        base = self.base_url.rstrip("/")
        ws = base.replace("https://", "wss://").replace("http://", "ws://")
        return f"{ws}/ws/bell-monitor"


def load_config() -> LedConfig:
    return LedConfig(
        base_url=os.environ.get("LED_BASE_URL", "http://localhost:8000"),
        led_gpio=int(os.environ.get("LED_GPIO", "27")),
        ring_seconds=float(os.environ.get("LED_RING_SECONDS", "5")),
        mode=os.environ.get("LED_MODE", "auto").lower(),
    )
