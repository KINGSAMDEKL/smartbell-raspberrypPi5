"""Main application loop.

Ties everything together:
  * fetch initial state from the SmartBell backend,
  * start the WebSocket listener,
  * every second: redraw (so the clock + countdown tick smoothly),
  * re-fetch when the WebSocket signals a change OR every ``poll_seconds``.

Single-threaded rendering: the WebSocket thread only flips an Event; this loop
owns the display, so there are no draw races.
"""
from __future__ import annotations

import argparse
import logging
import signal
import sys
import time

from .api import SmartBellClient
from .backends import make_backend
from .config import Config, load_config
from .model import DisplayState
from .renderer import Renderer

log = logging.getLogger("smartbell_display")


def _parse_args(argv: list[str]) -> argparse.Namespace:
    cfg = load_config()
    p = argparse.ArgumentParser(
        prog="smartbell-display",
        description="Render live SmartBell class status on a 2.8\" SPI TFT (Pi 5).",
    )
    p.add_argument("--class", dest="class_name", default=cfg.class_name,
                   help="Class name this screen shows (e.g. 'Form 1A')")
    p.add_argument("--url", dest="base_url", default=cfg.base_url,
                   help="SmartBell backend base URL")
    p.add_argument("--backend", choices=["ili9341", "simulate"], default=cfg.backend,
                   help="Display backend")
    p.add_argument("--rotation", type=int, default=cfg.rotation, choices=[0, 90, 180, 270])
    p.add_argument("--poll", type=int, default=cfg.poll_seconds,
                   help="Fallback poll interval (seconds)")
    p.add_argument("--once", action="store_true",
                   help="Render a single frame and exit (useful for testing)")
    p.add_argument("--verbose", "-v", action="store_true")
    return p.parse_args(argv)


def _config_from_args(args: argparse.Namespace) -> Config:
    cfg = load_config()
    cfg.class_name = args.class_name
    cfg.base_url = args.base_url
    cfg.backend = args.backend
    cfg.rotation = args.rotation
    cfg.poll_seconds = args.poll
    # Landscape vs portrait dimensions follow rotation.
    if args.rotation in (90, 270):
        cfg.width, cfg.height = 320, 240
    else:
        cfg.width, cfg.height = 240, 320
    return cfg


def run(argv: list[str] | None = None) -> int:
    args = _parse_args(argv if argv is not None else sys.argv[1:])
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    cfg = _config_from_args(args)
    log.info("SmartBell display starting — class=%s backend=%s url=%s",
             cfg.class_name, cfg.backend, cfg.base_url)

    renderer = Renderer(cfg.width, cfg.height)
    try:
        backend = make_backend(cfg)
    except Exception as exc:  # noqa: BLE001
        log.error("Failed to initialise display backend: %s", exc)
        return 2

    client = SmartBellClient(cfg)

    # ── single-frame mode (testing) ─────────────────────────────
    if args.once:
        state = client.fetch_state()
        backend.show(renderer.render(state))
        log.info("Rendered one frame (in_session=%s, error=%s)",
                 state.in_session, state.error)
        backend.close()
        return 0

    # ── live mode ───────────────────────────────────────────────
    stop = {"flag": False}

    def _handle_signal(signum, _frame):
        log.info("signal %s — shutting down", signum)
        stop["flag"] = True

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    client.start_websocket()
    state: DisplayState = client.fetch_state()
    last_poll = time.monotonic()

    try:
        while not stop["flag"]:
            now = time.monotonic()
            need_fetch = client.update_event.is_set() or (now - last_poll) >= cfg.poll_seconds
            if need_fetch:
                client.update_event.clear()
                state = client.fetch_state()
                last_poll = now
            else:
                # keep the live/clock indicators fresh without a network call
                state.connected = client.is_connected

            state.alarm = client.alarm                 # emergency alarm flag
            state.alarm_message = client.alarm_message
            backend.show(renderer.render(state))
            # ~1 fps is plenty for a status board and is gentle on the Pi.
            time.sleep(1.0)
    finally:
        client.stop()
        backend.close()
        log.info("stopped")
    return 0


if __name__ == "__main__":
    raise SystemExit(run())
