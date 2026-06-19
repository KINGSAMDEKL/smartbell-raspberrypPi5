"""Status LED entry point + CLI.

Live (on the Pi):   python -m led_indicator
Demo (no hardware): python -m led_indicator --simulate --demo
"""
from __future__ import annotations

import argparse
import json
import logging
import signal
import sys
import threading
import time

from .config import load_config
from .indicator import LedIndicator, LedState


def _args(argv):
    p = argparse.ArgumentParser(prog="led-indicator", description="SmartBell status LED")
    p.add_argument("--base-url", default=None)
    p.add_argument("--gpio", type=int, default=None)
    p.add_argument("--mode", choices=["auto", "real", "simulate"], default=None)
    p.add_argument("--simulate", action="store_true")
    p.add_argument("--demo", action="store_true", help="Cycle IDLE→RINGING→EMERGENCY→IDLE and exit")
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
        cfg.led_gpio = a.gpio
    if a.mode:
        cfg.mode = a.mode
    if a.simulate:
        cfg.mode = "simulate"

    led = LedIndicator(cfg)
    led.start()

    if a.demo:
        for st in (LedState.RINGING, LedState.EMERGENCY, LedState.IDLE):
            led.set_state(st)
            time.sleep(2)
        led.stop()
        return 0

    # Live mode: reflect bell-monitor ring/stop events.
    import websocket  # websocket-client

    revert_timer = {"t": None}

    def on_message(_ws, message):
        try:
            data = json.loads(message)
        except (ValueError, TypeError):
            return
        kind = data.get("type")
        if kind == "ring":
            pat = (data.get("pattern") or "").upper()
            led.set_state(LedState.EMERGENCY if pat == "CONTINUOUS" else LedState.RINGING)
            if pat != "CONTINUOUS":
                # auto-return to idle after a one-shot ring
                if revert_timer["t"]:
                    revert_timer["t"].cancel()
                tmr = threading.Timer(cfg.ring_seconds, lambda: led.set_state(LedState.IDLE))
                tmr.daemon = True
                tmr.start()
                revert_timer["t"] = tmr
        elif kind == "stop":
            led.set_state(LedState.IDLE)

    stop = {"f": False}
    signal.signal(signal.SIGINT, lambda *_: stop.update(f=True))
    signal.signal(signal.SIGTERM, lambda *_: stop.update(f=True))

    backoff = 1
    while not stop["f"]:
        try:
            ws = websocket.WebSocketApp(cfg.ws_url, on_message=on_message,
                                        on_open=lambda _w: logging.getLogger("led_indicator").info(
                                            "connected to %s", cfg.ws_url))
            ws.run_forever(ping_interval=20, ping_timeout=10)
        except Exception:  # noqa: BLE001
            pass
        if stop["f"]:
            break
        time.sleep(backoff)
        backoff = min(backoff * 2, 30)

    led.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(run())
