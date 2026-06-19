"""Status LED driver.

Reflects the bell state on a single GPIO LED:
  * IDLE      — slow heartbeat pulse
  * RINGING   — steady blink (a normal bell is ringing)
  * EMERGENCY — fast blink (CONTINUOUS pattern active)

A background thread drives the LED from the current state. On the Pi it uses
gpiozero (lgpio backend); in simulate mode it just logs state transitions, so it
runs on any machine.
"""
from __future__ import annotations

import logging
import threading
import time
from enum import Enum

from .config import LedConfig

log = logging.getLogger("led_indicator")


class LedState(str, Enum):
    IDLE = "idle"
    RINGING = "ringing"
    EMERGENCY = "emergency"


# (on_seconds, off_seconds) blink profile per state; IDLE uses a soft pulse.
_BLINK = {
    LedState.RINGING: (0.25, 0.25),
    LedState.EMERGENCY: (0.08, 0.08),
}


class LedIndicator:
    def __init__(self, cfg: LedConfig):
        self.cfg = cfg
        self.state = LedState.IDLE
        self._led = None
        self._real = False
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

        if cfg.mode != "simulate":
            try:
                from gpiozero import PWMLED
                self._led = PWMLED(cfg.led_gpio)
                self._real = True
            except Exception as exc:  # noqa: BLE001
                log.warning("GPIO unavailable (%s) — simulate mode", exc)

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="led", daemon=True)
        self._thread.start()

    def set_state(self, state: LedState) -> None:
        if state != self.state:
            log.info("LED → %s", state.value)
            self.state = state

    def _set_led(self, value: float) -> None:
        if self._real and self._led is not None:
            try:
                self._led.value = value
            except Exception:  # noqa: BLE001
                pass

    def _loop(self) -> None:
        # IDLE heartbeat phase accumulator
        t = 0.0
        while not self._stop.is_set():
            st = self.state
            if st == LedState.IDLE:
                # soft triangular pulse ~ every 2s
                t = (t + 0.05) % 2.0
                self._set_led(1 - abs(1 - t))      # 0→1→0
                if not self._real:
                    self._stop.wait(2.0)            # don't spam logs in simulate
                else:
                    time.sleep(0.05)
            else:
                on, off = _BLINK[st]
                self._set_led(1.0); 
                if self._stop.wait(on): break
                self._set_led(0.0)
                if self._stop.wait(off): break

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)
        self._set_led(0.0)
