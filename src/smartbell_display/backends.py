"""Display backends.

Two interchangeable sinks for the rendered PIL image:

  * :class:`ILI9341Backend` — drives the physical 2.8" SPI panel on a Pi 5 via
    Adafruit Blinka + adafruit_rgb_display. Hardware libraries are imported
    lazily inside ``__init__`` so this module imports cleanly on any machine.
  * :class:`SimulatorBackend` — writes each frame to a PNG, so you can develop
    and verify the UI on a laptop with no Pi attached.

Select one with :func:`make_backend`.
"""
from __future__ import annotations

import logging
from pathlib import Path

from PIL import Image

from .config import Config

log = logging.getLogger("smartbell_display.backends")


class DisplayBackend:
    """Common interface."""

    width: int
    height: int

    def show(self, image: Image.Image) -> None:  # pragma: no cover - interface
        raise NotImplementedError

    def close(self) -> None:  # pragma: no cover - optional
        pass


class ILI9341Backend(DisplayBackend):
    """Real 2.8" ILI9341 SPI panel via Adafruit Blinka (Raspberry Pi 5)."""

    def __init__(self, cfg: Config):
        # Lazy hardware imports — only needed on the Pi.
        import board
        import busio
        import digitalio
        from adafruit_rgb_display import ili9341

        self.width = cfg.width
        self.height = cfg.height
        self._rotation = cfg.rotation

        spi = busio.SPI(clock=board.SCK, MOSI=board.MOSI, MISO=board.MISO)
        cs = digitalio.DigitalInOut(getattr(board, f"CE{cfg.spi_device}"))
        dc = digitalio.DigitalInOut(getattr(board, f"D{cfg.gpio_dc}"))
        rst = digitalio.DigitalInOut(getattr(board, f"D{cfg.gpio_rst}"))

        # Native panel is 240x320 portrait; rotation maps to our render size.
        self._device = ili9341.ILI9341(
            spi, cs=cs, dc=dc, rst=rst,
            baudrate=cfg.spi_hz, rotation=cfg.rotation,
        )
        log.info("ILI9341 initialised (rotation=%s, %sx%s @ %s Hz)",
                 cfg.rotation, self.width, self.height, cfg.spi_hz)

    def show(self, image: Image.Image) -> None:
        if image.size != (self.width, self.height):
            image = image.resize((self.width, self.height))
        self._device.image(image)

    def close(self) -> None:
        try:
            self._device.fill(0)  # blank the panel on exit
        except Exception:  # noqa: BLE001
            pass


class SimulatorBackend(DisplayBackend):
    """Writes each frame to a PNG file (no hardware needed)."""

    def __init__(self, cfg: Config):
        self.width = cfg.width
        self.height = cfg.height
        self._out = Path(cfg.sim_out)
        self._out.parent.mkdir(parents=True, exist_ok=True)
        self._count = 0
        log.info("Simulator backend → %s", self._out.resolve())

    def show(self, image: Image.Image) -> None:
        if image.size != (self.width, self.height):
            image = image.resize((self.width, self.height))
        image.save(self._out)
        self._count += 1


def make_backend(cfg: Config) -> DisplayBackend:
    if cfg.backend == "simulate":
        return SimulatorBackend(cfg)
    if cfg.backend == "ili9341":
        return ILI9341Backend(cfg)
    raise ValueError(f"Unknown backend '{cfg.backend}' (use 'ili9341' or 'simulate')")
