"""Emergency Override entry point + CLI.

Live (on the Pi):   python -m emergency_override
Test (no hardware): python -m emergency_override --simulate --trigger
Interactive test:   python -m emergency_override --simulate   (press Enter to toggle)
"""
from __future__ import annotations

import argparse
import logging
import signal
import sys
import time

from .config import load_config
from .service import EmergencyOverride


def _args(argv):
    p = argparse.ArgumentParser(prog="emergency-override",
                               description="GPIO panic-button → emergency bell (LLM-independent)")
    p.add_argument("--base-url", default=None, help="SmartBell backend base URL")
    p.add_argument("--gpio", type=int, default=None, help="Panic-button BCM pin")
    p.add_argument("--mode", choices=["auto", "real", "simulate"], default=None)
    p.add_argument("--simulate", action="store_true", help="Shortcut for --mode simulate")
    p.add_argument("--trigger", action="store_true", help="Activate, wait, clear, then exit (test)")
    p.add_argument("--verbose", "-v", action="store_true")
    return p.parse_args(argv)


def run(argv=None) -> int:
    a = _args(argv if argv is not None else sys.argv[1:])
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = load_config()
    if a.base_url:
        cfg.base_url = a.base_url
    if a.gpio is not None:
        cfg.button_gpio = a.gpio
    if a.mode:
        cfg.mode = a.mode
    if a.simulate:
        cfg.mode = "simulate"

    override = EmergencyOverride(cfg)
    log = logging.getLogger("emergency_override")

    # One-shot test: activate → wait → clear → exit.
    if a.trigger:
        override.activate("--trigger test")
        time.sleep(3)
        override.clear()
        time.sleep(min(cfg.cooldown_s + 0.5, 6))
        return 0

    # Live mode: wire the GPIO panic button (interrupt-driven), unless simulating.
    if cfg.mode != "simulate":
        try:
            from gpiozero import Button
            btn = Button(cfg.button_gpio, pull_up=cfg.active_low, bounce_time=cfg.bounce_s)
            btn.when_pressed = lambda: override.toggle()
            log.info("watching panic button on GPIO%s (pull_up=%s)", cfg.button_gpio, cfg.active_low)
        except Exception as exc:  # noqa: BLE001
            log.warning("GPIO unavailable (%s) — falling back to keyboard toggle", exc)
            cfg.mode = "simulate"

    stop = {"f": False}
    signal.signal(signal.SIGINT, lambda *_: stop.update(f=True))
    signal.signal(signal.SIGTERM, lambda *_: stop.update(f=True))

    if cfg.mode == "simulate":
        log.info("simulate mode — press Enter to toggle emergency, Ctrl+C to quit")
        try:
            while not stop["f"]:
                line = sys.stdin.readline()
                if not line:        # EOF (non-interactive) — idle wait
                    time.sleep(0.5)
                    continue
                override.toggle()
        except (KeyboardInterrupt, EOFError):
            pass
    else:
        while not stop["f"]:
            time.sleep(0.5)

    override.clear()
    return 0


if __name__ == "__main__":
    raise SystemExit(run())
