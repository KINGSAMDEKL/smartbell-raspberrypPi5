"""Emergency Override coordinator — interrupt-driven panic-button alarm.

State machine (matches the 4.3 diagram's Monitoring/Override intent):

    IDLE  --button-->  ACTIVE  --clear-->  COOLDOWN  --(dwell)-->  IDLE

On ACTIVE it rings the CONTINUOUS emergency pattern. It is **independent of the
LLM** and degrades gracefully:
  1. PRIMARY  — POST /api/display/emergency to the backend, which pushes the
     CONTINUOUS ring to every bell monitor (incl. the Pi bell player) and an
     emergency notice to all displays.
  2. FALLBACK — if the backend is unreachable, ring the alarm **locally** via the
     bell player's audio engine, so the bell sounds even if the backend/LLM is
     down. (When the backend is up, the bell player is the sole audio owner, so
     there is no double-play.)

Uses only the stdlib for the backend POST (no extra dependency).
"""
from __future__ import annotations

import json
import logging
import threading
import urllib.request
from enum import Enum

from .config import EmergencyConfig

log = logging.getLogger("emergency_override")


class State(str, Enum):
    IDLE = "idle"
    ACTIVE = "active"
    COOLDOWN = "cooldown"


class EmergencyOverride:
    def __init__(self, cfg: EmergencyConfig):
        self.cfg = cfg
        self.state = State.IDLE
        self._lock = threading.Lock()
        self._player = None          # lazy bell_player.Player (fallback audio)
        self._cooldown_timer: threading.Timer | None = None

    # ── backend (primary) ───────────────────────────────────
    def _post(self, path: str, body: dict) -> bool:
        url = self.cfg.base_url.rstrip("/") + path
        try:
            data = json.dumps(body).encode()
            req = urllib.request.Request(
                url, data=data, headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(req, timeout=3) as r:
                return 200 <= r.status < 300
        except Exception as exc:  # noqa: BLE001
            log.warning("backend POST %s failed: %s", path, exc)
            return False

    # ── local audio (independent fallback) ──────────────────
    def _local_alarm(self, on: bool) -> None:
        try:
            import bell_player  # sibling package on PYTHONPATH=src
            if self._player is None:
                bcfg = bell_player.load_config()
                if self.cfg.mode == "simulate":
                    bcfg.mode = "simulate"
                if self.cfg.sounds_dir:
                    bcfg.sounds_dir = self.cfg.sounds_dir
                self._player = bell_player.Player(bcfg, bell_player.SoundLibrary(bcfg.sounds_dir))
            if on:
                self._player.play("CONTINUOUS")
            else:
                self._player.stop()
        except Exception as exc:  # noqa: BLE001
            log.warning("local alarm failed: %s", exc)

    # ── transitions ─────────────────────────────────────────
    def activate(self, reason: str = "panic button") -> None:
        with self._lock:
            if self.state == State.ACTIVE:
                return
            if self.state == State.COOLDOWN:
                log.info("in cooldown — ignoring trigger")
                return
            self.state = State.ACTIVE
        log.warning("🚨 EMERGENCY ACTIVATED (%s)", reason)
        if not self._post("/api/display/emergency", {"message": self.cfg.message}):
            log.warning("backend unreachable — ringing the alarm LOCALLY (independent)")
            self._local_alarm(True)

    def clear(self) -> None:
        with self._lock:
            if self.state != State.ACTIVE:
                return
            self.state = State.COOLDOWN
        log.info("emergency cleared → COOLDOWN (%.0fs)", self.cfg.cooldown_s)
        self._post("/api/display/emergency/clear", {})
        self._local_alarm(False)

        def _end():
            with self._lock:
                self.state = State.IDLE
            log.info("cooldown ended → IDLE")

        self._cooldown_timer = threading.Timer(self.cfg.cooldown_s, _end)
        self._cooldown_timer.daemon = True
        self._cooldown_timer.start()

    def toggle(self) -> None:
        if self.state == State.ACTIVE:
            self.clear()
        else:
            self.activate()
