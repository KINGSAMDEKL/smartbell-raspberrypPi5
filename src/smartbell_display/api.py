"""SmartBell backend client: REST fetch + WebSocket push listener.

Mirrors how the web ``display.html`` page behaves:
  * fetch ``GET /api/display/{class}`` for the full state,
  * hold a WebSocket to ``/ws/display/{class}`` and, on any non-ping message
    (the backend sends ``{"type": "update"}`` / notifications when a schedule
    change is committed), trigger a re-fetch,
  * fall back to periodic polling if the socket is down.

The WebSocket runs on a daemon thread and simply sets a ``threading.Event``;
the main loop owns all rendering so there is a single source of truth.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from typing import Optional

import requests
import websocket  # websocket-client

from .config import Config
from .model import DisplayState

log = logging.getLogger("smartbell_display.api")


class SmartBellClient:
    def __init__(self, config: Config):
        self.cfg = config
        self._session = requests.Session()
        # Event the WS thread sets when the server says "something changed".
        self.update_event = threading.Event()
        self._connected = threading.Event()
        self._alarm = threading.Event()          # emergency alarm active
        self._alarm_message = "EMERGENCY"
        self._stop = threading.Event()
        self._ws: Optional[websocket.WebSocketApp] = None
        self._ws_thread: Optional[threading.Thread] = None

    # ── REST ────────────────────────────────────────────────────
    def fetch_state(self) -> DisplayState:
        """Fetch the current class state. Never raises — returns a state with
        ``error`` set so the screen can show a friendly offline message."""
        try:
            resp = self._session.get(self.cfg.rest_url, timeout=8)
            resp.raise_for_status()
            state = DisplayState.from_json(resp.json())
            state.connected = self.is_connected
            state.last_update = time.strftime("%H:%M:%S")
            return state
        except Exception as exc:  # noqa: BLE001 — display must survive any error
            log.warning("fetch_state failed: %s", exc)
            state = DisplayState(class_name=self.cfg.class_name)
            state.error = "Backend unreachable"
            state.connected = self.is_connected
            return state

    # ── WebSocket ───────────────────────────────────────────────
    @property
    def is_connected(self) -> bool:
        return self._connected.is_set()

    @property
    def alarm(self) -> bool:
        return self._alarm.is_set()

    @property
    def alarm_message(self) -> str:
        return self._alarm_message

    def start_websocket(self) -> None:
        """Launch the auto-reconnecting WebSocket listener on a daemon thread."""
        self._ws_thread = threading.Thread(target=self._ws_loop, name="ws", daemon=True)
        self._ws_thread.start()

    def _ws_loop(self) -> None:
        backoff = 1
        while not self._stop.is_set():
            try:
                self._ws = websocket.WebSocketApp(
                    self.cfg.ws_url,
                    on_open=self._on_open,
                    on_message=self._on_message,
                    on_close=self._on_close,
                    on_error=self._on_error,
                )
                # ping_interval keeps the socket alive through NAT/idle timeouts.
                self._ws.run_forever(ping_interval=20, ping_timeout=10)
            except Exception as exc:  # noqa: BLE001
                log.warning("ws run_forever crashed: %s", exc)
            self._connected.clear()
            if self._stop.is_set():
                break
            time.sleep(backoff)
            backoff = min(backoff * 2, 30)  # exponential backoff, capped at 30s

    def _on_open(self, _ws) -> None:
        log.info("WebSocket connected")
        self._connected.set()
        # Trigger an immediate refresh so we re-sync on (re)connect.
        self.update_event.set()

    def _on_message(self, _ws, message: str) -> None:
        try:
            data = json.loads(message)
        except (ValueError, TypeError):
            data = {"type": "update"}
        kind = data.get("type")
        # Emergency notifications toggle the alarm flag (drawn as an alarm symbol
        # on the display). The backend sends emergency=True on activate and a
        # non-emergency notice on clear.
        if kind == "notification":
            if data.get("emergency"):
                self._alarm_message = str(data.get("message") or "EMERGENCY")
                self._alarm.set()
            else:
                self._alarm.clear()
        # Ignore keep-alive pings; everything else means "re-fetch".
        if kind != "ping":
            log.info("push received: %s", kind or "update")
            self.update_event.set()

    def _on_close(self, _ws, *_args) -> None:
        log.info("WebSocket closed")
        self._connected.clear()

    def _on_error(self, _ws, error) -> None:
        log.debug("WebSocket error: %s", error)
        self._connected.clear()

    def stop(self) -> None:
        self._stop.set()
        if self._ws is not None:
            try:
                self._ws.close()
            except Exception:  # noqa: BLE001
                pass
