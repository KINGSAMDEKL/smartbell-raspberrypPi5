"""WebSocket listener: consume SmartBell's bell-monitor ring events.

Connects to ``/ws/bell-monitor`` and reacts to the messages SmartBell already
pushes (see notifier.py):
  * {"type": "ring", "pattern": "SINGLE"}  → play that pattern
  * {"type": "stop"}                        → stop a looping pattern
  * {"type": "update" | "ping" | ...}       → ignored

Auto-reconnects with exponential backoff so the bell survives backend restarts.
"""
from __future__ import annotations

import json
import logging
import threading
import time

import websocket  # websocket-client

from .config import BellConfig
from .player import Player

log = logging.getLogger("bell_player.listener")


class BellListener:
    def __init__(self, cfg: BellConfig, player: Player):
        self.cfg = cfg
        self.player = player
        self._stop = threading.Event()

    def run_forever(self) -> None:
        backoff = 1
        while not self._stop.is_set():
            try:
                ws = websocket.WebSocketApp(
                    self.cfg.ws_url,
                    on_open=lambda _w: log.info("connected to %s", self.cfg.ws_url),
                    on_message=self._on_message,
                    on_error=lambda _w, e: log.debug("ws error: %s", e),
                    on_close=lambda _w, *_a: log.info("ws closed"),
                )
                ws.run_forever(ping_interval=20, ping_timeout=10)
            except Exception as exc:  # noqa: BLE001
                log.debug("ws crashed: %s", exc)
            if self._stop.is_set():
                break
            time.sleep(backoff)
            backoff = min(backoff * 2, 30)

    def _on_message(self, _ws, message: str) -> None:
        try:
            data = json.loads(message)
        except (ValueError, TypeError):
            return
        kind = data.get("type")
        if kind == "ring":
            self.player.play(data.get("pattern", "SINGLE"))
        elif kind == "stop":
            self.player.stop()

    def stop(self) -> None:
        self._stop.set()
