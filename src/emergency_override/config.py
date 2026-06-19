"""Emergency Override configuration."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass
class EmergencyConfig:
    base_url: str          # SmartBell backend (for /api/display/emergency)
    button_gpio: int       # BCM pin of the panic/stress button
    active_low: bool       # True = button wired to GND with internal pull-up
    bounce_s: float        # debounce
    cooldown_s: float      # ACTIVE→COOLDOWN→IDLE dwell
    message: str           # broadcast text
    mode: str              # "auto" | "real" | "simulate"
    sounds_dir: Path | None


def load_config() -> EmergencyConfig:
    sd = os.environ.get("EMG_SOUNDS_DIR")
    return EmergencyConfig(
        base_url=os.environ.get("EMG_BASE_URL", "http://localhost:8000"),
        button_gpio=int(os.environ.get("EMG_BUTTON_GPIO", "26")),
        active_low=os.environ.get("EMG_ACTIVE_LOW", "true").lower() in ("1", "true", "yes"),
        bounce_s=float(os.environ.get("EMG_BOUNCE_S", "0.2")),
        cooldown_s=float(os.environ.get("EMG_COOLDOWN_S", "5")),
        message=os.environ.get("EMG_MESSAGE", "EMERGENCY — follow staff instructions"),
        mode=os.environ.get("EMG_MODE", "auto").lower(),
        sounds_dir=Path(sd) if sd else None,
    )
