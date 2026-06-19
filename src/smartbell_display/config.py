"""Configuration loading.

Reads settings from environment variables (optionally seeded from a local
``.env`` file). Everything is overridable from the command line in ``app.py``.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
ASSETS_DIR = REPO_ROOT / "assets"


def _load_dotenv(path: Path) -> None:
    """Minimal .env loader (no external dependency).

    Lines like ``KEY=value`` are pushed into ``os.environ`` unless the key is
    already set in the real environment (real env always wins).
    """
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip().strip('"').strip("'")
        os.environ.setdefault(key, value)


@dataclass
class Config:
    class_name: str
    base_url: str
    backend: str          # "ili9341" | "simulate"
    rotation: int
    width: int
    height: int
    spi_port: int
    spi_device: int
    gpio_dc: int
    gpio_rst: int
    spi_hz: int
    poll_seconds: int
    sim_out: str

    @property
    def rest_url(self) -> str:
        from urllib.parse import quote
        return f"{self.base_url.rstrip('/')}/api/display/{quote(self.class_name)}"

    @property
    def ws_url(self) -> str:
        from urllib.parse import quote
        base = self.base_url.rstrip("/")
        ws_base = base.replace("https://", "wss://").replace("http://", "ws://")
        return f"{ws_base}/ws/display/{quote(self.class_name)}"


def load_config() -> Config:
    """Build a Config from .env + environment variables."""
    _load_dotenv(REPO_ROOT / ".env")

    def _int(key: str, default: int) -> int:
        try:
            return int(os.environ.get(key, default))
        except (TypeError, ValueError):
            return default

    return Config(
        class_name=os.environ.get("SBD_CLASS", "Form 1A"),
        base_url=os.environ.get("SBD_BASE_URL", "http://localhost:8000"),
        backend=os.environ.get("SBD_BACKEND", "ili9341").lower(),
        rotation=_int("SBD_ROTATION", 90),
        width=_int("SBD_WIDTH", 320),
        height=_int("SBD_HEIGHT", 240),
        spi_port=_int("SBD_SPI_PORT", 0),
        spi_device=_int("SBD_SPI_DEVICE", 0),
        gpio_dc=_int("SBD_GPIO_DC", 24),
        gpio_rst=_int("SBD_GPIO_RST", 25),
        spi_hz=_int("SBD_SPI_HZ", 24_000_000),
        poll_seconds=_int("SBD_POLL_SECONDS", 30),
        sim_out=os.environ.get("SBD_SIM_OUT", "frames/frame.png"),
    )
